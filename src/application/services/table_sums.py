"""Sum the columns of a CSV or TSV file in code, for the text the model reads (ADR-252 §2.7).

A small model adds up a column wrong, and often sees only the start of the file. One short
line, computed from the whole file, stands above the text: the number of rows and, for each
column of numbers, the sum, the smallest and the largest value. A text that is not a clean
table gets no line, and a column whose numbers can be read in two ways gets no sum. Which rows
are the header and the totals of the file is settled by the numbers; where these leave two
readings the table gets no line, since a wrong figure is worse than none.
"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from decimal import Decimal, localcontext

SUFFIXES = (".csv", ".tsv")
MAX_COLUMNS = 8
MAX_LINE_BYTES = 900
MAX_NAMED = 6
# The sums by the names of a column ("sản phẩm", "phòng"), beside MAX_LINE_BYTES.
MAX_GROUPS, MAX_GROUPED, MAX_GROUP_BYTES = 12, 2, 900
# Each row of sums is compared with every row above it.
MAX_TOTALS = 60
MARK = "[Aevra tính từ toàn bộ tệp"
# The line over several files with one header stands right after that of the first of them.
MARK_ACROSS = "[Aevra tính từ {count} tệp có cùng tiêu đề"
MAX_ACROSS_BYTES = 1500
# A line of the file itself that starts like the computed one.
_POSED = re.compile(
    r"(?:\A|(?<=[\n\r\v\f\x85\u2028\u2029]))(?=[ \t\xa0\ufeff\u200b]*\[Aevra)",
    re.IGNORECASE,
)
_NUMBER = re.compile(r"[-+]?\d[\d.,]*")
_UNIT = re.compile(r"\s*(%|đ|₫|vnđ|vnd|đồng|\$|usd|€|eur)$", re.IGNORECASE)
_CODE = re.compile(r"[-+]?0\d+")
_YEAR = re.compile(r"(?:19|20)\d\d")
_SMALL = re.compile(r"[12]?\d|3[01]")
# A label that may name a row of sums, not the names these words also start.
_TOTAL = re.compile(
    r"(?:tổng|tong)(?! (?:kho|công ty|cong ty|cục|cuc|đại lý|dai ly)\b)\b"
    r"|(?:cộng|cong)(?! (?:hòa|hoà|hoa|tác|tac|đồng|dong)\b)\b"
    r"|(?:grand |sub[ -]?)?total\b|sum\b"
)
# The whole names of a column of quantities and of one of prices, without accents.
_QUANTITY = re.compile(r"so luong(?: ban)?|sl|quantity|qty")
_PRICE = re.compile(r"(?:don )?gia(?: ban)?|(?:unit )?price")
_CENTS = re.compile(r"\d,\d{1,2}(?!\d)")
_MEAN = re.compile(r"(?:trung bình|trung binh|bình quân|binh quan|average|mean|avg)\b")


def is_table_file(name):
    """Whether a file name says that the file is a CSV or TSV table."""
    return name.lower().endswith(SUFFIXES)


def decoded(raw):
    """The text of a table file, or None when it is not UTF-8 or marked UTF-16."""
    try:
        if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            return raw.decode("utf-16")
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def rows_by(text, mark):
    """The rows split at ``mark`` when every row is as wide as the first, else None."""
    rows = []
    try:
        for row in csv.reader(
            io.StringIO(text, newline=""), delimiter=mark, strict=True
        ):
            row = [cell.strip() for cell in row]
            if not any(row):
                continue
            if rows and any(row[len(rows[0]) :]):
                return None
            rows.append(row[: len(rows[0])] if rows else row)
            if len(row) < len(rows[0]):
                return None
    except csv.Error:
        return None
    return rows


def table_rows(text):
    """The rows of a table, or None for a text that is not one under one separator."""
    found = [rows for mark in ",;\t" if (rows := rows_by(text, mark))]
    width = max((len(rows[0]) for rows in found), default=0)
    widest = [rows for rows in found if len(rows[0]) == width]
    # One column holds none of the separators; a wider table must have exactly one.
    return widest[0] if len(widest) == (3 if width == 1 else 1) else None


def bare(cell):
    """(the digits and marks of a number, its unit in lower case), or None."""
    unit = _UNIT.search(cell)
    digits = cell[: unit.start()] if unit else cell
    digits = digits.replace(" ", "").replace("\xa0", "").replace("\u202f", "")
    if _NUMBER.fullmatch(digits) is None or _CODE.fullmatch(digits):
        return None
    return digits, unit[1].lower() if unit else ""


def mark_role(digits, mark):
    """What ``mark`` is in this number: "group", "decimal", None (absent), "either" or "bad"."""
    other = "," if mark == "." else "."
    count = digits.count(mark)
    if not count:
        return None
    grouped = r"[-+]?[1-9]\d{0,2}(?:" + re.escape(mark) + r"\d{3})+"
    if other in digits:
        if digits.rfind(mark) > digits.rfind(other):
            return "decimal" if count == 1 else "bad"
        whole = digits[: digits.rfind(other)]
        return "group" if re.fullmatch(grouped, whole) else "bad"
    if count > 1:
        return "group" if re.fullmatch(grouped, digits) else "bad"
    return "either" if re.fullmatch(grouped, digits) else "decimal"


def values_of(numbers):
    """The numbers of one column as Decimal, or None when they can be read in two ways."""
    roles = {}
    for mark in ".,":
        seen = {mark_role(digits, mark) for digits in numbers} - {None}
        if "bad" in seen or {"group", "decimal"} <= seen:
            return None
        roles[mark] = next(iter(seen - {"either"}), "either" if seen else None)
    # The two marks never play the same part, so one that is known settles the other.
    for mark, other in ((".", ","), (",", ".")):
        if roles[mark] == "either" and roles[other] in ("group", "decimal"):
            roles[mark] = "decimal" if roles[other] == "group" else "group"
    if "either" in roles.values() or (roles["."] and roles["."] == roles[","]):
        return None
    values = []
    for digits in numbers:
        for mark in ".,":
            if roles[mark] == "group":
                digits = digits.replace(mark, "")
        values.append(Decimal(digits.replace(",", ".")))
    return values


def has_header(rows):
    """Whether the first row names the columns; None when its numbers may be names or data."""
    numbers = [item[0] for cell in rows[0] if (item := bare(cell))]
    if not numbers:
        return True
    if not all(cell.isdecimal() for cell in numbers):
        return False
    values = [int(cell) for cell in numbers]
    steps = {after - value for value, after in zip(values, values[1:])}
    if all(map(_YEAR.fullmatch, numbers)) and len(set(values)) == len(values):
        like = _YEAR
    elif len(values) > 2 and steps == {1}:
        like = _SMALL
    elif all(map(_SMALL.fullmatch, numbers)) or (len(values) > 2 and len(steps) == 1):
        return None
    else:
        return False
    # Years over years, or 1, 2, 3 over other small numbers, may be the first row of data.
    below = [cell for row in rows[1:] for cell in row if bare(cell) is not None]
    alike = all(map(like.fullmatch, below))
    return None if alike or len(numbers) == len(rows[0]) else True


def number_grid(rows):
    """For each column its numbers by the place of their row; {} when they read in two ways."""
    grid = []
    for cells in zip(*rows):
        found = {
            place: item for place, cell in enumerate(cells) if (item := bare(cell))
        }
        values = values_of([digits for digits, _ in found.values()])
        grid.append(dict(zip(found, values or ())))
    return grid


def word_at(row, words):
    """Where the first cell that is no number holds one of ``words``, or None."""
    for place, cell in enumerate(row):
        if cell and bare(cell) is None:
            said = unicodedata.normalize("NFC", cell).lower()
            return place if words.match(said) else None
    return None


def adds_up(value, column, places):
    """Whether ``value`` is the sum of those at ``places`` of its column, and not zero."""
    values = [column[place] for place in places if place in column]
    total = sum(values)
    return bool(values and total) and abs(value - total) <= abs(total) / 10**9


def ends_in(value, column, places):
    """Whether ``value`` is the sum of the last of ``places``: None when of the last one alone.

    One group may have its own sum where the groups before it have none.
    """
    total = count = 0
    for place in reversed(places):
        if place in column:
            total, count = total + column[place], count + 1
            if total and abs(value - total) <= abs(total) / 10**9:
                return True if count > 1 or place == places[0] else None
    return False


def data_rows(rows):
    """The places of the rows that are data, without the sums the file holds, or None.

    A label alone settles nothing: "Tổng kho Bắc" is a shop, "Tổng doanh thu" a sum. A row is
    a sum when its label may say so and its numbers add up: to the last rows since the sum
    before it, or to all rows when it follows one or stands first. None is a table with two
    readings.
    """
    grid = number_grid(rows)
    data, group, closed, on_top = [], [], False, False
    labels = [word_at(row, _TOTAL) for row in rows]
    if len(rows) - labels.count(None) > MAX_TOTALS:
        return None
    for place, row in enumerate(rows):
        if labels[place] is None:
            if not (closed and not group and word_at(row, _MEAN) is not None):
                group.append(place)
            continue
        columns = [column for column in grid[labels[place] :] if place in column]
        if not any(bare(cell) for cell in row[labels[place] :]):
            continue
        above = group or data
        if above:
            sums = [ends_in(column[place], column, above) for column in columns]
        else:
            rest = [n for n in range(place, len(rows)) if labels[n] is None]
            sums = [adds_up(column[place], column, rest) for column in columns]
        if True in sums:
            data, group = data + group, []
            closed, on_top = closed or bool(above), on_top or not above
            continue
        # A sum of numbers that are not negative is never below one of them.
        if (
            columns
            and None not in sums
            and all(
                min(column.values()) >= 0
                and any(column[n] > column[place] for n in above if n in column)
                for column in columns
            )
        ):
            group.append(place)
            continue
        return None
    if closed and group:
        # Tax and notes under the sum, or a further group without its own.
        return None
    data += group
    if closed or on_top or len(data) < 2:
        return data
    for place in (data[0], data[-1]):
        others = [n for n in data if n != place]
        columns = [column for column in grid[1:] if place in column]
        # Two equal rows are no row and its sum.
        summed = [adds_up(column[place], column, others) for column in columns]
        if len(others) > 1 and summed and all(summed):
            return None
        if word_at(rows[place], _MEAN) is not None:
            for column in columns:
                values = [column[n] for n in others if n in column]
                if values and abs(sum(values) / len(values) - column[place]) < 1:
                    return None
    return data


def shown(text, size):
    """A cell or column name on one line, without what could close the computed line."""
    text = " ".join(re.sub(r"[\[\]“”]", " ", text).split())
    return text if len(text) <= size else text[: size - 1] + "…"


def plain(value, unit):
    """A number in plain digits, without zeros that say nothing."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text}{unit if unit == '%' else ' ' + unit if unit else ''}"


