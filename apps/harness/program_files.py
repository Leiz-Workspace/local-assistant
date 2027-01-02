"""What the host knows of a program and the turn's data files (ADR-252 §2.7).

Settled here without a question to CORE: whether the figures a program holds stand in the
files, in which row a table has its header, and which usual import a program forgot. Pure
reads of bytes the turn already has; nothing is logged.
"""

import ast
import codecs
import csv
import io
import json
import math
import re
from bisect import bisect_left
from collections import Counter
from itertools import islice, zip_longest

from src.application.services.table_sums import bare, decoded, has_header

TABLE_SUFFIXES = ("csv", "tsv")
MOST_CELLS = 60_000
MOST_BYTES = 4 * 1024 * 1024
# A chart of fewer figures cannot be told from two limits of an axis.
FEW_FIGURES = 3
# Thousands, millions and billions; a rate typed as a percentage, and the reverse.
SCALES = (1, 1e3, 1e6, 1e9, 1e-2, 1e2)
SPOKEN_SCALES = {
    "k": 1e3,
    "nghìn": 1e3,
    "ngàn": 1e3,
    "triệu": 1e6,
    "tr": 1e6,
    "tỷ": 1e9,
    "tỉ": 1e9,
}
# A number of a text with the word for its size: "14,4 triệu", "517k", "4tr5".
WRITTEN = re.compile(
    r"(\d+(?:[.,]\d+)*)(?:\s*(nghìn|ngàn|triệu|tr|tỷ|tỉ|k)(?![^\W\d_])(\d*))?",
    re.IGNORECASE,
)
USUAL_IMPORTS = {
    "np": "import numpy as np",
    "pd": "import pandas as pd",
    "plt": "import matplotlib.pyplot as plt",
}
# The separator and the header of a table are looked for in its first rows.
FIRST_ROWS = 50
TITLE_ROWS = 12
NOTE_TABLES = 3
DECIMAL_COMMA = re.compile(r"[-+]?\d+,\d+")
NOTE_COLUMNS = 12
NOTE_RANGES = 6
NAME_CHARS = 60
NOTE_CALLS = 6
MANY_ROWS = 10


def with_usual_imports(code):
    """The program with ``pd``, ``np`` or ``plt`` imported where it uses one and binds it nowhere."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return code
    used, bound = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            (used if isinstance(node.ctx, ast.Load) else bound).add(node.id)
        elif isinstance(node, ast.alias):
            bound.add((node.asname or node.name).split(".")[0])
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        else:
            # A function, a class, ``except ... as name`` and a captured pattern.
            bound.add(getattr(node, "name", None))
    missing = [
        line
        for name, line in USUAL_IMPORTS.items()
        if name in used and name not in bound
    ]
    if not missing or "*" in bound:
        return code
    # Only the docstring and the __future__ imports have to stay first.
    first = next(
        (
            node
            for index, node in enumerate(tree.body)
            if not (index == 0 and ast.get_docstring(tree, clean=False) is not None)
            and not (isinstance(node, ast.ImportFrom) and node.module == "__future__")
        ),
        None,
    )
    if first is None:
        return code
    place = min(
        [first.lineno, *(x.lineno for x in getattr(first, "decorator_list", ()))]
    )
    lines = code.split("\n")
    if first.col_offset:
        # It shares its line with what has to stay first.
        line = lines[place - 1].encode()
        start, rest = line[: first.col_offset], line[first.col_offset :]
        lines[place - 1] = (start + "; ".join([*missing, ""]).encode() + rest).decode()
    else:
        lines[place - 1 : place - 1] = missing
    return "\n".join(lines)


def split_rows(text, most=None):
    """(the separator, the rows as pandas would get them) of a text table; None without one.

    The separator is the one that splits the most of the first rows alike: titles above the
    table hold none.
    """
    found = []
    for mark in ";\t,":
        rows = list(
            islice(
                csv.reader(io.StringIO(text, newline=""), delimiter=mark), FIRST_ROWS
            )
        )
        widths = Counter(len(row) for row in rows if len(row) > 1)
        if widths:
            width, count = widths.most_common(1)[0]
            found.append((count, width, mark))
    if not found:
        return None
    mark = max(found, key=lambda item: item[:2])[2]
    return mark, list(
        islice(csv.reader(io.StringIO(text, newline=""), delimiter=mark), most)
    )


def sheets_of(content, most_rows=None):
    """[(sheet name, its rows)] of a workbook; None when it is too large to read here."""
    if len(content) > MOST_BYTES:
        return None
    import openpyxl

    book = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    found, left = [], MOST_CELLS
    try:
        for sheet in book.worksheets:
            rows = []
            for row in sheet.iter_rows(max_row=most_rows, values_only=True):
                left -= len(row)
                if left < 0:
                    return None
                rows.append(list(row))
            found.append((sheet.title, rows))
    finally:
        book.close()
    return found


def is_number(value):
    """Whether a cell or a constant is a number, not a truth value."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def written_numbers(text):
    """The numbers of a text, in every way each can be read, "1,2,3" also as a list."""
    found = set()
    for digits, scale, tail in WRITTEN.findall(text):
        size = SPOKEN_SCALES.get(scale.lower(), 1)
        for plain in (
            digits.replace(",", ""),
            digits.replace(".", "").replace(",", "."),
            *digits.split(","),
        ):
            try:
                value = float(plain)
            except ValueError:
                continue
            found |= {value, (value + float(f"0.{tail or 0}")) * size}
    return found


