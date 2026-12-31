"""Inspect workbook XML and replace literal cells while retaining formula/cache/style package data."""

import io
import json
import logging
import math
import re
import zipfile
from datetime import datetime, timedelta

from lxml import etree

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import office_hidden
from src.infrastructure.ooxml_tree import parse_verified_xml, picture_count
from src.infrastructure.file_content_verifier import resolve_target
from src.application.services.xlsx_contract import (
    CACHE_STATUS,
    MAX_DISPLAY_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_READ_BYTES,
    MAX_TEXT_BYTES,
    XLSX_VERSION,
    coordinate,
    valid_text,
    validate_plan,
    validate_view,
)

logger = logging.getLogger(__name__)
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
P = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def reject():
    """Reject unsupported or ambiguous workbook structure without exposing parser diagnostics."""
    raise StoragePolicyError("invalid_xlsx_content", 415)


def parse_xml(data):
    """Parse preverified XML; a part past the worker memory is a reader limit."""
    return parse_verified_xml(data, "xlsx_limits_exceeded")


def native_text(node):
    """Collect inline/shared string text without evaluating rich text or phonetic metadata."""
    if node is None:
        return ""
    return "".join(
        item.text or ""
        for item in node.iter(S + "t")
        if item.getparent().tag != S + "rPh"
    )


def workbook_parts(package):
    """Resolve unique sheet relationships and retain the package-native sheet roots."""
    book = parse_xml(package.read("xl/workbook.xml"))
    relationships = parse_xml(package.read("xl/_rels/workbook.xml.rels"))
    parts = []
    targets = set()
    sheets = book.findall(S + "sheets/" + S + "sheet")
    if not 1 <= len(sheets) <= 100:
        raise StoragePolicyError("xlsx_limits_exceeded", 413)
    for sheet in sheets:
        matches = [
            rel
            for rel in relationships
            if rel.get("Id") == sheet.get(R + "id")
            and rel.get("Type", "").endswith(("/worksheet", "/chartsheet"))
        ]
        if len(matches) != 1:
            reject()
        path = resolve_target("xl", matches[0].get("Target", ""))
        if path is None or path in targets:
            reject()
        targets.add(path)
        root = parse_xml(package.read(path))
        if root.tag != S + matches[0].get("Type").rpartition("/")[2]:
            reject()
        parts.append(
            (int(sheet.get("sheetId", "0")), sheet.get("name", ""), path, root)
        )
    return parts


def string_table(package):
    """Bound shared strings before resolving any cell references or duplicating string values."""
    values = []
    if "xl/sharedStrings.xml" not in package.namelist():
        return values
    root = parse_xml(package.read("xl/sharedStrings.xml"))
    if root.tag != S + "sst":
        reject()
    total = 0
    for item in root.findall(S + "si"):
        text = native_text(item)
        total += len(text.encode("utf-8"))
        if len(values) >= 100000 or total > MAX_TEXT_BYTES:
            raise StoragePolicyError("xlsx_limits_exceeded", 413)
        values.append((text, any(child.tag != S + "t" for child in item)))
    return values


# Date/time number-format helpers. They are deliberately NOT applied to the native view:
# ADR-028 keeps that view lexical (the stored serial is the value an API client edits and the
# value chunks are built from), so a date shown to the model needs an explicit, versioned
# display field in the workbook contract rather than a rewritten value.
# Built-in number formats that show a date or a time (ECMA-376 18.8.30, plus the East Asian
# locale ids that Excel also maps to dates or times). Ids 34, 35, 52, 53, 55 and 56 are a time
# in some East Asian locales and a date in others, so without a declared format code they get
# no display text: the raw serial is kept rather than a guessed value.
LOCALE_DEPENDENT_FORMATS = frozenset({34, 35, 52, 53, 55, 56})
BUILTIN_DATE_FORMATS = (
    frozenset([*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59)])
    - LOCALE_DEPENDENT_FORMATS
)
BUILTIN_FORMAT_CODES = {
    14: "yyyy-mm-dd",
    15: "d-mmm-yy",
    16: "d-mmm",
    17: "mmm-yy",
    18: "h:mm AM/PM",
    19: "h:mm:ss AM/PM",
    20: "h:mm",
    21: "h:mm:ss",
    22: "yyyy-mm-dd h:mm",
    # Time-only in every East Asian locale (h"时"mm"分", h"時"mm"分"ss"秒", ...).
    32: "h:mm",
    33: "h:mm:ss",
    45: "mm:ss",
    46: "[h]:mm:ss",
    47: "mm:ss.0",
}
# Quoted literals, escaped characters, padding/fill characters and bracketed colour, locale or
# condition sections carry no date tokens; elapsed-time brackets like [h] are kept apart.
FORMAT_NOISE = re.compile(r'"[^"]*"|\\.|[_*].|\[(?![hms]+\])[^\]]*\]', re.IGNORECASE)
# The largest serial Excel shows as a date: 9999-12-31.
MAX_DATE_SERIAL = 2958466


