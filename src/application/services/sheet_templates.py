"""Templates of Excel workbooks: load them, check them and write the workbook (ADR-237).

A template (configs/sheet_templates/*.json) is data: its sheets, their columns, the rows that
are always there and the formulas, written with names instead of cells. CORE only copies in what
the user gave; the host places every cell, so a formula can not point at the wrong column.

Names in a formula, always in braces:
- ``{sl}`` the cell of column ``sl`` in the same row, ``{sl:prev}`` the one above it;
- ``{sl:all}`` the whole column, ``{sl:up}`` the column down to this row;
- ``{sl:sum}`` its cell in the first row of totals, ``{sl@t1}`` its cell in the row ``t1``;
- ``{$lai}`` an input above the table, ``{#}`` the number of the row;
- ``[110]`` the cell of row ``110`` in the same column.
A sheet id and "!" before the name reads another sheet: ``{nhap!sl:all}``, ``[kq!60]``.

Pure functions: no store and no other I/O than reading the library once.
"""

from __future__ import annotations

import functools
import json
import logging
import math
import re
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from src.application.services import document_templates, editions
from src.application.services.document_templates import supported_date
from src.application.services.file_claim_guard import fold
from src.application.services.office_plan_contract import column_letters
from src.application.services.vietnamese_money import AMOUNT, amounts

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[3] / "configs/sheet_templates"
# The number format and the width of each kind of column.
KINDS = {
    "text": (None, 24),
    "short": (None, 12),
    "choice": (None, 14),
    "index": ("0", 6),
    "int": ("#,##0", 10),
    "number": ("#,##0.00", 11),
    "money": ("#,##0", 16),
    "percent": ("0%", 10),
    "rate": ("0.00%", 11),
    "date": ("dd/mm/yyyy", 12),
}
TEXTS = ("text", "short", "choice")
COLORS = ("red", "yellow", "green", "gray")
MOST_ROWS, MOST_GIVEN = 400, 60
TEXT_CHARS = 200
TOTAL_FILL, SECTION_FILL, INPUT_FILL = "F2F2F2", "EAF1FB", "FFF9E5"
CHART_ROWS = 17
FIRST_DAY = date(1899, 12, 30)
TOKEN = re.compile(
    r"\{(?:(?P<sheet>\w+)!)?(?P<name>#|\$?\w+)"
    r"(?::(?P<part>all|up|prev|sum))?(?:@(?P<code>\w+))?\}"
    r"|\[(?:(?P<other>\w+)!)?(?P<row>\w+)\]"
)
TEMPLATE_KEYS = {"id", "name", "group", "use", "editions", "sheets", "basis", "check"}
SHEET_KEYS = {
    "id",
    "name",
    "title",
    "unit",
    "period",
    "form",
    "inputs",
    "columns",
    "rows",
    "totals",
    "notes",
    "signs",
    "charts",
    "marks",
}
COLUMN_KEYS = {
    "yearly",
    "months",
    "until",
    "like",
    "key",
    "title",
    "kind",
    "group",
    "width",
    "formula",
    "first",
    "when",
    "total",
    "options",
    "write",
    "ask",
    "by_row",
    "hint",
}
INPUT_KEYS = {
    "key",
    "label",
    "kind",
    "value",
    "formula",
    "when",
    "ask",
    "hint",
    "yearly",
    "months",
}
ROW_KEYS = {"id", "cells", "sum", "bold", "section"}


class SheetTemplateError(ValueError):
    """A template that does not follow the format."""


def require(condition, message):
    """Raise when a template breaks a rule of the format."""
    if not condition:
        raise SheetTemplateError(message)


def check_sheet(sheet, where):
    """The names, kinds and lists of one sheet; the formulas are checked when it is written."""
    require(set(sheet) <= SHEET_KEYS, f"{where}: {set(sheet) - SHEET_KEYS}")
    for key in ("id", "name", "columns", "rows"):
        require(sheet.get(key), f"{where}: no {key}")
    names = [column["key"] for column in sheet["columns"]]
    names += ["$" + item["key"] for item in sheet.get("inputs", ())]
    require(len(set(names)) == len(names), f"{where}: a key is there twice")
    for column in sheet["columns"]:
        spot = f"{where}.{column['key']}"
        require(set(column) <= COLUMN_KEYS, f"{spot}: {set(column) - COLUMN_KEYS}")
        require(column.get("kind", "text") in KINDS, f"{spot}: kind")
        if column.get("kind") == "choice":
            options = column.get("options")
            require(options and len(",".join(options)) <= 250, f"{spot}: options")
    for item in sheet.get("inputs", ()):
        spot = f"{where}.${item['key']}"
        require(set(item) <= INPUT_KEYS, f"{spot}: {set(item) - INPUT_KEYS}")
        require(item.get("kind", "text") in KINDS, f"{spot}: kind")
    rows = sheet["rows"]
    require(
        len(set(rows) & {"open", "fixed", "count"}) == 1, f"{where}: one kind of rows"
    )
    codes = [row.get("id") for row in rows.get("fixed", ())]
    for row in rows.get("fixed", ()):
        require(set(row) <= ROW_KEYS, f"{where}: {set(row) - ROW_KEYS}")
        require(
            set(row.get("cells", ())) <= set(names), f"{where}: a cell of no column"
        )
    codes = [code for code in codes if code]
    require(len(set(codes)) == len(codes), f"{where}: a row id is there twice")
    for mark in sheet.get("marks", ()):
        require(mark["color"] in COLORS, f"{where}: color of a mark")


def check_template(template, source):
    """Check one template, then write it empty: every name in its formulas must exist."""
    where = f"{source}:{template.get('id')}"
    require(set(template) <= TEMPLATE_KEYS, f"{where}: {set(template) - TEMPLATE_KEYS}")
    for key in ("id", "name", "group", "use", "editions", "sheets"):
        require(template.get(key), f"{where}: no {key}")
    require(editions.sound(template["editions"]), f"{where}: editions")
    for sheet in template["sheets"]:
        check_sheet(sheet, f"{where}.{sheet.get('id')}")
    ids = [sheet["id"] for sheet in template["sheets"]]
    require(len(set(ids)) == len(ids), f"{where}: a sheet id is there twice")
    workbook(template, {})