def as_number(cell, group):
    """A cell with the number it holds when ``group`` parts its thousands, else as it is."""
    item = bare(cell.strip()) if isinstance(cell, str) else None
    if item is None:
        return None if cell == "" else cell
    try:
        return float(item[0].replace(group, "").replace(",", "."))
    except ValueError:
        return cell


def table_figures(rows):
    """(the numbers of a table and those that follow from it, the sum of each column).

    For each column, and for the totals of the rows, the sum, with and without the last row,
    which may be the total itself, the mean, the share of each value, and the sums of the rows
    that share a label; of each label the number of its rows.
    """
    found, sums = set(), []
    rows = [
        [
            sum(map(float, numbers))
            if (numbers := [*filter(is_number, row)])
            else None,
            *row,
        ]
        for row in rows
    ]
    columns = [
        {
            n: row[at]
            for n, row in enumerate(rows)
            if at < len(row) and row[at] is not None
        }
        for at in range(max(map(len, rows), default=0))
    ]
    labels = [
        {n: cell for n, cell in column.items() if isinstance(cell, str)}
        for column in columns
    ]
    labels = [names for names in labels if len(set(names.values())) < len(names)]

    def add(values, parts):
        """Take in a column with what follows from it."""
        found.update(parts)
        for some in (values, values[:-1]):
            total, count = sum(some), len(some)
            found.update({total, count, total / count if count else 0})
            found.update(100 * part / total for part in parts if total)

    for names in labels:
        counts = [float(count) for count in Counter(names.values()).values()]
        add(counts, counts)
    for column in columns:
        numbers = {n: float(cell) for n, cell in column.items() if is_number(cell)}
        values = list(numbers.values())
        sums.append(sum(values))
        if not values:
            continue
        groups = {}
        for at, names in enumerate(labels):
            for n, name in names.items():
                groups[at, name] = groups.get((at, name), 0) + numbers.get(n, 0)
        add(values, {*values, *groups.values()})
    return found, sums


def known_figures(inputs, texts):
    """The numbers of the turn's files and texts, sorted; None when a file is not read whole."""
    found, tables = {0.0}, []
    for name, content in inputs:
        suffix = name.rsplit(".", 1)[-1].lower()
        if suffix == "xlsx":
            sheets = sheets_of(content)
            if sheets is None:
                return None
            tables += [rows for _, rows in sheets]
            continue
        text = decoded(content) if len(content) <= MOST_BYTES else None
        if text is None:
            return None
        texts = (*texts, text)
        if suffix in TABLE_SUFFIXES and (split := split_rows(text)):
            if sum(map(len, split[1])) > MOST_CELLS:
                return None
            tables.append(split[1])
    for text in texts:
        found |= written_numbers(str(text))
    # A number like "1.234" reads in two ways, so every table is read in both.
    for group in ".,":
        totals = []
        for rows in tables:
            rows = [[as_number(cell, group) for cell in row] for row in rows]
            figures, sums = table_figures(rows)
            found |= figures
            totals.append(sums)
        # The sums of several files are a table of their own.
        found |= table_figures([row[1:] for row in totals])[0]
    return sorted({abs(float(value)) for value in found})


