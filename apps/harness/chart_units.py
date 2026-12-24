"""Remove a unit the model invented from a chart program and from the answer about the data.

The chart rule already forbids it, yet "Doanh thu (VNĐ)" still appeared over a column without a
unit. Only a closed list of units in brackets is looked at, and one stays when the user or the
data mentions it, or when the program itself rescales the values. The answer said "120 triệu"
under a chart of a plain 120, so on such a turn the amounts lose the same units (§22).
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


# Units whose folded form is also another word: "động" and "dòng" are not "đồng".
MARKED = {
    "dong": {"đồng"},
    "d": {"đ"},
    "trieu": {"triệu"},
    "nghin": {"nghìn"},
    "ngan": {"ngàn"},
    "ty": {"tỷ", "tỉ"},
    "ti": {"tỷ", "tỉ"},
    "tien": {"tiền"},
    "te": {"tệ"},
}


def stated_words(inputs, texts, user_texts):
    """The words of the data, the file names and the user's own messages.

    A word typed with marks counts as a unit only with the unit's own marks.
    """
    names = [name for name, _ in inputs]
    text = "\n".join([*names, *texts, *(str(text) for text in user_texts)])
    typed = re.findall(
        r"[^\W\d_]+|[$€₫]", unicodedata.normalize("NFC", text).casefold()
    )
    return {
        folded(word)
        for word in set(typed)
        if word.isascii() or word in MARKED.get(folded(word), {word})
    }


MONEY = r"(?:(?:triệu|nghìn|ngàn|tỷ|tỉ)(?:\s+(?:đồng|vnđ|vnd))?|đồng|vnđ|vnd|₫)"
# "đồng thời", "triệu chứng" and "tỷ lệ" are other words: a scale word alone may not start one
# of them, and "đồng" alone needs a mark or a joining word after it.
JOINED = (
    r"(?=\s*(?:$|[.,;:!?)\]*|/–—\n]|-\s|\(|(?:và|ở|trong|so|hoặc|đến|với|vào|cho|lên|xuống|là|"
    r"thì|của|sang|tới|giữa|mỗi|một)\b))"
)
OTHER_WORDS = r"chứng|tập|hồi|phú|lệ|số|trọng|giá|mỉ|lẻ|trùng"
SPOKEN_MONEY = (
    r"(?:(?:triệu|nghìn|ngàn|tỷ|tỉ)\s+(?:đồng|vnđ|vnd)(?!\w)"
    rf"|(?:triệu|nghìn|ngàn|tỷ|tỉ)(?!\w)(?!\s+(?:{OTHER_WORDS})\b)"
    rf"|(?:vnđ|vnd)(?!\w)|₫|đồng{JOINED})"
)
ANSWER_UNITS = (
    (
        re.compile(
            rf"(?<![\w/])(\d+(?:[.,]\d+)*(?:\*\*)?)\s*(?:\({MONEY}\)|{SPOKEN_MONEY})",
            re.IGNORECASE | re.MULTILINE,
        ),
        r"\1",
    ),
    (
        re.compile(
            r"\s*\((?:đơn vị(?: tính)?\s*:?\s*|(?:được )?tính (?:theo|bằng)\s+(?:đơn vị\s+)?)?"
            rf"{MONEY}\)",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        re.compile(
            rf",?\s*(?:được\s+)?tính\s+(?:theo|bằng)\s+(?:đơn vị\s+)?{SPOKEN_MONEY}",
            re.IGNORECASE | re.MULTILINE,
        ),
        "",
    ),
)
CODE_SPANS = re.compile(r"(```.*?(?:```|\Z)|`[^`\n]*`)", re.DOTALL)


def states_no_money(code, inputs, user_texts):
    """Whether the data and the user's words hold no money unit and no scale word at all."""
    if not inputs or RESCALES.search(code):
        return False
    try:
        texts = [input_text(name, content) for name, content in inputs]
    except Exception:
        return False
    if None in texts:
        return False
    known = stated_words(inputs, texts, user_texts)
    return not known & (CURRENCY | SCALES | {"usd", "$", "eur", "€", "tien", "te"})


def without_answer_units(answer):
    """The answer with money units taken off its amounts; code is left as written."""
    parts = CODE_SPANS.split(answer)
    for index in range(0, len(parts), 2):
        for pattern, kept in ANSWER_UNITS:
            parts[index] = pattern.sub(kept, parts[index])
    return "".join(parts)


def without_invented_units(code, inputs, user_texts):
    """The program with invented units taken out of its titles, or ``code`` unchanged.

    ``inputs`` are all data files of the turn; without any, nothing shows a unit is invented.
    """
    if not inputs or "matplotlib" not in code or not TITLED.search(code):
        return code
    try:
        texts = [input_text(name, content) for name, content in inputs]
    except Exception:
        return code
    if None in texts:
        return code
    known = stated_words(inputs, texts, user_texts)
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
