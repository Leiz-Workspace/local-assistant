"""The sums an answer writes out, worked out again by the host (ADR-252 §2.9).

The model multiplies in its head and writes the result as a fact: "5 × 50.000 × 1,5 =
3.750.000". Only a sum that is wrong in every way its numbers can be read is reported, so a
sum this file cannot read is never a fault.
"""

import itertools
import re
from fractions import Fraction

NUMBER = r"\d{1,3}(?:[.,\u00a0 ]\d{3})+(?:[.,]\d+)?(?![\d])|\d+(?:[.,]\d+)?"
SCALES = {
    "nghìn": 10**3,
    "ngàn": 10**3,
    "k": 10**3,
    "thousand": 10**3,
    "triệu": 10**6,
    "tr": 10**6,
    "million": 10**6,
    "tỷ": 10**9,
    "tỉ": 10**9,
    "billion": 10**9,
}
OPERATORS = {
    "×": "*",
    "x": "*",
    "X": "*",
    "*": "*",
    "·": "*",
    "⋅": "*",
    "+": "+",
    "-": "-",
    "–": "-",
    "−": "-",
    "÷": "/",
    "/": "/",
    ":": "/",
}
# "7x" holds an unknown, not a unit, and "7²" a power.
# "m²", "m^2" and "m ^{2}": of the unit, not of the number before it.
SQUARE = r"(?:[²³]|\s*\^\{?[23]\}?(?!\d))?"
UNIT = rf"(?![xXyYzZabcnABCN]\b|[⁰¹²³⁴⁵⁶⁷⁸⁹])[^\W\d_]+{SQUARE}(?:/[^\W\d_]+{SQUARE})?"
TOKEN = re.compile(
    rf"\s*(?:(?P<number>{NUMBER})\s*(?P<percent>%)?(?P<unit>(?:\s*{UNIT}){{0,3}})"
    r"|(?P<operator>[×*·⋅+\-–−÷/:]|[xX](?=\s*[\d(]))|(?P<open>\()|(?P<close>\))"
    r"|(?P<power>[⁰¹²³⁴⁵⁶⁷⁸⁹]+|\^(?:\{\d{1,2}\}|\d{1,2})(?!\d)))"
)
RAISED = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789", "^{}")
CODE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
LATEX = (
    # Before the marks of bold text go: "2**3" is a power.
    (re.compile(r"(?<=[\d)])\*\*(?=\d)"), "^"),
    (re.compile(r"\\text\{([^{}]*)\}"), r" \1 "),
    (re.compile(r"\\(?:times|cdot)\b"), "×"),
    (re.compile(r"\\div\b"), "÷"),
    (re.compile(r"\\(?:approx|simeq)\b"), "≈"),
    (re.compile(r"\\[,;! ]"), " "),
    (re.compile(r"\\%"), "%"),
    (re.compile(r"[$`]|\*\*|__"), ""),
    # A dot is a times sign in school books here: "2².3² = 36", "2^2 . 3^2 = 36".
    (re.compile(r"(?<=[⁰¹²³⁴⁵⁶⁷⁸⁹])\s*\.\s*(?=\d)"), " × "),
    (re.compile(r"(?<=[\d})])\s+\.\s+(?=\d)"), " × "),
)
# "2^2.3" is 2² × 3 or 2 to the power of 2,3; "2.3²" is 2 × 3² or the square of 2,3.
UNCLEAR = re.compile(r"\^\{?\d+\}?\.\d|\d\.\d+\s*(?:[⁰¹²³⁴⁵⁶⁷⁸⁹]|\^)")
# "4.1.10" is 4 × 1 × 10 and "4.15" in a line with powers may be 4 × 15.
DOTTED = re.compile(r"(?<![\d.,])\d+(?:\.\d+){2,}(?![\d.])")
DOT_OR_TIMES = re.compile(r"(?<![\d.,])\d+\.(?!\d{3}(?!\d))\d+(?![\d.])")
# A result told in one of these is another number than the sum: 2^32 = 4 GB, (10 cm)³ = 1 lít.
OTHER_UNIT = re.compile(
    r"[\s(~]*[\d.,\u00a0 ]*\d\s*(?:(?P<unit>[kmgt]i?b|kilobytes?|megabytes?|gigabytes?|"
    r"terabytes?|lít|l|ml|liters?|litres?)|(?P<short>[kmgt]))\b",
    re.IGNORECASE,
)
# "12 - 2 = 2M - M" and "10 = 2 a": the side holds an unknown.
# So does one that goes on with a root.
# So do a power below zero and a factorial, of which only the first number is read: 2 × 10⁻³.
UNKNOWN = re.compile(r"\s*(?:[A-Za-z](?![\w²³])|\\[a-z]|[√⁻^!])")
SIDES = re.compile(r"(?<![<>!=≠])(=|≈)(?!=)")
# What follows the result changes its meaning: a remainder, another base, a modulus.
OTHER_KIND = re.compile(
    r"\s*\(?\s*(?:dư|mod\b|remainder|r\s*\d|hệ|base|trong hệ)", re.IGNORECASE
)
SCALINGS = tuple(Fraction(1000) ** power for power in range(-3, 4))
MOST_READINGS = 256
# A power beyond these would hold the whole server up: 7^123456789.
MOST_POWER = 64
MOST_BITS = 2048
_DATE = re.compile(r"\d{1,4}[-/]\d{1,2}(?:[-/]\d{1,4})?")
_MONEY = re.compile(r"(?<=\d)(?:đ|₫|vnđ|vnd)(?!\w)", re.IGNORECASE)
_NAMED = re.compile(r"(?<![\w.-])[\w.-]*[^\W\d][\w.-]*\d[\w.-]*")
_LISTED = re.compile(r"^[\s#>*|-]*\d{1,3}(?:[.)]\s|\s*\|)", re.MULTILINE)
MOST_SUMS = 40


