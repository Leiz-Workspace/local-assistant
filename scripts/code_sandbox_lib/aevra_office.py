"""Office editing helpers for code.run programs in the files layout (ADR-222 §10, §12.8).

A program imports this module as ``import aevra_office as ao``. The host mounts it read-only
into the sandbox only in the files layout, next to the worker; it needs nothing but
python-docx, openpyxl, python-pptx and lxml from the sandbox venv, and imports each lazily.

Indexes: Word body blocks (paragraphs and tables), table rows and slides count from 0 and
accept negative values like Python lists. Excel rows and columns count from 1, as in openpyxl.

``ao.load`` returns the library object with a thin facade: ``d[i]`` is body block ``i``
exactly as ``ao.inspect`` numbers it (a ``Block``: an int that also reads its paragraph or
table), ``wb[...]`` also takes a sheet number or the label the host's excerpt shows, and
``ws.rows`` is a tuple. Every helper edits the loaded object in place and keeps the existing
formatting: text is replaced inside the runs that hold it, copied blocks, rows and slides are
deep copies of their source. ``save`` writes a new file only after it re-opens and differs
from what was loaded; the host names and checks the copy after the run.
"""

import copy
import difflib
import io
import itertools
import os
import re
import zipfile

__all__ = [
    "inspect",
    "load",
    "save",
    "blocks",
    "paragraphs",
    "find",
    "replace_text",
    "set_text",
    "set_cell_text",
    "copy_block",
    "delete_block",
    "add_paragraph_like",
    "insert_table_row_like",
    "append_table_row",
    "insert_row_like",
    "copy_row_style",
    "append_row_like",
    "add_column_like",
    "add_sheet_like",
    "duplicate_slide",
    "add_slide_like",
    "move_slide",
    "swap_slides",
    "delete_slide",
    "set_number_format",
    "set_slide_lines",
]

# The library versions the facade and the setter patches are written against: the code venv
# lock (configs/code-venv/requirements.lock) and the host lock pin the same ones
# (tests/test_aevra_office_lib.py::test_lock_parity).
PINNED = {"docx": "1.2.0", "openpyxl": "3.1.5", "pptx": "1.0.2"}
# Where the sandbox mounts this file (code_sandbox.LIB_MOUNT): the setter patches apply on
# import only there, so a host process that loads the module for tests is never changed.
SANDBOX_PATH = "/opt/aevra/lib/aevra_office.py"
SUFFIXES = ("docx", "xlsx", "pptx")
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
W14_NS = "http://schemas.microsoft.com/office/word/2010/wordml"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
# Member names the host verifier refuses in an output (generated_output, office checks).
ACTIVE_MEMBERS = (
    "vbaproject",
    "vbadata",
    "macrosheet",
    "activex",
    "embeddings/",
    "externallink",
    "connections.xml",
    "querytable",
    "customui",
    "attachedtoolbars",
)
# The workbook behind a chart of Word or PowerPoint: the host lets it pass when the user's
# file holds the same one.
CHART_DATA = re.compile(r"(?:word|ppt|xl)/embeddings/[^/]+\.xlsx$", re.IGNORECASE)
TEXT_CHARS = 60
FULL_TEXT_CHARS = 4000
SHEET_TITLE = re.compile(r"^[^\[\]:*?/\\]{1,31}$")
# Hidden-text thresholds: a copy of src/infrastructure/office_hidden.py (ADR-222 §12.6),
# pinned equal by tests/test_hidden_content.py.
HIDDEN_CONTRAST_MIN = 1.5
HIDDEN_ALPHA_PERCENT = 90
HIDDEN_SCALE_PERCENT = 20
HIDDEN_SIZE_HALF_POINTS = 8
HIDDEN_FENCE = "┆ "
_HEX = re.compile(r"[0-9A-Fa-f]{6}")
_HIGHLIGHTS = {
    "black": "000000",
    "blue": "0000FF",
    "cyan": "00FFFF",
    "green": "00FF00",
    "magenta": "FF00FF",
    "red": "FF0000",
    "yellow": "FFFF00",
    "white": "FFFFFF",
    "darkBlue": "000080",
    "darkCyan": "008080",
    "darkGreen": "008000",
    "darkMagenta": "800080",
    "darkRed": "800000",
    "darkYellow": "808000",
    "darkGray": "808080",
    "lightGray": "C0C0C0",
}


def _w(name):
    return f"{{{W_NS}}}{name}"


def _suffix(path):
    return str(path).rsplit(".", 1)[-1].lower() if "." in str(path) else ""


def _kind(obj):
    """Return "docx", "xlsx" or "pptx" for a loaded object, else None."""
    if isinstance(obj, Block):
        return None
    for owner in type(obj).__mro__:
        module = owner.__module__
        if module.startswith("docx"):
            return "docx"
        if module.startswith("openpyxl"):
            return "xlsx"
        if module.startswith("pptx"):
            return "pptx"
    return None