def stands(value, known):
    """Whether a typed figure is a known number, as rounded and scaled as it was typed."""
    value = abs(value)
    digits = f"{value:.12f}".rstrip("0")
    places = len(digits.partition(".")[2])
    near = 0.5 * 10**-places
    if not places:
        whole = str(int(value))
        round_to = 10 ** (len(whole) - len(whole.rstrip("0")))
        near = max(near, min(round_to / 2, value * 0.005))
    for scale in SCALES:
        reach = near * scale * (1 + 1e-9) + 1e-9
        at = bisect_left(known, value * scale - reach)
        if at < len(known) and known[at] <= value * scale + reach:
            return True
    return False


def evenly_spaced(values):
    """Whether numbers go up in equal steps: positions, years, the marks of an axis."""
    steps = [after - value for value, after in zip(values, values[1:])]
    return max(steps) - min(steps) <= 1e-9 * max(1.0, *map(abs, values))


def typed_series(code):
    """The lists of figures a program holds as written; those of its layout are left out."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return []
    found, inner = [], set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            # A table as text, for io.StringIO.
            split = split_rows(node.value) if node.value.count("\n") > 1 else None
            if split:
                rows = [[as_number(cell, ",") for cell in row] for row in split[1]]
                found += map(list, zip_longest(*rows))
            continue
        if not isinstance(node, (ast.List, ast.Tuple, ast.Dict)):
            continue
        # A tuple in a list is a row of it, not a series.
        inner.update(map(id, ast.iter_child_nodes(node)))
        if isinstance(node, ast.Tuple) and id(node) in inner:
            continue
        try:
            value = ast.literal_eval(node)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            continue
        if isinstance(value, dict):
            found.append(list(value.values()))
        elif value and all(isinstance(row, (list, tuple)) for row in value):
            found += map(list, zip(*value))
        elif value and all(isinstance(row, dict) for row in value):
            found += [[row.get(key) for row in value] for key in value[0]]
        else:
            found.append(value)
    series = [[float(x) for x in values if is_number(x)] for values in found]
    return [
        values
        for values in series
        if len(values) >= FEW_FIGURES
        and max(map(abs, values)) > 1
        and not evenly_spaced(values)
    ]


def strange_figures(code, inputs, texts):
    """The figures of a program that stand nowhere in the turn, in order; () when all do.

    A list whose one odd figure completes a known total ("Khác") counts as known. Beside a
    known list nothing is judged: colours, widths and years look like a second series. Small
    whole numbers stand in every file, so a list of them says nothing.
    """
    try:
        series = typed_series(code)
        known = known_figures(inputs, texts) if series else None
        if known is None:
            return ()
        odd = []
        for values in series:
            strange = [value for value in values if not stands(value, known)]
            if len(strange) == 1 and stands(sum(values), known):
                strange = []
            if not strange and any(x > 99 or x % 1 for x in map(abs, values)):
                return ()
            odd += strange
        return tuple(dict.fromkeys(odd))
    except Exception:
        # A file that cannot be read, or a number too large, settles nothing.
        return ()


def copied_whole(line, typed_in):
    """Whether a column was copied from its first to its last figure, its total or not."""
    missing = line - typed_in
    if missing.total() != 1:
        return not missing
    (total,) = missing
    return math.isclose(2 * total, sum(line.elements()), rel_tol=1e-9)


def retyped_rows(code, inputs, typed=()):
    """How many cells of the files a program holds as one typed list; 0 below ``MANY_ROWS``.

    The model copied a table of 40 people out of its context, where six rows were missing, and
    the program counted what was left (live 2027-01-02). ``typed`` are the user's own messages:
    a list that stands there is theirs.
    """
    try:
        given = {
            as_number(word, group)
            for text in typed
            for word in re.findall(r"\d[\d.,]*\d|\d", str(text or ""))
            for group in ".,"
        }
        series = [
            values
            for values in typed_series(code)
            if len(values) >= MANY_ROWS and not given.issuperset(values)
        ]
        if not series:
            return 0
        cells, lines = set(), []
        for name, content in inputs:
            suffix = name.rsplit(".", 1)[-1].lower()
            if suffix == "xlsx":
                tables = [rows for _, rows in sheets_of(content) or ()]
            else:
                small = suffix in TABLE_SUFFIXES and len(content) <= MOST_BYTES
                text = decoded(content) if small else None
                split = split_rows(text) if text else None
                # A file of 20 MB held the turn for 15 seconds.
                small = split and sum(map(len, split[1])) <= MOST_CELLS
                tables = [split[1]] if small else []
            for rows in tables:
                for group in ".,":
                    cells |= {as_number(cell, group) for row in rows for cell in row}
                    lines += [
                        Counter(float(n) for n in numbers if is_number(n))
                        for line in (*zip_longest(*rows, fillvalue=""), *rows)
                        if (numbers := [as_number(cell, group) for cell in line])
                    ]
        most = 0
        for values in series:
            typed_in = Counter(map(float, values))
            if not any(
                line.total() >= MANY_ROWS and copied_whole(line, typed_in)
                for line in lines
            ):
                most = max(most, sum(value in cells for value in values))
        return most if most >= MANY_ROWS else 0
    except Exception:
        return 0


def opening_note(inputs):
    """How a failed program that opened no file reads the tables of the turn."""
    calls = []
    for name, content in inputs:
        try:
            calls += [f"{call})" for call, _ in first_tables(name, content)]
        except Exception:
            continue
    if not calls:
        return []
    return [
        "Nothing was opened: a program cannot call file.read_range or any other tool, and the "
        "rows in the conversation may be incomplete, so do not type them in. Read the files "
        f"with {'; '.join(calls[:NOTE_CALLS])}."
    ]


def quoted(name):
    """A name of the user's file on one line, with its signs escaped."""
    return json.dumps(name, ensure_ascii=False)


