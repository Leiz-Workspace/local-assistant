"""The results of the formulas in a workbook the host wrote or edited (ADR-240, ADR-230 §25).

Excel fills them in when the file is opened, so the chat could only name them. The answer now
says what they come to. This reads the few functions the templates use; a formula with any other
one, or with something Excel reads in its own way, such as a wildcard, has no result here, and
nothing is told of it. Pure functions: no I/O.
"""

import math
import re
import statistics
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, ROUND_UP, Decimal

DAY_ZERO = date(1899, 12, 30)
TOKENS = re.compile(
    r"\s*(?:(?P<string>\"(?:[^\"]|\"\")*\")"
    r"|(?P<cell>(?:(?:'(?:[^']|'')+'|[A-Za-z_]\w*)!)?\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)(?![\w(])"
    r"|(?P<number>\d+(?:\.\d+)?)"
    r"|(?P<name>[A-Z][A-Z.0-9]*)(?=\()"
    r"|(?P<sign><=|>=|<>|[-+*/^&=<>(),%]))"
)
LOOSEST = {"=": 1, "<>": 1, "<": 1, ">": 1, "<=": 1, ">=": 1, "&": 2}
BINDS = LOOSEST | {"+": 3, "-": 3, "*": 4, "/": 4, "^": 5}
# Only numbers are told, so no long text is built; the sheet may be anybody's.
MOST_TEXT = 2000
# How many cells of ranges are read for one workbook.
MOST_READ = 2_000_000
# Text that Excel may take for a number, a date or a truth value, by the user's own settings.
NUMBER_LIKE = re.compile(r"\s*[-+]?[\d.,][\d\s.,:/%-]*|true|false", re.IGNORECASE)


class NoResult(Exception):
    """The formula uses something this reader does not know."""


class SheetError(Exception):
    """What Excel shows as #DIV/0! or #VALUE!."""


def number(value):
    """A cell as a number; an empty one counts as 0."""
    if value is None:
        return 0.0
    if isinstance(value, (bool, int, float)):
        return float(value)
    if NUMBER_LIKE.match(value):
        raise NoResult(value[:20])
    raise SheetError(value)


