"""Read the first part of a Word file or workbook that is over the bounds of the normal readers.

The sandboxed worker stops parsing each part once enough is read and hands what it has to the
normal readers, so the view has their shape and hidden content is marked the same way.
"""

import contextlib
import io
import json
import logging
import os
import re
import zipfile

from src.application.services.file_storage_policy import StoragePolicyError

logger = logging.getLogger(__name__)
FIRST_WALL_SECONDS = 30
# Well under what the views may hold (50,000 cells, 10,000 paragraphs, 20,000 runs, 1 MiB).
MAX_CELLS = 20_000
MAX_PARAGRAPHS = 6_000
MAX_RUNS = 12_000
MAX_TABLE_CELLS = 6_000
MAX_TEXT = 700 * 1024
MAX_SHARED_STRINGS = 5_000_000
# What a worker may unpack of one part before it stops.
MAX_PART_BYTES = 512 * 1024**2
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


# ---------------------------------------------------------------------------------------------
# The host side.


@contextlib.contextmanager
def long_file_passes(suffix):
    """Let a Word file or workbook that the check calls too large through.

    Only for a check before read_view, which reads the start of such a file and nothing else.
    """
    try:
        yield
    except StoragePolicyError as error:
        if suffix not in ("docx", "xlsx") or error.code != "document_too_large":
            raise


def part_note(view_kind, read):
    """One Vietnamese line saying how much was read, or "" when nothing was left out."""
    if view_kind == "docx":
        return (
            "Tài liệu Word này rất dài nên Aevra mới đọc phần đầu, khoảng "
            f"{read['percent']}% phần nội dung."
        )
    cut = [
        # The line stands among the host's: a name in it is no longer than Excel allows.
        f"“{' '.join(item['name'].split())[:31]}” đến dòng {item['row']}"
        # Not every program writes how many rows there are.
        + (f" trên {item['rows']}" if item["rows"] > item["row"] else "")
        for item in read["sheets"]
        if item["cut"]
    ]
    if not cut:
        return ""
    more = f" và {len(cut) - 10} trang tính khác" if len(cut) > 10 else ""
    return (
        "Bảng tính này rất lớn nên Aevra mới đọc phần đầu của từng trang tính: "
        + "; ".join(cut[:10])
        + more
        + ". Tổng, trung bình hay số dòng tính từ phần này chưa phải của cả tệp."
    )


def checked_read(kind, read):
    """The worker's account of what it read, or None when it is not one."""
    if kind == "docx":
        percent = read.get("percent") if isinstance(read, dict) else None
        return read if type(percent) is int and 0 <= percent <= 100 else None
    sheets = read.get("sheets") if isinstance(read, dict) else None
    good = isinstance(sheets, list) and all(
        isinstance(item, dict)
        and set(item) == {"name", "row", "rows", "cut"}
        and isinstance(item["name"], str)
        and type(item["row"]) is int
        and type(item["rows"]) is int
        and type(item["cut"]) is bool
        for item in sheets
    )
    return read if good else None


def read_first_part(source, suffix):
    """Return (view, note) of the first part of an open DOCX or XLSX file over the readers' bounds.

    ``view`` is what process_docx or process_xlsx returns with hidden content marked. ``note``
    says in one line how much was read. Raises StoragePolicyError when not even that is possible.
    """
    from src.application.services import docx_contract, xlsx_contract
    from src.infrastructure.file_formats import run_worker

    header, data = run_worker(["first", suffix], source, seconds=FIRST_WALL_SECONDS)
    try:
        payload = json.loads(data)
        read = checked_read(suffix, payload["read"])
        view = payload["view"]
    except (ValueError, KeyError, TypeError, RecursionError):
        read = view = None
    if header != {"first": suffix} or read is None:
        raise StoragePolicyError("extraction_unavailable", 503)
    contract = docx_contract if suffix == "docx" else xlsx_contract
    view = contract.validate_view(view)
    logger.info(
        "office_first_part_read suffix=%s units=%d",
        suffix,
        len(view["paragraphs"]) if suffix == "docx" else len(view["sheets"]),
    )
    return view, part_note(suffix, read)


