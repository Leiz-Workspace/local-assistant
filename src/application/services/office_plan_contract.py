"""Validate the typed document, workbook and text plans CORE writes for the host creation tools (ADR-202 D9).

CORE never writes code, paths, markup or package parts. It writes one JSON plan under a
``response_format`` schema; the host validates it here, completely and without repair, and a
sandboxed worker renders it. Workbook formulas pass a closed function allowlist with no external,
structured or dynamic references. The same validators run again inside the worker.
"""

import copy
import json
import logging
import math
import re
import sys
import unicodedata
from urllib.parse import unquote
from uuid import UUID

LOGGER = logging.getLogger(__name__)
PLAN_SCHEMA = "office-plan-v1"
MAX_PLAN_BYTES = 131072
MAX_PAYLOAD_BYTES = 24 * 1024 * 1024
TITLE_CHARS = 120
TEXT_CHARS = 8000
SHORT_CHARS = 2000
MAX_BLOCKS = 500
MAX_LIST_ITEMS = 200
MAX_TABLE_ROWS = 500
MAX_TABLE_COLUMNS = 20
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_SHEETS = 12
MAX_SHEET_ROWS = 2000
MAX_SHEET_COLUMNS = 50
MAX_CELLS = 50000
CELL_CHARS = 4000
FORMULA_CHARS = 1000
FORMULA_TOKENS = 400
FORMULA_DEPTH = 32
MAX_CHARTS = 8
# Rows one chart is taken to span: openpyxl's 7.5 cm chart covers about 15 default rows.
CHART_ROWS = 16
MAX_CSV_ROWS = 10000
MAX_CSV_COLUMNS = 100
MAX_SVG_SHAPES = 500
MAX_JSON_DEPTH = 16
MAX_COLUMN = 16384
# Slide deck plans (ADR-209 §8.2).
MAX_SLIDES = 30
SLIDE_TEXT_CHARS = 300
SLIDE_ITEMS = 8
SLIDE_TABLE_ROWS = 10
SLIDE_TABLE_COLUMNS = 8
SLIDE_CELL_CHARS = 200
NOTES_CHARS = 2000
# A chart on a slide (ADR-242).
SLIDE_CHARTS = ("column", "bar", "line", "pie")
SLIDE_CHART_ROWS, SLIDE_CHART_SERIES, SLIDE_CHART_POINTS = 12, 4, 3
SLIDE_NAME_CHARS, SLIDE_UNIT_CHARS = 60, 30
SLIDE_LAYOUTS = ("title", "bullets", "two_column", "table", "chart", "image")
# The content key each layout requires; any other content key is refused.
SLIDE_CONTENT = {
    "title": (),
    "bullets": ("bullets",),
    "two_column": ("left", "right"),
    "table": ("table",),
    "chart": ("chart",),
    "image": ("image",),
}
MAX_ROW = 1048576
# "form" is a Word file whose layout a document template composed (ADR-232).
KINDS = ("docx", "xlsx", "md", "csv", "json", "html", "svg", "pptx", "form")
SUFFIX = {kind: "docx" if kind == "form" else kind for kind in KINDS}
NUMBER_FORMATS = (
    "General",
    "0",
    "0.00",
    "#,##0",
    "#,##0.00",
    "0%",
    "0.00%",
    "yyyy-mm-dd",
    "dd/mm/yyyy",
    "@",
)
ALIGN = ("left", "center", "right", "justify")
CHART_TYPES = ("column", "bar", "line", "pie", "area", "scatter")
# Functions a workbook formula may call. Everything else is refused, including HYPERLINK,
# WEBSERVICE, FILTERXML, INDIRECT, OFFSET, CALL, REGISTER, RTD, DDE, INFO, CELL and IMAGE.
# Functions that need an _xlfn prefix in OOXML (CONCAT, IFS, XLOOKUP, ...) are left out too.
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
# Refused functions that still fail the whole plan when written in the explicit formula slot:
# they reach the network or the file system, run code, read the environment or follow a
# reference the text does not show. Any other refused formula is kept as inert text there,
# as in the value slot.
FORMULA_DENIED = frozenset(
    {
        "CALL",
        "CELL",
        "COPILOT",
        "DDE",
        "DDEAUTO",
        "DETECTLANGUAGE",
        "DIRECTORY",
        "ENCODEURL",
        "EVALUATE",
        "EXEC",
        "FCLOSE",
        "FILES",
        "FILTERXML",
        "FOPEN",
        "FPOS",
        "FREAD",
        "FREADLN",
        "FSIZE",
        "FWRITE",
        "FWRITELN",
        "HYPERLINK",
        "IMAGE",
        "INDIRECT",
        "INFO",
        "OFFSET",
        "PY",
        "REGISTER",
        "REGISTER.ID",
        "RTD",
        "RUN",
        "SQL.REQUEST",
        "STOCKHISTORY",
        "TRANSLATE",
        "WEBSERVICE",
    }
)
FORMULA_DENIED_PREFIXES = ("CUBE", "GET.", "SET.", "DDE")
SHEET_FORBIDDEN = set("[]:*?/\\")
# Extensions a model may write into a plan title; file_name drops them before adding its own.
TITLE_EXTENSION = re.compile(
    r"\.(?:docx?|xlsx?|xlsm|csv|tsv|md|markdown|txt|pdf|pptx?|html?|json|odt|ods)$",
    re.IGNORECASE,
)
# Two or more escaped bytes above ASCII in a row: one accented letter of a URL.
URL_LETTERS = re.compile(r"(?:%[89A-Fa-f][0-9A-Fa-f]){2,}")
COLOR = re.compile(r"[0-9A-Fa-f]{6}")
CELL = re.compile(r"\$?([A-Za-z]{1,3})\$?([0-9]{1,7})")
PLAIN_CELL = re.compile(r"([A-Z]{1,3})([0-9]{1,7})")
FORMULA_TOKEN = re.compile(
    r"""
    (?P<space>[ ]+)
    |(?P<string>"(?:[^"]|"")*")
    |(?P<sheet>(?:'(?:[^']|'')+'|[^\W\d][\w.]*)!)
    |(?P<function>[A-Za-z][A-Za-z0-9.]*(?=\())
    |(?P<range>\$?[A-Za-z]{1,3}\$?[0-9]{1,7}(?::\$?[A-Za-z]{1,3}\$?[0-9]{1,7})?
        |\$?[A-Za-z]{1,3}:\$?[A-Za-z]{1,3}
        |\$?[0-9]{1,7}:\$?[0-9]{1,7})(?![A-Za-z0-9_.(!])
    |(?P<number>(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)
    |(?P<boolean>(?:TRUE|FALSE)(?![A-Za-z0-9_.(]))
    |(?P<operator><>|<=|>=|[-+*/^&=<>%,;()])
    """,
    re.VERBOSE,
)


class OfficePlanError(Exception):
    """Carry one finite plan code without plan text."""

    def __init__(self, code="plan_invalid", check=""):
        """Keep the public code and, for operator logs, the contract check that refused."""
        self.code = code
        self.check = check
        super().__init__(code)


def refuse(code="plan_invalid"):
    """Raise the finite plan refusal, naming the refusing check (function and line only)."""
    caller = sys._getframe(1)
    raise OfficePlanError(code, f"{caller.f_code.co_name}:{caller.f_lineno}")


def unique_pairs(pairs):
    """Refuse duplicate JSON keys instead of keeping the last one."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_field")
        result[key] = value
    return result


def reject_constant(value):
    """Refuse NaN and Infinity in transport JSON."""
    raise ValueError("nonfinite_json")


def decode_plan(raw):
    """Parse the model's JSON text strictly: one object, no duplicates or non-finite numbers."""
    try:
        if type(raw) is str:
            raw = raw.encode("utf-8")
        if type(raw) is not bytes or not 1 <= len(raw) <= MAX_PLAN_BYTES:
            refuse("plan_too_large" if type(raw) is bytes and raw else "plan_invalid")
        value = json.loads(
            raw, object_pairs_hook=unique_pairs, parse_constant=reject_constant
        )
    except OfficePlanError:
        raise
    except (ValueError, UnicodeError, RecursionError):
        refuse()
    if type(value) is not dict:
        refuse()
    return value


def text(value, limit=TEXT_CHARS, *, empty=True, single_line=False):
    """Accept XML-representable text within a character bound."""
    if (
        type(value) is not str
        or len(value) > limit
        or (not empty and not value.strip())
    ):
        refuse()
    for character in value:
        code = ord(character)
        if not (
            code in (9, 10, 13)
            or 0x20 <= code <= 0xD7FF
            or 0xE000 <= code <= 0xFFFD
            or 0x10000 <= code <= 0x10FFFF
        ):
            refuse()
    if single_line and ("\n" in value or "\r" in value):
        refuse()
    return value


def keys(value, required, optional=()):
    """Require an object with exactly the required keys and only known optional ones."""
    if type(value) is not dict:
        refuse()
    present = set(value)
    if not set(required) <= present or present - set(required) - set(optional):
        refuse()
    return value