def readings(text):
    """[(value, one unit of its last place)] of a written number, in every way it can be read."""
    plain = re.sub(r"[\u00a0 ]", "", text)
    found = set()
    marks = [c for c in plain if c in ".,"]
    if not marks:
        return [(Fraction(plain), Fraction(1))]
    last = marks[-1]
    whole, tail = plain.rsplit(last, 1)
    if len(set(marks)) == 2 or len(marks) == 1:
        digits = whole.replace(".", "").replace(",", "")
        found.add((Fraction(f"{digits}.{tail}"), Fraction(1, 10 ** len(tail))))
    if len(set(marks)) == 1 and len(tail) == 3:
        found.add((Fraction(plain.replace(last, "")), Fraction(1)))
    return sorted(found)


def tokens(text, start=0):
    """The tokens of ``text`` from ``start`` and where they end."""
    found, position = [], start
    while match := TOKEN.match(text, position):
        found.append(match)
        position = match.end()
    return found, position


def parsed(side, last):
    """The sum at the end (left side) or the start (a later side) of the text, or None.

    A list of ("number", readings, percent, scale, unit), ("operator", sign), ("(",), (")",).
    """
    best = None
    if last:
        # "Doanh thu: 3 × 5": what stands before the colon is a label, not a division.
        # So it is in "9: 9¹ = 9", where the colon stands close to what it follows.
        label, colon, sum_text = side.rpartition(": ")
        if colon and (
            re.search(r"\d\D*[×xX*·⋅+\-–−÷/]|\d[⁰¹²³⁴⁵⁶⁷⁸⁹^]", sum_text)
            or not label[-1:].isspace()
        ):
            side = sum_text
        # The longest run of tokens that reaches the end of the text.
        for match in re.finditer(r"(?<![\w.,])(?:-(?=\d))?[\d(]", side):
            before = side[: match.start()].rstrip()
            if (
                before
                and before[-1] in "^×*·⋅+–−÷/={√"
                or re.search(r"\w\s*-$", before)
            ):
                # The sum began before, with something that cannot be read: "x² - 5 × 3".
                continue
            found, end = tokens(side, match.start())
            if not side[end:].strip():
                best = found
                break
    else:
        best, _ = tokens(side)
    if not best:
        return None
    items = []
    for match in best:
        if match["number"]:
            words = match["unit"].split()
            scale = next((SCALES[w.lower()] for w in words if w.lower() in SCALES), 1)
            unit = " ".join(w.lower() for w in words if w.lower() not in SCALES)
            items.append(
                (
                    "number",
                    readings(match["number"]),
                    bool(match["percent"]),
                    scale,
                    unit,
                )
            )
        elif match["operator"]:
            items.append(("operator", OPERATORS[match["operator"]]))
        elif match["power"]:
            items.append(("power", int(match["power"].translate(RAISED))))
        else:
            items.append(("(",) if match["open"] else (")",))
    if not last:
        # A later side ends where the grammar does: "= 12 (đồng)" or "= 5 - ghi chú".
        while items and items[-1][0] in ("operator", "("):
            items.pop()
    return items