def date_shape(code):
    """Return (has_date, has_time, elapsed) for a number format code, or None for a non-date one."""
    section = FORMAT_NOISE.sub("", code.split(";", 1)[0]).lower()
    elapsed = bool(re.search(r"\[[hms]+\]", section))
    has_time = "h" in section or "s" in section or elapsed
    # "m" alone is a month unless the format also shows hours or seconds.
    has_date = "d" in section or "y" in section or ("m" in section and not has_time)
    if not (has_date or has_time):
        return None
    return has_date, has_time, elapsed


def date_styles(package):
    """Map each cellXfs index that uses a date or time number format to its format shape."""
    if "xl/styles.xml" not in package.namelist():
        return 1, {}
    styles = parse_xml(package.read("xl/styles.xml"))
    xfs = styles.findall(S + "cellXfs/" + S + "xf")
    if not 1 <= len(xfs) <= 10000:
        raise StoragePolicyError("xlsx_limits_exceeded", 413)
    custom = {}
    for item in styles.findall(S + "numFmts/" + S + "numFmt"):
        identifier = item.get("numFmtId", "")
        if identifier.isascii() and identifier.isdecimal():
            custom[int(identifier)] = item.get("formatCode", "")
    shapes = {}
    for index, xf in enumerate(xfs):
        identifier = xf.get("numFmtId", "0")
        if not identifier.isascii() or not identifier.isdecimal():
            continue
        number = int(identifier)
        if number in custom:
            code = custom[number]
            shape = date_shape(code)
        elif number in BUILTIN_DATE_FORMATS:
            code = BUILTIN_FORMAT_CODES.get(number)
            shape = date_shape(code or "yyyy-mm-dd")
        else:
            shape = None
        if shape is not None:
            # The declared code wins, so its seconds field decides what is shown.
            shapes[index] = (*shape, code)
    return len(xfs), shapes


def uses_1904(package):
    """Report whether the workbook counts serial dates from 1904 instead of 1900."""
    book = parse_xml(package.read("xl/workbook.xml"))
    properties = book.find(S + "workbookPr")
    return properties is not None and properties.get("date1904", "").lower() in {
        "1",
        "true",
    }


def serial_text(raw, shape, epoch_1904):
    """Render a stored serial number as an ISO date/time text, or None when it is not one."""
    has_date, has_time, elapsed, code = shape
    try:
        serial = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(serial) or not 0 <= serial < MAX_DATE_SERIAL:
        return None
    seconds = round(serial * 86400)
    show_seconds = "s" in FORMAT_NOISE.sub("", (code or "").split(";", 1)[0]).lower()
    if elapsed:
        hours, rest = divmod(seconds, 3600)
        minutes, second = divmod(rest, 60)
        return f"{hours}:{minutes:02d}" + (f":{second:02d}" if show_seconds else "")
    days, clock = divmod(seconds, 86400)
    hour, rest = divmod(clock, 3600)
    minute, second = divmod(rest, 60)
    time_text = f"{hour:02d}:{minute:02d}" + (f":{second:02d}" if show_seconds else "")
    if not has_date:
        return time_text
    try:
        if epoch_1904:
            day = datetime(1904, 1, 1) + timedelta(days=days)
        elif days < 1 or days == 60:
            # Day 0 and Excel's fictitious 1900-02-29 have no real calendar date.
            return None
        else:
            day = datetime(1899, 12, 31 if days < 60 else 30) + timedelta(days=days)
    except (OverflowError, ValueError):
        # Past 9999-12-31 for this epoch (Excel shows #####): keep the raw serial.
        return None
    date_text = day.strftime("%Y-%m-%d")
    return f"{date_text} {time_text}" if has_time else date_text