def boolean(value, default=False):
    """Accept an optional JSON boolean."""
    if value is None:
        return default
    if type(value) is not bool:
        refuse()
    return value


def number(value, low, high):
    """Accept a finite JSON number within bounds (booleans are not numbers)."""
    if type(value) not in (int, float) or not math.isfinite(value):
        refuse()
    if not low <= value <= high:
        refuse()
    return value


def choice(value, options, default=None):
    """Accept one value of a closed list, or the default when absent."""
    if value is None:
        return default
    if value not in options:
        refuse()
    return value


def title_of(value):
    """Validate the plan title used for the file name and document properties.

    CORE sometimes writes the title as in a URL ("Chi_Ph%C3%AD"); accented letters written
    that way are read back, while "100%" and an escape that is not text stay as they are.
    """
    title = text(value, TITLE_CHARS, empty=False, single_line=True)
    if URL_LETTERS.search(title):
        try:
            title = text(
                unquote(title, errors="strict"),
                TITLE_CHARS,
                empty=False,
                single_line=True,
            )
        except (UnicodeDecodeError, OfficePlanError):
            pass
    return title.strip()


def file_name(title, suffix):
    """Derive a store display name from the plan title: letters, digits and a few separators.

    A file extension the model wrote into the title ("Bảng lương.xlsx") is dropped first, so
    the name never ends in a doubled or mismatched suffix ("Bảng lương-xlsx.xlsx").
    """
    name = unicodedata.normalize("NFC", title).strip()
    while True:
        stem = TITLE_EXTENSION.sub("", name).rstrip()
        if stem == name:
            break
        name = stem
    kept = []
    for character in name:
        category = unicodedata.category(character)
        if category[0] in ("L", "N") or character in " -_()":
            kept.append(character)
        else:
            kept.append("-")
    stem = re.sub(
        r"[-\s]+", lambda match: "-" if "-" in match[0] else " ", "".join(kept)
    )
    stem = stem.strip(" -_")[:80]
    while len(stem.encode("utf-8")) > 200:
        stem = stem[:-1]
    stem = stem.strip(" -_")
    if not stem or re.fullmatch(
        r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])", stem, re.IGNORECASE
    ):
        stem = "aevra-" + suffix
    return f"{stem}.{suffix}"


# ---------------------------------------------------------------------------------------------
# Document plans (docx, md, html).


def document_block(block, allow_images):
    """Validate and normalize one typed document block."""
    if type(block) is not dict or "type" not in block:
        refuse()
    kind = block["type"]
    if kind == "heading":
        keys(block, ("type", "level", "text"))
        if block["level"] not in (1, 2, 3) or type(block["level"]) is not int:
            refuse()
        return dict(
            type=kind,
            level=block["level"],
            text=text(block["text"], SHORT_CHARS, empty=False, single_line=True),
        )
    if kind == "paragraph":
        keys(block, ("type", "text"), ("style", "bold", "italic", "align"))
        return dict(
            type=kind,
            text=text(block["text"], empty=False),
            style=choice(block.get("style"), ("normal", "quote"), "normal"),
            bold=boolean(block.get("bold")),
            italic=boolean(block.get("italic")),
            align=choice(block.get("align"), ALIGN, "left"),
        )
    if kind == "list":
        keys(block, ("type", "items"), ("ordered",))
        items = block["items"]
        if type(items) is not list or not 1 <= len(items) <= MAX_LIST_ITEMS:
            refuse()
        return dict(
            type=kind,
            ordered=boolean(block.get("ordered")),
            items=[text(item, SHORT_CHARS, empty=False) for item in items],
        )
    if kind == "table":
        keys(block, ("type", "rows"), ("header",))
        header = block.get("header", [])
        rows = block["rows"]
        if type(header) is not list or type(rows) is not list:
            refuse()
        if not 1 <= len(rows) + bool(header) <= MAX_TABLE_ROWS:
            refuse()
        width = max(
            [len(header)] + [len(row) if type(row) is list else 0 for row in rows]
        )
        if not 1 <= width <= MAX_TABLE_COLUMNS:
            refuse()
        clean = []
        for row in rows:
            if type(row) is not list or not row:
                refuse()
            clean.append([text(cell, SHORT_CHARS) for cell in row])
        return dict(
            type=kind,
            header=[text(cell, SHORT_CHARS, single_line=True) for cell in header],
            rows=clean,
            columns=width,
        )
    if kind == "code":
        keys(block, ("type", "text"), ("language",))
        language = block.get("language", "")
        if type(language) is not str or not re.fullmatch(
            r"[A-Za-z0-9_+#.-]{0,20}", language
        ):
            refuse()
        return dict(type=kind, text=text(block["text"], empty=False), language=language)
    if kind == "page_break":
        keys(block, ("type",))
        return dict(type=kind)
    if kind == "image" and allow_images:
        keys(block, ("type", "artifact_id"), ("caption", "width_cm"))
        try:
            identifier = str(UUID(block["artifact_id"]))
        except (TypeError, ValueError, AttributeError):
            refuse("plan_image_invalid")
        caption = block.get("caption", "")
        return dict(
            type=kind,
            artifact_id=identifier,
            caption=text(caption, SHORT_CHARS, single_line=True),
            width_cm=float(number(block.get("width_cm", 15), 2, 17)),
        )
    refuse()


def validate_document_plan(value, *, allow_images=False):
    """Validate a whole document plan; refuse rather than repair any deviation."""
    keys(value, ("title", "blocks"))
    blocks = value["blocks"]
    if type(blocks) is not list or not 1 <= len(blocks) <= MAX_BLOCKS:
        refuse()
    clean = [document_block(block, allow_images) for block in blocks]
    if sum(block["type"] == "image" for block in clean) > MAX_IMAGES:
        refuse("plan_image_invalid")
    if all(block["type"] == "page_break" for block in clean):
        refuse()
    return dict(title=title_of(value["title"]), blocks=clean)


# ---------------------------------------------------------------------------------------------
# Workbook plans (xlsx).


def column_number(letters):
    """Convert A..XFD to 1..16384."""
    result = 0
    for character in letters.upper():
        result = result * 26 + ord(character) - 64
    return result