@functools.lru_cache(maxsize=2)
def library(root=ROOT):
    """Load and check every template once; the order is that of the files."""
    templates = {}
    for path in sorted(Path(root).glob("*.json")):
        for template in json.loads(path.read_text(encoding="utf-8"))["templates"]:
            check_template(template, path.name)
            require(template["id"] not in templates, f"duplicate {template['id']}")
            templates[template["id"]] = template
    LOGGER.info("sheet_templates_loaded count=%d", len(templates))
    return templates


# ---------------------------------------------------------------------------------------------
# What CORE fills in.


def asked_inputs(sheet):
    """The inputs a user may give."""
    return [
        item
        for item in sheet.get("inputs", ())
        if "formula" not in item and item.get("ask", True)
    ]


def asked_columns(sheet):
    """The columns a user may give: not the calculated ones and not the row numbers."""
    return [
        column
        for column in sheet["columns"]
        if not column.get("formula")
        and column.get("kind") != "index"
        and column.get("ask", True)
    ]


def strict(properties):
    """An object with exactly these keys."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


def answer_columns(sheet):
    """The columns CORE answers: a number of days may also be given by its last day."""
    columns = []
    for column in asked_columns(sheet):
        columns.append(column)
        if column.get("until"):
            columns.append(
                {
                    "key": f"{column['key']}_den",
                    "title": "Ngày cuối",
                    "kind": "date",
                    "hint": "the last day, when the user gives it",
                }
            )
    return columns


def name_column(sheet):
    """The text column that says what a row is about, or None for printed rows."""
    if "open" not in sheet["rows"]:
        return None
    texts = (
        c for c in asked_columns(sheet) if c.get("kind", "text") in ("text", "short")
    )
    return next(texts, None)


def value_schema(field, named=False):
    """A value of one column or input, or null.

    Measured 2026-12-28: CORE left null what a row is about ("FPT") and the group of an expense.
    Neither may be null now: an empty text still says that the user named nothing, and a list
    with "Khác" has a choice for everything.
    """
    kind = field.get("kind", "text")
    if kind == "choice":
        options = field["options"]
        sure = field.get("write") and "Khác" in options
        return {"enum": [*options, *([] if sure else [None])]}
    if named:
        return {"type": "string", "maxLength": TEXT_CHARS}
    if kind in ("text", "short", "date"):
        shape = {"type": "string", "maxLength": 12 if kind == "date" else TEXT_CHARS}
    else:
        shape = {"type": "number"}
    return {"anyOf": [shape, {"type": "null"}]}


def fixed_ids(sheet):
    """The ids of the rows a user can fill in."""
    return [
        row["id"]
        for row in sheet["rows"].get("fixed", ())
        if row.get("id") and not row.get("section") and not row.get("sum")
    ]


def schema(template):
    """The answer CORE gives for this template."""
    text = {"type": "string", "maxLength": TEXT_CHARS}
    parts = {}
    for sheet in template["sheets"]:
        part = {}
        if inputs := asked_inputs(sheet):
            part["inputs"] = strict({i["key"]: value_schema(i) for i in inputs})
        name = name_column(sheet)
        columns = {c["key"]: value_schema(c, c is name) for c in answer_columns(sheet)}
        ids = fixed_ids(sheet)
        if columns and "count" not in sheet["rows"]:
            if "fixed" in sheet["rows"]:
                columns = {"row": {"enum": ids}, **columns} if ids else None
            if columns and "open" in sheet["rows"]:
                part["size"] = {"anyOf": [{"type": "integer"}, {"type": "null"}]}
            if columns:
                part["rows"] = {
                    "type": "array",
                    "maxItems": MOST_GIVEN,
                    "items": strict(columns),
                }
        if part:
            parts[sheet["id"]] = strict(part)
    return strict(
        {"title": text, "unit": text, "period": text, "sheets": strict(parts)}
    )


def described(field, title, names_row=False):
    """One line that tells CORE what a column or an input holds."""
    kind = field.get("kind", "text")
    notes = [
        "what the row is about, empty only when the user names nothing"
    ] * names_row
    if kind == "date":
        notes.append("dd/mm/yyyy")
    if kind in ("percent", "rate"):
        notes.append("10 means 10%")
    if kind == "money":
        notes.append("whole dong")
    if field.get("write"):
        notes.append("you may suggest it")
    if field.get("hint"):
        notes.append(field["hint"])
    return f"{field['key']}: {title}" + (f" ({'; '.join(notes)})" if notes else "")


TASK = (
    "Host task: fill in the Excel template “{name}” for the user request below. The host draws "
    "the tables and writes every formula and total; you only copy in what the user gave. Reply "
    "with one JSON object.\n"
    "title: a short file name in the user's language, written like an ordinary sentence.\n"
    "unit: the company, school or group the user names, or an empty string.\n"
    "period: the day, month, quarter, term or year the sheet is for, such as “Tháng 12 năm "
    "2026”, when the user names one, or an empty string.\n"
    "A number, a date or a name is null unless the user gave it: never estimate and never make "
    "one up, an empty cell waits for the user. '65.000' in Vietnamese is 65000, '1,2 triệu' "
    "is 1200000.\n"
    "rows: one for each person, thing or event the user lists, in their order; an empty list "
    "when the user lists none.\n"
    "A row never holds a total: the host adds those. What you suggest names no person, no price "
    "and no place of departure the user has not given.\n"
    "Each fact of the user goes into one column only, the one that fits best; the other "
    "columns stay null.\n"
    "size: how many rows the user needs, such as 40 for a class of 40 pupils, else null.\n"
)


def suggested_rows(sheet):
    """How many rows CORE may think up when the user lists none."""
    return sheet["rows"].get("suggest", 0)


def instructions(template):
    """The task CORE reads for this template, without the request."""
    lines = [TASK.format(name=template["name"])]
    for sheet in template["sheets"]:
        inputs, columns = asked_inputs(sheet), asked_columns(sheet)
        if not inputs and (not columns or "count" in sheet["rows"]):
            continue
        lines.append(f"Sheet {sheet['id']} (“{sheet['name']}”):")
        if inputs:
            lines.append(
                "  inputs: "
                + "; ".join(described(item, item["label"]) for item in inputs)
            )
        if columns and "count" not in sheet["rows"]:
            name = name_column(sheet)
            lines.append(
                "  rows: "
                + "; ".join(
                    described(c, c["title"], c is name) for c in answer_columns(sheet)
                )
            )
        if ids := fixed_ids(sheet):
            names = {
                row["id"]: next(iter(row.get("cells", {}).values()), row["id"])
                for row in sheet["rows"]["fixed"]
                if row.get("id") in ids
            }
            lines.append(
                "  These rows are printed already. Answer only the ones the user gives "
                "something for, by id: "
                + "; ".join(f"{key} = {name}" for key, name in names.items())
            )
        elif count := suggested_rows(sheet):
            lines.append(
                f"  When the user lists none, suggest {count} usual rows for their subject, "
                "with only the columns you may suggest."
            )
    return "\n".join(lines)


def overfull(template, raw):
    """Whether the answer ran into the most rows it may hold."""
    parts = [raw["sheets"].get(sheet["id"]) or {} for sheet in template["sheets"]]
    return any(len(part.get("rows", ())) >= MOST_GIVEN for part in parts)


# Words a period is written with, whatever the user typed ("12/2026").
PERIOD_WORDS = set("thang nam quy tuan ngay tu den hoc ky dau cuoi".split())
SPANS = {"ngay": 1, "tuan": 7, "thang": 31}
LONGEST_SPAN = 400
NOTHING = {"n/a", "na", "null", "none", "-", "--", "không có", "chưa có", "chưa rõ"}
TOTAL_ROW = re.compile(
    r"(?:tong|cong)(?: cong| so| chi phi| tien| kinh phi| thu| chi)*"
)


def plain_words(text):
    """The words of a text without accents, capitals and punctuation."""
    return re.findall(r"\w+", " ".join(document_templates.plain_words(text)))


DEPARTURE = re.compile(
    r"\btừ ((?:TP\.? ?|Tp\.? ?|thành phố )?[A-ZĐ][\w.]*(?: [A-ZĐ][\w.]*)*)"
)


def spans(source):
    """The most days the user's own words reach past a day they named ("3 ngày 2 đêm")."""
    words = " ".join(plain_words(source))
    found = re.findall(r"(\d{1,3}) (ngay|tuan|thang)\b", words)
    days = [int(number) * SPANS[unit] for number, unit in found]
    if re.search(r"\btuan (?:tu |bat dau )?(?:ngay )?\d{1,2} \d{1,2}\b", words):
        # "tuần từ 4/1/2027" names the first day of one week.
        days.append(SPANS["tuan"])
    return min(LONGEST_SPAN, max(days, default=0))