def header_under_titles(rows):
    """(the place of the header row, its cells) of a table that starts lower down, or None.

    A title fills one cell of its row; the header is the first row about as full as the table.
    """
    words = [
        ["" if cell is None else " ".join(str(cell).split()) for cell in row]
        for row in rows
    ]
    filled = [sum(map(bool, row)) for row in words]
    most = max(filled, default=0)
    place = next((n for n, count in enumerate(filled) if count * 2 > most), 0)
    table = [row for row in words[place:] if any(row)]
    if not place or most < 2 or len(table) < 2 or not has_header(table):
        return None
    return place, rows[place]


def column_name(cell):
    """A column as a program must write it, or None: pandas keeps the spaces, breaks and
    numbers of a header as they stand in the file."""
    if is_number(cell):
        return str(int(cell)) if cell == int(cell) else repr(cell)
    if isinstance(cell, str) and cell.strip() and len(cell) <= NAME_CHARS:
        return quoted(cell)
    return None


def first_tables(name, content):
    """[(how pandas reads a table of the file, its first rows)]."""
    suffix = name.rsplit(".", 1)[-1].lower()
    if suffix == "xlsx":
        return [
            (f"pd.read_excel({quoted(name)}, sheet_name={quoted(title)}", rows)
            for title, rows in sheets_of(content, TITLE_ROWS) or ()
        ]
    text = decoded(content) if suffix in TABLE_SUFFIXES else None
    split = split_rows(text, TITLE_ROWS) if text else None
    if split is None:
        return []
    mark = "" if split[0] == "," else f", sep={quoted(split[0])}"
    if mark and any(
        DECIMAL_COMMA.fullmatch(cell.strip()) for row in split[1] for cell in row
    ):
        mark += ', decimal=","'
    return [(f"pd.read_csv({quoted(name)}{mark}", split[1])]


