"""Render one validated office plan, convert one verified file with LibreOffice, or verify one
generated file, inside the creation sandbox.

Runs only under ``office_create.worker_command`` (bwrap: no network, uid nobody, cleared
environment, read-only root, private bounded /tmp). Input arrives on stdin; one JSON result
(base64 content plus namespace observations, the checks of a verified file, or a finite error)
leaves on stdout. Every output passes ``office_output_checks`` here before it is written.
"""

import base64
import csv
import hashlib
import html
import io
import json
import logging
import os
import re
import resource
import struct
import subprocess
import sys
import tempfile
import textwrap
import zipfile
from datetime import datetime, timezone
from pathlib import Path

LOGGER = logging.getLogger(__name__)
MAX_OUTPUT_BYTES = 25 * 1024 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024
# A checked output with every file it is compared with (each run mounts at most 50 MiB).
MAX_FRAME_BYTES = 128 * 1024 * 1024
LIBREOFFICE_SECONDS = 50
# Suffixes the verify mode checks for code.run outputs (ADR-209 §8.4).
VERIFY_SUFFIXES = ("docx", "xlsx", "pptx", "pdf", "svg", "json")
# ADR-222 §12.9: argv ['verify', suffix, 'open'] (files-layout outputs) also opens the file
# with its library (H7) and compares it with the user's inputs of that type (S5b). Its stdin
# is framed: FRAME_MAGIC, a count byte, one little-endian u64 length per body, the bodies
# (the output first, then at most MAX_COMPARE_INPUTS inputs: every file a run can mount).
OPEN_SUFFIXES = ("docx", "xlsx", "pptx")
FRAME_MAGIC = b"AOV1"
MAX_COMPARE_INPUTS = 10
HEADER_FILL = "D9E1F2"
# Office theme accent colors, one per scatter series in turn.
SERIES_COLORS = ("4472C4", "ED7D31", "A5A5A5", "FFC000", "5B9BD5", "70AD47")
HTML_STYLE = (
    "body{font-family:system-ui,sans-serif;max-width:48rem;margin:2rem auto;"
    "padding:0 1rem;line-height:1.5}table{border-collapse:collapse}"
    "th,td{border:1px solid #999;padding:.25rem .5rem}"
    "pre{background:#f4f4f4;padding:.5rem;overflow:auto}"
    "blockquote{border-left:3px solid #ccc;margin-left:0;padding-left:1rem}"
)
HTML_POLICY = "default-src 'none'; style-src 'unsafe-inline'"


class WorkerTimeout(Exception):
    """Report that LibreOffice exceeded its bound."""


def compact(value):
    """Drop whitespace so layout differences do not fail a reopen comparison."""
    return "".join(character for character in value if not character.isspace())


def subsequence(expected, actual):
    """Report whether expected appears in actual in order."""
    remaining = iter(actual)
    return all(any(item == candidate for candidate in remaining) for item in expected)


# ---------------------------------------------------------------------------------------------
# DOCX


def png_bytes(data):
    """Re-encode a verified raster upright as PNG (no metadata); return (bytes, width, height)."""
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = 20_000_000
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        # Phone photos store landscape pixels plus an EXIF turn; apply it before it is dropped.
        upright = ImageOps.exif_transpose(image)
        converted = upright.convert("RGBA" if "A" in upright.getbands() else "RGB")
    output = io.BytesIO()
    converted.save(output, format="PNG")
    return output.getvalue(), converted.width, converted.height


def build_docx(plan, images):
    """Build an A4 document from typed blocks with python-docx; no links, fields or macros."""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt

    from src.infrastructure.docx_style import (
        own_numbering,
        set_columns,
        short_dots,
        space_tables,
        style_document,
        style_title,
        title_index,
    )
    from src.infrastructure.form_docx import keep_row

    alignment = {
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
        "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
    }
    document = Document()
    style_document(document)
    section = document.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.left_margin = section.right_margin = Cm(2.2)
    section.top_margin = section.bottom_margin = Cm(2.2)
    styles = {style.name for style in document.styles}
    expected, tables, title, numbering = [], 0, title_index(plan), None
    for index, block in enumerate(plan["blocks"]):
        kind = block["type"]
        if kind == "heading":
            heading = document.add_heading(block["text"], level=block["level"])
            if index == title:
                style_title(heading)
            expected.append(block["text"])
        elif kind == "paragraph":
            style = "Quote" if block["style"] == "quote" and "Quote" in styles else None
            paragraph = document.add_paragraph(style=style)
            run = paragraph.add_run(block["text"])
            run.bold, run.italic = block["bold"] or None, block["italic"] or None
            paragraph.alignment = alignment[block["align"]]
            expected.append(block["text"])
        elif kind == "list":
            style = "List Number" if block["ordered"] else "List Bullet"
            items = [
                document.add_paragraph(item, style=style) for item in block["items"]
            ]
            expected.extend(block["items"])
            if block["ordered"]:
                before = [b["type"] for b in plan["blocks"][:index]]
                while before and before[-1] in ("image", "code"):
                    before.pop()
                # Steps go on across a picture or a listing; any other list starts at 1.
                split = len(before) < index and before[-1:] == ["list"]
                numbering = own_numbering(document, items, numbering if split else None)
        elif kind == "table":
            rows = ([block["header"]] if block["header"] else []) + block["rows"]
            table = document.add_table(rows=len(rows), cols=block["columns"])
            if "Table Grid" in styles:
                table.style = "Table Grid"
            for row_index, row in enumerate(rows):
                keep_row(
                    table.rows[row_index],
                    header=bool(block["header"]) and row_index == 0,
                )
                for column_index in range(block["columns"]):
                    value = row[column_index] if column_index < len(row) else ""
                    cell = table.cell(row_index, column_index)
                    run = cell.paragraphs[0].add_run(
                        short_dots(value, block["columns"])
                    )
                    if block["header"] and row_index == 0:
                        run.bold = True
            if rows and block["columns"] <= 10:
                set_columns(table, rows, 16.6)
            tables += 1
        elif kind == "code":
            paragraph = document.add_paragraph()
            run = paragraph.add_run(block["text"])
            run.font.name = "Consolas"
            run.font.size = Pt(9.5)
            expected.append(block["text"])
        elif kind == "page_break":
            document.add_page_break()
        elif kind == "image":
            data, width, height = png_bytes(images[block["artifact_id"]])
            # Keep the picture within the 16.6 x 25 cm text area.
            width_cm = min(block["width_cm"], 16.6, 25 * width / max(height, 1))
            document.add_picture(io.BytesIO(data), width=Cm(width_cm))
            document.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
            if block["caption"]:
                style = "Caption" if "Caption" in styles else None
                paragraph = document.add_paragraph(style=style)
                paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
                run = paragraph.add_run(block["caption"])
                if style is None:
                    run.italic = True
                expected.append(block["caption"])
    space_tables(document)
    properties = document.core_properties
    properties.title = plan["title"]
    properties.author = properties.last_modified_by = ""
    properties.comments = properties.subject = properties.keywords = ""
    properties.category = properties.identifier = ""
    stamp = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None)
    properties.created = properties.modified = stamp
    properties.revision = 1
    output = io.BytesIO()
    document.save(output)
    return output.getvalue(), expected, tables


def verify_docx(data, expected, tables):
    """Run the package checks and reopen the document to compare its text with the plan."""
    from docx import Document

    from src.infrastructure.office_output_checks import reject, verify_docx_output

    checks = verify_docx_output(data)
    reopened = Document(io.BytesIO(data))
    actual = [compact(paragraph.text) for paragraph in reopened.paragraphs]
    wanted = [compact(item) for item in expected if compact(item)]
    if not subsequence(wanted, [item for item in actual if item]):
        reject()
    if len(reopened.tables) != tables:
        reject()
    return dict(checks, tables=tables)


# ---------------------------------------------------------------------------------------------
# XLSX


# Allowlisted functions that take no argument; every other one needs at least one.
NO_ARGUMENT_FUNCTIONS = frozenset({"NOW", "PI", "TODAY"})
COMPARISON_OPERATORS = frozenset({"=", "<>", "<", ">", "<=", ">="})
# Binary operators by precedence, loosest first.
BINARY_LEVELS = (COMPARISON_OPERATORS, {"&"}, {"+", "-"}, {"*", "/"}, {"^"})