def in_months(source):
    """The months of the years the user speaks of: "5 năm" is a loan of 60 months."""
    words = " ".join(plain_words(source))
    return {12.0 * int(years) for years in re.findall(r"\b(\d{1,2}) nam\b", words)}


LARGE_UNITS = {
    f"{scale}{tail}"
    for scale in ("nghin", "ngan", "trieu", "ty")
    for tail in ("", " dong", " vnd")
}
DEADLINE = r"(?:truoc|han|het|xong|den|toi|cham nhat|deadline)"
TIMES = re.compile(r"\b(thang|quy|tuan|ngay|ky|nam hoc|dot) (\d{1,2})\b")
TITLE_TIME = re.compile(
    r"(?:\s*[-–,(])?\s*\b(?P<time>(?:(?:tuần|ngày)\s)?\d{1,2}/\d{1,2}/\d{4}|(?:tháng|quý)\s\d{1,2}(?:(?:\snăm\s|/|\s)\d{4})?|năm\s\d{4})\b\)?",
    re.IGNORECASE,
)
ROMAN = {"1": "i", "2": "ii", "3": "iii", "4": "iv"}
MONTHLY = re.compile(
    r"(\d+(?:[.,]\d+)?) ?% ?(?:/|(?:mot|moi|hang|theo|cho mot) )? ?thang\b"
)


def monthly_rates(source):
    """The percentages the user gives for a month ("lãi 1,5% mỗi tháng")."""
    text = fold(source)
    return {float(rate.replace(",", ".")) for rate in MONTHLY.findall(text)}


def counted(value, source):
    """Whether each figure of a text counts what it counts for the user ("3 đêm")."""
    said = f" {source} "
    pairs = re.findall(r"\b(\d+) ([a-z]+)", " ".join(plain_words(value)))
    if not all(f" {number} {word} " in said for number, word in pairs):
        return False
    # "Hộ 5" is made up when the user only speaks of "tổ 5".
    for word, number in re.findall(
        r"\b([a-z]+) (\d+)\b(?! [a-z])", " ".join(plain_words(value))
    ):
        before = re.findall(rf"(\w+) {number}\b", said)
        if word not in before and before and all(w.isalpha() for w in before):
            return False
    return True


