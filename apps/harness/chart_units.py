"""Remove a unit the model invented from the titles and axis labels of a chart program.

The chart rule already forbids it, yet "Doanh thu (VNĐ)" still appeared over a column without a
unit. Only a closed list of units in brackets is looked at, and one stays when the user or the
data mentions it, or when the program itself rescales the values.
"""

import io
import re
import unicodedata

CURRENCY = frozenset({"vnd", "dong", "d", "₫"})
SCALES = frozenset("nghin ngan trieu ty ti k thousand million billion mil bil".split())
UNITS = (
    CURRENCY
    | SCALES
    | frozenset(
        "usd $ eur € kg g tan ta lit km m cai chiec san pham don vi tien te".split()
    )
)
TITLED = re.compile(
    r"(\b(?:set_)?(?:[xy]label|title|suptitle)\(\s*(?:label\s*=\s*)?[rfu]{0,2})"
    r"(\"[^\"\n]*\"|'[^'\n]*')"
)
BRACKETED = re.compile(r"\s*\(([^()\n]{1,24})\)")
RESCALES = re.compile(r"(?:/=?\s*\(?\s*(?:1e\d|10\s*\*\*|1_?000)|\*=?\s*1e-\d)")
SHEET_CELLS = 20_000


def folded(text):
    """Lower-case letters without Vietnamese marks."""
    text = unicodedata.normalize("NFD", str(text).casefold().replace("đ", "d"))
    return "".join(char for char in text if unicodedata.category(char) != "Mn")


def words(text):
    """The words and currency signs of a text."""
    return re.findall(r"[^\W\d_]+|[$€₫]", folded(text))


def input_text(name, content):
    """The text of a data file, or None for a kind that is not read here."""
    suffix = name.rsplit(".", 1)[-1].lower()
    if suffix in ("csv", "tsv", "txt", "json", "md"):
        return content.decode("utf-8", "replace")
    if suffix != "xlsx":
        return None
    import openpyxl

    book = openpyxl.load_workbook(io.BytesIO(content), read_only=True)
    try:
        found, left = [], SHEET_CELLS
        for sheet in book.worksheets:
            found.append(sheet.title)
            for row in sheet.iter_rows():
                for cell in row:
                    left -= 1
                    if cell.value is None:
                        continue
                    if isinstance(cell.value, str):
                        found.append(cell.value)
                    found.append(getattr(cell, "number_format", "") or "")
                if left <= 0:
                    # A sheet too long to read whole cannot show that a unit is absent.
                    return None
        return "\n".join(found)
    finally:
        book.close()


def without_invented_units(code, inputs, user_texts):
    """The program with invented units taken out of its titles, or ``code`` unchanged."""
    if "matplotlib" not in code or not TITLED.search(code):
        return code
    try:
        texts = [input_text(name, content) for name, content in inputs]
    except Exception:
        return code
    if None in texts:
        return code
    known = set(words("\n".join([*texts, *(str(text) for text in user_texts)])))
    if known & CURRENCY:
        known |= CURRENCY
    rescaled = bool(RESCALES.search(code))

    def bracket(match):
        unit = words(match[1])
        if not unit or not set(unit) <= UNITS or re.search(r"[\d{}%/]", match[1]):
            return match[0]
        if set(unit) <= known or (rescaled and set(unit) & SCALES):
            return match[0]
        return ""

    return TITLED.sub(lambda match: match[1] + BRACKETED.sub(bracket, match[2]), code)