class FormulaShape:
    """Recursive-descent check that a token list is one complete Excel expression."""

    def __init__(self, tokens, allow_empty_arguments=False):
        """Keep the tokens without spaces; a space is never an operand or an operator here.

        With allow_empty_arguments a call may leave an argument empty, as Excel allows for
        optional arguments (``=VLOOKUP(A1,B1:C3,2,)``, ``=IF(A1,,1)``); a call with no
        argument at all (``=SUM()``) is still refused.
        """
        self.tokens = [token for token in tokens if token[0] != "space"]
        self.position = 0
        self.allow_empty_arguments = allow_empty_arguments

    def peek(self):
        """Return the next token, or None at the end."""
        if self.position < len(self.tokens):
            return self.tokens[self.position]
        return None

    def take(self, kind=None, value=None):
        """Consume the next token when it matches, returning it, or None."""
        token = self.peek()
        if (
            token is None
            or (kind is not None and token[0] != kind)
            or (value is not None and token[1] != value)
        ):
            return None
        self.position += 1
        return token

    def complete(self):
        """Return True only when every token forms exactly one expression."""
        return bool(self.tokens) and self.expression(0) and self.peek() is None

    def stopped_for_more(self):
        """After complete() failed, say whether the parse stopped for want of a missing part.

        The parser never backtracks, so it stops on the token it could not use: the end of the
        text, or a ")" or "," reached before an operand ("=A1+", "=SUM()", "=SUM(A1"), means
        something is missing; any other token ("=1 2", "=TODAY(1)") is a syntax error.
        """
        token = self.peek()
        return token is None or (token[0] == "operator" and token[1] in (")", ","))

    def expression(self, level):
        """Parse one binary level: operand (operator operand)*."""
        if level == len(BINARY_LEVELS):
            return self.unary()
        if not self.expression(level + 1):
            return False
        while True:
            token = self.peek()
            if (
                token is None
                or token[0] != "operator"
                or token[1] not in BINARY_LEVELS[level]
            ):
                return True
            self.position += 1
            if not self.expression(level + 1):
                return False

    def unary(self):
        """Parse leading signs, one primary and trailing percent marks."""
        while self.take("operator", "+") or self.take("operator", "-"):
            pass
        if not self.primary():
            return False
        while self.take("operator", "%"):
            pass
        return True

    def primary(self):
        """Parse a literal, a reference, a parenthesized expression or a function call."""
        token = self.peek()
        if token is None:
            return False
        kind, value = token
        if kind in ("number", "string", "boolean", "range"):
            self.position += 1
            return True
        if kind == "sheet":
            self.position += 1
            return self.take("range") is not None
        if kind == "function":
            self.position += 1
            if self.take("operator", "(") is None:
                return False
            if value.upper() in NO_ARGUMENT_FUNCTIONS:
                return self.take("operator", ")") is not None
            # An empty first argument is only allowed when a comma follows it, so the
            # call always has at least one argument slot besides the empty ones.
            if not self.argument((",",)):
                return False
            while self.take("operator", ","):
                if not self.argument((",", ")")):
                    return False
            return self.take("operator", ")") is not None
        if kind == "operator" and value == "(":
            self.position += 1
            return self.expression(0) and self.take("operator", ")") is not None
        return False

    def argument(self, empty_before):
        """Parse one call argument, or accept it empty when the next token closes the slot."""
        token = self.peek()
        if (
            self.allow_empty_arguments
            and token is not None
            and token[0] == "operator"
            and token[1] in empty_before
        ):
            return True
        return self.expression(0)


def complete_formula(formula, allow_empty_arguments=False):
    """Return True when an allowlisted formula is also one complete, well-formed expression.

    The allowlist checks tokens, functions, references and parenthesis balance; this adds the
    grammar: no trailing or doubled operator, no two operands in a row, no empty argument
    (unless allow_empty_arguments) and no call without its arguments (``=SUM()``), so a
    divider such as "=====" is never a formula.
    """
    from src.application.services.office_plan_contract import (
        OfficePlanError,
        formula_tokens,
    )

    if not isinstance(formula, str) or not formula.startswith("="):
        return False
    try:
        tokens = formula_tokens(formula[1:])
    except OfficePlanError:
        return False
    return FormulaShape(tokens, allow_empty_arguments).complete()


def value_slot_formula(value, sheet_names):
    """Return the allowlisted form of a value-slot text that starts with "=", or None."""
    from src.application.services.office_plan_contract import (
        OfficePlanError,
        check_formula,
    )

    if not isinstance(value, str) or not value.startswith("="):
        return None
    try:
        return check_formula(value, sheet_names)
    except OfficePlanError:
        return None


def cell_formula(cell, sheet_names):
    """Return the formula a planned cell holds, or None when it holds a value.

    A plain text value that starts with "=", passes the formula allowlist and is one complete
    expression is a formula the planner wrote in the value slot. Both slots accept the same
    grammar, including empty optional arguments (``=VLOOKUP(A1,B1:C3,2,)``). Any other text,
    including a refused or incomplete formula ("=A1+", "=SUM()", "=====", "= "), stays text,
    so one odd label never turns into a corrupt cell or fails the whole workbook.
    """
    if cell["formula"] is not None:
        # The explicit slot gets the grammar check too: an incomplete formula is not a
        # formula (the caller then keeps it as text instead of writing a corrupt cell).
        explicit = cell["formula"]
        return (
            explicit if complete_formula(explicit, allow_empty_arguments=True) else None
        )
    stored = value_slot_formula(cell["value"], sheet_names)
    if stored is None:
        return None
    return stored if complete_formula(stored, allow_empty_arguments=True) else None


OPERAND_TOKENS = ("function", "range", "sheet", "number", "string", "boolean")
# Why a cell whose text starts with "=" is written as text instead of a formula.
FORMULA_TEXT_INCOMPLETE = "incomplete"
FORMULA_TEXT_REFUSED = "refused"
FORMULA_TEXT_INVALID = "invalid"
FORMULA_TEXT_REASONS = (
    FORMULA_TEXT_INCOMPLETE,
    FORMULA_TEXT_REFUSED,
    FORMULA_TEXT_INVALID,
)


def unclosed_formula(value, sheet_names):
    """Return the allowlisted form of a text cut off before its closing parentheses, or None.

    Only the missing ")" marks are added, at most FORMULA_DEPTH of them; the allowlist check is
    reused unchanged, so refused text ("=HYPERLINK(", "=FOO(A1") still returns None. The
    returned form ends with exactly the added marks.
    """
    from src.application.services.office_plan_contract import (
        FORMULA_DEPTH,
        OfficePlanError,
        formula_tokens,
    )

    if not isinstance(value, str) or not value.startswith("="):
        return None
    try:
        tokens = formula_tokens(value[1:])
    except OfficePlanError:
        return None
    missing = missing_parentheses(tokens)
    if not 0 < missing <= FORMULA_DEPTH:
        return None
    return value_slot_formula(value + ")" * missing, sheet_names)


def missing_parentheses(tokens):
    """Return how many ")" marks a token list lacks (negative when it has extra ones)."""
    opened = sum(1 for kind, token in tokens if kind == "operator" and token == "(")
    closed = sum(1 for kind, token in tokens if kind == "operator" and token == ")")
    return opened - closed


def stops_for_more(formula):
    """Say whether an allowlisted formula fails the grammar only because a part is missing."""
    from src.application.services.office_plan_contract import formula_tokens

    shape = FormulaShape(formula_tokens(formula[1:]), allow_empty_arguments=True)
    return not shape.complete() and shape.stopped_for_more()


def formula_text_reason(cell, sheet_names):
    """Return why a planned cell whose text starts with "=" is written as text, or None.

    None means the cell is written as a formula, or its text does not start with "=". Every
    other cell gets exactly one reason, so the count of text-kept "=" cells is total:

    - FORMULA_TEXT_REFUSED: it calls a function outside the allowlist ("=FOO(A1)").
    - FORMULA_TEXT_INCOMPLETE: it is allowlisted, possibly after closing the parentheses it
      leaves open, and the grammar stops for want of a missing part ("=SUM(A1", "=A1+",
      "=SUM()", "=ROUND(A1;2").
    - FORMULA_TEXT_INVALID: anything else, such as a top-level comma ("=A1,B1", "=1,5"), extra
      closing parentheses ("=SUM(A1))"), an unknown sheet, text outside the formula grammar
      ("=Tổng"), two operands in a row ("=1 2") or a divider without operands ("=====").
    """
    from src.application.services.office_plan_contract import (
        FORMULA_FUNCTIONS,
        OfficePlanError,
        formula_tokens,
    )

    if cell_formula(cell, sheet_names) is not None:
        return None
    text = cell["formula"] if cell["formula"] is not None else cell["value"]
    if not isinstance(text, str) or not text.startswith("="):
        return None
    try:
        tokens = formula_tokens(text[1:])
    except OfficePlanError:
        return FORMULA_TEXT_INVALID
    if any(
        kind == "function" and token.upper() not in FORMULA_FUNCTIONS
        for kind, token in tokens
    ):
        return FORMULA_TEXT_REFUSED
    if not any(kind in OPERAND_TOKENS for kind, _ in tokens):
        return FORMULA_TEXT_INVALID
    stored = value_slot_formula(text, sheet_names)
    if stored is None:
        closed = unclosed_formula(text, sheet_names)
        if closed is None:
            return FORMULA_TEXT_INVALID
        # Parse the allowlisted form without the added marks: "=SUM(A1" stops at the end,
        # "=SUM(A1 B1" stops on B1 and is a syntax error rather than a cut-off formula.
        stored = closed[: len(closed) - missing_parentheses(tokens)]
    return FORMULA_TEXT_INCOMPLETE if stops_for_more(stored) else FORMULA_TEXT_INVALID