def column_words(name, cells, labels):
    """What the line says of one column, or None for a column that does not hold numbers."""
    filled = [(cell, label) for cell, label in zip(cells, labels) if cell]
    read = [(bare(cell), label) for cell, label in filled]
    numbers = [(item, label) for item, label in read if item is not None]
    if not numbers or 2 * len(numbers) < len(filled):
        return None
    units = {item[1] for item, _ in numbers}
    values = values_of([item[0] for item, _ in numbers]) if len(units) == 1 else None
    if values is None:
        return (
            f"Cột {name}: số ghi không thống nhất hoặc đọc được hai cách nên không tính"
        )
    unit = units.pop()

    def at(value):
        """The value with the first cell of its row, and how many other rows share it."""
        places = [label for item, (_, label) in zip(values, numbers) if item == value]
        told = shown(places[0], 40)
        more = f"{' và ' if told else ''}{len(places) - 1} dòng khác"
        where = told + (more if len(places) > 1 else "")
        return plain(value, unit) + (f" ({where})" if where else "")

    words = (
        f"Cột {name}: tổng {plain(sum(values), unit)}; nhỏ nhất {at(min(values))}; "
        f"lớn nhất {at(max(values))}"
    )
    skipped = [
        f"{count} ô {what}"
        for count, what in (
            (len(filled) - len(numbers), "không phải số"),
            (len(cells) - len(filled), "trống"),
        )
        if count
    ]
    return words + (f"; bỏ qua {', '.join(skipped)}" if skipped else "")


