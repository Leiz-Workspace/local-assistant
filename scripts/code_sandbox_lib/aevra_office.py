"""Office editing helpers for code.run programs in the files layout (ADR-222 §10).

A program imports this module as ``import aevra_office as ao``. The host mounts it read-only
into the sandbox only in the files layout, next to the worker; it needs nothing but
python-docx, openpyxl, python-pptx and lxml from the sandbox venv, and imports each lazily.

Indexes: Word body blocks (paragraphs and tables), table rows and slides count from 0 and
accept negative values like Python lists. Excel rows and columns count from 1, as in openpyxl.

Every helper edits the loaded object in place and keeps the existing formatting: text is
replaced inside the runs that hold it, copied blocks, rows and slides are deep copies of
their source, and ``save`` writes a new file, re-opens it and checks the package.
"""

import copy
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
    "set_cell_text",
    "copy_block",
    "delete_block",
    "insert_table_row_like",
    "insert_row_like",
    "copy_row_style",
    "append_row_like",
    "add_sheet_like",
    "duplicate_slide",
    "move_slide",
    "delete_slide",
]

SUFFIXES = ("docx", "xlsx", "pptx")
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
W14_NS = "http://schemas.microsoft.com/office/word/2010/wordml"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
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
TEXT_CHARS = 60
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
    module = type(obj).__module__
    if module.startswith("docx"):
        return "docx"
    if module.startswith("openpyxl"):
        return "xlsx"
    if module.startswith("pptx"):
        return "pptx"
    return None


def _short(text, limit=TEXT_CHARS):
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
    """Open a .docx, .xlsx or .pptx file and return the python-docx, openpyxl or python-pptx object."""
    suffix = _suffix(path)
    if suffix == "docx":
        from docx import Document

        return _remember(Document(path), path)
    if suffix == "xlsx":
        from openpyxl import load_workbook

        return _remember(load_workbook(path), path)
    if suffix == "pptx":
        from pptx import Presentation

        return _remember(Presentation(path), path)
    raise ValueError(f"unsupported file type: .{suffix} (docx, xlsx, pptx)")


# The source file name of each loaded object, for save(obj) without a name (ADR-222 §12.2).
_SOURCES = {}
DEFAULT_STEM = "Aevra"
COPY_LABEL = " - bản sửa"
_COPY_LABEL = re.compile(r"(?: - bản sửa(?: \d+)?)+$")
SAVED_LINE = (
    "ao: wrote the edited copy ({size} bytes; it opens). Not kept yet: the host names "
    "and checks it after the program ends; read Files: in the result."
)


def _remember(obj, path):
    """Record the source name of a loaded object and return the object."""
    name = os.path.basename(str(path))
    try:
        obj._ao_source = name
    except (AttributeError, TypeError):
        _SOURCES[id(obj)] = (obj, name)
    return obj


def _source_of(obj):
    """The file name ``obj`` was loaded from, else None."""
    name = getattr(obj, "_ao_source", None)
    if isinstance(name, str):
        return name
    held = _SOURCES.get(id(obj))
    return held[1] if held is not None and held[0] is obj else None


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


def check_package(path):
    """Raise ValueError when the saved package has duplicate part names or macro/active parts.

    The host refuses such a file (output_rejected), so the program learns it in the same run.
    """
    with zipfile.ZipFile(path) as package:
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
    active = [name for name in names if any(word in name for word in ACTIVE_MEMBERS)]
    if active:
        raise ValueError(
            "macro or active parts in the package: " + ", ".join(active[:5])
        )


def save(obj, path=None):
    """Save ``obj`` as a NEW file, re-open it, check the package, print a line, return the path.

    Without ``path`` the copy gets a provisional name next to the inputs; the host names
    every output after the run either way. The printed line names no file. The user's
    files are read-only inputs: saving over one fails.
    """
    kind = _kind(obj)
    if path is None:
        if kind not in SUFFIXES:
            raise ValueError("save a loaded docx, xlsx or pptx object")
        path = _provisional_name(obj, kind)
    suffix = _suffix(path)
    if suffix not in SUFFIXES or kind != suffix:
        raise ValueError(f"save a {kind} object under a .{kind} name")
    if os.path.exists(path) and not os.access(path, os.W_OK):
        raise PermissionError(f"{path} is a read-only input; save under a new name")
    obj.save(path)
    check_package(path)
    load(path)
    print(SAVED_LINE.format(size=os.path.getsize(path)))
    return path