def _short(text, limit=TEXT_CHARS, full=False):
    """One outline text: clipped on one line, or (``full``) whole with its line breaks."""
    if full:
        text, limit = str(text).replace("\v", "\n"), FULL_TEXT_CHARS
    else:
        text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _index(value, size, what="index"):
    """Normalize a list index (negative allowed) or raise IndexError naming the bound."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{what} must be an int")
    if value < 0:
        value += size
    if not 0 <= value < size:
        raise IndexError(f"{what} out of range (0..{size - 1})")
    return value


# --- hidden text (same rules as the host reader, ADR-222 §12.6) -----------------------------


def _hex(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) == 8 and _HEX.fullmatch(value[2:]):
        value = value[2:]
    return value.upper() if _HEX.fullmatch(value) else None


def _luminance(color):
    channels = []
    for start in (0, 2, 4):
        value = int(color[start : start + 2], 16) / 255
        channels.append(
            value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4
        )
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _low_contrast(text_color, background):
    color = _hex(text_color)
    if color is None:
        return False
    high, low = sorted(
        (_luminance(color), _luminance(_hex(background) or "FFFFFF")), reverse=True
    )
    return (high + 0.05) / (low + 0.05) < HIDDEN_CONTRAST_MIN


def _int_attr(node, name):
    raw = None if node is None else node.get(name)
    try:
        return int(raw.rstrip("%")) if raw is not None else None
    except ValueError:
        return None


class _DocxHidden:
    """Run-level hidden-text rules of Word documents (vanish, contrast, alpha, scale, size)."""

    def __init__(self, doc):
        self.styles, self.default_paragraph, self.defaults = {}, None, None
        root = doc.styles.element
        for node in root.findall(_w("style")):
            identifier = node.get(_w("styleId"))
            if identifier:
                self.styles.setdefault(identifier, node)
            if (
                node.get(_w("type")) == "paragraph"
                and node.get(_w("default")) in ("1", "true", "on")
                and self.default_paragraph is None
            ):
                self.default_paragraph = identifier
        self.defaults = root.find(
            _w("docDefaults") + "/" + _w("rPrDefault") + "/" + _w("rPr")
        )
        background = doc.element.find(_w("background"))
        self.page = None if background is None else _hex(background.get(_w("color")))

    def _chain(self, identifier, name):
        seen = set()
        while identifier and identifier not in seen and len(seen) < 32:
            seen.add(identifier)
            node = self.styles.get(identifier)
            if node is None:
                return
            item = node.find(_w(name))
            if item is not None:
                yield item
            based = node.find(_w("basedOn"))
            identifier = None if based is None else based.get(_w("val"))

    def _style_of(self, element, path):
        node = element.find(path)
        return None if node is None else node.get(_w("val"))

    def properties(self, run, paragraph):
        direct = run.find(_w("rPr"))
        if direct is not None:
            yield direct
        yield from self._chain(
            self._style_of(run, _w("rPr") + "/" + _w("rStyle")), "rPr"
        )
        style = self._style_of(paragraph, _w("pPr") + "/" + _w("pStyle"))
        yield from self._chain(style or self.default_paragraph, "rPr")
        if self.defaults is not None:
            yield self.defaults

    def _shading(self, node):
        if node is None or node.get(_w("val")) == "nil":
            return None
        if node.get(_w("val")) == "solid":
            return _hex(node.get(_w("color"))) or "000000"
        return _hex(node.get(_w("fill")))

    def _paragraph_shading(self, paragraph):
        direct = paragraph.find(_w("pPr") + "/" + _w("shd"))
        if direct is not None:
            return direct
        style = self._style_of(paragraph, _w("pPr") + "/" + _w("pStyle"))
        for properties in self._chain(style or self.default_paragraph, "pPr"):
            item = properties.find(_w("shd"))
            if item is not None:
                return item
        return None

    def kind(self, run, paragraph):
        """vanish, low_contrast, tiny or None for one w:r element."""
        properties = list(self.properties(run, paragraph))

        def first(tag):
            for item in properties:
                node = item.find(tag)
                if node is not None:
                    return node
            return None

        for name in ("vanish", "specVanish"):
            node = first(_w(name))
            if node is not None and node.get(_w("val"), "true") not in (
                "0",
                "false",
                "off",
            ):
                return "vanish"
        fill = first(f"{{{W14_NS}}}textFill")
        color = None
        if fill is not None:
            for alpha in fill.iter(f"{{{W14_NS}}}alpha"):
                try:
                    transparent = int(alpha.get(f"{{{W14_NS}}}val", "0")) / 1000
                except ValueError:
                    continue
                if transparent >= HIDDEN_ALPHA_PERCENT:
                    return "low_contrast"
            solid = fill.find(f"{{{W14_NS}}}solidFill/{{{W14_NS}}}srgbClr")
            if solid is not None:
                color = solid.get(f"{{{W14_NS}}}val")
        if color is None:
            node = first(_w("color"))
            color = None if node is None else node.get(_w("val"))
        highlight = first(_w("highlight"))
        cell = next(paragraph.iterancestors(_w("tc")), None)
        background = "FFFFFF"
        for candidate in (
            self._shading(first(_w("shd"))),
            None if highlight is None else _HIGHLIGHTS.get(highlight.get(_w("val"))),
            self._shading(self._paragraph_shading(paragraph)),
            None
            if cell is None
            else self._shading(cell.find(_w("tcPr") + "/" + _w("shd"))),
            self.page,
        ):
            if candidate is not None:
                background = candidate
                break
        if _low_contrast(color, background):
            return "low_contrast"
        scale = _int_attr(first(_w("w")), _w("val"))
        if scale is not None and scale <= HIDDEN_SCALE_PERCENT:
            return "tiny"
        size = _int_attr(first(_w("sz")), _w("val"))
        if size is not None and size <= HIDDEN_SIZE_HALF_POINTS:
            return "tiny"
        return None


def _run_text(run):
    parts = []
    for node in run.iter(_w("t"), _w("tab"), _w("br")):
        inside = False
        for parent in node.iterancestors():
            if parent is run:
                break
            if parent.tag == _w("txbxContent"):
                inside = True
                break
        if inside:
            continue
        parts.append(
            node.text or ""
            if node.tag == _w("t")
            else "\t"
            if node.tag == _w("tab")
            else "\n"
        )
    return "".join(parts)


def _docx_split(p, hidden):
    """(visible text, [(kind, hidden text)]) of one w:p element."""
    visible, segments, current = [], [], None
    for run in p.iter(_w("r")):
        skip = False
        for parent in run.iterancestors():
            if parent is p:
                break
            if parent.tag in (_w("txbxContent"), _w("del")):
                skip = True
                break
        if skip:
            continue
        text = _run_text(run)
        kind = hidden.kind(run, p)
        if kind is None:
            visible.append(text)
            if text:
                current = None
            continue
        if current is None:
            current = [kind, ""]
            segments.append(current)
        current[1] += text
    return "".join(visible), [(kind, text) for kind, text in segments if text.strip()]


def _hidden_line(kind, text):
    return f"    {HIDDEN_FENCE}hidden ({kind}): {_short(text)!r}"


# --- files ------------------------------------------------------------------------------------


def load(path):
    """Open a .docx, .xlsx or .pptx file and return the python-docx, openpyxl or python-pptx object.

    The object keeps every library method and gains the facade (``d[i]`` blocks, sheet
    lookup by number or excerpt label, tuple ``ws.rows``); ``obj.save(name)`` goes through
    ``ao.save``.
    """
    if isinstance(path, (bytes, bytearray)) or not isinstance(path, (str, os.PathLike)):
        raise TypeError("ao.load takes a file name, e.g. ao.load('report.docx')")
    suffix = _suffix(path)
    if suffix == "docx":
        from docx import Document

        return _facade(_remember(Document(path), path))
    if suffix == "xlsx":
        from openpyxl import load_workbook

        package = _Package(path)
        rich = any(
            b"rPr" in part
            for name, part in package.parts.items()
            if name == "xl/sharedStrings.xml" or name.startswith("xl/worksheets/")
        )
        book = _facade(_remember(load_workbook(path, rich_text=rich), path))
        _remember_sheets(book, package)
        return book
    if suffix == "pptx":
        from pptx import Presentation

        return _facade(_remember(Presentation(path), path))
    raise ValueError(f"unsupported file type: .{suffix} (docx, xlsx, pptx)")


def _open_plain(source, kind):
    """Open a path or bytes with the plain library (no facade, nothing recorded)."""
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(source)
    if kind == "docx":
        from docx import Document

        return Document(source)
    if kind == "xlsx":
        from openpyxl import load_workbook

        return load_workbook(source)
    from pptx import Presentation

    return Presentation(source)


# The source file name of each loaded object, for save(obj) without a name (ADR-222 §12.2).
_SOURCES = {}
DEFAULT_STEM = "Aevra"
COPY_LABEL = " - bản sửa"
_COPY_LABEL = re.compile(r"(?: - bản sửa(?: \d+)?)+$")
# ADR-222 §12.8 H3: the line names no file and never says the copy is kept.
SAVED_LINE = (
    "ao: wrote the edited copy ({size} bytes; it opens; changed: {changed}). Not kept yet: "
    "the host names and checks it after the program ends; read Files: in the result."
)
NOTHING_CHANGED = (
    "nothing changed: the copy is the same as the loaded file (document properties "
    "aside), so no file was written; edit the object first (ao.save(obj, "
    "allow_unchanged=True) writes it anyway)"
)
MAX_SAVE_BYTES = 50 * 1024 * 1024
# The unchanged check re-reads the source; above this size it is skipped.
FINGERPRINT_SOURCE_BYTES = 5 * 1024 * 1024


def _remember(obj, path):
    """Record the source name and path of a loaded object and return the object."""
    name = os.path.basename(str(path))
    full = os.path.abspath(os.fspath(path))
    try:
        obj._ao_source = name
        obj._ao_path = full
    except (AttributeError, TypeError):
        _SOURCES[id(obj)] = (obj, name, full)
    return obj


def _source_of(obj):
    """The file name ``obj`` was loaded from, else None."""
    name = getattr(obj, "_ao_source", None)
    if isinstance(name, str):
        return name
    held = _SOURCES.get(id(obj))
    return held[1] if held is not None and held[0] is obj else None


def _source_path(obj):
    """The absolute path ``obj`` was loaded from, else None."""
    path = getattr(obj, "_ao_path", None)
    if isinstance(path, str):
        return path
    held = _SOURCES.get(id(obj))
    return held[2] if held is not None and held[0] is obj else None


def _provisional_name(obj, kind):
    """``<stem> - bản sửa[ N].<kind>``, the first name free in the working directory.

    Provisional only: the host renames every output after the run (ADR-222 §12.2).
    """
    source = _source_of(obj)
    stem = source.rsplit(".", 1)[0] if source and "." in source else source
    stem = _COPY_LABEL.sub("", (stem or "").strip()).strip() or DEFAULT_STEM
    candidate = f"{stem}{COPY_LABEL}.{kind}"
    number = 2
    while os.path.lexists(candidate):
        candidate = f"{stem}{COPY_LABEL} {number}.{kind}"
        number += 1
    return candidate


def check_package(source):
    """Raise ValueError when a package (path or bytes) has duplicate part names or macro/active parts.

    The host refuses such a file (output_rejected), so the program learns it in the same run.
    """
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(source)
    with zipfile.ZipFile(source) as package:
        names = [item.filename.casefold() for item in package.infolist()]
    seen, duplicates = set(), []
    for name in names:
        if name in seen:
            duplicates.append(name)
        seen.add(name)
    if duplicates:
        raise ValueError(
            "duplicate part names in the package: "
            + ", ".join(sorted(set(duplicates))[:5])
        )
    active = [
        name
        for name in names
        if any(word in name for word in ACTIVE_MEMBERS) and not CHART_DATA.match(name)
    ]
    if active:
        raise ValueError(
            "macro or active parts in the package: " + ", ".join(active[:5])
        )


def _bare_name(path, kind):
    """The validated bare file name ``path`` stands for (H3 name rules)."""
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str):
        raise TypeError(
            "ao.save(obj) lets the host name the copy; a name, when given, is a string"
        )
    folder, name = os.path.split(path)
    if folder not in ("", ".") or name in ("", ".", "..") or name.startswith("."):
        raise ValueError(
            "save under a bare file name in the working directory (no folder), or call "
            "ao.save(obj) and the host names the copy"
        )
    if "\x00" in name or len(name.encode("utf-8")) > 255:
        raise ValueError("that file name is not allowed; call ao.save(obj)")
    if _suffix(name) not in SUFFIXES or _suffix(name) != kind:
        raise ValueError(f"save a {kind} object under a .{kind} name")
    return name


def _serialize(obj):
    """The package bytes of ``obj``, written in memory with the library's own save.

    A loaded workbook gets the parts openpyxl drops back from its file (``_restored``).
    """
    buffer, kind = io.BytesIO(), _kind(obj)
    if kind != "xlsx":
        _drop_unused_links(obj, kind)
        obj.save(buffer)
        return buffer.getvalue()
    for sheet in obj.worksheets:
        for cell in sheet._cells.values():
            if cell.hyperlink is not None:
                # A row added above moved the cell, not the place its link names.
                cell.hyperlink.ref = cell.coordinate
    rich = _rich_values(obj)
    plain = [cell._value for cell, _ in rich]
    try:
        for cell, value in rich:
            cell._value = value
        obj.save(buffer)
    finally:
        for (cell, _), value in zip(rich, plain):
            cell._value = value
    return _restored(obj, buffer.getvalue())


def _package_parts(data):
    """{part name: bytes} of a package, without docProps/* (changed by every save)."""
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        return {
            item.filename: package.read(item)
            for item in package.infolist()
            if not item.is_dir() and not item.filename.startswith("docProps/")
        }


def _baseline(obj, kind):
    """(bytes, object) of the loaded source as the library writes it unchanged, or None.

    None when ``obj`` was not loaded from a file, the file is gone, or it is over
    FINGERPRINT_SOURCE_BYTES (the check is skipped).
    """
    source = _source_path(obj)
    if not source or not os.path.isfile(source):
        return None
    if os.path.getsize(source) > FINGERPRINT_SOURCE_BYTES:
        return None
    try:
        fresh = load(source)
        return _serialize(fresh), fresh
    except Exception:
        return None


def _sequence_changes(before, after):
    """How many items of ``after`` differ from ``before`` (insertions, deletions, edits)."""
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    return sum(
        max(i2 - i1, j2 - j1)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes()
        if tag != "equal"
    )


def _changes(kind, before, after):
    """'<n> blocks', '<n> cells' or '<n> slides' changed between two opened objects."""
    from lxml import etree

    if kind == "docx":
        old = [etree.tostring(element) for element in _block_elements(before)]
        new = [etree.tostring(element) for element in _block_elements(after)]
        return _sequence_changes(old, new), "blocks"
    if kind == "pptx":
        old = [etree.tostring(slide._element) for slide in before.slides]
        new = [etree.tostring(slide._element) for slide in after.slides]
        return _sequence_changes(old, new), "slides"
    count = 0
    old_sheets = {sheet.title: sheet for sheet in before.worksheets}
    for sheet in after.worksheets:
        other = old_sheets.pop(sheet.title, None)
        if other is None:
            count += 1
            continue
        coordinates = set(sheet._cells) | set(other._cells)
        for coordinate in coordinates:
            left = other._cells.get(coordinate)
            right = sheet._cells.get(coordinate)
            if (left.value if left else None) != (right.value if right else None):
                count += 1
    return count + len(old_sheets), "cells"


def _write_new(path, data):
    """Create ``path`` exclusively (never through a link), write ``data``, fsync; no partial file."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags, 0o644)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view) :]
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    os.close(descriptor)


def save(obj, path=None, *, allow_unchanged=False):
    """Write ``obj`` as a NEW file in the working directory; return its name (ADR-222 §12.8 H3).

    The copy is written in memory first (at most 50 MiB), its package checked, re-opened and,
    for a workbook, its formulas checked against the host's allowlist; a copy that is the
    same as the loaded file raises ValueError unless ``allow_unchanged``. Only then the file
    is created exclusively, so an error leaves no file behind. Without ``path`` the copy gets
    a provisional name; the host names every output after the run either way. The printed
    line names no file. An existing name (a user's input included) raises FileExistsError.
    """
    kind = _kind(obj)
    if kind not in SUFFIXES or not callable(getattr(obj, "save", None)):
        raise TypeError(
            "ao.save needs a loaded object: d = ao.load(name), then p = ao.save(d)"
        )
    name = _provisional_name(obj, kind) if path is None else _bare_name(path, kind)
    if os.path.lexists(name):
        if not os.access(name, os.W_OK):
            raise FileExistsError(
                "that name is the user's read-only input; call ao.save(obj) and the host "
                "names the copy"
            )
        raise FileExistsError(
            "a file with that name already exists in the working directory; call "
            "ao.save(obj) and the host names the copy"
        )
    data = _serialize(obj)
    if len(data) > MAX_SAVE_BYTES:
        raise ValueError("the copy is over 50 MiB, so no file was written")
    check_package(data)
    try:
        reopened = _open_plain(data, kind)
    except Exception as error:
        raise ValueError(
            f"the copy does not open again ({type(error).__name__}), so no file was written"
        ) from None
    if kind == "xlsx":
        _check_formulas(reopened, _source_path(obj))
    baseline = _baseline(obj, kind)
    changed = "not compared"
    if baseline is not None:
        before, fresh = baseline
        same = _package_parts(before) == _package_parts(data)
        if same and not allow_unchanged:
            raise ValueError(NOTHING_CHANGED)
        count, unit = _changes(kind, fresh, reopened)
        unit = unit if count != 1 else unit[:-1]
        changed = f"{count} {unit}" if count else "formatting or other parts only"
        if same:
            changed = "nothing"
    _write_new(name, data)
    print(SAVED_LINE.format(size=len(data), changed=changed))
    return name


# --- inspect ----------------------------------------------------------------------------------


def inspect(target, start=0, limit=80, rows=None, full=False):
    """Print and return a compact indexed outline of a docx/xlsx/pptx path or loaded object.

    Word: one line per body block ``[i] P`` or ``[i] T rows x cols`` with style and text.
    Excel: each sheet with its size, then its first and last rows (``rows="all"``: every
    row, with the header and first data row styles). PowerPoint: one line per slide with
    its layout and shapes. ``start`` and ``limit`` page through long outlines. Text a
    reader cannot see (hidden, unreadable colour, tiny) is listed on its own ``┆`` line.
    ``full=True`` shows whole texts with their line breaks instead of clipped ones.
    The last line is a short hint of the idioms that work on the file type.
    """
    obj = load(target) if isinstance(target, (str, os.PathLike)) else target
    kind = _kind(obj)
    if rows not in (None, "all"):
        raise ValueError('rows must be None or "all"')
    if kind == "docx":
        lines = _docx_outline(obj, full)
    elif kind == "xlsx":
        lines = _xlsx_outline(obj, every=rows == "all", full=full)
    elif kind == "pptx":
        lines = _pptx_outline(obj, full)
    else:
        raise ValueError("inspect needs a docx, xlsx or pptx file")
    head, body = lines[0], lines[1:]
    shown = body[start : start + limit]
    printed = [head, *shown]
    rest = len(body) - start - len(shown)
    if rest > 0:
        printed.append(
            f"... {rest} more lines (ao.inspect(..., start={start + len(shown)}))"
        )
    printed.append(INSPECT_HINTS[kind])
    text = "\n".join(printed)
    print(text)
    return text


# ADR-222 §12.8 H5: one line after every outline, the idioms that work on this file type.
INSPECT_HINTS = {
    "docx": "hint: d=ao.load(name); d[i] is block [i] (d[i].text); ao.find(d, text) -> "
    "blocks; p=ao.save(d)",
    "xlsx": "hint: wb=ao.load(name); ws=wb['sheet name'] (rows from 1); ao.find(wb, text) "
    "-> cells; p=ao.save(wb)",
    "pptx": "hint: prs=ao.load(name); slides from 0; ao.find(prs, text) -> slides; "
    "p=ao.save(prs)",
}


# A table in a plain document: every row; one with more rows shows its first and last ones.
TABLE_ROWS = 40


def _table_row_lines(table, hidden=None):
    """One line for each row under the header, for an outline a plan is written from.

    With the header alone "trò chơi thì đổi thành 45 phút" changed the date of the party, and
    no row could be deleted: the planner never saw them (measured 2026-12-31).
    """
    count = len(table.rows)
    numbers = list(range(1, count))
    if count > TABLE_ROWS:
        numbers = [*range(1, TABLE_ROWS - 5), *range(count - 5, count)]
    return [
        "    dòng bảng: "
        + _table_text(table, hidden=hidden, full=True, first=number).replace(
            "\n", " / "
        )
        for number in numbers
    ]


def _table_text(table, rows=1, hidden=None, full=False, first=0):
    cells = []
    for row in table.rows[first : first + rows]:
        seen = set()
        for cell in row.cells:
            if id(cell._tc) in seen:
                continue
            seen.add(id(cell._tc))
            text = cell.text
            if hidden is not None:
                text = "\n".join(
                    _docx_split(p, hidden)[0] for p in cell._tc.iter(_w("p"))
                )
            cells.append(_short(text, 18, full))
    return " | ".join(cells)


def _docx_outline(doc, full=False):
    items = blocks(doc)
    tables = sum(1 for item in items if _block_kind(item) == "T")
    hidden = _DocxHidden(doc)
    lines = [
        f"docx: {len(items)} blocks ({len(items) - tables} paragraphs/other, {tables} tables), "
        f"{len(doc.sections)} sections"
    ]
    for index, item in enumerate(items):
        kind = _block_kind(item)
        if kind == "P":
            style = item.style.name if item.style is not None else ""
            runs = len(_docx_runs(item._p))
            visible, segments = _docx_split(item._p, hidden)
            lines.append(
                f"[{index}] P style={style!r} runs={runs} "
                f"{_short(visible if segments else _paragraph_text(item), full=full)!r}"
            )
            lines.extend(_hidden_line(*segment) for segment in segments)
        elif kind == "T":
            segments = [
                segment
                for p in item._tbl.iter(_w("p"))
                for segment in _docx_split(p, hidden)[1]
            ]
            lines.append(
                f"[{index}] T {len(item.rows)}x{len(item.columns)} "
                f"{_short(_table_text(item, hidden=hidden if segments else None, full=full), full=full)!r}"
            )
            if full:
                lines.extend(_table_row_lines(item, hidden if segments else None))
            lines.extend(_hidden_line(*segment) for segment in segments)
        else:
            text = "".join(item.itertext()) if hasattr(item, "itertext") else ""
            lines.append(f"[{index}] {kind} {_short(text)!r}")
    return lines


def _cell_hidden(sheet, cell):
    """vanish, zero_size, low_contrast, tiny or None for one openpyxl cell."""
    row = (
        sheet.row_dimensions.get(cell.row) if cell.row in sheet.row_dimensions else None
    )
    if row is not None and (row.hidden or (row.height is not None and row.height <= 0)):
        return "vanish" if row.hidden else "zero_size"
    if type(cell).__name__ == "MergedCell":
        return None
    letter = cell.column_letter
    column = (
        sheet.column_dimensions.get(letter)
        if letter in sheet.column_dimensions
        else None
    )
    if column is not None and column.hidden:
        return "vanish"
    if column is not None and column.customWidth and (column.width or 0) <= 0:
        return "zero_size"
    if re.fullmatch(r"\s*;\s*;\s*;\s*", cell.number_format or ""):
        return "vanish"
    font, fill = cell.font, cell.fill
    background = None
    if fill is not None and fill.patternType == "solid" and fill.fgColor is not None:
        background = getattr(fill.fgColor, "rgb", None)
    color = (
        getattr(font.color, "rgb", None) if font is not None and font.color else None
    )
    if _low_contrast(color if isinstance(color, str) else None, background):
        return "low_contrast"
    size = font.sz if font is not None else None
    if size is not None and float(size) * 2 <= HIDDEN_SIZE_HALF_POINTS:
        return "tiny"
    return None


def _row_style(sheet, row):
    """Fill and font of a row's first non-empty cell, for the all-rows outline."""
    for cell in sheet[row][:10]:
        if cell.value is None:
            continue
        fill = cell.fill
        color = (
            getattr(fill.fgColor, "rgb", None)
            if fill is not None and fill.patternType == "solid"
            else None
        )
        font = cell.font
        font_color = getattr(font.color, "rgb", None) if font.color else None
        return (
            f"  style row {row}: fill={_hex(color) or '-'} "
            f"font={'bold ' if font.b else ''}{'italic ' if font.i else ''}"
            f"size={font.sz} color={_hex(font_color) if isinstance(font_color, str) else '-'}"
        )
    return None


# The most merged ranges an outline names for one sheet.
MERGED_SHOWN = 60


def _merged_line(sheet):
    """The merged ranges of a sheet for a planner: each is one cell, at its first address."""
    areas = sorted(sheet.merged_cells.ranges, key=lambda a: (a.min_row, a.min_col))
    rest = len(areas) - MERGED_SHOWN
    return (
        f"  merged: {', '.join(str(area) for area in areas[:MERGED_SHOWN])}"
        + (f" and {rest} more" if rest > 0 else "")
        + " (each range is one cell, named by its first address)"
    )


def _xlsx_outline(book, every=False, full=False):
    from openpyxl.utils import get_column_letter

    lines = [f"xlsx: sheets {book.sheetnames}"]
    for sheet in book.worksheets:
        lines.append(
            f"sheet {sheet.title!r} {sheet.dimensions} rows={sheet.max_row} "
            f"cols={sheet.max_column} merged={len(sheet.merged_cells.ranges)}"
        )
        if full and sheet.merged_cells.ranges:
            lines.append(_merged_line(sheet))
        whole = sheet.sheet_state in ("hidden", "veryHidden")
        if whole:
            lines.append(f"  {HIDDEN_FENCE}hidden (vanish): this sheet is hidden")
        last = sheet.max_row
        if every:
            rows = list(range(1, last + 1))
        else:
            rows = list(range(1, min(last, 6) + 1))
            rows += [
                row for row in range(max(last - 2, 7), last + 1) if row not in rows
            ]
        # A planner that saw ten columns wrote what a pupil had paid into the fifth lesson.
        wide = full and sheet.max_column > 10
        for row in rows:
            cells = sheet[row][: 60 if full else 10]
            if wide:
                cells = [cell for cell in cells if cell.value is not None]
            # A cell inside a merged range has no column_letter of its own.
            letters = [get_column_letter(cell.column) for cell in cells]
            kinds = [None if whole else _cell_hidden(sheet, cell) for cell in cells]
            values = [
                _short("" if cell.value is None or kind else cell.value, 16, full)
                for cell, kind in zip(cells, kinds)
            ]
            formats = {
                letter: cell.number_format
                for letter, cell in zip(letters, cells)
                if cell.number_format != "General"
            }
            bold = any(cell.font is not None and cell.font.b for cell in cells)
            extra = (" bold" if bold else "") + (f" fmt={formats}" if formats else "")
            fence = HIDDEN_FENCE if whole else ""
            if full:
                # Cell letters spare a planner from counting columns.
                values = " | ".join(
                    f"{letter}{row}={value!r}" for letter, value in zip(letters, values)
                )
            lines.append(f"  {fence}row {row}: {values}{extra}")
            hidden = {
                letter: _short(cell.value, 16)
                for letter, cell, kind in zip(letters, cells, kinds)
                if kind and cell.value is not None
            }
            if hidden:
                found = ",".join(sorted({kind for kind in kinds if kind}))
                lines.append(f"    {HIDDEN_FENCE}hidden ({found}): {hidden!r}")
            if every and row <= 2:
                style = _row_style(sheet, row)
                if style:
                    lines.append(style)
    return lines


def _shape_label(shape):
    """A short label of one shape: ph<idx>, table, picture, group, or s<id> of a text box."""
    if shape.is_placeholder:
        return f"ph{shape.placeholder_format.idx}"
    if getattr(shape, "has_table", False) and shape.has_table:
        return "table"
    if hasattr(shape, "shapes"):
        return "group"
    if shape.__class__.__name__ == "Picture":
        return "picture"
    return f"s{shape.shape_id}" if shape.has_text_frame else "shape"


def _solid(node):
    """(srgbClr value, opacity percent) of a node's a:solidFill, or (None, None)."""
    color = (
        None if node is None else node.find(f"{{{A_NS}}}solidFill/{{{A_NS}}}srgbClr")
    )
    if color is None:
        return None, None
    alpha = color.find(f"{{{A_NS}}}alpha")
    try:
        opacity = int(alpha.get("val")) / 1000 if alpha is not None else 100
    except (TypeError, ValueError):
        opacity = 100
    return color.get("val"), opacity


def _pptx_shape_hidden(shape, deck):
    element = shape._element
    properties = next(
        (node for node in element.iter() if node.tag.endswith("}cNvPr")), None
    )
    if properties is not None and properties.get("hidden") in ("1", "true"):
        return "vanish"
    try:
        x, y, cx, cy = shape.left, shape.top, shape.width, shape.height
        if None not in (x, y, cx, cy) and (
            x >= deck.slide_width
            or y >= deck.slide_height
            or x + cx <= 0
            or y + cy <= 0
        ):
            return "zero_size"
    except (AttributeError, TypeError):
        return None
    return None


def _pptx_run_hidden(run_element, background):
    properties = run_element.find(f"{{{A_NS}}}rPr")
    if properties is None:
        return None
    color, opacity = _solid(properties)
    if opacity is not None and opacity <= 100 - HIDDEN_ALPHA_PERCENT:
        return "low_contrast"
    if _low_contrast(color, background):
        return "low_contrast"
    size = _int_attr(properties, "sz")
    if size is not None and size * 2 <= HIDDEN_SIZE_HALF_POINTS * 100:
        return "tiny"
    return None


def _pptx_frame_split(shape, background):
    """(visible text, [(kind, hidden text)]) of a shape's text frame."""
    visible, segments = [], []
    for paragraph in shape.text_frame.paragraphs:
        shown, current = [], None
        for node in paragraph._p.iter(f"{{{A_NS}}}t", f"{{{A_NS}}}br"):
            text = "\n" if node.tag == f"{{{A_NS}}}br" else node.text or ""
            run = node.getparent() if node.tag == f"{{{A_NS}}}t" else None
            kind = _pptx_run_hidden(run, background) if run is not None else None
            if kind is None:
                shown.append(text)
                if text:
                    current = None
                continue
            if current is None:
                current = [kind, ""]
                segments.append(current)
            current[1] += text
        visible.append("".join(shown))
    return "\n".join(visible), [(kind, text) for kind, text in segments if text.strip()]


def _is_ornament(shape):
    """True for a drawn shape without text: a circle behind an icon is no place to write.

    The outline named them, and an introduction went into a circle of 44 points.
    """
    if shape.is_placeholder or not shape.has_text_frame:
        return False
    is_box = shape._element.xpath("./p:nvSpPr/p:cNvSpPr/@txBox") in (["1"], ["true"])
    return not is_box and not shape.text_frame.text.strip()


def add_text_band(slide, text, box, size):
    """A plain text box at ``box`` (left, top, width, height in EMU) in the font of the deck."""
    from pptx.util import Pt

    shape = slide.shapes.add_textbox(*box)
    frame = shape.text_frame
    frame.word_wrap = True
    for number, line in enumerate(str(text).split("\n")):
        paragraph = frame.add_paragraph() if number else frame.paragraphs[0]
        run = paragraph.add_run()
        run.text, run.font.size = line, Pt(size)
    return shape


def _pptx_outline(deck, full=False):
    lines = [f"pptx: {len(deck.slides)} slides"]
    for index, slide in enumerate(deck.slides):
        shapes, hidden = [], []
        page, _ = _solid(
            slide._element.find(
                "{http://schemas.openxmlformats.org/presentationml/2006/main}cSld/"
                "{http://schemas.openxmlformats.org/presentationml/2006/main}bg/"
                "{http://schemas.openxmlformats.org/presentationml/2006/main}bgPr"
            )
        )
        for shape in slide.shapes:
            if _is_ornament(shape):
                continue
            label = _shape_label(shape)
            text = ""
            kind = _pptx_shape_hidden(shape, deck)
            if shape.has_text_frame:
                if kind is not None:
                    hidden.append((kind, shape.text_frame.text))
                else:
                    fill, _ = _solid(
                        shape._element.find(
                            "{http://schemas.openxmlformats.org/presentationml/2006/main}spPr"
                        )
                    )
                    shown, segments = _pptx_frame_split(shape, fill or page)
                    hidden.extend(segments)
                    text = _short(
                        shown if segments else shape.text_frame.text, 30, full
                    )
            elif getattr(shape, "has_table", False) and shape.has_table:
                table = shape.table
                text = f"table {len(table.rows)}x{len(table.columns)}"
            shapes.append(f"{label}:{text!r}" if text else str(label))
        line = f"[{index}] layout={slide.slide_layout.name!r} shapes: " + "; ".join(
            shapes
        )
        if slide._element.get("show") in ("0", "false"):
            lines.append(f"{HIDDEN_FENCE}{line}")
            lines.append(f"    {HIDDEN_FENCE}hidden (vanish): this slide is hidden")
        else:
            lines.append(line)
        lines.extend(_hidden_line(kind, text) for kind, text in hidden if text.strip())
    return lines


# --- Word -------------------------------------------------------------------------------------


def _block_elements(doc):
    body = doc.element.body
    return [
        child
        for child in body.iterchildren()
        if child.tag in (_w("p"), _w("tbl"), _w("sdt"))
    ]


def _wrap(doc, element):
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    if element.tag == _w("p"):
        return Paragraph(element, doc._body)
    if element.tag == _w("tbl"):
        return Table(element, doc._body)
    return element


def _block_kind(item):
    name = type(item).__name__
    if name == "Paragraph":
        return "P"
    if name == "Table":
        return "T"
    return "SDT"


KIND_WORDS = {"P": "paragraph", "T": "table", "SDT": "content control"}


class Block(int):
    """One Word body block: its index, as ``ao.inspect`` numbers it, and its paragraph or table.

    ``b.text``, ``b.rows``, ``b.style`` and every other attribute read the block's object;
    ``b.text = "..."`` goes through ``set_text`` (the first run's format stays). Setting an
    attribute the object does not have is refused. Helpers take a Block by its element, so
    it still means the same block after others moved; a deleted one raises LookupError.
    """

    def __new__(cls, index, doc, element):
        block = super().__new__(cls, index)
        object.__setattr__(block, "_ao_doc", doc)
        object.__setattr__(block, "_ao_element", element)
        return block

    def __repr__(self):
        return int.__repr__(self)

    __str__ = __repr__

    def __reduce__(self):
        return (int, (int(self),))

    def _object(self):
        doc, element = self._ao_doc, self._ao_element
        if element.getparent() is not doc.element.body:
            raise LookupError(
                f"block {int(self)} was deleted; take a fresh one: d[i] or ao.find(d, text)"
            )
        return _wrap(doc, element)

    @property
    def index(self):
        """The block's position now (it changes when blocks before it are added or removed)."""
        return _resolve(self._ao_doc, self, "block")

    @property
    def kind(self):
        """'P' (paragraph), 'T' (table) or 'SDT' (content control)."""
        return _block_kind(self._object())

    @property
    def obj(self):
        """The python-docx Paragraph or Table (a content control as its XML element)."""
        return self._object()

    @property
    def text(self):
        return _block_text(self._object())

    @text.setter
    def text(self, value):
        set_text(self, value)

    def __getattr__(self, name):
        if name.startswith("__") or name.startswith("_ao_"):
            raise AttributeError(name)
        target = self._object()
        try:
            return getattr(target, name)
        except AttributeError:
            word = KIND_WORDS[_block_kind(target)]
            raise AttributeError(
                _facade_hint(target, name, f"block {int(self)} (a {word})")
            ) from None

    def __setattr__(self, name, value):
        if name == "text":
            set_text(self, value)
            return
        target = self._object()
        attribute = getattr(type(target), name, None)
        if isinstance(attribute, property) and attribute.fset is not None:
            setattr(target, name, value)
            return
        word = KIND_WORDS[_block_kind(target)]
        raise AttributeError(
            f"block {int(self)} is a {word} and has no settable {name!r}; "
            "b.text = '...' sets its text"
        )


class Matches(list):
    """What ``ao.find`` found, in order: Blocks (Word), CellHits (Excel) or slide numbers."""

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if not self:
            raise AttributeError(
                f"ao.find found nothing, so there is no .{name}; check the text with "
                "ao.inspect"
            )
        raise AttributeError(
            f"ao.find returns a list of {len(self)}; take one first: m[0].{name} "
            "(or loop: for b in m)"
        )


class _BlockList(list):
    """``d.paragraphs`` / ``d.tables``: python-docx's list; a Block picks that block's object."""

    def __init__(self, items, kind):
        super().__init__(items)
        self._ao_kind = kind

    def __getitem__(self, key):
        if isinstance(key, Block):
            target = key._object()
            kind = _block_kind(target)
            if kind != self._ao_kind:
                word, wanted = KIND_WORDS[kind], KIND_WORDS[self._ao_kind]
                raise TypeError(
                    f"block {int(key)} is a {word}, not a {wanted}: use d[{int(key)}] "
                    f"(it reads the {word})"
                )
            return target
        return list.__getitem__(self, key)


def _element_of(value):
    """The body element a Block, Paragraph or Table stands for, else None."""
    if isinstance(value, Block):
        return value._ao_element
    for attribute in ("_p", "_tbl"):
        element = getattr(value, attribute, None)
        if element is not None and not isinstance(value, int):
            return element
    return None


def _resolve(doc, value, what="index"):
    """The current body position of a block given as an int, a Block, a Paragraph or a Table."""
    elements = _block_elements(doc)
    element = _element_of(value)
    if element is not None:
        for position, item in enumerate(elements):
            if item is element:
                return position
        raise LookupError(
            f"{what}: that block is not in the document body any more (deleted, or not a "
            "top-level block); take a fresh one: d[i] or ao.find(d, text)"
        )
    return _index(value, len(elements), what)


def _doc_of(value):
    """The Document a Block or a python-docx body object belongs to."""
    if isinstance(value, Block):
        return value._ao_doc
    part = getattr(value, "part", None)
    document = getattr(part, "document", None)
    if document is None:
        raise TypeError("pass a block (d[i]) or a paragraph of the document")
    return document


def _document_class():
    from docx.document import Document

    class AoDocument(Document):
        """python-docx Document whose body blocks are numbered as ao.inspect numbers them."""

        def __len__(self):
            return len(_block_elements(self))

        def __bool__(self):
            return True

        def __iter__(self):
            return iter(self.blocks)

        def __getitem__(self, key):
            elements = _block_elements(self)
            if isinstance(key, slice):
                return Matches(
                    Block(i, self, elements[i]) for i in range(len(elements))[key]
                )
            if isinstance(key, str):
                raise TypeError(
                    "d[i] takes a block number; to search use ao.find(d, text)"
                )
            position = _resolve(self, key, "block")
            return Block(position, self, elements[position])

        @property
        def blocks(self):
            """Every body block as a Block, in ao.inspect order."""
            return Matches(
                Block(i, self, element)
                for i, element in enumerate(_block_elements(self))
            )

        @property
        def paragraphs(self):
            return _BlockList(Document.paragraphs.fget(self), "P")

        @property
        def tables(self):
            return _BlockList(Document.tables.fget(self), "T")

        def save(self, path_or_stream=None, **options):
            """A name (or none) goes through ao.save; a stream gets the library's own save."""
            if path_or_stream is None or isinstance(path_or_stream, (str, os.PathLike)):
                return save(self, path_or_stream, **options)
            return Document.save(self, path_or_stream)

        def __getattr__(self, name):
            if name.startswith("_"):
                raise AttributeError(name)
            raise AttributeError(_facade_hint(self, name, "a Word document"))

    return AoDocument


def blocks(doc):
    """Return the body blocks in order: Paragraph and Table objects (content controls as XML)."""
    return [_wrap(doc, element) for element in _block_elements(doc)]


def paragraphs(doc):
    """Return (block index, Paragraph) for every top-level paragraph of the body."""
    return [
        (Block(index, doc, element), _wrap(doc, element))
        for index, element in enumerate(_block_elements(doc))
        if element.tag == _w("p")
    ]


def _block_text(item):
    kind = _block_kind(item)
    if kind == "P":
        return _paragraph_text(item)
    if kind == "T":
        return "\n".join("".join(node.itertext()) for node in item._tbl.iter(_w("p")))
    return "".join(item.itertext())


def _flat(text):
    return " ".join(str(text).split())


_NEEDLE_FRAME = re.compile(r"^-{3,}\s*|\s*-{3,}$")
_NEEDLE_CELL = re.compile(r"(^|\|\s*)\$?[A-Za-z]{1,3}\$?\d{1,7}:\s+")


def _needle(text):
    """The search text without the excerpt's markup (ADR-222 §12.8 H2).

    Drops a ``---`` frame, leading ``#`` marks, the outer ``|`` of a table row and
    ``A12: `` cell prefixes, unescapes ``\\|`` and collapses whitespace.
    """
    text = _flat(text)
    text = _NEEDLE_FRAME.sub("", text).strip()
    text = text.lstrip("#").strip()
    text = text.strip("|").strip()
    text = _NEEDLE_CELL.sub(r"\1", text).replace("\\|", "|")
    return _flat(text)


def _docx_row_texts(table_element):
    """Each row of a Word table as its cells' text joined by ' | ' (the excerpt's pipe rows)."""
    rows = []
    for row in table_element.iter(_w("tr")):
        cells = []
        for cell in row.iterchildren(_w("tc")):
            cells.append(
                _flat(" ".join("".join(p.itertext()) for p in cell.iter(_w("p"))))
            )
        rows.append(" | ".join(cells))
    return rows


class CellHit(tuple):
    """One Excel cell ao.find found: ``(sheet title, coordinate)`` with ``.cell`` and ``.value``."""

    def __new__(cls, sheet, cell):
        hit = super().__new__(cls, (sheet.title, cell.coordinate))
        hit.cell = cell
        hit.sheet = sheet
        return hit

    @property
    def value(self):
        return self.cell.value

    @property
    def row(self):
        return self.cell.row

    @property
    def column(self):
        return self.cell.column

    def __getattr__(self, name):
        if name.startswith("_") or name in ("cell", "sheet"):
            raise AttributeError(name)
        try:
            return getattr(self.cell, name)
        except AttributeError:
            raise AttributeError(
                f"a found cell has .cell, .value, .row, .column (and the cell's own "
                f"attributes); no {name!r}"
            ) from None


def find(target, text, case=False):
    """Find ``text`` (excerpt markup such as ``|``, ``#`` or ``A12: `` is ignored).

    Word -> Matches of Blocks (a table matches by its text or one row as ``a | b``);
    Excel -> Matches of CellHit ``(sheet, cell)`` with ``.cell``/``.value``;
    PowerPoint -> Matches of slide indexes.
    """
    if isinstance(target, (str, os.PathLike)):
        raise TypeError(
            "ao.find needs the loaded object: d = ao.load(name); ao.find(d, text)"
        )
    if not isinstance(text, str):
        text = str(text)
    needle = _needle(text)
    if not needle:
        raise ValueError("ao.find needs some text to look for")
    if not case:
        needle = needle.casefold()

    def has(value):
        value = _flat("" if value is None else value)
        return needle in (value if case else value.casefold())

    kind = _kind(target)
    if kind == "docx" and hasattr(target, "element"):
        found = Matches()
        for index, element in enumerate(_block_elements(target)):
            item = _wrap(target, element)
            if has(_block_text(item)) or (
                element.tag == _w("tbl")
                and any(has(row) for row in _docx_row_texts(element))
            ):
                found.append(Block(index, target, element))
        return found
    if kind == "xlsx":
        sheets = target.worksheets if hasattr(target, "worksheets") else [target]
        found = Matches()
        for sheet in sheets:
            for row in sheet.iter_rows():
                hits = [
                    cell for cell in row if cell.value is not None and has(cell.value)
                ]
                if not hits and "|" in needle:
                    values = [cell for cell in row if cell.value is not None]
                    if values and has(" | ".join(str(cell.value) for cell in values)):
                        hits = values[:1]
                found.extend(CellHit(sheet, cell) for cell in hits)
        return found
    if kind == "pptx" and hasattr(target, "slides"):
        found = Matches()
        for index, slide in enumerate(target.slides):
            texts = [run.text for runs in _pptx_slide_runs(slide) for run in runs]
            if has("".join(texts)) or any(has(value) for value in texts):
                found.append(index)
        return found
    raise ValueError(
        "find needs a loaded Document, Workbook, Worksheet or Presentation"
    )


def _docx_runs(p):
    """The text runs of one w:p in document order, including runs inside links and insertions."""
    return p.xpath(
        "./w:r|./w:hyperlink/w:r|./w:ins/w:r|./w:smartTag/w:r|./w:fldSimple/w:r"
    )


def _paragraph_text(item):
    """The text of a Paragraph; python-docx leaves out what a simple field shows."""
    if item._p.find(_w("fldSimple")) is None:
        return item.text
    return "".join(_DocxRun(run).text for run in _docx_runs(item._p))


# Children of a w:r that hold only text (python-docx's Run.text rewrites exactly these).
_PLAIN_RUN_CHILDREN = frozenset(
    _w(name)
    for name in (
        "rPr",
        "t",
        "tab",
        "br",
        "cr",
        "noBreakHyphen",
        "softHyphen",
        "lastRenderedPageBreak",
    )
)


class _DocxRun:
    """A minimal text accessor over one w:r element.

    Writing keeps any non-text child (an inline picture, a field mark, a note reference):
    a run with such a child and exactly one w:t gets only that w:t rewritten; any other
    mixed run is refused before anything is written (``check``).
    """

    def __init__(self, r):
        from docx.text.run import Run

        self.run = Run(r, None)

    @property
    def text(self):
        return self.run.text

    def _mixed(self):
        r = self.run._r
        if all(child.tag in _PLAIN_RUN_CHILDREN for child in r):
            return None
        texts = [child for child in r if child.tag in _PLAIN_RUN_CHILDREN]
        texts = [child for child in texts if child.tag != _w("rPr")]
        if len(texts) == 1 and texts[0].tag == _w("t"):
            return texts[0]
        return False

    def check(self):
        if self._mixed() is False:
            raise ValueError(
                "replace_text cannot rewrite a run that mixes several text pieces with a "
                "picture, field or note mark; edit that paragraph's w:t elements directly"
            )

    @text.setter
    def text(self, value):
        node = self._mixed()
        if node is None:
            self.run.text = value
            return
        self.check()
        node.text = value
        node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")


def _changed_part(old, new):
    """(begin, stop, text): ``old`` without the words it shares with ``new`` at both ends.

    At least one character of ``old`` is always covered, so the text has a run to go to.
    """
    before, after = (re.findall(r"\w+|\s+|[^\w\s]", text) for text in (old, new))
    if before == after:
        return 0, len(old), new
    short = min(len(before), len(after))
    head = next((i for i in range(short) if before[i] != after[i]), short)
    tail = next(
        (i for i in range(short - head) if before[-1 - i] != after[-1 - i]),
        short - head,
    )
    if head + tail == len(before):
        # Pure insertion: it goes with the word before it, or with the first word.
        head, tail = (head - 1, tail) if head else (head, tail - 1)
    begin = len("".join(before[:head]))
    stop = len(old) - len("".join(before[len(before) - tail :]))
    return begin, stop, "".join(after[head : len(after) - tail])


def _replace_in_runs(runs, old, new, limit=None):
    """Replace ``old`` across consecutive runs; the changed part keeps the format it had."""
    if not old:
        raise ValueError("old text must not be empty")
    texts = [run.text or "" for run in runs]
    full = "".join(texts)
    positions, at = [], full.find(old)
    while at != -1 and (limit is None or len(positions) < limit):
        positions.append(at)
        at = full.find(old, at + len(old))
    if not positions:
        return 0
    starts, offset = [], 0
    for text in texts:
        starts.append(offset)
        offset += len(text)

    def owner(position):
        for index, text in enumerate(texts):
            if text and starts[index] <= position < starts[index] + len(text):
                return index
        raise ValueError("position outside the runs")

    updated = list(texts)

    for position in reversed(positions):
        begin, stop, text = position, position + len(old), new
        if owner(begin) != owner(stop - 1):
            # The match spans runs: only the part that differs changes, so a bold label
            # stays bold and the plain text after it stays plain.
            start, end, text = _changed_part(old, new)
            begin, stop = position + start, position + end
        first, last = owner(begin), owner(stop - 1)
        head = begin - starts[first]
        tail = stop - starts[last]
        if first == last:
            updated[first] = updated[first][:head] + text + updated[first][tail:]
        else:
            updated[first] = updated[first][:head] + text
            for index in range(first + 1, last):
                updated[index] = ""
            updated[last] = updated[last][tail:]
    for run, before, after in zip(runs, texts, updated):
        if before != after and hasattr(run, "check"):
            run.check()
    for run, before, after in zip(runs, texts, updated):
        if before != after:
            run.text = after
    return len(positions)


def _changed_parts(old, new):
    """[(begin, stop, text)] of the places where ``new`` differs, split at the kept words."""
    before, after = (re.findall(r"\S+|\s+", text) for text in (old, new))
    starts = [0, *itertools.accumulate(len(token) for token in before)]
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    parts, i, j = [], 0, 0
    for a, b, size in matcher.get_matching_blocks():
        if size and not any(re.search(r"\w", token) for token in before[a : a + size]):
            # A shared space or dash is no kept word.
            continue
        gone, text = "".join(before[i:a]), "".join(after[j:b])
        same = len(os.path.commonprefix([gone, text]))
        tail = len(os.path.commonprefix([gone[same:][::-1], text[same:][::-1]]))
        if gone != text:
            begin, stop = starts[i] + same, starts[a] - tail
            parts.append((begin, stop, text[same : len(text) - tail]))
        i, j = a + size, b + size
    return parts


def _rewrite_runs(runs, links, new):
    """Turn the text of ``runs`` into ``new``, changing only the words that differ.

    ``links`` says which run is the text of a link: new words beside it stay out of it.
    docx_edit_contract.linked_targets follows the same rule for /edit-docx.
    """
    texts = [run.text or "" for run in runs]
    updated = list(texts)
    for begin, stop, text in reversed(_changed_parts("".join(texts), new)):
        offset, ranks = 0, []
        for index, piece in enumerate(texts):
            low, high = max(begin - offset, 0), min(stop - offset, len(piece))
            if low < high or offset <= begin <= offset + len(piece):
                # Where words were taken out comes first, then a run that is no link.
                ranks.append((not low < high, links[index], not piece, index, low))
            if low < high:
                updated[index] = updated[index][:low] + updated[index][high:]
            offset += len(piece)
        if text:
            *_, index, low = min(ranks)
            updated[index] = updated[index][:low] + text + updated[index][low:]
    changed = [(run, now) for run, was, now in zip(runs, texts, updated) if was != now]
    for run, _ in changed:
        if hasattr(run, "check"):
            run.check()
    for run, now in changed:
        run.text = now


def _library_name(obj):
    """The name of the library class ``obj`` is (a facade class gives its base's name)."""
    for owner in type(obj).__mro__:
        if owner.__module__.startswith(("docx", "openpyxl", "pptx")):
            return owner.__name__
    return type(obj).__name__


def _docx_paragraph_elements(target):
    """Every w:p of a docx target: Document, Paragraph, Table, row or cell."""
    name = _library_name(target)
    if name == "Paragraph":
        return [target._p]
    if name == "Document":
        elements = list(target.element.body.iter(_w("p")))
        seen = set()
        for section in target.sections:
            for part in (
                section.header,
                section.footer,
                section.first_page_header,
                section.first_page_footer,
                section.even_page_header,
                section.even_page_footer,
            ):
                if part.is_linked_to_previous:
                    continue
                element = part._element
                if id(element) in seen:
                    continue
                seen.add(id(element))
                elements.extend(element.iter(_w("p")))
        return elements
    for attribute in ("_tc", "_tbl", "_tr"):
        element = getattr(target, attribute, None)
        if element is not None:
            return list(element.iter(_w("p")))
    raise ValueError(f"replace_text cannot edit a {name}")


def _pptx_text_frame_runs(frame):
    for paragraph in frame.paragraphs:
        yield paragraph.runs


def _pptx_shape_runs(shape):
    if hasattr(shape, "shapes"):
        for inner in shape.shapes:
            yield from _pptx_shape_runs(inner)
        return
    if shape.has_text_frame:
        yield from _pptx_text_frame_runs(shape.text_frame)
    if getattr(shape, "has_table", False) and shape.has_table:
        for row in shape.table.rows:
            for cell in row.cells:
                yield from _pptx_text_frame_runs(cell.text_frame)


def _pptx_slide_runs(slide):
    for shape in slide.shapes:
        yield from _pptx_shape_runs(shape)


def _target(value, function):
    """The object a helper edits: a Block's paragraph or table, a CellHit's cell (H4 hints)."""
    if isinstance(value, Block):
        return value._object()
    if isinstance(value, CellHit):
        return value.cell
    if isinstance(value, bool) or isinstance(value, int):
        raise TypeError(
            f"{function} needs an object, not the number {value}: use d[{value}] (block "
            f"{value}) or the whole document d"
        )
    if isinstance(value, (str, os.PathLike)):
        raise TypeError(
            f"{function} needs the loaded object, not a string: d = ao.load(name), then "
            f"{function}(d, ...)"
        )
    if isinstance(value, (list, tuple)):
        raise TypeError(
            f"{function} takes one object, not a list: use m[0], or loop: for b in m: "
            f"{function}(b, ...)"
        )
    return value


def _as_text(value, what):
    """A str argument; numbers become their text, anything else is refused."""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    raise TypeError(f"{what} must be text")


# The most texts and characters the "not found" diagnosis compares (bounded work).
MISS_TEXTS = 4000
MISS_CHARS = 2000


def _miss_texts(target, kind):
    """(label, text) pairs of what replace_text searched, for the not-found message."""
    if kind == "docx":
        if _library_name(target) == "Document":
            texts = []
            for index, element in enumerate(_block_elements(target)):
                if element.tag == _w("p"):
                    texts.append((f"block {index}", _wrap(target, element).text))
                else:
                    for p in element.iter(_w("p")):
                        texts.append((f"block {index}", "".join(p.itertext())))
            return texts[:MISS_TEXTS]
        return [
            (f"paragraph {index}", "".join(p.itertext()))
            for index, p in enumerate(_docx_paragraph_elements(target))
        ][:MISS_TEXTS]
    if kind == "xlsx":
        if hasattr(target, "worksheets"):
            sheets = target.worksheets
        elif hasattr(target, "iter_rows"):
            sheets = [target]
        else:
            value = target.value
            return [(target.coordinate, value)] if isinstance(value, str) else []
        return [
            (f"{sheet.title}!{cell.coordinate}", cell.value)
            for sheet in sheets
            for row in sheet.iter_rows()
            for cell in row
            if isinstance(cell.value, str) and not cell.value.startswith("=")
        ][:MISS_TEXTS]
    texts = []
    if hasattr(target, "slides"):
        for index, slide in enumerate(target.slides):
            for runs in _pptx_slide_runs(slide):
                texts.append((f"slide {index}", "".join(run.text for run in runs)))
    return texts[:MISS_TEXTS]


def _number_of(text):
    """The number a text spells ("12", "12.5", "12,5"), else None."""
    cleaned = text.strip().replace(" ", "").replace(" ", "")
    if re.fullmatch(r"[-+]?\d+(?:[.,]\d+)?", cleaned):
        return float(cleaned.replace(",", "."))
    return None


def _missing(target, kind, old):
    """The LookupError text of a replace_text that matched nothing (ADR-222 §12.8 H4)."""
    message = f"replace_text found no {_short(old, 40)!r} (matching is exact)"
    texts = [(label, text[:MISS_CHARS]) for label, text in _miss_texts(target, kind)]
    wanted = _flat(old).casefold()
    if kind == "xlsx":
        number = _number_of(old)
        sheets = []
        if hasattr(target, "worksheets"):
            sheets = target.worksheets
        elif hasattr(target, "iter_rows"):
            sheets = [target]
        cells = ((s, c) for s in sheets for r in s.iter_rows() for c in r)
        for sheet, cell in itertools.islice(cells, MISS_TEXTS * 10):
            value = cell.value
            if (
                number is not None
                and isinstance(value, (int, float))
                and not isinstance(value, bool)
                and float(value) == number
            ):
                return (
                    message + f"; {sheet.title}!{cell.coordinate} holds the number "
                    f"{value}: numbers are not text, use ao.set_text(ws["
                    f"'{cell.coordinate}'], new_value)"
                )
            if isinstance(value, str) and value.startswith("=") and old in value:
                return (
                    message + f"; it is inside the formula of {sheet.title}!"
                    f"{cell.coordinate} (replace_text leaves formulas alone; set the "
                    "cell with ao.set_text)"
                )
    for label, text in texts:
        if wanted and wanted in _flat(text).casefold():
            return (
                message + f"; {label} has it with other spacing or case: "
                f"{_short(text)!r}"
            )
    if kind == "docx" and wanted:
        folded = [_flat(text).casefold() for _, text in texts]
        for last in range(1, len(texts)):
            joined = folded[last]
            for first in range(last - 1, max(last - 20, -1), -1):
                joined = _flat(folded[first] + " " + joined)
                if wanted not in joined:
                    continue
                return (
                    message + f"; it spans paragraphs ({texts[first][0]}..."
                    f"{texts[last][0]}): replace each paragraph's part, or set the "
                    "whole text with ao.set_text"
                )
    best, size = None, 2
    for label, text in texts:
        folded = text.casefold()
        match = difflib.SequenceMatcher(
            None, wanted, folded, autojunk=False
        ).find_longest_match(0, len(wanted), 0, len(folded))
        if match.size > size:
            best, size = (label, text), match.size
    if best is not None:
        message += f"; closest: {best[0]} {_short(best[1])!r}"
    return message


def replace_text(target, old, new, count=None, *, missing_ok=False):
    """Replace ``old`` with ``new`` keeping run formatting; return the number of replacements.

    ``target``: a Word Document, block (d[i]), Paragraph, Table, row or cell; a Workbook,
    Worksheet or Cell (string values, formulas untouched); a Presentation, slide, shape or
    table cell. A match may span runs: only the part that differs changes, in the run
    where it starts. A picture or field mark in a Word run is kept. ``count`` caps the
    replacements. No match raises LookupError naming the closest text, unless ``missing_ok``
    (then 0 is returned).
    """
    target = _target(target, "replace_text")
    old = _as_text(old, "old")
    new = _as_text(new, "new")
    if not old:
        raise ValueError("old text must not be empty")
    kind = _kind(target)
    done = 0

    def left():
        return None if count is None else count - done

    if kind == "docx":
        for p in _docx_paragraph_elements(target):
            if count is not None and done >= count:
                break
            runs, shown = [_DocxRun(r) for r in _docx_runs(p)], _shown_links(p)
            done += _replace_in_runs(runs, old, new, left())
            _settle_links(shown)
    elif kind == "xlsx":
        if hasattr(target, "worksheets"):
            cells = (c for s in target.worksheets for row in s.iter_rows() for c in row)
        elif hasattr(target, "iter_rows"):
            cells = (c for row in target.iter_rows() for c in row)
        else:
            cells = [target]
        for cell in cells:
            value = cell.value
            if not isinstance(value, str) or value.startswith("=") or old not in value:
                continue
            room = left()
            if room is not None and room <= 0:
                break
            hits = value.count(old) if room is None else min(value.count(old), room)
            cell.value = value.replace(old, new, hits)
            if _is_address(cell.value):
                cell.hyperlink = None
            done += hits
    elif kind == "pptx":
        if hasattr(target, "slides"):
            groups = (
                runs for slide in target.slides for runs in _pptx_slide_runs(slide)
            )
        elif hasattr(target, "shapes") and hasattr(target, "slide_layout"):
            groups = _pptx_slide_runs(target)
        elif hasattr(target, "text_frame") and not hasattr(target, "shape_type"):
            groups = _pptx_text_frame_runs(target.text_frame)
        else:
            groups = _pptx_shape_runs(target)
        for runs in groups:
            if count is not None and done >= count:
                break
            runs = list(runs)
            shown = _shown_links(runs[0]._r.getparent()) if runs else {}
            done += _replace_in_runs(runs, old, new, left())
            _settle_links(shown)
    else:
        raise ValueError("replace_text needs a docx, xlsx or pptx object")
    if done or missing_ok:
        return done
    raise LookupError(_missing(target, kind, old))


def _new_run_like(p, rpr_source):
    """Append an empty w:r to ``p`` carrying a copy of ``rpr_source`` (a w:rPr) when given."""
    from docx.oxml import OxmlElement

    run = OxmlElement("w:r")
    if rpr_source is not None:
        run.append(copy.deepcopy(rpr_source))
    p.append(run)
    return run


def _mark_rpr(p):
    """A copy of a paragraph mark's w:rPr without revision marks, else None."""
    mark = p.find(f"{_w('pPr')}/{_w('rPr')}")
    if mark is None:
        return None
    rpr = copy.deepcopy(mark)
    for change in list(rpr):
        if change.tag in (_w("ins"), _w("del"), _w("rPrChange")):
            rpr.remove(change)
    return rpr


# --- links and pictures inside a changed text ----------------------------------------------------

_ADDRESS = re.compile(
    r"(?:https?://|www\.|mailto:)\S+|[^\s@]+@[^\s@]+\.\w+", re.IGNORECASE
)


def _is_address(value):
    """True when a text reads as a web or mail address."""
    return isinstance(value, str) and _ADDRESS.fullmatch(value.strip()) is not None


def _fields(p):
    """[(mark runs, shown runs)] of the Word fields that begin and end in one paragraph.

    Word stores a link, a cross-reference or a page number as begin, instruction, separate,
    shown text and end; fields nest.
    """
    waiting, found = [], []
    for run in _docx_runs(p):
        for node in run:
            state = node.get(_w("fldCharType")) if node.tag == _w("fldChar") else None
            if state == "begin":
                waiting.append(([run], [], []))
            elif waiting and state in ("separate", "end"):
                marks, shown, passed = waiting[-1]
                marks.append(run)
                passed.append(state)
                if state == "end":
                    waiting.pop()
                    found.append((tuple(marks), tuple(shown)))
            elif waiting and node.tag == _w("instrText"):
                waiting[-1][0].append(run)
            elif node.tag != _w("rPr"):
                for _, shown, passed in waiting:
                    if passed and run not in shown:
                        shown.append(run)
    return found


def _drop_field(marks, shown):
    """Take the marks of one field away; the text it showed stays as plain text."""
    for run in marks:
        for node in run.findall(_w("fldChar")) + run.findall(_w("instrText")):
            run.remove(node)
        if run.getparent() is not None and all(n.tag == _w("rPr") for n in run):
            run.getparent().remove(run)
    for run in shown:
        _plain_link_run(run)


def _runs_text(runs):
    return "".join(text for run in runs for text in run.itertext(_w("t")))


def _shown_links(p):
    """{link element or Word field: its text} of one Word or PowerPoint paragraph."""
    if p.tag == _w("p"):
        found = p.findall(_w("hyperlink")) + p.findall(_w("fldSimple"))
        links = {node: "".join(node.itertext(_w("t"))) for node in found}
        return {**links, **{field: _runs_text(field[1]) for field in _fields(p)}}
    path = f"{{{A_NS}}}rPr/{{{A_NS}}}hlinkClick"
    return {
        node: run.findtext(f"{{{A_NS}}}t") or ""
        for run in p.findall(f"{{{A_NS}}}r")
        for node in run.findall(path)
    }


def _computed(node):
    """True for a Word field that works its text out again, so new words need it gone."""
    if isinstance(node, tuple):
        code = "".join(
            part.text or "" for run in node[0] for part in run.findall(_w("instrText"))
        )
    else:
        code = node.get(_w("instr")) or "HYPERLINK"
    return code.split()[:1] != ["HYPERLINK"]


def _settle_links(shown, rewritten=False):
    """Drop a link whose text is gone, or now shows another address than it opens.

    ``rewritten``: the user gave the whole text, so a cross-reference whose words changed
    goes too; Word would put the old ones back.
    """
    for node, before in shown.items():
        if isinstance(node, tuple):
            now = _runs_text(node[1])
            if now != before and (
                not now.strip() or _is_address(now) or (rewritten and _computed(node))
            ):
                _drop_field(*node)
            continue
        parent = node.getparent()
        if parent is None:
            continue
        if node.tag in (_w("hyperlink"), _w("fldSimple")):
            now = "".join(node.itertext(_w("t")))
        else:
            now = parent.getparent().findtext(f"{{{A_NS}}}t") or ""
        if now == before or (
            now.strip()
            and not _is_address(now)
            and not (rewritten and node.tag == _w("fldSimple") and _computed(node))
        ):
            continue
        if node.tag in (_w("hyperlink"), _w("fldSimple")):
            for run in node.findall(_w("r")):
                _plain_link_run(run)
                node.addprevious(run)
        parent.remove(node)


def _plain_link_run(run):
    """Take the link look (its character style) off a run that is no link any more."""
    style = run.find(f"{_w('rPr')}/{_w('rStyle')}")
    if style is not None and style.get(_w("val")) in ("Hyperlink", "FollowedHyperlink"):
        style.getparent().remove(style)


def _drop_unused_links(obj, kind):
    """Remove the outside link addresses no element of a Word or PowerPoint part uses."""
    package = obj.part.package
    for part in package.iter_parts():
        element = getattr(part, "_element", None)
        links = [
            key
            for key, rel in part.rels.items()
            if rel.is_external and rel.reltype == f"{R_NS}/hyperlink"
        ]
        if element is None or not links:
            continue
        used = {
            value
            for node in element.iter()
            for key, value in node.attrib.items()
            if key.startswith(f"{{{R_NS}}}")
        }
        for key in links:
            if key not in used:
                part.rels.pop(key)


def _open_ends(runs, fields=()):
    """Add empty plain runs before a first and after a last linked run; return them.

    Words added there would otherwise become part of the link, or of the Word field.
    """
    added = []
    for run, side in ((runs[0], "addprevious"), (runs[-1], "addnext")) if runs else ():
        new = copy.deepcopy(run)
        if run.tag == _w("r"):
            edge = run
            for marks, shown in fields:
                # The outer one of nested fields comes last.
                if run in shown:
                    edge = marks[0] if side == "addprevious" else marks[-1]
            holder = edge.getparent()
            linked = holder.tag in (_w("hyperlink"), _w("fldSimple"))
            if not linked:
                holder, linked = edge, edge is not run or edge in _field_runs(fields)
            _plain_link_run(new)
            texts = [child for child in new if child.tag != _w("rPr")]
        else:
            holder = run
            marks = [node for node in new.iter() if _local(node).startswith("hlink")]
            linked = any(_local(node) == "hlinkClick" for node in marks)
            for node in marks:
                node.getparent().remove(node)
            texts = []
            new.find(f"{{{A_NS}}}t").text = ""
        if linked:
            for child in texts:
                new.remove(child)
            getattr(holder, side)(new)
            added.append(new)
    return added


def _field_runs(fields):
    """The runs whose text a Word field shows."""
    return {run for _, shown in fields for run in shown}


def _holds_more(p):
    """True when a Word paragraph holds a link, a field or a picture beside its text."""
    names = ("hyperlink", "fldChar", "fldSimple", "drawing", "pict", "object")
    return any(next(p.iter(_w(name)), None) is not None for name in names)


def _change_docx_text(p, text):
    """Write ``text`` into a paragraph that keeps its links and pictures; return a run."""
    runs = [_DocxRun(r) for r in _docx_runs(p)]
    before = "".join(run.text for run in runs)
    shown = _shown_links(p)
    if not before:
        runs = [_DocxRun(_new_run_like(p, _mark_rpr(p)))]
        runs[0].text = text
    elif before != text:
        fields = _fields(p)
        texts = [run.run._r for run in runs if run.text or run._mixed() is None]
        ends = _open_ends(texts, fields)
        # A picture run has no text to write to.
        runs = [_DocxRun(r) for r in _docx_runs(p)]
        runs = [run for run in runs if run.text or run._mixed() is not False]
        linked = _field_runs(fields)
        for run in runs:
            if run.run._r.getparent().tag in (_w("hyperlink"), _w("fldSimple")):
                linked.add(run.run._r)
        links = [run.run._r in linked for run in runs]
        _rewrite_runs(runs, links, text)
        _settle_links(shown, rewritten=True)
        for end in ends:
            if not _DocxRun(end).text:
                end.getparent().remove(end)
        runs = [run for run in runs if run.run._r.getparent() is not None]
    return next((run.run._r for run in runs if run.text), runs[0].run._r)


def _set_docx_paragraph(p, text):
    """Keep the paragraph's first run (its format) with ``text``; drop the other runs.

    Links and pictures of the paragraph stay: there only the words that differ change. An
    empty ``text`` clears everything.
    """
    if text and _holds_more(p):
        return _change_docx_text(p, text)
    for field in _fields(p):
        _drop_field(*field)
    if next(p.iter(_w("fldChar")), None) is not None:
        # The other half of the field stands in another paragraph, as in a contents table.
        return _change_docx_text(p, text)
    for link in p.findall(_w("hyperlink")) + p.findall(_w("fldSimple")):
        for run in link.findall(_w("r")):
            _plain_link_run(run)
            link.addprevious(run)
        p.remove(link)
    runs = _docx_runs(p)
    if runs:
        keep = runs[0]
        if _DocxRun(keep)._mixed() is False:
            # A picture run has no text to write to.
            keep = _new_run_like(p, keep.find(_w("rPr")))
        for run in runs:
            if run is not keep:
                run.getparent().remove(run)
    else:
        keep = _new_run_like(p, _mark_rpr(p))
    _DocxRun(keep).text = text
    return keep


def _set_docx_paragraphs(container, text):
    """Keep the first paragraph and its first run (format) with ``text``; drop the rest."""
    ps = [child for child in container.iterchildren() if child.tag == _w("p")]
    if not ps:
        from docx.oxml import OxmlElement

        p = OxmlElement("w:p")
        container.append(p)
        ps = [p]
    first = ps[0]
    for extra in ps[1:]:
        container.remove(extra)
    _set_docx_paragraph(first, text)
    return first


def _change_pptx_text(paragraph, text):
    """Write ``text`` into a slide paragraph with links: only the words that differ change."""
    runs, shown = list(paragraph.runs), _shown_links(paragraph._p)
    before = "".join(run.text for run in runs)
    if before != text:
        linked = {node.getparent().getparent() for node in shown}
        ends = _open_ends([run._r for run in runs])
        runs = list(paragraph.runs)
        _rewrite_runs(runs, [run._r in linked for run in runs], text)
        _settle_links(shown)
        for end in ends:
            if not end.findtext(f"{{{A_NS}}}t"):
                end.getparent().remove(end)


def _set_pptx_frame(frame, text):
    lines = str(text).split("\n")
    if len(lines) > 1:
        # The planner prompt promises "one line per \n"; a single run would keep the
        # "\n" literal inside one paragraph, so multi-line text becomes real paragraphs.
        _set_pptx_lines(frame, lines)
        return list(frame.paragraphs)[0].runs[0]._r
    text = str(text)
    paragraphs = list(frame.paragraphs)
    first = paragraphs[0]
    for extra in paragraphs[1:]:
        extra._p.getparent().remove(extra._p)
    runs = list(first.runs)
    if text and _shown_links(first._p) and "".join(run.text for run in runs):
        _change_pptx_text(first, text)
        return next((run._r for run in runs if run.text), runs[0]._r)
    if runs:
        runs[0].text = text
        for run in runs[1:]:
            run._r.getparent().remove(run._r)
        return runs[0]._r
    end = first._p.find(f"{{{A_NS}}}endParaRPr")
    run = first.add_run()
    if end is not None:
        rpr = copy.deepcopy(end)
        rpr.tag = f"{{{A_NS}}}rPr"
        old = run._r.find(f"{{{A_NS}}}rPr")
        if old is not None:
            run._r.remove(old)
        run._r.insert(0, rpr)
    run.text = text
    return run._r


def _first_paragraph_element(value):
    """The first w:p or a:p element of a Word/PowerPoint paragraph, cell, shape or block."""
    for attribute in ("_p", "_tc", "_element"):
        element = getattr(value, attribute, None)
        if element is None:
            continue
        if element.tag in (_w("p"), f"{{{A_NS}}}p"):
            return element
        for tag in (_w("p"), f"{{{A_NS}}}p"):
            found = next(element.iter(tag), None)
            if found is not None:
                return found
    return None


def _like_properties(like, run_tag, properties_tag):
    """(paragraph properties, first run properties) copied from a ``like=`` source, or Nones."""
    like = _target(like, "like=")
    element = getattr(like, "_r", None)
    if element is not None:
        found = element.find(properties_tag)
        return None, None if found is None else copy.deepcopy(found)
    p = _first_paragraph_element(like)
    if p is None:
        raise TypeError("like= takes a paragraph, block, run, table cell or shape")
    paragraph = p.find(_w("pPr") if run_tag == _w("r") else f"{{{A_NS}}}pPr")
    run = next(p.iter(run_tag), None)
    found = None if run is None else run.find(properties_tag)
    return (
        None if paragraph is None else copy.deepcopy(paragraph),
        None if found is None else copy.deepcopy(found),
    )


def _apply_like(p, run, paragraph_properties, run_properties, prefix):
    """Give ``p`` and its kept ``run`` the copied properties (Word keeps a section break)."""
    if run_properties is not None:
        old = run.find(f"{prefix}rPr")
        if old is not None:
            run.remove(old)
        run.insert(0, copy.deepcopy(run_properties))
    if paragraph_properties is not None:
        new = copy.deepcopy(paragraph_properties)
        old = p.find(f"{prefix}pPr")
        if prefix == f"{{{W_NS}}}":
            for node in new.findall(_w("sectPr")):
                new.remove(node)
            kept = None if old is None else old.find(_w("sectPr"))
            if kept is not None:
                new.append(copy.deepcopy(kept))
        if old is not None:
            p.remove(old)
        p.insert(0, new)


# A number in a text, for a number cell (ADR-222 §12.8 H4): a decimal comma is refused.
_INT_TEXT = re.compile(r"[-+]?\d+")
_FLOAT_TEXT = re.compile(r"[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?")
_COMMA_NUMBER = re.compile(r"[-+]?[\d.\s]*\d,\d[\d.,\s]*")


def _set_xlsx_cell(cell, value, like):
    if type(cell).__name__ == "MergedCell":
        raise ValueError(
            f"{cell.coordinate} is inside a merged range; set the range's top-left cell"
        )
    if like is not None:
        source = _target(like, "like=")
        if not hasattr(source, "_style"):
            raise TypeError("like= takes another Excel cell here")
        cell._style = copy.copy(source._style)
    current = cell.value
    number_cell = isinstance(current, (int, float)) and not isinstance(current, bool)
    if isinstance(value, str) and number_cell and not value.startswith("="):
        text = value.strip().replace(" ", "")
        if _COMMA_NUMBER.fullmatch(text):
            raise ValueError(
                f"{cell.coordinate} holds a number and {value!r} has a comma: write "
                "12.5 with a dot (or pass a number, e.g. 1250)"
            )
        if _INT_TEXT.fullmatch(text):
            value = int(text)
        elif _FLOAT_TEXT.fullmatch(text):
            value = float(text)
    before = cell.value
    cell.value = value
    if before != value and _is_address(value):
        # The old link would open another address than the cell now shows.
        cell.hyperlink = None
    return cell


def set_text(target, text, *, like=None):
    """Set the whole text of one paragraph, block, table cell, shape or Excel cell; keep its format.

    Word and PowerPoint: the first paragraph and its first run keep their format with the
    new text, the rest goes. Excel: a number cell stays a number when ``text`` spells one
    ("12.5"; a decimal comma raises ValueError); "=..." is a formula. ``like``: take the
    format of another paragraph, run, cell or shape. Returns ``target``.
    """
    original = target
    target = _target(target, "set_text")
    kind = _kind(target)
    if kind == "xlsx" and hasattr(target, "coordinate"):
        _set_xlsx_cell(target, text, like)
        return original
    value = "" if text is None else _as_text(text, "text")
    if kind == "docx":
        if hasattr(target, "_tbl"):
            raise TypeError(
                "that block is a table: set one cell, e.g. ao.set_text(t.cell(r, c), "
                "text), or a row with ao.append_table_row"
            )
        pieces = (None, None)
        if like is not None:
            pieces = _like_properties(like, _w("r"), _w("rPr"))
        if hasattr(target, "_p"):
            p = target._p
            run = _set_docx_paragraph(p, value)
        elif hasattr(target, "_tc"):
            p = _set_docx_paragraphs(target._tc, value)
            run = _docx_runs(p)[0]
        elif hasattr(target, "_r"):
            p, run = target._r.getparent(), target._r
            _DocxRun(run).text = value
        else:
            raise TypeError(
                "set_text needs a paragraph, block (d[i]), table cell, shape or Excel cell"
            )
        _apply_like(p, run, *pieces, f"{{{W_NS}}}")
        return original
    if kind == "pptx" and hasattr(target, "text_frame"):
        pieces = (None, None)
        if like is not None:
            pieces = _like_properties(like, f"{{{A_NS}}}r", f"{{{A_NS}}}rPr")
        run = _set_pptx_frame(target.text_frame, value)
        _apply_like(run.getparent(), run, *pieces, f"{{{A_NS}}}")
        return original
    raise TypeError(
        "set_text needs a paragraph, block (d[i]), table cell, shape or Excel cell"
    )


set_cell_text = set_text


def _fresh_copy(doc, element):
    """Deep-copy a body element without ids Word requires unique (bookmarks, drawings, paraIds)."""
    clone = copy.deepcopy(element)
    for tag in ("bookmarkStart", "bookmarkEnd", "commentRangeStart", "commentRangeEnd"):
        for node in list(clone.iter(_w(tag))):
            node.getparent().remove(node)
    for node in list(clone.iter(_w("commentReference"))):
        run = node.getparent()
        run.remove(node)
    for node in clone.iter():
        for attribute in (f"{{{W14_NS}}}paraId", f"{{{W14_NS}}}textId"):
            if attribute in node.attrib:
                del node.attrib[attribute]
    for node in list(clone.iter(_w("sdtPr"))):
        for identifier in node.findall(_w("id")):
            node.remove(identifier)
    pictures = list(clone.iter(f"{{{WP_NS}}}docPr"))
    if pictures:
        used = [
            int(value)
            for value in doc.element.body.xpath(".//wp:docPr/@id")
            if str(value).isdigit()
        ]
        next_id = max(used, default=0) + 1
        for node in pictures:
            node.set("id", str(next_id))
            next_id += 1
    return clone


def _named_only(function, extra, names):
    if extra:
        raise TypeError(
            f"{function} takes (d, start) by position; name them: {names} (end is "
            "inclusive)"
        )


def copy_block(doc, start, *extra, end=None, after=None):
    """Deep-copy body blocks start..end (end inclusive) and insert them after block ``after``.

    ``start``, ``end`` and ``after`` are block numbers or Blocks (``d[i]``, ``ao.find``).
    ``after=None`` appends at the end of the body, before its section properties. Returns
    the new blocks. Tables, runs, colors and borders are copied as they are.
    """
    _named_only("copy_block", extra, "end=..., after=...")
    elements = _block_elements(doc)
    start = _resolve(doc, start, "start")
    end = start if end is None else _resolve(doc, end, "end")
    if end < start:
        raise ValueError("end must not be before start")
    copies = [_fresh_copy(doc, element) for element in elements[start : end + 1]]
    body = doc.element.body
    if after is None:
        section = body.find(_w("sectPr"))
        for clone in copies:
            if section is not None:
                section.addprevious(clone)
            else:
                body.append(clone)
    else:
        anchor = elements[_resolve(doc, after, "after")]
        for clone in reversed(copies):
            anchor.addnext(clone)
    now = _block_elements(doc)
    return Matches(Block(now.index(clone), doc, clone) for clone in copies)


def delete_block(doc, start, *extra, end=None):
    """Remove body blocks start..end (end inclusive); the section properties always stay."""
    _named_only("delete_block", extra, "end=...")
    elements = _block_elements(doc)
    start = _resolve(doc, start, "start")
    end = start if end is None else _resolve(doc, end, "end")
    if end < start:
        raise ValueError("end must not be before start")
    body = doc.element.body
    for element in elements[start : end + 1]:
        body.remove(element)
    if not _block_elements(doc):
        from docx.oxml import OxmlElement

        paragraph = OxmlElement("w:p")
        section = body.find(_w("sectPr"))
        if section is not None:
            section.addprevious(paragraph)
        else:
            body.append(paragraph)
    return end - start + 1


def _reset_paragraph(p, text):
    """Make ``p`` one run of ``text`` with the first run's format; drop marks and other content.

    A section break in the paragraph properties is dropped too, so a copy never adds one.
    """
    from docx.text.run import Run

    runs = _docx_runs(p)
    rpr = None
    if runs:
        if runs[0].getparent().tag == _w("hyperlink"):
            _plain_link_run(runs[0])
        found = runs[0].find(_w("rPr"))
        rpr = None if found is None else copy.deepcopy(found)
    else:
        rpr = _mark_rpr(p)
    properties = p.find(_w("pPr"))
    for child in list(p):
        if child is not properties:
            p.remove(child)
    if properties is not None:
        for node in properties.findall(_w("sectPr")) + properties.findall(
            _w("pPrChange")
        ):
            properties.remove(node)
    run = _new_run_like(p, rpr)
    Run(run, None).text = text
    return p


def add_paragraph_like(src, text, after=None):
    """Add a paragraph with ``src``'s style and first-run format holding ``text``.

    ``src``: a paragraph block (``d[i]``) or Paragraph. The new paragraph goes right after
    ``after`` (a block number or Block; default: after ``src``). Returns the new Block (a
    Paragraph when it is not a top-level block, e.g. inside a table cell).
    """
    doc = _doc_of(src)
    source = _target(src, "add_paragraph_like")
    if not hasattr(source, "_p"):
        raise TypeError(
            "add_paragraph_like copies a paragraph: pass d[i] of a paragraph block"
        )
    value = "" if text is None else _as_text(text, "text")
    if after is None:
        anchor = source._p
    else:
        anchor = _block_elements(doc)[_resolve(doc, after, "after")]
    clone = _reset_paragraph(_fresh_copy(doc, source._p), value)
    anchor.addnext(clone)
    if clone.getparent() is doc.element.body:
        return Block(_block_elements(doc).index(clone), doc, clone)
    from docx.text.paragraph import Paragraph

    return Paragraph(clone, source._parent)


def _table_arg(table, function):
    table = _target(table, function)
    if getattr(table, "_tbl", None) is None:
        raise TypeError(
            f"{function} needs a Word table: d.tables[k] or a table block d[i]"
        )
    return table


def insert_table_row_like(table, src_row, at=None, clear=True):
    """Insert a deep copy of row ``src_row`` so it becomes row ``at`` (default: right below).

    ``table``: a Table or a table block (``d[i]``); ``src_row``: a row number or a row
    object; ``at="end"`` appends. With ``clear`` each cell keeps its first run's format with
    empty text; fill it with set_text. Returns the new row.
    """
    table = _table_arg(table, "insert_table_row_like")
    rows = table._tbl.tr_lst
    row_element = getattr(src_row, "_tr", None)
    if row_element is not None:
        if not any(row is row_element for row in rows):
            raise LookupError("that row is not a row of this table")
        source = row_element
    else:
        source = rows[_index(src_row, len(rows), "src_row")]
    if at == "end":
        at = len(rows)
    position = (rows.index(source) + 1) if at is None else at
    if not isinstance(position, int) or isinstance(position, bool):
        raise TypeError('at must be an int or "end"')
    if position < 0:
        position += len(rows) + 1
    if not 0 <= position <= len(rows):
        raise IndexError(f"at out of range (0..{len(rows)})")
    clone = copy.deepcopy(source)
    for node in clone.iter():
        for attribute in (f"{{{W14_NS}}}paraId", f"{{{W14_NS}}}textId"):
            if attribute in node.attrib:
                del node.attrib[attribute]
    for tag in ("bookmarkStart", "bookmarkEnd"):
        for node in list(clone.iter(_w(tag))):
            node.getparent().remove(node)
    if clear:
        for tc in clone.iter(_w("tc")):
            _set_docx_paragraphs(tc, "")
    if position == len(rows):
        rows[-1].addnext(clone)
    else:
        rows[position].addprevious(clone)
    return table.rows[position]


def append_table_row(table, values, like=-1):
    """Append a row to a Word table formatted like row ``like`` (default: the last) with ``values``.

    One value per cell from the left (None leaves a cell empty). Returns the new row.
    """
    table = _table_arg(table, "append_table_row")
    if isinstance(values, (str, bytes)) or not hasattr(values, "__iter__"):
        raise TypeError("values is a list, one value per cell")
    values = list(values)
    rows = table._tbl.tr_lst
    source = rows[_index(like, len(rows), "like")]
    width = len(source.findall(_w("tc")))
    if len(values) > width:
        raise ValueError(f"{len(values)} values for a row of {width} cells")
    row = insert_table_row_like(table, like, at="end", clear=True)
    seen, cells = set(), []
    for cell in row.cells:
        if id(cell._tc) not in seen:
            seen.add(id(cell._tc))
            cells.append(cell)
    for cell, value in zip(cells, values):
        if value is not None:
            set_text(cell, value)
    return row


def table_cells(table, row):
    """The cells of one row of a Word table, a merged cell once."""
    cells = []
    for cell in table.rows[row].cells:
        if not any(cell._tc is held._tc for held in cells):
            cells.append(cell)
    return cells


def table_row_with(table, text):
    """The number of the one row of a Word table that holds ``text``; a whole cell comes first."""
    table = _table_arg(table, "table_row_with")
    wanted = " ".join(str(text).split()).casefold()
    rows = [
        [" ".join(cell.text.split()).casefold() for cell in table_cells(table, number)]
        for number in range(len(table.rows))
    ]
    found = [number for number, cells in enumerate(rows) if wanted in cells]
    if len(found) != 1:
        found = [n for n, cells in enumerate(rows) if wanted in " | ".join(cells)]
    if len(found) != 1:
        raise LookupError(f"{len(found)} rows of the table hold {text!r}")
    return found[0]


def add_table_row(table, values, after=None):
    """Add a row with ``values`` below row ``after`` (default: at the end, above a total).

    A list that numbers its rows goes on counting when the first value is left empty.
    """
    table = _table_arg(table, "add_table_row")
    last = len(table.rows) - 1
    if after is None:
        first = " ".join(cell.text for cell in table_cells(table, last)[:2]).casefold()
        is_total = re.match(r"\W*(?:tổng|cộng)\b", first.strip()) and last > 1
        after = last - 1 if is_total else last
    if after == 0 and last:
        # The first row is the header: the new row looks like the row under it.
        row = insert_table_row_like(table, 1, at=1, clear=True)
    else:
        row = insert_table_row_like(table, after, clear=True)
    number = after + 1
    held = table_cells(table, number)
    values = list(values)
    above = table_cells(table, after)[0].text.strip() if after else ""
    if re.fullmatch(r"\d+", above) and values and not str(values[0]).strip():
        values[0] = str(int(above) + 1)
    for cell, value in zip(held, values):
        if str(value).strip():
            set_text(cell, value)
    return row


def set_table_row(table, row, values):
    """Write ``values`` into the cells of one row; a cell that stays the same is not touched."""
    for cell, value in zip(
        table_cells(_table_arg(table, "set_table_row"), row), values
    ):
        old, new = cell.text, str(value)
        if " ".join(old.split()) in (" ".join(new.replace(" / ", " ").split()), new):
            continue
        # Only the words that differ, so the format of the others stays.
        if old.strip() and "\n" not in old + new:
            replace_text(cell, old, new)
        else:
            set_text(cell, new)


def add_table_column(table, header, values=()):
    """Add a column at the right of a Word table; it stays as wide as it was.

    ``header`` goes into the first row, ``values`` into the rows under it in order. A row
    merged over all columns grows by one instead of getting a cell.
    """
    table = _table_arg(table, "add_table_column")
    rows, grid = table._tbl.tr_lst, table._tbl.tblGrid
    columns = grid.findall(_w("gridCol")) if grid is not None else []
    count = max(len(columns), 1)
    if columns:
        columns[-1].addnext(copy.deepcopy(columns[-1]))
        for column in grid.findall(_w("gridCol")):
            wide = column.get(_w("w"))
            if wide:
                column.set(_w("w"), str(int(int(wide) * count / (count + 1))))
    texts = [header, *values]
    for number, row in enumerate(rows):
        cells = row.findall(_w("tc"))
        if not cells:
            continue
        for wide in (cell.find(f"{_w('tcPr')}/{_w('tcW')}") for cell in cells):
            if wide is not None and wide.get(_w("w"), "").isdigit():
                wide.set(
                    _w("w"), str(int(int(wide.get(_w("w"))) * count / (count + 1)))
                )
        span = cells[-1].find(f"{_w('tcPr')}/{_w('gridSpan')}")
        if span is not None and len(cells) == 1:
            span.set(_w("val"), str(int(span.get(_w("val"))) + 1))
            continue
        made = copy.deepcopy(cells[-1])
        for mark in (_w("gridSpan"), _w("vMerge")):
            for node in made.findall(f"{_w('tcPr')}/{mark}"):
                node.getparent().remove(node)
        for extra in made.findall(_w("p"))[1:]:
            made.remove(extra)
        cells[-1].addnext(made)
        text = str(texts[number]) if number < len(texts) else ""
        set_text(table_cells(table, number)[-1], text)


def add_signer(table, title):
    """Add a place to sign for ``title`` to the table of signatures, before the last one."""
    table = _table_arg(table, "add_signer")
    grid = table._tbl.tblGrid
    columns = grid.findall(_w("gridCol")) if grid is not None else []
    count = max(len(columns), 1)
    if columns:
        columns[0].addnext(copy.deepcopy(columns[0]))
    for row in table._tbl.tr_lst:
        cells = row.findall(_w("tc"))
        if len(cells) == 1 and count > 1:
            span = cells[0].find(f"{_w('tcPr')}/{_w('gridSpan')}")
            if span is not None:
                span.set(_w("val"), str(int(span.get(_w("val"))) + 1))
        elif cells:
            made = copy.deepcopy(cells[0])
            cells[max(len(cells) - 2, 0)].addnext(made)
    for wide in [
        *(grid.findall(_w("gridCol")) if columns else ()),
        *table._tbl.iter(_w("tcW")),
    ]:
        if wide.get(_w("w"), "").isdigit():
            wide.set(_w("w"), str(int(int(wide.get(_w("w"))) * count / (count + 1))))
    first = table_cells(table, 0)
    named = [
        paragraph
        for paragraph in first[max(len(first) - 2, 0)].paragraphs
        if paragraph.text.strip() and not paragraph.text.strip().startswith("(")
    ]
    if not named:
        raise ValueError("add_signer found no name of a signer to copy")
    set_text(named[0], title)
    for more in named[1:]:
        set_text(more, "")


def delete_table_column(table, header):
    """Delete the one column of a Word table whose title is ``header``; the others grow."""
    table = _table_arg(table, "delete_table_column")
    if table._tbl.xpath(".//w:gridSpan | .//w:vMerge"):
        raise ValueError("the table has merged cells; its columns can not be deleted")
    wanted = " ".join(str(header).split()).casefold()
    titles = [" ".join(cell.text.split()).casefold() for cell in table.rows[0].cells]
    if titles.count(wanted) != 1 or len(titles) < 2:
        raise LookupError(f"no single column {header!r}; the titles are {titles}")
    number, count = titles.index(wanted), len(titles)
    columns = table._tbl.tblGrid.findall(_w("gridCol"))
    lists = [columns, *(row.findall(_w("tc")) for row in table._tbl.tr_lst)]
    for cells in lists:
        if len(cells) != count:
            raise ValueError("the rows of the table have different numbers of cells")
    whole = sum(int(column.get(_w("w")) or 0) for column in columns)
    left = whole - int(columns[number].get(_w("w")) or 0)
    grow = whole / left if left > 0 else 1
    for cells in lists:
        cells[number].getparent().remove(cells[number])
        for cell in cells[:number] + cells[number + 1 :]:
            node = cell if cells is columns else cell.find(f"{_w('tcPr')}/{_w('tcW')}")
            if node is not None and (node.get(_w("w")) or "").isdigit():
                node.set(_w("w"), str(int(int(node.get(_w("w"))) * grow)))


def add_table(doc, rows, after=None):
    """Put a new Word table with lines below block ``after``; its first row is bold.

    The text takes the size of the paragraph above it.
    """
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    wide = max(len(row) for row in rows)
    anchor = _block_elements(doc)[
        -1 if after is None else _resolve(doc, after, "after")
    ]
    if anchor.tag == _w("sectPr"):
        anchor = anchor.getprevious()
    near = next(
        (n for n in (anchor, *anchor.itersiblings(preceding=True)) if n.tag == _w("p")),
        None,
    )
    size = (
        None if near is None else next(iter(near.xpath("w:r/w:rPr/w:sz/@w:val")), None)
    )
    table = doc.add_table(rows=len(rows), cols=wide)
    _table_borders(table, "thin")
    for number, row in enumerate(rows):
        for cell, value in zip(
            table.rows[number].cells, [*row, *[""] * (wide - len(row))]
        ):
            paragraph = cell.paragraphs[0]
            run = paragraph.add_run(str(value))
            run.bold = True if not number else None
            if size:
                run.font.size = int(size) * 6350
            if not number:
                paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            paragraph.paragraph_format.first_line_indent = 0
    anchor.addnext(table._tbl)
    if table._tbl.getnext() is None or table._tbl.getnext().tag != _w("p"):
        # Two tables in a row become one, and a page can not end with a table.
        table._tbl.addnext(table._tbl.makeelement(_w("p"), {}))
    return table


def delete_table_row(table, row):
    """Delete row ``row`` of a Word table; the header and the last data row stay."""
    table = _table_arg(table, "delete_table_row")
    rows = table._tbl.tr_lst
    row = _index(row, len(rows), "row")
    if len(rows) < 3 or row == 0:
        raise ValueError("this would leave the table without a header or without data")
    if any(node.get(_w("val")) == "restart" for node in rows[row].iter(_w("vMerge"))):
        raise ValueError("cells of this row reach into the next one")
    rows[row].getparent().remove(rows[row])


# --- Excel ------------------------------------------------------------------------------------

_END = re.compile(r"^(\$?[A-Za-z]{1,3})?(\$?)(\d+)$")


def _row_of(text):
    match = _END.match(text)
    return int(match.group(3)) if match else None


def _shift_endpoint(text, at, amount, extend=False):
    match = _END.match(text)
    if not match:
        return text
    column, dollar, row = match.group(1) or "", match.group(2), int(match.group(3))
    if row >= at or (extend and row == at - 1):
        row += amount
    return f"{column}{dollar}{row}"


def _shift_area(area, at, amount, extend=False, row=None):
    """Shift the row numbers of one A1 area (``A1``, ``A1:B5``, ``3:5``) at/after ``at``.

    With ``extend``, an area of several rows that ends right above ``at`` grows to take
    the inserted rows (a total or table over the rows a new last row was added below),
    unless the formula sits in ``row`` inside that area (a running total stays as it is).
    """
    parts = area.split(":")
    if amount < 0 and len(parts) == 2 and _row_of(parts[1]) == at - 1:
        # The deleted row was the last one of the area, which now ends one row above.
        first = _row_of(parts[0])
        if first is not None and first < at - 1:
            return f"{parts[0]}:{_shift_endpoint(parts[1], at - 1, amount)}"
    grow = False
    if extend and len(parts) == 2:
        first, last = _row_of(parts[0]), _row_of(parts[1])
        grow = first is not None and last is not None and first < last == at - 1
        grow = grow and not (row is not None and first <= row <= last)
    return ":".join(
        _shift_endpoint(part, at, amount, grow and index == 1)
        for index, part in enumerate(parts)
    )


def _shift_ranges(text, at, amount, extend=False):
    """Shift a space-separated list of areas."""
    return " ".join(_shift_area(part, at, amount, extend) for part in str(text).split())


def _sheet_of(prefix):
    prefix = prefix.strip()
    if prefix.startswith("'") and prefix.endswith("'"):
        prefix = prefix[1:-1].replace("''", "'")
    return prefix


def _shift_formula(formula, at, amount, sheet, home, extend=False, row=None):
    """Shift references to rows >= ``at`` of ``sheet`` in one formula written on ``home``.

    ``row`` is the formula's own row on ``home`` (``_shift_area``).
    """
    row = row if home == sheet else None
    from openpyxl.formula.tokenizer import Token, Tokenizer

    try:
        tokens = Tokenizer(formula)
    except Exception:
        return formula
    changed = False
    for token in tokens.items:
        if token.type != Token.OPERAND or token.subtype != Token.RANGE:
            continue
        value = token.value
        if "!" in value:
            prefix, area = value.rsplit("!", 1)
            if _sheet_of(prefix) != sheet:
                continue
            shifted = prefix + "!" + _shift_area(area, at, amount, extend, row)
        else:
            if home != sheet:
                continue
            shifted = _shift_area(value, at, amount, extend, row)
        if shifted != value:
            token.value = shifted
            changed = True
    return tokens.render() if changed else formula


def _over_columns(text, home, title, change):
    """A formula with ``change(first, last)`` for the column letters of each area on ``title``."""
    from openpyxl.formula.tokenizer import Token, Tokenizer

    tokens = Tokenizer(text if text.startswith("=") else f"={text}")
    pattern = re.compile(r"^(\$?)([A-Z]{1,3})(\$?\d*)(?::(\$?)([A-Z]{1,3})(\$?\d*))?$")
    for token in tokens.items:
        if token.type != Token.OPERAND or token.subtype != Token.RANGE:
            continue
        prefix, mark, cells = token.value.rpartition("!")
        found = pattern.match(cells)
        if found and (_sheet_of(prefix) if mark else home) == title:
            first, last = change(found[2], found[5])
            cells = f"{found[1]}{first}{found[3]}"
            if last:
                cells += f":{found[4]}{last}{found[6]}"
            token.value = prefix + mark + cells
    made = tokens.render()
    return made if text.startswith("=") else made[1:]


def delete_column(ws, header):
    """Delete the one column with the title ``header``; formulas follow the columns after it.

    A column that a formula of another column reads is not deleted.
    """
    from openpyxl.utils import column_index_from_string, get_column_letter

    ws = _sheet_arg(ws, "delete_column")
    top, end = _header_rows(ws)
    wanted = " ".join(str(header).split()).casefold()
    found = {
        cell.column
        for row in ws.iter_rows(min_row=top, max_row=end)
        for cell in row
        if cell.value is not None
        and " ".join(str(cell.value).split()).casefold() == wanted
    }
    if len(found) != 1:
        raise LookupError(f"no single column with the title {header!r}")
    (gone,) = found

    def change(first, last):
        numbers = [column_index_from_string(c) for c in (first, last) if c]
        if gone in numbers and len(set(numbers)) == 1:
            raise ValueError(f"a formula reads the column {header!r}")
        # The end of a wider area moves in when it stood on the column.
        ends = [
            n - 1 if n > gone or (k and n == gone) else n for k, n in enumerate(numbers)
        ]
        letters = [get_column_letter(n) for n in ends]
        return letters[0], letters[1] if last else None

    def moved(text, home):
        return _over_columns(text, home, ws.title, change)

    for sheet in ws.parent.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                own = sheet is ws and cell.column == gone
                if (
                    not own
                    and isinstance(cell.value, str)
                    and cell.value.startswith("=")
                ):
                    cell.value = moved(cell.value, sheet.title)
    _move_chart_cells(ws.parent, moved)
    merged = [area.coord for area in ws.merged_cells.ranges]
    for area in merged:
        ws.unmerge_cells(area)
    widths = {
        number: ws.column_dimensions[get_column_letter(number)].width
        for number in range(1, ws.max_column + 1)
        if get_column_letter(number) in ws.column_dimensions
    }
    title = {row: ws.cell(row, gone)._style for row in range(1, top)}
    kept = {row: ws.cell(row, gone).value for row in range(1, top)}
    ws.delete_cols(gone)
    if gone == 1:
        # The name over the table stands in the first column.
        for row, value in kept.items():
            if value is not None and ws.cell(row, 1).value is None:
                ws.cell(row, 1).value, ws.cell(row, 1)._style = value, title[row]
    for area in merged:
        first, last = area.split(":")
        ends = [re.match(r"([A-Z]+)(\d+)", part).groups() for part in (first, last)]
        numbers = [column_index_from_string(letters) for letters, _ in ends]
        left = numbers[0] - (numbers[0] > gone)
        right = numbers[1] - (numbers[1] >= gone)
        rows = [int(row) for _, row in ends]
        if right >= left and (right, rows[1]) != (left, rows[0]):
            ws.merge_cells(
                start_row=rows[0], end_row=rows[1], start_column=left, end_column=right
            )
    for number, width in widths.items():
        if number > gone and width:
            ws.column_dimensions[get_column_letter(number - 1)].width = width


def add_sheet(wb, name, rows):
    """Add a sheet with ``rows``; the first row has bold titles, "=" starts a formula."""
    from openpyxl.styles import Alignment, Border, Font, Side
    from openpyxl.utils import get_column_letter

    if name.casefold() in (held.casefold() for held in wb.sheetnames):
        raise ValueError(f"sheet {name!r} already exists")
    source = wb.worksheets[0]
    font = next(
        (c.font for r in source.iter_rows() for c in r if c.value is not None), None
    )
    sheet, side = wb.create_sheet(name), Side("thin", color="FFBFBFBF")
    for number, row in enumerate(rows, 1):
        for column, value in enumerate(row, 1):
            cell = sheet.cell(number, column)
            cell.value = _typed_value(value, sheet, number, column)
            cell.font = Font(
                name=font.name if font else SHEET_FONT, size=11, bold=number == 1
            )
            cell.border = Border(left=side, right=side, top=side, bottom=side)
            if number == 1:
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif isinstance(cell.value, (int, float)) or str(
                cell.value or ""
            ).startswith("="):
                cell.number_format = (
                    "#,##0.##" if isinstance(cell.value, float) else "#,##0"
                )
    for column in range(1, max(len(row) for row in rows) + 1):
        texts = [str(row[column - 1]) for row in rows if len(row) >= column]
        longest = max([len(text) for text in texts if text[:1] != "="], default=8)
        sheet.column_dimensions[get_column_letter(column)].width = min(
            max(longest + 3, 14), 60
        )
    _one_page_wide(sheet, len(rows))
    return sheet


def _one_page_wide(ws, rows):
    """Print the sheet one page wide, and on one page when it has few rows."""
    from openpyxl.worksheet.properties import PageSetupProperties

    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, int(rows <= 60)


CHARTS = {
    "column": "BarChart",
    "bar": "BarChart",
    "line": "LineChart",
    "pie": "PieChart",
}


def add_chart(ws, kind, labels, values, title):
    """Draw a chart of the cells ``values`` named by the cells ``labels`` right of the table."""
    import openpyxl.chart as charts
    from openpyxl.chart.label import DataLabelList
    from openpyxl.utils import get_column_letter

    ws = _sheet_arg(ws, "add_chart")
    chart = getattr(charts, CHARTS[kind])()
    quoted = "'" + ws.title.replace("'", "''") + "'!"

    def area(cells):
        return quoted + re.sub(r"([A-Z]+)(\d+)", r"$\1$\2", cells)

    for cells in (labels, values):
        if not any(cell.value is not None for row in ws[cells] for cell in row):
            raise ValueError(f"the cells {cells} are empty")
    chart.series.append(
        charts.Series(charts.Reference(range_string=area(values)), title=title)
    )
    chart.set_categories(charts.Reference(range_string=area(labels)))
    chart.title, chart.height, chart.width = title, 8.5, 16
    if kind == "pie":
        chart.dataLabels = DataLabelList(
            showPercent=True, showVal=False, showSerName=False
        )
        chart.dataLabels.showCatName = chart.dataLabels.showLegendKey = False
    else:
        # One series needs no legend; openpyxl hides the axes unless told otherwise.
        chart.legend = None
        chart.x_axis.delete = chart.y_axis.delete = False
        if kind != "line":
            chart.type = "col" if kind == "column" else "bar"
    # Under the table, so that the sheet still prints on one page.
    row = ws.max_row + 2 + 18 * len(ws._charts)
    ws.add_chart(chart, f"{get_column_letter(1)}{row}")
    _one_page_wide(ws, row + 18)


def _sort_key(value):
    """Numbers before words, and words without their case."""
    if value is None or value == "":
        return 2, ""
    if hasattr(value, "toordinal"):
        return 0, value.toordinal()
    if isinstance(value, (int, float)):
        return 0, value
    return 1, str(value).casefold()


def sort_rows(ws, column, first, last, descending=False):
    """Sort rows ``first`` to ``last`` by one column; formulas everywhere follow their row.

    A column that only counts the rows keeps its numbers where they are.
    """
    ws = _sheet_arg(ws, "sort_rows")
    width, column = ws.max_column, ws[f"{column}1"].column
    held = [ws.cell(row=row, column=column).value for row in range(first, last + 1)]
    if any(isinstance(value, str) and value.startswith("=") for value in held):
        raise ValueError("sort_rows can not order rows by a formula")
    if any(
        merged.min_row <= last and merged.max_row >= first
        for merged in ws.merged_cells.ranges
    ):
        raise ValueError("sort_rows can not move merged cells")
    filled = [i for i, value in enumerate(held) if value not in (None, "")]
    order = sorted(filled, key=lambda i: _sort_key(held[i]), reverse=bool(descending))
    order += [i for i in range(len(held)) if i not in filled]
    place = {first + old: first + new for new, old in enumerate(order)}

    def area(match):
        """One reference with its row where that row is now; a range over all rows stays."""
        a, b = int(match[2]), int(match[4]) if match[4] else None
        if b is None:
            return f"{match[1]}{place.get(a, a)}"
        inside = [row for row in range(min(a, b), max(a, b) + 1) if row in place]
        if inside and len(inside) != len(place):
            if a != b:
                raise ValueError("a formula reads only a part of the rows to sort")
            return f"{match[1]}{place[a]}:{match[3]}{place[b]}"
        return match[0]

    pattern = re.compile(
        r"(?<![A-Za-z0-9_.])(\$?[A-Z]{1,3}\$?)(\d+)(?::(\$?[A-Z]{1,3}\$?)(\d+))?(?![\w(])"
    )

    def moved(text, home):
        from openpyxl.formula.tokenizer import Token, Tokenizer

        tokens = Tokenizer(text if text.startswith("=") else f"={text}")
        for token in tokens.items:
            if token.type != Token.OPERAND or token.subtype != Token.RANGE:
                continue
            prefix, mark, cells = token.value.rpartition("!")
            if (_sheet_of(prefix) if mark else home) == ws.title:
                token.value = prefix + mark + pattern.sub(area, cells)
        made = tokens.render()
        return made if text.startswith("=") else made[1:]

    for sheet in ws.parent.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and cell.value.startswith("="):
                    cell.value = moved(cell.value, sheet.title)
    _move_chart_cells(ws.parent, moved)
    counted = {
        c
        for c in range(1, width + 1)
        if c != column
        and [ws.cell(row=row, column=c).value for row in range(first, last + 1)]
        == list(range(1, last - first + 2))
    }
    rows = [
        [
            (
                ws.cell(row=row, column=c).value,
                copy.copy(ws.cell(row=row, column=c)._style),
            )
            for c in range(1, width + 1)
        ]
        for row in range(first, last + 1)
    ]
    for new, old in enumerate(order):
        for c in range(1, width + 1):
            if c not in counted:
                cell = ws.cell(row=first + new, column=c)
                cell.value, cell._style = rows[old][c - 1]


def _move_chart_cells(book, moved):
    """Give every cell reference of the charts of ``book`` the text ``moved(text, sheet)``."""
    for sheet in book.worksheets:
        for chart in getattr(sheet, "_charts", ()):
            parts = getattr(chart, "_charts", None) or [chart]
            for series in (item for part in parts for item in part.series):
                for name in ("tx", "cat", "val", "xVal", "yVal", "bubbleSize"):
                    node = getattr(series, name, None)
                    for kind in ("numRef", "strRef"):
                        held = getattr(node, kind, None)
                        if held is None or not held.f:
                            continue
                        now = moved(held.f, sheet.title)
                        if now != held.f:
                            held.f = now
                            # The values kept beside the reference are those of the old cells.
                            setattr(held, kind.replace("Ref", "Cache"), None)


def rename_sheet(wb, old, new):
    """Rename a sheet and every formula, name, rule and chart of the workbook that reads it."""
    from openpyxl.worksheet.formula import ArrayFormula

    if old not in wb.sheetnames:
        raise KeyError(f"no sheet {old!r}; sheets: {wb.sheetnames}")
    if not isinstance(new, str) or not SHEET_TITLE.match(new):
        raise ValueError("sheet names have 1-31 characters and none of []:*?/\\")
    others = (name.casefold() for name in wb.sheetnames if name != old)
    if new.casefold() in others:
        raise ValueError(f"sheet {new!r} already exists")
    named = "'" + new.replace("'", "''") + "'!"
    quoted = "'" + old.replace("'", "''") + "'!"
    forms = re.escape(quoted) + r"|(?<![\w.'!\]])" + re.escape(old) + "!"
    pattern = re.compile(forms, re.IGNORECASE)

    def moved(text, _sheet=None):
        return pattern.sub(lambda _: named, text)

    # Setting the title makes openpyxl pick another name only when it is taken.
    wb[old].title = new
    for sheet in wb.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                value = cell.value
                if isinstance(value, str) and value.startswith("="):
                    cell.value = moved(value)
                elif isinstance(value, ArrayFormula):
                    value.text = moved(value.text)
                link = getattr(cell, "hyperlink", None)
                if link is not None and link.location:
                    link.location = moved(link.location)
        for rule in sheet.data_validations.dataValidation:
            for attribute in ("formula1", "formula2"):
                text = getattr(rule, attribute, None)
                if isinstance(text, str):
                    setattr(rule, attribute, moved(text))
        for formatting in sheet.conditional_formatting:
            for rule in formatting.rules:
                rule.formula = [
                    moved(text) if isinstance(text, str) else text
                    for text in (rule.formula or [])
                ]
        for name in sheet.defined_names.values():
            name.attr_text = moved(name.attr_text or "")
    for name in wb.defined_names.values():
        name.attr_text = moved(name.attr_text or "")
    _move_chart_cells(wb, moved)
    return wb[new]


def _shift_workbook(ws, at, amount, extend=False):
    """Rebase every formula, merge, table, filter, validation, format, name and print area.

    With ``extend``, ranges of several rows that end right above ``at`` grow to take the new
    rows (merged cells never grow).
    """
    from openpyxl.worksheet.formula import ArrayFormula

    book = ws.parent
    title = ws.title
    for sheet in book.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                value = cell.value
                if isinstance(value, str) and value.startswith("="):
                    cell.value = _shift_formula(
                        value, at, amount, title, sheet.title, extend, cell.row
                    )
                elif isinstance(value, ArrayFormula):
                    value.text = _shift_formula(
                        value.text, at, amount, title, sheet.title, extend, cell.row
                    )
                    if sheet is ws and value.ref:
                        value.ref = _shift_area(value.ref, at, amount)
    for merged in list(ws.merged_cells.ranges):
        if merged.min_row >= at:
            merged.shift(row_shift=amount)
        elif merged.max_row >= (at if amount > 0 else at - 1):
            merged.expand(down=amount)
    # The ranges changed in place, so the set that holds them is built again.
    ws.merged_cells.ranges = set(ws.merged_cells.ranges)
    for table in ws.tables.values():
        table.ref = _shift_area(table.ref, at, amount, extend)
        if table.autoFilter is not None and table.autoFilter.ref:
            table.autoFilter.ref = _shift_area(table.autoFilter.ref, at, amount, extend)
    if ws.auto_filter.ref:
        ws.auto_filter.ref = _shift_area(ws.auto_filter.ref, at, amount, extend)
    for validation in ws.data_validations.dataValidation:
        from openpyxl.worksheet.cell_range import MultiCellRange

        validation.sqref = MultiCellRange(
            _shift_ranges(validation.sqref, at, amount, extend)
        )
    # A list source or a rule formula of this workbook (on any sheet) that points below
    # the insert follows it, like a cell formula.
    for sheet in book.worksheets:
        for validation in sheet.data_validations.dataValidation:
            for attribute in ("formula1", "formula2"):
                text = getattr(validation, attribute, None)
                if isinstance(text, str) and text:
                    body = text[1:] if text.startswith("=") else text
                    shifted = _shift_formula(
                        "=" + body, at, amount, title, sheet.title, extend
                    )[1:]
                    if shifted != body:
                        setattr(
                            validation,
                            attribute,
                            text[: len(text) - len(body)] + shifted,
                        )
        for formatting in sheet.conditional_formatting:
            for rule in formatting.rules:
                rule.formula = [
                    _shift_formula(
                        "=" + str(text).lstrip("="),
                        at,
                        amount,
                        title,
                        sheet.title,
                        extend,
                    )[1:]
                    if text is not None
                    else text
                    for text in (rule.formula or [])
                ]
    if ws.conditional_formatting:
        from openpyxl.formatting.formatting import ConditionalFormattingList

        rebuilt = ConditionalFormattingList()
        for formatting in ws.conditional_formatting:
            area = _shift_ranges(formatting.sqref, at, amount, extend)
            for rule in formatting.rules:
                rebuilt.add(area, rule)
        ws.conditional_formatting = rebuilt
    if ws.print_area:
        areas = []
        for area in ws.print_area.split(","):
            prefix, _, cells = area.rpartition("!")
            areas.append(prefix + "!" + _shift_area(cells, at, amount, extend))
        ws.print_area = ",".join(areas)
    if ws.print_title_rows:
        ws.print_title_rows = _shift_area(ws.print_title_rows, at, amount)
    _shift_drawings(ws, at, amount, extend)
    names = list(book.defined_names.values()) + list(ws.defined_names.values())
    for name in names:
        text = name.attr_text or ""
        if "!" in text:
            shifted = _shift_formula("=" + text, at, amount, title, None, extend)
            name.attr_text = shifted[1:]
    for key in sorted((k for k in ws.row_dimensions if k >= at), reverse=amount > 0):
        dimension = copy.copy(ws.row_dimensions[key])
        dimension.index = key + amount
        ws.row_dimensions[key + amount] = dimension
        del ws.row_dimensions[key]


def _area_at(ws, row, column):
    """The merged range that covers one cell, or None."""
    return next(
        (
            area
            for area in ws.merged_cells.ranges
            if area.min_row <= row <= area.max_row
            and area.min_col <= column <= area.max_col
        ),
        None,
    )


def _is_merged(cell):
    """True for a cell inside a merged range, which holds no value of its own."""
    return type(cell).__name__ == "MergedCell"


def _shown_cell(ws, row, column):
    """The cell a reader sees at a place: the first one of its merged range, if any."""
    cell = ws._cells.get((row, column))
    area = _area_at(ws, row, column) if _is_merged(cell) else None
    return cell if area is None else ws._cells.get((area.min_row, area.min_col))


def _in_range(cell, value):
    """True when a new row needs no ``value`` there, as a merged range already covers the place.

    A value the range does not show would be hidden behind it, so that one is refused.
    """
    if not _is_merged(cell):
        return False
    shown = _shown_cell(cell.parent, cell.row, cell.column).value
    if value in (None, "") or str(value).strip() == str(shown).strip():
        return True
    raise ValueError(
        f"{cell.coordinate} is inside a merged range that shows {shown!r}; {value!r} "
        "would be hidden there"
    )


def _merge_row_like(ws, src_row, dst_row):
    """Merge cells of a new row as in the data row ``src_row``, where that hides no value."""
    filled = [
        column
        for (row, column), cell in ws._cells.items()
        if row == src_row and cell.value is not None
    ]
    if len(filled) < 2 or src_row <= _header_rows(ws)[1]:
        return
    for area in list(ws.merged_cells.ranges):
        if not area.min_row == area.max_row == src_row:
            continue
        cells = [ws.cell(dst_row, at) for at in range(area.min_col, area.max_col + 1)]
        if any(cell.value not in (None, "") for cell in cells[1:]):
            continue
        if not any(map(_is_merged, cells)):
            ws.merge_cells(
                start_row=dst_row,
                end_row=dst_row,
                start_column=area.min_col,
                end_column=area.max_col,
            )


def _alone_over_columns(ws, filled):
    """True when all a row holds is one text merged over several columns (a title, a group)."""
    area = _area_at(ws, filled[0].row, filled[0].column) if len(filled) == 1 else None
    return area is not None and area.max_col > area.min_col


def _header_rows(ws):
    """(first, last) row of the column titles: under a title line, with merged groups."""
    filled = {}
    for (row, _), cell in sorted(ws._cells.items()):
        if cell.value is not None:
            filled.setdefault(row, []).append(cell)

    def words(row):
        cells = filled.get(row, ())
        return bool(cells) and all(
            isinstance(cell.value, str) and not cell.value.startswith("=")
            for cell in cells
        )

    first = min(filled, default=1)
    wide = next((row for row in filled if len(filled[row]) > 1), first)
    above = [filled[row] for row in filled if row < wide]
    if words(wide) or all(_alone_over_columns(ws, cells) for cells in above):
        first = wide
    if len(filled.get(wide, ())) == 2:
        # "Giá điện một kWh | 3500": lines of name and value over the table, set apart from it.
        first = next(
            (
                row
                for row in filled
                if row > wide
                and row - 1 not in filled
                and len(filled[row]) > 2
                and words(row)
            ),
            first,
        )
    areas = [a for a in ws.merged_cells.ranges if a.min_row <= first <= a.max_row]
    last = max((area.max_row for area in areas), default=first)
    groups = {
        column
        for area in areas
        if area.max_col > area.min_col
        for column in range(area.min_col, area.max_col + 1)
    }
    if last > first or not groups or len(filled[first]) < 2 or not words(first + 1):
        return first, last
    # "Quý 1" over two columns: their own titles are in the next row, and only there. "Họ và
    # tên" over two columns has a record below it, which fills other columns too.
    below, after = filled[first + 1], filled.get(first + 2, ())
    if any(cell.column not in groups for cell in below):
        return first, last
    bold = [all(cell.font.b for cell in cells) for cells in (below, after)]
    figures = any(
        cell.column in groups
        and (not isinstance(cell.value, str) or cell.value.startswith("="))
        for cell in after
    )
    return first, last + int(figures or bold == [True, False])


def copy_row_style(ws, src_row, dst_row):
    """Copy cell styles (font, fill, border, number format, alignment) and height of a row."""
    for (row, column), cell in list(ws._cells.items()):
        if row != src_row:
            continue
        area = _area_at(ws, row, column) if _is_merged(cell) else None
        if area is not None and column == area.min_col:
            # Only the first cell of a merged group has the format one sees.
            cell = _shown_cell(ws, row, column)
        if not cell.has_style:
            continue
        target = ws.cell(row=dst_row, column=column)
        target._style = copy.copy(cell._style)
    if src_row in ws.row_dimensions and ws.row_dimensions[src_row].height is not None:
        ws.row_dimensions[dst_row].height = ws.row_dimensions[src_row].height
    return dst_row


def _copy_formulas(ws, src_row, dst_row, columns=None):
    from openpyxl.formula.translate import Translator

    for (row, column), cell in list(ws._cells.items()):
        if row != src_row or (columns is not None and column not in columns):
            continue
        value = cell.value
        if isinstance(value, str) and value.startswith("="):
            target = ws.cell(row=dst_row, column=column)
            if _is_merged(target):
                continue
            target.value = Translator(value, origin=cell.coordinate).translate_formula(
                target.coordinate
            )


def insert_row_like(ws, src_row, at=None, formulas=True, extend=None):
    """Insert an empty row at ``at`` (default: right below ``src_row``) styled like ``src_row``.

    Rows below shift down: every formula of the workbook, merged cells (one that spans
    ``at`` takes the new row in), tables, filters,
    validations (cells and list sources), conditional formats (areas and rule formulas),
    defined names, the print area and row heights follow. With
    ``extend`` (default: when the row goes right below ``src_row``), ranges of several rows
    that end at ``src_row`` grow to take the new row, so a row added below the last row of
    a table stays inside its SUM totals, table, validation and names. With ``formulas`` the
    source row's formulas are copied, adjusted to the new row. Returns the new row number.
    """
    if not isinstance(src_row, int) or src_row < 1:
        raise ValueError("src_row is a 1-based row number")
    at = src_row + 1 if at is None else at
    if not isinstance(at, int) or at < 1:
        raise ValueError("at is a 1-based row number")
    if extend is None:
        extend = at == src_row + 1
    ws.insert_rows(at, 1)
    _shift_workbook(ws, at, 1, bool(extend))
    from openpyxl.cell.cell import MergedCell

    for area in ws.merged_cells.ranges:
        if area.min_row < at <= area.max_row:
            for column in range(area.min_col, area.max_col + 1):
                ws._cells[at, column] = MergedCell(ws, at, column)
    source = src_row + 1 if src_row >= at else src_row
    copy_row_style(ws, source, at)
    if formulas:
        _copy_formulas(ws, source, at)
    return at


def _without_row(formula, row, sheet, home):
    """``formula`` without the cells of ``row`` it adds up, or None when it can not do without.

    "=B4 + B5" is "=B5" once row 4 goes. In a product or a division nothing can take the
    place of the cell, so the caller refuses.
    """
    from openpyxl.formula.tokenizer import Token, Tokenizer

    def uses(token):
        if token.type != Token.OPERAND or token.subtype != Token.RANGE:
            return False
        prefix, _, area = token.value.rpartition("!")
        if (_sheet_of(prefix) if prefix else home) != sheet:
            return False
        rows = [_row_of(part) for part in area.split(":")]
        return rows == [row] or rows == [row, row]

    tokens = [t for t in Tokenizer(formula).items if t.type != Token.WSPACE]
    if not any(uses(token) for token in tokens):
        return formula
    plain = all(
        token.type == Token.OPERAND
        or (token.type in (Token.OP_IN, Token.OP_PRE) and token.value in "+-")
        for token in tokens
    )
    if not plain:
        return None
    kept, sign = [], ""
    for token in tokens:
        if token.type != Token.OPERAND:
            sign = token.value
            continue
        if not uses(token):
            kept.append((sign, token.value))
        sign = ""
    text = "".join(
        (f" {sign} " if number else ("-" if sign == "-" else "")) + value
        for number, (sign, value) in enumerate(kept)
    )
    return f"={text or 0}"


def delete_row(ws, row):
    """Delete one row; everything below moves up and formulas, merges, tables and names follow.

    A formula that only adds the row's cells up loses that term; any other use of the row
    raises ValueError with the cell, because the result would be #REF!.
    """
    _sheet_arg(ws, "delete_row")
    if not isinstance(row, int) or not 1 <= row <= ws.max_row:
        raise ValueError("row is the 1-based number of a row of this sheet")
    changed = {}
    for sheet in ws.parent.worksheets:
        for cells in sheet.iter_rows():
            for cell in cells:
                value = cell.value
                if not isinstance(value, str) or not value.startswith("="):
                    continue
                if sheet is ws and cell.row == row:
                    continue
                left = _without_row(value, row, ws.title, sheet.title)
                if left is None:
                    raise ValueError(
                        f"row {row} is used by the formula in {sheet.title!r} {cell.coordinate}"
                    )
                if left != value:
                    changed[cell] = left
    for cell, left in changed.items():
        cell.value = left
    for merged in list(ws.merged_cells.ranges):
        if merged.min_row == merged.max_row == row:
            ws.unmerge_cells(str(merged))
    if row in ws.row_dimensions:
        del ws.row_dimensions[row]
    ws.delete_rows(row, 1)
    _shift_workbook(ws, row + 1, -1)
    return row


def _sheet_arg(ws, function="this helper"):
    """A worksheet argument; a workbook gets a hint instead of a wrong sheet."""
    if _library_name(ws) == "Workbook":
        raise TypeError(
            f"{function} needs one sheet: ws = wb['sheet name'] (wb.sheet_names lists them)"
        )
    if not hasattr(ws, "iter_rows") or _kind(ws) != "xlsx":
        raise TypeError(f"{function} needs an Excel sheet: ws = wb['sheet name']")
    return ws


def _last_data_row(ws):
    """The last row showing a value (0 for an empty sheet); styled empty rows do not count."""
    last = _last_value_row(ws)
    # A merged group shows its value down to its own last row.
    ends = [
        area.max_row
        for area in ws.merged_cells.ranges
        if area.min_row <= last < area.max_row
        and ws.cell(area.min_row, area.min_col).value is not None
    ]
    return max(ends, default=last)


def _last_value_row(ws):
    """The last row with a value of its own (0 for an empty sheet)."""
    return max(
        (row for (row, _), cell in ws._cells.items() if cell.value is not None),
        default=0,
    )


def _fold(text):
    """Lower case, diacritics removed, đ as d, whitespace collapsed."""
    import unicodedata

    text = unicodedata.normalize("NFD", str(text).replace("đ", "d").replace("Đ", "D"))
    text = "".join(char for char in text if unicodedata.category(char) != "Mn")
    return " ".join(text.casefold().split())


_TOTAL_LABEL = re.compile(r"^(?:tong|cong|total|grand total|subtotal|sum)\b")
_TOTAL_FORMULA = re.compile(r"^=\s*(?:SUM|SUBTOTAL)\s*\(.*:", re.IGNORECASE)


def _is_totals_row(ws, row):
    """True when a row reads as a totals row: a 'Tổng'/'Total' label or a SUM over a range."""
    for (at, _), cell in ws._cells.items():
        if at != row or not isinstance(cell.value, str):
            continue
        value = cell.value
        if value.startswith("="):
            if _TOTAL_FORMULA.match(value):
                return True
        elif _TOTAL_LABEL.match(_fold(value)):
            return True
    return False


def _fill_values(ws, row, values):
    """Write ``values`` into ``row`` from column A (None skips a cell); return the columns set."""
    given = set()
    for offset, value in enumerate(values or (), start=1):
        if value is None:
            continue
        cell = ws.cell(row=row, column=offset)
        if not _in_range(cell, value):
            cell.value = value
        given.add(offset)
    return given


def append_row_like(ws, values=None, src_row=None, formulas=True):
    """Add a row of ``values`` after the last row with data, styled like it (ADR-222 §12.8 H4).

    ``values`` fill the columns from A; a string starting with "=" is a formula. With
    ``formulas`` the source row's formulas fill the columns ``values`` leaves empty. When
    ``src_row`` is not given and the last row is a totals row ('Tổng', 'Total' or a SUM),
    the row goes ABOVE it, the totals take it in, and a line says so; an explicit
    ``src_row`` always appends below the last row. Returns the new row number.
    """
    if isinstance(values, int) and not isinstance(values, bool):
        # The r2 call shape append_row_like(ws, src_row, values).
        values, src_row = src_row, values
    ws = _sheet_arg(ws, "append_row_like")
    if isinstance(values, (str, bytes)):
        raise TypeError("values is a list, one value per column from A")
    last = _last_data_row(ws)
    if last == 0:
        raise ValueError("the sheet has no row to copy; write the cells directly")
    source = _last_value_row(ws)
    if src_row is None and source > 1 and _is_totals_row(ws, source):
        row = insert_row_like(ws, source - 1, at=source, formulas=formulas)
        _fill_values(ws, row, values)
        _merge_row_like(ws, source - 1, row)
        print(
            f"ao: row {source} looks like a totals row, so the new row went above it (row "
            f"{row}); pass src_row= to add below the last row instead"
        )
        return row
    source = source if src_row is None else src_row
    row = last + 1
    copy_row_style(ws, source, row)
    given = _fill_values(ws, row, values)
    if formulas:
        columns = {c for (r, c) in ws._cells if r == source} - given
        _copy_formulas(ws, source, row, columns)
    _merge_row_like(ws, source, row)
    return row


# A column named as a share, and a formula that is one cell or sum over another.
_SHARE_TITLE = re.compile(r"%|\b(?:phan tram|percent|t[iy] (?:le|trong))\b")
_SHARE_PART = r"(?:\$?[A-Z]{1,3}\$?\d+|SUM\([^()]*\))"
_SHARE_FORMULA = re.compile(rf"=\s*{_SHARE_PART}\s*/\s*{_SHARE_PART}\s*", re.IGNORECASE)