def below_titles(rows):
    """The rows without a report's title, alone in the first cell of a row as wide as the table."""
    place = 0
    while place < len(rows) and len(rows[0]) > 1:
        first, *others = rows[place]
        if not first or bare(first) is not None or any(others):
            break
        place += 1
    return rows[place:]


def bare_title(title):
    """The name of a column in lower case, without accents, marks and what stands in brackets."""
    letters = unicodedata.normalize("NFD", title.lower().replace("đ", "d"))
    letters = "".join(c for c in letters if not unicodedata.combining(c))
    return " ".join(re.sub(r"\(.*?\)|[\W_]", " ", letters).split())


def amounts(header, kept):
    """(what it is called, quantity times price of each row, unit), or None.

    Asked for the revenue of a sales file, CORE wrote a program that failed on "35500,50" and
    then worked the figures out in its head (2026-12-31). None without exactly one column of
    each kind, with a gap in one, and for a table that has the amounts already.
    """
    titles = [bare_title(title) for title in header or ()]
    places = [
        [n for n, title in enumerate(titles) if words.fullmatch(title)]
        for words in (_QUANTITY, _PRICE)
    ]
    if [len(found) for found in places] != [1, 1]:
        return None
    columns = []
    for cells in zip(*kept):
        read = [bare(cell) for cell in cells]
        units = {item[1] for item in read if item}
        values = None if None in read else values_of([item[0] for item in read])
        columns.append((values, units.pop()) if values and len(units) == 1 else None)
    (quantity,), (price,) = places
    if not columns[quantity] or not columns[price] or columns[quantity][1]:
        return None
    unit = columns[price][1]
    found = [a * b for a, b in zip(columns[quantity][0], columns[price][0])]
    there = any(
        column and all(abs(a - b) <= 1 for a, b in zip(column[0], found))
        for n, column in enumerate(columns)
        if n not in (quantity, price)
    )
    if there or unit == "%":
        return None
    return f"{shown(header[quantity], 40)} × {shown(header[price], 40)}", found, unit


