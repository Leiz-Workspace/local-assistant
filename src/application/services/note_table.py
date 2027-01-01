"""Count, add and compare the entries of a list that was read from the user's files.

CORE says what to work out, in a closed form; the figures come from here. A figure that the cells
do not settle is not given, and the line says why: a wrong one is worse than none. Pure
functions: no I/O, no logging.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, localcontext

from src.application.services.file_claim_guard import DASHES, fold
from src.application.services.page_text import number_ranges
from src.application.services.table_sums import bare, values_of
from src.application.services.whole_notes import (
    CHAPTER,
    NO,
    YES,
    fields,
    is_code,
    one_line,
    plain,
    size,
    text_field,
)

MAX_CONDITIONS, MAX_VALUES, MAX_FIGURES = 4, 8, 3
VALUE_CHARS, READ_CHARS = 60, 200
# What the question shows of the list.
MAX_KNOWN, KNOWN_CHARS, SAMPLES = 12, 40, 3
# What a line for the user names at most.
MAX_NAMED, MAX_GROUPS, NAMED_CHARS, MAX_FILES = 6, 20, 60, 3
# The table under the answer comes back with every later message of the chat.
TABLE_ROWS, TABLE_BYTES = 50, 8 * 1024
IS = {
    "has": "là",
    "has_not": "khác",
    "before": "trước",
    "on_or_before": "đến",
    "after": "sau",
    "on_or_after": "từ",
    "less_than": "dưới",
    "at_most": "không quá",
    "more_than": "trên",
    "at_least": "ít nhất",
    "empty": "",
}
DATE_TESTS = ("before", "on_or_before", "after", "on_or_after")
NUMBER_TESTS = ("less_than", "at_most", "more_than", "at_least")
TESTS = {
    "text": ("has", "has_not", "empty"),
    "date": ("has", *DATE_TESTS, "empty"),
    "number": ("has", *NUMBER_TESTS, "empty"),
    "yes_no": ("has",),
}
FIGURES = ("sum", "average", "smallest", "largest")
NONE = "none"
QUESTION = (
    "The host made the list described below from the user's files and now computes over it. "
    "Choose what answers the user's message. Do not compute anything yourself. Vietnamese may be "
    "typed without accents.\n"
    "read_as: first write the message again in one short sentence in its own language. "
    "Vietnamese typed without accents gets the right ones: choose the words that make sense "
    "together and with the columns (gia re is giá rẻ). Answer the rest from read_as.\n"
    "conditions: what an entry must meet to count, each on one column; an entry must meet all of "
    "them. The part, field, place or person they belong to is one too (của mảng X, của ông Y). "
    "Empty when all entries count, also when they are only compared.\n"
    "is: has, has_not: the cell is, or is not, one of the values or holds it as whole words; "
    "where one word stands in all that are meant, give that word alone, since not every value is "
    "shown here; of a yes_no column có or không. before, on_or_before, after, on_or_after: for a "
    'date, against one value written dd/mm/yyyy or "today"; what is overdue has its date before '
    "today, a month or a week takes two conditions, on_or_after its first day and on_or_before "
    "its last, and after June is on_or_after the first day of July. less_than, at_most (không "
    "quá, trong vòng), more_than, at_least: for a number, against one value written in digits "
    "alone, without separators and in the unit of the column (2 tuần is 14 where it counts "
    "ngày). empty: the text did not give this fact.\n"
    "by: the column whose values are to be told apart, when the message wants the figures for "
    "each of them (theo từng loại, mỗi người bao nhiêu); otherwise none.\n"
    "figures: what to work out of the entries that count. count: only when the message asks how "
    "many there are. The sum or average of a number column. The smallest or largest of a number "
    "or date column: also for which is the earliest, latest, cheapest, fastest or longest; that "
    "is no condition. Empty when the message only wants to see the entries.\n"
    "show_all: có when the message wants a list, a table, a file or a comparison of the entries "
    "(liệt kê, lập bảng, so sánh), also when it asks for a figure besides; không when it only "
    "asks for figures or for the one that is something."
)
DAY = re.compile(
    r"(?<![\d/.-])(?P<day>[0-3]?\d) ?(?:[/.-]|thang) ?(?P<month>1[0-2]|0?[1-9])"
    r"(?: ?[/.-] ?|,? ?nam )(?P<year>\d{4}|\d{2})(?![\d/-])(?!\.\d)"
)
ISO_DAY = re.compile(r"(?<![\d-])(?P<year>\d{4})-(?P<month>\d\d)-(?P<day>\d\d)(?!\d)")
DONG = frozenset({"đ", "₫", "vnđ", "vnd", "đồng"})
# Money in đồng has no decimals, so "50.000" in such a column is fifty thousand.
MONEY_NAME = re.compile(r"\b(?:tien|gia|dong|vnd|phi|doanh thu)\b")
# Money told in tỷ or triệu has them: "36,125". A "công ty" is no such unit.
LARGE_UNIT = re.compile(r"\b(?:(?<!cong )ty|trieu)\b")
GROUPED = re.compile(r"[-+]?[1-9]\d{0,2}(?:\.\d{3})+|[-+]?[1-9]\d{0,2}(?:,\d{3})+")
# "Trong vòng 05 (năm) ngày làm việc kể từ ...": a length of time, whatever stands around it.
# With its accents: "5 nam" are five men.
LENGTH = re.compile(
    r"\D*?(?P<number>\d[\d.,]*)(?: ?\([^\d()]*\))? ?"
    r"(?P<unit>ngày làm việc|giờ|ngày|tuần|tháng|năm"
    r"|working days?|hours?|days?|weeks?|months?|years?)\b\D*"
)
# What a word for a time counts: (the unit it is told in, how many of that).
LENGTHS = {
    "ngày làm việc": ("ngày làm việc", 1),
    "working day": ("ngày làm việc", 1),
    "giờ": ("giờ", 1),
    "hour": ("giờ", 1),
    "ngày": ("ngày", 1),
    "day": ("ngày", 1),
    "tuần": ("ngày", 7),
    "week": ("ngày", 7),
    "tháng": ("tháng", 1),
    "month": ("tháng", 1),
    "năm": ("tháng", 12),
    "year": ("tháng", 12),
}
TIMES = frozenset(unit for unit, _ in LENGTHS.values())
MARKS = re.compile(r"[\\*_`~$]")
# The five tones of Vietnamese, apart from the letters they stand on.
TONES = dict.fromkeys(map(ord, "\u0300\u0301\u0303\u0309\u0323"))
OTHER_UNIT = "có dòng ghi khác đơn vị"
TWO_WAYS = "số trong tệp đọc được hai cách"


@dataclass(frozen=True)
class Entry:
    """One entry of a list: the file and the unit it starts in, and its cells."""

    file: int
    at: int
    cells: tuple[str, ...]
    # The places of the cells that the text does not bear out.
    unsure: frozenset[int] = frozenset()
    # The chapter of every other place that gives the same code, "" for one without.
    elsewhere: tuple[str, ...] = ()

    def told(self, place):
        """What it says in a column: in the last one, the chapter, all that it stands in."""
        more = self.elsewhere if place == len(self.cells) - 1 else ()
        return [cell for cell in (self.cells[place], *more) if cell]


@dataclass(frozen=True)
class Result:
    """What the host worked out: the entries that count and the lines that say so."""

    chosen: tuple[Entry, ...]
    # Whole sentences: for the user what the message asks for, for the model the count as well.
    lines: tuple[str, ...]
    known: tuple[str, ...] = ()
    # Whether the entries go under the answer: they are asked for, or a count or sum is of them.
    table: bool = False
    # What stands above them when no line tells the count.
    caption: str = ""
    # The places of the columns that say why an entry counts, or in which group.
    used: frozenset[int] = frozenset()
    # How many entries were not counted: for want of a fact, and for one the text does not have.
    left_out: int = 0
    unsure: int = 0


def spelled(text):
    """A text whose accents count, but not its case or on which vowel a tone stands.

    "Hoà" and "Hòa" are one name, "Hùng" and "Hưng" are two.
    """

    def tone_last(word):
        """A word with its tones behind its letters."""
        signs = unicodedata.normalize("NFD", word[0])
        return signs.translate(TONES) + "".join(c for c in signs if ord(c) in TONES)

    text = unicodedata.normalize("NFC", text).lower()
    for old, new in DASHES:
        text = text.replace(old, new)
    return " ".join(re.sub(r"\w+", tone_last, text).split())


def day_of(text, today):
    """The one full date a text gives, or None: without a year nobody knows which is meant."""
    text, found = fold(text), set()
    for match in [*DAY.finditer(text), *ISO_DAY.finditer(text)]:
        year = int(match["year"])
        if len(match["year"]) == 2:
            year += 2000 if 2000 + year <= today.year + 30 else 1900
        try:
            found.add(date(year, int(match["month"]), int(match["day"])))
        except ValueError:
            return None
    return found.pop() if len(found) == 1 else None


def length_of(cell):
    """(the number, the unit) of a cell that gives one length of time, or None."""
    cell = " ".join(unicodedata.normalize("NFC", cell).lower().split())
    found = LENGTH.fullmatch(cell)
    if found is None:
        return None
    unit, times = LENGTHS[found["unit"].removesuffix("s")]
    digits = found["number"].rstrip(".,").lstrip("0") or "0"
    if times == 1:
        return digits, unit
    return (str(int(digits) * times), unit) if digits.isdecimal() else None


def gives_lengths(cells):
    """Whether the cells of a column are lengths of time, whatever its kind was called."""
    found = {read[1] if (read := length_of(cell)) else None for cell in cells}
    return len(found) == 1 and None not in found


def cells_of(entries, index):
    """The different cells of a column that the text bears out."""
    return {
        cell
        for entry in entries
        if index not in entry.unsure
        for cell in entry.told(index)
    }


def kinds_of(reading, entries):
    """The kind of every column by what its cells are, whatever it was called.

    "30 ngày kể từ ngày đặt cọc" is a number and "HĐ-101/2026" a text.
    """
    kinds = []
    for index, (_, kind) in enumerate(reading.columns):
        cells = cells_of(entries, index)
        if kind in ("text", "date") and gives_lengths(cells):
            kind = "number"
        elif kind == "number" and cells and not any(map(number_of, cells)):
            kind = "text"
        kinds.append(kind)
    return kinds


def number_of(cell):
    """(the digits and marks, the unit) of a cell that is a number, or None.

    "Tổng cộng: 12.000.000 đồng" may come with its label.
    """
    return bare(cell.rpartition(":")[2].strip()) or length_of(cell)


def same_cell(one, other):
    """Whether two cells say the same: "137.000.000" is "137.000.000 đồng" without its unit."""
    if plain(one) == plain(other):
        return True
    read = [number_of(cell) for cell in (one, other)]
    if None in read or read[0][0] != read[1][0]:
        return False
    units = {"đồng" if unit in DONG else unit for _, unit in read} - {""}
    return len(units) < 2


def code_of(entry):
    """The code that names an entry, alone in its cell: "HĐ-101/2026"; or "".

    Of "Thuê xe 7 chỗ" there may be two.
    """
    name = "" if 0 in entry.unsure else plain(entry.cells[0])
    alone = " " not in name and not name.isdecimal()
    return name if alone and is_code(name) else ""


def with_one_for_each_code(reading, entries):
    """The entries of one file with those of one code as one, unless their facts differ.

    A contract stands in the text and again in the list at the end. The first place counts; what
    it does not give comes from the later ones.
    """
    chapter = len(reading.columns) - 1 if CHAPTER in reading.columns else None
    kept, places = [], {}

    def agree(one, other):
        """Whether no fact that both give for sure differs."""
        return all(
            same_cell(cell, more)
            for place, (cell, more) in enumerate(zip(one.cells, other.cells))
            if cell and more and place != chapter
            if place not in one.unsure | other.unsure
        )

    def joined_with(one, other):
        """The first entry with what the other knows better."""
        cells, unsure = list(one.cells), set(one.unsure)
        for place, cell in enumerate(other.cells):
            surer = place in unsure and place not in other.unsure
            if cell and (surer or not cells[place]):
                cells[place] = cell
                unsure = unsure - {place} | ({place} & other.unsure)
        known = chapter is not None and chapter not in other.unsure
        more = (*one.elsewhere, other.cells[chapter] if known else "")
        return replace(
            one, cells=tuple(cells), unsure=frozenset(unsure), elsewhere=more
        )

    for entry in entries:
        code = code_of(entry)
        found = places.setdefault(code, []) if code else []
        at = next((n for n in found if agree(kept[n], entry)), None)
        if at is None:
            found.append(len(kept))
            kept.append(entry)
        else:
            kept[at] = joined_with(kept[at], entry)
    return kept


def without_mentions(reading, entries):
    """The entries of one file without those that only mention its one entry once more.

    The last page of a quotation gives the price again, without a name. Such an entry goes when
    all its cells stand in the only entry of the file that has a name or words, and fills none
    of that. Where several have one, an equal amount may be an expense of its own: it stays, and
    the user is told of it. A code told in several places is one entry, however many there are.
    """
    kinds = kinds_of(reading, entries)
    if kinds[0] == "text":
        entries = with_one_for_each_code(reading, entries)
    names = {0, *(n for n, kind in enumerate(kinds) if kind == "text")}
    names = {n for n in names if reading.columns[n] != CHAPTER}
    named = [entry for entry in entries if any(entry.cells[n] for n in names)]
    if len(named) != 1:
        return entries
    (whole,) = named

    def is_told(entry, place):
        """Whether the named entry has this cell, and no worse borne out by the text."""
        cell, unsure = entry.cells[place], place in entry.unsure
        if not cell or (kinds[place] == "yes_no" and unsure):
            return True
        known = unsure or place not in whole.unsure
        return known and same_cell(cell, whole.cells[place])

    return [
        entry
        for entry in entries
        if entry is whole or not all(is_told(entry, n) for n in range(len(kinds)))
    ]


def day_words(day):
    """A date as a Vietnamese reader writes it."""
    return f"{day:%d/%m/%Y}"


def number_words(value, unit=""):
    """A number with Vietnamese marks, without zeros that say nothing: "12.500.000 đồng"."""
    text = f"{value:,f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    text = text.translate(str.maketrans(",.", ".,"))
    return f"{text}{unit if unit == '%' else ' ' + unit if unit else ''}"


class Column:
    """One column of the list with what its cells mean."""

    def __init__(self, reading, entries, index, today):
        """Read the cells; ``why`` says why its numbers cannot be added or compared, or ""."""
        name, self.kind = reading.columns[index][0], kinds_of(reading, entries)[index]
        self.name, self.index = one_line(name), index
        self.unit, self.money, self.why = "", False, ""
        self.values, self.today = {}, today
        cells = cells_of(entries, index)
        if self.kind == "date":
            days = {cell: day_of(cell, today) for cell in cells}
            self.values = {cell: day for cell, day in days.items() if day is not None}
        elif self.kind == "number":
            self.read_numbers(cells)

    def read_numbers(self, cells):
        """Read the numbers of the whole column in one way, or none of them."""
        read = {cell: item for cell in cells if (item := number_of(cell)) is not None}
        units = {"đồng" if unit in DONG else unit for _, unit in read.values()}
        if units == {"", "đồng"}:
            units = {"đồng"}
        if len(units) > 1:
            self.why = OTHER_UNIT
            return
        self.unit = units.pop() if units else ""
        name = fold(self.name)
        self.money = self.unit == "đồng" or bool(
            not self.unit and MONEY_NAME.search(name) and not LARGE_UNIT.search(name)
        )
        digits = [text for text, _ in read.values()]
        whole = [
            re.sub(r"[.,]", "", text)
            if self.money and GROUPED.fullmatch(text)
            else text
            for text in digits
        ]
        if all(text.lstrip("+-").isdecimal() for text in whole):
            # "36,125" may be 36 tỷ in a column that does not say so; "5,000,000" is clear.
            commas = max((text.count(",") for text in digits), default=0)
            values = None if commas == 1 and not self.unit else values_of(whole)
        else:
            values = values_of(digits)
            # Beside "12.5" the column would read "50.000" as fifty.
            if values and any(
                text != same and value != Decimal(same)
                for text, same, value in zip(digits, whole, values)
            ):
                values = None
        if values is None:
            self.why = TWO_WAYS
            return
        self.values = dict(zip(read, values))
        # "1,5 triệu" cannot be added to the others; "miễn phí" is no number at all.
        if any(char.isdigit() for cell in cells - set(read) for char in cell):
            self.why = OTHER_UNIT

    def value(self, entry):
        """The date or number of an entry, or None."""
        if self.index in entry.unsure:
            return None
        return self.values.get(entry.cells[self.index])

    def words(self, value):
        """A date or number of this column for the user."""
        return (
            day_words(value) if self.kind == "date" else number_words(value, self.unit)
        )

    def meant(self, text):
        """The value a condition compares with, or None for one that is no date or number."""
        if self.kind == "date":
            now = fold(text) in ("today", "hom nay")
            return self.today if now else day_of(text, self.today)
        digits = (bare(text) or ("",))[0]
        if GROUPED.fullmatch(digits) and (self.money or len(digits) > 7):
            digits = re.sub(r"[.,]", "", digits)
        digits = digits.replace(",", ".")
        known = re.fullmatch(r"[-+]?\d{1,18}(\.\d{1,6})?", digits)
        return Decimal(digits) if known else None


class Condition:
    """One condition of the answer; ``why`` says why nobody can tell who meets it, or ""."""

    def __init__(self, column, how, values, entries):
        """Prepare the test of a cell."""
        self.column, self.how, self.why = column, how, ""
        # The cells it takes, and those like them that it does not take.
        self.values, self.taken, self.near = values, [], []
        # Whether an entry without this fact meets it as well.
        self.or_empty = False
        if how == "empty":
            return
        if column.kind == "yes_no" and not {*map(fold, values)} <= {"co", "khong"}:
            self.why = "điều kiện không hợp với cột này"
        elif column.kind in ("date", "number"):
            self.values = [column.meant(value) for value in values]
            if None in self.values:
                self.why = "điều kiện không ghi rõ ngày hoặc số"
            elif not column.values and column.why:
                self.why = column.why
        else:
            cells = cells_of(entries, column.index)
            for value in values:
                self.take(value, cells)
            self.near = [cell for cell in self.near if cell not in self.taken]

    def take(self, value, cells):
        """The cells that are this value or, when none is, that hold it as whole words.

        Those with its accents go first: only when there are none may they differ.
        """
        found = [
            [cell for cell in cells if read(cell) == read(value)]
            for read in (spelled, fold)
        ]
        if self.column.kind == "text" and fold(value):
            for read in (spelled, fold):
                # A tone stands behind its word.
                holds = rf"(?<!\w){re.escape(read(value))}(?![\w\u0300-\u036f])"
                found.append([c for c in cells if re.search(holds, read(c))])
            self.near += found[-1]
        same = next(filter(None, found), [])
        self.taken += [cell for cell in same if cell not in self.taken]

    def met(self, entry):
        """Whether an entry meets it, or why nobody knows: "unsure", "empty" or "unread"."""
        cells = entry.told(self.column.index)
        if self.column.index in entry.unsure:
            return "unsure" if self.column.kind != "yes_no" else "unread"
        if self.how == "empty":
            return not cells
        if not cells:
            return self.or_empty or "empty"
        if self.column.kind not in ("date", "number"):
            return any(cell in self.taken for cell in cells) == (self.how == "has")
        value = self.column.value(entry)
        if value is None:
            return "unread"
        first = self.values[0]
        return {
            "has": value in self.values,
            "before": value < first,
            "less_than": value < first,
            "on_or_before": value <= first,
            "at_most": value <= first,
            "after": value > first,
            "more_than": value > first,
            "on_or_after": value >= first,
            "at_least": value >= first,
        }[self.how]

    @property
    def words(self):
        """The condition for the user: "có Hạn trả lời trước 31/12/2026"."""
        name = self.column.name
        if self.column.kind == "yes_no":
            name = f"“{name}”"
        if self.how == "empty":
            return f"không ghi {name}"
        values = self.values if self.how in ("has", "has_not") else self.values[:1]
        if self.column.kind in ("date", "number"):
            told = [self.column.words(value) for value in values]
        else:
            told = [f"“{one_line(value)}”" for value in values]
        return f"có {name} {IS[self.how]} {' hoặc '.join(told)}"


def as_entries(entries, reading):
    """The entries that have a cell for every column."""
    return [entry for entry in entries if len(entry.cells) == len(reading.columns)]


def column_names(reading):
    """What the question calls the columns: their names, told apart where two are alike."""
    names = []
    for name, _ in reading.columns:
        name = one_line(name)
        taken = name in names or name in ("", NONE)
        names.append(f"{name} {len(names) + 1}".strip() if taken else name)
    return names


def figures_request(reading, entries, today):
    """(question, schema, data) on what to work out; the caller adds the message to the data.

    The schema offers for each column only what can be asked of its kind.
    """
    entries, columns = as_entries(entries, reading), {}
    names, by_kind = column_names(reading), {}
    for index, (name, kind) in enumerate(zip(names, kinds_of(reading, entries))):
        by_kind.setdefault(kind, []).append(name)
        columns[name] = column = {"kind": kind}
        if kind == "number":
            if unit := Column(reading, entries, index, today).unit:
                column["unit"] = unit
        elif kind == "text":
            known = {}
            for entry in entries:
                for cell in entry.told(index) if index not in entry.unsure else ():
                    known.setdefault(spelled(cell), cell)
            values = list(known.values())
            column["values"] = [value[:KNOWN_CHARS] for value in values[:MAX_KNOWN]]
            column["values_not_listed"] = len(values[MAX_KNOWN:])
    value = {"type": "string", "enum": [YES, NO]}
    conditions = [
        fields(
            {
                "column": {"type": "string", "enum": kept},
                "is": {
                    "type": "string",
                    "enum": [t for t in TESTS[kind] if t != "empty"],
                },
                "values": {
                    "type": "array",
                    "items": value if kind == "yes_no" else text_field(VALUE_CHARS),
                    # Free to leave it out, CORE did so for "giao trong 2 tuần" as well.
                    "minItems": 1,
                    "maxItems": MAX_VALUES,
                },
            }
        )
        for kind, kept in by_kind.items()
    ]
    if facts := [name for name in names if columns[name]["kind"] != "yes_no"]:
        conditions.append(
            fields(
                {
                    "column": {"type": "string", "enum": facts},
                    "is": {"type": "string", "enum": ["empty"]},
                    "values": {"type": "array", "items": value, "maxItems": 0},
                }
            )
        )
    numbers = by_kind.get("number", [])
    figures = [fields({"what": {"type": "string", "enum": ["count"]}})] + [
        fields(
            {
                "what": {"type": "string", "enum": what},
                "column": {"type": "string", "enum": kept},
            }
        )
        for what, kept in (
            (["sum", "average"], numbers),
            (["smallest", "largest"], [*numbers, *by_kind.get("date", [])]),
        )
        if kept
    ]
    schema = fields(
        {
            "read_as": text_field(READ_CHARS),
            "conditions": {
                "type": "array",
                "items": {"anyOf": conditions},
                "maxItems": MAX_CONDITIONS,
            },
            "by": {"type": "string", "enum": [NONE, *names]},
            "figures": {
                "type": "array",
                "items": {"anyOf": figures},
                "maxItems": MAX_FIGURES,
            },
            "show_all": value,
        }
    )
    data = {
        "today": day_words(today),
        "row": reading.row,
        "columns": columns,
        "entries": len(entries),
        "samples": [list(entry.cells) for entry in entries[:SAMPLES]],
    }
    return QUESTION, schema, data


def asked(answer, reading, kinds):
    """(conditions, figures, by, whether the count, and whether the entries are wanted) or None.

    Columns are told by their places. None is an answer that is not of the form asked for.
    """
    places = {name: place for place, name in enumerate(column_names(reading))}
    try:
        conditions = [
            (places[row["column"]], row["is"], row["values"])
            for row in answer["conditions"]
        ]
        figures = [
            (row["what"], places[row["column"]])
            for row in answer["figures"]
            if row["what"] != "count"
        ]
        by = None if answer["by"] == NONE else places[answer["by"]]
        count = any(row["what"] == "count" for row in answer["figures"])
        shown = answer["show_all"] == YES
    except (KeyError, TypeError):
        return None
    if any(
        how not in TESTS[kinds[place]]
        or type(values) is not list
        or not all(type(value) is str for value in values)
        for place, how, values in conditions
    ) or any(what not in FIGURES for what, _ in figures):
        return None
    conditions = [
        (place, how, tuple(value for value in values[:MAX_VALUES] if value.strip()))
        # One more than CORE may write: the chapter that the host adds.
        for place, how, values in conditions[: MAX_CONDITIONS + 1]
        # CORE writes "less than" without a value for the cheapest; that leaves nothing out.
        if how == "empty" or any(map(str.strip, values))
    ]
    figures = list(dict.fromkeys(figures))[:MAX_FIGURES]
    # "Rẻ nhất" is no condition on the price, only its smallest one. Nor is "and which has none?"
    # beside it: the line on the figure tells how many have none.
    best = {place for what, place in figures if what in ("smallest", "largest")}
    conditions = [
        test
        for test in dict.fromkeys(conditions)
        if test[0] not in best
        or any(char.isdigit() for value in test[2] for char in value)
        or fold("".join(test[2][:1])) in ("today", "hom nay")
    ]
    return conditions, figures, by, count, shown


def named_in(message, values, cells):
    """The ``values`` of which the message says a word that is not in every one of ``cells``.

    Asked to compare ten offers, CORE named the eight whose names it had seen as the condition.
    """
    common = [set(re.findall(r"\w+", fold(cell))) for cell in cells]
    common = set.intersection(*common) if len(common) > 1 else set()
    said = set(re.findall(r"\w+", fold(message))) - common
    return tuple(v for v in values if said & set(re.findall(r"\w+", fold(v))))


def area_of(heading):
    """What a heading is about: "Dự án" of "Chương 7. Dự án" and "Phần II. Dự án"."""
    return re.sub(r"^[^.:]*?\b(?:\d+|[IVXLC]+)[.:)]\s*", "", heading)


def chapters_said(message, entries):
    """The headings above ``entries`` whose words the message says: "mảng Dự án" that of 7."""
    message, headings = f" {' '.join(words_of(message))} ", {}
    for entry in entries:
        for heading in entry.told(len(entry.cells) - 1):
            title = " ".join(words_of(area_of(heading)))
            if title and f" {title} " in message:
                headings[heading] = None
    return list(headings)


def words_of(text):
    """The words of a text without accents and signs."""
    return re.findall(r"\w+", fold(text))


def with_chapter(answer, headings):
    """The answer with the condition that an entry stands under one of ``headings``."""
    values = [headings] if type(headings) is str else [*headings]
    condition = {"column": CHAPTER[0], "is": "has", "values": values}
    return {**answer, "conditions": [*answer["conditions"], condition]}


def joined(words):
    """Words as a list in a sentence: "a, b và c"."""
    words = list(words)
    return " và ".join(filter(None, [", ".join(words[:-1]), *words[-1:]]))


class Places:
    """Tell where entries stand, by the files the figures cover."""

    def __init__(self, covered, units):
        """Take the words for each file and what its units are called."""
        self.covered, self.units = covered, units or {}

    def name(self, file):
        """The name of a file in its quotes, out of the words for what was read of it."""
        words = self.covered[file][0]
        found = re.search(r"“[^”]*”", words)
        return found[0] if found else words

    def of(self, entries):
        """The units where ``entries`` start: "trang 3, 18"; "" where a number says nothing."""
        told = []
        for file in self.covered:
            numbers = sorted({entry.at for entry in entries if entry.file == file})
            unit = self.units.get(file, "trang")
            name = self.name(file) if len(self.covered) > 1 else ""
            where = f"{unit} {number_ranges(numbers)}" if unit else ""
            if numbers and (name or where):
                told.append(f"{name} {where}".strip())
        if told[MAX_NAMED:]:
            told = [*told[:MAX_NAMED], f"{len(told) - MAX_NAMED} tệp khác"]
        return "; ".join(told)

    @property
    def all(self):
        """The files the figures cover, each by its words while they are few."""
        if len(self.covered) <= MAX_FILES:
            return joined(words for words, _ in self.covered.values())
        part = (
            "" if all(done for _, done in self.covered.values()) else "phần đã đọc của "
        )
        return f"{part}{len(self.covered)} tệp"

    def after(self, entries):
        """The same in brackets behind a figure, or ""."""
        told = self.of(entries)
        return f" ({told})" if told else ""


def figure_words(what, column, entries, whole):
    """(what one figure over ``entries`` is, the entries to name with it, the reason for none)."""
    if column.kind != "number" and (
        column.kind != "date" or what in ("sum", "average")
    ):
        return (
            "",
            [],
            f"Aevra không tính được cột {column.name} vì cột này không ghi số.",
        )
    if column.why:
        verb = "cộng" if what in ("sum", "average") else "so sánh"
        return "", [], f"Aevra không {verb} cột {column.name} vì {column.why}."
    values = [value for entry in entries if (value := column.value(entry)) is not None]
    if not values:
        verb = "tính" if what in ("sum", "average") else "so sánh"
        told = f"Aevra không {verb} được {column.name} vì không thấy tệp ghi."
        return "", [], told
    part = "" if whole else " trong phần đã đọc"
    if what == "average":
        if not whole:
            told = f"Aevra không tính trung bình cột {column.name} vì chưa đọc hết."
            return "", [], told
        average = (sum(values) / len(values)).quantize(Decimal("0.01"))
        return f"trung bình {column.name}: {column.words(average)}", [], ""
    if what == "sum":
        # A column may be called "Tổng cộng" itself.
        name = column.name if fold(column.name).startswith("tong") else ""
        name = name or f"tổng {column.name}"
        return f"{name}{part}: {column.words(sum(values))}", [], ""
    best = min(values) if what == "smallest" else max(values)
    word = {
        ("date", "smallest"): "sớm nhất",
        ("date", "largest"): "muộn nhất",
        ("number", "smallest"): "nhỏ nhất",
        ("number", "largest"): "lớn nhất",
        ("time", "smallest"): "ngắn nhất",
        ("time", "largest"): "dài nhất",
    }["time" if column.unit in TIMES else column.kind, what]
    there = [entry for entry in entries if column.value(entry) == best]
    return f"{column.name} {word}{part}: {column.words(best)}", there, ""


def compute(reading, entries, answer, today, covered, units=None, message=""):
    """Work out what ``answer`` asks for; without a usable one count and show all entries.

    ``covered`` holds for each file of the entries the words for what was read of it, "“a.pdf”
    (180 trang)" or "trang 1–310 của “a.pdf” (tệp có 420 trang)", and whether that is all of it.
    ``units`` names what ``Entry.at`` counts in a file, "trang" unless given; "" keeps it back.
    ``message`` is what the user wrote.
    """
    entries, row = as_entries(entries, reading), one_line(reading.row)
    places, whole = Places(covered, units), all(done for _, done in covered.values())
    count = len(reading.columns)
    conditions, figures, by, counted, shown = asked(
        answer, reading, kinds_of(reading, entries)
    ) or ([], [], None, True, True)
    columns = [Column(reading, entries, index, today) for index in range(count)]
    summed = any(what in ("sum", "average") for what, _ in figures)
    if message and columns[0].kind == "text":
        # Of several names only those count that the user says. When no word of them is said,
        # CORE copied what it had seen, or it wrote "cà phê" for "cafe" as the file does: a
        # count or a sum then keeps the condition, which its line tells.
        for at, (place, how, values) in enumerate(conditions):
            if not place and how != "empty":
                said = named_in(message, values, cells_of(entries, 0))
                if said or (values[1:] and not counted and not summed):
                    conditions[at] = place, how, said
        conditions = [test for test in conditions if test[2] or test[1] == "empty"]
    named = [bool(entry.cells[0].strip()) for entry in entries]
    # The next page of a letter comes as a second entry without a name. Where no entry has one,
    # or where those are what is asked for, they count.
    nameless = any(named) and (0, "empty") not in [test[:2] for test in conditions]
    # What names an entry has to stand in the text, or nobody knows that there is such a one.
    known, doubtful, unnamed = [], [], []
    for entry, has_name in zip(entries, named):
        if columns[0].kind != "yes_no" and 0 in entry.unsure:
            doubtful.append(entry)
        else:
            (known if has_name or not nameless else unnamed).append(entry)
    tests = [
        Condition(columns[place], how, values, known)
        for place, how, values in conditions
    ]
    # "Overdue or without a deadline": no entry is both, so either will do.
    empty = {test.column.index for test in tests if test.how == "empty"}
    others = [test for test in tests if test.how != "empty"]
    others = [test for test in others if test.column.index in empty]
    for test in others:
        test.or_empty = True
    both = {test.column.index for test in others}
    # With a value that says nothing neither kind is left out.
    lost = {test.column.index for test in others if test.why}
    tests = [
        test
        for test in tests
        if test.column.index not in (both if test.how == "empty" else lost)
    ]
    refused = [
        f"Aevra không lọc được theo {test.column.name} vì {test.why}; con số trên tính mọi {row}."
        for test in tests
        if test.why
    ]
    if refused:
        # Half of the conditions would count something nobody asked for.
        asked_of, tests, figures, by = tests, [], [], None
    chosen, missing = [], {}
    for entry in known:
        met = [test.met(entry) for test in tests]
        if False in met:
            continue
        reasons = [
            (reason, test.column.name)
            for reason, test in zip(met, tests)
            if reason is not True
        ]
        if not reasons:
            chosen.append(entry)
        elif reasons[0][0] == "unsure":
            doubtful.append(entry)
        else:
            missing.setdefault(reasons[0], []).append(entry)
    if by in [place for _, place in figures] or not (counted or summed or figures):
        by = None
    # Only a count or a sum tells how many there are; that nothing was found is always said.
    counted = counted or summed or bool(refused) or not chosen
    with localcontext() as context:
        context.prec = 60
        told, sums = figure_lines(
            figures, by, columns, chosen, row, places, whole, bool(tests) and counted
        )
    rest = refused + sums
    for test in tests:
        others = [other for other in tests if other is not test]
        near = [
            entry
            for entry in known
            if entry.cells[test.column.index] in test.near
            and test.met(entry) is (test.how == "has_not")
            and False not in [other.met(entry) for other in others]
        ]
        rest += filter(None, [taken_words(test), near_words(test, near, row)])
    used = {test.column.index for test in tests} | ({by} - {None})
    judged = {test.column.name for test in tests if test.column.kind == "yes_no"}
    if by is not None and columns[by].kind == "yes_no":
        judged.add(columns[by].name)
    if judged:
        names = joined(f"“{name}”" for name in sorted(judged))
        rest.append(f"Aevra tự xét {names} theo chữ trong tệp, bạn nên kiểm tra lại.")
    for (reason, name), found in missing.items():
        gives = f"{'không ghi' if reason == 'empty' else 'không rõ'} {name}"
        rest.append(f"{len(found)} {row} {gives} nên không tính{places.after(found)}.")
    if unnamed:
        rest.append(
            f"{len(unnamed)} dòng không ghi {columns[0].name} nên không tính, có thể là phần "
            f"tiếp của mục trước{places.after(unnamed)}."
        )
    elif not all(named) and not nameless and len(entries) > 1:
        rest.append(
            f"Có dòng không ghi {columns[0].name}, nên một {row} có thể bị tính hai lần."
        )
    if columns[0].kind == "text" and (counted or shown):
        by_chapter = CHAPTER in [reading.columns[place] for place in used]
        rest += code_lines(reading, chosen, row, by_chapter)
    if doubtful:
        again = places.of(doubtful)
        rest.append(
            f"{len(doubtful)} dòng có chữ không khớp với tệp nên không tính"
            + (f"; bạn xem lại {again}." if again else ".")
        )
    first = f"{count_line(known, chosen, tests, row, places, whole)}{told}"
    known_lines = (first, *rest)
    if reading.single and not refused:
        # For the answer: asked to compare ten offers, CORE looked for the longest time aloud.
        both = [
            (what, column.index)
            for column in columns
            if column.kind in ("number", "date") and not column.why
            for what in ("smallest", "largest")
            if (what, column.index) not in figures
        ]
        with localcontext() as context:
            context.prec = 60
            ends, _ = figure_lines(
                both, None, columns, chosen, row, places, whole, bool(tests)
            )
        known_lines += (ends.strip(),) if ends else ()
    met = f" {conditions_words(tests)}" if tests else ""
    only = f", chỉ gồm {row}{met}" if met else ""
    if refused:
        # Live 2026-12-31 "Dự án nào bị chậm?" was followed by the count and table of all 72.
        lines = tuple(
            f"Aevra không lọc được theo {test.column.name} vì {test.why}; câu trả lời dựa vào "
            "ghi chú của Aevra, bạn nên xem lại trong tệp."
            for test in asked_of
            if test.why
        )
    elif counted:
        lines = known_lines
    elif told:
        lines = (f"Aevra so {row}{met} trong {places.all}.{told}", *rest)
    else:
        # What was left out says nothing beside no figure and no table.
        lines = tuple(rest) if shown or sums else ()
    return Result(
        chosen=tuple(chosen),
        lines=lines,
        known=known_lines,
        table=bool(chosen) and (shown or counted) and not refused,
        caption="" if counted else f"Aevra lập bảng này từ {places.all}{only}:",
        used=frozenset(used),
        left_out=len(unnamed) + sum(map(len, missing.values())),
        unsure=len(doubtful),
    )


def conditions_words(tests):
    """All conditions for the user: "có Ngày ký từ 01/12/2026 đến 31/12/2026"."""
    words = tests[0].words
    for before, test in zip(tests, [*tests[1:], None]):
        same = test is not None and before.column is test.column
        if before.or_empty and not same:
            words += f" hoặc không ghi {before.column.name}"
        if test is not None:
            tail = test.words.removeprefix(f"có {test.column.name} ")
            words += f" {tail}" if same else f" và {test.words}"
    return words


def count_line(entries, chosen, tests, row, places, whole):
    """How many entries there are and how many of them meet the conditions."""
    least = "" if whole else "ít nhất "
    files = list(places.covered)
    if not entries:
        return (
            f"Aevra {'không' if whole else 'chưa'} thấy {row} nào trong {places.all}."
        )
    each = [sum(entry.file == file for entry in entries) for file in files]
    if len(files) == 1:
        line = f"Aevra đếm trong {places.covered[files[0]][0]}: {least}{len(entries)} {row}"
    elif whole and len(files) > MAX_FILES and len(set(each)) == 1:
        line = f"Aevra đếm được {len(entries)} {row} trong {len(files)} tệp, mỗi tệp {each[0]}"
    else:
        told = joined(
            f"{number} trong {places.covered[file][0]}"
            for number, file in zip(each, files)
        )
        line = f"Aevra đếm được {least}{len(entries)} {row}: {told}"
    if tests:
        mark = "," if len(files) == 1 else ";"
        words = conditions_words(tests)
        if chosen:
            line += (
                f"{mark} trong đó {least}{len(chosen)} {words}{places.after(chosen)}"
            )
        else:
            line += f"{mark} trong đó không {row} nào {words}"
    return line + "."


def figure_lines(figures, by, columns, chosen, row, places, whole, filtered):
    """(the sentences on the figures, the lines on those that cannot be made)."""
    told, refused, picked = [], [], []
    for what, place in figures if chosen else ():
        column = columns[place]
        words, there, why = figure_words(what, column, chosen, whole)
        if why:
            refused.append(why)
            continue
        picked.append((what, column))
        if not words:
            continue
        missing = sum(column.value(entry) is None for entry in chosen)
        if there:
            words += (
                f" ({', '.join(filter(None, [names_of(there), places.of(there)]))})"
            )
        if missing:
            words += f", không kể {missing} {row} không rõ {column.name}"
        of = f" của {len(chosen)} {row} đó" if filtered else ""
        told.append(f" {words[0].upper()}{words[1:]}{of}.")
    # Not by a column with one value for all, or another one in every entry, such as its number.
    if by is not None:
        kinds = len({spelled(entry.cells[by]) for entry in chosen})
        if 1 < kinds < len(chosen):
            told.append(groups_line(picked, columns[by], chosen, row, whole))
    return "".join(told), list(dict.fromkeys(refused))


def names_of(entries):
    """The first cells of ``entries``, each once and at most MAX_NAMED of them."""
    names = dict.fromkeys(one_line(entry.cells[0])[:NAMED_CHARS] for entry in entries)
    names = [f"“{name}”" for name in names if name]
    more = f" và {len(names) - MAX_NAMED} tên khác" if names[MAX_NAMED:] else ""
    return ", ".join(names[:MAX_NAMED]) + more


def groups_line(figures, column, chosen, row, whole):
    """The figures by the values of a column, the largest groups first."""
    groups, unsure = {}, 0
    for entry in chosen:
        if column.index in entry.unsure and column.kind != "yes_no":
            unsure += 1
            continue
        cell = entry.cells[column.index]
        value = column.value(entry)
        key = value if value is not None else spelled(cell)
        name = column.words(value) if value is not None else one_line(cell)
        groups.setdefault(key, (name[:NAMED_CHARS] or "không ghi", []))[1].append(entry)
    order = sorted(groups.values(), key=lambda group: -len(group[1]))
    told = []
    for name, entries in order[:MAX_GROUPS]:
        words = [figure_words(what, of, entries, whole)[0] for what, of in figures]
        words = ", ".join([f"{len(entries)} {row}", *filter(None, words)])
        told.append(f"{name}: {words}")
    if order[MAX_GROUPS:]:
        told.append(f"còn {len(order) - MAX_GROUPS} nhóm khác")
    if unsure:
        told.append(f"{unsure} {row} có {column.name} không khớp với tệp")
    return f" Theo {column.name}: {'; '.join(told)}."


def cells_named(cells):
    """The different ``cells`` in quotes, at most MAX_NAMED of them."""
    names = [f"“{one_line(cell)[:NAMED_CHARS]}”" for cell in dict.fromkeys(cells)]
    more = f" và {len(names) - MAX_NAMED} giá trị khác" if names[MAX_NAMED:] else ""
    return ", ".join(names[:MAX_NAMED]) + more


def taken_words(test):
    """The values a condition took that are not just what was asked for, for the user to see.

    "tra loi" is "Trả lời" where no other cell has these letters.
    """
    wanted = {spelled(value) for value in test.values if type(value) is str}
    loose = {
        own: fold(cell) for cell in test.taken if (own := spelled(cell)) not in wanted
    }
    if wanted.issuperset(loose.values()) and len({*loose.values()}) == len(loose):
        return ""
    left = "được tính" if test.how == "has" else "bị loại"
    return f"Các giá trị {test.column.name} {left}: {cells_named(test.taken)}."


def near_words(test, entries, row):
    """The line on ``entries`` whose cell is only like the one asked for, or ""."""
    if not entries:
        return ""
    cells = cells_named(entry.cells[test.column.index] for entry in entries)
    verb = "Không tính" if test.how == "has" else "Vẫn tính"
    return f"{verb} {len(entries)} {row} có {test.column.name} {cells}."


def code_lines(reading, chosen, row, by_chapter):
    """The lines on codes that stand in several places: counted once, or perhaps twice."""
    lines, once = [], sum(bool(entry.elsewhere) for entry in chosen)
    if once:
        where = " và ghi theo chương của chỗ đầu tiên" if by_chapter else ""
        lines.append(
            f"{once} {row} có mã đứng ở nhiều chỗ, mỗi mã chỉ tính một lần{where}."
        )
    codes = {}
    for entry in () if reading.single else chosen:
        if code := code_of(entry):
            codes.setdefault(code, []).append(entry.cells[0])
    if twice := [cells[0] for cells in codes.values() if cells[1:]]:
        lines.append(
            f"{len(twice)} mã đứng ở nhiều dòng, nên một {row} có thể bị tính hai lần: "
            f"{cells_named(twice)}."
        )
    return lines


def table_text(reading, entries, chosen, limit, unit_word="trang", names=None):
    """The entries of one file as a table in ``limit`` bytes, those that count first.

    ``names`` tells where a unit stands when its number says nothing: a time, or lines.
    """
    names = names or {}
    entries, chosen = as_entries(entries, reading), set(chosen)
    if not entries:
        return ""
    first = [entry for entry in entries if entry in chosen]
    rest = [entry for entry in entries if entry not in chosen]
    judged = [kind == "yes_no" for _, kind in reading.columns]

    def line(entry):
        """One entry; a cell the text does not bear out is marked."""
        cells = [one_line(cell) for cell in entry.cells]
        cells = [
            f"{cell} (?)" if place in entry.unsure and not judged[place] else cell
            for place, cell in enumerate(cells)
        ]
        return " | ".join([names.get(entry.at, str(entry.at)), *cells])

    text = " | ".join(
        [
            one_line(unit_word) or "đoạn",
            *(one_line(name) for name, _ in reading.columns),
        ]
    )
    if any(not judged[place] for entry in entries for place in entry.unsure):
        text = f"[(?): chữ không khớp với tệp, không được tính.]\n{text}"
    rows = [*map(line, first)]
    if first and rest:
        rows.append(f"[{len(rest)} dòng dưới đây không thuộc kết quả đã tính:]")
    elif rest:
        rows.append("[Không dòng nào thuộc kết quả đã tính; các dòng có trong tệp:]")
    rows += map(line, rest)
    tail = "[Còn {} dòng không hiện ở đây; kết quả ở trên đã xét cả các dòng đó.]"
    room, shown = limit - size(text), []
    if sum(size(row) + 1 for row in rows) > room:
        room -= size(tail.format(len(entries))) + 1
    for row in rows:
        room -= size(row) + 1
        if room < 0:
            break
        shown.append(row)
    if shown and shown[-1].startswith("["):
        # Nothing stands under this heading.
        shown.pop()
    left = len(entries) - sum(not row.startswith("[") for row in shown)
    return "\n".join([text, *shown, *([tail.format(left)] if left else [])])


def answer_table(reading, entries, result, places=(), files=()):
    """(the entries that count as a table under the answer, how many of them are not in it).

    ``places`` holds for each file what its units are called and the names of these, or None
    where they say nothing to a user; ``files`` the names of the files when there are several.
    The host writes it: copied by the model, figures slipped into the row below.
    """
    chosen = set(result.chosen)
    entries = [entry for entry in entries if entry in chosen]
    columns = [
        index
        for index, column in enumerate(reading.columns)
        # The host adds the chapter by itself: it is told where it says something.
        if column != CHAPTER or index in result.used
    ]
    located = any(places)

    def line(cells):
        return f"| {' | '.join(cells)} |"

    def cells_told(entry):
        """One entry; a cell the text does not bear out is marked."""
        judged = {n for n, (_, kind) in enumerate(reading.columns) if kind == "yes_no"}
        cells = [plain_cell(files[entry.file])] if files else []
        for index in columns:
            doubt = index in entry.unsure and index not in judged
            cells.append(plain_cell(entry.cells[index]) + " (?)" * doubt)
        if located:
            word, names = places[entry.file] or ("", None)
            cells.append(
                f"{word} {(names or {}).get(entry.at, entry.at)}" if word else ""
            )
        return cells

    head = ["Tệp"] if files else []
    names = [plain_cell(reading.columns[index][0]) for index in columns]
    head += [f"{name[:1].upper()}{name[1:]}" for name in names]
    head += ["Chỗ trong tệp"] if located else []
    rows = [line(head), line(["---"] * len(head))]
    room = TABLE_BYTES - size("\n".join(rows))
    for entry in entries[:TABLE_ROWS]:
        row = line(cells_told(entry))
        room -= size(row) + 1
        if room < 0:
            break
        rows.append(row)
    return "\n".join(rows), len(entries) - len(rows) + 2


def plain_cell(text):
    """A text of the file in a table of the answer: every sign as it stands, none a format."""
    return MARKS.sub(r"\\\g<0>", one_line(text))