# --- inspect ----------------------------------------------------------------------------------


def inspect(target, start=0, limit=80, rows=None):
    """Print a compact indexed outline of a docx/xlsx/pptx path or loaded object.

    Word: one line per body block ``[i] P`` or ``[i] T rows x cols`` with style and text.
    Excel: each sheet with its size, then its first and last rows (``rows="all"``: every
    row, with the header and first data row styles). PowerPoint: one line per slide with
    its layout and shapes. ``start`` and ``limit`` page through long outlines. Text a
    reader cannot see (hidden, unreadable colour, tiny) is listed on its own ``┆`` line.
    """
    obj = load(target) if isinstance(target, (str, os.PathLike)) else target
    kind = _kind(obj)
    if rows not in (None, "all"):
        raise ValueError('rows must be None or "all"')
    if kind == "docx":
        lines = _docx_outline(obj)
    elif kind == "xlsx":
        lines = _xlsx_outline(obj, every=rows == "all")
    elif kind == "pptx":
        lines = _pptx_outline(obj)
    else:
        raise ValueError("inspect needs a docx, xlsx or pptx file")
    head, body = lines[0], lines[1:]
    print(head)
    shown = body[start : start + limit]
    for line in shown:
        print(line)
    rest = len(body) - start - len(shown)
    if rest > 0:
        print(f"... {rest} more lines (ao.inspect(..., start={start + len(shown)}))")


def _table_text(table, rows=1, hidden=None):
    cells = []
    for row in table.rows[:rows]:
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
            cells.append(_short(text, 18))
    return " | ".join(cells)


def _docx_outline(doc):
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
                f"{_short(visible if segments else item.text)!r}"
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
                f"{_short(_table_text(item, hidden=hidden if segments else None), TEXT_CHARS)!r}"
            )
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