def group_words(header, kept):
    """What the line says of the numbers by each name of a column that repeats a few names.

    Asked which product sold most, the model needs a program, and a file made from the text had
    no quantities at all (2026-12-31). A number that is the same in every row of a name, such as
    a price, is told as it is and not added up. "" without such a column or without room.
    """
    if not header:
        return ""
    sums = column_sums(kept)
    numbers = [n for n, found in enumerate(sums) if found and found[1] != "%"][:4]
    amount = amounts(header, kept)
    told = []
    for index, title in enumerate(header):
        cells = [row[index] for row in kept]
        names = list(dict.fromkeys(cells))
        if (
            len(told) == MAX_GROUPED
            or not numbers
            or sums[index]
            or not 1 < len(names) <= MAX_GROUPS
            or 2 * len(names) > len(kept)
            or not all(cells)
            or any(bare(cell) for cell in names)
        ):
            continue
        groups = []
        for name in names:
            rows = [row for row in kept if row[index] == name]
            values = []
            for n in numbers:
                column = [row[n] for row in rows]
                same = len(rows) > 1 and len(set(column)) == 1
                found = column_sums([[column[0]]] if same else [[c] for c in column])[0]
                if found is None:
                    return ""
                each = " mỗi dòng" if same else ""
                values.append(f"{shown(header[n], 40)} {plain(*found)}{each}")
            if amount:
                what, products, unit = amount
                part = [n for n, row in zip(products, kept) if row[index] == name]
                values.append(f"{what} {plain(sum(part), unit)}")
            groups.append(f"{shown(name, 40)} ({len(rows)} dòng): {', '.join(values)}")
        words = f" Tổng theo “{shown(title, 60)}”: {'; '.join(groups)}."
        if len("".join([*told, words]).encode("utf-8")) <= MAX_GROUP_BYTES:
            told.append(words)
    if amount:
        what, products, unit = amount
        told.append(f" Tổng {what} của mọi dòng: {plain(sum(products), unit)}.")
    return "".join(told)