def separated_note(name, content, call):
    """What a failed program is told of a text table that ``csv`` does not read by default.

    A file with semicolons, as Excel writes it here, gave KeyError for its own column.
    """
    text = decoded(content)
    split = split_rows(text, TITLE_ROWS) if text else None
    if split is None or not has_header(split[1]):
        return None
    if split[0] == "," and not content.startswith(codecs.BOM_UTF8):
        return None
    columns = [title for cell in split[1][0] if (title := column_name(cell))]
    decimals = ""
    if "decimal=" in call:
        decimals = ', and numbers need float(text.replace(",", "."))'
    return (
        f"Separator: the columns of {quoted(name)} are separated by {quoted(split[0])}. Read it "
        f'with {call}). The csv module needs open({quoted(name)}, encoding="utf-8-sig") and '
        f"delimiter={quoted(split[0])}{decimals}. Columns: {', '.join(columns[:NOTE_COLUMNS])}."
    )


def unsaved_results(name, content):
    """The formula cells of a workbook that hold no result, such as 'Chi phí'!C8, E3:E7, or "".

    An edited copy keeps none until Excel saves it: a pie chart failed on the empty total of
    its own column (2026-12-31).
    """
    if not name.lower().endswith(".xlsx") or len(content) > MOST_BYTES:
        return ""
    import openpyxl

    books = [
        openpyxl.load_workbook(io.BytesIO(content), data_only=results)
        for results in (False, True)
    ]
    told = []
    for sheet in books[0].worksheets:
        if sheet.max_row * sheet.max_column > MOST_CELLS:
            continue
        ranges = []
        for column in sheet.iter_cols():
            first = last = None
            for cell in (*column, None):
                empty = (
                    cell is not None
                    and cell.data_type == "f"
                    and books[1][sheet.title][cell.coordinate].value is None
                )
                if empty:
                    first, last = first or cell, cell
                elif first:
                    ranges.append(
                        first.coordinate
                        + (f":{last.coordinate}" if last is not first else "")
                    )
                    first = None
        if ranges:
            more = ", …" if ranges[NOTE_RANGES:] else ""
            told.append(
                f"{quoted(sheet.title)} {', '.join(ranges[:NOTE_RANGES])}{more}"
            )
    return "; ".join(told[:NOTE_TABLES])


def header_notes(inputs):
    """What a failed program is told of the tables it may have read in the wrong way."""
    notes = []
    for name, content in inputs:
        try:
            tables = first_tables(name, content)
        except Exception:
            continue
        for call, rows in tables:
            if len(notes) == NOTE_TABLES:
                continue
            if (found := header_under_titles(rows)) is None:
                if call.startswith("pd.read_csv") and (
                    note := separated_note(name, content, call)
                ):
                    notes.append(note)
                continue
            place, header = found
            # pandas does not count the empty lines of a CSV file.
            above = sum(
                call.startswith("pd.read_excel")
                or len(row) > 1
                or any(map(str.strip, row))
                for row in rows[:place]
            )
            columns = [title for cell in header if (title := column_name(cell))]
            notes.append(
                f"Header row: the table in {quoted(name)} has a title above it; its column "
                f"names are in row {place + 1}. Read it with {call}, header={above}). "
                f"Columns: {', '.join(columns[:NOTE_COLUMNS])}."
            )
        try:
            empty = unsaved_results(name, content)
        except Exception:
            empty = ""
        if empty:
            notes.append(
                f"No saved results: pandas reads these formula cells of {quoted(name)} as "
                f"empty (NaN): {empty}. Leave out the rows of totals, and work out in the "
                "program what else is needed."
            )
    return notes


def written_lines(code):
    """The lines of the texts a program holds: printed, they are its own and no file's."""
    try:
        tree = ast.parse(code) if isinstance(code, str) else None
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        tree = None
    if tree is None:
        return frozenset()
    return frozenset(
        line.strip()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        for line in node.value.split("\n")
        if line.strip()
    )