class Cleaner:
    """Keeps what the user gave and counts what the model added of its own."""

    def __init__(self, source, given, today):
        self.source, self.today = source, today
        self.given = given | in_months(source)
        self.monthly = monthly_rates(source)
        self.reach = spans(source)
        self.said = " ".join(plain_words(source))
        self.words = set(self.said.split())
        self.dropped = 0

    def held(self, field, value):
        """The value for the cell, or None when nobody gave it."""
        kept = self._held(field, value)
        if kept is None and value not in (None, ""):
            self.dropped += 1
        return kept

    def _held(self, field, value):
        kind = field.get("kind", "text")
        if value in (None, ""):
            return None
        if kind in ("percent", "rate"):
            if field.get("yearly") and self.monthly:
                months = {rate: 12 * rate for rate in self.monthly}
                if value in months or value in months.values():
                    return round(months.get(value, value), 6) / 100
            return value / 100 if value and float(value) in self.given else None
        if kind not in ("text", "short", "choice", "date", "period"):
            if value and field.get("months") and self.only_years(value):
                return min(12 * value, field["months"])
            # CORE writes 0 for what it was not told, and an empty cell counts as 0 anyway.
            return value if value and float(value) in self.given else None
        value = " ".join(str(value).split())
        if kind == "date":
            return self.day(value)
        if kind == "period":
            return self.period(value)
        if not value or value.lower() in NOTHING:
            return None
        if not self.figures(value):
            value = " ".join(re.sub(r"\([^()]*\)", " ", value).split())
            if not value or not self.figures(value):
                return None
        if field.get("write"):
            return self.without_departure(value) or None
        return value if set(plain_words(value)) <= self.words else None

    def only_years(self, value):
        """Whether the user gives this number as years: "làm 3 năm" is no 3 months."""
        units = set(re.findall(rf"\b0?{value:g} ([a-z]+)\b", self.said))
        return "nam" in units and "thang" not in units

    def without_departure(self, value):
        """A suggested step without the town CORE thought the user leaves from."""

        def kept(match):
            return match[0] if set(plain_words(match[1])) <= self.words else ""

        return " ".join(DEPARTURE.sub(kept, value).split())

    def figures(self, value):
        """Whether every figure of a text is the user's, and counts the same thing."""
        plain = re.sub(r"(?<=\d)[.,](?=\d{3})", "", value)
        found = {int(figure) for figure in re.findall(r"\d+", plain)}
        known = {int(number) for number in self.given}
        return found <= known and (len(found) == 0 or counted(value, self.said))

    def period(self, value):
        """The time a sheet is for; the year may be the current one when only a month is said."""
        words, year = plain_words(value), str(self.today.year)
        years = [word for word in words if re.fullmatch(r"(?:19|20)\d\d", word)]
        if not set(years) <= self.words | {year, str(self.today.year + 1)}:
            return None
        if not all(w in self.words | PERIOD_WORDS for w in words if not w.isdigit()):
            return None
        named = [self.times(*pair) for pair in TIMES.findall(" ".join(words))]
        numbers = [word for word in words if word.isdigit() and word not in years]
        if len(numbers) != len(named) or not all(named):
            return None
        return value if named or set(years) & self.words else None

    def times(self, unit, number):
        """Whether the user speaks of this month, quarter or day, not only of its number."""
        number = number.lstrip("0")
        said = rf"\b{unit} 0?{number}\b"
        if (
            re.search(said, self.said)
            or unit == "quy"
            and f"quy {ROMAN.get(number)}" in self.said
        ):
            return True
        # "12/2026" and "15/1/2027" name the month without the word.
        dated = rf"(?<![\d/])(?:\d{{1,2}}[/.-])?0?{number}[/.-](?:19|20)\d\d\b"
        first = rf"(?<![\d/])0?{number}[/.-]\d{{1,2}}\b"
        shape = {"thang": dated, "ngay": first}.get(unit)
        return bool(shape and re.search(shape, self.source))

    def with_plain_unit(self, row, columns):
        """An amount stands in whole dong: "500000000" beside "Triệu đồng" is wrong."""
        large = any(type(v) in (int, float) and abs(v) >= 1000 for v in row.values())
        for column in columns:
            unit = row[column["key"]]
            if large and isinstance(unit, str) and fold(unit) in LARGE_UNITS:
                row[column["key"]] = "đồng"

    def without_repeats(self, row, columns):
        """Keep a fact in one column: CORE wrote a deadline as the first day as well."""
        for kinds in (("date",), ("text", "short")):
            seen = {}
            for column in columns:
                value = row[column["key"]]
                if column.get("kind", "text") in kinds and value is not None:
                    seen.setdefault(value, []).append(column)
            for value, places in seen.items():
                if len(places) < 2:
                    continue
                if kinds == ("date",):
                    kept = places[-1] if self.ends(value) else places[0]
                else:
                    kept = max(places, key=lambda column: column.get("width", 0))
                for column in places:
                    if column is not kept:
                        row[column["key"]] = None

    def ends(self, serial):
        """Whether the user names this day as the last one ("xong trước 20/1")."""
        day = FIRST_DAY + timedelta(days=serial)
        shown = rf"0?{day.day}(?:[/.-]| thang )0?{day.month}\b"
        return bool(
            re.search(rf"\b{DEADLINE}\b[^\d]{{0,20}}{shown}", fold(self.source))
        )

    def without_own_time(self, title):
        """A file name without the month or year CORE added to it."""

        def kept(match):
            day = re.search(r"\d+/\d+/\d+", match["time"])
            typed = day and re.search(rf"(?<!\d){day[0]}", self.source)
            return match[0] if typed or not day and self.period(match["time"]) else ""

        return " ".join(TITLE_TIME.sub(kept, title).split())

    def day(self, value):
        """The serial number Excel keeps for a date the user gave, or one in the days after it."""
        # CORE writes the day as 2026-06-01 now and then, whatever the task says.
        value = re.sub(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", r"\3/\2/\1", value)
        match = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", value)
        try:
            day = date(int(match[3]), int(match[2]), int(match[1])) if match else None
        except ValueError:
            return None
        for back in range(self.reach + 1) if day else ():
            shown = f"{day - timedelta(days=back):%d/%m/%Y}"
            if supported_date(shown, self.source, self.today):
                return (day - FIRST_DAY).days
        return None


def places(template):
    """What the sheets of a template have room for, one line each, as CORE reads it."""
    lines = []
    for sheet in template["sheets"]:
        titles = [
            " ".join(filter(None, (column.get("group"), column["title"])))
            for column in sheet["columns"]
        ]
        lines.append(f"Sheet “{sheet['name']}”. Columns: {'; '.join(titles)}.")
        if labels := [item["label"] for item in sheet.get("inputs", ())]:
            lines.append(f"  Single values: {'; '.join(labels)}.")
        names = [
            str(next(iter(row.get("cells", {}).values()), ""))
            for row in sheet["rows"].get("fixed", ())
        ]
        if names := [name for name in names if name]:
            lines.append(f"  Rows: {'; '.join(names)}.")
        summed = any(column.get("total") for column in sheet["columns"])
        totals = [total["label"] for total in sheet.get("totals", ())]
        if totals or summed:
            lines.append(f"  Lines below: {'; '.join(totals or ['Tổng cộng'])}.")
    return "\n".join(lines)


def is_total(value):
    """Whether a row only names the total the host writes under the table."""
    return isinstance(value, str) and bool(
        TOTAL_ROW.fullmatch(" ".join(plain_words(value)))
    )


def clean_values(template, raw, source, given, today, request=None):
    """The answer of CORE without the facts nobody gave: (values, how many were dropped).

    ``given`` holds every number of the user's texts. ``request`` is the user's line alone,
    where a fact said once can be counted.
    """
    request = source if request is None else request
    cleaner = Cleaner(source, {float(number) for number in given}, today)
    texts = {
        "unit": cleaner.held({"kind": "text"}, raw.get("unit")) or "",
        "period": cleaner.held({"kind": "period"}, raw.get("period")) or "",
    }
    title = cleaner.without_own_time(" ".join(str(raw["title"]).split()))
    values = {"title": title or template["name"], **texts, "sheets": {}}
    for sheet in template["sheets"]:
        part = raw["sheets"].get(sheet["id"]) or {}
        inputs = {
            item["key"]: cleaner.held(item, part["inputs"].get(item["key"]))
            for item in (asked_inputs(sheet) if "inputs" in part else ())
        }
        rows, columns = [], asked_columns(sheet)
        for row in part.get("rows", ()):
            clean = {c["key"]: cleaner.held(c, row.get(c["key"])) for c in columns}
            for column in columns:
                if column.get("until"):
                    last = row.get(f"{column['key']}_den")
                    last = cleaner.held({"kind": "date"}, last)
                    first, key = clean[column["until"]], column["key"]
                    if clean[key] is None and first and last and last >= first:
                        clean[key] = last - first + 1
            cleaner.without_repeats(clean, columns)
            cleaner.with_plain_unit(clean, columns)
            kept = [v for v in clean.values() if v is not None]
            if len(kept) == 1 and is_total(kept[0]):
                continue
            if kept:
                rows.append({"row": row["row"], **clean} if "row" in row else clean)
        size = cleaner.held({"kind": "int"}, part.get("size"))
        values["sheets"][sheet["id"]] = dict(inputs=inputs, rows=rows, size=size)
    keep_amounts_once(template, values, request)
    keep_days_once(template, values, request)
    join_names(template, values)
    return values, cleaner.dropped


def keep_amounts_once(template, values, source):
    """Leave out an amount in a later sheet that an earlier sheet already holds.

    Measured 2026-12-28: what was spent came back as the budget of the summary.
    """
    said = Counter(
        reading for match in AMOUNT.finditer(source) for reading in amounts(match[0])
    )
    used = Counter()
    for sheet in template["sheets"]:
        keys = [c["key"] for c in sheet["columns"] if c.get("kind") == "money"]
        rows, here = values["sheets"][sheet["id"]]["rows"], Counter()
        for row in rows:
            for key in keys:
                value = row.get(key)
                if value is not None and 0 < said[value] <= used[value]:
                    row[key] = None
                elif value is not None:
                    here[value] += 1
        used += here


def keep_days_once(template, values, source):
    """Leave a day the user says once in the sheet whose rows they say it of.

    Measured 2026-12-28: the day flowers were bought became the day each pupil paid.
    """
    text = fold(source)
    places = {}
    for sheet in template["sheets"]:
        days = [c["key"] for c in sheet["columns"] if c.get("kind") == "date"]
        name = name_column(sheet)
        for row in values["sheets"][sheet["id"]]["rows"]:
            for key in days:
                if row.get(key) is not None:
                    called = fold(row.get(name["key"]) or "") if name else ""
                    spot = (sheet["id"], called, row, key)
                    places.setdefault(row[key], []).append(spot)
    for serial, spots in places.items():
        day = FIRST_DAY + timedelta(days=serial)
        said = list(
            re.finditer(rf"\b0?{day.day}(?:[/.-]| thang )0?{day.month}\b", text)
        )
        if len({spot[0] for spot in spots}) < 2 or len(said) != 1:
            continue

        def away(spot):
            """How far the row is named from the day."""
            found = [m.start() for m in re.finditer(re.escape(spot[1]), text)]
            gaps = [abs(at - said[0].start()) for at in found if spot[1]]
            return min(gaps, default=len(text))

        nearest = min(spots, key=away)[0]
        for sheet_id, _, row, key in spots:
            if sheet_id != nearest:
                row[key] = None


def join_names(template, values):
    """Write a name the way the sheet writes it that a formula looks it up in.

    "Gạo ST25" received and "Gạo" in stock would never meet.
    """
    for sheet in template["sheets"]:
        for column in sheet["columns"]:
            if not column.get("like"):
                continue
            other, key = column["like"].split("!")
            names = [row.get(key) for row in values["sheets"][other]["rows"]]
            names = {name: set(plain_words(name)) for name in names if name}
            for row in values["sheets"][sheet["id"]]["rows"]:
                name = row.get(column["key"])
                if not name or name in names:
                    continue
                words = set(plain_words(name))
                near = [n for n, own in names.items() if own <= words or words <= own]
                if len(near) == 1:
                    row[column["key"]] = near[0]


# ---------------------------------------------------------------------------------------------
# Writing the workbook.


def quoted(name):
    """A sheet name as formulas write it."""
    return "'" + name.replace("'", "''") + "'!"


def fixed_height(text, width, bold=False):
    """Points for a cell whose text wraps in ``width`` characters."""
    room = max(3.0, width - (3 if bold else 2))
    lines = sum(max(1, math.ceil(len(line) / room)) for line in str(text).split("\n"))
    return 15.0 * lines + 3


class Page:
    """Where everything on one sheet stands, before a formula is written."""

    def __init__(self, sheet, values):
        part = (values.get("sheets") or {}).get(sheet["id"]) or {}
        self.sheet, self.given = sheet, part.get("inputs") or {}
        self.columns = sheet["columns"]
        self.letters = {
            column["key"]: column_letters(place)
            for place, column in enumerate(self.columns, 1)
        }
        self.widths = [
            float(c.get("width") or KINDS[c.get("kind", "text")][1])
            for c in self.columns
        ]
        self.wide = len(self.columns)
        self.unit, self.period = values.get("unit"), values.get("period")
        self.items = list(sheet.get("inputs", ()))
        self.rows = self.data_rows(part.get("rows") or [], part.get("size"))
        self.place()

    def data_rows(self, given, size=None):
        """The rows of the table: the printed ones, or the user's and some empty ones."""
        rules = self.sheet["rows"]
        if "fixed" in rules:
            filled = {}
            for row in given:
                filled.setdefault(row["row"], {}).update(
                    {k: v for k, v in row.items() if k != "row" and v is not None}
                )
            return [
                dict(
                    row,
                    cells={**row.get("cells", {}), **filled.get(row.get("id"), {})},
                )
                for row in rules["fixed"]
            ]
        if "count" in rules:
            item = next(i for i in self.items if i["key"] == rules["count"])
            count = self.given.get(item["key"]) or item.get("value") or rules["else"]
            count = int(max(1, min(count, rules.get("most", MOST_ROWS))))
            # The user may ask for more periods later: the formulas stay empty past the end.
            return [{} for _ in range(count)]
        # Two spare rows under the user's own, none under a list that is exactly as long.
        wanted = len(given) + 2 if given else rules["open"]
        if given and rules.get("keep"):
            wanted = max(wanted, rules["open"])
        if size and size >= len(given):
            wanted = int(size)
        rows = [{"cells": row} for row in given[:MOST_ROWS]]
        return rows + [{} for _ in range(min(wanted, MOST_ROWS) - len(rows))]

    def place(self):
        """Give every part of the page its rows."""
        sheet, row = self.sheet, 1
        self.banners = []
        if sheet.get("unit"):
            named = f"Đơn vị: {self.unit}" if self.unit else "Đơn vị: " + "." * 30
            self.banners.append((row, "unit", named))
            row += 1
        if sheet.get("title"):
            self.banners.append((row, "title", sheet["title"]))
            row += 1
        period = self.period if sheet.get("period") else ""
        if period or sheet.get("period"):
            self.banners.append((row, "line", period or sheet["period"]))
            row += 1
        if sheet.get("form"):
            self.banners.append((row, "line", sheet["form"]))
            row += 1
        row += bool(self.banners)
        self.place_inputs(row)
        row += len(self.items) + bool(self.items)
        self.grouped = any(column.get("group") for column in self.columns)
        self.header = (row, row + self.grouped)
        self.first = self.header[1] + 1
        self.last = self.first + len(self.rows) - 1
        self.codes = {
            r["id"]: self.first + place
            for place, r in enumerate(self.rows)
            if r.get("id")
        }
        self.totals = list(sheet.get("totals", ()))
        summed = {
            column["key"]: "SUM({%s:all})" % column["key"]
            for column in self.columns
            if column.get("total")
        }
        if summed and not any(total.get("sums") for total in self.totals):
            self.totals.insert(0, {"label": "Tổng cộng", "cells": summed})
        else:
            self.totals = [
                {**t, "cells": {**summed, **t.get("cells", {})}} if t.get("sums") else t
                for t in self.totals
            ]
        self.total_row = self.last + 1

    def place_inputs(self, row):
        """The columns that hold the names and the values of the inputs."""
        longest = max((len(item["label"]) for item in self.items), default=0) + 2
        reach, place = 0.0, 0
        while place < self.wide - 1 and reach < longest:
            reach += self.widths[place]
            place += 1
        self.label_to = max(place, 1)
        self.value_at = self.label_to + 1
        # A narrow column can not show an amount: the value takes the next ones as well.
        end, room = self.value_at, 0.0
        while end <= self.wide:
            room += self.widths[end - 1]
            if room >= 15:
                break
            end += 1
        self.value_to = min(end, max(self.wide, self.value_at))
        self.input_rows = {
            item["key"]: row + place for place, item in enumerate(self.items)
        }

    def input_cell(self, key):
        """The cell of an input, the same from everywhere."""
        return f"${column_letters(self.value_at)}${self.input_rows[key]}"


class Writer:
    """Turns the names in the formulas of a template into cells."""

    def __init__(self, pages):
        self.pages = {page.sheet["id"]: page for page in pages}

    def formula(self, text, page, row, column=None):
        """The formula of the cell in ``row`` and ``column`` of ``page``."""

        def cell(match):
            other = match["sheet"] or match["other"]
            require(not other or other in self.pages, f"no sheet {other}")
            home = self.pages[other] if other else page
            before = quoted(home.sheet["name"]) if other else ""
            if match["row"]:
                require(match["row"] in home.codes, f"no row {match['row']} in {text}")
                return f"{before}{column_letters(column)}{home.codes[match['row']]}"
            name, part = match["name"], match["part"]
            if name == "#":
                return str(row - page.first + 1)
            if name.startswith("$"):
                require(name[1:] in home.input_rows, f"no input {name} in {text}")
                return before + home.input_cell(name[1:])
            require(name in home.letters, f"no column {name} in {text}")
            letters = home.letters[name]
            if match["code"]:
                require(
                    match["code"] in home.codes, f"no row {match['code']} in {text}"
                )
                return f"{before}${letters}${home.codes[match['code']]}"
            if part == "all":
                return f"{before}${letters}${home.first}:${letters}${home.last}"
            if part == "up":
                return f"{letters}${page.first}:{letters}{row}"
            if part == "prev":
                return f"{letters}{row - 1}"
            if part == "sum":
                return f"{before}${letters}${home.total_row}"
            require(not other, f"{name} of another sheet needs a part in {text}")
            return f"{letters}{row}"

        return "=" + TOKEN.sub(cell, text)

    def guarded(self, field, text, page, row, column=None):
        """The formula, empty while one of the cells it waits for is empty."""
        waits = field.get("when") or ()
        if waits:
            empty = ",".join('{%s}=""' % name for name in waits)
            empty = f"OR({empty})" if len(waits) > 1 else empty
            text = f'IF({empty},"",{text})'
        return self.formula(text, page, row, column)


# Formulas whose result seldom is a whole number.
SPLITS = re.compile(r"/|\bAVERAGE|\bSTDEV|\bMEDIAN|\bNPV")


def styled(kind, **cell):
    """A cell with the look of its kind."""
    shown, value, formula = KINDS[kind][0], cell.get("value"), cell.get("formula")
    if kind == "number":
        # A quantity of 3 is no "3.00", and one the user types later may have a fraction.
        shown = "#,##0.00" if formula and SPLITS.search(formula) else "General"
        if value is not None and abs(value) >= 1000:
            shown = "#,##0" if float(value).is_integer() else "#,##0.00"
    if shown and not isinstance(value, str):
        cell["number_format"] = shown
    if kind in ("index", "date") or kind == "short" and formula:
        cell["align"] = "center"
    if kind in TEXTS and isinstance(cell.get("value"), str):
        cell["wrap"] = True
    return cell


def table_row(page, writer, place, row):
    """The cells of one row of the table."""
    number, cells = page.first + place, []
    given = row.get("cells", {})
    for at, column in enumerate(page.columns, 1):
        key, kind = column["key"], column.get("kind", "text")
        value, formula = given.get(key), column.get("formula")
        if isinstance(value, str) and value.startswith("="):
            formula, value, column = value[1:], None, {**column, "when": None}
        if place == 0 and column.get("first"):
            formula, column = column["first"], {**column, "when": column.get("when")}
        cell = {"value": value}
        if value is None and row.get("sum") and column.get("by_row"):
            cell = {"formula": writer.formula(row["sum"], page, number, at)}
        elif value is None and formula and not row.get("section"):
            cell = {"formula": writer.guarded(column, formula, page, number, at)}
        elif kind == "index" and value is None and not row.get("section"):
            cell = {"value": place + 1}
        cell = styled(kind, **cell)
        if row.get("bold") or row.get("section"):
            cell["bold"] = True
        if row.get("section"):
            cell["fill"] = SECTION_FILL
        elif row.get("sum"):
            cell["fill"] = TOTAL_FILL
        cells.append(cell)
    return cells


def total_row(page, writer, total, number):
    """One row of totals: its name over the first columns, then the sums."""
    sums = total.get("cells", {})
    cells = []
    for at, column in enumerate(page.columns, 1):
        text = sums.get(column["key"])
        cell = {"formula": writer.formula(text, page, number, at)} if text else {}
        cells.append(
            styled(column.get("kind", "text"), **cell)
            | dict(bold=True, fill=TOTAL_FILL)
        )
    free = next(
        (at for at, column in enumerate(page.columns) if column["key"] in sums),
        len(page.columns),
    )
    cells[0] = dict(value=total["label"], bold=True, fill=TOTAL_FILL, wrap=True)
    return cells, free


def write_sheet(page, writer):
    """The decoded plan of one sheet."""
    wide, last_letters = page.wide, column_letters(page.wide)
    rows, merges, heights = {}, [], []
    empty = [{"value": None} for _ in range(wide)]

    def across(row, text, **style):
        rows[row] = [{"value": text, **style}, *empty[1:]]
        if wide > 1:
            merges.append(f"A{row}:{last_letters}{row}")

    for row, kind, text in page.banners:
        across(row, text)
        high = fixed_height(text, sum(page.widths) / (1.45 if kind == "title" else 1))
        heights.append([row, high + (9 if kind == "title" else 0)])
    for item in page.items:
        row, kind = page.input_rows[item["key"]], item.get("kind", "text")
        value = page.given.get(item["key"])
        value = item.get("value") if value is None else value
        cell = {"value": value}
        if "formula" in item:
            cell = {"formula": writer.guarded(item, item["formula"], page, row)}
        line = [dict(cell) for cell in empty]
        line += [{"value": None}] * max(0, page.value_to - wide)
        line[0] = {"value": item["label"]}
        fill = TOTAL_FILL if "formula" in item else INPUT_FILL
        line[page.value_at - 1] = styled(kind, **cell) | {"bold": True, "fill": fill}
        if kind not in ("date", "index"):
            line[page.value_at - 1]["align"] = "left" if kind in TEXTS else "right"
        rows[row] = line
        if page.label_to > 1:
            merges.append(f"A{row}:{column_letters(page.label_to)}{row}")
        if page.value_to > page.value_at:
            first, last = map(column_letters, (page.value_at, page.value_to))
            merges.append(f"{first}{row}:{last}{row}")
    write_header(page, rows, merges, heights)
    for place, row in enumerate(page.rows):
        rows[page.first + place] = table_row(page, writer, place, row)
    row = page.last
    for total in page.totals:
        row += 1
        rows[row], free = total_row(page, writer, total, row)
        if free > 1:
            merges.append(f"A{row}:{column_letters(free)}{row}")
        room = sum(page.widths[: max(free, 1)])
        heights.append([row, max(18.0, fixed_height(total["label"], room, True))])
    table = [page.header[0], row]
    charts = []
    for chart in page.sheet.get("charts", ()):
        charts.append(drawn_chart(page, chart, f"A{row + 2}"))
        row += CHART_ROWS + 1
    notes = []
    for text in page.sheet.get("notes", ()):
        row += 2 if not notes else 1
        across(row, text)
        notes.append([row, "note"])
        heights.append([row, fixed_height(text, sum(page.widths) * 1.05)])
    row = write_signs(page, rows, merges, heights, row)
    lines = [
        rows.get(number, [dict(cell) for cell in empty]) for number in range(1, row + 1)
    ]
    widest = max(map(len, lines))
    lines = [line + [{"value": None}] * (widest - len(line)) for line in lines]
    layout = dict(
        header=list(page.header),
        table=table,
        banners=[[row, kind] for row, kind, _ in page.banners] + notes,
        merges=merges,
        heights=heights,
        choices=[
            dict(
                range=f"{letters}{page.first}:{letters}{page.last}",
                options=c["options"],
            )
            for c in page.columns
            if (letters := page.letters[c["key"]]) and c.get("kind") == "choice"
        ],
        marks=[drawn_mark(page, writer, mark) for mark in page.sheet.get("marks", ())],
    )
    return dict(
        name=page.sheet["name"],
        header=False,
        rows=lines,
        column_widths=page.widths + [15.0] * (widest - wide),
        freeze=f"A{page.first}",
        charts=charts,
        layout=layout,
    )


def drawn_mark(page, writer, mark):
    """The rule that colors one column, or the whole row, where its condition holds."""
    rule = writer.formula(mark["if"], page, page.first)
    first, last = 1, page.wide
    if mark.get("column"):
        first = last = list(page.letters).index(mark["column"]) + 1
    else:
        # Every cell of the row asks about the same column.
        rule = re.sub(r"(?<![$A-Z])([A-Z]{1,2}\d)", r"$\1", rule)
    area = f"{column_letters(first)}{page.first}:{column_letters(last)}{page.last}"
    return dict(range=area, formula=rule, color=mark["color"])


def write_header(page, rows, merges, heights):
    """The titles of the columns, with the name of a group over its columns."""
    first, last = page.header
    titles = [column["title"] for column in page.columns]
    top = [{"value": title, "bold": True} for title in titles]
    room = [
        fixed_height(title, width, True)
        for title, width in zip(titles, page.widths, strict=True)
    ]
    if not page.grouped:
        rows[first] = top
        heights.append([first, max(21.0, *room, 0)])
        return
    groups = [column.get("group") for column in page.columns]
    low = [{"value": None} for _ in titles]
    at = 0
    while at < len(groups):
        end = at
        if groups[at]:
            while end + 1 < len(groups) and groups[end + 1] == groups[at]:
                end += 1
            for place in range(at, end + 1):
                low[place] = top[place]
                top[place] = {
                    "value": groups[at] if place == at else None,
                    "bold": True,
                }
            if end > at:
                merges.append(
                    f"{column_letters(at + 1)}{first}:{column_letters(end + 1)}{first}"
                )
        else:
            merges.append(
                f"{column_letters(at + 1)}{first}:{column_letters(at + 1)}{last}"
            )
        at = end + 1
    rows[first], rows[last] = top, low
    below = max(high for high, group in zip(room, groups, strict=True) if group)
    alone = max(
        (h for h, group in zip(room, groups, strict=True) if not group), default=0
    )
    heights.append([first, max(21.0, alone - max(21.0, below))])
    heights.append([last, max(21.0, below)])


def write_signs(page, rows, merges, heights, row):
    """Places to sign under the table, spread over its width."""
    signs = page.sheet.get("signs") or ()
    if not signs or page.wide < len(signs):
        return row
    row += 2
    names = [{"value": None} for _ in range(page.wide)]
    hints = [{"value": None} for _ in range(page.wide)]
    total, reach, starts, tall = sum(page.widths), 0.0, [], None
    for at, width in enumerate(page.widths):
        if len(starts) < len(signs) and (
            reach >= total * len(starts) / len(signs) - 0.01
            or page.wide - at == len(signs) - len(starts)
        ):
            starts.append(at)
        reach += width
    for start, end, sign in zip(starts, [*starts[1:], page.wide], signs, strict=True):
        names[start] = {"value": sign, "bold": True, "align": "center"}
        hints[start] = {"value": "(Ký, họ tên)", "italic": True, "align": "center"}
        if end - start > 1:
            span = f"{column_letters(start + 1)}{{0}}:{column_letters(end)}{{0}}"
            merges += [span.format(row), span.format(row + 1)]
        if len(sign) + 2 > sum(page.widths[start:end]):
            names[start]["wrap"], tall = True, 32.0
    rows[row], rows[row + 1] = names, hints
    if tall:
        heights.append([row, tall])
    return row + 1


def drawn_chart(page, chart, anchor):
    """A chart of some columns over the rows of the table that hold data."""
    last = page.last
    if "open" in page.sheet["rows"]:
        filled = [place for place, row in enumerate(page.rows) if row.get("cells")]
        last = page.first + filled[-1] if filled else page.last
    first, end = page.letters[chart["values"][0]], page.letters[chart["values"][-1]]
    names = page.letters[chart["names"]]
    return dict(
        type=chart["type"],
        title=chart["title"],
        data=f"{first}{page.header[1]}:{end}{last}",
        categories=f"{names}{page.first}:{names}{last}",
        titles_from_data=True,
        anchor=anchor,
    )


def workbook(template, values):
    """The decoded workbook plan of a template with the checked values of the user."""
    pages = [Page(sheet, values) for sheet in template["sheets"]]
    writer = Writer(pages)
    return {
        "title": values.get("title") or template["name"],
        "sheets": [write_sheet(page, writer) for page in pages],
    }


# ---------------------------------------------------------------------------------------------
# What the answer must say.


def waiting(template, values):
    """The names of the inputs and input columns that are still empty."""
    names = []
    for sheet in template["sheets"]:
        part = (values.get("sheets") or {}).get(sheet["id"]) or {}
        given, rows = part.get("inputs") or {}, part.get("rows") or []
        for item in asked_inputs(sheet):
            if given.get(item["key"]) is None and item.get("value") is None:
                names.append(item["label"])
        if "count" in sheet["rows"]:
            continue
        for column in asked_columns(sheet):
            if not any(row.get(column["key"]) is not None for row in rows):
                names.append(column["title"])
    return list(dict.fromkeys(name for name in names if fold(name) != "ghi chu"))


def review(template, values, dropped):
    """The lines the answer needs: what the file is, what waits and what to check."""
    lines = [
        f"Tệp dùng mẫu “{template['name']}” có sẵn của app; công thức do app viết. Các bảng: "
        + "; ".join(sheet["name"] for sheet in template["sheets"])
        + "."
    ]
    if names := waiting(template, values):
        lines.append(
            "Các ô đang để trống, chờ người dùng điền: "
            + "; ".join(names[:12])
            + ". Hãy nói rõ để người dùng điền; không nói bảng đã có số ở đó."
        )
    if dropped:
        lines.append(
            "App chỉ ghi số, ngày và tên mà người dùng đã nêu. Chỉ nói những gì có trong tệp."
        )
    if template.get("basis"):
        lines.append("Căn cứ của mẫu: " + "; ".join(template["basis"]) + ".")
    if template.get("check"):
        lines.append("Cần nhắc người dùng: " + template["check"])
    return lines