def text(value):
    """A cell as text."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def compared(sign, left, right):
    """Two cells compared as Excel does: an empty cell is 0 beside a number, "" beside text."""
    if left is None:
        left = "" if isinstance(right, str) else 0.0
    if right is None:
        right = "" if isinstance(left, str) else 0.0
    if isinstance(left, str) != isinstance(right, str):
        # Text is larger than any number.
        left, right = float(isinstance(left, str)), float(isinstance(right, str))
    elif isinstance(left, str):
        if sign not in ("=", "<>"):
            # Excel sorts letters with accents in its own order.
            raise NoResult(sign)
        left, right = left.casefold(), right.casefold()
    return {
        "=": left == right,
        "<>": left != right,
        "<": left < right,
        ">": left > right,
        "<=": left <= right,
        ">=": left >= right,
    }[sign]


def combined(sign, left, right):
    """One operator on two cells, or on each cell of a range."""
    if isinstance(left, list) or isinstance(right, list):
        many = len(left if isinstance(left, list) else right)
        lefts = left if isinstance(left, list) else [left] * many
        rights = right if isinstance(right, list) else [right] * many
        return [combined(sign, a, b) for a, b in zip(lefts, rights, strict=True)]
    if sign in LOOSEST and sign != "&":
        return compared(sign, left, right)
    if sign == "&":
        joined = text(left) + text(right)
        if len(joined) > MOST_TEXT:
            raise NoResult(sign)
        return joined
    left, right = number(left), number(right)
    try:
        if sign == "/":
            return left / right
        return {"+": left + right, "-": left - right, "*": left * right}[sign]
    except KeyError:
        power = left**right
        if isinstance(power, complex):
            raise SheetError("num") from None
        return power
    except ZeroDivisionError:
        raise SheetError("div0") from None


def rounded(value, places, way=ROUND_HALF_UP):
    """Rounding as in Excel: 2,5 becomes 3."""
    step = Decimal(1).scaleb(-int(number(places)))
    # Fifteen digits are what Excel keeps.
    exact = Decimal(f"{number(value):.15g}")
    return float(exact.quantize(step, rounding=way))


def exact(wanted):
    """A text to look for as it is: Excel gives "", "*", "?" and "~" a meaning of their own."""
    if isinstance(wanted, str) and (not wanted or re.search(r"[*?~]", wanted)):
        raise NoResult(wanted[:20])
    return wanted


def meets(value, wanted):
    """Whether a cell meets the condition of COUNTIF and SUMIF."""
    match = (
        re.match(r"(<=|>=|<>|<|>|=)(.*)", wanted) if isinstance(wanted, str) else None
    )
    sign, other = match.groups() if match else ("=", wanted)
    try:
        other = float(other)
    except (TypeError, ValueError):
        other = exact(text(other))
        if NUMBER_LIKE.fullmatch(other):
            raise NoResult(other[:20]) from None
    if (
        isinstance(value, str)
        and isinstance(other, float)
        and NUMBER_LIKE.fullmatch(value)
    ):
        raise NoResult(value[:20])
    if value is None or isinstance(value, str) != isinstance(other, str):
        return sign == "<>"
    return compared(sign, value, other)


def month_later(day, months):
    """EDATE: the same day some months later, or the last one of a shorter month."""
    start = DAY_ZERO + timedelta(days=int(number(day)))
    month = start.month - 1 + int(number(months))
    year, month = start.year + month // 12, month % 12 + 1
    after = date(year + month // 12, month % 12 + 1, 1)
    last = (after - timedelta(days=1)).day
    return float((date(year, month, min(start.day, last)) - DAY_ZERO).days)


def flat(items):
    """The cells of all the arguments in one list."""
    return [v for item in items for v in (item if isinstance(item, list) else [item])]


def figures(items):
    """The numbers among the cells: text and empty cells of a range do not count.

    A truth value counts or not by where it stands, so there is no result with one.
    """
    cells = flat(items)
    if any(isinstance(v, bool) for v in cells):
        raise NoResult("bool")
    return [float(v) for v in cells if isinstance(v, (int, float))]


def payment(rate, months, amount):
    """PMT for a loan paid back in equal parts."""
    rate, months, amount = number(rate), number(months), number(amount)
    if not months:
        raise SheetError("num")
    if not rate:
        return -amount / months
    return -amount * rate / (1 - (1 + rate) ** -months)


def products(ranges):
    """SUMPRODUCT: text and empty cells count as 0."""
    lists = [item if isinstance(item, list) else [item] for item in ranges]
    if any(isinstance(v, bool) for v in flat(lists)):
        raise NoResult("bool")
    rows = zip(*lists, strict=True)
    return float(
        sum(
            math.prod(0.0 if v is None or isinstance(v, str) else float(v) for v in row)
            for row in rows
        )
    )


def average(items):
    """AVERAGE, which has no result without a number."""
    values = figures(items)
    if not values:
        raise SheetError("div0")
    return sum(values) / len(values)


def spread(items):
    """STDEV of a sample."""
    values = figures(items)
    if len(values) < 2:
        raise SheetError("div0")
    return statistics.stdev(values)


def middle(items):
    """MEDIAN, which has no result without a number."""
    values = figures(items)
    if not values:
        raise SheetError("num")
    return float(statistics.median(values))


def place_of(wanted, cells, kind=1.0):
    """MATCH for an exact match; the first cell that is the same, counted from 1."""
    if number(kind):
        raise NoResult("MATCH")
    exact(wanted)
    for place, value in enumerate(cells, 1):
        if value is not None and wanted is not None and compared("=", value, wanted):
            return float(place)
    raise SheetError("na")


def cell_at(cells, place):
    """INDEX of one column or one row."""
    place = int(number(place))
    if not isinstance(cells, list) or not 1 <= place <= len(cells):
        raise SheetError("ref")
    return cells[place - 1]


def all_met(pairs):
    """For each row whether it meets every pair of a range and its condition."""
    ranges, wanted = pairs[::2], pairs[1::2]
    return [
        all(meets(value, one) for value, one in zip(row, wanted, strict=True))
        for row in zip(*ranges, strict=True)
    ]


FUNCTIONS = {
    "SUM": lambda *a: float(sum(figures(a))),
    "MAX": lambda *a: max(figures(a), default=0.0),
    "MIN": lambda *a: min(figures(a), default=0.0),
    "COUNT": lambda *a: float(len(figures(a))),
    "COUNTA": lambda *a: float(sum(v is not None for v in flat(a))),
    "AVERAGE": lambda *a: average(a),
    "MEDIAN": lambda *a: middle(a),
    "STDEV": lambda *a: spread(a),
    "AND": lambda *a: all(bool(v) for v in flat(a) if v is not None),
    "OR": lambda *a: any(bool(v) for v in flat(a) if v is not None),
    "ROUND": rounded,
    "ROUNDUP": lambda value, places: rounded(value, places, ROUND_UP),
    "INT": lambda value: float(math.floor(number(value))),
    "SUMPRODUCT": lambda *a: products(a),
    "COUNTIF": lambda cells, wanted: float(sum(meets(v, wanted) for v in cells)),
    "SUMIF": lambda cells, wanted, sums=None: float(
        sum(
            number(b)
            for a, b in zip(cells, cells if sums is None else sums, strict=True)
            if meets(a, wanted) and not isinstance(b, str)
        )
    ),
    "SUMIFS": lambda sums, *pairs: float(
        sum(
            number(value)
            for value, met in zip(sums, all_met(pairs), strict=True)
            if met and not isinstance(value, str)
        )
    ),
    "COUNTIFS": lambda *pairs: float(sum(all_met(pairs))),
    "MATCH": place_of,
    "INDEX": cell_at,
    "RANK": lambda value, cells: 1.0 + sum(v > number(value) for v in figures([cells])),
    "EDATE": month_later,
    "YEAR": lambda day: float((DAY_ZERO + timedelta(days=int(number(day)))).year),
    "MONTH": lambda day: float((DAY_ZERO + timedelta(days=int(number(day)))).month),
    "WEEKDAY": lambda day: float(
        (DAY_ZERO + timedelta(days=int(number(day)))).isoweekday() % 7 + 1
    ),
    "PMT": payment,
}


def column_number(letters):
    """ "A" is 1, "AA" is 27."""
    total = 0
    for letter in letters:
        total = total * 26 + ord(letter) - 64
    return total


def parsed(formula):
    """The tokens of a formula, or NoResult for what is not read here."""
    found, at = [], 0
    source = formula.removeprefix("=").rstrip()
    while at < len(source):
        match = TOKENS.match(source, at)
        if not match:
            raise NoResult(source[at:])
        found.append((match.lastgroup, match[match.lastgroup]))
        at = match.end()
    return found


class Results:
    """The cells of a workbook plan with the results of their formulas."""

    def __init__(self, plan, today):
        self.sheets = {sheet["name"]: sheet["rows"] for sheet in plan["sheets"]}
        # Without a day a formula that asks for it has no result.
        self.today = float((today - DAY_ZERO).days) if today else None
        self.known = {}
        self.unread = MOST_READ
        # In reading order each row finds the one above it ready.
        for name, rows in self.sheets.items():
            for row in range(1, len(rows) + 1):
                for column in range(1, len(rows[row - 1]) + 1):
                    self.shown(name, row, column)

    def shown(self, sheet, row, column):
        """The value of a cell, or None when it is empty, an error or not known here."""
        try:
            return self.cell(sheet, row, column)
        except (NoResult, SheetError):
            return None

    def cell(self, sheet, row, column):
        """The value of a cell; its error or missing result is raised again each time."""
        place = sheet, row, column
        if place not in self.known:
            self.known[place] = NoResult("circle")
            try:
                self.known[place] = self.read(sheet, row, column)
            except (NoResult, SheetError) as error:
                self.known[place] = error
            except (
                ValueError,
                TypeError,
                OverflowError,
                ArithmeticError,
                RecursionError,
            ):
                self.known[place] = NoResult("value")
        value = self.known[place]
        if isinstance(value, Exception):
            raise value
        return value

    def read(self, sheet, row, column):
        """A typed value, or a formula worked out."""
        rows = self.sheets.get(sheet)
        if rows is None:
            raise NoResult(sheet)
        if row > len(rows) or column > len(rows[row - 1]):
            return None
        item = rows[row - 1][column - 1]
        if not item.get("formula"):
            value = item.get("value")
            if type(value) is str:
                # The file holds a date here, which a formula can add days to.
                if day := re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", value):
                    given = date(int(day[3]), int(day[2]), int(day[1]))
                    return float((given - DAY_ZERO).days)
            return float(value) if type(value) is int else value
        tokens = parsed(item["formula"])
        value = self.expression(tokens, sheet, 0)
        if tokens or isinstance(value, list):
            raise NoResult(item["formula"])
        return 0.0 if value is None else value

    def expression(self, tokens, sheet, least):
        """One expression up to an operator that binds less than ``least``."""
        left = self.operand(tokens, sheet)
        while tokens and tokens[0][0] == "sign" and tokens[0][1] in {*BINDS, "%"}:
            sign = tokens[0][1]
            if sign == "%":
                tokens.pop(0)
                left = number(left) / 100
                continue
            if BINDS[sign] <= least:
                break
            tokens.pop(0)
            left = combined(sign, left, self.expression(tokens, sheet, BINDS[sign]))
        return left

    def operand(self, tokens, sheet):
        """A number, a text, a cell, a range, a call or something in brackets."""
        if not tokens:
            raise NoResult("end")
        kind, word = tokens.pop(0)
        if kind == "number":
            return float(word)
        if kind == "string":
            return word[1:-1].replace('""', '"')
        if kind == "cell":
            return self.reference(word, sheet)
        if kind == "name":
            return self.call(word, tokens, sheet)
        if word == "-":
            return combined("*", -1.0, self.expression(tokens, sheet, 5))
        if word == "+":
            return self.expression(tokens, sheet, 5)
        if word != "(":
            raise NoResult(word)
        value = self.expression(tokens, sheet, 0)
        self.expect(tokens, ")")
        return value

    @staticmethod
    def expect(tokens, sign):
        """Take one sign, which has to be there."""
        if not tokens or tokens.pop(0) != ("sign", sign):
            raise NoResult(sign)

    def reference(self, word, sheet):
        """The value of a cell, or the list of the values of a range."""
        name, _, cells = word.rpartition("!")
        home = name.strip("'").replace("''", "'") if name else sheet
        ends = [
            (int(row), column_number(letters))
            for letters, row in re.findall(r"([A-Z]+)(\d+)", cells.replace("$", ""))
        ]
        if len(ends) == 1:
            return self.cell(home, *ends[0])
        (top, first), (bottom, last) = ends
        self.unread -= (bottom - top + 1) * (last - first + 1)
        if self.unread < 0:
            raise NoResult("size")
        return [
            self.cell(home, row, column)
            for row in range(top, bottom + 1)
            for column in range(first, last + 1)
        ]

    def call(self, name, tokens, sheet):
        """A function; IF, IFERROR and CHOOSE work out only the argument they give back."""
        self.expect(tokens, "(")
        parts, depth, part = [], 0, []
        while tokens:
            token = tokens.pop(0)
            if token == ("sign", ")") and not depth:
                break
            if token == ("sign", ",") and not depth:
                parts.append(part)
                part = []
                continue
            depth += {"(": 1, ")": -1}.get(token[1], 0) if token[0] == "sign" else 0
            part.append(token)
        else:
            raise NoResult(")")
        if part or parts:
            parts.append(part)

        def value(at):
            left = list(parts[at])
            found = self.expression(left, sheet, 0)
            if left:
                raise NoResult(name)
            return found

        if name == "TODAY" and not parts:
            if self.today is None:
                raise NoResult(name)
            return self.today
        if name == "IF" and len(parts) in (2, 3):
            chosen = value(0)
            if isinstance(chosen, str):
                raise SheetError(chosen)
            return value(1) if chosen else value(2) if len(parts) == 3 else False
        if name == "IFERROR" and len(parts) == 2:
            try:
                return value(0)
            except SheetError:
                return value(1)
        if name == "CHOOSE":
            return value(int(number(value(0))))
        if name not in FUNCTIONS:
            raise NoResult(name)
        return FUNCTIONS[name](*(value(at) for at in range(len(parts))))