def _xlsx_outline(book, every=False):
    lines = [f"xlsx: sheets {book.sheetnames}"]
    for sheet in book.worksheets:
        lines.append(
            f"sheet {sheet.title!r} {sheet.dimensions} rows={sheet.max_row} "
            f"cols={sheet.max_column} merged={len(sheet.merged_cells.ranges)}"
        )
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
        for row in rows:
            cells = sheet[row][:10]
            kinds = [None if whole else _cell_hidden(sheet, cell) for cell in cells]
            values = [
                _short("" if cell.value is None or kind else cell.value, 16)
                for cell, kind in zip(cells, kinds)
            ]
            formats = {
                cell.column_letter: cell.number_format
                for cell in cells
                if cell.number_format != "General"
            }
            bold = any(cell.font is not None and cell.font.b for cell in cells)
            extra = (" bold" if bold else "") + (f" fmt={formats}" if formats else "")
            fence = HIDDEN_FENCE if whole else ""
            lines.append(f"  {fence}row {row}: {values}{extra}")
            hidden = {
                cell.column_letter: _short(cell.value, 16)
                for cell, kind in zip(cells, kinds)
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
    """A short kind label of one shape: ph<idx>, table, picture, group or text."""
    if shape.is_placeholder:
        return f"ph{shape.placeholder_format.idx}"
    if getattr(shape, "has_table", False) and shape.has_table:
        return "table"
    if hasattr(shape, "shapes"):
        return "group"
    if shape.__class__.__name__ == "Picture":
        return "picture"
    return "shape"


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


def _pptx_outline(deck):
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
                    text = _short(shown if segments else shape.text_frame.text, 30)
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


def blocks(doc):
    """Return the body blocks in order: Paragraph and Table objects (content controls as XML)."""
    return [_wrap(doc, element) for element in _block_elements(doc)]


def paragraphs(doc):
    """Return (block index, Paragraph) for every top-level paragraph of the body."""
    return [
        (index, item)
        for index, item in enumerate(blocks(doc))
        if _block_kind(item) == "P"
    ]


def _block_text(item):
    kind = _block_kind(item)
    if kind == "P":
        return item.text
    if kind == "T":
        return "\n".join("".join(node.itertext()) for node in item._tbl.iter(_w("p")))
    return "".join(item.itertext())


def find(target, text, case=False):
    """Find ``text``: Word -> block indexes, Excel -> (sheet, cell) pairs, PowerPoint -> slide indexes."""
    needle = text if case else text.casefold()

    def has(value):
        value = "" if value is None else str(value)
        return needle in (value if case else value.casefold())

    kind = _kind(target)
    if kind == "docx" and hasattr(target, "element"):
        return [
            index for index, item in enumerate(blocks(target)) if has(_block_text(item))
        ]
    if kind == "xlsx":
        sheets = target.worksheets if hasattr(target, "worksheets") else [target]
        return [
            (sheet.title, cell.coordinate)
            for sheet in sheets
            for row in sheet.iter_rows()
            for cell in row
            if cell.value is not None and has(cell.value)
        ]
    if kind == "pptx" and hasattr(target, "slides"):
        found = []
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
    return p.xpath("./w:r|./w:hyperlink/w:r|./w:ins/w:r|./w:smartTag/w:r")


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


def _replace_in_runs(runs, old, new, limit=None):
    """Replace ``old`` across consecutive runs; the run holding a match's start keeps its format."""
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
        first, last = owner(position), owner(position + len(old) - 1)
        head = position - starts[first]
        tail = position + len(old) - starts[last]
        if first == last:
            updated[first] = updated[first][:head] + new + updated[first][tail:]
        else:
            updated[first] = updated[first][:head] + new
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


def _docx_paragraph_elements(target):
    """Every w:p of a docx target: Document, Paragraph, Table, row or cell."""
    name = type(target).__name__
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


def replace_text(target, old, new, count=None):
    """Replace ``old`` with ``new`` keeping run formatting; return the number of replacements.

    ``target``: a Word Document, Paragraph, Table, row or cell; a Workbook, Worksheet or Cell
    (string values, formulas untouched); a Presentation, slide, shape or table cell. A match
    may span runs: the run where it starts keeps its formatting and receives ``new``. A
    picture or field mark in a Word run is kept. ``count`` caps the replacements.
    """
    kind = _kind(target)
    done = 0

    def left():
        return None if count is None else count - done

    if kind == "docx":
        for p in _docx_paragraph_elements(target):
            if count is not None and done >= count:
                break
            runs = [_DocxRun(r) for r in _docx_runs(p)]
            done += _replace_in_runs(runs, old, new, left())
        return done
    if kind == "xlsx":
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
            done += hits
        return done
    if kind == "pptx":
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
            done += _replace_in_runs(list(runs), old, new, left())
        return done
    raise ValueError("replace_text needs a docx, xlsx or pptx object")


def _new_run_like(p, rpr_source):
    """Append an empty w:r to ``p`` carrying a copy of ``rpr_source`` (a w:rPr) when given."""
    from docx.oxml import OxmlElement

    run = OxmlElement("w:r")
    if rpr_source is not None:
        run.append(copy.deepcopy(rpr_source))
    p.append(run)
    return run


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
    runs = _docx_runs(first)
    if runs:
        keep = runs[0]
        for run in runs[1:]:
            run.getparent().remove(run)
    else:
        mark = first.find(f"{_w('pPr')}/{_w('rPr')}")
        rpr = None
        if mark is not None:
            rpr = copy.deepcopy(mark)
            for change in list(rpr):
                if change.tag in (_w("ins"), _w("del"), _w("rPrChange")):
                    rpr.remove(change)
        keep = _new_run_like(first, rpr)
    _DocxRun(keep).text = text


def _set_pptx_frame(frame, text):
    paragraphs = list(frame.paragraphs)
    first = paragraphs[0]
    for extra in paragraphs[1:]:
        extra._p.getparent().remove(extra._p)
    runs = list(first.runs)
    if runs:
        runs[0].text = text
        for run in runs[1:]:
            run._r.getparent().remove(run._r)
        return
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


def set_cell_text(cell, text):
    """Set a cell's text keeping its format: Word or PowerPoint table cell, shape, or Excel cell."""
    text = "" if text is None else str(text)
    if hasattr(cell, "_tc") and _kind(cell) == "docx":
        _set_docx_paragraphs(cell._tc, text)
        return cell
    if _kind(cell) == "pptx" and hasattr(cell, "text_frame"):
        _set_pptx_frame(cell.text_frame, text)
        return cell
    if _kind(cell) == "xlsx" and hasattr(cell, "coordinate"):
        cell.value = text
        return cell
    raise ValueError(
        "set_cell_text needs a Word/PowerPoint table cell, a shape or an Excel cell"
    )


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


def copy_block(doc, start, end=None, after=None):
    """Deep-copy body blocks start..end (inclusive) and insert them after block ``after``.

    ``after=None`` appends them at the end of the body, before its section properties.
    Returns the new blocks' indexes. Tables, runs, colors and borders are copied as they are.
    """
    elements = _block_elements(doc)
    start = _index(start, len(elements), "start")
    end = start if end is None else _index(end, len(elements), "end")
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
        anchor = elements[_index(after, len(elements), "after")]
        for clone in reversed(copies):
            anchor.addnext(clone)
    now = _block_elements(doc)
    return [now.index(clone) for clone in copies]


def delete_block(doc, start, end=None):
    """Remove body blocks start..end (inclusive); the section properties always stay."""
    elements = _block_elements(doc)
    start = _index(start, len(elements), "start")
    end = start if end is None else _index(end, len(elements), "end")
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


def insert_table_row_like(table, src_row, at=None, clear=True):
    """Insert a deep copy of row ``src_row`` so it becomes row ``at`` (default: right below).

    With ``clear`` each cell keeps its first run's format with empty text; fill it with
    set_cell_text. Returns the new row.
    """
    rows = table._tbl.tr_lst
    source = rows[_index(src_row, len(rows), "src_row")]
    position = (rows.index(source) + 1) if at is None else at
    if not isinstance(position, int) or isinstance(position, bool):
        raise TypeError("at must be an int")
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
        elif merged.max_row >= at:
            merged.expand(down=amount)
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
    names = list(book.defined_names.values()) + list(ws.defined_names.values())
    for name in names:
        text = name.attr_text or ""
        if "!" in text:
            shifted = _shift_formula("=" + text, at, amount, title, None, extend)
            name.attr_text = shifted[1:]
    for key in sorted((k for k in ws.row_dimensions if k >= at), reverse=True):
        dimension = copy.copy(ws.row_dimensions[key])
        dimension.index = key + amount
        ws.row_dimensions[key + amount] = dimension
        del ws.row_dimensions[key]


def copy_row_style(ws, src_row, dst_row):
    """Copy cell styles (font, fill, border, number format, alignment) and height of a row."""
    for (row, column), cell in list(ws._cells.items()):
        if row != src_row or not cell.has_style:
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
            target.value = Translator(value, origin=cell.coordinate).translate_formula(
                target.coordinate
            )


def insert_row_like(ws, src_row, at=None, formulas=True, extend=None):
    """Insert an empty row at ``at`` (default: right below ``src_row``) styled like ``src_row``.

    Rows below shift down: every formula of the workbook, merged cells, tables, filters,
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
    source = src_row + 1 if src_row >= at else src_row
    copy_row_style(ws, source, at)
    if formulas:
        _copy_formulas(ws, source, at)
    return at


def append_row_like(ws, src_row=None, values=None, formulas=True):
    """Append a row below the last one, styled like ``src_row`` (default: the last row).

    ``values`` fill the columns from A; a string starting with "=" is a formula. With
    ``formulas`` the source row's formulas fill the columns ``values`` leaves empty.
    Returns the new row number.
    """
    last = ws.max_row
    source = last if src_row is None else src_row
    row = last + 1
    copy_row_style(ws, source, row)
    given = set()
    for offset, value in enumerate(values or (), start=1):
        if value is None:
            continue
        ws.cell(row=row, column=offset).value = value
        given.add(offset)
    if formulas:
        columns = {c for (r, c) in ws._cells if r == source} - given
        _copy_formulas(ws, source, row, columns)
    return row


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
    if not values:
        for row in sheet.iter_rows():
            for cell in row:
                if type(cell).__name__ != "MergedCell":
                    cell.value = None
    wanted = wb.sheetnames.index(src_name) + 1
    wb.move_sheet(sheet, offset=wanted - wb.sheetnames.index(new_name))
    return sheet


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