def column_letters(number_value):
    """Convert 1..16384 to A..XFD."""
    letters = ""
    while number_value:
        number_value, remainder = divmod(number_value - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def plain_cell(value):
    """Parse an unqualified A1 cell (no $) into (row, column) within the sheet limits."""
    if type(value) is not str:
        refuse()
    match = PLAIN_CELL.fullmatch(value)
    if match is None:
        refuse()
    column, row = column_number(match[1]), int(match[2])
    if not 1 <= column <= MAX_COLUMN or not 1 <= row <= MAX_ROW:
        refuse()
    return row, column


def plain_range(value):
    """Parse an unqualified A1:B5 range into (row1, col1, row2, col2), ordered."""
    if type(value) is not str or value.count(":") != 1:
        refuse()
    first, last = (plain_cell(part) for part in value.split(":"))
    if first[0] > last[0] or first[1] > last[1]:
        refuse()
    return (*first, *last)


def sheet_name(value):
    """Accept an Excel-valid sheet name."""
    name = text(value, 31, empty=False, single_line=True)
    if (
        name != name.strip()
        or SHEET_FORBIDDEN & set(name)
        or name.startswith("'")
        or name.endswith("'")
        or name.casefold() == "history"
    ):
        refuse()
    return name


def check_reference(token):
    """Bound the rows and columns of one A1, A:A or 1:1 reference token."""
    for part in token.replace("$", "").split(":"):
        if part.isdigit():
            if not 1 <= int(part) <= MAX_ROW:
                refuse("formula_refused")
            continue
        match = re.fullmatch(r"([A-Za-z]{1,3})([0-9]{1,7})?", part)
        if match is None or not 1 <= column_number(match[1]) <= MAX_COLUMN:
            refuse("formula_refused")
        if match[2] is not None and not 1 <= int(match[2]) <= MAX_ROW:
            refuse("formula_refused")


def character_class(character):
    """Name the class of one character for operator logs, never a letter or digit of text."""
    if character.isascii() and not character.isalnum():
        return repr(character)
    if character.isalpha():
        return (
            "letter"
            if character.isascii()
            else f"letter:{unicodedata.category(character)}"
        )
    if character.isdigit():
        return "digit"
    return f"U+{ord(character):04X}"


def formula_tokens(body):
    """Split a formula body into (kind, token) pairs, refusing any text outside the grammar."""
    position, tokens = 0, []
    while position < len(body):
        match = FORMULA_TOKEN.match(body, position)
        if match is None:
            caller = sys._getframe(0)
            raise OfficePlanError(
                "formula_refused",
                f"{caller.f_code.co_name}:{caller.f_lineno} "
                f"char={character_class(body[position])}",
            )
        tokens.append((match.lastgroup, match[0]))
        position = match.end()
        if len(tokens) > FORMULA_TOKENS:
            refuse("formula_refused")
    return tokens


def locale_separators(tokens):
    """Rewrite Vietnamese-locale ';' argument separators to the ',' that OOXML stores.

    In that locale a comma is the decimal mark, so with ';' present a comma is accepted only
    between two digit runs ("1,5" becomes 1.5); any other comma is refused as ambiguous.
    """
    if not any(kind == "operator" and token == ";" for kind, token in tokens):
        return tokens
    result, index = [], 0
    while index < len(tokens):
        kind, token = tokens[index]
        if kind == "operator" and token == ",":
            before = result[-1] if result else None
            after = tokens[index + 1] if index + 1 < len(tokens) else None
            if (
                before is None
                or after is None
                or before[0] != "number"
                or after[0] != "number"
                or not before[1].isdigit()
                or not after[1][:1].isdigit()
            ):
                refuse("formula_refused")
            result[-1] = ("number", before[1] + "." + after[1])
            index += 2
            continue
        result.append(
            ("operator", ",") if token == ";" and kind == "operator" else (kind, token)
        )
        index += 1
    return result


def check_formula(formula, sheets):
    """Accept one formula built only from allowlisted functions, local references and literals.

    Refused: external workbooks (``[1]Sheet!A1``), unknown sheets, structured and dynamic
    references, defined names, array braces, ``@``, ``#`` error literals, DDE ``|`` syntax,
    a comma outside every function call (a decimal comma Excel cannot read) and every function
    outside FORMULA_FUNCTIONS. Returns the formula in the form the workbook stores: Vietnamese
    ';' separators become ',' and an unquoted non-ASCII sheet name is quoted; any other
    accepted formula is returned unchanged.
    """
    if (
        type(formula) is not str
        or not formula.startswith("=")
        or not 2 <= len(formula) <= FORMULA_CHARS
    ):
        refuse("formula_refused")
    try:
        text(formula, FORMULA_CHARS, single_line=True)
    except OfficePlanError:
        refuse("formula_refused")
    known = {name.casefold() for name in sheets}
    tokens = locale_separators(formula_tokens(formula[1:]))
    depth, pieces = 0, []
    for index, (kind, token) in enumerate(tokens):
        if kind == "sheet":
            name = token[:-1]
            if name.startswith("'"):
                name = name[1:-1].replace("''", "'")
            elif not name.isascii():
                token = f"'{name}'!"
            if name.casefold() not in known:
                refuse("formula_refused")
            following = tokens[index + 1] if index + 1 < len(tokens) else None
            if following is None or following[0] != "range":
                refuse("formula_refused")
        elif kind == "function":
            if token.upper() not in FORMULA_FUNCTIONS:
                refuse("formula_refused")
        elif kind == "range":
            check_reference(token)
        elif token == "(":
            depth += 1
            if depth > FORMULA_DEPTH:
                refuse("formula_refused")
        elif token == ")":
            depth -= 1
            if depth < 0:
                refuse("formula_refused")
        elif kind == "operator" and token == "," and depth == 0:
            refuse("formula_refused")
        pieces.append(token)
    if depth != 0:
        refuse("formula_refused")
    rebuilt = "=" + "".join(pieces)
    return formula if rebuilt == formula else rebuilt


def harmless_formula_refusal(formula):
    """Say whether a formula that check_formula refused may be kept as inert text.

    Only bounded single-line text inside the formula grammar qualifies, such as an unlisted
    function (ROW, ISERROR), an unknown sheet, an unclosed parenthesis or a decimal comma.
    External workbooks, DDE ('|'), array braces and any other syntax outside the grammar, a
    qualifier that is not a valid sheet name and every FORMULA_DENIED function are not
    harmless.
    """
    if (
        type(formula) is not str
        or not formula.startswith("=")
        or not 2 <= len(formula) <= FORMULA_CHARS
    ):
        return False
    try:
        text(formula, FORMULA_CHARS, single_line=True)
        tokens = formula_tokens(formula[1:])
    except OfficePlanError:
        return False
    for kind, token in tokens:
        if kind == "function":
            name = token.upper()
            if name in FORMULA_DENIED or name.startswith(FORMULA_DENIED_PREFIXES):
                return False
        elif kind == "sheet":
            name = token[:-1]
            if name.startswith("'"):
                name = name[1:-1].replace("''", "'")
            # '[Book.xlsx]Sheet' or a path is an external reference, never a sheet name.
            if SHEET_FORBIDDEN & set(name):
                return False
    return True


def workbook_cell(value, sheets):
    """Normalize one cell: a plain value, or an object with a value or an allowlisted formula.

    A refused explicit formula fails the plan unless the refusal is harmless; a harmless one
    moves to the value slot, so the worker writes it as text and counts it, as it does for the
    same text written as a value.
    """
    if value is None or type(value) in (str, bool, int, float):
        value = {"value": value}
    keys(
        value,
        (),
        (
            "value",
            "formula",
            "bold",
            "italic",
            "fill",
            "color",
            "number_format",
            "align",
            "wrap",
        ),
    )
    if "value" in value and "formula" in value:
        refuse()
    raw = value.get("value")
    if type(raw) is str:
        text(raw, CELL_CHARS)
    elif type(raw) in (int, float):
        if not math.isfinite(raw) or abs(raw) > 1e15:
            refuse()
    elif raw is not None and type(raw) is not bool:
        refuse()
    formula = value.get("formula")
    if formula is not None:
        try:
            formula = check_formula(formula, sheets)
        except OfficePlanError:
            if not harmless_formula_refusal(formula):
                raise
            raw, formula = formula, None
    for key in ("fill", "color"):
        if key in value and (
            type(value[key]) is not str
            or COLOR.fullmatch(value[key].lstrip("#")) is None
        ):
            refuse()
    return dict(
        value=raw,
        formula=formula,
        bold=boolean(value.get("bold")),
        italic=boolean(value.get("italic")),
        fill=value["fill"].lstrip("#").upper() if "fill" in value else None,
        color=value["color"].lstrip("#").upper() if "color" in value else None,
        number_format=choice(value.get("number_format"), NUMBER_FORMATS),
        align=choice(value.get("align"), ALIGN[:3]),
        wrap=boolean(value.get("wrap")),
    )


# One cell of a chart reference with optional absolute markers ($B$2).
ABSOLUTE_CELL = re.compile(r"\$?([A-Z]{1,3})\$?([0-9]{1,7})")


def relative_reference(reference):
    """Drop the absolute markers of a chart range or cell ("$B$2:$B$6" -> "B2:B6").

    Live 2026-12-05: CORE wrote a scatter chart as "Dữ Liệu!$B$2:$B$6" with its anchor
    "Dữ Liệu!$D$1", and the whole workbook was refused. A chart range is absolute anyway,
    so the markers mean nothing there; any other form is returned unchanged for plain_cell
    to refuse.
    """
    if type(reference) is not str:
        return reference
    parts = reference.split(":")
    matches = [ABSOLUTE_CELL.fullmatch(part) for part in parts]
    if len(parts) > 2 or None in matches:
        return reference
    return ":".join(match[1] + match[2] for match in matches)


def sheet_reference(value, sheet, names):
    """Split an optional sheet qualifier off a chart reference: (sheet name, plain part).

    CORE often qualifies chart ranges the way formulas are written ("'Sales'!A1:B3"), and a
    chart may read another sheet of the workbook, as in Excel. The qualifier must name a
    sheet of this plan (compared case-insensitively, as Excel does); the canonical name is
    returned. A plain reference belongs to the chart's own sheet.
    """
    if type(value) is not str or "!" not in value:
        return sheet, relative_reference(value)
    prefix, _, reference = value.rpartition("!")
    if len(prefix) >= 2 and prefix[0] == prefix[-1] == "'":
        prefix = prefix[1:-1].replace("''", "'")
    for name in names:
        if name.casefold() == prefix.casefold():
            return name, relative_reference(reference)
    refuse()


def text_label(cell, numbers=False):
    """Say whether a normalized cell holds a usable series title.

    A non-empty text label always qualifies; with numbers, a plain number (a year such as
    2022) does too.
    """
    if cell is None or cell["formula"] is not None:
        return False
    value = cell["value"]
    if numbers and type(value) in (int, float):
        return True
    return type(value) is str and value.strip() != "" and not value.startswith("=")


def chart_layout(data, categories, same_sheet, titles, label):
    """Fit a chart's data and categories so each series lines up with its categories.

    Coordinates are (position, series) pairs: (row, column) when the series run down columns,
    (column, row) when they run along rows. data is (p1, s1, p2, s2); categories is
    (q1, t, q2, t) or None; label(p, s, numbers) says whether that data-sheet cell is a text
    label (or, with numbers, a plain number). A first series that repeats the categories
    line on the same sheet is dropped. With titles left true (or omitted) the titles line is
    chosen from the layout: the line just before the categories; else the first data line
    when it is all text (the categories then skip that header line too); else the line
    before the data when the data starts with the categories and that line is all text.
    Otherwise an omitted titles_from_data gives no titles, while an explicit true is kept
    (number titles such as years included): the first data line holds the titles, and when
    same-sheet categories start on that line the categories skip it too, or the titles are
    dropped if that line is not all titles. An explicit false is kept. Returns
    (data, categories, titles).
    """
    p1, s1, p2, s2 = data
    if categories is not None:
        q1, t, q2, _ = categories
        if same_sheet and t == s1 and s2 > s1:
            s1 += 1
    if titles is not False:
        explicit = titles is True
        series = range(s1, s2 + 1)
        aligned = categories is not None and same_sheet and q1 == p1
        if categories is not None and p1 == q1 - 1:
            titles = True
        elif all(label(p1, s) for s in series):
            titles = True
            if aligned and q2 > q1:
                q1 += 1
        elif (
            categories is not None
            and p1 == q1
            and p1 > 1
            and all(label(p1 - 1, s, explicit) for s in series)
        ):
            p1 -= 1
            titles = True
        elif not explicit:
            titles = False
        elif aligned:
            # Keeping the first line as titles would shift every value one category.
            titles = q2 > q1 and all(label(p1, s, True) for s in series)
            if titles:
                q1 += 1
    if categories is not None:
        categories = (q1, t, q2, t)
    return (p1, s1, p2, s2), categories, titles


def range_text(first_row, first_column, last_row, last_column):
    """Format a plain A1:B5 range."""
    return (
        f"{column_letters(first_column)}{first_row}:"
        f"{column_letters(last_column)}{last_row}"
    )


def workbook_chart(chart, sheet, sizes, cells):
    """Validate one native chart: its ranges may read any sheet, its anchor is its own.

    Categories along one row (months across columns) make the series run along rows
    (from_rows). The data and categories are then fitted by chart_layout, so a data range
    that starts on the first value row or repeats the categories column still draws each
    value against its own category. A chart without an anchor gets anchor None here and is
    placed by place_default_charts once every anchor on its sheet is known.
    """
    keys(chart, ("type", "data"), ("title", "categories", "anchor", "titles_from_data"))
    kind = choice(chart["type"], CHART_TYPES)
    data_sheet, reference = sheet_reference(chart["data"], sheet, sizes)
    data = plain_range(reference)
    rows, columns = sizes[data_sheet]
    if data[2] > rows or data[3] > columns:
        refuse()
    categories_sheet, category_reference = sheet_reference(
        chart.get("categories"), sheet, sizes
    )
    if category_reference is not None:
        categories = plain_range(category_reference)
        rows, columns = sizes[categories_sheet]
        if categories[2] > rows or categories[3] > columns:
            refuse()
        if categories[1] != categories[3] and categories[0] != categories[2]:
            refuse()
    else:
        categories = categories_sheet = None
    from_rows = categories is not None and categories[1] != categories[3]
    titles = chart.get("titles_from_data")
    titles = None if titles is None else boolean(titles)
    rows = cells[data_sheet]

    def label(position, series, numbers=False):
        row, column = (series, position) if from_rows else (position, series)
        if row > len(rows) or column > len(rows[row - 1]):
            return False
        return text_label(rows[row - 1][column - 1], numbers)

    def oriented(bounds):
        # (row1, col1, row2, col2) <-> (position1, series1, position2, series2).
        first_row, first_column, last_row, last_column = bounds
        if from_rows:
            return first_column, first_row, last_column, last_row
        return bounds

    fitted, fitted_categories, titles = chart_layout(
        oriented(data),
        None if categories is None else oriented(categories),
        categories_sheet == data_sheet,
        titles,
        label,
    )
    reference = range_text(*oriented(fitted))
    if fitted_categories is not None:
        category_reference = range_text(*oriented(fitted_categories))
    anchor = chart.get("anchor")
    if anchor is not None:
        anchor_sheet, anchor = sheet_reference(anchor, sheet, sizes)
        if anchor_sheet != sheet:
            # Live 2026-12-05: a six-step turn lost its whole workbook to a chart anchored on
            # another sheet. The anchor only places the chart, so it takes the default place
            # on its own sheet instead.
            anchor = None
        else:
            plain_cell(anchor)
    return dict(
        type=kind,
        title=text(chart.get("title", ""), TITLE_CHARS, single_line=True),
        data=reference,
        data_sheet=data_sheet,
        categories=category_reference,
        categories_sheet=categories_sheet,
        anchor=anchor,
        titles_from_data=titles,
        from_rows=from_rows,
    )


def hides_cells(anchor, rows):
    """Whether a chart at this cell would lie over cells of the sheet (live 2027-01-02)."""
    row, column = plain_cell(anchor)
    return any(
        cell not in (None, "") and not (type(cell) is dict and cell.get("value") == "")
        for cells in rows[row - 1 : row + 9]
        for cell in cells[column - 1 : column + 4]
    )


def on_top(anchor, other):
    """Whether two charts at these cells cover each other; a chart is eight columns wide."""
    (row, column), (below, right) = plain_cell(anchor), plain_cell(other)
    return abs(row - below) < CHART_ROWS - 2 and abs(column - right) < 6


def place_default_charts(charts, column):
    """Anchor each chart without one in the default column, on the first free rows.

    Every chart is taken to span CHART_ROWS rows from its anchor row, whatever its column,
    so a default chart covers neither an explicit chart nor an earlier default one. Of two
    charts at one cell the second counts as one without an anchor: it hid the first.
    """
    anchors = set()
    for chart in charts:
        if chart["anchor"] in anchors:
            chart["anchor"] = None
        anchors.add(chart["anchor"])
    taken = [
        plain_cell(chart["anchor"])[0]
        for chart in charts
        if chart["anchor"] is not None
    ]
    for chart in charts:
        if chart["anchor"] is not None:
            continue
        row, moved = 2, True
        while moved:
            moved = False
            for start in taken:
                if start < row + CHART_ROWS and row < start + CHART_ROWS:
                    row, moved = start + CHART_ROWS, True
        taken.append(row)
        chart["anchor"] = column + str(row)


# A bare current-row structured reference such as [@Dân số] or [@[Diện tích (km²)]], outside
# every string literal. A reference right after a name, cell, sheet qualifier or quote
# or range colon (Table1[@x], Data![@x], A1[@x], Data!A2:[@x]) is not matched: it may mean
# another table or sheet, so it stays for check_formula to refuse.
STRUCTURED_ROW = re.compile(
    r'(?P<string>"(?:[^"]|"")*")'
    r"|(?<![\w.!$'\]:])\[@(?:\[(?P<quoted>[^\[\]']+)\]|(?P<bare>[^\[\]']+))\]"
)


def header_names(row):
    """Return the text of each header cell, or None for a cell without text."""
    names = []
    for cell in row:
        value = cell.get("value") if type(cell) is dict else cell
        names.append(value.strip() if type(value) is str and value.strip() else None)
    return names


def current_row_references(formula, headers, row_number):
    """Rewrite current-row structured references to the A1 cell of the named column.

    Live 2026-12-05: the planner wrote =ROUND([@Dân số]/[@Diện tích (km²)], 2) for a density
    column, which the formula grammar refuses, so the whole workbook failed. A reference
    whose name matches exactly one header (exactly, else ignoring case) becomes that
    column's cell on the formula's own row; any other reference is left for check_formula
    to refuse. The result is checked in full like every formula.
    """
    if type(formula) is not str or "[@" not in formula:
        return formula

    def replace(match):
        if match["string"] is not None:
            return match[0]
        name = (match["quoted"] or match["bare"]).strip()
        found = [index for index, header in enumerate(headers) if header == name]
        if not found:
            folded = name.casefold()
            found = [
                index
                for index, header in enumerate(headers)
                if header is not None and header.casefold() == folded
            ]
        if len(found) != 1:
            return match[0]
        return column_letters(found[0] + 1) + str(row_number)

    return STRUCTURED_ROW.sub(replace, formula)


def cell_values(row):
    """Return the plain values of a row's cells and whether any cell holds a formula."""
    values = [cell.get("value") if type(cell) is dict else cell for cell in row]
    formulas = any(type(cell) is dict and cell.get("formula") for cell in row)
    return [value for value in values if value not in (None, "")], formulas


def table_break(row, folded_headers, data_seen):
    """Say whether a row ends the first table.

    An empty row ends it, and so does a row that repeats a header name (a second table's
    header). After the first data row, a row made only of two or more names, with no
    formula, ends it too; right under the header such a row is a units or note row.
    """
    if type(row) is not list:
        return True
    filled, formulas = cell_values(row)
    if not filled and not formulas:
        return True
    if any(type(v) is str and v.strip().casefold() in folded_headers for v in filled):
        return True
    return (
        data_seen
        and not formulas
        and len(filled) >= 2
        and all(type(v) is str for v in filled)
    )


def resolve_row_references(rows):
    """Return the rows with current-row references of the first table in A1 form.

    The first row names the columns. Only rows of that first table are rewritten (see
    table_break); every reference after it stays for check_formula to refuse. Review
    2026-12-05: a second table without an empty row before it, whose header repeats no
    first-table name and holds a number (a year), is not detected; such a plan is rare.
    """
    if not rows or type(rows[0]) is not list:
        return rows
    headers = header_names(rows[0])
    folded = {header.casefold() for header in headers if header is not None}
    resolved, active, data_seen = [rows[0]], True, False
    for offset, row in enumerate(rows[1:], start=2):
        if active and table_break(row, folded, data_seen):
            active = False
        if not active or type(row) is not list:
            resolved.append(row)
            continue
        filled, formulas = cell_values(row)
        data_seen = data_seen or formulas or any(type(v) is not str for v in filled)
        cells = []
        for cell in row:
            if type(cell) is dict and type(cell.get("formula")) is str:
                cell = dict(
                    cell,
                    formula=current_row_references(cell["formula"], headers, offset),
                )
            cells.append(cell)
        resolved.append(cells)
    return resolved


LAYOUT_COLORS = ("red", "yellow", "green", "gray")
BANNERS = ("unit", "title", "line", "note")


def sheet_layout(value, rows, sheets):
    """Check the page of a sheet drawn from a template: headings, table, lists, marks (ADR-237).

    Only the host writes it. Every range must lie on the sheet and every rule is a formula of
    the same allowlist as the cells.
    """
    lists = ("banners", "merges", "heights", "choices", "marks")
    keys(value, ("header", "table"), (*lists, "plain"))
    last_row, last_column = len(rows), max([len(row) for row in rows] + [1])

    def inside(name):
        area = plain_range(name)
        if area[2] > last_row or area[3] > last_column:
            refuse()
        return name

    def row_number(row):
        if type(row) is not int:
            refuse()
        return number(row, 1, last_row)

    def rows_of(pair):
        if type(pair) is not list or len(pair) != 2:
            refuse()
        first, last = map(row_number, pair)
        if first > last:
            refuse()
        return [first, last]

    given = {name: value.get(name, []) for name in lists}
    if any(type(items) is not list or len(items) > 400 for items in given.values()):
        refuse()
    pairs = [*given["banners"], *given["heights"]]
    if any(type(pair) is not list or len(pair) != 2 for pair in pairs):
        refuse()
    clean = dict(header=rows_of(value["header"]), table=rows_of(value["table"]))
    # A table the model planned: its columns fit what they hold and its amounts are grouped.
    clean["plain"] = boolean(value.get("plain"))
    clean["banners"] = [
        [row_number(row), choice(kind, BANNERS)] for row, kind in given["banners"]
    ]
    clean["merges"] = [inside(name) for name in given["merges"]]
    clean["heights"] = [
        [row_number(row), float(number(height, 10, 400))]
        for row, height in given["heights"]
    ]
    clean["choices"] = []
    for item in given["choices"]:
        keys(item, ("range", "options"))
        if type(item["options"]) is not list or not item["options"]:
            refuse()
        options = [
            text(option, 60, empty=False, single_line=True)
            for option in item["options"]
        ]
        # Excel keeps the list as one text of at most 255 characters, split at the commas.
        if len(",".join(options)) > 250 or any(set(o) & set(',"') for o in options):
            refuse()
        clean["choices"].append(dict(range=inside(item["range"]), options=options))
    clean["marks"] = []
    for item in given["marks"]:
        keys(item, ("range", "formula", "color"))
        clean["marks"].append(
            dict(
                range=inside(item["range"]),
                formula=check_formula(item["formula"], sheets),
                color=choice(item["color"], LAYOUT_COLORS),
            )
        )
    return clean


PIVOT_KEYS = (
    "source",
    "range",
    "at",
    "row",
    "column",
    "value",
    "rows",
    "columns",
    "caption",
    "blank",
    "numbers",
)


def sheet_pivot(value, sizes, own):
    """Check a PivotTable the host made (ADR-243): both ranges on their sheets, fields in it."""
    keys(value, PIVOT_KEYS)
    if value["source"] not in sizes or value["source"] == own:
        refuse()
    for name, sheet in (("range", value["source"]), ("at", own)):
        area = plain_range(value[name])
        if area[2] > sizes[sheet][0] or area[3] > sizes[sheet][1]:
            refuse()
    source = plain_range(value["range"])
    chosen = [value["row"], value["value"]]
    chosen += [value["column"]] if value["column"] is not None else []
    if source[1] != 1 or source[0] == source[2] or len(set(chosen)) != len(chosen):
        refuse()
    if any(type(place) is not int or not 0 <= place < source[3] for place in chosen):
        refuse()
    listed = (value["rows"], value["columns"])
    if any(type(names) is not list or len(names) > 400 for names in listed):
        refuse()
    if not value["rows"] or bool(value["columns"]) != (value["column"] is not None):
        refuse()
    clean = dict(
        value, blank=boolean(value["blank"]), numbers=boolean(value["numbers"])
    )
    if clean["numbers"] and not all(
        type(name) is str and re.fullmatch(r"[0-9]{1,4}", name)
        for name in value["columns"]
    ):
        refuse()
    for key in ("rows", "columns"):
        clean[key] = [text(name, 2000, empty=False) for name in value[key]]
    clean["caption"] = text(value["caption"], 120, empty=False, single_line=True)
    return clean


def validate_workbook_plan(value):
    """Validate a whole workbook plan: sheets, cells, formulas and charts."""
    keys(value, ("title", "sheets"))
    sheets = value["sheets"]
    if type(sheets) is not list or not 1 <= len(sheets) <= MAX_SHEETS:
        refuse()
    names = []
    for sheet in sheets:
        keys(
            sheet,
            ("name", "rows"),
            ("header", "column_widths", "freeze", "charts", "layout", "pivot"),
        )
        names.append(sheet_name(sheet["name"]))
    if len({name.casefold() for name in names}) != len(names):
        refuse()
    clean, cells, charts, sizes = [], 0, 0, {}
    for name, sheet in zip(names, sheets, strict=True):
        rows = sheet["rows"]
        if type(rows) is not list or len(rows) > MAX_SHEET_ROWS:
            refuse("plan_too_large")
        # Live 2026-12-05: the plan with [@Dân số] left header unset over a row of names.
        if sheet.get("header") is not False:
            rows = resolve_row_references(rows)
        normalized = []
        for row in rows:
            if type(row) is not list or len(row) > MAX_SHEET_COLUMNS:
                refuse("plan_too_large")
            normalized.append([workbook_cell(cell, names) for cell in row])
            cells += len(row)
        if cells > MAX_CELLS:
            refuse("plan_too_large")
        columns = max([len(row) for row in normalized] + [1])
        widths = sheet.get("column_widths", [])
        if type(widths) is not list or len(widths) > MAX_SHEET_COLUMNS:
            refuse()
        widths = [float(number(width, 2, 100)) for width in widths]
        freeze = sheet.get("freeze")
        if freeze is not None:
            plain_cell(freeze)
        chart_rows = sheet.get("charts", [])
        if type(chart_rows) is not list:
            refuse()
        charts += len(chart_rows)
        if charts > MAX_CHARTS:
            refuse("plan_too_large")
        sizes[name] = (max(len(normalized), 1), columns)
        clean.append(
            dict(
                name=name,
                rows=normalized,
                header=boolean(sheet.get("header")),
                column_widths=widths,
                freeze=freeze,
                charts=chart_rows,
            )
        )
        if sheet.get("layout") is not None:
            clean[-1]["layout"] = sheet_layout(sheet["layout"], normalized, names)
        if sheet.get("pivot") is not None:
            clean[-1]["pivot"] = sheet["pivot"]
    if cells == 0:
        refuse()
    # Charts are checked once every sheet's size is known, since one may read a later sheet.
    rows_by_sheet = {entry["name"]: entry["rows"] for entry in clean}
    for entry in clean:
        entry["charts"] = [
            workbook_chart(chart, entry["name"], sizes, rows_by_sheet)
            for chart in entry["charts"]
        ]
        if entry.get("pivot"):
            entry["pivot"] = sheet_pivot(entry["pivot"], sizes, entry["name"])
        # A default chart goes right of the sheet's own data.
        column = column_letters(min(sizes[entry["name"]][1] + 2, MAX_COLUMN))
        for chart in entry["charts"]:
            if chart["anchor"] and hides_cells(chart["anchor"], entry["rows"]):
                chart["anchor"] = None
        for place, chart in enumerate(entry["charts"]):
            if chart["anchor"] and any(
                on_top(chart["anchor"], other["anchor"])
                for other in entry["charts"][:place]
                if other["anchor"]
            ):
                chart["anchor"] = None
        place_default_charts(entry["charts"], column)
    return dict(title=title_of(value["title"]), sheets=clean)


# ---------------------------------------------------------------------------------------------
# Slide deck plans (pptx).


def slide_items(value, *, empty=False):
    """Accept a list of at most SLIDE_ITEMS short single-line texts."""
    if type(value) is not list or not (0 if empty else 1) <= len(value) <= SLIDE_ITEMS:
        refuse()
    return [
        text(item, SLIDE_TEXT_CHARS, empty=False, single_line=True) for item in value
    ]


def slide_table(value):
    """Accept a table of at most 10 rows by 8 columns of short single-line cells."""
    if type(value) is not list or not 1 <= len(value) <= SLIDE_TABLE_ROWS:
        refuse()
    rows = []
    for row in value:
        if type(row) is not list or not 1 <= len(row) <= SLIDE_TABLE_COLUMNS:
            refuse()
        rows.append([text(cell, SLIDE_CELL_CHARS, single_line=True) for cell in row])
    return rows


def slide_image(value):
    """The id of a stored or drawn picture, or a refusal."""
    try:
        return str(UUID(value))
    except (TypeError, ValueError, AttributeError):
        refuse("plan_image_invalid")


def slide_chart(chart):
    """Validate the chart of a slide: named rows with one finite number for every series."""
    keys(chart, ("kind", "series", "rows"), ("unit",))
    series, rows = chart["series"], chart["rows"]
    if chart["kind"] not in SLIDE_CHARTS or type(series) is not list:
        refuse()
    if not 1 <= len(series) <= SLIDE_CHART_SERIES or type(rows) is not list:
        refuse()
    if not 2 <= len(rows) <= SLIDE_CHART_ROWS:
        refuse()

    def name(value, limit=SLIDE_NAME_CHARS):
        return text(value, limit, empty=False, single_line=True)

    clean = []
    for row in rows:
        keys(row, ("name", "values"))
        values = row["values"]
        if type(values) is not list or len(values) != len(series):
            refuse()
        for value in values:
            if type(value) not in (int, float) or not abs(value) < 1e15:
                refuse()
        clean.append(dict(name=name(row["name"]), values=list(values)))
    figures = [value for row in clean for value in row["values"]]
    if chart["kind"] == "pie" and (
        len(series) > 1 or min(figures) < 0 or not sum(figures)
    ):
        refuse()
    return dict(
        kind=chart["kind"],
        unit=text(chart.get("unit", ""), SLIDE_UNIT_CHARS, single_line=True),
        # The name of a lone series may be the title of its slide.
        series=[name(item, TITLE_CHARS) for item in series],
        rows=clean,
    )


def slide_look(slide, count):
    """The way the points of a slide are shown and their icons, as the host chose them."""
    from src.application.services.deck_forms import SHOWS
    from src.application.services.deck_icons import icons

    clean = {}
    if "show" in slide:
        if slide["show"] not in SHOWS:
            refuse()
        clean["show"] = slide["show"]
    if "icons" in slide:
        names = slide["icons"]
        if type(names) is not list or len(names) != count:
            refuse()
        if any(type(name) is not str or name not in icons() for name in names):
            refuse()
        clean["icons"] = list(names)
    return clean


def deck_slide(slide, allow_images):
    """Validate one slide: a closed layout, its title and exactly the content its layout takes."""
    if type(slide) is not dict:
        refuse()
    layout = slide.get("layout")
    if layout not in SLIDE_LAYOUTS or (layout == "image" and not allow_images):
        refuse()
    content = SLIDE_CONTENT[layout]
    optional = ("notes",) + (("subtitle",) if layout == "title" else ())
    if layout in ("title", "bullets") and allow_images:
        # A picture beside the text; only the host adds one, the planner never sees it.
        optional += ("image", "fill_image")
    if layout == "bullets":
        # How the points belong together and an icon for each; chosen by the host too.
        optional += ("show", "icons")
    if layout == "chart":
        optional += ("points",)
    if layout == "two_column":
        optional += ("heads",)
    keys(slide, ("layout", "title", *content), optional)
    clean = dict(
        layout=layout,
        title=text(slide["title"], TITLE_CHARS, empty=False, single_line=True),
        notes=text(slide.get("notes", ""), NOTES_CHARS),
    )
    if layout in ("title", "bullets"):
        if "image" in slide:
            clean["image"] = slide_image(slide["image"])
        if "fill_image" in slide:
            if type(slide["fill_image"]) is not bool or "image" not in slide:
                refuse()
            clean["fill_image"] = slide["fill_image"]
    if layout == "title":
        clean["subtitle"] = text(slide.get("subtitle", ""), SLIDE_TEXT_CHARS)
    elif layout == "bullets":
        clean["bullets"] = slide_items(slide["bullets"])
        clean |= slide_look(slide, len(clean["bullets"]))
    elif layout == "two_column":
        clean["left"] = slide_items(slide["left"], empty=True)
        clean["right"] = slide_items(slide["right"], empty=True)
        if not clean["left"] and not clean["right"]:
            refuse()
        heads = slide_items(slide.get("heads", []), empty=True)
        if len(heads) not in (0, 2) or any(len(head) > TITLE_CHARS for head in heads):
            refuse()
        if heads and heads[0] != heads[1]:
            # Whose side each column is; a heading that is the first point again is dropped.
            clean["heads"] = heads
    elif layout == "table":
        clean["table"] = slide_table(slide["table"])
    elif layout == "chart":
        clean["chart"] = slide_chart(slide["chart"])
        points = slide_items(slide.get("points", []), empty=True)
        if len(points) > SLIDE_CHART_POINTS:
            refuse()
        clean["points"] = points
    else:
        clean["image"] = slide_image(slide["image"])
    return clean


def validate_deck_plan(value, *, allow_images=False):
    """Validate a whole slide deck plan; refuse rather than repair any deviation."""
    from src.application.services.deck_design import DesignError, check_design

    keys(value, ("title", "slides"), ("design",))
    slides = value["slides"]
    if type(slides) is not list or not 1 <= len(slides) <= MAX_SLIDES:
        refuse("plan_too_large" if type(slides) is list and slides else "plan_invalid")
    clean = [deck_slide(slide, allow_images) for slide in slides]
    if len({slide["image"] for slide in clean if "image" in slide}) > MAX_IMAGES:
        refuse("plan_image_invalid")
    plan = dict(title=title_of(value["title"]), slides=clean)
    if "design" in value:
        # Only the host names a design; the planner's schema has no such key.
        try:
            plan["design"] = check_design(value["design"])
        except DesignError:
            refuse()
    return plan


def plan_images(kind, plan):
    """Return the stored image ids a validated plan places, in plan order."""
    if kind == "pptx":
        return [slide["image"] for slide in plan["slides"] if "image" in slide]
    return [
        block["artifact_id"]
        for block in plan.get("blocks", [])
        if block["type"] == "image"
    ]


# ---------------------------------------------------------------------------------------------
# Text plans (csv, json, svg).


def validate_table_plan(value):
    """Validate a CSV plan: a header and rows of scalar cells."""
    keys(value, ("title", "rows"), ("header",))
    header = value.get("header", [])
    rows = value["rows"]
    if type(header) is not list or type(rows) is not list:
        refuse()
    if len(rows) > MAX_CSV_ROWS or len(header) > MAX_CSV_COLUMNS:
        refuse("plan_too_large")
    if not header and not rows:
        refuse()
    clean = []
    for row in rows:
        if type(row) is not list or len(row) > MAX_CSV_COLUMNS:
            refuse("plan_too_large")
        cells = []
        for cell in row:
            if type(cell) is str:
                text(cell, CELL_CHARS)
            elif type(cell) in (int, float):
                if not math.isfinite(cell):
                    refuse()
            elif cell is not None and type(cell) is not bool:
                refuse()
            cells.append(cell)
        clean.append(cells)
    return dict(
        title=title_of(value["title"]),
        header=[text(cell, SHORT_CHARS, single_line=True) for cell in header],
        rows=clean,
    )


def json_value(value, depth=0):
    """Accept bounded JSON data: finite numbers, XML-safe strings, nested at most 16 deep."""
    if depth > MAX_JSON_DEPTH:
        refuse()
    if type(value) is str:
        return text(value)
    if type(value) in (int, float):
        if not math.isfinite(value):
            refuse()
        return value
    if value is None or type(value) is bool:
        return value
    if type(value) is list:
        return [json_value(item, depth + 1) for item in value]
    if type(value) is dict:
        return {
            text(key, 256): json_value(item, depth + 1) for key, item in value.items()
        }
    refuse()


def validate_json_plan(value):
    """Validate a JSON-file plan: a title and any bounded JSON value."""
    keys(value, ("title", "data"))
    return dict(title=title_of(value["title"]), data=json_value(value["data"]))


SVG_SHAPES = {
    "rect": (("x", "y", "width", "height"), ("rx",)),
    "circle": (("cx", "cy", "r"), ()),
    "ellipse": (("cx", "cy", "rx", "ry"), ()),
    "line": (("x1", "y1", "x2", "y2"), ()),
    "polyline": (("points",), ()),
    "polygon": (("points",), ()),
    "text": (("x", "y", "text"), ("size", "anchor")),
}


def svg_shape(shape, width, height):
    """Validate one typed SVG shape with numeric geometry and hex colours only."""
    if type(shape) is not dict or shape.get("type") not in SVG_SHAPES:
        refuse()
    required, optional = SVG_SHAPES[shape["type"]]
    keys(shape, ("type", *required), (*optional, "fill", "stroke", "stroke_width"))
    limit = max(width, height) * 4
    clean = dict(type=shape["type"])
    for key in required + optional:
        if key not in shape:
            continue
        if key == "points":
            points = shape[key]
            if type(points) is not list or not 2 <= len(points) <= 500:
                refuse()
            clean[key] = [
                [number(pair[0], -limit, limit), number(pair[1], -limit, limit)]
                if type(pair) is list and len(pair) == 2
                else refuse()
                for pair in points
            ]
        elif key == "text":
            clean[key] = text(shape[key], SHORT_CHARS, empty=False, single_line=True)
        elif key == "anchor":
            clean[key] = choice(shape[key], ("start", "middle", "end"))
        elif key == "size":
            clean[key] = number(shape[key], 4, 200)
        else:
            clean[key] = number(shape[key], -limit, limit)
    for key in ("fill", "stroke"):
        if key in shape:
            if type(shape[key]) is not str or (
                shape[key] != "none" and COLOR.fullmatch(shape[key].lstrip("#")) is None
            ):
                refuse()
            clean[key] = (
                shape[key]
                if shape[key] == "none"
                else "#" + shape[key].lstrip("#").upper()
            )
    if "stroke_width" in shape:
        clean["stroke_width"] = number(shape["stroke_width"], 0, 50)
    return clean


def validate_svg_plan(value):
    """Validate an SVG plan: a canvas and typed shapes; no markup, links, styles or scripts."""
    keys(value, ("title", "width", "height", "shapes"), ("background",))
    width = number(value["width"], 16, 4096)
    height = number(value["height"], 16, 4096)
    shapes = value["shapes"]
    if type(shapes) is not list or not 1 <= len(shapes) <= MAX_SVG_SHAPES:
        refuse()
    background = value.get("background")
    if background is not None and (
        type(background) is not str or COLOR.fullmatch(background.lstrip("#")) is None
    ):
        refuse()
    return dict(
        title=title_of(value["title"]),
        width=width,
        height=height,
        background=None if background is None else "#" + background.lstrip("#").upper(),
        shapes=[svg_shape(shape, width, height) for shape in shapes],
    )


def validate_plan(kind, value, *, allow_images=False):
    """Dispatch one decoded plan to the validator of its output kind."""
    if kind in ("docx", "md", "html"):
        return validate_document_plan(
            value, allow_images=allow_images and kind == "docx"
        )
    if kind == "xlsx":
        return validate_workbook_plan(value)
    if kind == "csv":
        return validate_table_plan(value)
    if kind == "json":
        return validate_json_plan(value)
    if kind == "svg":
        return validate_svg_plan(value)
    if kind == "pptx":
        return validate_deck_plan(value, allow_images=allow_images)
    if kind == "form":
        from src.application.services.form_layout import validate_layout

        return validate_layout(value)
    refuse("plan_kind_unsupported")


# ---------------------------------------------------------------------------------------------
# Response schemas for CORE (structure only; bounds are enforced by the validators above).

STRING = {"type": "string"}


def strict(properties, required):
    """Return a closed object schema."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def document_schema(allow_images, image_ids=()):
    """Return the document plan schema for docx (with images) or md/html (without).

    ``image_ids`` limits an image block to the stored images the planner was offered (live
    2026-12-05: a free string let CORE invent an id, and the whole file failed).
    """
    blocks = [
        strict(
            {
                "type": {"const": "heading"},
                "level": {"enum": [1, 2, 3]},
                "text": STRING,
            },
            ("type", "level", "text"),
        ),
        strict(
            {
                "type": {"const": "paragraph"},
                "text": STRING,
                "style": {"enum": ["normal", "quote"]},
                "bold": {"type": "boolean"},
                "italic": {"type": "boolean"},
                "align": {"enum": list(ALIGN)},
            },
            ("type", "text"),
        ),
        strict(
            {
                "type": {"const": "list"},
                "ordered": {"type": "boolean"},
                "items": {"type": "array", "items": STRING, "minItems": 1},
            },
            ("type", "ordered", "items"),
        ),
        strict(
            {
                "type": {"const": "table"},
                "header": {"type": "array", "items": STRING},
                "rows": {
                    "type": "array",
                    "items": {"type": "array", "items": STRING, "minItems": 1},
                },
            },
            ("type", "header", "rows"),
        ),
        strict(
            {"type": {"const": "code"}, "language": STRING, "text": STRING},
            ("type", "text"),
        ),
        strict({"type": {"const": "page_break"}}, ("type",)),
    ]
    if allow_images:
        blocks.append(
            strict(
                {
                    "type": {"const": "image"},
                    "artifact_id": {"enum": list(image_ids)} if image_ids else STRING,
                    "caption": STRING,
                    "width_cm": {"type": "number"},
                },
                ("type", "artifact_id"),
            )
        )
    return strict(
        {
            "title": STRING,
            "blocks": {"type": "array", "items": {"anyOf": blocks}, "minItems": 1},
        },
        ("title", "blocks"),
    )


def workbook_schema():
    """Return the workbook plan schema."""
    style = {
        "bold": {"type": "boolean"},
        "italic": {"type": "boolean"},
        "fill": STRING,
        "color": STRING,
        "number_format": {"enum": list(NUMBER_FORMATS)},
        "align": {"enum": list(ALIGN[:3])},
        "wrap": {"type": "boolean"},
    }
    scalar = [
        STRING,
        {"type": "number"},
        {"type": "boolean"},
        {"type": "null"},
    ]
    cell = {
        "anyOf": [
            *scalar,
            strict({"value": {"anyOf": scalar}, **style}, ("value",)),
            strict({"formula": STRING, **style}, ("formula",)),
        ]
    }
    chart = strict(
        {
            "type": {"enum": list(CHART_TYPES)},
            "title": STRING,
            "data": STRING,
            "categories": STRING,
            "anchor": STRING,
            "titles_from_data": {"type": "boolean"},
        },
        ("type", "data"),
    )
    sheet = strict(
        {
            "name": STRING,
            "header": {"type": "boolean"},
            "column_widths": {"type": "array", "items": {"type": "number"}},
            "freeze": STRING,
            "rows": {"type": "array", "items": {"type": "array", "items": cell}},
            "charts": {"type": "array", "items": chart},
        },
        ("name", "rows"),
    )
    return strict(
        {
            "title": STRING,
            "sheets": {"type": "array", "items": sheet, "minItems": 1},
        },
        ("title", "sheets"),
    )


def table_schema():
    """Return the CSV plan schema."""
    scalar = {
        "anyOf": [STRING, {"type": "number"}, {"type": "boolean"}, {"type": "null"}]
    }
    return strict(
        {
            "title": STRING,
            "header": {"type": "array", "items": STRING},
            "rows": {"type": "array", "items": {"type": "array", "items": scalar}},
        },
        ("title", "header", "rows"),
    )


def deck_schema(allow_images, image_ids=()):
    """Return the slide deck plan schema: one closed object per layout."""
    items = {"type": "array", "items": STRING, "maxItems": SLIDE_ITEMS}
    notes = {"notes": STRING}
    slides = [
        strict(
            {
                "layout": {"const": "title"},
                "title": STRING,
                "subtitle": STRING,
                **notes,
            },
            ("layout", "title"),
        ),
        strict(
            {
                "layout": {"const": "bullets"},
                "title": STRING,
                "bullets": items,
                **notes,
            },
            ("layout", "title", "bullets"),
        ),
        strict(
            {
                "layout": {"const": "two_column"},
                "title": STRING,
                "heads": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 2, "maxLength": 40},
                    "minItems": 2,
                    "maxItems": 2,
                },
                "left": items,
                "right": items,
                **notes,
            },
            ("layout", "title", "heads", "left", "right"),
        ),
        strict(
            {
                "layout": {"const": "table"},
                "title": STRING,
                "table": {
                    "type": "array",
                    "items": {
                        "type": "array",
                        "items": STRING,
                        "minItems": 1,
                        "maxItems": SLIDE_TABLE_COLUMNS,
                    },
                    "minItems": 1,
                    "maxItems": SLIDE_TABLE_ROWS,
                },
                **notes,
            },
            ("layout", "title", "table"),
        ),
        strict(
            {
                "layout": {"const": "chart"},
                "title": STRING,
                "chart": strict(
                    {
                        "kind": {"enum": list(SLIDE_CHARTS)},
                        "unit": STRING,
                        # One entry for every figure, each with both its names; the host
                        # makes series and rows of them (deck_figures.squared).
                        "figures": {
                            "type": "array",
                            "items": strict(
                                {
                                    "name": STRING,
                                    "series": STRING,
                                    "value": {"type": "number"},
                                },
                                ("name", "series", "value"),
                            ),
                            "minItems": 2,
                            "maxItems": SLIDE_CHART_ROWS * SLIDE_CHART_SERIES,
                        },
                    },
                    ("kind", "unit", "figures"),
                ),
                "points": {**items, "maxItems": SLIDE_CHART_POINTS},
                **notes,
            },
            ("layout", "title", "chart"),
        ),
    ]
    if allow_images:
        slides.append(
            strict(
                {
                    "layout": {"const": "image"},
                    "title": STRING,
                    "image": {"enum": list(image_ids)} if image_ids else STRING,
                    **notes,
                },
                ("layout", "title", "image"),
            )
        )
    return strict(
        {
            "title": STRING,
            "slides": {
                "type": "array",
                "items": {"anyOf": slides},
                "minItems": 1,
                "maxItems": MAX_SLIDES,
            },
        },
        ("title", "slides"),
    )


def response_schema(kind, *, allow_images=False, image_ids=()):
    """Return the response_format schema CORE must follow for one output kind."""
    if kind == "pptx":
        return deck_schema(allow_images, tuple(image_ids))
    if kind == "docx":
        return document_schema(allow_images, tuple(image_ids))
    if kind in ("md", "html"):
        return document_schema(False)
    if kind == "xlsx":
        return workbook_schema()
    if kind == "csv":
        return table_schema()
    refuse("plan_kind_unsupported")


# ---------------------------------------------------------------------------------------------
# Worker transport.


def worker_payload(kind, plan, images=()):
    """Encode the decoded plan and verified image bytes (base64) for the sandboxed worker."""
    import base64

    raw = json.dumps(
        dict(
            schema=PLAN_SCHEMA,
            kind=kind,
            plan=plan,
            images={
                identifier: base64.b64encode(data).decode("ascii")
                for identifier, data in images
            },
        ),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(raw) > MAX_PAYLOAD_BYTES:
        refuse("plan_too_large")
    return raw


def parse_worker_payload(raw):
    """Decode the worker payload and validate its plan again, inside the sandbox."""
    import base64

    try:
        if type(raw) is not bytes or not 1 <= len(raw) <= MAX_PAYLOAD_BYTES:
            refuse()
        value = json.loads(
            raw, object_pairs_hook=unique_pairs, parse_constant=reject_constant
        )
    except OfficePlanError:
        raise
    except (ValueError, UnicodeError, RecursionError):
        refuse()
    keys(value, ("schema", "kind", "plan", "images"))
    if value["schema"] != PLAN_SCHEMA or value["kind"] not in KINDS:
        refuse()
    if type(value["images"]) is not dict or len(value["images"]) > MAX_IMAGES:
        refuse()
    plan = validate_plan(value["kind"], value["plan"], allow_images=True)
    images = {}
    for identifier, encoded in value["images"].items():
        try:
            if str(UUID(identifier)) != identifier or type(encoded) is not str:
                refuse()
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError):
            refuse()
        if not 1 <= len(data) <= MAX_IMAGE_BYTES:
            refuse()
        images[identifier] = data
    wanted = set(plan_images(value["kind"], plan))
    if wanted != set(images):
        refuse("plan_image_invalid")
    return value["kind"], plan, images


# ---------------------------------------------------------------------------------------------
# Conversion pairs (file.convert).

# (source suffix, target suffix) -> (LibreOffice input filter or None, --convert-to argument).
PDF_OPTIONS = json.dumps(
    {
        name: dict(type="boolean", value=value)
        for name, value in {
            "ExportFormFields": False,
            "ExportNotes": False,
            "ExportBookmarks": False,
            "UseTaggedPDF": True,
        }.items()
    },
    separators=(",", ":"),
)
TEXT_FILTER = "Text (encoded):UTF8"
# Comma-separated UTF-8 import with quoted fields kept as text, no special-number detection
# and formula evaluation off, so a cell like "=WEBSERVICE(...)" stays text.
CSV_IMPORT = "CSV:44,34,76,1,,,true,false,,,false,,false"
CONVERT_PAIRS = {
    ("docx", "pdf"): (None, "pdf:writer_pdf_Export:" + PDF_OPTIONS),
    ("xlsx", "pdf"): (None, "pdf:calc_pdf_Export:" + PDF_OPTIONS),
    ("pptx", "pdf"): (None, "pdf:impress_pdf_Export:" + PDF_OPTIONS),
    ("md", "pdf"): (TEXT_FILTER, "pdf:writer_pdf_Export:" + PDF_OPTIONS),
    ("txt", "pdf"): (TEXT_FILTER, "pdf:writer_pdf_Export:" + PDF_OPTIONS),
    ("csv", "pdf"): (CSV_IMPORT, "pdf:calc_pdf_Export:" + PDF_OPTIONS),
    ("md", "docx"): (TEXT_FILTER, "docx:MS Word 2007 XML"),
    ("txt", "docx"): (TEXT_FILTER, "docx:MS Word 2007 XML"),
    ("csv", "xlsx"): (CSV_IMPORT, "xlsx:Calc MS Excel 2007 XML"),
    ("xlsx", "csv"): (None, "csv:Text - txt - csv (StarCalc):44,34,76,1"),
}
# Pairs only a download asks for: one CSV for each sheet of a workbook, in a ZIP. A workbook of
# one sheet comes back as that CSV.
SHEETS = "sheets"
DOWNLOAD_PAIRS = {
    ("xlsx", SHEETS): (
        None,
        "csv:Text - txt - csv (StarCalc):44,34,76,1,,0,false,true,false,false,false,-1",
    ),
}


def convert_pair(source, target):
    """Return the fixed LibreOffice filters for an allowlisted pair, or refuse."""
    pair = (source, target)
    if pair in DOWNLOAD_PAIRS:
        return DOWNLOAD_PAIRS[pair]
    if pair not in CONVERT_PAIRS:
        refuse("convert_pair_unsupported")
    return CONVERT_PAIRS[pair]


# ---------------------------------------------------------------------------------------------
# Content text of a decoded plan (the source check of the agent loop's creation step).


def map_content(kind, value, change):
    """Return a deep copy of a decoded plan with ``change`` applied to its content text.

    Content text is every text a reader sees in the body: heading, paragraph and list text,
    table header and body cells, every workbook cell that is not a formula, CSV cells and
    slide subtitles, bullets, columns, table cells and the names in a chart.
    The source check marks every copy of a name, so a workbook lookup that compares cells
    still finds its match (review 2026-12-05). Document titles, sheet names, code blocks,
    styles, formulas and chart references are left alone. A shape the validator would
    refuse is copied unchanged, so the validator still decides on it.
    """
    value = copy.deepcopy(value)
    if type(value) is not dict:
        return value

    def cell(item):
        if type(item) is str:
            # A text starting with "=" is a formula to the workbook writer.
            return item if item.startswith("=") else change(item)
        if (
            type(item) is dict
            and type(item.get("value")) is str
            and not item["value"].startswith("=")
            and not item.get("formula")
        ):
            item["value"] = change(item["value"])
        return item

    def rows(table):
        if type(table) is list:
            for row in table:
                if type(row) is list:
                    row[:] = [cell(item) for item in row]

    if kind in ("docx", "md", "html") and type(value.get("blocks")) is list:
        for block in value["blocks"]:
            if type(block) is not dict:
                continue
            if (
                block.get("type") in ("heading", "paragraph")
                and type(block.get("text")) is str
            ):
                block["text"] = change(block["text"])
            elif block.get("type") == "list" and type(block.get("items")) is list:
                block["items"] = [
                    change(item) if type(item) is str else item
                    for item in block["items"]
                ]
            elif block.get("type") == "table":
                if type(block.get("header")) is list:
                    rows([block["header"]])
                rows(block.get("rows"))
    elif kind == "xlsx" and type(value.get("sheets")) is list:
        for sheet in value["sheets"]:
            if type(sheet) is dict:
                rows(sheet.get("rows"))
    elif kind == "csv":
        if type(value.get("header")) is list:
            rows([value["header"]])
        rows(value.get("rows"))
    elif kind == "pptx" and type(value.get("slides")) is list:
        for slide in value["slides"]:
            if type(slide) is not dict:
                continue
            if type(slide.get("subtitle")) is str:
                slide["subtitle"] = change(slide["subtitle"])
            for key in ("bullets", "heads", "left", "right", "points"):
                if type(slide.get(key)) is list:
                    slide[key] = [
                        change(item) if type(item) is str else item
                        for item in slide[key]
                    ]
            rows(slide.get("table"))
            chart = slide.get("chart")
            if type(chart) is dict and type(chart.get("rows")) is list:
                for row in chart["rows"]:
                    if type(row) is dict and type(row.get("name")) is str:
                        row["name"] = change(row["name"])
    return value


def content_texts(kind, value):
    """Return the content text of a decoded plan, in document order."""
    texts = []

    def keep(text):
        texts.append(text)
        return text

    map_content(kind, value, keep)
    return texts