# Plain sheet names Excel still quotes because they read as a cell (A1, XFD9, R1C1, RC, R, C)
# or as a boolean.
CELL_LIKE_SHEET_NAME = re.compile(
    r"[A-Za-z]{1,3}[0-9]+|[Rr][0-9]*[Cc][0-9]*|[RrCc][0-9]*|true|false", re.IGNORECASE
)


def sheet_prefix(name):
    """Return the A1 sheet prefix for a sheet name, quoted when Excel needs quotes."""
    plain = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name)
    if plain and not CELL_LIKE_SHEET_NAME.fullmatch(name):
        return f"{name}!"
    quoted = name.replace("'", "''")
    return f"'{quoted}'!"


def formula_text_cells(plan):
    """Return (A1 reference, reason) for every workbook cell whose "=" text is kept as text.

    References carry the sheet name ('Sheet 2'!B7) when the workbook has more than one sheet.
    """
    from src.application.services.office_plan_contract import column_letters

    names = [sheet["name"] for sheet in plan["sheets"]]
    found = []
    for sheet in plan["sheets"]:
        prefix = sheet_prefix(sheet["name"]) if len(names) > 1 else ""
        for row_index, row in enumerate(sheet["rows"], 1):
            for column_index, cell in enumerate(row, 1):
                reason = formula_text_reason(cell, names)
                if reason is not None:
                    reference = f"{prefix}{column_letters(column_index)}{row_index}"
                    found.append((reference, reason))
    return found


FORMULA_WIDTH = 16
WIDEST = 60


def has_titles(sheet):
    """True when the first row holds the column titles, also where the plan did not say so."""
    rows = sheet["rows"]
    if sheet["header"] or len(rows) < 2:
        return sheet["header"] and bool(rows)
    first = [cell["value"] for cell in rows[0]]
    return (
        len(first) >= 2
        and all(isinstance(value, str) and value.strip() for value in first)
        and not any(value.startswith("=") for value in first)
        and len(rows[1]) <= len(first)
    )


MONEY_TITLE = re.compile(
    r"\bvn[dđ]\b|\((?:đ|đồng)\)|\btiền\b|(?<!đánh )\bgiá\b(?! trị)|\bphí\b|\blương\b|\bthuế\b|"
    r"\bcòn nợ\b|\bdoanh thu\b",
    re.IGNORECASE,
)
OTHER_UNIT = re.compile(
    r"%|\b(?:triệu|tr|nghìn|ngàn|tỷ|tỉ|usd|eur|số lượng|tỷ lệ|hệ số|thuế suất|lãi suất|số (?:tháng|năm|ngày))\b|\$",
    re.IGNORECASE,
)


def money_columns(rows, titled):
    """The number format of each column of dong, whose figures are hard to read ungrouped.

    Measured 2026-12-27: a table of fees showed "5000000.00".
    """
    formats = {}
    for column, cell in enumerate(rows[0]) if titled else ():
        title = str(cell["value"] or "")
        if not MONEY_TITLE.search(title) or OTHER_UNIT.search(title):
            continue
        values = [row[column]["value"] for row in rows[1:] if column < len(row)]
        parts = any(type(value) is float and value % 1 for value in values)
        formats[column] = "#,##0.00" if parts else "#,##0"
    return formats


def shown_width(cell, formula, header):
    """How wide the column must be to show this cell; Excel draws "###" in a narrower one."""
    value = cell["value"]
    if formula is not None:
        return FORMULA_WIDTH
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        longest = max(map(len, str(value).split("\n")), default=0)
        return longest + (3 if header else 2)
    digits = len(str(value))
    if "," in (cell["number_format"] or "") or abs(value) >= 10000:
        digits += len(str(int(abs(value)))) // 3
    if ".00" in (cell["number_format"] or ""):
        digits += 3
    return digits + 2


# Characters of 11 point text between the margins of an upright and of a turned A4 page.
PORTRAIT_CHARS, LANDSCAPE_CHARS = 90, 135
CHART_CHARS = 60
CHART_POINTS = 215


def set_print_layout(worksheet):
    """Print the whole width of the sheet on one A4 page, turned when it is wide.

    Measured 2026-12-28: the last column of a four-column estimate was printed on a page of
    its own. A sheet too wide to stay readable keeps its size and runs over several pages.
    """
    from openpyxl.utils import get_column_letter

    widths = [
        worksheet.column_dimensions[get_column_letter(column)].width
        for column in range(1, worksheet.max_column + 1)
    ]
    reach = [sum(widths)]
    for chart in worksheet._charts:
        left = coordinate_column(chart.anchor)
        # Columns right of the table have the default width, about eight characters.
        before = sum(widths[: left - 1]) + 8 * max(0, left - 1 - len(widths))
        reach.append(before + CHART_CHARS)
    wide = max(reach)
    worksheet.page_setup.paperSize = worksheet.PAPERSIZE_A4
    worksheet.page_setup.orientation = (
        "landscape" if wide > PORTRAIT_CHARS * 1.15 else "portrait"
    )
    if wide <= LANDSCAPE_CHARS * 2:
        worksheet.sheet_properties.pageSetUpPr.fitToPage = True
        worksheet.page_setup.fitToWidth = 1
        # Any number of pages down.
        worksheet.page_setup.fitToHeight = 0
        keep_charts_whole(worksheet, wide)


def keep_charts_whole(worksheet, wide):
    """Start a new page before a chart that would be cut by the end of the page.

    Measured 2026-12-28: a pie under a long table was printed on two pages. Heights are in
    points; a wide sheet is printed smaller, so more of it fits on a page.
    """
    from openpyxl.utils.cell import coordinate_from_string
    from openpyxl.worksheet.pagebreak import Break

    turned = worksheet.page_setup.orientation == "landscape"
    room = LANDSCAPE_CHARS if turned else PORTRAIT_CHARS
    page = (440 if turned else 690) * max(1.0, wide / room)
    starts = [
        coordinate_from_string(chart.anchor)[1]
        for chart in worksheet._charts
        if coordinate_column(chart.anchor) == 1
    ]

    def high(row):
        return worksheet.row_dimensions[row].height or 15.0

    top = 1
    for start in sorted(starts):
        used = sum(high(row) for row in range(top, start)) % page
        if used and used + CHART_POINTS > page:
            worksheet.row_breaks.append(Break(id=start - 1))
            top = start
            # Excel leaves out manual breaks on a sheet fitted to the page: scale it instead.
            worksheet.sheet_properties.pageSetUpPr.fitToPage = False
            worksheet.page_setup.scale = int(min(100, 100 * room / wide))


def coordinate_column(anchor):
    """The column number of a chart's anchor cell, such as 6 for "F2"."""
    from openpyxl.utils.cell import coordinate_from_string, column_index_from_string

    return column_index_from_string(coordinate_from_string(anchor)[0])


def overflows(cell):
    """True for text longer than the widest column, which would run over the grid."""
    return isinstance(cell["value"], str) and len(cell["value"]) + 2 > WIDEST


MARK_COLORS = {
    "red": ("FFC7CE", "9C0006"),
    "yellow": ("FFEB9C", "7F6000"),
    "green": ("C6EFCE", "006100"),
    "gray": ("EDEDED", "595959"),
}
BANNER_FONTS = {
    "unit": dict(bold=True, size=11),
    "title": dict(bold=True, size=15, color="1F3864"),
    "line": dict(italic=True, size=11),
    "note": dict(italic=True, size=10, color="595959"),
}


def draw_layout(worksheet, sheet):
    """Draw the page around a table (ADR-237) and return how many formulas its rules hold."""
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    from src.infrastructure.office_theme import FONT

    layout, rules = sheet["layout"], 0
    for name in layout["merges"]:
        worksheet.merge_cells(name)
    for row, kind in layout["banners"]:
        target = worksheet.cell(row=row, column=1)
        target.font = Font(name=FONT, **BANNER_FONTS[kind])
        target.alignment = Alignment(
            horizontal="center" if kind in ("title", "line") else "left",
            vertical="center",
            wrap_text=True,
        )
    for row, height in layout["heights"]:
        worksheet.row_dimensions[row].height = height
    if layout.get("plain"):
        # The name of a class list wraps over two narrow columns and was cut at the top.
        wide = sum(
            worksheet.column_dimensions[c.column_letter].width for c in worksheet[3]
        )
        lines = textwrap.wrap(str(worksheet["A1"].value or ""), max(8, int(wide / 1.8)))
        worksheet.row_dimensions[1].height = max(26, 20 * len(lines) + 6)
    first, last = layout["header"]
    for row in worksheet.iter_rows(min_row=first, max_row=last):
        for target in row:
            target.alignment = Alignment(
                horizontal="center", vertical="center", wrap_text=True
            )
    for item in layout["choices"]:
        listed = DataValidation(
            type="list", formula1=f'"{",".join(item["options"])}"', allow_blank=True
        )
        # A word outside the list is allowed: the list only saves typing.
        listed.showErrorMessage = False
        listed.add(item["range"])
        worksheet.add_data_validation(listed)
        rules += 1
    for item in layout["marks"]:
        fill, color = MARK_COLORS[item["color"]]
        rule = FormulaRule(
            formula=[item["formula"].removeprefix("=")],
            fill=PatternFill("solid", bgColor=fill),
            font=Font(color=color),
        )
        worksheet.conditional_formatting.add(item["range"], rule)
        rules += 1
    # The titles come back on every printed page.
    worksheet.print_title_rows = f"{first}:{last}"
    return rules + 1