def row_names(kept):
    """What each row is called: its first cell, after a code also the name beside it.

    Told that "NV018" earns most, CORE gave the code the name of another row (2026-12-31).
    """
    first = [row[0] for row in kept]
    if len(kept[0]) < 3 or len(set(first)) < len(first):
        return first
    second = [row[1] for row in kept]
    codes = all(re.fullmatch(r"[^\W\d_]{1,6}[-_]?\d+", cell) for cell in first)
    named = all(cell and bare(cell) is None for cell in second)
    if not codes or not named or 2 * len(set(second)) <= len(second):
        return first
    return [f"{code} {name}" for code, name in zip(first, second)]


def under_header(rows):
    """Whether the first row has words where the column holds numbers: a second header row."""
    return any(
        any(map(str.isalpha, cells[0]))
        and bare(cells[0]) is None
        and 2 * sum(bare(cell) is not None for cell in cells) >= sum(map(bool, cells))
        and any(bare(cell) for cell in cells)
        for cells in zip(*rows)
    )


def clean_table(text):
    """(header or None, the rows below it, those of them that are data), or None.

    None is a text that is not a clean table.
    """
    return table_of(table_rows(text.removeprefix("\ufeff")))


def table_of(table):
    """``clean_table`` of rows that are already split, all of one width."""
    rows = below_titles(table) if table else []
    headed = has_header(rows) if len(rows) > 1 else None
    if headed is None or (len(rows) < len(table) and not headed):
        return None
    header = rows[0] if headed else None
    # Files joined end to end repeat their header.
    body = [row for row in rows if row != header]
    places = data_rows(body)
    if not places or (header and under_header(body)):
        return None
    return header, body, [body[place] for place in places]


def column_sums(kept):
    """For each column its sum and unit, or None where it has no sum."""
    sums = []
    for cells in zip(*kept):
        numbers = [item for cell in cells if (item := bare(cell)) is not None]
        units = {unit for _, unit in numbers}
        clean = 2 * len(numbers) >= sum(map(bool, cells)) and len(units) == 1
        values = values_of([digits for digits, _ in numbers]) if clean else None
        sums.append((sum(values), units.pop()) if values else None)
    return sums


def table_facts(text):
    """(the computed line, the header, what ``column_sums`` gives) of a table file's text.

    The line is "" and the header None for a text that is not a clean table; a table without
    a header has a line and no header.
    """
    table = clean_table(text)
    if table is None:
        return "", None, []
    with localcontext() as context:
        context.prec = 60
        line = table_line(*table)
        if line and not rows_by(text.removeprefix("\ufeff"), ","):
            # Read as a file with commas, its own columns were not found (2026-12-31).
            mark = "dấu chấm phẩy" if ";" in text else "dấu tab"
            line = f"{line[:-1]} Các cột trong tệp cách nhau bằng {mark}.]"
        cells = (item for row in table[2] for cell in row if (item := bare(cell)))
        if line and any(_CENTS.search(digits) for digits, _ in cells):
            line = f"{line[:-1]} Phần lẻ của số trong tệp viết sau dấu phẩy.]"
        return line, table[0], column_sums(table[2])


def sheet_line(title, rows):
    """The computed line of one sheet of a workbook, its cells as texts of one width, or ""."""
    table = table_of(rows)
    if table is None:
        return ""
    with localcontext() as context:
        context.prec = 60
        line = table_line(*table)
    return line.replace(MARK, f"{MARK}, trang tính “{shown(title, 40)}”", 1)


