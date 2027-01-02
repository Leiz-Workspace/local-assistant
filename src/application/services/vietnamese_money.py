"""Read amounts of money in Vietnamese text and write them in figures and words (ADR-232)."""

import re

DIGITS = ("không", "một", "hai", "ba", "bốn", "năm", "sáu", "bảy", "tám", "chín")
SCALES = ("", "nghìn", "triệu", "tỷ")
UNITS = {
    "nghìn": 10**3,
    "ngàn": 10**3,
    "k": 10**3,
    "triệu": 10**6,
    "trieu": 10**6,
    "tr": 10**6,
    "tỷ": 10**9,
    "tỉ": 10**9,
    "ty": 10**9,
}
AMOUNT = re.compile(
    r"(?<![\w.,/])(?>(\d+(?:[.,]\d+)*))\s*"
    r"(?:(nghìn|ngàn|k|triệu|trieu|tr|tỷ|tỉ|ty)(?:\s*(\d{1,3}(?![\d.,/]\d)|rưỡi|ruoi))?)?"
    r"\s*(đồng|đ|vnđ|vnd|dong)?(?!\w|/\s*\d)",
    re.IGNORECASE,
)
# What a number after an amount counts: "350 nghìn 24 ngày" is no 350.240. Without marks
# "nam" and "lan" are names, and "ngay" is at once.
COUNTED_AFTER = re.compile(
    r"\s*(?:ngày|giờ|gio|tháng|thang|tuần|năm|buổi|buoi|người|nguoi|lần)(?!\w)",
    re.IGNORECASE,
)
LIMIT = 10**15
UNIT_LIST = re.compile(
    r"(?P<before>[^\W\d]+\s+)?(?<![\w.,/])(?P<list>\d{1,3}(?:[.,]\d{1,2})?"
    r"(?:(?:\s*[,;]\s+|\s+(?:và|va)\s+|\s*,\s+(?:và|va)\s+)\d{1,3}(?:[.,]\d{1,2})?)+)"
    r"\s*(?P<unit>nghìn|ngàn|triệu|trieu|tr|tỷ|tỉ|ty)(?!\w)",
    re.IGNORECASE,
)
# "phòng 1, 2, 3 triệu" counts rooms, not money.
NUMBERED = {
    "phòng",
    "tháng",
    "ngày",
    "số",
    "lớp",
    "quý",
    "năm",
    "tổ",
    "ốt",
    "kỳ",
    "căn",
}


def with_units(text):
    """Every figure of a list with the unit said once: "10, 12 và 15 triệu"."""

    def spelled(match):
        before, figures = (
            match["before"] or "",
            re.findall(r"\d+(?:[.,]\d+)?", match["list"]),
        )
        word = before.strip().lower()
        if word in NUMBERED or len(figures) < 3 and word != "lượt":
            return match[0]
        listed = re.sub(r"\d+(?:[.,]\d+)?", rf"\g<0> {match['unit']}", match["list"])
        return before + listed

    return UNIT_LIST.sub(spelled, text)


def plain_number(text):
    """An integer whose separators all stand before three digits, else None."""
    if re.fullmatch(r"\d+|\d{1,3}(?:[.,]\d{3})+", text):
        return int(re.sub(r"[.,]", "", text))
    return None


def amounts(text):
    """Every amount a text states: "15.000.000", "15 triệu", "1,5 tỷ" and "2 triệu 500"."""
    found = set()
    for match in AMOUNT.finditer(text):
        figure, unit, tail = match[1], (match[2] or "").lower(), match[3]
        priced = unit or match[4] or re.search(r"[.,]", figure)
        if text[match.end() :].lstrip().startswith("/") and not priced:
            # "40 triệu/tháng" and "65.000/kg" are prices, "1234/QĐ-UBND" is a number.
            continue
        if not unit:
            value = plain_number(figure)
            # A small bare figure is a count ("2 tháng"), not money.
            named = match[0].rstrip()[-1:].isalpha()
            if value is not None and (value >= 1000 or named):
                found.add(value)
            continue
        scale = UNITS[unit]
        whole, _, part = figure.replace(",", ".").partition(".")
        if "." in part:
            continue
        value = int(whole) * scale
        if part:
            value += int(part) * scale // 10 ** len(part)
        if (
            tail
            and len(tail) < 3
            and (
                COUNTED_AFTER.match(text, match.end(3))
                or (len(tail) == 2 and scale == 1000)
            )
        ):
            # Nobody says "350 nghìn 24" for an amount.
            tail = None
        if tail and tail.isdigit() and scale > 1:
            # "2 triệu 500" and "2 triệu 5" are both said for 2,500,000; a shorter tail may
            # also start the next phrase ("15 triệu 3 tháng"), so the bare amount stays too.
            if len(tail) < 3:
                found.add(value)
            value += int(tail) * scale // 10 ** len(tail)
        elif tail:
            value += scale // 2
        found.add(value)
    return {value for value in found if 0 < value < LIMIT}


def three_digits(number, full):
    """Read a group of up to three digits; ``full`` says the leading zero hundred."""
    hundreds, rest = divmod(number, 100)
    tens, ones = divmod(rest, 10)
    words = []
    if hundreds or full:
        words += [DIGITS[hundreds], "trăm"]
    if tens == 0 and ones and words:
        words.append("lẻ")
    elif tens == 1:
        words.append("mười")
    elif tens > 1:
        words += [DIGITS[tens], "mươi"]
    if ones:
        if ones == 1 and tens > 1:
            words.append("mốt")
        elif ones == 5 and tens:
            words.append("lăm")
        else:
            words.append(DIGITS[ones])
    return words


def in_words(number):
    """The Vietnamese reading of a whole number, without a capital."""
    if number == 0:
        return DIGITS[0]
    if number >= 10**12:
        high, low = divmod(number, 10**9)
        tail = f" {in_words(low)}" if low else ""
        return f"{in_words(high)} tỷ{tail}"
    groups, words = [], []
    while number:
        number, group = divmod(number, 1000)
        groups.append(group)
    for index in range(len(groups) - 1, -1, -1):
        if groups[index]:
            words += three_digits(groups[index], bool(words))
            if SCALES[index]:
                words.append(SCALES[index])
    return " ".join(words)


def money_text(number):
    """An amount as contracts write it: figures, then the same amount in words."""
    figures = f"{number:,}".replace(",", ".")
    words = in_words(number)
    return f"{figures} đồng (bằng chữ: {words[0].upper()}{words[1:]} đồng)"