def worked(items, values):
    """The value of the items with ``values`` for its numbers; None when it is no sum."""
    values, position = iter(values), 0

    def peek():
        return items[position] if position < len(items) else (None,)

    def factor():
        nonlocal position
        item = peek()
        position += 1
        if item == ("operator", "-"):
            return -factor()
        if item[0] == "number":
            value = next(values)
        elif item[0] == "(":
            value = total()
            if peek()[0] != ")":
                raise ValueError
            position += 1
        else:
            raise ValueError
        if peek()[0] == "power":
            power = peek()[1]
            size = max(value.numerator.bit_length(), value.denominator.bit_length())
            if power > MOST_POWER or size * power > MOST_BITS:
                raise ValueError
            value **= power
            position += 1
            # "2^3^2" is read from the right, and "20 triệu²" is no power of a count.
            if peek()[0] == "power" or (item[0] == "number" and item[3] != 1):
                raise ValueError
        return value

    def product():
        nonlocal position
        value = factor()
        while peek() in (("operator", "*"), ("operator", "/")):
            sign = peek()[1]
            position += 1
            other = factor()
            value = value * other if sign == "*" else value / other
        return value

    def total():
        nonlocal position
        value = product()
        while peek() in (("operator", "+"), ("operator", "-")):
            sign = peek()[1]
            position += 1
            other = product()
            value = value + other if sign == "+" else value - other
        return value

    try:
        value = total()
    except (ValueError, ZeroDivisionError, StopIteration, RecursionError):
        return None
    return value if position == len(items) else None


def possible(items):
    """[(value, how far off its rounded numbers can put it)] over the readings, or None."""
    choices, scaled = [], False
    for item in items:
        if item[0] != "number":
            continue
        _, found, percent, scale, _ = item
        scaled = scaled or scale != 1
        ways = [(value * scale, unit * scale) for value, unit in found]
        if percent:
            ways += [(value / 100, unit / 100) for value, unit in found]
        choices.append(ways)
    count = 1
    for ways in choices:
        count *= len(ways)
    if not choices or count > MOST_READINGS:
        return None
    results = []
    for chosen in itertools.product(*choices):
        value = worked(items, [number for number, _ in chosen])
        if value is None:
            return None
        slack = Fraction(0)
        for at, (number, unit) in enumerate(chosen):
            if unit < 1 or number % 1:
                moved = [n for n, _ in chosen]
                moved[at] = number + unit / 2
                other = worked(items, moved)
                slack += abs(other - value) if other is not None else 0
        results.append((value, slack))
    return results, scaled


def mixes_units(items):
    """Whether numbers of different units are added: 1 giờ + 30 phút."""
    if not any(item in (("operator", "+"), ("operator", "-")) for item in items):
        return False
    units = {item[4] for item in items if item[0] == "number" and item[4]}
    return len(units) > 1


def last_place(value, unit):
    """One unit of the last digit that is not zero: 10.000 for 5.750.000."""
    whole = value / unit
    while whole and whole % 10 == 0:
        whole, unit = whole / 10, unit * 10
    return unit


def shown(value):
    """A number as a Vietnamese text writes it."""
    rounded = round(value, 2)
    whole, part = divmod(abs(rounded), 1)
    text = f"{int(whole):,}".replace(",", ".")
    if part:
        text += "," + f"{int(part * 100):02d}".rstrip("0")
    return "-" * (rounded < 0) + text


def bare(text, longest):
    """A side of a sum without its label and without the words after its last number."""
    plain = " ".join(text.split())
    if ": " in plain and re.search(r"\d", plain.rpartition(": ")[2]):
        plain = plain.rpartition(": ")[2]
    start = re.search(r"[-(]?\d", plain)
    end = [match.end() for match in re.finditer(rf"(?:{NUMBER})(?:\s*%|\))?", plain)]
    return plain[start.start() if start else 0 : end[-1] if end else None][-longest:]


