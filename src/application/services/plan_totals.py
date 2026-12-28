"""Check the summary rows under a table of a workbook plan (ADR-233 §2.2).

Measured 2026-12-28: six of eight cost sheets with a percentage row showed a wrong amount, each
in its own way: a reserve of the last item only, a total without the reserve, the reserve
counted twice, a total of the days. So the text of a formula is not matched. It is worked out
as "how many times does it take each item", and that shows the mistake.

Not taking every item is no proof: a review the same day found right totals of the costs in a
profit statement, of goods without the shipping, and in another currency. Only a mistake that no
workbook makes on purpose is corrected, under a label that says plainly what is added up.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import copy
import re

from src.application.services.office_plan_contract import (
    OfficePlanError,
    column_letters,
    column_number,
    formula_tokens,
)
from src.application.services.plan_formulas import (
    RATE,
    bare,
    formula_of,
    header_above,
    is_number,
    name_of,
    value_of,
    with_formula,
)

TAX = re.compile(r"\b(?:vat|gtgt|thue|tax)\b")
RESERVE = re.compile(r"\b(?:du phong|phat sinh|contingency)\b")
TOTAL = re.compile(
    r"^(?:tong|tam tinh|total)\b|^cong(?: (?:tien|chi phi|phan|muc|nhom)\b.*)?$"
)
# The words of a label that says nothing but "everything" or "this percentage of everything".
# A label with any other word may mean a part ("Tổng nhân công", "VAT 8% món ăn").
PLAIN_TOTAL = re.compile(
    r"tong(?: cong)?(?: (?:tien|chi phi|kinh phi|du toan|thanh toan|phai tra|cuoi cung|"
    r"can thiet))*|cong|total"
)
PLAIN_ITEMS = re.compile(
    r"tam tinh|tong(?: cong)?(?: (?:tien|chi phi|kinh phi))?"
    r"(?: \d+ (?:khoan|hang muc|mon))?(?: co ban| chinh)?"
)
PLAIN_RATE = re.compile(
    r"(?:tong )?(?:chi phi |quy |tien )?(?:du phong|phat sinh|contingency)(?: chi phi| phi| rui ro| phat sinh|"
    r" khong luong truoc)*|(?:thue )?(?:vat|gtgt|gia tri gia tang)|tax|"
    r"phi (?:phuc vu|dich vu|quan ly)|service charge|chiet khau|giam gia|discount"
)
COUNT = re.compile(r"^(?:tong )?(?:so (?!tien\b|du\b)|sl\b|quantity\b|qty\b)")
PRICE = re.compile(r"^(?:don gia|unit price)\b")
# A balance, a share or a mark is not added up.
NOT_ADDED = re.compile(
    r"\b(?:so du|du (?:no|dau|cuoi)|luy ke|tich luy|cong don|ton|ty le|ty trong|diem|don gia)\b"
)
# A last row like these may be left out of a total or a percentage on purpose.
APART = re.compile(
    r"\b(?:coc|tam ung|da ung|da tra|da thanh toan|da nop|ho tro|tai tro|van chuyen|ship|giao hang|thu|doanh thu|ngan sach|giam|no|"
    r"loi nhuan|gia tri|con lai|truoc|chiu thue|hop dong|tien mang|du phong|phat sinh|thue|"
    r"vat|phi)\b"
)
# Amounts that do not belong in a total of the costs.
OTHER_SIDE = re.compile(
    r"\b(?:doanh thu|thu nhap|ngan sach|coc|tam ung|da ung|da tra|da thanh toan|da nop|ho tro|"
    r"tai tro|giam|chiet khau|no|loi nhuan|con lai)\b|^(?:thu|tong|cong)\b"
)
MONEY = re.compile(r"\b(?:tien|chi phi|kinh phi|gia tri|doanh thu|von)\b")
SHARED = re.compile(
    r"\b(?:du phong|phat sinh|thue|vat|gtgt|giam|chiet khau)\b|(?<!chi )(?<!kinh )\bphi\b"
)
COUNT_SUM = re.compile(r"=\s*SUM\(\s*\$?([A-Z]{1,2})\$?\d+\s*:\s*\$?\1\$?\d+\s*\)\s*")
COLUMN_SUM = re.compile(
    r"=\s*SUM\(\s*\$?([A-Z]{1,2})\$?(\d+)\s*:\s*\$?\1\$?(\d+)\s*\)"
    r"(\s*\*\s*\d+(?:\.\d+)?%?)?\s*"
)
# Columns that hold no amounts.
NO_AMOUNTS = re.compile(r"^(?:ghi chu|luu y|note|don vi(?: tinh)?|dvt)\b")
SHARE_TITLE = re.compile(r"^(?:ty le|ti le|ty trong|ti trong)\b")
WRITTEN_RATE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)%|\*\s*(0?\.\d+)(?![\d%])")
CLOSE = 1e-9


class Unclear(Exception):
    """A formula whose items cannot be counted."""


class Wrong(Exception):
    """A formula that reads its own cell."""


def label_of(cells, column):
    """The first text of a row before ``column``: its folded words and its raw text."""
    for cell in cells[:column]:
        if name_of(cell):
            return " ".join(re.findall(r"\w+", name_of(cell))), value_of(cell)
    return "", ""


def rate_of(label, raw, formula):
    """The one percentage of an added or taken row, as text without the sign, or None.

    The label may hold nothing but its name and the percentage.
    """
    words = " ".join(re.sub(r"\d+", " ", label).split())
    if not PLAIN_RATE.fullmatch(words):
        return None
    rates = {rate.replace(",", ".") for rate in RATE.findall(raw)}
    if not rates:
        rates = {
            whole or f"{float(part) * 100:g}"
            for whole, part in WRITTEN_RATE.findall(formula)
        }
    return rates.pop() if len(rates) == 1 else None


class Counter:
    """How many times a formula takes each item of one column."""

    def __init__(self, rows, header, row, column, known):
        """``known`` holds the shares of the summary rows above: a percentage row is one
        more thing to add up, and a total is what it adds up."""
        self.rows, self.header, self.row = rows, header, row
        self.column, self.known = column, known
        self.first_summary = min((*known, row))
        self.tokens, self.place = [], 0

    def count(self, formula):
        """The shares of the formula as {key: times}; the key None holds a plain number."""
        try:
            self.tokens = [
                token
                for token in formula_tokens(formula.removeprefix("="))
                if token[0] != "space"
            ]
        except OfficePlanError as error:
            raise Unclear from error
        self.place = 0
        shares = self.added()
        if self.place != len(self.tokens):
            raise Unclear
        return shares

    def next_is(self, *wanted):
        """Take the next token when it is one of ``wanted``."""
        if self.place < len(self.tokens) and self.tokens[self.place][1] in wanted:
            self.place += 1
            return self.tokens[self.place - 1][1]
        return None

    def added(self):
        """Terms joined by plus and minus."""
        shares = self.multiplied()
        while sign := self.next_is("+", "-"):
            shares = plus(shares, self.multiplied(), 1 if sign == "+" else -1)
        return shares

    def multiplied(self):
        """Factors joined by times and divide; at most one of them may hold items."""
        shares = self.factor()
        while sign := self.next_is("*", "/"):
            other = self.factor()
            if sign == "*" and set(shares) <= {None}:
                shares, other = other, shares
            if not set(other) <= {None}:
                raise Unclear
            number = other.get(None, 0)
            if sign == "/" and not number:
                raise Unclear
            times = number if sign == "*" else 1 / number
            shares = {key: value * times for key, value in shares.items()}
        return shares

    def factor(self):
        """A number, a cell, a bracket or a SUM, with its percent sign."""
        if self.next_is("-"):
            return {key: -value for key, value in self.factor().items()}
        if self.next_is("+"):
            return self.factor()
        if self.place >= len(self.tokens):
            raise Unclear
        kind, token = self.tokens[self.place]
        self.place += 1
        if kind == "number":
            shares = {None: float(token.rstrip("%")) / (100 if "%" in token else 1)}
        elif kind == "range" and ":" not in token:
            shares = self.cells(token)
        elif token == "(":
            shares = self.added()
            self.close()
        elif token.upper().rstrip("( ") == "SUM":
            if not token.rstrip().endswith("(") and not self.next_is("("):
                raise Unclear
            shares = self.summed()
            while self.next_is(","):
                shares = plus(shares, self.summed())
            self.close()
        else:
            raise Unclear
        while self.next_is("%"):
            shares = {key: value / 100 for key, value in shares.items()}
        return shares

    def close(self):
        """Take the closing bracket."""
        if not self.next_is(")"):
            raise Unclear

    def summed(self):
        """One argument of SUM: a range or a term."""
        if self.place < len(self.tokens):
            kind, token = self.tokens[self.place]
            if kind == "range" and ":" in token:
                self.place += 1
                return self.cells(token)
        return self.added()

    def cells(self, token):
        """The shares of a cell or a range of this sheet."""
        ends = [
            re.fullmatch(r"([A-Z]{1,3})(\d{1,6})", part)
            for part in token.replace("$", "").upper().split(":")
        ]
        if None in ends or (
            self.place >= 2 and self.tokens[self.place - 2][0] == "sheet"
        ):
            raise Unclear
        rows = sorted(int(end[2]) - 1 for end in ends)
        columns = sorted(column_number(end[1]) - 1 for end in ends)
        shares = {}
        for row in range(rows[0], rows[-1] + 1):
            for column in range(columns[0], columns[-1] + 1):
                shares = plus(shares, self.cell(row, column))
        return shares

    def cell(self, row, column):
        """The shares of one cell."""
        cells = self.rows[row] if 0 <= row < len(self.rows) else []
        cell = cells[column] if column < len(cells) else None
        if column == self.column:
            if row == self.row:
                raise Wrong
            if row in self.known:
                return self.known[row]
            if self.header < row < self.first_summary:
                return {row: 1.0}
            raise Unclear
        titles = [name_of(title) for title in self.rows[self.header]]
        title = titles[column] if column < len(titles) else ""
        counts = [name for name in titles if COUNT.search(name)]
        if (title in counts or (counts and PRICE.search(title))) and titles[
            self.column
        ] not in counts:
            if self.header < row < self.first_summary or row == self.row:
                return {("count", row, column): 1.0}
        if is_number(cell) and not self.header < row < self.first_summary:
            return {None: float(value_of(cell))}
        raise Unclear


def plus(shares, other, sign=1):
    """Two sets of shares added up."""
    total = dict(shares)
    for key, value in other.items():
        total[key] = total.get(key, 0) + sign * value
    return total


def is_summary(rows, row, column):
    """True for a total or a percentage under the items, worked out from other rows."""
    cells = rows[row]
    formula = formula_of(cells[column]) if column < len(cells) else None
    if formula is None:
        return False
    label, raw = label_of(cells, column)
    if not TOTAL.search(label) and rate_of(label, raw, formula) is None:
        return False
    # "Tổng vệ sinh" with its own price and quantity is an item.
    read = {int(number) - 1 for number in re.findall(r"[A-Z]\$?(\d+)", formula)}
    return read != {row}


def item_rows(rows, header, first, column):
    """The rows a summary adds up, or nothing when they are no plain list of amounts.

    A row without an amount is the title of a section, and an amount worked out from others of
    its column is a balance, a profit or the sum of a section.
    """
    title = rows[header][column] if column < len(rows[header]) else ""
    if not name_of(title) or NOT_ADDED.search(name_of(title)):
        return []
    own = re.compile(rf"(?<![A-Z]){column_letters(column + 1)}\$?\d")
    places = list(range(header + 1, first))
    while places and not any(value_of(c) or formula_of(c) for c in rows[places[-1]]):
        places.pop()
    for row in places:
        cell = rows[row][column] if column < len(rows[row]) else None
        formula = formula_of(cell)
        if not (is_number(cell) or formula) or own.search(formula or ""):
            return []
    return places if len(places) >= 2 else []


def surely_wrong(shares, items, added, label, times, whole=False, forgot=False):
    """True when the formula shows one of the mistakes no workbook makes on purpose.

    ``times`` is 1 for a total and the percentage for a percentage row; ``whole`` says that a
    total stands for the items and every percentage row together. ``label`` gives the words of
    the last item. Measured 2026-12-28: quantities or prices added up as money, a row taken
    twice, the last item left out, only the last item taken, a percentage row left out.
    ``forgot`` says that a percentage row over plain amounts may lack its percentage.
    ``added`` holds the sign each percentage row has in the total.
    """
    if any(type(key) is tuple for key in shares):
        return all(abs(value) <= 1 for value in shares.values())
    if None in shares and abs(shares[None]) > CLOSE:
        return False
    if times == 1 and any(
        abs(shares.get(row, 0) - 2) < CLOSE or (sign < 0 < shares.get(row, 0))
        for row, sign in added.items()
    ):
        # A percentage row taken twice, or a discount added instead of taken off.
        return True
    taken = [item for item in items if abs(shares.get(item, 0)) > CLOSE]
    if forgot and taken == items and all(abs(shares[i] - 1) < CLOSE for i in items):
        # "Tổng dự phòng (10%)" that is the whole sum: the percentage was forgotten.
        return True
    if not taken or any(abs(shares[item] - times) > 1e-6 for item in taken):
        # Another factor, such as an exchange rate, or a difference.
        return False
    if any(abs(shares.get(row, 0)) > times + 1e-6 for row in added):
        return True
    if taken == items:
        return whole and any(row not in shares for row in added)
    if APART.search(label):
        return False
    if taken == items[:-1] and len(taken) >= 2:
        return True
    return times != 1 and taken == items[-1:]


def takes_share(rows, header, items, column):
    """True when the items are percentages already, so that their sum is one too."""
    texts = [name_of(rows[header][column])]
    texts += [label_of(rows[row], column)[0] for row in items]
    return any(map(SHARED.search, texts)) or any(
        re.search(r"%|\*\s*0?\.\d", formula_of(rows[row][column]) or "")
        for row in items
    )


def read_elsewhere(rows, row, left_out, letters, rates_only):
    """True when another formula adds or takes off itself what the total in ``row`` leaves out.

    A total that leaves out only percentage rows may also be read by "=B5*90%", or stand
    beside "=SUM(B2:B3)-B4".
    """
    for cells in rows[row:]:
        for formula in filter(None, map(formula_of, cells)):
            read = {
                int(number) - 1
                for number in re.findall(rf"(?<![A-Z]){letters}\$?(\d+)", formula)
            }
            rest = any(place in read for place in left_out)
            if (row in read or rest) if rates_only else (row in read and rest):
                return True
    return False


def right_summaries(rows, header, first, column):
    """The formulas of the summary rows from ``first`` on that have to change, as {row: text}."""
    items = item_rows(rows, header, first, column)
    if not items:
        return {}
    letters = column_letters(column + 1)
    everything = f"SUM({letters}{items[0] + 1}:{letters}{items[-1] + 1})"
    last, _raw = label_of(rows[items[-1]], column)
    priced = any(COUNT.search(name_of(title)) for title in rows[header])
    known, changes, added, terms = {}, {}, {}, everything
    for row in range(first, len(rows)):
        if not is_summary(rows, row, column):
            break
        formula = formula_of(rows[row][column])
        label, raw = label_of(rows[row], column)
        rate = rate_of(label, raw, formula)
        if rate and SHARED.search(name_of(rows[header][column])):
            # The sum of a column of taxes is no percentage of it.
            break
        reads_itself = False
        try:
            shares = Counter(rows, header, row, column, known).count(formula)
        except Unclear:
            break
        except Wrong:
            reads_itself, shares = True, {}
        if rate is not None:
            part = float(rate) / 100
            sign = -1 if any(value < 0 for value in shares.values()) else 1
            wrong = reads_itself or surely_wrong(
                {key: sign * value for key, value in shares.items()},
                items,
                added,
                last if priced or not RESERVE.search(label) else "",
                part,
                forgot=not takes_share(rows, header, items, column),
            )
            only_last = [key for key in shares if key in items] == items[-1:]
            if only_last and not priced and not RESERVE.search(label):
                # "Thuế 1,5%" under "Doanh thu" and "Giá vốn" has a base of its own.
                wrong = False
            if wrong:
                whole = f"({terms})" if TAX.search(label) and added else everything
                changes[row] = f"={whole}*{rate}%"
                sign = 1
            elif not all(
                abs(shares.get(item, 0) - sign * part) < 1e-6 for item in items
            ):
                break
            takes = re.search(r"\b(?:chiet khau|giam gia|discount)\b", label)
            added[row] = -1 if takes and sign > 0 else 1
            known[row] = {row: 1.0}
            terms += f"{'-' if added[row] < 0 else '+'}{letters}{row + 1}"
            continue
        whole = PLAIN_TOTAL.fullmatch(label) is not None
        plain = whole or (PLAIN_ITEMS.fullmatch(label) and not added)
        wrong = reads_itself or surely_wrong(shares, items, added, last, 1, whole)
        left_out = [place for place in (*items, *added) if place not in shares]
        rates_only = bool(left_out) and all(
            abs(shares.get(place, 0) - (place in items)) < 1e-6
            for place in (*items, *added)
        )
        if (
            wrong
            and not reads_itself
            and read_elsewhere(rows, row, left_out, letters, rates_only)
        ):
            break
        if plain and wrong:
            changes[row] = f"={terms}"
            shares = dict.fromkeys(items, 1.0) | added
        elif COUNT_SUM.fullmatch(formula):
            if not any(type(key) is tuple for key in shares):
                if any(abs(shares.get(item, 0) - 1) > 1e-6 for item in items):
                    break
                known[row] = shares
                continue
            # "Tổng trước dự phòng" adds up quantities: the same rows of its own column.
            named = label.removeprefix("tong ")
            titles = [bare(name_of(title)) for title in rows[header]]
            meant = titles.index(named) if titles.count(named) == 1 else column
            if meant == column and not MONEY.search(label):
                # "Tổng giờ làm" under the money is a number of hours.
                break
            changes[row] = re.sub(
                r"[A-Z]+(?=\$?\d)", column_letters(meant + 1), formula
            )
            if meant != column:
                break
            rows_read = {key[1] for key in shares}
            shares = {item: 1.0 for item in items if item in rows_read}
        elif reads_itself or any(abs(shares.get(item, 0) - 1) > 1e-6 for item in items):
            break
        known[row] = shares
    return changes


def with_own_column(rows):
    """Let a sum of a column of names or of shares add up its own column of money.

    Measured 2026-12-28: "=SUM(B2:B8)*0.08" added up the names of the items, which is always
    zero, and "Tổng chi phí cơ bản" added up the empty column "Tỷ lệ (%)". Live the same day
    the reserve added up column D of a table that ends at column C.
    """
    for row, cells in enumerate(rows):
        for column, cell in enumerate(cells):
            match = COLUMN_SUM.fullmatch(formula_of(cell) or "")
            header = header_above(rows, row) if match and column else None
            if header is None:
                continue
            other = column_number(match[1]) - 1
            first, last = sorted((int(match[2]) - 1, int(match[3]) - 1))
            titles = [name_of(title) for title in rows[header]]
            if other == column or not header < first < last < row:
                continue
            if column >= len(titles) or not MONEY.search(titles[column]):
                continue
            beside = titles[other] if other < len(titles) else ""
            read, own = (
                [r[place] if place < len(r) else None for r in rows[first : last + 1]]
                for place in (other, column)
            )
            letters = column_letters(column + 1)
            if any(
                (name_of(value) and not is_number(value) and not formula_of(value))
                or re.search(rf"(?<![A-Z]){letters}\$?\d|SUM", formula_of(value) or "")
                for value in own
            ):
                # A total among them would be added up twice.
                continue
            outside = (not beside or NO_AMOUNTS.search(beside)) and not any(
                name_of(value) or is_number(value) or formula_of(value)
                for value in read
            )
            names = all(
                name_of(value) and not re.search(r"^\W*\d", str(value_of(value)))
                for value in read
            )
            label, raw = label_of(cells, column)
            rate = rate_of(label, raw, formula_of(cell))
            if not (
                PLAIN_TOTAL.fullmatch(label) or PLAIN_ITEMS.fullmatch(label) or rate
            ) or (match[4] and not rate):
                # "Đã thu" or "Tổng số học sinh": a visible zero is better than a guess.
                continue
            if any(
                OTHER_SIDE.search(label_of(line, column)[0])
                for line in rows[first : last + 1]
            ):
                continue
            shares = SHARE_TITLE.search(beside) and not match[4]
            if (names and not any(map(formula_of, read))) or shares or outside:
                formula = re.sub(r"[A-Z]+(?=\$?\d)", letters, formula_of(cell))
                cells[column] = with_formula(cell, formula)


def with_right_totals(decoded):
    """The decoded workbook plan with the sure mistakes of its summary rows corrected."""
    if type(decoded) is not dict or type(decoded.get("sheets")) is not list:
        return decoded
    mended = copy.deepcopy(decoded)
    for sheet in mended["sheets"]:
        rows = sheet.get("rows") if type(sheet) is dict else None
        if type(rows) is not list or not all(type(row) is list for row in rows):
            continue
        with_own_column(rows)
        for column in range(1, max(map(len, rows), default=0)):
            row = 1
            while row < len(rows):
                if not is_summary(rows, row, column):
                    row += 1
                    continue
                header = header_above(rows, row)
                if header is not None:
                    changes = right_summaries(rows, header, row, column)
                    for place, formula in changes.items():
                        cell = rows[place][column]
                        rows[place][column] = with_formula(cell, formula)
                while row < len(rows) and is_summary(rows, row, column):
                    row += 1
                # Only the first block of a table: what follows it may add up blocks.
                while row < len(rows) and header_above(rows, row) == header:
                    row += 1
    return mended