def _counted_in(ws, letter, first, last, width):
    """Add the new column ``letter`` to the row totals of the table; the columns changed.

    "Cộng tiền" with "=E6+I6" reads "=E6+I6+K6". Only a column whose every formula adds two
    or more cells of its own row up is such a total.
    """
    from openpyxl.utils import get_column_letter

    changed = []
    for column in range(1, width + 1):
        found = {}
        for row in range(first, last + 1):
            cell = ws._cells.get((row, column))
            value = None if cell is None or _is_merged(cell) else cell.value
            if value is None:
                continue
            one = rf"\$?[A-Z]{{1,3}}\$?{row}(?!\d)"
            sums = list(
                re.finditer(
                    rf"(?<![\w$:*/^-]){one}(?:\+{one})+(?![\w:*/^])"
                    rf"|\bSUM\({one}:{one}\)",
                    value if isinstance(value, str) and value[:1] == "=" else "",
                )
            )
            if len(sums) != 1:
                found = {}
                break
            end = sums[0].end()
            found[cell] = f"{value[:end]}+{letter}{row}{value[end:]}"
        for cell, value in found.items():
            cell.value = value
        if found:
            changed.append(get_column_letter(column))
    return changed


def add_column_like(ws, header, formula=None, like=-1, total=False, counted=False):
    """Add a column after the table, styled like column ``like`` (default: the last one).

    The header goes beside the column titles (below a title line, over both rows of merged
    titles); every data row below (down to a totals row or an empty row) gets ``formula``:
    an A1 formula written for the first data row (adjusted for each row, e.g. "=C2*D2"), a
    formula with ``{row}``, or a plain value.
    With ``total`` the totals row gets a SUM of the new column; with ``counted`` also every
    column that adds up the row takes the new one in. ``like``: a column letter,
    a 1-based number, or a negative number counted from the last column. A share such as
    "=C3/C$8" under a title that says so is shown as a percentage. Returns the letter.
    """
    from openpyxl.formula.translate import Translator
    from openpyxl.utils import column_index_from_string, get_column_letter

    ws = _sheet_arg(ws, "add_column_like")
    cells = ws._cells
    filled = [key for key, cell in cells.items() if cell.value is not None]
    if not filled:
        raise ValueError("the sheet is empty; write the cells directly")
    header_row, header_end = _header_rows(ws)
    last_row = max(row for row, _ in filled)
    titles = [c for row, c in filled if header_row <= row <= header_end]
    areas = [a for a in ws.merged_cells.ranges if a.min_row <= header_row <= a.max_row]
    last_column = max(*titles, *(area.max_col for area in areas), 0)
    if isinstance(like, str):
        like_column = column_index_from_string(like.strip().upper())
    elif isinstance(like, int) and not isinstance(like, bool):
        like_column = last_column + 1 + like if like < 0 else like
    else:
        raise TypeError("like is a column letter or number")
    if not 1 <= like_column <= last_column:
        raise IndexError(f"like out of range (columns 1..{last_column} have headers)")
    column = last_column + 1
    while any(c == column for _, c in filled):
        column += 1
    letter = get_column_letter(column)
    first = header_end + 1

    def shown_value(at, c):
        cell = _shown_cell(ws, at, c)
        return cell is not None and cell.value is not None

    row, totals_row = first, None
    while row <= last_row:
        if _is_totals_row(ws, row):
            totals_row = row
            break
        if not any(shown_value(row, c) for c in range(1, last_column + 1)):
            break
        row += 1
    data_end = row - 1
    # A line merged over the columns names a group; it has no numbers of its own.
    lines = set()
    for at in range(first, data_end + 1):
        own = [cells[at, c] for c in range(1, last_column + 1) if (at, c) in cells]
        if _alone_over_columns(ws, [c for c in own if c.value is not None]):
            lines.add(at)
    if total and totals_row is None:
        raise ValueError("no totals row under the data; call it with total=False")

    def styled(at, value):
        target = ws.cell(row=at, column=column)
        if _is_merged(target):
            return
        source = _shown_cell(ws, at, like_column)
        if source is not None and source.has_style:
            target._style = copy.copy(source._style)
        target.value = value

    def value_for(at):
        if isinstance(formula, str) and formula.startswith("="):
            if "{row}" in formula:
                return formula.replace("{row}", str(at))
            return Translator(formula, origin=f"{letter}{first}").translate_formula(
                f"{letter}{at}"
            )
        return formula

    share = _SHARE_TITLE.search(_fold(str(header))) and _SHARE_FORMULA.fullmatch(
        str(formula).replace("{row}", "1")
    )
    styled(header_row, header)
    for at in range(first, data_end + 1):
        styled(at, None if at in lines else value_for(at))
        if share and "%" not in ws.cell(at, column).number_format:
            ws.cell(at, column).number_format = "0.00%"
    for at in range(data_end + 1, last_row + 1):
        # The totals under the data get the look of the column, not a value.
        if not any(shown_value(at, c) for c in range(1, last_column + 1)):
            break
        styled(at, None)
    if header_end > header_row:
        ws.merge_cells(f"{letter}{header_row}:{letter}{header_end}")
    if total:
        styled(totals_row, f"=SUM({letter}{first}:{letter}{data_end})")
    if counted:
        if totals_row is not None and not total:
            styled(totals_row, f"=SUM({letter}{first}:{letter}{data_end})")
        _counted_in(ws, letter, first, data_end, last_column)
    source = get_column_letter(like_column)
    if source in ws.column_dimensions and ws.column_dimensions[source].width:
        ws.column_dimensions[letter].width = ws.column_dimensions[source].width
    return letter