def read_view(read, source, suffix):
    """``read(source)``, or the first part when the file is over the bounds of that reader.

    The view of a first part has the line of read_first_part under "part".
    """
    try:
        return read(source)
    except StoragePolicyError as error:
        if suffix not in ("docx", "xlsx") or error.code not in (
            f"{suffix}_limits_exceeded",
            f"{suffix}_processing_timeout",
        ):
            raise
    view, note = read_first_part(source, suffix)
    return {**view, "part": note}


# ---------------------------------------------------------------------------------------------
# The worker side.


class Counted(io.RawIOBase):
    """A package member that counts what was unpacked and stops at the bound."""

    def __init__(self, member):
        """Wrap an open member."""
        self.member, self.used = member, 0

    def read(self, size=-1):
        """Read at most the bound over the whole part."""
        data = self.member.read(min(size, 65536) if size and size > 0 else 65536)
        self.used += len(data)
        if self.used > MAX_PART_BYTES:
            raise StoragePolicyError("document_too_large", 413, "expanded")
        return data


def parse_until(stream, tags, enough):
    """Parse a part until ``enough(element)`` is true; return (root so far, whether it stopped)."""
    from lxml import etree

    events = etree.iterparse(
        stream,
        events=("end",),
        tag=tags,
        resolve_entities=False,
        load_dtd=False,
        no_network=True,
        huge_tree=False,
    )
    last = None
    for _, element in events:
        last = element
        if enough(element):
            return element.getroottree().getroot(), True
    return (events.root if last is None else last.getroottree().getroot()), False