def build_xlsx(plan):
    """Build a workbook with openpyxl: typed values, styles, allowlisted formulas and native charts."""
    from openpyxl import Workbook
    from openpyxl.chart import (
        AreaChart,
        BarChart,
        LineChart,
        PieChart,
        Reference,
        ScatterChart,
        Series,
    )
    from openpyxl.chart.marker import Marker
    from openpyxl.chart.shapes import GraphicalProperties
    from openpyxl.drawing.line import LineProperties
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    from src.application.services.office_plan_contract import plain_range
    from src.infrastructure.office_theme import FONT, name_workbook_font

    thin = Side(style="thin", color="BFBFBF")
    grid = Border(left=thin, right=thin, top=thin, bottom=thin)
    workbook = Workbook()
    name_workbook_font(workbook)
    workbook.remove(workbook.active)
    formulas = charts = 0
    names = [sheet["name"] for sheet in plan["sheets"]]
    # Every sheet exists before any chart, since a chart may read a later sheet.
    worksheets = {
        sheet["name"]: workbook.create_sheet(sheet["name"]) for sheet in plan["sheets"]
    }
    for sheet in plan["sheets"]:
        worksheet = worksheets[sheet["name"]]
        widths = {}
        layout = sheet.get("layout")
        titled = not layout and has_titles(sheet)
        plain = bool(layout and layout.get("plain"))
        top = layout["header"][0] - 1 if plain else 0
        money = money_columns(sheet["rows"][top:], titled or plain)
        for row_index, row in enumerate(sheet["rows"], 1):
            header = titled and row_index == 1
            if layout:
                header = layout["header"][0] <= row_index <= layout["header"][1]
                in_table = layout["table"][0] <= row_index <= layout["table"][1]
            filled = any(cell["value"] is not None or cell["formula"] for cell in row)
            tall = titled and any(overflows(cell) for cell in row)
            for column_index, cell in enumerate(row, 1):
                target = worksheet.cell(row=row_index, column=column_index)
                formula = cell_formula(cell, names)
                if formula is not None:
                    target.value = formula
                    formulas += 1
                elif cell["formula"] is not None:
                    # An incomplete formula from the explicit slot is shown as text (the
                    # contract already moved harmless refused ones to the value slot).
                    target.value = cell["formula"]
                    target.data_type = "s"
                elif cell["value"] is not None:
                    target.value = cell["value"]
                    if isinstance(cell["value"], str):
                        # Text that is not an allowed formula stays text, even with "=".
                        target.data_type = "s"
                if not plain or in_table:
                    widths[column_index] = max(
                        widths.get(column_index, 0), shown_width(cell, formula, header)
                    )
                if in_table if layout else titled and filled:
                    target.border = grid
                bold = cell["bold"] or header
                if bold or cell["italic"] or cell["color"]:
                    # Without a name the title row came out in another font than the rest.
                    target.font = Font(
                        name=FONT,
                        size=11,
                        bold=bold,
                        italic=cell["italic"],
                        color=cell["color"],
                    )
                fill = cell["fill"] or (HEADER_FILL if header else None)
                if fill:
                    target.fill = PatternFill("solid", fgColor=fill)
                shown = cell["number_format"]
                if shown in (None, "General", "0", "0.00") and not header:
                    value = cell["value"]
                    figure = type(value) in (int, float) and abs(value) >= 1000
                    if formula is not None or figure:
                        shown = money.get(column_index - 1, shown)
                if formula is not None and shown in (None, "General", "0"):
                    # The result is not known here: only a large one is grouped.
                    shown = shown if shown == "0" else "General"
                    shown = f"[>=10000]#,##0;[<=-10000]-#,##0;{shown}"
                if shown:
                    target.number_format = shown
                elif type(cell["value"]) is int and abs(cell["value"]) >= 10000:
                    target.number_format = "#,##0"
                if layout and in_table and not cell["align"]:
                    if isinstance(cell["value"], str):
                        # Text right after a column of figures would touch them.
                        target.alignment = Alignment(
                            horizontal="left",
                            vertical="center",
                            indent=1,
                            wrap_text=cell["wrap"] or None,
                        )
                    else:
                        target.alignment = Alignment(vertical="center")
                elif cell["align"] or cell["wrap"] or tall:
                    target.alignment = Alignment(
                        horizontal=cell["align"],
                        vertical="center" if tall or layout else None,
                        wrap_text=cell["wrap"] or (tall and overflows(cell)) or None,
                    )
        for column_index in range(1, max(widths, default=0) + 1):
            width = min(WIDEST, max(8, widths.get(column_index, 0)))
            if column_index <= len(sheet["column_widths"]):
                # The planner's width may be too narrow for the numbers of the column.
                wanted = sheet["column_widths"][column_index - 1]
                wraps = any(
                    row[column_index - 1]["wrap"]
                    for row in sheet["rows"]
                    if column_index <= len(row)
                )
                fixed = wraps or layout and not plain
                width = wanted if fixed else max(wanted, width)
            worksheet.column_dimensions[get_column_letter(column_index)].width = width
        freeze = sheet["freeze"] or ("A2" if titled else None)
        if freeze:
            worksheet.freeze_panes = freeze
        for spec in sheet["charts"]:
            row1, column1, row2, column2 = plain_range(spec["data"])
            source = worksheets[spec["data_sheet"]]
            data = Reference(
                source,
                min_col=column1,
                min_row=row1,
                max_col=column2,
                max_row=row2,
            )
            categories = None
            if spec["categories"]:
                first_row, first_column, last_row, last_column = plain_range(
                    spec["categories"]
                )
                categories = Reference(
                    worksheets[spec["categories_sheet"]],
                    min_col=first_column,
                    min_row=first_row,
                    max_col=last_column,
                    max_row=last_row,
                )
            if spec["type"] == "scatter":
                # Points only: openpyxl's defaults join them with a line in row order.
                chart = ScatterChart(scatterStyle="lineMarker")
                if spec["from_rows"]:
                    lines = [
                        Reference(source, min_col=column1, max_col=column2, min_row=row)
                        for row in range(row1, row2 + 1)
                    ]
                else:
                    lines = [
                        Reference(source, min_col=column, min_row=row1, max_row=row2)
                        for column in range(column1, column2 + 1)
                    ]
                for number, values in enumerate(lines):
                    series = Series(
                        values, categories, title_from_data=spec["titles_from_data"]
                    )
                    # A marker without its own fill is drawn white by LibreOffice.
                    color = SERIES_COLORS[number % len(SERIES_COLORS)]
                    series.marker = Marker(
                        symbol="circle",
                        size=7,
                        spPr=GraphicalProperties(
                            solidFill=color, ln=LineProperties(solidFill=color)
                        ),
                    )
                    series.graphicalProperties.line.noFill = True
                    series.smooth = False
                    chart.series.append(series)
            else:
                chart = {
                    "column": BarChart,
                    "bar": BarChart,
                    "line": LineChart,
                    "pie": PieChart,
                    "area": AreaChart,
                }[spec["type"]]()
                if spec["type"] in ("column", "bar"):
                    chart.type = "col" if spec["type"] == "column" else "bar"
                chart.add_data(
                    data,
                    from_rows=spec["from_rows"],
                    titles_from_data=spec["titles_from_data"],
                )
                if categories is not None:
                    chart.set_categories(categories)
                if spec["type"] == "line":
                    for series in chart.series:
                        # A curve between two months goes below zero where no figure does.
                        series.smooth = False
            if spec["title"]:
                chart.title = spec["title"]
            if (
                spec["type"] != "pie"
                and not spec["titles_from_data"]
                and len(chart.series) == 1
            ):
                # The title of the chart names the only series; a legend would say "Column C".
                chart.legend = None
            worksheet.add_chart(chart, spec["anchor"])
            charts += 1
        if layout:
            formulas += draw_layout(worksheet, sheet)
        set_print_layout(worksheet)
    for sheet in plan["sheets"]:
        if sheet.get("pivot"):
            from src.infrastructure.pivot_table import add_pivot

            source = worksheets[sheet["pivot"]["source"]]
            add_pivot(worksheets[sheet["name"]], source, sheet["pivot"])
    workbook.properties.creator = ""
    workbook.properties.lastModifiedBy = ""
    workbook.properties.title = plan["title"]
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue(), formulas, charts