def across_line(files):
    """The line over the ``files``, (name, header, column sums) each, that share a header, or "".

    Given ten correct sums the model still named the wrong lowest month (2026-12-31). For each
    column of numbers: the sum over the files, and the files with the lowest and highest sum.
    Percentages are not added up. A file that holds the sums of the others, the year beside its
    months, leaves two readings and no line. Columns that do not fit are named.
    """
    groups = {}
    for name, header, sums in files:
        if header:
            groups.setdefault(tuple(header), []).append((name, sums))
    header, group = max(groups.items(), key=lambda item: len(item[1]), default=((), ()))
    if len(group) < 2:
        return ""
    for cells in zip(*(sums for _, sums in group)) if len(group) > 2 else ():
        values = {place: found[0] for place, found in enumerate(cells) if found}
        if len(values) == len(group) and any(
            adds_up(value, values, [n for n in values if n != place])
            for place, value in values.items()
        ):
            return ""

    def column(title, sums):
        """What the line says of one column, or "" where the files do not agree on it."""
        units = {found[1] if found else None for found in sums}
        if len(units) > 1 or units & {None, "%"}:
            return ""
        unit, values = units.pop(), [found[0] for found in sums]

        def at(value):
            """The files that have this sum."""
            names = [
                shown(name, 60)
                for (name, _), item in zip(group, values)
                if item == value
            ]
            more = f" và {len(names) - 1} tệp khác" if names[1:] else ""
            return f"“{names[0]}”{more} ({plain(value, unit)})"

        return (
            f"Cột “{shown(title, 60)}”: tổng các tệp {plain(sum(values), unit)}; tệp có tổng "
            f"thấp nhất {at(min(values))}; tệp có tổng cao nhất {at(max(values))}"
        )

    with localcontext() as context:
        context.prec = 60
        told = [
            (title, line)
            for index, title in enumerate(header)
            if (line := column(title, [sums[index] for _, sums in group]))
        ]
    left = len(files) - len(group)
    more = f", không gồm {left} tệp bảng khác" if left else ""
    start = f"{MARK_ACROSS.format(count=len(group))}{more}: "
    for count in range(len(told), 0, -1):
        names = [f"“{shown(title, 60)}”" for title, _ in told[count:]]
        more = f" và {len(names) - MAX_NAMED} cột khác" if names[MAX_NAMED:] else ""
        names = ", ".join(names[:MAX_NAMED]) + more
        rest = f" Chưa tính ở đây: {names}." if names else ""
        line = f"{start}{'. '.join(line for _, line in told[:count])}.{rest}]"
        if len(line.encode("utf-8")) <= MAX_ACROSS_BYTES:
            return line
    return ""


def sums_line(text):
    """The computed line of a whole table file's text, or "" when it is not a clean table."""
    return table_facts(text)[0]


def table_line(header, body, kept):
    """The computed line of one clean table, or "" without a column of numbers that fits."""
    counted, others = [], []
    names = row_names(kept)
    for index, cells in enumerate(zip(*kept)):
        title = shown(header[index], 60) if header else ""
        name = f"“{title}”" if title else f"thứ {index + 1}"
        labels = names if index else [""] * len(kept)
        words = column_words(name, cells, labels)
        (others if words is None else counted).append(words or name)
    if not counted:
        return ""
    notes = [f"{len(kept)} dòng dữ liệu"]
    if header:
        notes.append("không kể dòng tiêu đề")
    if len(kept) < len(body):
        notes.append(f"không kể {len(body) - len(kept)} dòng tổng có sẵn trong tệp")
    tail = ""
    if others:
        more = f" và {len(others) - MAX_NAMED} cột khác" if others[MAX_NAMED:] else ""
        tail = f" Không phải cột số: {', '.join(others[:MAX_NAMED])}{more}."
    for count in range(min(len(counted), MAX_COLUMNS), 0, -1):
        left = len(counted) - count
        rest = f" Còn {left} cột số chưa tính ở đây." if left else ""
        line = f"{MARK}: {', '.join(notes)}. {'. '.join(counted[:count])}.{rest}{tail}]"
        if len(line.encode("utf-8")) <= MAX_LINE_BYTES:
            return f"{line[:-1]}{group_words(header, kept)}]"
    return ""


def unposed(text):
    """The file's text with no line that could pass for a computed one."""
    return _POSED.sub("> ", text)


def sums_only(text):
    """Whether a shown text is the computed line alone."""
    return text.startswith(MARK) and "\n" not in text