def agree(left, right, items, about):
    """Whether two sides can be the same number; ``items`` are those of the right side.

    ``about`` is how many hundredths a rounded result may be off: 2^30 ≈ 10^9 is off by 7.
    """
    # "18,6 × 12% = 2,232 tỷ" names the scale once.
    factors = SCALINGS if left[1] or right[1] else (Fraction(1),)
    for (x, off), (y, other) in itertools.product(left[0], right[0]):
        close = off + other
        if len(items) == 1:
            # The result may be rounded to its last digit.
            _, found, _, scale, _ = items[0]
            if scale != 1:
                close += last_place(y, Fraction(scale, 100))
            elif y % 1:
                close += min(unit for _, unit in found)
            else:
                close += bool(x % 1)
        close += about * abs(x) / 100
        if any(abs(x * n - y) <= close * max(1, n) for n in factors):
            return True
    return False


def not_worked_out(answer, known):
    """The distinct figures in ``answer`` that none of the ``known`` texts holds and no right
    sum of the answer gives.

    Codes as NV028, names of files, dates and the numbers of a list are no figures.
    """

    def figures(text):
        plain = str(text or "")
        for pattern in (_MONEY, _DATE, _NAMED, _LISTED):
            plain = pattern.sub(" ", plain)
        return [
            {value for value, _ in readings(match[0])}
            for match in re.finditer(rf"(?<![\w.,])(?:{NUMBER})(?!\w|[.,]\d)", plain)
            # A year is no result.
            if not re.fullmatch(r"(?:19|20)\d\d", match[0])
        ]

    held = set().union(*(found for text in known for found in figures(text)), set())
    wrong_sums(answer, held)
    return {max(found) for found in figures(answer) if not found & held}


def unclear(side, raised):
    """Whether a dot of the side may be a times sign, as school books write it."""
    if any(
        not re.fullmatch(r"\d{1,3}(?:\.\d{3})+", match[0])
        for match in DOTTED.finditer(side)
    ):
        return True
    return raised and bool(UNCLEAR.search(side) or DOT_OR_TIMES.search(side))


def lone_letter(items):
    """The units of one plain letter: metres or an unknown ("2M"). "đ" and "k" are amounts."""
    return {
        item[4]
        for item in items
        if item[0] == "number" and re.fullmatch("[a-jl-z]", item[4])
    }


def wrong_sums(answer, right_results=None):
    """[(the sum as written, the written result, the right one)] of an answer.

    The results that fit go into the set ``right_results``, when there is one.
    """
    text = CODE.sub("\n", str(answer or ""))
    for pattern, new in LATEX:
        text = pattern.sub(new, text)
    found = []
    for line in re.split(r"[\n;|]", text):
        parts = SIDES.split(line)
        for at in range(0, len(parts) - 2, 2):
            left = parsed(parts[at], True) if at == 0 else parsed(parts[at], False)
            right = parsed(parts[at + 2], False)
            if not left or not right or len(found) >= MOST_SUMS:
                continue
            if not any(item[0] in ("operator", "power") for item in left):
                continue
            if mixes_units(left):
                continue
            # "= 1/3 × 3 × 4 × π = 12,57": of a side in the middle all must be read.
            if at and parts[at][tokens(parts[at])[1] :].strip():
                continue
            _, end = tokens(parts[at + 2])
            if OTHER_KIND.match(parts[at + 2], end):
                continue
            if UNKNOWN.match(parts[at + 2], end) or lone_letter(right) - lone_letter(
                left
            ):
                continue
            raised = any(item[0] == "power" for item in (*left, *right))
            if any(unclear(parts[n], raised) for n in (at, at + 2)):
                continue
            told = OTHER_UNIT.match(parts[at + 2])
            # "5 × 2.000 = 10k" is a count; after a power of two it is a size.
            unit = told and (told["unit"] or (raised and told["short"]))
            if unit and not re.search(rf"\d\s*{unit}\b", parts[at], re.IGNORECASE):
                continue
            a, b = possible(left), possible(right)
            if a is None or b is None:
                continue
            about = (10 if raised else 1) * (parts[at + 1] == "≈")
            if agree(a, b, right, about):
                if right_results is not None:
                    right_results |= {value for value, _ in b[0]}
            else:
                found.append(
                    (bare(parts[at], 120), bare(parts[at + 2], 60), shown(a[0][-1][0]))
                )
    return found