def verify_xlsx(data, plan, formulas, charts):
    """Run the package checks and reopen the workbook to compare sheets, formulas and charts."""
    import zipfile

    from openpyxl import load_workbook

    from src.infrastructure.office_output_checks import reject, verify_xlsx_output

    checks = verify_xlsx_output(data)
    if checks["formulas"] != formulas:
        reject()
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        stored = [
            name
            for name in package.namelist()
            if re.fullmatch(r"xl/charts/chart[0-9]+\.xml", name)
        ]
        pivots = [
            name
            for name in package.namelist()
            if re.fullmatch(r"/?xl/pivotTables/pivotTable[0-9]+\.xml", name)
        ]
    wanted = sum(bool(sheet.get("pivot")) for sheet in plan["sheets"])
    if len(stored) != charts or len(pivots) != wanted:
        reject()
    reopened = load_workbook(io.BytesIO(data), read_only=True)
    try:
        if reopened.sheetnames != [sheet["name"] for sheet in plan["sheets"]]:
            reject()
    finally:
        reopened.close()
    return dict(checks, charts=charts)


# ---------------------------------------------------------------------------------------------
# Text outputs


REFERENCE_LABEL = re.compile(r"\[(?=[^\]]*\]:)")
# A line CommonMark would open a fence with (a backtick fence has no later backtick).
LEADING_FENCE = re.compile(r"^((?:[ \t]*>)*[ \t]*)(`{3,}(?!.*`)|~{3,})", re.MULTILINE)


def markdown_inline(value):
    """Keep only http(s) link targets in Markdown text; markdown_prose then escapes it."""
    # CommonMark ends a line at CR too; one form keeps list indents and the line checks aligned.
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    # A ``[label]:`` could be a link reference definition with any target; keep it literal.
    value = REFERENCE_LABEL.sub(r"\\[", value)

    def link(match):
        """Keep an http(s) link; reduce any other target to its text."""
        target = match[2]
        if target.lower().startswith(("https://", "http://")):
            return match[0]
        return match[1]

    value = re.sub(r"\[([^\]\n]*)\]\(((?:[^()\s]|\([^()\s]*\))*)[^)\n]*\)", link, value)
    return LEADING_FENCE.sub(fence_text, value)


def fence_text(match):
    """Escape a prose run that would open a fence so it stays visible as text.

    One backslash before a backtick run is enough for CommonMark and, unlike escaping every
    mark, reads right in Aevra's preview too, which finds code spans before escapes. Every
    tilde is escaped, so no "~~" is left to start a strikethrough.
    """
    prefix, run = match[1], match[2]
    if run[0] == "`":
        return prefix + "\\" + run
    return prefix + "".join("\\" + mark for mark in run)


def markdown_prose(text):
    """Escape a rendered prose block so CommonMark reads no raw HTML or autolink.

    Mirrors verify_markdown_output region by region: a "<" that could open a tag gets a
    backslash unless it sits in a code span the verifier trusts. Inside an untrusted span
    the backslash shows, which is the price of a table pipe, an unpaired backtick or a link
    in the same paragraph.
    """
    from src.infrastructure.office_output_checks import (
        markdown_region_trusted,
        markdown_unsafe_less_than,
    )

    lines = text.split("\n")
    start = 0
    while start < len(lines):
        end = start
        while end < len(lines) and lines[end].strip(" \t"):
            end += 1
        trusted = markdown_region_trusted(lines[start:end])
        for index in range(start, end):
            line = lines[index]
            for position in reversed(markdown_unsafe_less_than(line, trusted)):
                line = line[:position] + "\\" + line[position:]
            lines[index] = line
        start = end + 1
    return "\n".join(lines)


def markdown_cell(value):
    """Render one table cell on a single line with pipes escaped."""
    return markdown_inline(" ".join(value.split())).replace("|", "\\|")


def fence_for(value):
    """Return a backtick fence longer than any run inside the code."""
    longest = max((len(run) for run in re.findall(r"`+", value)), default=0)
    return "`" * max(3, longest + 1)


def render_markdown(plan):
    """Render a document plan as Markdown without raw HTML."""
    parts = []
    for block in plan["blocks"]:
        kind = block["type"]
        if kind == "heading":
            parts.append("#" * block["level"] + " " + markdown_inline(block["text"]))
        elif kind == "paragraph":
            body = markdown_inline(block["text"])
            if block["bold"]:
                body = "**" + body + "**"
            if block["italic"]:
                body = "_" + body + "_"
            if block["style"] == "quote":
                body = "\n".join("> " + line for line in body.split("\n"))
            parts.append(body)
        elif kind == "list":
            lines = []
            for index, item in enumerate(block["items"], 1):
                marker = f"{index}. " if block["ordered"] else "- "
                text = markdown_inline(item).replace("\n", "\n" + " " * len(marker))
                lines.append(marker + text)
            parts.append("\n".join(lines))
        elif kind == "table":
            rows = block["rows"]
            header = block["header"] or rows[0]
            body = rows if block["header"] else rows[1:]
            width = block["columns"]

            def line(cells):
                """Render one padded table row."""
                padded = list(cells) + [""] * (width - len(cells))
                return "| " + " | ".join(markdown_cell(cell) for cell in padded) + " |"

            parts.append(
                "\n".join(
                    [line(header), "|" + " --- |" * width] + [line(row) for row in body]
                )
            )
        elif kind == "code":
            fence = fence_for(block["text"])
            parts.append(f"{fence}{block['language']}\n{block['text']}\n{fence}")
            continue
        elif kind == "page_break":
            parts.append("---")
        parts[-1] = markdown_prose(parts[-1])
    return ("\n\n".join(parts) + "\n").encode("utf-8")


def guard_cell(value):
    """Prefix text a spreadsheet would read as a formula (CSV injection) with an apostrophe."""
    from src.infrastructure.office_output_checks import INJECTION_START, numeric

    if value.startswith(INJECTION_START) and not numeric(value):
        return "'" + value
    return value


def csv_text(value):
    """Render one CSV cell value."""
    if value is None:
        return ""
    if value is True or value is False:
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        return repr(value)
    return guard_cell(str(value)) if isinstance(value, str) else str(value)


def render_csv(plan):
    """Render a table plan as UTF-8 CSV with a BOM, CRLF rows and guarded text cells."""
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\r\n")
    if plan["header"]:
        writer.writerow([guard_cell(cell) for cell in plan["header"]])
    for row in plan["rows"]:
        writer.writerow([csv_text(cell) for cell in row])
    return ("﻿" + output.getvalue()).encode("utf-8")


def guard_csv(data):
    """Guard every text cell of a converted CSV the same way as created ones."""
    text = data.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text, newline="")))
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\r\n")
    guarded = 0
    for row in rows:
        cells = [guard_cell(cell) for cell in row]
        guarded += sum(new != old for new, old in zip(cells, row, strict=True))
        writer.writerow(cells)
    return ("﻿" + output.getvalue()).encode("utf-8"), guarded