def add_sheet_like(wb, src_name, new_name, values=True):
    """Copy sheet ``src_name`` (cells, styles, widths, merges) as ``new_name`` right after it.

    With ``values=False`` the copy keeps the styles but has empty cells. Returns the sheet.
    """
    if src_name not in wb.sheetnames:
        raise KeyError(f"no sheet {src_name!r}; sheets: {wb.sheetnames}")
    if not isinstance(new_name, str) or not SHEET_TITLE.match(new_name):
        raise ValueError("sheet names have 1-31 characters and none of []:*?/\\")
    if new_name.casefold() in (name.casefold() for name in wb.sheetnames):
        raise ValueError(f"sheet {new_name!r} already exists")
    source = wb[src_name]
    sheet = wb.copy_worksheet(source)
    sheet.title = new_name
    from openpyxl.cell.cell import MergedCell

    # openpyxl copies the cells inside a merged range as plain ones, where a value would hide.
    for area in sheet.merged_cells.ranges:
        for place in list(area.cells)[1:]:
            inside = MergedCell(sheet, *place)
            if place in sheet._cells:
                inside._style = sheet._cells[place]._style
            sheet._cells[place] = inside
    if not values:
        for row in sheet.iter_rows():
            for cell in row:
                if type(cell).__name__ != "MergedCell":
                    cell.value = None
    kept = next((i for i in getattr(wb, "_ao_kept", ()) if i.sheet is source), None)
    if kept is not None:
        # The copy shows the same charts, over its own cells.
        renamed = ("rename", {kept.title: new_name})
        past = [*kept.past, *wb._ao_events[kept.start :], renamed]
        copied = (sheet, new_name, kept.part, past, len(wb._ao_events), kept.home)
        wb._ao_kept.append(_Kept(*copied))
    wanted = wb.sheetnames.index(src_name) + 1
    wb.move_sheet(sheet, offset=wanted - wb.sheetnames.index(new_name))
    return sheet