def add_display_dates(package, view):
    """Add a ``display`` ISO date/time to number cells styled as dates (model-facing reads only).

    The native view keeps its lexical values (ADR-028); this only adds a field the text
    renderer prefers, for literal numbers and for a formula's cached number.
    """
    _, shapes = date_styles(package)
    if not shapes:
        return view
    epoch_1904 = uses_1904(package)
    for sheet in view["sheets"]:
        for cell in sheet["cells"]:
            shape = shapes.get(cell.get("style_index"))
            if shape is None or cell.get("kind") not in (None, "n"):
                continue
            raw = cell["value"] if cell["formula"] is None else cell["cached_value"]
            try:
                text = serial_text(raw, shape, epoch_1904)
            except (ArithmeticError, ValueError, TypeError):
                # A date that cannot be shown leaves only that cell without display text.
                text = None
            if text is not None:
                cell["display"] = text
    return view


def encode_read_view(package, view, display):
    """Serialize a read view; a display read adds date texts within its own byte budget.

    The lexical view is bounded exactly as a native read, so "read" and "display" accept the
    same workbooks. If the display fields would not fit their budget, the plain lexical view
    is returned instead of failing the read.
    """
    data = json.dumps(view, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_READ_BYTES:
        raise StoragePolicyError("xlsx_limits_exceeded", 413)
    if not display:
        return data
    shown = json.dumps(
        add_display_dates(package, view), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    if len(shown) > MAX_DISPLAY_BYTES:
        logger.info("xlsx_display_skipped reason=display_budget")
        return data
    return shown


TRUE = ("1", "true")
# A custom number format with three empty sections shows nothing at all.
EMPTY_FORMAT = re.compile(r"\s*;\s*;\s*;\s*")


def style_hidden(package):
    """Map each cellXfs index whose format, font colour or size hides its value to a kind.

    ``;;;`` formats are "vanish"; a font colour with contrast under 1.5 against the cell
    fill (white without a solid fill) is "low_contrast"; a font of at most 4 pt is "tiny".
    Theme and indexed colours are not resolved.
    """
    if "xl/styles.xml" not in package.namelist():
        return {}
    styles = parse_xml(package.read("xl/styles.xml"))
    codes = {
        item.get("numFmtId", ""): item.get("formatCode", "")
        for item in styles.findall(S + "numFmts/" + S + "numFmt")
    }
    fonts = styles.findall(S + "fonts/" + S + "font")
    fills = styles.findall(S + "fills/" + S + "fill")

    def pick(items, raw):
        try:
            index = int(raw or "0")
        except ValueError:
            return None
        return items[index] if 0 <= index < len(items) else None

    kinds = {}
    for index, xf in enumerate(styles.findall(S + "cellXfs/" + S + "xf")):
        if EMPTY_FORMAT.fullmatch(codes.get(xf.get("numFmtId", "0"), "")):
            kinds[index] = "vanish"
            continue
        font = pick(fonts, xf.get("fontId"))
        fill = pick(fills, xf.get("fillId"))
        background = None
        pattern = None if fill is None else fill.find(S + "patternFill")
        if pattern is not None and pattern.get("patternType") == "solid":
            color = pattern.find(S + "fgColor")
            background = None if color is None else color.get("rgb")
        color = None if font is None else font.find(S + "color")
        if color is not None and office_hidden.low_contrast(
            color.get("rgb"), background
        ):
            kinds[index] = "low_contrast"
            continue
        size = None if font is None else font.find(S + "sz")
        try:
            points = float(size.get("val")) if size is not None else None
        except (TypeError, ValueError):
            points = None
        if points is not None and points * 2 <= office_hidden.SIZE_MAX_HALF_POINTS:
            kinds[index] = "tiny"
    return kinds


def column_hidden(root):
    """(first, last, kind) of every hidden or zero-width column range of a worksheet."""
    ranges = []
    for column in root.findall(S + "cols/" + S + "col"):
        try:
            first, last = int(column.get("min", "0")), int(column.get("max", "0"))
            width = float(column.get("width")) if column.get("width") else None
        except ValueError:
            continue
        if column.get("hidden") in TRUE:
            ranges.append((first, last, "vanish"))
        elif width is not None and width <= 0:
            ranges.append((first, last, "zero_size"))
    return ranges


MAX_COLUMN = 16384


def column_kinds(ranges):
    """Map each column number to the kind of the first range covering it.

    Each column is assigned once (a skip list jumps over assigned columns), so a sheet with
    many overlapping ranges costs O(ranges + columns), not O(ranges) per cell.
    """
    kinds = {}
    if not ranges:
        return kinds
    skip = list(range(MAX_COLUMN + 2))

    def free(column):
        root = column
        while skip[root] != root:
            root = skip[root]
        while skip[column] != root:
            skip[column], column = root, skip[column]
        return root

    for first, last, kind in ranges:
        last = min(last, MAX_COLUMN)
        column = free(max(first, 1))
        while column <= last:
            kinds[column] = kind
            skip[column] = column + 1
            column = free(column + 1)
    return kinds


def row_hidden(row):
    """vanish for a hidden row, zero_size for a zero-height one, else None."""
    if row.get("hidden") in TRUE:
        return "vanish"
    try:
        if row.get("ht") is not None and float(row.get("ht")) <= 0:
            return "zero_size"
    except ValueError:
        return None
    return None


def sheet_states(package):
    """Map sheetId to "vanish" for every hidden or veryHidden sheet."""
    book = parse_xml(package.read("xl/workbook.xml"))
    states = {}
    for sheet in book.findall(S + "sheets/" + S + "sheet"):
        if sheet.get("state") in ("hidden", "veryHidden"):
            try:
                states[int(sheet.get("sheetId", "0"))] = "vanish"
            except ValueError:
                continue
    return states


def picture_parts(package):
    """The parts that place pictures on sheets: drawings, and pictures held in cells."""
    return [
        name
        for name in package.namelist()
        if re.fullmatch(r"xl/drawings/[^/]+\.xml", name)
        or name == "xl/richData/richValueRel.xml"
    ]


def inspect_workbook(package, parts, mark_hidden=False):
    """Build bounded native sheets/cells/formulas/styles with explicit uncomputed cache semantics.

    With ``mark_hidden`` (ADR-222 §12.6, reads a model sees) every sheet says whether it is
    hidden and a cell no reader sees carries its ``hidden`` kind, and the view counts the
    ``pictures`` on the sheets.
    """
    styled = style_hidden(package) if mark_hidden else {}
    states = sheet_states(package) if mark_hidden else {}
    shared = string_table(package)
    style_count = 1
    if "xl/styles.xml" in package.namelist():
        styles = parse_xml(package.read("xl/styles.xml"))
        style_count = len(styles.findall(S + "cellXfs/" + S + "xf"))
        if not 1 <= style_count <= 10000:
            raise StoragePolicyError("xlsx_limits_exceeded", 413)
    sheets = []
    total = count = 0
    for sheet_id, name, _, root in parts:
        merged = [
            item.get("ref", "")
            for item in root.findall(S + "mergeCells/" + S + "mergeCell")
        ]
        if len(merged) > 10000:
            raise StoragePolicyError("xlsx_limits_exceeded", 413)
        ranges = []
        for reference in merged:
            endpoints = reference.split(":")
            if len(endpoints) != 2:
                reject()
            ranges.append(tuple(map(coordinate, endpoints)))
        cells = []
        seen_rows = set()
        columns = column_kinds(column_hidden(root)) if mark_hidden else {}
        for row in root.findall(S + "sheetData/" + S + "row"):
            row_id = int(row.get("r", "0"))
            if not 1 <= row_id <= 1048576 or row_id in seen_rows:
                reject()
            seen_rows.add(row_id)
            row_kind = row_hidden(row) if mark_hidden else None
            across = [r for r in ranges if r[0][1] <= row_id <= r[1][1]]
            for node in row.findall(S + "c"):
                address = node.get("r", "")
                column, row_number = coordinate(address)
                if row_number != row_id:
                    reject()
                kind = node.get("t", "n")
                raw = node.find(S + "v")
                raw = None if raw is None else raw.text
                formula = node.find(S + "f")
                rich = False
                if kind == "s":
                    if (
                        raw is None
                        or not raw.isascii()
                        or not raw.isdecimal()
                        or int(raw) >= len(shared)
                    ):
                        reject()
                    value, rich = shared[int(raw)]
                elif kind == "inlineStr":
                    inline = node.find(S + "is")
                    value = native_text(inline)
                    rich = inline is not None and any(
                        child.tag != S + "t" for child in inline
                    )
                else:
                    value = raw
                is_merged = any(start[0] <= column <= end[0] for start, end in across)
                cell = {
                    "cell": address,
                    "kind": kind,
                    "value": value if formula is None else None,
                    "formula": None if formula is None else formula.text or "",
                    "formula_attributes": {}
                    if formula is None
                    else dict(formula.attrib),
                    "cached_value": raw if formula is not None else None,
                    "style_index": int(node.get("s", "0")),
                    "editable": formula is None
                    and not rich
                    and not is_merged
                    and kind in ("n", "s", "inlineStr", "b")
                    and all(child.tag in (S + "v", S + "is") for child in node)
                    and set(node.attrib) <= {"r", "s", "t"},
                }
                if mark_hidden:
                    hidden = row_kind or columns.get(column)
                    hidden = hidden or styled.get(cell["style_index"])
                    if hidden is not None:
                        cell["hidden"] = hidden
                for text in (cell["value"], cell["formula"], cell["cached_value"]):
                    if text is not None:
                        try:
                            valid_text(text)
                        except ValueError:
                            raise StoragePolicyError(
                                "xlsx_limits_exceeded", 413
                            ) from None
                        total += len(text.encode("utf-8"))
                count += 1
                if count > 50000 or total > MAX_TEXT_BYTES:
                    raise StoragePolicyError("xlsx_limits_exceeded", 413)
                cells.append(cell)
        sheet = {
            "sheet_id": sheet_id,
            "name": name,
            "cells": cells,
            "merged_ranges": merged,
        }
        if root.tag == S + "chartsheet":
            sheet["chart"] = True
        if mark_hidden:
            sheet["hidden"] = states.get(sheet_id)
        sheets.append(sheet)
    result = validate_view(
        {
            "processor": XLSX_VERSION,
            "formula_cache_status": CACHE_STATUS,
            "style_count": style_count,
            "sheets": sheets,
            **(
                {
                    "pictures": picture_count(
                        package, picture_parts(package), "xlsx_limits_exceeded"
                    )
                }
                if mark_hidden
                else {}
            ),
        }
    )
    logger.info("xlsx_content_inspected sheets=%d cells=%d", len(sheets), count)
    return result


def rewrite_workbook(package, parts, view, payload):
    """Edit supported existing literal values and preserve formula nodes and unrelated members."""
    plan = validate_plan(payload)
    if any(name.lower().startswith("_xmlsignatures/") for name in package.namelist()):
        raise StoragePolicyError("unsupported_xlsx_edit", 422)
    lookup = {
        sheet["sheet_id"]: {cell["cell"]: cell for cell in sheet["cells"]}
        for sheet in view["sheets"]
    }
    roots = {sheet_id: (path, root) for sheet_id, _, path, root in parts}
    nodes = {
        sheet_id: {
            node.get("r"): node
            for node in root.findall(S + "sheetData/" + S + "row/" + S + "c")
        }
        for sheet_id, _, _, root in parts
    }
    changed = set()
    for edit in plan.edits:
        cell = lookup.get(edit.sheet_id, {}).get(edit.cell)
        if cell is None:
            raise StoragePolicyError("xlsx_edit_not_found", 422)
        if not cell["editable"]:
            raise StoragePolicyError("unsupported_xlsx_edit", 422)
        node = nodes[edit.sheet_id][edit.cell]
        for child in list(node):
            node.remove(child)
        node.set("t", {"string": "inlineStr", "number": "n", "boolean": "b"}[edit.kind])
        if edit.kind == "string":
            text = etree.SubElement(etree.SubElement(node, S + "is"), S + "t")
            text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            text.text = edit.value
        else:
            etree.SubElement(node, S + "v").text = (
                ("1" if edit.value else "0") if edit.kind == "boolean" else edit.value
            )
        changed.add(edit.sheet_id)
    inspect_workbook(package, parts)
    replacements = {}
    for sheet_id in changed:
        path, root = roots[sheet_id]
        xml = etree.tostring(
            root, encoding="UTF-8", xml_declaration=True, standalone=True
        )
        if len(xml) > 2 * 1024 * 1024:
            raise StoragePolicyError("xlsx_limits_exceeded", 413)
        replacements[path] = xml
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", allowZip64=False) as target:
        target.comment = package.comment
        for info in package.infolist():
            target.writestr(
                info, replacements.get(info.filename, package.read(info.filename))
            )
    data = output.getvalue()
    if len(data) > MAX_OUTPUT_BYTES:
        raise StoragePolicyError("xlsx_limits_exceeded", 413)
    logger.info(
        "xlsx_content_rewritten edits=%d changed_sheets=%d",
        len(plan.edits),
        len(changed),
    )
    return data