def render_json(plan):
    """Render a JSON plan's data as indented UTF-8 JSON."""
    return (
        json.dumps(plan["data"], ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")


def render_html(plan):
    """Render a document plan as a static HTML page from fixed tags; every text is escaped."""
    escape = html.escape

    def inline(value):
        """Escape text and keep its line breaks."""
        return "<br>".join(escape(line) for line in value.split("\n"))

    body = []
    for block in plan["blocks"]:
        kind = block["type"]
        if kind == "heading":
            tag = f"h{block['level']}"
            body.append(f"<{tag}>{escape(block['text'])}</{tag}>")
        elif kind == "paragraph":
            content = inline(block["text"])
            if block["bold"]:
                content = f"<strong>{content}</strong>"
            if block["italic"]:
                content = f"<em>{content}</em>"
            content = f"<p>{content}</p>"
            if block["style"] == "quote":
                content = f"<blockquote>{content}</blockquote>"
            body.append(content)
        elif kind == "list":
            tag = "ol" if block["ordered"] else "ul"
            items = "".join(f"<li>{inline(item)}</li>" for item in block["items"])
            body.append(f"<{tag}>{items}</{tag}>")
        elif kind == "table":
            rows = []
            if block["header"]:
                cells = "".join(f"<th>{inline(cell)}</th>" for cell in block["header"])
                rows.append(f"<thead><tr>{cells}</tr></thead>")
            rows.append(
                "<tbody>"
                + "".join(
                    "<tr>"
                    + "".join(f"<td>{inline(cell)}</td>" for cell in row)
                    + "</tr>"
                    for row in block["rows"]
                )
                + "</tbody>"
            )
            body.append("<table>" + "".join(rows) + "</table>")
        elif kind == "code":
            body.append(f"<pre><code>{escape(block['text'])}</code></pre>")
        elif kind == "page_break":
            body.append("<hr>")
    page = (
        "<!DOCTYPE html>\n"
        '<html lang="vi"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{HTML_POLICY}">'
        f"<title>{escape(plan['title'])}</title><style>{HTML_STYLE}</style></head>"
        "<body><main>" + "\n".join(body) + "</main></body></html>\n"
    )
    return page.encode("utf-8")


def svg_number(value):
    """Format one coordinate compactly."""
    return (
        str(int(value))
        if float(value).is_integer()
        else format(value, ".3f").rstrip("0")
    )


def render_svg(plan):
    """Render an SVG plan from fixed elements; text is escaped and colours are hex only."""
    escape = html.escape
    names = {"stroke_width": "stroke-width"}
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{svg_number(plan["width"])}" '
        f'height="{svg_number(plan["height"])}" viewBox="0 0 {svg_number(plan["width"])} '
        f'{svg_number(plan["height"])}" role="img" aria-label="{escape(plan["title"])}">',
        f"<title>{escape(plan['title'])}</title>",
    ]
    if plan["background"]:
        parts.append(
            f'<rect x="0" y="0" width="{svg_number(plan["width"])}" '
            f'height="{svg_number(plan["height"])}" fill="{plan["background"]}"/>'
        )
    for shape in plan["shapes"]:
        kind = shape["type"]
        attributes = []
        for key, value in shape.items():
            if key in ("type", "text", "size", "anchor"):
                continue
            if key == "points":
                value = " ".join(f"{svg_number(x)},{svg_number(y)}" for x, y in value)
            elif isinstance(value, (int, float)):
                value = svg_number(value)
            attributes.append(f'{names.get(key, key)}="{escape(str(value))}"')
        if kind == "text":
            attributes.append(f'font-size="{svg_number(shape.get("size", 14))}"')
            attributes.append(f'text-anchor="{shape.get("anchor", "start")}"')
            attributes.append('font-family="sans-serif"')
            parts.append(f"<text {' '.join(attributes)}>{escape(shape['text'])}</text>")
        else:
            parts.append(f"<{kind} {' '.join(attributes)}/>")
    parts.append("</svg>")
    return ("\n".join(parts) + "\n").encode("utf-8")


def create(kind, plan, images):
    """Build and verify one output of the validated plan."""
    from src.infrastructure import office_output_checks as checks

    if kind == "docx":
        data, expected, tables = build_docx(plan, images)
        data = checks.normalize_targets(data)
        return data, verify_docx(data, expected, tables)
    if kind == "form":
        from src.infrastructure.form_docx import build_form

        data, expected, tables = build_form(plan)
        data = checks.normalize_targets(data)
        return data, verify_docx(data, expected, tables)
    if kind == "xlsx":
        data, formulas, charts = build_xlsx(plan)
        data = checks.normalize_targets(data)
        return data, verify_xlsx(data, plan, formulas, charts)
    if kind == "md":
        data = render_markdown(plan)
        return data, checks.verify_markdown_output(data)
    if kind == "csv":
        data = render_csv(plan)
        return data, checks.verify_csv_output(data)
    if kind == "json":
        data = render_json(plan)
        return data, checks.verify_json_output(data)
    if kind == "html":
        data = render_html(plan)
        return data, checks.verify_html_output(data, HTML_STYLE)
    if kind == "pptx":
        data = build_pptx(plan, images)
        data = checks.normalize_targets(data)
        return data, verify_pptx(data, plan)
    data = render_svg(plan)
    return data, checks.verify_svg_output(data)


# ---------------------------------------------------------------------------------------------
# PPTX


def slide_text(frame, items):
    """Write items into a text frame, one paragraph each, replacing its placeholder text."""
    frame.clear()
    for index, item in enumerate(items):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.text = item


def place_picture(slide, content, corner, box):
    """Fit a picture inside a box of a slide, keeping its aspect ratio, centered across it."""
    from pptx.util import Emu

    data, wide, high = png_bytes(content)
    scale = min(box[0] / max(wide, 1), box[1] / max(high, 1))
    shown = int(wide * scale), int(high * scale)
    slide.shapes.add_picture(
        io.BytesIO(data),
        Emu(corner[0] + (box[0] - shown[0]) // 2),
        Emu(corner[1]),
        Emu(shown[0]),
        Emu(shown[1]),
    )


def build_pptx(plan, images):
    """Build a colored 16:9 deck from typed slides; every text gets a size that fits its box."""
    from pptx import Presentation
    from pptx.enum.text import MSO_ANCHOR
    from pptx.util import Emu

    from src.application.services.deck_forms import column_texts
    from src.infrastructure import deck_style as style
    from src.infrastructure.deck_charts import draw_chart, with_points

    deck = Presentation()
    if plan.get("design"):
        from src.infrastructure.deck_render import draw_deck

        draw_deck(deck, plan, images)
        return saved_deck(deck, plan)
    style.style_deck(deck)
    layouts = deck.slide_layouts
    margin, top = Emu(style.MARGIN), Emu(style.BODY_TOP)
    width, height = Emu(style.CONTENT_WIDTH), Emu(style.BODY_HEIGHT)

    def fit(shape, items, sizes, box, **options):
        # The first size is the layout's own, so a text that fits it stays unformatted.
        size = style.fitting_size(items, sizes, *box, **options)
        if size != sizes[0]:
            style.set_size(shape.text_frame, size)

    for item in plan["slides"]:
        layout = item["layout"]
        if layout == "title":
            slide = deck.slides.add_slide(layouts[0])
            slide.shapes.title.text = item["title"]
            subtitle = slide.placeholders[1]
            fit(
                slide.shapes.title,
                [item["title"]],
                style.COVER_SIZES,
                (width, style.COVER_HEIGHT),
                bold=True,
            )
            if item["subtitle"]:
                subtitle.text = item["subtitle"]
                fit(
                    subtitle,
                    item["subtitle"].split("\n"),
                    style.SUBTITLE_SIZES,
                    (width, style.SUBTITLE_HEIGHT),
                )
            else:
                subtitle.element.getparent().remove(subtitle.element)
        elif layout == "bullets":
            slide = deck.slides.add_slide(layouts[1])
            slide.shapes.title.text = item["title"]
            body = slide.placeholders[1]
            slide_text(body.text_frame, item["bullets"])
            room = width
            if "image" in item:
                room = Emu(width - style.PICTURE_WIDTH - style.COLUMN_GAP)
                body.left, body.top, body.width, body.height = margin, top, room, height
                place_picture(
                    slide,
                    images[item["image"]],
                    (margin + room + style.COLUMN_GAP, top),
                    (style.PICTURE_WIDTH, height),
                )
            fit(
                body,
                item["bullets"],
                style.BODY_SIZES,
                (room, height),
                indent=style.BULLET_INDENT,
            )
        elif layout == "two_column":
            slide = deck.slides.add_slide(layouts[3])
            slide.shapes.title.text = item["title"]
            lists = {key: column_texts(item, key) for key in ("left", "right")}
            # Both columns get the size of the fuller one.
            size = min(
                style.fitting_size(
                    lists[key],
                    style.BODY_SIZES,
                    style.COLUMN_WIDTH,
                    height,
                    indent=style.BULLET_INDENT,
                )
                for key in ("left", "right")
            )
            for index, key in ((1, "left"), (2, "right")):
                placeholder = slide.placeholders[index]
                if item[key]:
                    slide_text(placeholder.text_frame, lists[key])
                    if "heads" in item:
                        style.head_first(placeholder.text_frame)
                    if size != style.BODY_SIZES[0]:
                        style.set_size(placeholder.text_frame, size)
                else:
                    placeholder.element.getparent().remove(placeholder.element)
        else:
            slide = deck.slides.add_slide(layouts[5])
            slide.shapes.title.text = item["title"]
            if layout == "table":
                rows = item["table"]
                columns = max(len(row) for row in rows)
                # In line with the text of the title, which stands inside its box.
                left, wide = Emu(margin + style.INSET), Emu(width - 2 * style.INSET)
                size, heights = style.table_rows(rows, wide, height)
                shape = slide.shapes.add_table(
                    len(rows), columns, left, top, wide, Emu(sum(heights))
                )
                for row_index, row in enumerate(rows):
                    shape.table.rows[row_index].height = Emu(heights[row_index])
                    for column_index in range(columns):
                        cell = shape.table.cell(row_index, column_index)
                        cell.text = row[column_index] if column_index < len(row) else ""
                        style.set_size(cell.text_frame, size)
            elif layout == "chart":
                box = (margin, top, width, height)
                if item["points"]:
                    box, side = with_points(box, style.COLUMN_GAP)
                    panel = slide.shapes.add_textbox(*map(Emu, side))
                    panel.text_frame.word_wrap = True
                    panel.text_frame.vertical_anchor = MSO_ANCHOR.MIDDLE
                    slide_text(panel.text_frame, item["points"])
                    size = style.fitting_size(
                        item["points"], style.BODY_SIZES[3:], side[2], side[3]
                    )
                    style.set_size(panel.text_frame, size)
                draw_chart(slide, item["chart"], box)
            else:
                place_picture(
                    slide, images[item["image"]], (margin, top), (width, height)
                )
        if layout != "title":
            fit(
                slide.shapes.title,
                [item["title"]],
                style.TITLE_SIZES,
                (width, style.TITLE_HEIGHT),
                bold=True,
            )
        if item["notes"]:
            slide.notes_slide.notes_text_frame.text = item["notes"]
    return saved_deck(deck, plan)


def saved_deck(deck, plan):
    """The bytes of a finished deck, with its title and no trace of the template's author."""
    properties = deck.core_properties
    properties.title = plan["title"]
    properties.author = properties.last_modified_by = ""
    properties.comments = properties.subject = properties.keywords = ""
    properties.category = properties.identifier = ""
    stamp = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None)
    properties.created = properties.modified = stamp
    properties.revision = 1
    output = io.BytesIO()
    deck.save(output)
    return output.getvalue()


def verify_pptx(data, plan):
    """Run the package checks and reopen the deck to compare slide titles and text with the plan."""
    from pptx import Presentation

    from src.infrastructure.office_output_checks import reject, verify_pptx_output

    from src.application.services.deck_forms import (
        column_texts,
        deck_forms,
        shown_texts,
    )
    from src.infrastructure.deck_charts import shows

    checks = verify_pptx_output(data)
    reopened = Presentation(io.BytesIO(data))
    slides = list(reopened.slides)
    forms = deck_forms(plan["slides"]) if plan.get("design") else None
    if len(slides) != len(plan["slides"]) or checks["slides"] != len(slides):
        reject()
    for number, (slide, item) in enumerate(zip(slides, plan["slides"])):
        texts = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                texts.extend(
                    paragraph.text for paragraph in shape.text_frame.paragraphs
                )
            if getattr(shape, "has_table", False) and shape.has_table:
                texts.extend(
                    cell.text for row in shape.table.rows for cell in row.cells
                )
        if slide.shapes.title is None or compact(slide.shapes.title.text) != compact(
            item["title"]
        ):
            reject()
        if "chart" in item and not any(
            shows(shape, item["chart"]) for shape in slide.shapes
        ):
            reject()
        if forms:
            shown = map(compact, shown_texts(item, *forms[number]))
            if not subsequence(
                [value for value in shown if value], [*map(compact, texts)]
            ):
                reject()
            continue
        wanted = [
            compact(value)
            for key in ("subtitle", "bullets", "left", "right")
            for value in (
                # Each line of a subtitle is a paragraph of its own.
                item[key].split("\n")
                if isinstance(item.get(key), str)
                else column_texts(item, key)
            )
            if compact(value)
        ]
        wanted += [
            compact(cell)
            for row in item.get("table", [])
            for cell in row
            if compact(cell)
        ]
        wanted += [compact(value) for value in item.get("points", []) if compact(value)]
        actual = [compact(value) for value in texts if compact(value)]
        if not subsequence(wanted, actual):
            reject()
    return checks


# ---------------------------------------------------------------------------------------------
# Conversion


# The source stands this many folders deep, so "../" steps of a link stay below the root.
INBOX_DEPTH = 16


def neighbour_links(data, source, root):
    """Give links to a neighbour file their own address back.

    LibreOffice writes "khac.docx" as a path of this sandbox, which exists nowhere else. A
    link to a place in the file itself opens nothing in the PDF, so it goes.
    """
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import ArrayObject, NameObject, TextStringObject

    base, itself = root.as_uri() + "/", source.as_uri()

    def links(document):
        for page in document.pages:
            for note in page.get("/Annots") or ():
                action = note.get_object().get("/A")
                action = action.get_object() if action is not None else {}
                if str(action.get("/URI", "")).startswith(base):
                    yield page, note, action

    if next(links(PdfReader(io.BytesIO(data))), None) is None:
        return data
    writer = PdfWriter(clone_from=io.BytesIO(data))
    for page, note, action in list(links(writer)):
        address, mark, place = action["/URI"].partition("#")
        if address == itself:
            kept = [item for item in page["/Annots"] if item != note]
            page[NameObject("/Annots")] = ArrayObject(kept)
            del note.get_object()["/A"]
            continue
        address = os.path.relpath(
            address.removeprefix("file://"), source.parent.as_posix()
        )
        # Word's own backslashes: a network folder has two, and LibreOffice drops one.
        if address.startswith("%5C"):
            address = "file://" + address.replace("%5C", "/").lstrip("/")
        address = address.replace("%5C", "/")
        action[NameObject("/URI")] = TextStringObject(address + mark + place)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def convert(source_bytes, source, target, root):
    """Convert one verified file with fixed LibreOffice filters and a private profile, then verify."""
    from src.application.services.office_plan_contract import SHEETS, convert_pair
    from src.infrastructure import office_output_checks as checks

    infilter, convert_to = convert_pair(source, target)
    inbox = root.joinpath("in", *["aevra"] * INBOX_DEPTH)
    outbox = root / "out"
    inbox.mkdir(parents=True)
    outbox.mkdir()
    path = inbox / f"source.{source}"
    path.write_bytes(source_bytes)
    command = [
        "/usr/bin/libreoffice",
        "-env:UserInstallation=" + (root / "profile").as_uri(),
        "--headless",
        "--nologo",
        "--nodefault",
        "--nofirststartwizard",
        "--norestore",
        "--nolockcheck",
        "--unaccept=all",
    ]
    if infilter is not None:
        command.append("--infilter=" + infilter)
    command += ["--convert-to", convert_to, "--outdir", str(outbox), str(path)]
    with tempfile.TemporaryFile(dir=root) as stdout:
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=subprocess.STDOUT,
                timeout=LIBREOFFICE_SECONDS,
                check=False,
                close_fds=True,
            )
        except subprocess.TimeoutExpired:
            raise WorkerTimeout() from None
    produced = list(outbox.iterdir())
    if target == SHEETS:
        if result.returncode != 0:
            checks.reject("convert_failed")
        return sheet_tables(source_bytes, outbox)
    expected = outbox / f"source.{target}"
    if result.returncode != 0 or produced != [expected] or not expected.is_file():
        checks.reject("convert_failed")
    if expected.stat().st_size > MAX_OUTPUT_BYTES:
        checks.reject("output_limits_exceeded")
    data = expected.read_bytes()
    if target == "pdf":
        # An Office source passed the reading rules; its hyperlinks stay in the PDF.
        links = source in ("docx", "xlsx", "pptx")
        if links:
            data = neighbour_links(data, path, root)
        return data, checks.verify_pdf_output(data, links)
    if target == "docx":
        data = checks.normalize_targets(data)
        if source in ("md", "txt"):
            from src.infrastructure.docx_style import restyle_text

            data = restyle_text(data)
        return data, checks.verify_docx_output(data)
    if target == "xlsx":
        data = checks.normalize_targets(data)
        return data, checks.verify_xlsx_output(data)
    data, guarded = guard_csv(data)
    return data, dict(checks.verify_csv_output(data), guarded_cells=guarded)