# --- Excel: what openpyxl cannot write back (ADR-202 D13) --------------------------------------
#
# openpyxl re-writes a chart in its own simple form and drops shapes, text boxes, sparklines,
# header pictures, form controls, table slicers, comment replies and the bold part of a cell.
# ``ao.save`` puts those parts of the user's file back, with their references moved the way the
# helpers moved the rows.

X_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
XDR_NS = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
C_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
TYPE_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
REL_TYPE = f"{R_NS}/"
REL_THREAD = "http://schemas.microsoft.com/office/2017/10/relationships/threadedComment"
ANCHORS = ("twoCellAnchor", "oneCellAnchor", "absoluteAnchor")
# The elements that follow a sheet's drawing, in the order the format wants.
AFTER_DRAWING = (
    "drawing",
    "legacyDrawing",
    "legacyDrawingHF",
    "picture",
    "oleObjects",
    "controls",
    "webPublishItems",
    "tableParts",
    "extLst",
)
KEPT_EXTENSIONS = ("sparklineGroups", "dataValidations", "conditionalFormattings")
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
X14_NS = "http://schemas.microsoft.com/office/spreadsheetml/2009/9/main"
X15_NS = "http://schemas.microsoft.com/office/spreadsheetml/2010/11/main"
XR_NS = "http://schemas.microsoft.com/office/spreadsheetml/2014/revision"
VML_NS = "urn:schemas-microsoft-com:vml"
VML_X_NS = "urn:schemas-microsoft-com:office:excel"
VML_O_NS = "urn:schemas-microsoft-com:office:office"
# The cells a form control fills or reads, in the drawing and in its own part.
CONTROL_CELLS = ("fmlaGroup", "fmlaLink", "fmlaRange", "fmlaTxbx")


class _Kept:
    """One loaded sheet: its part in the user's file and the drawings openpyxl read from it."""

    def __init__(self, sheet, title, part, past=(), start=0, home=None):
        self.sheet, self.title, self.part = sheet, title, part
        # The sheet's name in the file, where ``past`` begins (a copied sheet has another).
        self.home = home or title
        self.past, self.start = tuple(past), start
        self.charts = [(chart, *_chart_print(chart)) for chart in sheet._charts]
        self.images = [
            (image, _anchor_key(image)) for image in getattr(sheet, "_images", ())
        ]


def _local(node):
    return node.tag.rsplit("}", 1)[-1] if isinstance(node.tag, str) else ""


def _chart_print(chart):
    """(the chart without its references, its references, its place): what an edit may change."""
    from openpyxl.xml.functions import tostring

    text = tostring(chart._write()).decode("utf-8")
    references = re.findall(r"<f>([^<]*)</f>", text)
    return re.sub(r"<f>[^<]*</f>", "<f/>", text), references, _anchor_key(chart)


def _anchor_key(item):
    """Where openpyxl holds a chart or picture: ("twoCellAnchor", numbers...)."""
    anchor = item.anchor
    if isinstance(anchor, str):
        return ("cell", anchor)
    numbers = []
    for name in ("_from", "to", "pos", "ext"):
        marker = getattr(anchor, name, None)
        for field in ("col", "colOff", "row", "rowOff", "x", "y", "width", "height"):
            value = getattr(marker, field, None)
            if value is not None:
                numbers.append(int(value))
    return (anchor.tagname, *numbers)


def _xml_anchor_key(anchor):
    """The same key read from the drawing part."""
    numbers = []
    for name in ("from", "to", "pos", "ext"):
        node = anchor.find(f"{{{XDR_NS}}}{name}")
        if node is None:
            continue
        numbers += [
            int(node.get(key)) for key in ("x", "y", "cx", "cy") if node.get(key)
        ]
        numbers += [int(child.text or 0) for child in node]
    return (_local(anchor), *numbers)


def _chart_references(node, seen=None):
    """Every object of an openpyxl chart that holds a cell range in ``f``."""
    seen = set() if seen is None else seen
    if id(node) in seen:
        return
    seen.add(id(node))
    if isinstance(node, (list, tuple)):
        children = node
    elif type(node).__module__.startswith("openpyxl.") and hasattr(node, "__dict__"):
        if isinstance(node.__dict__.get("f"), str):
            yield node
        children = node.__dict__.values()
    else:
        return
    for child in children:
        yield from _chart_references(child, seen)


def _remember_sheets(book, package):
    """Record the loaded sheets, their drawings and the cells with partly formatted text.

    Such a cell then holds its plain text, as in a workbook loaded without ``rich_text``.
    """
    from openpyxl.cell.rich_text import CellRichText

    parts = package.sheets()
    book._ao_kept = [
        _Kept(sheet, sheet.title, parts[sheet.title])
        for sheet in book._sheets
        if sheet.title in parts
    ]
    book._ao_events = []
    book._ao_rich = []
    for sheet in book.worksheets:
        for cell in sheet._cells.values():
            if isinstance(cell._value, CellRichText):
                rich, cell._value = cell._value, str(cell._value)
                book._ao_rich.append((cell, cell._value, rich))


class _RichRun:
    """The text of one piece of a rich Excel cell, for ``_replace_in_runs``."""

    def __init__(self, pieces, index):
        self.pieces, self.index = pieces, index

    @property
    def text(self):
        piece = self.pieces[self.index]
        return piece if isinstance(piece, str) else piece.text

    @text.setter
    def text(self, value):
        if isinstance(self.pieces[self.index], str):
            self.pieces[self.index] = value
        else:
            self.pieces[self.index].text = value


def _rich_values(book):
    """[(cell, rich value)] of the cells whose text parts keep their own format."""
    found = []
    for cell, before, rich in getattr(book, "_ao_rich", None) or ():
        now = cell.value
        if not isinstance(now, str) or not now or now.startswith("="):
            continue
        rich = copy.deepcopy(rich)
        if now != before:
            pieces = [_RichRun(rich, index) for index in range(len(rich))]
            _rewrite_runs(pieces, [False] * len(pieces), now)
            for piece in [item for item in rich if not str(item)]:
                rich.remove(piece)
        found.append((cell, rich))
    return found


def _title_key(book, ws):
    """The name references to ``ws`` still carry: the loaded one (a rename comes last)."""
    kept = getattr(book, "_ao_kept", None) or ()
    return next((item.title for item in kept if item.sheet is ws), ws.title)