class Trimmed:
    """A package whose shared strings are only those the read cells use."""

    def __init__(self, package, strings):
        """Take the open package and the new string table."""
        self.package, self.strings = package, strings

    def namelist(self):
        """The members of the package, always with a string table."""
        return list({*self.package.namelist(), "xl/sharedStrings.xml"})

    def read(self, name):
        """A member, or the new string table."""
        if name == "xl/sharedStrings.xml":
            return self.strings
        with self.package.open(name) as member:
            data = member.read(MAX_PART_BYTES // 16 + 1)
        if len(data) > MAX_PART_BYTES // 16:
            raise StoragePolicyError("document_too_large", 413, "xml_part")
        return data


def first_paragraphs(package):
    """(view, account) of the start of a Word body."""
    from src.infrastructure.docx_content import inspect_document

    paragraphs = runs = cells = size = 0

    def enough(element):
        """Count what the view bounds and stop before the first of them."""
        nonlocal paragraphs, runs, cells, size
        if element.tag == W + "t":
            size += len((element.text or "").encode("utf-8"))
        elif element.tag == W + "p":
            paragraphs += 1
        elif element.tag == W + "r":
            runs += 1
        else:
            cells += 1
        return (
            paragraphs >= MAX_PARAGRAPHS
            or runs >= MAX_RUNS
            or cells >= MAX_TABLE_CELLS
            or size >= MAX_TEXT
        )

    name = "word/document.xml"
    with package.open(name) as member:
        stream = Counted(member)
        root, cut = parse_until(stream, [W + x for x in ("p", "r", "tc", "t")], enough)
        whole = max(1, package.getinfo(name).file_size)
        percent = min(99, max(1, stream.used * 100 // whole)) if cut else 100
        view = inspect_document(package, root, mark_hidden=True)
    return view, {"percent": percent}


def shared_strings(package, wanted):
    """{old index: text} of the strings the read cells use."""
    from lxml import etree

    from src.infrastructure.xlsx_content import native_text

    found = {}
    if not wanted or "xl/sharedStrings.xml" not in package.namelist():
        return found
    last = max(wanted)
    with package.open("xl/sharedStrings.xml") as member:
        items = etree.iterparse(
            Counted(member),
            events=("end",),
            tag=S + "si",
            resolve_entities=False,
            load_dtd=False,
            no_network=True,
        )
        for number, (_, item) in enumerate(items):
            if number in wanted:
                found[number] = native_text(item)
            if number >= last or number >= MAX_SHARED_STRINGS:
                break
            # Read strings are dropped, so a long table costs no memory.
            item.clear()
            while item.getprevious() is not None:
                del item.getparent()[0]
    return found


def last_row(root, rows):
    """The last row of a sheet: what the file says, or what was read of a whole sheet."""
    dimension = root.find(S + "dimension")
    match = re.search(
        r"([0-9]{1,7})$", "" if dimension is None else dimension.get("ref", "")
    )
    return max(int(match[1]) if match else 0, rows)


def first_rows(package):
    """(view, account) of the first rows of every sheet of a workbook."""
    from lxml import etree

    from src.infrastructure.file_content_verifier import resolve_target
    from src.infrastructure.xlsx_content import (
        add_display_dates,
        inspect_workbook,
        parse_xml,
    )

    plain = Trimmed(package, b"")
    book = parse_xml(plain.read("xl/workbook.xml"))
    rels = {
        rel.get("Id"): rel
        for rel in parse_xml(plain.read("xl/_rels/workbook.xml.rels"))
    }
    relation = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    sheets = book.findall(S + "sheets/" + S + "sheet")
    if not 1 <= len(sheets) <= 100:
        raise StoragePolicyError("document_too_large", 413, "reader")
    parts, stopped = [], []
    left = MAX_CELLS
    for number, sheet in enumerate(sheets):
        path = resolve_target("xl", rels[sheet.get(relation)].get("Target", ""))
        # What a small sheet does not use goes to the ones after it.
        share, count = max(1, left // (len(sheets) - number)), 0

        def enough(element):
            """Stop once this sheet has its share of cells."""
            nonlocal count
            count += 1
            return count >= share

        with package.open(path) as member:
            root, cut = parse_until(Counted(member), [S + "c"], enough)
        left = max(0, left - count)
        if cut:
            # The parser was ahead of the count: keep whole rows only.
            rows, kept = root.findall(S + "sheetData/" + S + "row"), 0
            for at, row in enumerate(rows):
                kept += len(row)
                if kept > share and at or at == len(rows) - 1 and at:
                    row.getparent().remove(row)
        parts.append(
            (int(sheet.get("sheetId", "0")), sheet.get("name", ""), path, root)
        )
        stopped.append(cut)
    wanted = {
        int(node.findtext(S + "v"))
        for *_, root in parts
        for node in root.iter(S + "c")
        if node.get("t") == "s" and (node.findtext(S + "v") or "").isdecimal()
    }
    texts = shared_strings(package, wanted)
    table, places = etree.Element(S + "sst"), {}
    budget = MAX_TEXT // len(parts)
    account = []
    for (_, name, _, root), cut in zip(parts, stopped):
        used, final, full = 0, 0, False
        for row in root.findall(S + "sheetData/" + S + "row"):
            size = 0
            for node in row.findall(S + "c"):
                value = node.find(S + "v")
                if node.get("t") == "s" and value is not None:
                    old = int(value.text)
                    size += len(texts[old].encode("utf-8"))
                else:
                    size += sum(len((x.text or "").encode()) for x in node.iter())
            full = full or used + size > budget
            if full:
                row.getparent().remove(row)
                continue
            used += size
            final = int(row.get("r", "0"))
            for node in row.findall(S + "c"):
                value = node.find(S + "v")
                if node.get("t") == "s" and value is not None:
                    old = int(value.text)
                    if old not in places:
                        places[old] = len(places)
                        item = etree.SubElement(
                            etree.SubElement(table, S + "si"), S + "t"
                        )
                        item.text = texts[old]
                    value.text = str(places[old])
        cut = cut or full
        account.append(
            {"name": name, "row": final, "rows": last_row(root, final), "cut": cut}
        )
    trimmed = Trimmed(package, etree.tostring(table))
    view = inspect_workbook(trimmed, parts, mark_hidden=True)
    return add_display_dates(trimmed, view), {"sheets": account}


def worker_reply(suffix):
    """Read stdin as the first part of a file; return (header, bytes) with a finite error."""
    try:
        with os.fdopen(os.dup(0), "rb") as source, zipfile.ZipFile(source) as package:
            reader = {"docx": first_paragraphs, "xlsx": first_rows}[suffix]
            view, read = reader(package)
        data = json.dumps(
            {"view": view, "read": read}, ensure_ascii=False, separators=(",", ":")
        )
        return {"first": suffix}, data.encode("utf-8")
    except MemoryError:
        return {"error": "document_too_large"}, b""
    except StoragePolicyError as error:
        large = error.code.endswith(("exceeded", "too_large"))
        return {"error": "document_too_large" if large else "file_damaged"}, b""
    except Exception as error:
        logger.warning("office_first_part_failed error=%s", type(error).__name__)
        return {"error": "file_damaged"}, b""