def sheet_tables(source_bytes, outbox):
    """Every visible sheet of a workbook as guarded CSV: the CSV itself, or a ZIP of several."""
    import zipfile

    from openpyxl import load_workbook

    from src.infrastructure import office_output_checks as checks

    workbook = load_workbook(io.BytesIO(source_bytes), read_only=True)
    try:
        names = [s.title for s in workbook.worksheets if s.sheet_state == "visible"]
    finally:
        workbook.close()
    tables, rows, guarded = [], 0, 0
    for name in names:
        path = outbox / f"source-{name}.csv"
        if not path.is_file() or path.stat().st_size > MAX_OUTPUT_BYTES:
            checks.reject("convert_failed")
        data, marked = guard_csv(path.read_bytes())
        rows += checks.verify_csv_output(data)["rows"]
        guarded += marked
        tables.append((name, data))
    if not tables:
        checks.reject("convert_failed")
    found = dict(sheets=len(tables), rows=rows, guarded_cells=guarded)
    if len(tables) == 1:
        return tables[0][1], found
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as package:
        for name, data in tables:
            package.writestr(f"{name}.csv", data)
    return output.getvalue(), found


# ---------------------------------------------------------------------------------------------
# Verify mode: one file a code.run program wrote (ADR-209 §8.4). Nothing is rewritten.


def verify(data, suffix, sources=(), copy=False):
    """Run the output checks of one suffix over untrusted bytes; return the checks record.

    ``sources`` are the user's own files of that type: the output may keep the links, chart
    data, fields and formulas they already have (ADR-202 D13). With one source the record
    also counts what of it the output lost; ``copy``: the output is known to be its copy.
    """
    from src.infrastructure import office_output_checks as checks
    from src.infrastructure.office_source_parts import lost_parts, source_parts

    check = {
        "docx": checks.verify_docx_output,
        "xlsx": checks.verify_xlsx_output,
        "pptx": checks.verify_pptx_output,
    }.get(suffix)
    if check is not None:
        found = check(data, absolute=True, source=source_parts(sources))
        if len(sources) == 1:
            found |= lost_parts(data, sources[0], suffix, copy)
        return found
    if suffix == "pdf":
        return checks.verify_pdf_output(data)
    if suffix == "svg":
        return checks.verify_svg_output(data)
    if suffix == "json":
        return checks.verify_json_output(data)
    checks.reject()