def _shift_drawings(ws, at, amount, extend):
    """Move charts, pictures and links of the workbook with rows added at ``at`` of ``ws``."""
    book = ws.parent
    events = getattr(book, "_ao_events", None)
    if events is not None:
        events.append(("shift", _title_key(book, ws), at, amount, extend))
    for sheet in book._sheets:
        for chart in sheet._charts:
            for item in _chart_references(chart):
                item.f = _shift_formula(
                    "=" + item.f, at, amount, ws.title, sheet.title, extend
                )[1:]
    for item in (*ws._charts, *ws._images):
        if isinstance(item.anchor, str):
            item.anchor = _shift_area(item.anchor, at, amount)
        elif getattr(item.anchor, "_from", None) is not None:
            _shift_markers(
                item.anchor._from,
                getattr(item.anchor, "to", None),
                getattr(item.anchor, "editAs", None),
                at,
                amount,
            )


def _shift_markers(start, end, mode, at, amount):
    """Move an anchor's corners (rows from 0) as Excel does when rows are inserted."""
    if mode == "absolute":
        return
    moved = start.row + 1 >= at
    if end is not None and (moved or (mode != "oneCell" and end.row + 1 >= at)):
        end.row += amount
    if moved:
        start.row += amount


class _XmlMarker:
    """The ``row`` of an xdr:from or xdr:to element, as openpyxl's marker has it."""

    def __init__(self, node):
        self.node = node.find(f"{{{XDR_NS}}}row")

    @property
    def row(self):
        return int(self.node.text)

    @row.setter
    def row(self, value):
        self.node.text = str(value)


def _events_of(book, kept):
    """What happened to the workbook since ``kept`` had its loaded references."""
    events = [*kept.past, *book._ao_events[kept.start :]]
    names = {item.title: item.sheet.title for item in book._ao_kept}
    return [*events, ("rename", {old: new for old, new in names.items() if old != new})]


def _renamed(formula, names):
    """``formula`` with the sheet names of its references replaced."""
    from openpyxl.formula.tokenizer import Token, Tokenizer

    tokens = Tokenizer(formula)
    for token in tokens.items:
        if token.type == Token.OPERAND and token.subtype == Token.RANGE:
            prefix, mark, area = token.value.rpartition("!")
            new = names.get(_sheet_of(prefix)) if mark else None
            if new is not None:
                token.value = "'" + new.replace("'", "''") + "'!" + area
    return tokens.render()


def _moved(text, events, home):
    """One reference or rule formula of the user's file after ``events``."""
    formula = "=" + text.lstrip("=")
    for event in events:
        if event[0] == "shift":
            _, sheet, at, amount, extend = event
            formula = _shift_formula(formula, at, amount, sheet, home, extend)
        elif event[1]:
            home = event[1].get(home, home)
            try:
                formula = _renamed(formula, event[1])
            except Exception:
                continue
    return text[: len(text) - len(text.lstrip("="))] + formula[1:]


class _Package:
    """The parts of an OOXML file with their content types and relationships."""

    def __init__(self, source):
        from lxml import etree

        if isinstance(source, bytes):
            source = io.BytesIO(source)
        with zipfile.ZipFile(source) as package:
            self.parts = {
                item.filename: package.read(item)
                for item in package.infolist()
                if not item.is_dir()
            }
        self.taken = {}
        types = etree.fromstring(self.parts.pop("[Content_Types].xml"))
        self.defaults = {
            node.get("Extension").lower(): node.get("ContentType")
            for node in types.iter(f"{{{TYPE_NS}}}Default")
        }
        self.overrides = {
            node.get("PartName").lstrip("/"): node.get("ContentType")
            for node in types.iter(f"{{{TYPE_NS}}}Override")
        }

    def xml(self, name):
        """One part as an element tree, without entities or network."""
        from lxml import etree

        parser = etree.XMLParser(resolve_entities=False, no_network=True)
        return etree.fromstring(self.parts[name], parser)

    @staticmethod
    def rels_name(name):
        folder, base = os.path.split(name)
        return f"{folder}/_rels/{base}.rels".lstrip("/")

    def rels(self, name):
        """{id: [type, target part or address, outside]} of one part."""
        rels = self.rels_name(name)
        if rels not in self.parts:
            return {}
        found = {}
        for node in self.xml(rels):
            target = node.get("Target", "")
            kind = node.get("Type", "")
            # "#Sheet2!A1" is a place, written without a mode.
            outside = node.get("TargetMode") == "External" or target.startswith("#")
            if not outside:
                target = os.path.normpath(
                    os.path.join("/", os.path.dirname(name), target)
                ).lstrip("/")
            found[node.get("Id")] = [kind, target, outside, node.get("TargetMode")]
        return found

    def set_rels(self, name, rels):
        """Write the relationships of one part."""
        from lxml import etree

        root = etree.Element(f"{{{REL_NS}}}Relationships", nsmap={None: REL_NS})
        for key, (kind, target, outside, mode) in rels.items():
            node = etree.SubElement(root, f"{{{REL_NS}}}Relationship")
            node.set("Id", key)
            node.set("Type", kind)
            node.set("Target", target if outside else "/" + target)
            if mode is not None:
                node.set("TargetMode", mode)
        if rels:
            self.set_xml(self.rels_name(name), root)
        else:
            self.parts.pop(self.rels_name(name), None)

    def set_xml(self, name, root):
        """Write one XML part."""
        from lxml import etree

        self.parts[name] = etree.tostring(
            root, encoding="UTF-8", xml_declaration=True, standalone=True
        )

    def sheets(self):
        """{sheet name: part} of a workbook."""
        rels = self.rels("xl/workbook.xml")
        return {
            node.get("name"): rels[node.get(f"{{{R_NS}}}id")][1]
            for node in self.xml("xl/workbook.xml").iter(f"{{{X_NS}}}sheet")
            if node.get(f"{{{R_NS}}}id") in rels
        }

    def free_name(self, name):
        """``name``, with another number when the package already has that part."""
        stem, dot, suffix = name.rpartition(".")
        stem = stem.rstrip("0123456789")
        taken = {part.casefold() for part in self.parts}
        for number in itertools.count(1):
            if (candidate := f"{stem}{number}{dot}{suffix}").casefold() not in taken:
                return candidate

    def take(self, other, name, change):
        """Copy a part of ``other`` with every part it leads to; return the new name.

        ``change(root)`` edits each XML part on the way; a picture is copied once.
        """
        is_xml = name.lower().endswith(".xml")
        if not is_xml and name in self.taken:
            return self.taken[name]
        new = self.taken[name] = self.free_name(name)
        self.parts[new] = other.parts[name]
        if is_xml:
            root = other.xml(name)
            change(root)
            self.set_xml(new, root)
        suffix = name.rpartition(".")[2].lower()
        kind = other.overrides.get(name) or other.defaults.get(suffix)
        if kind and name not in other.overrides:
            self.defaults.setdefault(suffix, kind)
        if kind and self.defaults.get(suffix) != kind:
            self.overrides[new] = kind
        rels = other.rels(name)
        for item in rels.values():
            if not item[2] and item[1] in other.parts:
                item[1] = self.take(other, item[1], change)
        self.set_rels(new, {key: item for key, item in rels.items() if self.has(item)})
        return new

    def has(self, item):
        """True when a relationship leaves the file or names a part of it."""
        return item[2] or item[1] in self.parts

    def bytes(self):
        """The file, without the parts nothing leads to any more."""
        from lxml import etree

        reached, waiting = set(), ["_rels/.rels"]
        found = [item[1] for item in self.root_rels() if not item[2]]
        while found:
            name = found.pop()
            if name in reached or name not in self.parts:
                continue
            reached.add(name)
            waiting.append(self.rels_name(name))
            found += [item[1] for item in self.rels(name).values() if not item[2]]
        kept = {name for name in (*reached, *waiting) if name in self.parts}
        types = etree.Element(f"{{{TYPE_NS}}}Types", nsmap={None: TYPE_NS})
        for suffix, kind in self.defaults.items():
            etree.SubElement(
                types, f"{{{TYPE_NS}}}Default", Extension=suffix, ContentType=kind
            )
        for name, kind in self.overrides.items():
            if name in kept:
                etree.SubElement(
                    types,
                    f"{{{TYPE_NS}}}Override",
                    PartName="/" + name,
                    ContentType=kind,
                )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as package:
            package.writestr(
                "[Content_Types].xml",
                etree.tostring(types, encoding="UTF-8", xml_declaration=True),
            )
            for name in self.parts:
                if name in kept:
                    package.writestr(name, self.parts[name])
        return buffer.getvalue()

    def root_rels(self):
        """The relationships of the file itself."""
        return [
            [
                node.get("Type"),
                node.get("Target", "").lstrip("/"),
                node.get("TargetMode") == "External",
            ]
            for node in self.xml("_rels/.rels")
        ]


def _restored(book, data):
    """``data``, a workbook openpyxl wrote, with the parts of the user's file it lost."""
    source_path = _source_path(book)
    records = getattr(book, "_ao_kept", None)
    if not records or not source_path or not os.path.isfile(source_path):
        return data
    source, copied, changed = _Package(source_path), None, False
    for kept in records:
        if not any(sheet is kept.sheet for sheet in book._sheets):
            continue
        raw = source.parts.get(kept.part, b"")
        leads = {item[0].rpartition("/")[2] for item in source.rels(kept.part).values()}
        parts = {"drawing", "vmlDrawing", "image", "threadedComment"}
        if not leads & parts and b"extLst" not in raw:
            continue
        if copied is None:
            copied = _Package(data)
            alive = [item for item in records if item.home == item.title]
            alive = [i for i in alive if any(i.sheet is s for s in book._sheets)]
            slicers = _restore_slicer_caches(source, copied, alive)
        changed = _restore_sheet(book, kept, source, copied, slicers) or changed
    return copied.bytes() if changed else data


def _restore_sheet(book, kept, source, copied, slicers=False):
    """Put one sheet's drawing, header pictures and extensions back; True when any was.

    A copied sheet gets no controls, slicers or comment replies: they are the first sheet's.
    """
    from lxml import etree

    events, part = _events_of(book, kept), kept.sheet.path.lstrip("/")
    before, now = source.xml(kept.part), copied.xml(part)
    old_rels, rels = source.rels(kept.part), copied.rels(part)
    change = _part_change(events, kept.home)
    own = kept.home == kept.title
    slicers = slicers and own
    done = own and _restore_threads(kept, source, copied, old_rels, rels, events)
    stay = {"slicer"} if slicers else set()
    if own and _restore_controls(
        kept, source, copied, before, now, old_rels, rels, events, change
    ):
        stay.add("control")
        done = True

    def put(element, name, key):
        """Point ``element`` of the copy at the copied part ``name``."""
        for node in now.findall(f"{{{X_NS}}}{element}"):
            rels.pop(node.get(f"{{{R_NS}}}id"), None)
            now.remove(node)
        kind = old_rels[key][0]
        rels[f"ao{element}"] = [kind, name, False, None]
        node = etree.Element(f"{{{X_NS}}}{element}", nsmap={"r": R_NS})
        node.set(f"{{{R_NS}}}id", f"ao{element}")
        _insert(now, node)

    for element in ("drawing", "legacyDrawingHF", "picture"):
        node = before.find(f"{{{X_NS}}}{element}")
        key = None if node is None else node.get(f"{{{R_NS}}}id")
        if key not in old_rels or old_rels[key][1] not in source.parts:
            continue
        name = old_rels[key][1]
        if element == "drawing":
            new = _restore_drawing(
                kept, source, copied, name, rels, events, change, stay
            )
        else:
            new = copied.take(source, name, change)
        put(element, new, key)
        done = True
    extensions = _kept_extensions(before, events, kept.home, slicers)
    if extensions is not None:
        for node in extensions.iter(f"{{{X14_NS}}}slicer"):
            _take_related(node, source, copied, old_rels, rels, change)
        for node in now.findall(f"{{{X_NS}}}extLst"):
            now.remove(node)
        _insert(now, extensions)
        done = True
    if done:
        copied.set_xml(part, now)
        copied.set_rels(part, rels)
    return done


def _take_related(node, source, copied, old_rels, rels, change):
    """Copy the parts the r: attributes of ``node`` name and point them at the copies."""
    for attribute, key in list(node.attrib.items()):
        if attribute.startswith(f"{{{R_NS}}}") and key in old_rels:
            kind, name, outside, mode = old_rels[key]
            new = name if outside else copied.take(source, name, change)
            rels[f"ao{key}"] = [kind, new, outside, mode]
            node.set(attribute, f"ao{key}")


def _restore_slicer_caches(source, copied, alive):
    """Put the workbook's half of its table slicers back; False when none can stay.

    A slicer finds its table by number, and openpyxl numbers the tables anew. A slicer of a
    pivot table finds it by a number openpyxl does not write, so then no slicer stays.
    """
    book = "xl/workbook.xml"
    before, now = source.xml(book), copied.xml(book)
    old_rels, rels = source.rels(book), copied.rels(book)
    caches = [
        n for n in before.iter() if _local(n) in ("slicerCache", "timelineCacheRef")
    ]
    shown = {
        part
        for part in source.sheets().values()
        for item in source.rels(part).values()
        if item[0].endswith(("/slicer", "/timeline"))
    }
    if not caches or not shown <= {item.part for item in alive}:
        return False

    def tables(package):
        """{table name: (its number, its column numbers)}."""
        found = {}
        for name in package.parts:
            if name.startswith("xl/tables/") and name.endswith(".xml"):
                root = package.xml(name)
                columns = {n.get("id") for n in root.iter(f"{{{X_NS}}}tableColumn")}
                found[root.get("displayName")] = root.get("id"), columns
        return found

    old = {number: name for name, (number, _) in tables(source).items()}
    new = tables(copied)
    for cache in caches:
        part = old_rels.get(cache.get(f"{{{R_NS}}}id"), ["", ""])[1]
        if part not in source.parts:
            return False
        held = next(source.xml(part).iter(f"{{{X15_NS}}}tableSlicerCache"), None)
        number, columns = new.get(
            old.get(None if held is None else held.get("tableId")), (None, ())
        )
        if number is None or held.get("column") not in columns:
            return False

    def change(root):
        for node in root.iter(f"{{{X15_NS}}}tableSlicerCache"):
            node.set("tableId", new[old[node.get("tableId")]][0])

    kept = copy.deepcopy(before.find(f"{{{X_NS}}}extLst"))
    for extension in list(kept):
        if next(extension.iter(f"{{{X14_NS}}}slicerCache"), None) is None:
            kept.remove(extension)
    for node in kept.iter(f"{{{X14_NS}}}slicerCache"):
        _take_related(node, source, copied, old_rels, rels, change)
    for node in now.findall(f"{{{X_NS}}}extLst"):
        now.remove(node)
    now.append(kept)
    copied.set_xml(book, now)
    copied.set_rels(book, rels)
    return True


def _restore_threads(kept, source, copied, old_rels, rels, events):
    """Put the replies of a sheet's comments back; True when any comment has its own.

    A cell keeps its plain comment, whose author names the thread it stands for.
    """
    from lxml import etree

    thread = next(
        (i[1] for i in old_rels.values() if i[0].endswith("/threadedComment")), ""
    )
    notes = next((i[1] for i in rels.values() if i[0] == REL_TYPE + "comments"), "")
    if thread not in source.parts or notes not in copied.parts:
        return False
    tree, root = source.xml(thread), copied.xml(notes)
    authors = [node.text or "" for node in root.iter(f"{{{X_NS}}}author")]
    written = {
        (node.get("ref"), authors[int(node.get("authorId"))]): node
        for node in root.iter(f"{{{X_NS}}}comment")
    }
    stay = set()
    for node in list(tree):
        place = _moved_areas(node.get("ref", ""), events, kept.home)
        first = node.get("parentId") or node.get("id")
        note = written.get((place, f"tc={first}"))
        if note is None:
            tree.remove(node)
            continue
        node.set("ref", place)
        note.set(f"{{{XR_NS}}}uid", first)
        stay.add(first)
    if not stay:
        return False
    # Excel marks the plain comment with the same number, as an attribute others may skip.
    marked = etree.Element(root.tag, nsmap={None: X_NS, "mc": MC_NS, "xr": XR_NS})
    marked.set(f"{{{MC_NS}}}Ignorable", "xr")
    marked.extend(list(root))
    copied.set_xml(notes, marked)
    name = copied.take(source, thread, lambda _: None)
    copied.set_xml(name, tree)
    rels["aothread"] = [REL_THREAD, name, False, None]
    book = "xl/workbook.xml"
    held = copied.rels(book)
    for key, item in source.rels(book).items():
        if item[0].endswith("/person") and f"ao{key}" not in held:
            part = copied.take(source, item[1], lambda _: None)
            held[f"ao{key}"] = [item[0], part, False, None]
    copied.set_rels(book, held)
    return True


def _restore_controls(
    kept, source, copied, before, now, old_rels, rels, events, change
):
    """Put a sheet's form controls (lists, check boxes, buttons) back; True when it has any.

    Excel keeps each one three times: in the sheet, in its drawing and in the old drawing
    that also places the comments. A macro behind a button does not come along.
    """
    from lxml import etree

    held = before.find(f"{{{X_NS}}}legacyDrawing")
    key = None if held is None else held.get(f"{{{R_NS}}}id")
    name = old_rels[key][1] if key in old_rels else ""
    if name not in source.parts or any(
        item[0].endswith(("/control", "/oleObject")) for item in old_rels.values()
    ):
        return False
    try:
        tree = source.xml(name)
    except etree.XMLSyntaxError:
        return False
    client, shape = f"{{{VML_X_NS}}}ClientData", f"{{{VML_NS}}}shape"
    for node in tree.findall(shape):
        if (data := node.find(client)) is None or data.get("ObjectType") == "Note":
            tree.remove(node)
    controls = tree.findall(shape)
    if not controls:
        return False
    title = kept.home
    for event in events:
        if event[0] == "rename":
            title = event[1].get(title, title)
        elif event[1] == title:
            for node in controls:
                _shift_vml(node.find(client), *event[2:4])
    numbers = [1025]
    for node in controls:
        for data in list(node.find(client)):
            kind = _local(data)
            if kind == "FmlaMacro":
                data.getparent().remove(data)
            elif kind.startswith("Fmla") and data.text:
                data.text = _moved(data.text, events, kept.home)
        for value in (node.get("id"), node.get(f"{{{VML_O_NS}}}spid")):
            if found := re.fullmatch(r"_x0000_s(\d+)", value or ""):
                numbers.append(int(found[1]))
    # openpyxl wrote a drawing of its own for the comments: its shapes join these.
    mine = now.find(f"{{{X_NS}}}legacyDrawing")
    comments = [] if mine is None else [rels.pop(mine.get(f"{{{R_NS}}}id"))[1]]
    for part in comments:
        for node in copied.xml(part):
            if node.tag == shape:
                numbers.append(max(numbers) + 1)
                node.set("id", f"_x0000_s{numbers[-1]}")
                tree.append(node)
            elif node.tag == f"{{{VML_NS}}}shapetype" and not any(
                item.get("id") == node.get("id") for item in tree
            ):
                tree.insert(1, node)
        now.remove(mine)
    new = copied.take(source, name, change)
    copied.parts[new] = etree.tostring(tree)
    rels["aolegacyDrawing"] = [REL_TYPE + "vmlDrawing", new, False, None]
    node = etree.Element(f"{{{X_NS}}}legacyDrawing", nsmap={"r": R_NS})
    node.set(f"{{{R_NS}}}id", "aolegacyDrawing")
    _insert(now, node)
    listed = next((n for n in before if _holds_controls(n)), None)
    if listed is None:
        return True
    names = {"mc": MC_NS, "x14": X14_NS, "xdr": XDR_NS, "r": R_NS}
    holder = etree.Element(listed.tag, nsmap={**names, None: X_NS})
    holder.extend(copy.deepcopy(list(listed)))
    for node in holder.iter():
        _take_related(node, source, copied, old_rels, rels, change)
        if node.get("macro") is not None:
            del node.attrib["macro"]
        for key in ("linkedCell", "listFillRange"):
            if node.get(key):
                node.set(key, _moved(node.get(key), events, kept.home))
        if _local(node) == "anchor":
            sized = node.get("sizeWithCells") in ("1", "true")
            moves = sized or node.get("moveWithCells") in ("1", "true")
            _shift_anchor(
                node.find(f"{{{X_NS}}}from"),
                node.find(f"{{{X_NS}}}to"),
                "twoCell" if sized else "oneCell" if moves else "absolute",
                events,
                kept.home,
            )
    _insert(now, holder, "controls")
    return True


def _holds_controls(node):
    """True for the part of a sheet that lists its form controls."""
    return next(node.iter(f"{{{X_NS}}}controls"), None) is not None


def _shift_vml(data, at, amount):
    """Move a shape of the old drawing with the rows added at ``at``."""
    place = data.find(f"{{{VML_X_NS}}}Anchor")
    if place is None:
        return
    numbers = [int(value) for value in place.text.split(",")]
    # Here the two marks say what the shape does not do.
    fixed, one = (
        (mark := data.find(f"{{{VML_X_NS}}}{name}")) is not None
        and (mark.text or "").strip().casefold() not in ("false", "f")
        for name in ("MoveWithCells", "SizeWithCells")
    )
    start, end = _Marker(numbers[2]), _Marker(numbers[6])
    mode = "absolute" if fixed else "oneCell" if one else "twoCell"
    _shift_markers(start, end, mode, at, amount)
    numbers[2], numbers[6] = start.row, end.row
    place.text = ", ".join(map(str, numbers))


def _insert(sheet, node, kind=None):
    """Add ``node`` (a ``kind``) to a worksheet where the format wants it."""
    later = AFTER_DRAWING[AFTER_DRAWING.index(kind or _local(node)) + 1 :]
    following = next(
        (
            child
            for child in sheet
            if _local(child) in later
            or ("controls" in later and _holds_controls(child))
        ),
        None,
    )
    if following is None:
        sheet.append(node)
    else:
        following.addprevious(node)


def _part_change(events, home):
    """The edit every copied XML part needs: moved references, no stale chart numbers."""

    def change(root):
        for node in list(root.iter()):
            kind = _local(node)
            if kind == "f" and node.text:
                node.text = _moved(node.text, events, home)
            elif kind in ("numCache", "strCache", "multiLvlStrCache"):
                # Excel reads the cells again; the kept numbers could be the old ones.
                node.getparent().remove(node)
            if kind in ("sp", "cxnSp", "pic", "graphicFrame") and node.get("macro"):
                node.set("macro", "")
            for key in ("textlink", *CONTROL_CELLS):
                if node.get(key):
                    node.set(key, _moved(node.get(key), events, home))

    return change


def _restore_drawing(kept, source, copied, name, rels, events, change, stay=()):
    """Copy the user's drawing part with the charts the program changed or added.

    ``stay``: which of the "control" and "slicer" shapes have their other half in the copy.
    """
    # A copied sheet starts from the same part again.
    untouched = dict(source.parts)
    tree = source.xml(name)
    gone, added = _sorted_drawings(kept, events)
    for key in gone:
        anchor = next(
            (
                node
                for node in tree
                if _xml_anchor_key(node) == key[1] and key[0] in _drawn_kinds(node)
            ),
            None,
        )
        if anchor is not None:
            tree.remove(anchor)
    for node in list(tree):
        if _local(node) == "AlternateContent" and _control_kind(node) not in (
            None,
            *stay,
        ):
            tree.remove(node)
    for node in tree.iter(*(f"{{{XDR_NS}}}{kind}" for kind in ANCHORS[:2])):
        start, end = (node.find(f"{{{XDR_NS}}}{side}") for side in ("from", "to"))
        _shift_anchor(start, end, node.get("editAs"), events, kept.home)
    source.set_xml(name, tree)
    used = {value for node in tree.iter() for value in node.attrib.values()}
    source.set_rels(name, {k: v for k, v in source.rels(name).items() if k in used})
    new = copied.take(source, name, change)
    source.parts = untouched
    if added:
        _add_drawings(copied, new, added, rels)
    return new


def _drawn_kinds(anchor):
    """What one anchor shows: {"chart"}, {"pic"}, both, or neither."""
    return {
        kind
        for kind in ("chart", "pic")
        if any(_local(n) == kind for n in anchor.iter())
    }


def _shift_anchor(start, end, mode, events, title):
    """Move the corners of one shape of the sheet ``title`` with every row added there."""
    for event in events:
        if event[0] == "rename":
            title = event[1].get(title, title)
        elif event[1] == title:
            _shift_markers(
                _XmlMarker(start),
                None if end is None else _XmlMarker(end),
                mode,
                event[2],
                event[3],
            )


def _control_kind(node):
    """ "control" for a form control, "slicer" for a slicer or timeline, else None."""
    from lxml import etree

    text = etree.tostring(node)
    if b"compatExt" in text:
        return "control"
    return "slicer" if b"slicer" in text else None


def _sorted_drawings(kept, events):
    """([(kind, place)] gone, [index] added) of one sheet's drawings.

    ``gone``: loaded charts and pictures the program removed or changed. ``added``: positions
    in what openpyxl wrote of the new and the changed ones.
    """
    sheet = kept.sheet
    written = [*sheet._charts, *getattr(sheet, "_images", ())]
    same, gone = set(), []
    for chart, text, references, place in kept.charts:
        found, now, _ = _chart_print(chart)
        moved = [_moved(_plain(item), events, kept.home) for item in references]
        alive = any(chart is item for item in written)
        held = [_moved(_plain(item), events[-1:], kept.title) for item in now]
        unmoved = _shifted_place(place, kept, events) == _anchor_key(chart)
        if alive and found == text and moved == held and unmoved:
            same.add(id(chart))
        else:
            gone.append(("chart", place))
    for image, place in kept.images:
        alive = any(image is item for item in written)
        if alive and _shifted_place(place, kept, events) == _anchor_key(image):
            same.add(id(image))
        else:
            gone.append(("pic", place))
    added = [index for index, item in enumerate(written) if id(item) not in same]
    return gone, added


def _plain(text):
    """A reference from serialized XML as plain text."""
    for mark, character in (
        ("&lt;", "<"),
        ("&gt;", ">"),
        ("&quot;", '"'),
        ("&amp;", "&"),
    ):
        text = text.replace(mark, character)
    return text


class _Marker:
    """A bare row for ``_shift_markers``."""

    def __init__(self, row):
        self.row = row


def _shifted_place(place, kept, events):
    """The anchor key ``place`` after the row changes of its own sheet."""
    if place[0] not in ANCHORS[:2]:
        return place
    place, title = list(place), kept.home
    mode = next(
        (
            getattr(item[0].anchor, "editAs", None)
            for item in (*kept.charts, *kept.images)
            if item[-1] == tuple(place)
        ),
        None,
    )
    for event in events:
        if event[0] == "rename":
            title = event[1].get(title, title)
        elif event[1] == title:
            start = _Marker(place[3])
            end = _Marker(place[7]) if place[0] == "twoCellAnchor" else None
            _shift_markers(start, end, mode, event[2], event[3])
            place[3] = start.row
            if end is not None:
                place[7] = end.row
    return tuple(place)


def _add_drawings(copied, name, added, rels):
    """Append the anchors openpyxl wrote for the drawings at the positions ``added``."""
    written = next(
        (item[1] for item in rels.values() if item[0] == REL_TYPE + "drawing"), None
    )
    if written is None:
        return
    tree, held = copied.xml(name), copied.rels(name)
    new_rels = copied.rels(written)
    anchors = {}
    for anchor in copied.xml(written):
        for node in anchor.iter():
            for key, value in node.attrib.items():
                if key.startswith(f"{{{R_NS}}}") and value in new_rels:
                    anchors.setdefault(value, anchor)
    numbers = [int(node.get("id", 0)) for node in tree.iter(f"{{{XDR_NS}}}cNvPr")]
    for index in added:
        key = f"rId{index + 1}"
        if key not in anchors:
            continue
        anchor = anchors[key]
        for node in anchor.iter():
            for attribute, value in list(node.attrib.items()):
                if attribute.startswith(f"{{{R_NS}}}") and value == key:
                    node.set(attribute, f"ao{index}")
            if _local(node) == "cNvPr":
                numbers.append(max(numbers, default=0) + 1)
                node.set("id", str(numbers[-1]))
        held[f"ao{index}"] = new_rels[key]
        tree.append(anchor)
    copied.set_xml(name, tree)
    copied.set_rels(name, held)


def _kept_extensions(sheet, events, home, slicers=False):
    """The sheet's sparklines, list checks, colour rules and slicers, or None."""
    found = sheet.find(f"{{{X_NS}}}extLst")
    if found is None:
        return None
    found = copy.deepcopy(found)
    for extension in list(found):
        body = next(iter(extension), None)
        if slicers and body is not None and _local(body) == "slicerList":
            continue
        if body is None or _local(body) not in KEPT_EXTENSIONS:
            found.remove(extension)
            continue
        for rules in list(body):
            # A data bar is half here and half in the sheet, where openpyxl kept it.
            if any(node.get("type") == "dataBar" for node in rules.iter()):
                body.remove(rules)
        if not len(body):
            found.remove(extension)
            continue
        for node in body.iter():
            if _local(node) == "f" and node.text:
                node.text = _moved(node.text, events, home)
            elif _local(node) == "sqref" and node.text:
                node.text = _moved_areas(node.text, events, home)
        if body.get("count"):
            body.set("count", str(len(body)))
    return found if len(found) else None


def _moved_areas(text, events, home):
    """A list of cell areas on the sheet itself after ``events``."""
    for event in events:
        if event[0] == "rename":
            home = event[1].get(home, home)
        elif event[1] == home:
            text = _shift_ranges(text, *event[2:])
    return text


# --- PowerPoint -------------------------------------------------------------------------------

# Relationships a duplicated slide never copies: its layout (set by add_slide), its notes
# and comments (they belong to the source slide).
SKIP_SLIDE_RELS = ("/slideLayout", "/notesSlide", "/comments")
# Shared, not copied: media, and a link to another slide of the deck.
SHARED_SLIDE_RELS = ("/image", "/media", "/video", "/audio", "/slide")


def _clone_part(part):
    """Copy one non-media part under a fresh part name, keeping its own relationship ids."""
    from pptx.opc.package import Part, _Relationship

    package = part.package
    name = str(part.partname)
    template = re.sub(r"\d*(\.\w+)$", r"%d\1", name)
    clone = Part(package.next_partname(template), part.content_type, package, part.blob)
    for rId, rel in part.rels.items():
        target = rel.target_ref if rel.is_external else rel.target_part
        clone.rels._rels[rId] = _Relationship(
            clone.rels._base_uri, rId, rel.reltype, rel._target_mode, target
        )
    return clone


def _remap(element, mapping):
    for node in element.iter():
        for key, value in list(node.attrib.items()):
            if key.startswith(f"{{{R_NS}}}") and value in mapping:
                node.set(key, mapping[value])


def _unique_slide_name(part):
    """Rename a new slide part whose name another part already holds.

    python-pptx names a new slide ``slide{count + 1}.xml``; after a slide was removed from
    the list that name can still belong to a kept slide, and the package would hold it twice.
    """
    from pptx.opc.packuri import PackURI

    package = part.package
    if any(
        other is not part and other.partname == part.partname
        for other in package.iter_parts()
    ):
        part.partname = PackURI(package.next_partname("/ppt/slides/slide%d.xml"))


def duplicate_slide(prs, index, at=None):
    """Duplicate slide ``index`` (shapes, pictures, tables, background) and place the copy at ``at``.

    The copy is a new slide part with its own name, so the saved package stays valid; images
    are shared, other related parts are copied. Notes, comments and animations are not
    copied. ``at`` defaults to right after the source. Returns the new slide.
    """
    slides = prs.slides
    index = _index(index, len(slides), "index")
    source = slides[index]
    slide = slides.add_slide(source.slide_layout)
    _unique_slide_name(slide.part)
    tree = slide.shapes._spTree
    for shape in list(slide.shapes):
        tree.remove(shape._element)
    mapping = {}
    for rId, rel in source.part.rels.items():
        if any(rel.reltype.endswith(kind) for kind in SKIP_SLIDE_RELS):
            continue
        if rel.is_external:
            mapping[rId] = slide.part.relate_to(
                rel.target_ref, rel.reltype, is_external=True
            )
        elif any(rel.reltype.endswith(kind) for kind in SHARED_SLIDE_RELS):
            mapping[rId] = slide.part.relate_to(rel.target_part, rel.reltype)
        else:
            mapping[rId] = slide.part.relate_to(
                _clone_part(rel.target_part), rel.reltype
            )
    for element in source.shapes._spTree.iterchildren():
        name = element.tag.rsplit("}", 1)[-1]
        if name in ("nvGrpSpPr", "grpSpPr"):
            continue
        clone = copy.deepcopy(element)
        _remap(clone, mapping)
        tree.append(clone)
    background = source._element.cSld.bg
    if background is not None:
        clone = copy.deepcopy(background)
        _remap(clone, mapping)
        existing = slide._element.cSld.bg
        if existing is not None:
            slide._element.cSld.remove(existing)
        slide._element.cSld.insert(0, clone)
    if source.name:
        slide._element.cSld.set("name", source.name)
    target = index + 1 if at is None else at
    move_slide(prs, len(slides) - 1, target)
    return slide


def list_layout(prs):
    """The layout of a page with a title and one list, or None."""
    found = []
    for layout in prs.slide_layouts:
        held = {
            place.placeholder_format.idx: place.placeholder_format.type
            for place in layout.placeholders
            if place.placeholder_format.idx < 10
        }
        if set(held) == {0, 1} and held[0] == 1 and held[1] in (2, 7):
            across = "vertical" in layout.name.casefold()
            found.append(((across, held[1] != 7), len(found), layout))
    return min(found, key=lambda one: one[:2])[2] if found else None


def list_slide(prs, index):
    """A new page with a title and one list, right after slide ``index``."""
    layout = list_layout(prs)
    if layout is None:
        raise ValueError("the deck has no layout with a title and one list")
    index = _index(index, len(prs.slides), "index")
    slide = prs.slides.add_slide(layout)
    _unique_slide_name(slide.part)
    move_slide(prs, len(prs.slides) - 1, index + 1)
    return slide


def move_slide(prs, old, new):
    """Move slide ``old`` so it becomes slide ``new`` (both 0-based; negatives allowed)."""
    order = prs.slides._sldIdLst
    items = list(order)
    old = _index(old, len(items), "old")
    new = _index(new, len(items), "new") if new != len(items) else len(items) - 1
    element = items[old]
    order.remove(element)
    order.insert(new, element)
    return prs.slides[new]


def _unlink_slide(prs, removed):
    """Drop every link from a kept slide to the ``removed`` slide part (jump links, actions).

    The hyperlink elements that use such a relationship are removed (their text stays), then
    the relationship itself, so the removed part is no longer reachable from the package.
    """
    for slide in prs.slides:
        part = slide.part
        dropped = [
            rId
            for rId, rel in list(part.rels.items())
            if not rel.is_external and rel.target_part is removed
        ]
        for rId in dropped:
            for node in list(part._element.iter()):
                if any(
                    key.startswith(f"{{{R_NS}}}") and value == rId
                    for key, value in node.attrib.items()
                ):
                    parent = node.getparent()
                    if parent is not None:
                        parent.remove(node)
            part.rels.pop(rId)


def delete_slide(prs, index):
    """Delete slide ``index`` and its relationship, so the saved package no longer holds it.

    Links from kept slides to the deleted slide (a jump link or click action) are removed
    first; their text stays.
    """
    order = prs.slides._sldIdLst
    items = list(order)
    element = items[_index(index, len(items), "index")]
    rId = element.rId
    removed = prs.part.related_part(rId)
    order.remove(element)
    prs.part.drop_rel(rId)
    _unlink_slide(prs, removed)
    if any(part is removed for part in prs.part.package.iter_parts()):
        # Still reachable from another part: keep the numbering and only make sure the
        # removed part's name is unique.
        _unique_slide_name(removed)
        return len(order)
    # Number the kept slides 1..n again, so a later add_slide (it names its part
    # slide{n + 1}.xml) never takes a name a kept slide still holds.
    prs.part.rename_slide_parts([item.rId for item in order])
    return len(order)


def swap_slides(prs, first, second):
    """Swap slides ``first`` and ``second`` (0-based; negatives allowed)."""
    order = prs.slides._sldIdLst
    items = list(order)
    first = _index(first, len(items), "first")
    second = _index(second, len(items), "second")
    if first != second:
        items[first], items[second] = items[second], items[first]
        for item in list(order):
            order.remove(item)
        for item in items:
            order.append(item)
    return len(items)


def _slide_position(prs, value, what):
    """A slide number, or the position of a slide object in ``prs``."""
    element = getattr(value, "_element", None)
    if element is not None and hasattr(value, "slide_layout"):
        for position, slide in enumerate(prs.slides):
            if slide._element is element:
                return position
        raise LookupError(f"{what}: that slide is not in this presentation")
    return _index(value, len(prs.slides), what)


# Placeholders that are never the body of a slide (add_slide_like keeps them as they are).
FRAME_PLACEHOLDERS = ("TITLE", "CENTER_TITLE", "DATE", "FOOTER", "SLIDE_NUMBER")


def _placeholder_kind(shape):
    if not shape.is_placeholder:
        return None
    try:
        kind = shape.placeholder_format.type
    except (AttributeError, ValueError):
        return "OTHER"
    return getattr(kind, "name", str(kind))


def _body_shape(slide):
    """The slide's body text shape: a body/object placeholder first, else the fullest text shape."""
    candidates = []
    for order, shape in enumerate(slide.shapes):
        if not shape.has_text_frame:
            continue
        kind = _placeholder_kind(shape)
        if kind in FRAME_PLACEHOLDERS:
            continue
        rank = 0 if kind in ("BODY", "OBJECT", "SUBTITLE") else 1
        candidates.append((rank, -len(shape.text_frame.text), order, shape))
    return min(candidates, key=lambda item: item[:3])[3] if candidates else None


def _write_line(paragraph, text):
    """Put ``text`` into one a:p; its first run and paragraph properties keep their format."""
    tag = f"{{{A_NS}}}"
    runs = paragraph.findall(f"{tag}r")
    if not runs:
        run, end = (
            paragraph.makeelement(f"{tag}r", {}),
            paragraph.find(f"{tag}endParaRPr"),
        )
        if end is not None:
            properties = copy.deepcopy(end)
            properties.tag = f"{tag}rPr"
            run.append(properties)
        run.append(run.makeelement(f"{tag}t", {}))
        paragraph.append(run) if end is None else end.addprevious(run)
        runs = [run]
    for child in list(paragraph):
        if child.tag in (f"{tag}r", f"{tag}br", f"{tag}fld") and child is not runs[0]:
            paragraph.remove(child)
    runs[0].find(f"{tag}t").text = text
    return paragraph


def _typed_value(value, ws, row, column):
    # The plan values are strings; under a numeric column a spelled number becomes a
    # number (the r6 FX-01/FX-07 lesson: text under a SUM column broke the totals).
    if not isinstance(value, str) or value.startswith("=") or not value.strip():
        return value
    probe = value.strip()
    if not re.fullmatch(r"[-+]?\d+", probe) and not re.fullmatch(
        r"[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?", probe
    ):
        return value
    above = ws.cell(row=row - 1, column=column).value
    # Under a code or another text it stays text; "40" bottles under a total are a number.
    if (
        isinstance(above, str)
        and not above.startswith("=")
        or re.match(r"[-+]?0\d", probe)
    ):
        return value
    return int(probe) if re.fullmatch(r"[-+]?\d+", probe) else float(probe)


def _formula_shape(value):
    # A formula without its row numbers: the same shape is the same formula, moved.
    if not isinstance(value, str) or not value.startswith("="):
        return None
    return re.sub(r"(\$?[A-Z]{1,3}\$?)\d+", r"\1#", value.upper().replace(" ", ""))


def _value_parts(value):
    # The cells of a formula or the words of a text, to see which row a new value goes on with.
    text = str(value if value is not None else "")
    pattern = r"\$?[A-Z]{1,3}\$?\d+" if text.startswith("=") else r"\w+"
    return set(re.findall(pattern, text.upper()))


def _goes_on(value, held):
    # How much of a cell a new value keeps: "=B4 + B5 + B10" goes on with "=B4 + B5".
    same_kind = (
        str(value)[:1] == "=" and str(held)[:1] == "=" or "=" not in f"{value}{held}"
    )
    return (
        len(_value_parts(held))
        if same_kind and _value_parts(held) < _value_parts(value)
        else 0
    )


def _longer_sum(value, held, rows):
    # The planner adds a new row to a total, but its row numbers mix those before and after
    # the insertion: "=B4 + B5 + B9" took in a loss rate (measured 2026-12-31). The host
    # writes the total itself: the formula as it moved, plus the cells of the new rows.
    new, old = _formula_shape(value), _formula_shape(held)
    if new is None or old is None:
        return None
    if re.fullmatch(r"=SUM\([^():]+\)", old):
        tail, sign, new, old = ")", ",", new[:-1], old[:-1]
        sound = re.fullmatch(r"[,;](?:\$?[A-Z]{1,3}\$?#[,;]?)+", new[len(old) :])
    else:
        tail, sign = "", " + "
        sound = re.fullmatch(r"=[^()*/:,;]+", old)
        sound = sound and re.fullmatch(r"(?:\+\$?[A-Z]{1,3}\$?#)+", new[len(old) :])
    if not sound or not new.startswith(old):
        return None
    column = re.findall(r"([A-Z]{1,3})\$?\d", held.upper())[-1]
    cells = [f"{column}{row}" for row in sorted(rows)]
    counted = {name.replace("$", "") for name in _value_parts(held)}
    more = [cell for cell in cells if cell not in counted]
    return held[: len(held) - len(tail)] + "".join(sign + cell for cell in more) + tail


def _like_kind(ws, row, other, column):
    # The units of two rows agree: "đồng" beside "đồng", not "kg". A unit is a short word that
    # its column repeats, so a note such as "đã trả tiền" on one of them says nothing.
    for place in range(2, ws.max_column + 1):
        a, b = ws.cell(row, place).value, ws.cell(other, place).value
        if place == column or not isinstance(a, str) or not isinstance(b, str):
            continue
        a, b = a.strip().lower(), b.strip().lower()
        if not a or not b or a == b or max(len(a), len(b)) > 12:
            continue
        held = [
            str(cell.value).strip().lower()
            for line in ws.iter_rows()
            for cell in line
            if cell.column == place
        ]
        if held.count(b) > 1:
            return False
    return True


class OutlineRows:
    """The rows of a workbook under the numbers of the outline, while a plan adds rows.

    Rows a v2 plan names are rows of the outline (ADR-230 §16). ``added`` holds, per sheet,
    the outline row each new row took and its number now.
    """

    def __init__(self):
        self.added = {}

    def row_now(self, sheet, row):
        return row + sum(1 for old, _ in self.added.get(sheet, ()) if old <= row)

    def new_rows(self, sheet):
        return {now for _, now in self.added.get(sheet, ())}

    def note_row(self, sheet, old, now):
        rows = [(o, n + 1 if n >= now else n) for o, n in self.added.get(sheet, ())]
        self.added[sheet] = rows + [(old, now)]

    def set_cell(self, ws, op):
        # The planner names the row by the outline or, for a row it just self.added or moved, by the
        # number after the insertion. The cells decide; a rewrite of what the insertion already
        # did (the new row's own value, a total the host moved and extended) is left alone.
        sheet, value = op["sheet"], op.get("value", op.get("formula"))
        column, row = re.fullmatch(r"([A-Z]+)(\d+)", op["cell"].upper()).groups()
        row = int(row)
        moved = self.row_now(sheet, row)
        last = _last_data_row(ws)
        here, there = ws[f"{column}{row}"], ws[f"{column}{moved}"]
        if _formula_shape(value) is not None:
            # With a row self.added, a formula that differs in its row numbers alone was moved already.
            if _formula_shape(value) in (
                _formula_shape(there.value),
                _formula_shape(here.value),
            ) and (
                moved != row or ":" in value or str(row) in re.findall(r"\d+", value)
            ):
                return
            if self.added.get(sheet):
                sums = [
                    (_goes_on(value, cell.value), number, cell, longer)
                    for number, cell in enumerate((here, there))
                    if cell.row not in self.new_rows(sheet)
                    and (longer := _longer_sum(value, cell.value, self.new_rows(sheet)))
                ]
                if sums:
                    *_, cell, longer = max(sums, key=lambda item: item[:2])
                    set_text(cell, longer)
                    return
            use_here = (
                _formula_shape(here.value) is not None
                and _formula_shape(there.value) is None
            )
        else:
            typed = _typed_value(value, ws, row, here.column)
            if row in self.new_rows(sheet) and str(here.value) == str(typed):
                return
            use_here = False
        if row in self.new_rows(sheet) and here.value is None:
            use_here = True
        if moved != row and _goes_on(value, here.value) != _goes_on(value, there.value):
            use_here = _goes_on(value, here.value) > _goes_on(value, there.value)
        # Past the data there is no outline row to move: the number is the one after the insertion.
        if moved > last:
            use_here = True
        set_text(here if use_here else there, value)

    def take_in(self, d):
        # A cost put among the costs belongs to their total, as a range of SUM would take it in.
        # Only beside a cell that the total adds up, and only with the same unit.
        for sheet in self.added:
            ws = d[sheet]
            for row in sorted(self.new_rows(sheet)):
                for cell in ws[row]:
                    if isinstance(cell.value, bool) or not isinstance(
                        cell.value, (int, float)
                    ):
                        continue
                    name = f"{cell.column_letter}{row}"
                    for total in [c for line in ws.iter_rows() for c in line]:
                        held = str(total.value if total.value is not None else "")
                        plain = held.replace("$", "").replace(" ", "").upper()
                        column = cell.column_letter
                        if not re.fullmatch(rf"={column}\d+(\+{column}\d+)+", plain):
                            continue
                        rows = {int(n) for n in re.findall(r"\d+", plain)}
                        beside = [n for n in (row - 1, row + 1) if n in rows]
                        if row in rows or not beside or total.row == row:
                            continue
                        if all(_like_kind(ws, row, n, cell.column) for n in beside[:1]):
                            total.value = held + " + " + name

    def area(self, ws, op):
        # A new row keeps its own number; any other row moves with the rows added above it.
        def place(match):
            row = int(match.group(2))
            moved = self.row_now(op["sheet"], row)
            if row not in self.new_rows(op["sheet"]) and not moved > last >= row:
                row = moved
            return f"{match.group(1)}{row}"

        last = _last_data_row(ws)
        return re.sub(r"(\$?[A-Za-z]{1,3}\$?)(\d+)", place, op["area"])


def _write_lines(old, texts, lines):
    """Put ``lines`` in the place of the a:p elements ``old``, each with the format it replaces."""
    made = []
    matcher = difflib.SequenceMatcher(None, texts, lines, autojunk=False)
    for kind, a, b, c, d in matcher.get_opcodes():
        for index in range(c, d):
            source = a + index - c if kind != "insert" and a + index - c < b else -1
            paragraph = copy.deepcopy(old[source])
            if kind != "equal":
                _write_line(paragraph, lines[index])
            made.append(paragraph)
    for paragraph in made:
        old[0].addprevious(paragraph)
    for paragraph in old:
        paragraph.getparent().remove(paragraph)


def set_shape_lines(shape, text, scale=1.0, base=None, gap=None, wide=None):
    """Rewrite a slide box line by line; every line keeps the format of the line it replaces.

    A card has a bold title and a plain line under it: with one format for all, "6h đến 21h"
    came out as bold as "Giờ mở cửa". ``scale`` makes all of its text smaller; ``base`` is the
    size in points of a line that states none. ``gap`` is the most space in points above a
    line, ``wide`` a smaller width of the box.
    """
    from pptx.util import Pt

    if wide:
        # A placeholder takes its place from the layout until all four are its own.
        place = shape.left, shape.top, wide, shape.height
        shape.left, shape.top, shape.width, shape.height = place
    frame, lines = shape.text_frame, str(text).split("\n")
    old = [paragraph._p for paragraph in frame.paragraphs]
    texts = [paragraph.text for paragraph in frame.paragraphs]
    if any(_shown_links(paragraph) for paragraph in old):
        # Only the words that differ change, so a link stays on its own words.
        set_text(shape, text)
    else:
        _write_lines(old, texts, lines)
    if scale < 1:
        for paragraph in frame.paragraphs:
            for run in paragraph.runs:
                size = run.font.size.pt if run.font.size else base
                if size:
                    run.font.size = Pt(round(size * scale, 1))
    for paragraph in frame.paragraphs if gap is not None else ():
        space = paragraph.space_before
        if hasattr(space, "pt") and space.pt > gap:
            paragraph.space_before = Pt(gap)
    return shape


# Two lines that share half of their words are one line that was edited.
SAME_LINE = 0.5


def _linked_lines(frame, lines):
    """{line number: its paragraph element} for the lines that take over a linked paragraph.

    That is the line with the paragraph's text, else the one most like it that still has
    linked words. Without such a line, a line that stands in its place takes it over when
    none were added or taken away.
    """
    found = {}
    paragraphs = list(frame.paragraphs)
    olds = ["".join(run.text for run in item.runs).split() for item in paragraphs]
    news = [line.split() if isinstance(line, str) else [] for line in lines]
    for position, (paragraph, old) in enumerate(zip(paragraphs, olds)):
        shown = _shown_links(paragraph._p)
        if not shown:
            continue
        free = [index for index, new in enumerate(news) if new and index not in found]
        places = [index for index in free if news[index] == old]
        if not places:
            words = [item.strip() for item in shown.values() if item.strip()]
            changed = [index for index in free if news[index] not in olds]
            alike = {
                index: difflib.SequenceMatcher(None, old, news[index], False).ratio()
                for index in changed
                if any(item in " ".join(news[index]) for item in words)
            }
            best = max(alike.values(), default=0)
            places = [x for x in alike if alike[x] == best >= SAME_LINE]
            if not places and len(lines) == len(paragraphs) and position in changed:
                places = [position]
        if not places:
            continue
        place = min(places, key=lambda index: abs(index - position))
        _change_pptx_text(paragraph, lines[place])
        found[place] = paragraph._p
    return found


def _set_pptx_lines(frame, lines):
    """One paragraph per line, each formatted like the frame's first paragraph and run.

    A line may be ``(level, text)`` to set its outline level. A paragraph with links keeps
    them: the line with its text, or else the line in its place, takes it over.
    """
    body = frame._txBody
    tag = f"{{{A_NS}}}"
    paragraphs = body.findall(f"{tag}p")
    linked = _linked_lines(frame, lines)
    template = (
        copy.deepcopy(paragraphs[0]) if paragraphs else body.makeelement(f"{tag}p", {})
    )
    run = template.find(f"{tag}r")
    rpr = None if run is None else run.find(f"{tag}rPr")
    if rpr is None:
        end = template.find(f"{tag}endParaRPr")
        if end is not None:
            rpr = copy.deepcopy(end)
            rpr.tag = f"{tag}rPr"
    else:
        rpr = copy.deepcopy(rpr)
        for link in rpr.findall(f"{tag}hlinkClick"):
            rpr.remove(link)
    for child in list(template):
        if child.tag not in (f"{tag}pPr", f"{tag}endParaRPr"):
            template.remove(child)
    for paragraph in paragraphs:
        body.remove(paragraph)
    for index, line in enumerate(lines):
        level = None
        if index in linked:
            body.append(linked[index])
            continue
        if isinstance(line, tuple) and len(line) == 2:
            level, line = line
        text = "" if line is None else _as_text(line, "a line")
        paragraph = copy.deepcopy(template)
        if level is not None:
            properties = paragraph.find(f"{tag}pPr")
            if properties is None:
                properties = paragraph.makeelement(f"{tag}pPr", {})
                paragraph.insert(0, properties)
            properties.set("lvl", str(_index(level, 9, "level")))
        new_run = paragraph.makeelement(f"{tag}r", {})
        if rpr is not None:
            new_run.append(copy.deepcopy(rpr))
        node = new_run.makeelement(f"{tag}t", {})
        node.text = text
        new_run.append(node)
        end = paragraph.find(f"{tag}endParaRPr")
        if end is not None:
            end.addprevious(new_run)
        else:
            paragraph.append(new_run)
        body.append(paragraph)


def add_slide_like(prs, src, title=None, lines=None, at=None):
    """Add a copy of slide ``src`` with a new ``title`` and body ``lines``; return the new slide.

    Everything else on the slide (footer, logo, pictures, background) stays as copied. The
    title keeps its format; each line becomes one body paragraph formatted like the first
    one (``(level, text)`` sets a level). ``None`` keeps that part as copied. The copy goes
    to position ``at`` (default: right after ``src``).
    """
    index = _slide_position(prs, src, "src")
    slide = duplicate_slide(prs, index, at=index + 1 if at is None else at)
    if title is not None:
        shape = slide.shapes.title
        if shape is None:
            raise ValueError("slide src has no title placeholder; pass title=None")
        _set_pptx_frame(shape.text_frame, _as_text(title, "title"))
    if lines is not None:
        if isinstance(lines, str):
            lines = lines.split("\n")
        body = _body_shape(slide)
        if body is None:
            raise ValueError("slide src has no body text shape; pass lines=None")
        _set_pptx_lines(body.text_frame, list(lines))
    return slide


# --- facade (ADR-222 §12.8 H1, H2, H5) --------------------------------------------------------

_SHEET_LABEL = re.compile(r"^Trang tính\s+(\d+)\s*:\s*(.+)$")


def _sheet_lookup(book, key):
    """A sheet by exact name, number, the excerpt's label or a unique case-folded name.

    Never falls back to the only sheet; a miss raises KeyError listing the sheet names.
    """
    import unicodedata

    from openpyxl.workbook.workbook import Workbook

    worksheets = list(Workbook.worksheets.fget(book))
    sheets = worksheets + list(book.chartsheets)
    for sheet in sheets:
        if sheet.title == key:
            return sheet
    names = book.sheetnames
    if isinstance(key, int) and not isinstance(key, bool):
        try:
            return worksheets[key]
        except IndexError:
            raise KeyError(
                f"no sheet number {key}; {len(worksheets)} sheets (from 0): {names}"
            ) from None
    if isinstance(key, str):
        text = _flat(unicodedata.normalize("NFC", key))
        text = _NEEDLE_FRAME.sub("", text).strip()
        label = _SHEET_LABEL.match(text)
        wanted = label.group(2).strip() if label else text
        for sheet in sheets:
            if unicodedata.normalize("NFC", sheet.title) == wanted:
                return sheet
        folded = [
            sheet
            for sheet in sheets
            if _flat(unicodedata.normalize("NFC", sheet.title)).casefold()
            == wanted.casefold()
        ]
        if len(folded) == 1:
            return folded[0]
        if len(folded) > 1:
            raise KeyError(
                f"{key!r} matches several sheets {[s.title for s in folded]}; use the "
                "exact name"
            )
    raise KeyError(f"no sheet {key!r}; the sheets are {names}")


# The font of a new workbook, as in the files the host builds.
SHEET_FONT = "Times New Roman"


def _workbook_class():
    from openpyxl.styles import Font
    from openpyxl.utils.indexed_list import IndexedList
    from openpyxl.workbook.workbook import Workbook

    class AoWorkbook(Workbook):
        """openpyxl Workbook whose sheets are found by name, number or the excerpt label."""

        def __init__(self, *arguments, **options):
            super().__init__(*arguments, **options)
            self._fonts = IndexedList([Font(name=SHEET_FONT, size=11, family=1)])
            self._named_styles["Normal"].font = self._fonts[0]

        def __getitem__(self, key):
            return _facade_sheet(_sheet_lookup(self, key))

        def __bool__(self):
            return True

        @property
        def sheet_names(self):
            """The sheet names, as ``sheetnames``."""
            return self.sheetnames

        @property
        def worksheets(self):
            return [_facade_sheet(sheet) for sheet in Workbook.worksheets.fget(self)]

        @property
        def active(self):
            sheet = Workbook.active.fget(self)
            return None if sheet is None else _facade_sheet(sheet)

        @active.setter
        def active(self, value):
            Workbook.active.fset(self, value)

        def create_sheet(self, *arguments, **options):
            return _facade_sheet(Workbook.create_sheet(self, *arguments, **options))

        def copy_worksheet(self, from_worksheet):
            return _facade_sheet(Workbook.copy_worksheet(self, from_worksheet))

        def save(self, filename=None, **options):
            """A name (or none) goes through ao.save; a stream gets the library's own save."""
            if filename is None or isinstance(filename, (str, os.PathLike)):
                return save(self, filename, **options)
            return Workbook.save(self, filename)

        def __getattr__(self, name):
            if name.startswith("_"):
                raise AttributeError(name)
            raise AttributeError(_facade_hint(self, name, "a workbook"))

    return AoWorkbook


class _Lines(tuple):
    """A tuple of rows or columns that ``next()`` also reads, as openpyxl's generator was."""

    def __next__(self):
        at = getattr(self, "_at", 0)
        if at >= len(self):
            raise StopIteration
        self._at = at + 1
        return self[at]


def _worksheet_class():
    from openpyxl.worksheet.worksheet import Worksheet

    class AoWorksheet(Worksheet):
        """openpyxl Worksheet with tuple rows/columns and len() = the last row with data."""

        @property
        def rows(self):
            return _Lines(Worksheet.rows.fget(self))

        @property
        def columns(self):
            return _Lines(Worksheet.columns.fget(self))

        def __len__(self):
            return _last_data_row(self)

        def __bool__(self):
            return True

        def __getattr__(self, name):
            if name.startswith("_"):
                raise AttributeError(name)
            raise AttributeError(_facade_hint(self, name, "a sheet"))

    return AoWorksheet


def _presentation_class():
    from pptx.presentation import Presentation

    class AoPresentation(Presentation):
        """python-pptx Presentation whose save(name) goes through ao.save."""

        def save(self, file=None, **options):
            """A name (or none) goes through ao.save; a stream gets the library's own save."""
            if file is None or isinstance(file, (str, os.PathLike)):
                return save(self, file, **options)
            return Presentation.save(self, file)

        def __getattr__(self, name):
            if name.startswith("_"):
                raise AttributeError(name)
            raise AttributeError(_facade_hint(self, name, "a presentation"))

    return AoPresentation


_FACADE_BUILDERS = {
    "docx": _document_class,
    "xlsx": _workbook_class,
    "sheet": _worksheet_class,
    "pptx": _presentation_class,
}
_FACADE_CLASSES = {}


def _facade_class(kind):
    if kind not in _FACADE_CLASSES:
        _FACADE_CLASSES[kind] = _FACADE_BUILDERS[kind]()
    return _FACADE_CLASSES[kind]