# ---------------------------------------------------------------------------------------------


def observations():
    """Report the namespace facts the host checks: uid, gid, capabilities and routes."""
    status = Path("/proc/self/status").read_text()
    capabilities = next(
        line.split()[1] for line in status.splitlines() if line.startswith("CapEff:")
    )
    routes = len(Path("/proc/net/route").read_text().splitlines()) - 1
    return dict(
        uid=os.getuid(),
        gid=os.getgid(),
        effective_capabilities=capabilities,
        network_routes=routes,
    )


def read_frames(stream):
    """Read the framed payload: (output bytes, [input bytes]).

    Every declared length is checked against the caps before any body is read: the output
    within MAX_SOURCE_BYTES, all bodies within MAX_FRAME_BYTES, nothing after the last.
    """
    from src.infrastructure.office_output_checks import OutputRejected

    head = stream.read(len(FRAME_MAGIC) + 1)
    if len(head) != len(FRAME_MAGIC) + 1 or not head.startswith(FRAME_MAGIC):
        raise OutputRejected("output_rejected")
    count = head[-1]
    if not 1 <= count <= 1 + MAX_COMPARE_INPUTS:
        raise OutputRejected("output_rejected")
    table = stream.read(8 * count)
    if len(table) != 8 * count:
        raise OutputRejected("output_rejected")
    lengths = struct.unpack(f"<{count}Q", table)
    if not 1 <= lengths[0] <= MAX_SOURCE_BYTES:
        raise OutputRejected("output_limits_exceeded")
    if any(length < 1 for length in lengths) or sum(lengths) > MAX_FRAME_BYTES:
        raise OutputRejected("output_limits_exceeded")
    bodies = []
    for length in lengths:
        body = stream.read(length)
        if len(body) != length:
            raise OutputRejected("output_rejected")
        bodies.append(body)
    if stream.read(1):
        raise OutputRejected("output_rejected")
    return bodies[0], bodies[1:]


def open_check(data, suffix):
    """Open verified bytes with python-docx, openpyxl or python-pptx (ADR-222 §12.9 H7)."""
    from src.infrastructure.office_output_checks import OutputRejected

    try:
        if suffix == "docx":
            from docx import Document

            Document(io.BytesIO(data))
        elif suffix == "xlsx":
            from openpyxl import load_workbook

            load_workbook(io.BytesIO(data))
        else:
            from pptx import Presentation

            Presentation(io.BytesIO(data))
    except MemoryError:
        raise
    except Exception as error:
        LOGGER.warning(
            "office_worker_open_failed suffix=%s error_type=%s",
            suffix,
            type(error).__name__,
        )
        raise OutputRejected("output_unreadable") from None


def canonical_xml(raw):
    """C14N bytes of one XML part (no DTD, entities or network), or the raw bytes."""
    from lxml import etree

    parser = etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False
    )
    try:
        return etree.tostring(etree.fromstring(raw, parser), method="c14n")
    except (etree.XMLSyntaxError, ValueError):
        return raw


def comparable_parts(data):
    """{part name: canonical bytes} of a bounded package without docProps/*, or None.

    The ZIP directory passes archive_preflight first; more parts, more expanded bytes or
    case-duplicate names than the output checks allow make the package not comparable.
    """
    from src.application.services.file_storage_policy import DEFAULT_POLICY
    from src.infrastructure.file_content_verifier import archive_preflight
    from src.infrastructure.office_output_checks import MAX_EXPANDED, MAX_PARTS, MAX_XML

    try:
        with tempfile.TemporaryFile() as source:
            source.write(data)
            source.flush()
            archive_preflight(source, DEFAULT_POLICY)
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            entries = [item for item in package.infolist() if not item.is_dir()]
            if len(entries) > MAX_PARTS:
                return None
            if sum(item.file_size for item in entries) > MAX_EXPANDED:
                return None
            names = [item.filename.casefold() for item in entries]
            if len(set(names)) != len(names):
                return None
            parts = {}
            for item in entries:
                if item.filename.startswith("docProps/"):
                    continue
                raw = package.read(item)
                if item.filename.endswith((".xml", ".rels")) and len(raw) <= MAX_XML:
                    raw = canonical_xml(raw)
                parts[item.filename] = raw
            return parts
    except MemoryError:
        raise
    except Exception:
        return None


def same_content(data, inputs):
    """True when the output holds the same parts as one input (ADR-222 §12.9 S5b).

    XML parts compare as C14N, other parts byte for byte; docProps/* is ignored, so a copy
    that only changed document properties counts as unchanged.
    """
    if not inputs:
        return False
    output = comparable_parts(data)
    if output is None:
        return False
    return any(comparable_parts(item) == output for item in inputs)


def verify_main():
    """Verify stdin as the file type named on the command line; return one JSON result."""
    from src.infrastructure.office_output_checks import OutputRejected

    try:
        mode = sys.argv[3] if len(sys.argv) == 4 else None
        suffix = sys.argv[2] if len(sys.argv) in (3, 4) else ""
        if suffix not in VERIFY_SUFFIXES:
            raise OutputRejected("output_rejected")
        if mode is not None and (
            mode not in ("open", "copy", "sources") or suffix not in OPEN_SUFFIXES
        ):
            raise OutputRejected("output_rejected")
        inputs = []
        if mode is not None:
            raw, inputs = read_frames(sys.stdin.buffer)
        else:
            raw = sys.stdin.buffer.read(MAX_SOURCE_BYTES + 1)
            if not 1 <= len(raw) <= MAX_SOURCE_BYTES:
                raise OutputRejected("output_limits_exceeded")
        checks = verify(raw, suffix, inputs, mode == "copy")
        if mode in ("open", "copy"):
            open_check(raw, suffix)
            if same_content(raw, inputs):
                raise OutputRejected("output_no_change")
        result = dict(verified=suffix, checks=checks, **observations())
    except OutputRejected as error:
        result = dict(error=error.code)
    except MemoryError:
        result = dict(error="output_limits_exceeded")
    except Exception as error:
        LOGGER.warning(
            "office_worker_verify_failed error_type=%s", type(error).__name__
        )
        result = dict(error="output_rejected")
    return json.dumps(result, separators=(",", ":"), allow_nan=False).encode()


def main():
    """Apply budgets, read stdin, create, convert or verify, and write exactly one JSON result."""
    resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (90, 91))
    resource.setrlimit(resource.RLIMIT_FSIZE, (128 * 1024**2, 128 * 1024**2))
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    logging.basicConfig(level=logging.WARNING)
    from src.application.services.office_plan_contract import (
        MAX_PAYLOAD_BYTES,
        OfficePlanError,
        convert_pair,
        parse_worker_payload,
    )
    from src.infrastructure.office_output_checks import OutputRejected

    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    failure = "convert_failed" if mode == "convert" else "create_failed"
    if mode == "verify":
        sys.stdout.buffer.write(verify_main())
        sys.stdout.buffer.flush()
        return
    try:
        if mode == "create" and len(sys.argv) == 2:
            raw = sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1)
            kind, plan, images = parse_worker_payload(raw)
            data, checks = create(kind, plan, images)
        elif mode == "convert" and len(sys.argv) == 4:
            source, target = sys.argv[2], sys.argv[3]
            convert_pair(source, target)
            raw = sys.stdin.buffer.read(MAX_SOURCE_BYTES + 1)
            if not 1 <= len(raw) <= MAX_SOURCE_BYTES:
                raise OutputRejected("output_limits_exceeded")
            with tempfile.TemporaryDirectory(prefix="office-", dir="/tmp") as directory:
                data, checks = convert(raw, source, target, Path(directory))
        else:
            raise OfficePlanError("plan_invalid")
        if not 1 <= len(data) <= MAX_OUTPUT_BYTES:
            raise OutputRejected("output_limits_exceeded")
        result = dict(
            content=base64.b64encode(data).decode("ascii"),
            sha256=hashlib.sha256(data).hexdigest(),
            checks=checks,
            **observations(),
        )
    except (OfficePlanError, OutputRejected) as error:
        result = dict(error=error.code)
    except WorkerTimeout:
        result = dict(error="convert_timeout")
    except MemoryError:
        result = dict(error="output_limits_exceeded")
    except Exception as error:
        LOGGER.warning("office_worker_failed error_type=%s", type(error).__name__)
        result = dict(error=failure)
    sys.stdout.buffer.write(
        json.dumps(result, separators=(",", ":"), allow_nan=False).encode()
    )
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