def _facade(obj):
    """Give a freshly loaded object its facade class (same layout, extra methods only)."""
    kind = _kind(obj)
    cls = _facade_class(kind)
    if type(obj) is cls.__bases__[0]:
        obj.__class__ = cls
    if kind == "xlsx":
        for sheet in obj._sheets:
            _facade_sheet(sheet)
    return obj


def _facade_sheet(sheet):
    cls = _facade_class("sheet")
    if type(sheet) is cls.__bases__[0]:
        sheet.__class__ = cls
    return sheet


# H5: attribute names models guess on the loaded objects, and what works instead.
_FACADE_HINTS = {
    "docx": {
        "find": "ao.find(d, text) -> blocks",
        "search": "ao.find(d, text) -> blocks",
        "replace": "ao.replace_text(d, old, new)",
        "replace_text": "ao.replace_text(d, old, new)",
        "inspect": "ao.inspect(d)",
        "outline": "ao.inspect(d)",
        "copy_block": "ao.copy_block(d, start, end=j, after=k)",
        "delete_block": "ao.delete_block(d, start, end=j)",
        "get_block": "d[i]",
        "block": "d[i]",
        "body": "d.blocks (or d.element.body for XML)",
        "text": "d[i].text for block i, or '\\n'.join(b.text for b in d)",
        "rows": "the rows of a table block: d[i].rows, or d.tables[k].rows",
        "cell": "d.tables[k].cell(r, c) or d[i].cell(r, c) of a table block",
        "runs": "the runs of a paragraph block: d[i].runs",
        "save_as": "p = ao.save(d)",
    },
    "xlsx": {
        "sheet": "wb['name'] (wb.sheet_names lists them)",
        "sheets": "wb.worksheets or wb.sheet_names",
        "get_sheet_by_name": "wb['name']",
        "get_sheet_names": "wb.sheet_names",
        "find": "ao.find(wb, text) -> cells",
        "cell": "one sheet first: ws = wb['name']; ws.cell(row, column)",
        "max_row": "one sheet first: ws = wb['name']; ws.max_row",
        "iter_rows": "one sheet first: ws = wb['name']; ws.iter_rows()",
        "save_as": "p = ao.save(wb)",
    },
    "sheet": {
        "find": "ao.find(ws, text) -> cells",
        "replace": "ao.replace_text(ws, old, new)",
        "append_row_like": "ao.append_row_like(ws, values)",
        "insert_row_like": "ao.insert_row_like(ws, src_row)",
        "add_column_like": "ao.add_column_like(ws, header, formula)",
        "add_column": "ao.add_column_like(ws, header, formula)",
        "insert_column": "ao.add_column_like(ws, header, formula)",
        "last_row": "len(ws) (the last row with data) or ws.max_row",
        "nrows": "len(ws) (the last row with data)",
        "row_count": "len(ws) (the last row with data)",
        "get_cell": "ws['A1'] or ws.cell(row, column)",
        "set": "ao.set_text(ws['A1'], value)",
        "name": "ws.title",
    },
    "pptx": {
        "find": "ao.find(prs, text) -> slides",
        "copy_slide": "ao.add_slide_like(prs, src, title, lines) or ao.duplicate_slide(prs, i)",
        "duplicate_slide": "ao.duplicate_slide(prs, i)",
        "add_slide_like": "ao.add_slide_like(prs, src, title, lines)",
        "move_slide": "ao.move_slide(prs, old, new)",
        "swap_slides": "ao.swap_slides(prs, i, j)",
        "delete_slide": "ao.delete_slide(prs, i)",
        "remove_slide": "ao.delete_slide(prs, i)",
        "save_as": "p = ao.save(prs)",
    },
}


def _facade_hint(obj, name, what):
    """The AttributeError text for a missing attribute: a fixed hint, a helper or a close name."""
    kind = _kind(obj)
    if kind == "xlsx" and _library_name(obj) == "Worksheet":
        kind = "sheet"
    hints = _FACADE_HINTS.get(kind, {})
    message = f"{what} has no attribute {name!r}"
    hint = hints.get(name) or hints.get(name.lower())
    if hint is None and name in __all__:
        hint = f"ao.{name}(...) with this object first"
    if hint is not None:
        return f"{message}; use {hint}"
    try:
        known = [item for item in dir(obj) if not item.startswith("_")]
    except Exception:
        known = []
    close = difflib.get_close_matches(name, known, n=2)
    if close:
        return message + "; did you mean " + " or ".join(close) + "?"
    return message


# H5: helper names models guess on the module, and the helper that exists.
_MODULE_HINTS = {
    "open": "d = ao.load(name)",
    "open_file": "d = ao.load(name)",
    "load_file": "d = ao.load(name)",
    "load_document": "d = ao.load(name)",
    "load_workbook": "wb = ao.load(name)",
    "open_document": "d = ao.load(name)",
    "read": "d = ao.load(name)",
    "Document": "d = ao.load(name)",
    "get_blocks": "d.blocks or d[i] (d = ao.load(name))",
    "list_blocks": "d.blocks or d[i]",
    "body_blocks": "d.blocks or d[i]",
    "get_block": "d[i]",
    "block": "d[i]",
    "outline": "ao.inspect(name)",
    "show": "ao.inspect(name)",
    "dump": "ao.inspect(name)",
    "structure": "ao.inspect(name)",
    "print_structure": "ao.inspect(name)",
    "describe": "ao.inspect(name)",
    "save_as": "p = ao.save(d) (the host names the copy)",
    "save_copy": "p = ao.save(d) (the host names the copy)",
    "save_file": "p = ao.save(d) (the host names the copy)",
    "write": "p = ao.save(d) (the host names the copy)",
    "export": "p = ao.save(d) (the host names the copy)",
    "find_text": "ao.find(d, text)",
    "search": "ao.find(d, text)",
    "find_all": "ao.find(d, text)",
    "find_block": "ao.find(d, text)",
    "find_blocks": "ao.find(d, text)",
    "find_paragraph": "ao.find(d, text)",
    "replace": "ao.replace_text(obj, old, new)",
    "replace_all": "ao.replace_text(obj, old, new)",
    "set_cell": "ao.set_text(cell, text)",
    "set_value": "ao.set_text(cell, value)",
    "set_cell_value": "ao.set_text(cell, value)",
    "write_cell": "ao.set_text(cell, value)",
    "set_paragraph_text": "ao.set_text(d[i], text) or d[i].text = text",
    "copy_blocks": "ao.copy_block(d, start, end=j, after=k) (end is inclusive)",
    "duplicate_block": "ao.copy_block(d, start, end=j, after=k) (end is inclusive)",
    "copy_paragraph": "ao.add_paragraph_like(d[i], text) or ao.copy_block(d, i)",
    "clone_block": "ao.copy_block(d, start, end=j, after=k) (end is inclusive)",
    "delete_blocks": "ao.delete_block(d, start, end=j)",
    "remove_block": "ao.delete_block(d, start, end=j)",
    "delete_paragraph": "ao.delete_block(d, i)",
    "remove_paragraph": "ao.delete_block(d, i)",
    "add_paragraph": "ao.add_paragraph_like(d[i], text)",
    "insert_paragraph": "ao.add_paragraph_like(d[i], text, after=k)",
    "insert_row": "ao.insert_row_like(ws, src_row) or ao.append_row_like(ws, values)",
    "add_row": "ao.append_row_like(ws, values) or ao.append_table_row(table, values)",
    "append_row": "ao.append_row_like(ws, values) or ao.append_table_row(table, values)",
    "add_table_row": "ao.append_table_row(table, values)",
    "insert_table_row": "ao.insert_table_row_like(table, src_row, at=...)",
    "copy_table_row": "ao.insert_table_row_like(table, src_row, at=...)",
    "duplicate_row": "ao.insert_row_like(ws, src_row) or ao.insert_table_row_like(table, r)",
    "add_column": "ao.add_column_like(ws, header, formula)",
    "insert_column": "ao.add_column_like(ws, header, formula)",
    "copy_sheet": "ao.add_sheet_like(wb, src_name, new_name)",
    "duplicate_sheet": "ao.add_sheet_like(wb, src_name, new_name)",
    "copy_slide": "ao.add_slide_like(prs, src, title, lines) or ao.duplicate_slide(prs, i)",
    "clone_slide": "ao.duplicate_slide(prs, i)",
    "add_slide": "ao.add_slide_like(prs, src, title, lines)",
    "remove_slide": "ao.delete_slide(prs, i)",
    "reorder_slides": "ao.move_slide(prs, old, new) or ao.swap_slides(prs, i, j)",
}

# One bounded A1 cell or area the set_number_format helper accepts.
_A1_AREA_CELL = re.compile(
    r"[A-Za-z]{1,3}[1-9][0-9]{0,6}(?::[A-Za-z]{1,3}[1-9][0-9]{0,6})?$"
)


def _split_runs(paragraph, runs, text_of, wanted):
    """The run elements that hold just ``wanted``, cut out of the runs of one paragraph."""
    texts = [text_of(run).text or "" for run in runs]
    at = "".join(texts).find(wanted)
    if at < 0:
        return []
    end, start, held = at + len(wanted), 0, []
    for run, text in zip(runs, texts):
        first, last = max(at, start), min(end, start + len(text))
        if first < last:
            parts = (
                text[: first - start],
                text[first - start : last - start],
                text[last - start :],
            )
            for number, part in enumerate(parts):
                if not part:
                    continue
                piece = copy.deepcopy(run)
                text_of(piece).text = part
                text_of(piece).set(
                    "{http://www.w3.org/XML/1998/namespace}space", "preserve"
                )
                run.addprevious(piece)
                if number == 1:
                    held.append(piece)
            run.getparent().remove(run)
        start += len(text)
    return held


def _style_paragraphs(paragraphs, look, text=None):
    """Give Word or PowerPoint paragraphs, or only the words ``text`` in them, a look."""
    found = 0
    for paragraph in paragraphs:
        runs = list(paragraph.runs)
        if text:
            tag = "a" if _library_name(paragraph) == "_Paragraph" else "w"
            names = {"a": f"{{{A_NS}}}t", "w": _w("t")}
            plain = [run._r for run in runs if run._r.find(names[tag]) is not None]
            cut = _split_runs(
                paragraph, plain, lambda run, name=names[tag]: run.find(name), text
            )
            runs = [run for run in paragraph.runs if run._r in cut]
            if not runs:
                continue
        found += 1
        for run in runs:
            for name in ("bold", "italic", "underline"):
                if name in look:
                    setattr(run.font, name, look[name])
            if "size" in look:
                points = int(round(look["size"] * 2)) * 6350
                run.font.size = points
            if "color" in look:
                _color_run(run, look["color"].lstrip("#").upper())
        if "align" in look:
            _align_paragraph(paragraph, look["align"])
    if not found:
        raise LookupError(f"no text to give another look: {text!r}")
    return found


def _color_run(run, value):
    if _library_name(run) == "_Run":
        from pptx.dml.color import RGBColor

        run.font.color.rgb = RGBColor.from_string(value)
        return
    from docx.shared import RGBColor

    run.font.color.rgb = RGBColor.from_string(value)


def _align_paragraph(paragraph, side):
    if _library_name(paragraph) == "_Paragraph":
        from pptx.enum.text import PP_ALIGN as sides
    else:
        from docx.enum.text import WD_ALIGN_PARAGRAPH as sides
    paragraph.alignment = getattr(sides, side.upper())


def style_block(block, look, row=None, text=None):
    """Give a paragraph, a table or one row of a table another look (ADR-230 executor)."""
    block = _target(block, "style_block")
    if getattr(block, "_tbl", None) is None:
        return _style_paragraphs([block], look, text)
    if "border" in look:
        _table_borders(block, look["border"])
        if not {"bold", "italic", "underline", "size", "color", "align"} & {*look}:
            return 1
    numbers = [table_row_with(block, row)] if row else range(len(block.rows))
    cells = [cell for number in numbers for cell in table_cells(block, number)]
    return _style_paragraphs(
        [paragraph for cell in cells for paragraph in cell.paragraphs], look, text
    )


def _font_points(run, paragraph):
    """The font size of a Word run: its own, or that of its styles or of the document."""
    if run.font.size is not None:
        return run.font.size.pt
    style = paragraph.style
    while style is not None:
        if style.font.size is not None:
            return style.font.size.pt
        style = style.base_style
    root = paragraph.part.document.styles.element
    half = root.xpath("w:docDefaults/w:rPrDefault/w:rPr/w:sz/@w:val")
    return int(half[0]) / 2 if half else 10.0


def style_blocks(doc, first, last, look, step=None):
    """Give the blocks ``first`` to ``last`` of a Word file another look.

    With ``step`` every text grows or shrinks by so many points, so a title stays larger than
    the lines under it.
    """
    look = {key: value for key, value in look.items() if key != "size" or not step}
    for block in list(blocks(doc))[first : last + 1]:
        lines = [block]
        if getattr(block, "_tbl", None) is not None:
            rows = range(len(block.rows))
            cells = [cell for number in rows for cell in table_cells(block, number)]
            lines = [line for cell in cells for line in cell.paragraphs]
        for line in lines if step else ():
            for run in line.runs:
                points = max(6, _font_points(run, line) + step)
                run.font.size = int(round(points * 2)) * 6350
        if lines:
            _style_paragraphs(lines, look)


def _scheme_hex(master, name):
    """The color ``name`` ("bg1", "accent2") of the theme of a slide master, or None."""
    from lxml import etree
    from pptx.opc.constants import RELATIONSHIP_TYPE

    mapped = master._element.find(f"{{{P_NS}}}clrMap")
    name = name if mapped is None else mapped.get(name, name)
    theme = etree.fromstring(master.part.part_related_by(RELATIONSHIP_TYPE.THEME).blob)
    for node in theme.iterfind(f".//{{{A_NS}}}clrScheme/{{{A_NS}}}{name}/*"):
        return _hex(node.get("lastClr") or node.get("val"))
    return None


def _page_hex(slide):
    """The color behind the text of a page: its own, or that of its layout or master."""
    layout = slide.slide_layout
    for owner in (slide, layout, layout.slide_master):
        back = owner._element.find(f"{{{P_NS}}}cSld/{{{P_NS}}}bg")
        for node in () if back is None else back.iter():
            if node.tag == f"{{{A_NS}}}srgbClr":
                return _hex(node.get("val"))
            if node.tag == f"{{{A_NS}}}schemeClr":
                return _scheme_hex(layout.slide_master, node.get("val"))
        if back is not None:
            return None
    return None


def _is_filled(shape):
    """Whether something is drawn behind the text of a shape."""
    if getattr(shape, "has_table", False) or not hasattr(shape, "fill"):
        return True
    if shape.fill.type is not None:
        return shape.fill.type != 5
    styled = shape._element.xpath("./p:style/a:fillRef/@idx")
    return bool(styled) and styled[0] != "0"


def page_color(slide, color):
    """Give a page another background; text right on it turns dark or white to stay readable."""
    from pptx.dml.color import RGBColor

    new = _hex(str(color).lstrip("#"))
    if new is None:
        raise ValueError("color is a hex color such as '#FCE4EC'")
    was_dark = _luminance(_page_hex(slide) or "FFFFFF") < 0.3
    is_dark = _luminance(new) < 0.3
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = RGBColor.from_string(new)
    if was_dark == is_dark:
        return slide
    shapes = list(slide.shapes)
    panels = [shape for shape in shapes if _is_filled(shape)]

    def on_panel(shape):
        x, y = shape.left + shape.width // 2, shape.top + shape.height // 2
        return any(
            panel.left <= x <= panel.left + panel.width
            and panel.top <= y <= panel.top + panel.height
            for panel in panels
        )

    for shape in shapes:
        if not shape.has_text_frame or on_panel(shape):
            continue
        for paragraph in shape.text_frame.paragraphs:
            for run in paragraph.runs:
                shade = "FFFFFF" if is_dark else "262626"
                run.font.color.rgb = RGBColor.from_string(shade)
    return slide


def style_shape(shape, look, text=None, wide=None):
    """Give the text of one box of a slide, or some words of it, another look.

    ``wide`` is a smaller width of the box, which keeps its text off a mark beside it.
    """
    if wide:
        place = shape.left, shape.top, wide, shape.height
        shape.left, shape.top, shape.width, shape.height = place
    return _style_paragraphs(shape.text_frame.paragraphs, look, text)


def _box(kind):
    from openpyxl.styles import Border, Side

    side = Side(None if kind == "none" else kind)
    return Border(left=side, right=side, top=side, bottom=side)


def _table_borders(table, kind):
    """Lines of one kind around and between all cells of a Word table."""
    size = {"thin": "4", "medium": "12", "thick": "24"}.get(kind, "0")
    for node in list(table._tbl.iter(_w("tcBorders"))):
        node.getparent().remove(node)
    made = table._tbl.makeelement(_w("tblBorders"), {})
    for name in ("top", "left", "bottom", "right", "insideH", "insideV"):
        look = {_w("val"): "nil" if kind == "none" else "single", _w("sz"): size}
        made.append(
            made.makeelement(_w(name), {**look, _w("space"): "0", _w("color"): "auto"})
        )
    held = table._tbl.tblPr
    for node in held.findall(_w("tblBorders")):
        held.remove(node)
    # The schema wants the lines after the width and before the layout of the table.
    later = (
        "shd",
        "tblLayout",
        "tblCellMar",
        "tblLook",
        "tblCaption",
        "tblDescription",
    )
    after = next((n for n in held if n.tag in {_w(name) for name in later}), None)
    held.append(made) if after is None else after.addprevious(made)


def style_cells(ws, area, look):
    """Give the cells of an A1 area another look; what is not named stays as it was."""
    from openpyxl.styles import PatternFill
    from openpyxl.utils import range_boundaries

    ws = _sheet_arg(ws, "style_cells")
    if not isinstance(area, str) or not _A1_AREA_CELL.fullmatch(area):
        raise ValueError(f"style_cells needs an A1 area like 'A2:D2', got {area!r}")
    first, last = area.split(":", 1) if ":" in area else (area, area)
    left, top, right, bottom = range_boundaries(f"{first}:{last}")
    # A whole column named down to row 1000 gets its look only where the sheet has cells.
    bottom, right = min(bottom, ws.max_row), min(right, ws.max_column)
    for row in range(top, bottom + 1):
        for column in range(left, right + 1):
            cell = ws.cell(row=row, column=column)
            font = copy.copy(cell.font)
            for name in ("bold", "italic"):
                if name in look:
                    setattr(font, name, look[name])
            if "underline" in look:
                font.underline = "single" if look["underline"] else None
            if "size" in look:
                font.size = look["size"]
            if "color" in look:
                font.color = "FF" + look["color"].lstrip("#").upper()
            cell.font = font
            if "fill" in look:
                cell.fill = PatternFill(
                    "solid", fgColor="FF" + look["fill"].lstrip("#").upper()
                )
            if "border" in look:
                cell.border = _box(look["border"])
            if "align" in look:
                alignment = copy.copy(cell.alignment)
                alignment.horizontal = look["align"]
                cell.alignment = alignment
    return area


def set_number_format(ws, area, fmt):
    """Apply ``fmt`` to every cell of an A1 area on ``ws`` (ADR-230 executor).

    ``area``: one bounded area like ``"D2:D14"`` (a single cell also works). ``fmt``: the
    number format string; a formula-like format (leading ``=``) is refused. Returns the
    number of cells changed.
    """
    from openpyxl.utils import range_boundaries

    ws = _sheet_arg(ws, "set_number_format")
    if isinstance(fmt, str) and fmt.startswith("="):
        raise ValueError("a number format is not a formula; drop the leading '='")
    if not isinstance(area, str) or not _A1_AREA_CELL.fullmatch(area):
        raise ValueError(
            f"set_number_format needs an A1 area like 'D2:D14', got {area!r}"
        )
    first, last = area.split(":", 1) if ":" in area else (area, area)
    left, top, right, bottom = range_boundaries(f"{first}:{last}")
    if left > right:
        left, right = right, left
    if top > bottom:
        top, bottom = bottom, top
    cells = 0
    for row in range(top, bottom + 1):
        for column in range(left, right + 1):
            ws.cell(row=row, column=column).number_format = fmt
            cells += 1
    return cells


def set_slide_lines(prs, index, lines):
    """Replace the body text of one slide with ``lines``, keeping each line's format (ADR-230).

    ``prs`` is the loaded Presentation; ``index`` a slide number from 0. ``lines`` is a list
    of strings (or ``(level, text)`` pairs); every line becomes one paragraph formatted like
    the frame's first paragraph and run. The body shape is the BODY/OBJECT/SUBTITLE
    placeholder first, else the fullest text shape (the same one ``ao.inspect`` prints).
    """
    frame = _body_shape(
        prs.slides[_index(index, len(prs.slides._sldIdLst), "slide")]
    ).text_frame
    _set_pptx_lines(frame, lines)
    return index


def __getattr__(name):
    """Module attribute fallback (H5): a missing helper name raises with the one that exists."""
    if name.startswith("__"):
        raise AttributeError(name)
    message = f"module 'aevra_office' has no attribute {name!r}"
    hint = _MODULE_HINTS.get(name) or _MODULE_HINTS.get(name.lower())
    if hint is not None:
        raise AttributeError(f"{message}; use {hint}")
    close = difflib.get_close_matches(name, __all__, n=2)
    if close:
        raise AttributeError(
            message
            + "; did you mean "
            + " or ".join(f"ao.{item}" for item in close)
            + "?"
        )
    raise AttributeError(message + "; see ao.__all__")


# --- formula check before save (ADR-222 §12.8 H3) ---------------------------------------------

# A copy of office_plan_contract.FORMULA_FUNCTIONS, pinned equal by
# tests/test_aevra_office_lib.py::test_formula_functions_parity.
FORMULA_FUNCTIONS = frozenset(
    {
        "ABS",
        "AND",
        "AVERAGE",
        "AVERAGEIF",
        "AVERAGEIFS",
        "CEILING",
        "CHOOSE",
        "CONCATENATE",
        "COUNT",
        "COUNTA",
        "COUNTBLANK",
        "COUNTIF",
        "COUNTIFS",
        "DATE",
        "DAY",
        "EDATE",
        "EOMONTH",
        "EXP",
        "FLOOR",
        "FV",
        "HLOOKUP",
        "IF",
        "IFERROR",
        "INDEX",
        "INT",
        "IRR",
        "ISBLANK",
        "ISNUMBER",
        "ISTEXT",
        "LARGE",
        "LEFT",
        "LEN",
        "LN",
        "LOG",
        "LOG10",
        "LOWER",
        "MATCH",
        "MAX",
        "MEDIAN",
        "MID",
        "MIN",
        "MOD",
        "MONTH",
        "NETWORKDAYS",
        "NOT",
        "NOW",
        "NPV",
        "OR",
        "PI",
        "PMT",
        "POWER",
        "PRODUCT",
        "PROPER",
        "PV",
        "RANK",
        "RATE",
        "REPLACE",
        "REPT",
        "RIGHT",
        "ROUND",
        "ROUNDDOWN",
        "ROUNDUP",
        "SIGN",
        "SMALL",
        "SQRT",
        "STDEV",
        "SUBSTITUTE",
        "SUM",
        "SUMIF",
        "SUMIFS",
        "SUMPRODUCT",
        "TEXT",
        "TODAY",
        "TRIM",
        "UPPER",
        "VALUE",
        "VAR",
        "VLOOKUP",
        "WEEKDAY",
        "YEAR",
    }
)
_A1_AREA = re.compile(
    r"\$?[A-Za-z]{1,3}\$?\d+(?::\$?[A-Za-z]{1,3}\$?\d+)?|\$?[A-Za-z]{1,3}:\$?[A-Za-z]{1,3}"
    r"|\$?\d+:\$?\d+"
)


def _formula_problem(text, sheets):
    """Why the host would refuse one formula, or None (a subset of its check, for early errors)."""
    from openpyxl.formula.tokenizer import Token, Tokenizer

    try:
        tokens = Tokenizer(text).items
    except Exception:
        return "does not parse"
    for token in tokens:
        if token.type == Token.FUNC and token.subtype == Token.OPEN:
            name = token.value[:-1].upper()
            if name not in FORMULA_FUNCTIONS:
                return f"calls {name}, which the host does not allow"
        elif token.type == Token.OPERAND and token.subtype == Token.ERROR:
            return f"holds the error {token.value}"
        elif token.type == Token.OPERAND and token.subtype == Token.RANGE:
            value = token.value
            if "!" in value:
                prefix, area = value.rsplit("!", 1)
                sheet = _sheet_of(prefix)
                if "[" in sheet or sheet.casefold() not in sheets:
                    return f"refers to a sheet the workbook does not have ({sheet})"
                value = area
            if not _A1_AREA.fullmatch(value):
                return f"uses the name {value}, which the host does not allow"
    return None


def _formula_shape(text):
    """A formula without its row numbers and spaces: a row added above moves them."""
    pieces = re.split(r'("(?:[^"]|"")*")', str(text))
    return "".join(
        piece
        if index % 2
        else re.sub(
            r"(?<![\w.$:])\$?\d+:\$?\d+(?![\w.:])",
            "#:#",
            re.sub(r"(\$?[A-Z]{1,3}\$?)\d+", r"\1#", "".join(piece.split()).upper()),
        )
        for index, piece in enumerate(pieces)
    )


def _formula_shapes(path):
    """The formulas the user's own file has; the host lets a copy keep them."""
    if not path or not os.path.isfile(path):
        return frozenset()
    return {
        _formula_shape(getattr(cell.value, "text", cell.value))
        for sheet in _open_plain(path, "xlsx").worksheets
        for cell in sheet._cells.values()
        if cell.data_type == "f"
    }


def _check_formulas(book, source=None):
    """Raise ValueError naming the first cell whose formula the host would refuse.

    A formula the ``source`` file already has passes: the host compares it there.
    """
    known = None
    from openpyxl.worksheet.formula import ArrayFormula

    sheets = {name.casefold() for name in book.sheetnames}
    for sheet in book.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                value = cell.value
                if isinstance(value, ArrayFormula):
                    value = value.text
                if not (isinstance(value, str) and value.startswith("=")):
                    continue
                problem = _formula_problem(value, sheets)
                if problem and known is None:
                    known = _formula_shapes(source)
                if problem and _formula_shape(value) not in known:
                    raise ValueError(
                        f"the formula in {sheet.title}!{cell.coordinate} {problem}, so no "
                        "file was written"
                    )


# --- format-keeping text setters (ADR-222 §12.8 N3) --------------------------------------------

_ORIGINAL_SETTERS = {}


def patch_setters():
    """Make ``Paragraph.text = ...`` (python-docx) and ``TextFrame.text``/``shape.text = ...``
    (python-pptx) keep the first paragraph's and first run's format; True when applied.

    Applied on import inside the sandbox only, and only on the pinned library versions;
    python-docx and python-pptx alone would drop bold, colour and size on such a write.
    """
    if _ORIGINAL_SETTERS:
        return True
    try:
        import docx
        import pptx
        from docx.text.paragraph import Paragraph
        from pptx.text.text import TextFrame
    except ImportError:
        return False
    if (
        getattr(docx, "__version__", None) != PINNED["docx"]
        or getattr(pptx, "__version__", None) != PINNED["pptx"]
    ):
        return False
    paragraph_text, frame_text = Paragraph.text, TextFrame.text
    tag = f"{{{A_NS}}}"

    def set_paragraph(self, text):
        runs = _docx_runs(self._p)
        found = runs[0].find(_w("rPr")) if runs else None
        paragraph_text.fset(self, text)
        if found is not None:
            for run in self._p.findall(_w("r")):
                old = run.find(_w("rPr"))
                if old is not None:
                    run.remove(old)
                run.insert(0, copy.deepcopy(found))

    def set_frame(self, text):
        body = self._txBody
        first = body.find(f"{tag}p")
        properties = rpr = None
        if first is not None:
            found = first.find(f"{tag}pPr")
            properties = None if found is None else copy.deepcopy(found)
            run = next(first.iter(f"{tag}r"), None)
            found = None if run is None else run.find(f"{tag}rPr")
            if found is None:
                found = first.find(f"{tag}endParaRPr")
            if found is not None:
                rpr = copy.deepcopy(found)
                rpr.tag = f"{tag}rPr"
        frame_text.fset(self, text)
        for paragraph in body.findall(f"{tag}p"):
            if properties is not None:
                old = paragraph.find(f"{tag}pPr")
                if old is not None:
                    paragraph.remove(old)
                paragraph.insert(0, copy.deepcopy(properties))
            if rpr is not None:
                for run in paragraph.findall(f"{tag}r"):
                    old = run.find(f"{tag}rPr")
                    if old is not None:
                        run.remove(old)
                    run.insert(0, copy.deepcopy(rpr))

    _ORIGINAL_SETTERS.update(paragraph=paragraph_text, frame=frame_text)
    Paragraph.text = property(
        paragraph_text.fget, set_paragraph, None, paragraph_text.__doc__
    )
    TextFrame.text = property(frame_text.fget, set_frame, None, frame_text.__doc__)
    return True


def _unpatch_setters():
    """Restore the library setters (tests)."""
    if not _ORIGINAL_SETTERS:
        return
    from docx.text.paragraph import Paragraph
    from pptx.text.text import TextFrame

    Paragraph.text = _ORIGINAL_SETTERS.pop("paragraph")
    TextFrame.text = _ORIGINAL_SETTERS.pop("frame")


if os.path.abspath(globals().get("__file__") or "") == SANDBOX_PATH:
    patch_setters()
