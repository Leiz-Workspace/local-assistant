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
import unicodedata
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from src.application.services import (
    cost_sheet,
    document_templates,
    editions,
    sheet_pivot,
)
from src.application.services.document_templates import supported_date
from src.application.services.sheet_values import Results
from src.application.services.stated_details import (
    coming_months,
    coming_quarters,
    looks_back,
)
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
MOST_LEFT = 8
# The amounts one person paid for a group, in one cell.
MOST_ADDED = 12
TEXT_CHARS = 200
TOTAL_FILL, SECTION_FILL, INPUT_FILL = "F2F2F2", "EAF1FB", "FFF9E5"
CHART_ROWS = 17
FIRST_DAY = date(1899, 12, 30)
TOKEN = re.compile(
    r"\{(?:(?P<sheet>\w+)!)?(?P<name>#|\$?\w+)"
    r"(?::(?P<part>all|up|prev|sum))?(?:@(?P<code>\w+))?\}"
    r"|\[(?:(?P<other>\w+)!)?(?P<row>\w+)\]"
)
TEMPLATE_KEYS = {
    "id",
    "name",
    "group",
    "use",
    "editions",
    "sheets",
    "basis",
    "check",
    "pivot",
}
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
    "apart",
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
    "numbered",
    "typed",
    "most",
    "others",
    "adds",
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
    "per",
    "about",
    "optional",
    "said",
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
    if pivot := template.get("pivot"):
        require(set(pivot) == sheet_pivot.KEYS, f"{where}: pivot keys")
        data = {s["id"]: s for s in template["sheets"]}.get(pivot["data"], {})
        kept = {c["key"]: c for c in data.get("columns", ())}
        for key in ("row", "column", "value"):
            require(pivot[key] in kept, f"{where}: pivot {pivot[key]}")
        require(set(pivot["period"]) == {"field", "month", "day"}, f"{where}: period")
        require(set(pivot["period"].values()) <= set(kept), f"{where}: period fields")
        # The host adds up what the user gave; a formula has no value before Excel runs.
        require("formula" not in kept[pivot["value"]], f"{where}: pivot value")
        require(pivot["id"] not in ids, f"{where}: pivot id")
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


def with_columns(template, wanted):
    """The template with a column of its own for each ``(title, kind)`` it has none for.

    A log of weight and steps came without the steps (measured 2026-12-31). The formulas name
    their columns by key, so a new one moves nothing; it stands before the remarks.
    """
    sheets = [sheet for sheet in template["sheets"] if "open" in sheet["rows"]]
    if not sheets or not wanted:
        return template
    main = max(sheets, key=lambda sheet: len(asked_columns(sheet)))
    columns = list(main["columns"])
    last = columns[-1]
    at = len(columns) - (
        plain_words(last["title"]) in (["ghi", "chu"], ["nhan", "xet"])
    )
    for number, (title, kind) in enumerate(wanted, 1):
        columns.insert(
            at + number - 1,
            {
                "key": f"rieng{number}",
                "title": title,
                "kind": kind,
                "width": min(max(len(title) + 2, 12), 24),
            },
        )
    changed = {**main, "columns": columns}
    return {
        **template,
        "sheets": [changed if sheet is main else sheet for sheet in template["sheets"]],
    }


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
                    "title": "Ngày trả" if column.get("apart") else "Ngày cuối",
                    "kind": "date",
                    "hint": "the last day, when the user gives it",
                }
            )
    return columns


CODE_TITLE = re.compile(r"(?:Số|Mã)\b(?!.*\btên\b)")


def name_column(sheet):
    """The text column that says what a row is about, or None for printed rows."""
    if "open" not in sheet["rows"]:
        return None
    texts = [
        c for c in asked_columns(sheet) if c.get("kind", "text") in ("text", "short")
    ]
    # A code or the number of a voucher says nothing about its row: "Tiền điện" stood under "Số hiệu".
    told = [c for c in texts if not CODE_TITLE.match(c["title"])]
    return next(iter(told or texts), None)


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
        if field.get("adds"):
            shape = {"type": "array", "items": shape, "maxItems": MOST_ADDED}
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
    # What has no place is settled before the first cell is filled.
    left = {"type": "array", "maxItems": MOST_LEFT, "items": text}
    return strict(
        {
            "left": left,
            "title": text,
            "unit": text,
            "period": text,
            "sheets": strict(parts),
        }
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
    if field.get("adds"):
        notes.append("a list: every amount the user gives for this row, not added up")
    if kind == "choice":
        # Unseen choices were guessed: every cost of a shop went under the loan interest.
        notes.append("one of: " + ", ".join(f"“{o}”" for o in field["options"]))
    if field.get("write"):
        notes.append("you may suggest it")
    if field.get("hint"):
        notes.append(field["hint"])
    return f"{field['key']}: {title}" + (f" ({'; '.join(notes)})" if notes else "")


TASK = (
    "Host task: fill in the Excel template “{name}” for the user request below. The host draws "
    "the tables and writes every formula and total; you only copy in what the user gave. Reply "
    "with one JSON object.\n"
    "left: each fact of the user (an amount, a price, a day, a condition) that no input, column "
    "or row below is made for, copied word for word; usually an empty list. A price for another "
    "unit has no place: “100 nghìn mỗi phòng” is no price of one m³. Such a fact stands only "
    "here, never in a place made for something else.\n"
    "title: a short file name in the user's language, written like an ordinary sentence.\n"
    "unit: the name of the company, school or group, or an empty string; “công ty nhỏ” only "
    "describes one and is no name.\n"
    "period: the day, month, quarter, term or year the sheet is for, such as “Tháng 12 năm "
    "2026”, when the user names one, or an empty string.\n"
    "A number, a date or a name is null unless the user gave it: never estimate and never make "
    "one up, an empty cell waits for the user. '65.000' in Vietnamese is 65000, '1,2 triệu' "
    "is 1200000.\n"
    "rows: one for each person, thing or event the user lists, in their order; an empty list "
    "when the user lists none.\n"
    "A row never holds a total: the host adds those. What you suggest names no person, no price "
    "and no place of departure the user has not given.\n"
    "Each fact of the user goes into one column only, the one made for it; the other columns "
    "stay null.\n"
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
NOTHING = {"n/a", "null", "none", "-", "--", "không có", "chưa có", "chưa rõ"}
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


QUARTERS_ASKED = re.compile(
    r"(?<!\w)qu[ýy] (?P<first>[1-4]|iv|i{1,3})"
    r"(?:(?P<to>,| ?-| và| đến| tới) ?(?P<last>[1-4]|iv|i{1,3}))?(?![\w])",
    re.IGNORECASE,
)
HALF_YEAR = re.compile(r"(?<!\w)(?:6|sáu) tháng (đầu|cuối) năm(?!\w)", re.IGNORECASE)
ONE_MONTH = re.compile(r"Tháng (\d{1,2})")


def asked_months(source):
    """The months of the quarters or the half year a request is for; empty for a whole year."""
    months = set()
    for half in HALF_YEAR.findall(source):
        months |= set(range(1, 7) if half.lower() == "đầu" else range(7, 13))
    for match in QUARTERS_ASKED.finditer(source):
        first, last = (
            int(ARABIC.get(name.lower(), name)) if name else None
            for name in (match["first"], match["last"])
        )
        quarters = {first, last or first}
        if last and match["to"].strip() in ("-", "đến", "tới"):
            quarters = set(range(first, last + 1))
        months |= {month for q in quarters for month in range(3 * q - 2, 3 * q + 1)}
    named = re.findall(r"\bthang (1[0-2]|0?[1-9])\b", fold(source))
    return months if {int(month) for month in named} <= months else set()


def for_months(template, source):
    """The template with only the months asked for, where a sheet has a row for each month.

    Live 2026-12-30: a plan "quý I" came with the rows of the twelve months.
    """
    months = asked_months(source)

    def shortened(sheet):
        rows = sheet["rows"].get("fixed") or []
        found = [
            ONE_MONTH.fullmatch(str(cell))
            for row in rows
            for cell in list(row.get("cells", {}).values())[:1]
        ]
        if len(found) != 12 or len(rows) != 12 or not all(found):
            return sheet
        kept = [row for row, one in zip(rows, found) if int(one[1]) in months]
        return {**sheet, "rows": {**sheet["rows"], "fixed": kept}}

    if not months:
        return template
    return {**template, "sheets": [shortened(sheet) for sheet in template["sheets"]]}


def in_other_periods(template, source):
    """Whether a sheet of months would take the figures of quarters.

    Live 2027-01-02: the income of three quarters stood as January, February and March.
    """
    text = fold(source)
    # "Cửa hàng Q1 và Q3" are districts.
    quarters = {*re.findall(r"\bquy ?([1-4]|i{1,3}|iv)\b", text)}
    if len(quarters) < 2 or re.search(r"\bthang\b", text):
        return False
    if not re.search(r"\d", re.sub(r"\b(?:quy|nam) ?\d+\b", " ", text)):
        # An empty form of two quarters has its six months.
        return False
    return any(
        sum(
            bool(ONE_MONTH.fullmatch(str(cell)))
            for row in sheet["rows"].get("fixed") or []
            for cell in list(row.get("cells", {}).values())[:1]
        )
        > 2
        for sheet in template["sheets"]
    )


def in_months(source):
    """The months of the years the user speaks of: "5 năm" is a loan of 60 months."""
    # Not "9%/năm", which is a rate.
    years = re.findall(r"(?<![\d.,])(\d{1,2})\s*nam\b", fold(source))
    return {12.0 * int(count) for count in years}


SPOKEN = {
    "nửa": 0.5,
    "hai": 2,
    "ba": 3,
    "bốn": 4,
    "năm": 5,
    "sáu": 6,
    "bảy": 7,
    "tám": 8,
    "chín": 9,
    "mười": 10,
}
# A count is said before what it counts; "bà Ba", "thứ ba" and "năm 2026" are none.
COUNTED_THINGS = (
    "viên gói ống lần cái chiếc bộ hộp chai ly suất kg cân mét giờ tiếng ngày người"
)


def spoken_counts(source):
    """The counts the user writes as words: "nửa viên" is 0,5, "hai viên" is 2.

    Measured 2026-12-29: half a pill in the evening was missing from a list of medicines.
    """
    text = unicodedata.normalize("NFC", source).lower()
    # Without accents "ba hop" is read as "ba hộp" only when the whole text has none.
    plain = text.isascii()
    spoken = {fold(word) if plain else word: value for word, value in SPOKEN.items()}
    things = "|".join((fold(COUNTED_THINGS) if plain else COUNTED_THINGS).split())
    half = "ruoi" if plain else "rưỡi"
    found = set()
    for count, rest in re.findall(
        rf"\b(\d{{1,2}}|{'|'.join(spoken)}) (?:{things})\b( {half}\b)?", text
    ):
        value = float(spoken.get(count) or count)
        if rest:
            found.add(value + 0.5)
        elif count in spoken:
            found.add(value)
    return found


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
# What an amount is for: "/số", "mỗi phòng", "một m³".
UNIT = re.compile(
    r"\s*(?:đồng|đ|vnđ|vnd)?\s*(?:/|mỗi|một|cho (?:mỗi|một)|trên)\s*(?P<unit>[^\W\d_]+[³3]?)",
    re.IGNORECASE,
)
ROMAN = {"1": "i", "2": "ii", "3": "iii", "4": "iv"}
ARABIC = {roman: number for number, roman in ROMAN.items()}
MONTHLY = re.compile(
    r"(\d+(?:[.,]\d+)?) ?% ?(?:/|(?:mot|moi|hang|theo|cho mot) )? ?thang\b"
)


PRICE_EACH = re.compile(
    r"(?P<price>\d[\d.,]*\s*(?:nghìn|ngàn|k|triệu|tr|đồng|đ)?)\s*(?:/|mỗi|một|1)\s*"
    r"(?P<unit>[^\W\d_]+)",
    re.IGNORECASE,
)


def priced_counts(source):
    """(price, count, unit, sum) of a price for one and a count of the same.

    "trực đêm 50 nghìn mỗi ca" and "Ba trực 10 ca" come to 500.000.
    """
    found = set()
    for match in PRICE_EACH.finditer(source):
        unit = re.escape(match["unit"])
        counts = re.findall(
            rf"(?<![\w.,])(\d{{1,4}})\s+{unit}\b", source, re.IGNORECASE
        )
        for price in amounts(match["price"]):
            for count in counts:
                item = float(price), float(count), match["unit"].casefold()
                found.add((*item, item[0] * item[1]))
    return sorted(found)


def counts_without_cell(template, source):
    """``priced_counts`` without those the template works out: a price a room, five rooms."""
    units = {
        fold(word).split()[0]
        for sheet in template["sheets"]
        for field in (*sheet.get("inputs", ()), *sheet["columns"])
        for word in (*field.get("per", ()), *field.get("numbered", ()))
    }
    return [item for item in priced_counts(source) if fold(item[2]) not in units]


def told_sums(template, source):
    """The sums of the prices and counts of the user, in words for CORE."""
    money = {"kind": "money"}
    return [
        f"{shown_value(money, price)} × {count:g} {unit} = {shown_value(money, total)}"
        for price, count, unit, total in counts_without_cell(template, source)
    ]


def keep_priced_counts(template, values, source):
    """Put right what a price for one and its count became; the sums that stand nowhere.

    Measured 2026-12-28: ten night shifts at 50.000 stood as ten days of work, and a guard was
    to get 2.692.308 of 7.000.000. The sum also stood in the row of a guard with no shift.
    """
    sums = []
    for (price, count, unit, total), told in zip(
        counts_without_cell(template, source),
        told_sums(template, source),
        strict=True,
    ):
        held = held_figures(values)
        if price in held:
            continue
        if total not in held:
            sums.append(told)
        clauses = [
            fold(part)
            for part in re.split(r"[,;.\n]\s", source)
            if re.search(rf"(?<![\w.,])0?{count:g}\s+{re.escape(unit)}\b", part, re.I)
        ]
        said = set(
            re.findall(rf"\b0?{count:g} ([a-z]+)\b", " ".join(plain_words(source)))
        )
        for sheet in template["sheets"]:
            columns, name = asked_columns(sheet), goods_column(sheet)
            rows = values["sheets"][sheet["id"]]["rows"]
            other = [
                c["key"]
                for c in columns
                if c.get("kind") in ("int", "number")
                and fold(unit) not in plain_words(c["title"])
            ]
            for row in rows:
                for key in other:
                    if said == {fold(unit)} and row.get(key) == count:
                        row[key] = None
            money = [c["key"] for c in columns if c.get("kind") == "money"]
            holders = [r for r in rows if any(r.get(key) == total for key in money)]
            theirs = [
                row
                for row in holders
                if name
                and row.get(name["key"])
                and any(fold(str(row[name["key"]])) in part for part in clauses)
            ]
            for row in holders if theirs else ():
                for key in money:
                    if row.get(key) == total and row not in theirs:
                        row[key] = None
    return sums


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


def cut_fractions(source):
    """{the whole part: the number} for prices CORE copies without their fraction.

    35500,50 became 35500 each time and the total was 1.541 short (2026-12-31). Only from a
    thousand up, where the whole number stands nowhere and one number has it.
    """
    whole = {
        int(re.sub(r"\D", "", text))
        for text in re.findall(r"(?<![\d.,])\d+(?:[.,]\d{3})*(?![\d]|[.,]\d)", source)
    }
    found = {}
    for digits, part in re.findall(
        r"(?<![\d.,])(\d+(?:[.,]\d{3})*)[.,](\d{1,2})(?![\d]|[.,]\d)", source
    ):
        number = int(re.sub(r"\D", "", digits))
        if number >= 1000 and int(part) and number not in whole:
            found.setdefault(number, set()).add(float(f"{number}.{part}"))
    return {number: ways.pop() for number, ways in found.items() if len(ways) == 1}


class Cleaner:
    """Keeps what the user gave and counts what the model added of its own."""

    def __init__(self, source, given, today):
        self.source, self.today = source, today
        self.given = given | in_months(source) | spoken_counts(source)
        self.given |= {item[-1] for item in priced_counts(source)}
        self.fractions = cut_fractions(source)
        self.given |= set(self.fractions.values())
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
            return value / 100 if value and self.is_rate(value) else None
        if kind not in ("text", "short", "choice", "date", "period"):
            if kind != "int":
                value = self.fractions.get(value, value)
            if value and field.get("months") and self.only_years(value):
                return min(12 * value, field["months"])
            if kind == "money" and value and not self.is_money(value):
                return None
            if value and value > field.get("most", value):
                # Six million a month is no price for an hour.
                return None
            # CORE writes 0 for what it was not told, and an empty cell counts as 0 anyway.
            return value if value and float(value) in self.given else None
        value = " ".join(str(value).split())
        if kind == "date":
            day = self.day(value)
            return day if not field.get("typed") or self.typed_day(day) else None
        if value.casefold() == str(field.get("label") or field.get("title")).casefold():
            # "Giáo viên: Giáo viên" (measured 2026-12-28).
            return None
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

    def is_rate(self, value):
        """Whether the user gives this number as a rate: "thuê 10 triệu" is no tax of 10%."""
        if float(value) not in self.given:
            return False
        shown = r"(?<![\d.,])0*" + f"{value:g}".replace(".", "[.,]")
        if re.search(rf"{shown}(?:[.,]0+)?\s*(?:%|phan tram)", fold(self.source)):
            return True
        units = re.findall(rf"{shown}(?![\d.,]\d)\s*([a-z]*)", fold(self.source))
        return not units or any(unit not in MONEY_WORDS for unit in units)

    def is_money(self, value):
        """Whether a small number is a sum at all: "đã trả tiền" for "1 hộp" is no 1 đồng."""
        if value >= 1000 or not float(value).is_integer():
            return True
        units = set(re.findall(rf"(?<!\d)0?{int(value)} ?([a-z]+)\b", self.said))
        return not units or bool(units & MONEY_WORDS)

    def typed_day(self, day):
        """Whether a day stands in the user's words as a date, or as today or tomorrow.

        "học thứ 7" says when a class meets, not when a pupil paid.
        """
        if day is None:
            return False
        date_ = FIRST_DAY + timedelta(days=day)
        plain = fold(self.source)
        shown = rf"(?<!\d)0?{date_.day}(?:[/.-]| thang )0?{date_.month}\b"
        named = rf"\b(?:ngay|mung) 0?{date_.day}\b(?![/.-]\d)"
        return bool(
            re.search(shown, plain) or re.search(named, plain) or NEAR_DAY.search(plain)
        )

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
        # "Quý I" is the first quarter, written the way the user may have done.
        words = re.sub(
            r"\bquy (iv|i{1,3})\b",
            lambda match: f"quy {ARABIC[match[1]]}",
            " ".join(plain_words(value)),
        ).split()
        year = str(self.today.year)
        years = [word for word in words if re.fullmatch(r"(?:19|20)\d\d", word)]
        if not set(years) <= self.words | {year, str(self.today.year + 1)}:
            return None
        if not all(w in self.words | PERIOD_WORDS for w in words if not w.isdigit()):
            return None
        named = [self.times(*pair) for pair in TIMES.findall(" ".join(words))]
        numbers = [word for word in words if word.isdigit() and word not in years]
        if len(numbers) != len(named) or not all(named):
            return None
        if not named and not set(years) & self.words:
            return None
        if looks_back(self.source):
            return value
        # On 30/12/2026 a family budget for "tháng 1" was one of January 2026.
        value = coming_months(value, self.source, self.today)
        return coming_quarters(value, self.source, self.today)

    def times(self, unit, number):
        """Whether the user speaks of this month, quarter or day, not only of its number."""
        number = number.lstrip("0")
        said = rf"\b{unit} 0?{number}\b"
        if (
            re.search(said, self.said)
            or unit == "quy"
            and re.search(rf"\bquy {ROMAN.get(number)}\b", self.said)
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

    def on_named_day(self, day):
        """Whether a day only named as "thứ 7" is one: CORE wrote today for a weekly class."""
        plain = fold(self.source)
        typed = re.search(rf"(?<!\d)0?{day.day}(?:[/.-]| thang )0?{day.month}\b", plain)
        named = {
            6 if not name else WEEKDAYS[name] if name in WEEKDAYS else int(name) - 2
            for name in NAMED_DAY.findall(plain)
        }
        if typed or self.reach or not named or NEAR_DAY.search(plain):
            return True
        return day.weekday() in named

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
                return (day - FIRST_DAY).days if self.on_named_day(day) else None
        return None


WEEKDAYS = {name: number for number, name in enumerate("hai ba tu nam sau bay".split())}
NAMED_DAY = re.compile(r"\bthu (hai|ba|tu|nam|sau|bay|[2-7])\b|\bchu nhat\b")
NEAR_DAY = re.compile(
    r"\b(?:hom nay|ngay mai|ngay kia|hom qua|toi nay|sang mai|tu nay)\b"
)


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


def place_names(template):
    """The columns, single values, rows and lines of a template, each name once."""
    names = []
    for sheet in template["sheets"]:
        names += [
            " ".join(filter(None, (column.get("group"), column["title"])))
            for column in sheet["columns"]
            if column.get("kind") != "index"
        ]
        names += [item["label"] for item in sheet.get("inputs", ())]
        names += [
            str(next(iter(row.get("cells", {}).values()), ""))
            for row in sheet["rows"].get("fixed", ())
        ]
        names += [total["label"] for total in sheet.get("totals", ())]
    return [name for name in dict.fromkeys(names) if name.strip()]


# With their accents: "Thứ hai" and "Chỉ số" are neither.
MONEY_IN = re.compile(r"\b(?:thu|doanh thu|bán hàng|doanh số)\b")
MONEY_OUT = re.compile(r"\b(?:chi|chi phí|giá vốn)\b(?! tiết| nhánh)")


def one_way(template, request):
    """Whether a template sums only what goes out, or comes in, and the user names both.

    The takings of four weeks stood as costs above the rent, and all were one total (2026-12-30).
    """
    said = request.lower()
    if not (MONEY_IN.search(said) and MONEY_OUT.search(said)):
        return False
    # Only a table named for one side: a payroll is about neither.
    name, places = template["name"].lower(), "\n".join(place_names(template)).lower()
    return bool(
        (MONEY_IN.search(name) and not MONEY_OUT.search(f"{name}\n{places}"))
        or (MONEY_OUT.search(name) and not MONEY_IN.search(f"{name}\n{places}"))
    )


def contents(template, values):
    """Everything the user gave that stands in the sheets, a line for each input and row."""
    lines = []
    for sheet in template["sheets"]:
        part = values["sheets"][sheet["id"]]
        lines.append(f"Sheet “{sheet['name']}”:")
        for item in asked_inputs(sheet):
            if (value := part["inputs"].get(item["key"])) is not None:
                lines.append(f"  {item['label']} = {read_value(item, value)}")
        names = {
            row.get("id"): next(iter(row.get("cells", {}).values()), "")
            for row in sheet["rows"].get("fixed", ())
        }
        for row in part["rows"]:
            cells = [
                f"{column['title']} = {read_value(column, row[column['key']])}"
                + parts_of(values, column, row[column["key"]])
                for column in asked_columns(sheet)
                if row.get(column["key"]) is not None
            ]
            name = names.get(row.get("row"), "")
            lines.append(f"  {name + ': ' if name else '- '}{'; '.join(cells)}")
        if part.get("size"):
            lines.append(f"  Number of rows = {part['size']}")
    for key in ("unit", "period", "title"):
        if values.get(key):
            lines.append(f"{key} = {values[key]}")
    return "\n".join(lines)


def parts_of(values, column, value):
    """What a sum in a cell is made of, as the reader of the table is told."""
    parts = values.get("added", {}).get(value) if column.get("adds") else None
    return (
        f" ({' + '.join(shown_value(column, one) for one in parts)})" if parts else ""
    )


DAY_NAMES = ("Hai", "Ba", "Tư", "Năm", "Sáu", "Bảy", "Chủ nhật")


def read_value(field, value):
    """``shown_value`` with the day of the week, which is how a user may have named the day."""
    shown = shown_value(field, value)
    if field.get("kind") != "date" or isinstance(value, str):
        return shown
    name = DAY_NAMES[(FIRST_DAY + timedelta(days=int(value))).weekday()]
    return f"{name if ' ' in name else 'thứ ' + name} {shown}"


def shown_value(field, value):
    """A cell as a person reads it: "800.000.000 đồng", "9%", "01/01/2027"."""
    kind = field.get("kind", "text")
    if isinstance(value, str):
        return value
    if kind == "date":
        return f"{FIRST_DAY + timedelta(days=int(value)):%d/%m/%Y}"
    if kind in ("percent", "rate"):
        return f"{round(value * 100, 4):g}%".replace(".", ",")
    whole = float(value).is_integer()
    text = f"{int(value):,}" if whole else f"{value:,}"
    text = text.replace(",", "\0").replace(".", ",").replace("\0", ".")
    return text + (" đồng" if kind == "money" else "")


MONEY_WORDS = {
    "d",
    "dong",
    "nghin",
    "ngan",
    "k",
    "trieu",
    "tr",
    "ty",
    "ti",
    "vnd",
    "usd",
}
ABOUT_FILE = {"excel", "file", "tep", "xlsx"}


MAKING = {"quan", "ly", "lap", "lam", "tao", "bang", "tinh", "theo", "doi", "cho"}


def accented(text):
    """The words of a text with their marks: "cô Thu" does not stand in "Thứ hạng"."""
    return set(re.findall(r"[^\W_]+", text.casefold()))


def has_place(template, phrase):
    """Whether a column or an input of the template already holds what CORE called missing.

    "Cột số người" and "tiền mừng" of a guest list were, and the list was made without the
    template, with guests nobody named (2026-12-30).
    """
    said = plain_words(phrase)
    if said[:1] == ["cot"]:
        said = said[1:]
    names = [
        " ".join(plain_words(field.get("title") or field.get("label")))
        for sheet in template["sheets"]
        for field in (*asked_columns(sheet), *asked_inputs(sheet))
    ]
    if len(said) > 1 and any(f" {' '.join(said)} " in f" {one} " for one in names):
        return True
    # "Toán và văn hệ số 2" is what the inputs "Hệ số môn Toán" wait for.
    waited = [
        word
        for sheet in template["sheets"]
        for item in sheet.get("inputs", ())
        for word in item.get("said", ())
    ]
    figures = any(word[0].isdigit() for word in said)
    if figures and any(f" {word} " in f" {' '.join(said)} " for word in waited):
        return True
    # "Trả đều hằng tháng" is what "Lịch trả góp đều hằng tháng" is for.
    whole = iter(plain_words(f"{template['name']} {template['use']}"))
    return len(said) > 2 and not figures and all(word in whole for word in said)


def has_rate(template, phrase):
    """Whether a rate of the user has its column or input: "hoa hồng 5%" is no missing line."""
    if "%" not in phrase:
        return False
    said = {word for word in plain_words(phrase) if not word[0].isdigit()}
    fields = [
        (field.get("kind"), field.get("title") or field.get("label"))
        for sheet in template["sheets"]
        for field in (*asked_columns(sheet), *asked_inputs(sheet))
    ]
    if not said:
        return False
    # "Chi nguyên liệu bằng 35% doanh thu" has its place under "Hoặc bằng % doanh thu".
    rates = [
        set(plain_words(title)) - {"hoac", "bang", "ty", "le"}
        for kind, title in fields
        if kind in ("percent", "rate")
    ]
    return any(said <= title or title and title <= said for title in rates)


def is_listed(phrase, request=""):
    """Whether a phrase is the user's own list or the file itself, which no column has to name.

    "Doanh thu tuần 1 là 18 triệu, tuần 2 21 triệu" are rows; "excel lịch chạy bộ 8 tuần" is all.
    """
    words = plain_words(phrase)
    # "Theo từng tháng" and "tính ngày kết thúc" are needs, though such words start a file too.
    orders = {"lap", "lam", "tao", "bang", "quan"}
    named = bool(words) and (words[0] in orders or bool(set(words) & ABOUT_FILE))
    # "Được bao nhiêu" asks for the result, which every table that takes the figures has.
    asks = {
        "duoc",
        "bao",
        "nhieu",
        "la",
        "het",
        "ra",
        "tat",
        "ca",
        "tong",
        "cong",
        "tien",
    }
    # So does "cái nào rẻ hơn" of a table that sets the choices beside each other.
    said = " ".join(words)
    better = re.search(r"\b(?:cai|ben|loai|cach|phuong an) nao\b.*\bhon\b", said)
    opens = bool(words) and " ".join(plain_words(request)).startswith(said)
    several = "%" not in phrase and len(amounts(phrase)) > 1
    return named or opens or bool(better) or set(words) <= asks or several


def names_file(template, values, phrase):
    """Whether a phrase asks for the file: "Quản lý 6 ki ốt cho thuê tháng 1/2027"."""
    words = plain_words(phrase)
    about = [contents(template, values), template["name"], template["use"]]
    counts = {str(len(part["rows"])) for part in values["sheets"].values()}
    named = set(plain_words(" ".join([*about, values["title"]]))) | counts | MAKING
    making = bool(words) and words[0] in MAKING and set(words) <= named
    return making or bool(set(words) & ABOUT_FILE)


SHARE_SAID = re.compile(r"(?<![\d.,])(\d{1,2}(?:[.,]\d{1,3})?) ?%")
COUNT_SAID = re.compile(r"(\d{1,2}) [^\W\d_]+(?: [^\W\d_]+)?")


def own_rates(template):
    """The rates in percent the inputs of a template hold, and what any of them add up to."""
    sums = {0.0}
    for sheet in template["sheets"]:
        for item in sheet.get("inputs", ()):
            if item.get("kind") == "rate" and type(item.get("value")) in (int, float):
                sums |= {round(one + 100 * item["value"], 4) for one in sums}
    return sums - {0.0}


def truly_missing(template, values, phrases, source=""):
    """The phrases whose figures or words are not in the sheets after all.

    CORE compares meaning well but now and then calls "tiền chó mèo 500 nghìn" missing that
    stands under "Chi khác".
    """
    text, held = contents(template, values), held_figures(values)
    paid = [item for item in priced_counts(source) if item[-1] in held]
    kept, rates = [], own_rates(template)
    rows = {len(part["rows"]) for part in values["sheets"].values()}
    for phrase in phrases:
        said = set(plain_words(phrase))
        if share := SHARE_SAID.search(phrase):
            # "Trừ bảo hiểm 10,5%" is the 9,5% and the 1% the payroll counts with.
            if round(float(share[1].replace(",", ".")), 4) in rates:
                continue
        if (count := COUNT_SAID.fullmatch(phrase.strip())) and int(count[1]) in rows:
            # "3 người" are the three rows.
            continue
        figures = {float(a) for a in amounts(phrase)} | in_months(phrase)
        there = accented(phrase) <= accented(text)
        if fold(phrase) == phrase.casefold():
            # Typed without marks, which the table has.
            there = said <= set(plain_words(text))
        if there or figures and figures <= held or names_file(template, values, phrase):
            continue
        if any(
            fold(unit) in said and (price in figures or f"{count:g}" in said)
            for price, count, unit, _ in paid
        ):
            # The table holds what the price and the count come to.
            continue
        kept.append(phrase)
    return kept


def is_total(value):
    """Whether a row only names the total the host writes under the table."""
    return isinstance(value, str) and bool(
        TOTAL_ROW.fullmatch(" ".join(plain_words(value)))
    )


def added(cleaner, column, amounts_given, values):
    """The sum of the amounts of one row; what it is made of is kept beside the values.

    Measured 2026-12-29: "xe 4 triệu Nam trả, … ăn uống 3 triệu 500 nghìn Nam trả" has one row
    for Nam and one cell, so the second amount was left out of what everybody owes.
    """
    if not isinstance(amounts_given, list):
        amounts_given = [amounts_given]
    parts = [cleaner.held(column, value) for value in amounts_given]
    parts = [value for value in parts if value is not None]
    if len(parts) > 1:
        values.setdefault("added", {})[sum(parts)] = parts
    return sum(parts) if parts else None


def without_twice(inputs, sheet, request):
    """Empty the inputs that repeat an amount said once; the label nearest its words keeps it.

    "Mỗi tháng 5 triệu trong 12 tháng" was the first deposit too, 65 million in all for 60.
    """
    labels = {item["key"]: item["label"] for item in sheet.get("inputs", ())}
    money = {
        item["key"] for item in sheet.get("inputs", ()) if item.get("kind") == "money"
    }
    for value in {inputs[key] for key in money if inputs.get(key)}:
        keys = [key for key in inputs if key in money and inputs[key] == value]
        said = [m for m in AMOUNT.finditer(request) if value in amounts(m[0])]
        if len(keys) < 2 or len(said) != 1:
            continue
        around = request[max(0, said[0].start() - 25) : said[0].end() + 15]
        words = set(plain_words(around))
        shares = {key: len(words & set(plain_words(labels[key]))) for key in keys}
        best = max(keys, key=shares.get)
        if list(shares.values()).count(shares[best]) > 1:
            continue
        for key in keys:
            if key != best:
                inputs[key] = None


def with_year_of(title, period, said):
    """A file name with the year of the sheet when CORE wrote two years and the user none.

    On 31 December a budget for January was "Tháng 1 năm 2027" in the sheet and "tháng 1 năm
    2026" in its file name (measured 2026-12-31).
    """
    year = re.compile(r"\b(?:19|20)\d\d\b")
    right, named = set(year.findall(period)), set(year.findall(title))
    if len(right) != 1 or len(named) != 1 or named & (right | set(said)):
        return title
    return year.sub(*right, title)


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
    title = with_year_of(title, texts["period"], cleaner.words)
    values = {"title": title or template["name"], **texts, "left": [], "sheets": {}}
    for sheet in template["sheets"]:
        part = raw["sheets"].get(sheet["id"]) or {}
        inputs = {
            item["key"]: cleaner.held(item, part["inputs"].get(item["key"]))
            for item in (asked_inputs(sheet) if "inputs" in part else ())
        }
        without_twice(inputs, sheet, request)
        for item in sheet.get("inputs", ()):
            value = inputs.get(item["key"])
            words, unit = other_unit(item, value, request)
            if not words:
                continue
            inputs[item["key"]] = None
            home = next((i for i in sheet["inputs"] if unit in i.get("per", ())), None)
            if any(value in row.values() for row in part.get("rows", ())):
                # The amount already stands in the rows it was given for.
                continue
            if home and inputs.get(home["key"]) in (None, value):
                inputs[home["key"]] = value
            else:
                values["left"].append(words)
        rows, columns = [], asked_columns(sheet)
        for row in part.get("rows", ()):
            clean = {
                c["key"]: added(cleaner, c, row.get(c["key"]), values)
                if c.get("adds")
                else cleaner.held(c, row.get(c["key"]))
                for c in columns
            }
            for column in columns:
                if column.get("until"):
                    last = row.get(f"{column['key']}_den")
                    last = cleaner.held({"kind": "date"}, last)
                    first, key = clean[column["until"]], column["key"]
                    # Rented on the 3rd and back on the 5th is two days, not three: a column
                    # with "apart" counts the days between, at least one.
                    more = 0 if column.get("apart") else 1
                    given = clean[key] is None or column.get("apart")
                    if given and first and last and last >= first:
                        clean[key] = max(last - first + more, 1)
            cleaner.without_repeats(clean, columns)
            cleaner.with_plain_unit(clean, columns)
            without_money_counts(clean, columns, request)
            without_own_product(clean, request)
            count_from_name(sheet, clean, request)
            kept = [v for v in clean.values() if v is not None]
            if len(kept) == 1 and is_total(kept[0]):
                continue
            chosen = {c["key"] for c in columns if c.get("kind") == "choice"}
            if "row" not in row and not any(
                value is not None and key not in chosen for key, value in clean.items()
            ):
                # A group without a cost is no row.
                continue
            if kept:
                rows.append({"row": row["row"], **clean} if "row" in row else clean)
        if "open" in sheet["rows"] and not any(c.get("numbered") for c in columns):
            rows = without_echoes(rows)
        if "open" in sheet["rows"]:
            rows = without_sum_row(rows, columns)
            without_results(rows, sheet)
        size = cleaner.held({"kind": "int"}, part.get("size"))
        if size and any(size == value for row in rows for value in row.values()):
            # "Uống 30 ngày" fills a cell; it is no list of 30 rows (measured 2026-12-29).
            size = None
        number_rows(sheet, rows, size, request)
        values["sheets"][sheet["id"]] = dict(inputs=inputs, rows=rows, size=size)
    names_out_of_inputs(template, values, request)
    prices_from_notes(template, values)
    days_by_word(template, values, request)
    prices_by_word(template, values, request)
    keep_amounts_once(template, values, request)
    keep_days_once(template, values, request)
    join_names(template, values)
    list_groups(template, values)
    told = [p for p in raw.get("left") or () if not names_file(template, values, p)]
    values["left"] = without_place(values["left"], told, request)
    values["left"] = not_repeated(template, values)
    return values, cleaner.dropped


_PRODUCT = re.compile(r"\{(\w+)\}\*\{(\w+)\}")


def _numbers_of(row):
    return {key: v for key, v in row.items() if type(v) in (int, float)}


def without_sum_row(rows, columns):
    """The rows without a last one that only adds up those above it and names nothing else.

    A table copied from an answer brought its total along, which the sheet counted once more
    (live 2027-01-02).
    """
    if len(rows) < 3:
        return rows
    *above, last = rows
    named = ("text", "short", "choice", "date")
    words = {c["key"] for c in columns if c.get("kind", "text") in named}
    days = {c["key"] for c in columns if c.get("kind") == "date"}
    sums = {key: value for key, value in _numbers_of(last).items() if key not in days}
    called = [v for k, v in last.items() if type(v) is str and v and k != "dv"]
    if not sums and called and all(map(is_total, called)):
        # A day and the word "Tổng": a fourth sale of nothing (measured 2027-01-02).
        return above
    names = [last[key] for key in words if last.get(key)]
    if not all(is_total(name) for name in names) or not any(
        row.get(key) for row in above for key in words
    ):
        return rows
    fits = [
        len(parts := [n[key] for n in map(_numbers_of, above) if key in n]) > 1
        and abs(sum(parts) - value) < 1
        for key, value in sums.items()
    ]
    # A row called "Tổng" is one even when its sales stand under the price: 3.083 pieces at
    # 240 million each (live 2027-01-02).
    return above if fits and (all(fits) or (names and any(fits))) else rows


def without_results(rows, sheet):
    """Empty the costs that repeat what a column of the sheet works out from two others.

    The sales of each product stood under "Giá vốn", beside the count and the price they come
    from: a loss of 245 billion (live 2027-01-02). In any other column the same amount may be
    meant: "đã trả" of a bill that is paid.
    """
    costs = {
        column["key"]
        for column in sheet["columns"]
        if re.search(r"\bgia von\b", fold(str(column.get("title") or "")))
    }
    pairs = [
        found.groups()
        for column in sheet["columns"]
        if (found := _PRODUCT.fullmatch(str(column.get("formula") or "")))
    ]
    for row in rows:
        held = _numbers_of(row)
        for one, two in pairs:
            if min(held.get(one, 0), held.get(two, 0)) <= 1:
                continue
            for key, value in held.items():
                if key in costs - {one, two} and abs(value - held[one] * held[two]) < 1:
                    row[key] = None
    for key in costs:
        for price in {key for pair in pairs for key in pair} - costs:
            both = [(row.get(key), row.get(price)) for row in rows]
            if len(both) > 1 and all(cost and cost == other for cost, other in both):
                # The price copied into the cost of every row: no product earns anything.
                for row in rows:
                    row[key] = None


def without_own_product(row, request):
    """Empty the cell that repeats a price times a count which both stand in the row.

    "900 km" a month at "120 đồng một km" filled their two cells and once more 108.000 of other
    costs, so the electric bike cost twice what it does (2026-12-30).
    """
    for price, count, _, total in priced_counts(request):
        if {price, count} <= {v for v in row.values() if type(v) in (int, float)}:
            for key, value in row.items():
                if type(value) in (int, float) and value == total:
                    row[key] = None


# Rice "10 kg" at 250.000 is one sack; "10 ram" at 70.000 are ten.
MEASURES = {
    "kg",
    "g",
    "gr",
    "gam",
    "gram",
    "lit",
    "l",
    "ml",
    "m",
    "m2",
    "m3",
    "cm",
    "mm",
}
MEASURES |= {"tan", "ta", "yen", "can", "inch", "gb", "tb", "w"}


def count_from_name(sheet, row, request):
    """Move "10 ram" out of the name "Giấy A4 10 ram" when the row counts one "ram".

    Ten reams at 70.000 came to 70.000 (live 2027-01-02).
    """
    for column in sheet["columns"]:
        pair = _PRODUCT.fullmatch(str(column.get("formula") or ""))
        if not pair or row.get(pair[1]) not in (None, 1):
            continue
        count = next(c for c in sheet["columns"] if c["key"] == pair[1])
        if count.get("formula") or count.get("kind") not in ("int", "number"):
            continue
        for key, name in row.items():
            found = isinstance(name, str) and re.fullmatch(
                r"(.*\w)\s+(\d{1,5})\s+(\w+)", name.strip()
            )
            # A pack of 48 sold by the carton keeps its name: its unit is another.
            if (
                found
                and fold(found[3]) not in MEASURES
                and int(found[2]) not in _numbers_of(row).values()
                and fold(found[3]) in {fold(v) for v in row.values() if type(v) is str}
                and re.search(
                    rf"(?<![\w.,]){found[2]}\s+{re.escape(found[3])}\b", request
                )
            ):
                row[key], row[pair[1]] = found[1], int(found[2])
                return


def names_out_of_inputs(template, values, source):
    """Take the name of a row out of an input: "Đám cưới gia đình chú Tám" is one wedding.

    Measured 2026-12-28 on "khách mời đám cưới: gia đình chú Tám 5 người, …": the first guest
    ended up in the name of the event. Words the user wrote in one piece stay.
    """
    said = " ".join(source.split()).casefold()
    for sheet in template["sheets"]:
        part, column = values["sheets"][sheet["id"]], goods_column(sheet)
        names = [str(row.get(column["key"]) or "") for row in part["rows"] if column]
        for item in asked_inputs(sheet):
            held = part["inputs"].get(item["key"])
            if item.get("kind", "text") != "text" or not isinstance(held, str):
                continue
            if held.casefold() in said:
                continue
            for name in names:
                at = held.casefold().find(name.casefold())
                if len(name.split()) > 1 and at > 0:
                    held = held[:at].strip(" ,;:-–(")
                    part["inputs"][item["key"]] = held or None
                    break


def other_unit(item, value, source):
    """The user's words and unit for an amount of another unit than the input asks for.

    Live 2026-12-28 "nước 100 nghìn mỗi phòng" became the price of one m³ and every room paid
    nothing for water. ``per`` holds the units the input is made for, ``said`` the words one
    of which goes with the amount: a fee is no down payment.
    """
    if value is None or not (item.get("per") or item.get("said")):
        return "", ""
    for match in AMOUNT.finditer(source):
        if value not in amounts(match[0]):
            continue
        after = UNIT.match(source[match.end() :])
        unit = fold(after["unit"]) if after else ""
        words = clause(source, match)
        if not set(item.get("about") or ()) <= set(plain_words(words)):
            return words, ""
        plain = " ".join(plain_words(words))
        if item.get("said") and not any(word in plain for word in item["said"]):
            return words, ""
        if unit and item.get("per") and unit not in item["per"]:
            return words, unit
    return "", ""


def clause(source, match):
    """The part of a sentence around a match: "nước 100 nghìn mỗi phòng"."""
    before = re.search(r"[^,;.:\n]*$", source[: match.start()])[0]
    rest = re.match(r"[^,;.\n]*", source[match.end() :])[0]
    return " ".join((before + match[0] + rest).split())


def nameless_rows(template, values):
    """Titles of the name columns left empty beside filled cells.

    Measured 2026-12-28: a table of fees held what each pupil paid without saying who.
    """
    lost = []
    for sheet in template["sheets"]:
        name = goods_column(sheet)
        if name and any(
            row.get(name["key"]) in (None, "") and any(row.values())
            for row in values["sheets"][sheet["id"]]["rows"]
        ):
            lost.append(name["title"])
    return lost


def only_notes(template, values):
    """Whether every row keeps its figures in the notes, as marks of several subjects did in a
    table for one (measured 2026-12-28)."""
    found = False
    for sheet in template["sheets"]:
        name = goods_column(sheet)
        for row in values["sheets"][sheet["id"]]["rows"] if name else ():
            others = set(row) - {name["key"], "ghi_chu", "row"}
            if any(row[key] is not None for key in others):
                return False
            found = found or bool(re.search(r"\d", row.get("ghi_chu") or ""))
    return found


def sums_in_notes(template, values):
    """Notes that hold an amount the empty money cells of their row should hold.

    Measured 2026-12-28: "Chồng 18 triệu + Vợ 12 triệu" stood beside an empty income.
    """
    found = []
    for sheet in template["sheets"]:
        money = [c["key"] for c in asked_columns(sheet) if c.get("kind") == "money"]
        for row in values["sheets"][sheet["id"]]["rows"] if money else ():
            note = row.get("ghi_chu") or ""
            if AMOUNT.search(note) and amounts(note):
                if all(row.get(key) is None for key in money):
                    found.append(note)
    return found


def without_money_counts(row, columns, request):
    """Empty a quantity that is the money of its own row ("bán 120 triệu" sold no 120000000).

    Measured 2026-12-29 in a summary by region, which then added up 485000000 pieces.
    """
    money = {row[c["key"]] for c in columns if c.get("kind") == "money"} - {None, 0}
    for column in columns:
        value = row[column["key"]]
        if column.get("kind") in ("number", "int") and value in money:
            if value not in cost_sheet.counts(request):
                row[column["key"]] = None


def summed(values, phrase):
    """Whether every amount of a phrase is a part of a sum the host made (``added``)."""
    parts = {one for sums in values.get("added", {}).values() for one in sums}
    said = amounts(phrase)
    return bool(said) and {float(one) for one in said} <= {float(p) for p in parts}


def not_repeated(template, values):
    """What CORE left over without the facts it wrote into a cell as well."""
    text = accented(contents(template, values))
    held = held_figures(values)
    kept = []
    for phrase in values["left"]:
        figures = {float(a) for a in amounts(phrase)}
        if summed(values, phrase):
            continue
        first = next(iter(re.findall(r"[^\W_]+", phrase.casefold())), "")
        if not (figures and figures <= held and first in text):
            kept.append(phrase)
    return kept


def held_figures(values):
    """Every number that stands in a cell."""
    return {
        float(v)
        for part in values["sheets"].values()
        for v in (
            *part["inputs"].values(),
            *(c for r in part["rows"] for c in r.values()),
        )
        if type(v) in (int, float)
    }


def lost_names(template, values, source):
    """The user's words around a name that stands nowhere in the table: "giáo viên cô Thu"."""
    text = accented(
        " ".join([contents(template, values), values["title"], *values["left"]])
    )
    lost = []
    for clause_ in re.split(r"[,;:.\n]\s+|[,;:.]$", source):
        words = re.findall(r"[^\W\d_]+", clause_)
        names = [word for word in words[1:] if word.istitle() and len(word) > 1]
        figures = {float(a) for a in amounts(clause_)}
        if figures and figures <= held_figures(values):
            # "thưởng Tết mỗi người 1 triệu" stands under "Thưởng".
            continue
        if any(
            word.casefold() not in text and fold(word) not in ABOUT_FILE
            for word in names
        ):
            lost.append(clause_.strip())
    return lost


def cycled(template, values):
    """Whether the rows of the months hold the same few rows over and over.

    Three products, worked out in the turn before, became the sales of twelve months, each of
    them four times (live 2027-01-02). One amount for every month is a fixed one. A week with
    the same meeting every morning holds no amounts.
    """
    for sheet in template["sheets"]:
        keys = [
            column["key"]
            for column in asked_columns(sheet)
            if column.get("kind") in ("money", "number")
        ]
        rows = [
            tuple(row.get(key) for key in keys)
            for row in values["sheets"][sheet["id"]]["rows"]
        ]
        size = len(set(rows))
        if (
            sheet["rows"].get("fixed")
            and 1 < size <= len(rows) // 2
            and len(set(rows[:size])) == size
            and all(row == rows[n % size] for n, row in enumerate(rows))
        ):
            return True
    return False


# "Tổng duyệt" and "Tổng kết" are items of a programme.
RESULT_ROW = re.compile(
    r"(?:tong (?:cong(?! ty)|chi|thu|doanh|von|tien|loi|gia tri)(?! ky)|loi nhuan|con lai|chenh lech)\b"
)


def result_rows(template, values):
    """Whether rows of the table only name a result: "Tổng chi phí", "Lợi nhuận".

    The income, the costs and the profit of 500 chickens became four jobs in a diary
    (live 2027-01-02).
    """
    texts = [
        [text for text in row.values() if type(text) is str]
        for sheet in template["sheets"]
        # Profit is a line of its own where two periods are compared.
        if any(column.get("kind") == "money" for column in sheet["columns"])
        for row in values["sheets"][sheet["id"]]["rows"]
        if "row" not in row
    ]
    results = [
        any(map(RESULT_ROW.match, map(fold, row)))
        or bool(row and BEST_ROW.fullmatch(" ".join(row[0].lower().split())))
        for row in texts
    ]
    # A table that holds only results was given that way.
    return any(results) and not all(results)


def named_twice(template, values):
    """Whether rows are named like the fields above the table.

    Three firms that let cars stood as the three suppliers and as their goods too, so each
    had its price under the wrong one (measured 2027-01-02).
    """
    for sheet in template["sheets"]:
        part = values["sheets"][sheet["id"]]
        above = {fold(v).strip() for v in part["inputs"].values() if type(v) is str}
        # Different names: a shop has the same words in its book every day.
        names = {
            next((fold(v).strip() for v in row.values() if type(v) is str), "")
            for row in part["rows"]
            if "row" not in row
        }
        if len((names - {""}) & above) > 1:
            return True
    return False


def names_a_result(template, text, request=""):
    """Whether words without a figure only name a column that the table works out.

    "Ai còn nợ quá Tết thì tính thêm lãi" of the request itself is a wish of its own.
    """
    words = plain_words(text)
    said = f" {' '.join(words)} "
    own = said in f" {' '.join(plain_words(request))} "
    return not re.search(r"\d", text) and any(
        len(title := plain_words(column["title"])) > 1
        and (not own or len(title) * 2 >= len(words))
        and column.get("formula")
        and f" {' '.join(title)} " in said
        for sheet in template["sheets"]
        for column in sheet["columns"]
    )


# "Món cao nhất" of the answer before is no product, "Nho Nhật" is one.
BEST_ROW = re.compile(
    r"(?:\w+ ){0,3}(?:cao|thấp|nhiều|ít|lớn|nhỏ|rẻ|đắt|tốt) nhất"
    r"|(?:\w+ ){0,3}(?:thap|nhieu|it|lon|re|dat|tot) nhat"
)


USED = re.compile(
    r"\b(?:dùng|xài|tiêu thụ|sử dụng|hết|dung|xai|tieu thu|su dung|used?)\b",
    re.IGNORECASE,
)


OLD_READING = re.compile(
    r"\b(?:cu|(?:thang|ky) truoc|dau (?:ky|thang)|chi so|cong to|dong ho)\b"
)


def is_used(value, source):
    """Whether the user calls a figure what was used, and not what the meter says."""
    text, figure = fold(source), re.escape(f"{value:g}")
    if value >= 1000 and value == int(value):
        figure = rf"{int(value) // 1000}\.?{int(value) % 1000:03d}"
    figure = rf"(?<![\d.,]){figure}(?![\d]|[.,]\d)"
    used = r"\b(?:dung|xai|tieu thu|su dung|het|used?)\W+(?:\w+\W+){0,2}"
    unit = r"\s*(?:kwh|so|ky|chu|m3|khoi)\b"
    return bool(
        re.search(used + figure, text)
        or (re.search(figure + unit, text) and not OLD_READING.search(text))
    )


def with_use_in_place(template, values, source):
    """Move what was used out of the column of the old reading, in place.

    At 3.500 đồng for each of 120 units nobody had anything to pay (live 2027-01-02).
    """
    said = f" {' '.join(plain_words(source))} "
    for sheet in template["sheets"] if USED.search(source) else ():
        columns = {column["key"]: column for column in sheet["columns"]}
        rows = values["sheets"][sheet["id"]]["rows"]
        for column in sheet["columns"]:
            if column.get("kind") != "money":
                continue
            for new, old in re.findall(
                r"\{(\w+)\}\s*-\s*\{(\w+)\}(?!\s*\*)", str(column.get("formula") or "")
            ):
                if any(
                    key not in columns
                    or columns[key].get("kind") not in ("int", "number")
                    for key in (new, old)
                ):
                    continue
                title = " ".join(plain_words(columns[old]["title"]))
                held = [row[old] for row in rows if row.get(old)]
                if (
                    f" {title} " in said
                    or any(row.get(new) for row in rows)
                    or not all(is_used(value, source) for value in held)
                ):
                    continue
                for row in rows:
                    if row.get(old):
                        row[new] = row.pop(old)


def months_made_up(template, values, source):
    """Whether figures stand under months that neither the user nor the last reply names.

    The sales of three products were those of January, February and March (live 2027-01-02).
    """
    if re.search(r"\b(?:thang|quy|t\d{1,2}|months?|nam)\b", fold(source)):
        return False
    for sheet in template["sheets"]:
        months = {
            row.get("id")
            for row in sheet["rows"].get("fixed") or []
            for cell in list(row.get("cells", {}).values())[:1]
            if ONE_MONTH.fullmatch(str(cell))
        }
        if any(
            row.get("row") in months and _numbers_of(row)
            for row in values["sheets"][sheet["id"]]["rows"]
        ):
            return True
    return False


INCOME = re.compile(r"\b(?:thu|doanh thu|tien ban)\b")
OUTLAY = re.compile(r"\b(?:chi|chi phi|don gia|gia von)\b")
SOLD = re.compile(
    r"\b(?:ban|thu (?:duoc|ve))\b|\bdoanh thu\W{1,3}(?:(?:la|dat|duoc)\W)?\W*\d"
)


def sales_as_costs(template, values, source):
    """Whether the sales the user names stand among the costs, and nothing was earned.

    500 chickens sold at 120.000 were a cost of the diary, which then showed a loss of 60
    million (live 2027-01-02).
    """
    said = fold(source)
    if not source.isascii():
        # "Bạn" sells nothing and "còn lại" is no profit.
        own = unicodedata.normalize("NFC", source).lower()
        said = re.sub(r"\b(?:ban|lai)\b", " ", said)
        said += " ban" * bool(re.search(r"\bbán\b", own))
        said += " lai" * bool(re.search(r"\b(?:lãi|lời)\b", own))
    said = said.replace("con lai", " ")
    if not SOLD.search(said) or not re.search(r"\b(?:doanh thu|loi nhuan|lai)\b", said):
        return False
    for sheet in template["sheets"]:
        money = [c for c in asked_columns(sheet) if c.get("kind") == "money"]
        titles = {column["key"]: fold(column["title"]) for column in money}
        earned = {key for key, title in titles.items() if INCOME.search(title)}
        spent = {key for key, title in titles.items() if OUTLAY.search(title)} - earned
        rows = values["sheets"][sheet["id"]]["rows"]
        filled = {key for row in rows for key in titles if row.get(key)}
        if earned and filled & spent and not filled & earned:
            return True
    return False


def in_hours(template, values, source):
    """Whether days the user counts would stand under titles that say hours.

    Live 2027-01-02: 26 days at 300.000 were told as 26 hours.
    """
    said = fold(source)
    if re.search(r"\b(?:gio|tieng|hours?)\b|\d ?h\b", said) or "ngay" not in said:
        return False
    days = {float(n) for n in re.findall(r"\b(\d+) ngay\b", said)}
    return any(
        row.get(column["key"]) in days
        for sheet in template["sheets"]
        for column in sheet["columns"]
        if column.get("kind") in ("int", "number")
        and re.search(r"\bgio\b", fold(column["title"]))
        for row in values["sheets"][sheet["id"]]["rows"]
    )


DAY_WAGE = re.compile(
    r"\bluong (?:(?:mot|moi|1) )?ngay (?:la )?\d"
    r"|\bluong\b[^,;.]{0,25}?\d[\d.,]* ?(?:k|nghin|ngan|trieu|tr|dong|d)? ?"
    r"(?:/|mot|moi|1) ?ngay\b"
)


def wages_of_a_day(template, values, source):
    """Whether the wage of a day would stand, or be left out, in a table of monthly wages.

    Live 2027-01-02: "lương ngày 300 nghìn làm 26 ngày" became 300.000 for the whole month,
    and another time every wage was empty.
    """
    said = fold(source)
    if not DAY_WAGE.search(said) or re.search(
        r"\bluong (?:co ban|cung|thang)\b|(?:/ ?|mot |moi |1 )thang\b", said
    ):
        return False
    return any(
        values["sheets"][sheet["id"]]["rows"]
        for sheet in template["sheets"]
        for column in sheet["columns"]
        if column.get("kind") == "money"
        and re.fullmatch(r"luong (?:thang|co ban|cung)", fold(column["title"]))
    )


def one_list(template, values, source=""):
    """Whether a table made to cross two things got rows that name only one of them.

    The pupils of four classes became five sheets of months and goods, all but one empty
    (live 2027-01-02).
    """
    cross = template.get("pivot")
    if not cross:
        return False
    period = cross.get("period") or {}
    across = {cross["column"]}
    if re.search(r"\b(?:thang|ngay|quy|tuan)\b|\d/\d", fold(source)):
        # A month nobody spoke of is the model's own.
        across |= {period.get("month"), period.get("day")}
    rows = values["sheets"][cross["data"]]["rows"]
    return bool(rows) and not any(
        row.get(key) is not None for row in rows for key in across
    )


# A day, a year, a class, a room, a phone number and money are no marks or readings.
NO_MARK = re.compile(
    r"\d[\d.,]*\s*(?:nghìn|ngàn|k|triệu|trieu|tr|tỷ|tỉ|đồng|đ|vnđ|vnd)(?!\w)(?:\s*\d+)?"
    r"|\d+(?:/\d+)+|0\d{2,3}(?:[ .]\d{3}){2}|\d{7,}|(?<!\d)(?:19|20)\d\d(?!\d)"
    r"|(?<!\w)(?:phòng|lớp|khối|tổ|nhóm|học kỳ|kỳ|quý|tháng|năm|tuần|ngày|thứ|số|câu|bài)"
    r"\s+\d+",
    re.IGNORECASE,
)


def idle(template, values, source, today):
    """Whether a result the user names stays empty for want of figures they do not have.

    The marks of two subjects stood as two tests of one, and the average the user asked for
    waited for the exams (live 2027-01-02). An amount that waits for its price is no such case.
    """
    said, cells = " ".join(plain_words(source)), None
    for sheet in template["sheets"]:
        given = values["sheets"][sheet["id"]]["rows"]
        columns = {column["key"]: column for column in sheet["columns"]}
        counts = [k for k, c in columns.items() if c.get("kind") in ("int", "number")]
        figures = re.findall(r"(?<!\w)\d+(?:[.,]\d+)?(?!\w)", NO_MARK.sub(" ", source))
        if len(figures) <= len(given) and not any(
            type(row.get(k)) in (int, float) for row in given for k in counts
        ):
            # Only names so far: the user fills in the rest. With a figure or more for each
            # of them, the marks the user gave would be lost (measured 2027-01-02).
            continue
        for place, column in enumerate(sheet["columns"], 1):
            title = plain_words(column["title"])[:2]
            named = len(title) == 2 and f" {' '.join(title)} " in f" {said} "
            twins = [plain_words(c["title"])[:2] == title for c in sheet["columns"]]
            if sum(twins) > 1:
                # "Chi phí" is no name of “Chi phí một đơn”.
                continue
            if not given or not column.get("formula") or not named:
                continue
            read = {*re.findall(r"\{(\w+)", column["formula"])} & {*columns}
            empty = [
                columns[key].get("kind")
                for key in read
                if not columns[key].get("formula")
                and all(row.get(key) in (None, "") for row in given)
            ]
            if not empty or "money" in empty:
                continue
            cells = cells or Results(workbook(template, values), today)
            first = Page(sheet, values).first
            shown = [
                cells.shown(sheet["name"], first + at, place)
                for at in range(len(given))
            ]
            if all(value in (None, "") for value in shown):
                return True
    return False


def nothing_comes_out(template, values, today):
    """Whether no row of the table works anything out, though it has columns that should.

    What four friends had paid stood as their wages in a table of bonuses, with no result
    (measured 2027-01-02). Only asked for a table made from an answer that had its results,
    and where money was written: a shopping list waits for its prices.
    """
    if not any(
        row.get(column["key"])
        for sheet in template["sheets"]
        for column in sheet["columns"]
        if column.get("kind") == "money" and not column.get("formula")
        for row in values["sheets"][sheet["id"]]["rows"]
    ):
        return False
    cells, asked = Results(workbook(template, values), today), False
    for sheet in template["sheets"]:
        first, rows = Page(sheet, values).first, values["sheets"][sheet["id"]]["rows"]
        for place, column in enumerate(sheet["columns"], 1):
            if not column.get("formula") or column.get("kind") not in FIGURE_KINDS:
                continue
            asked = asked or bool(rows)
            for at in range(len(rows)):
                value = cells.shown(sheet["name"], first + at, place)
                if type(value) in (int, float):
                    return False
    return asked


FIGURE_KINDS = ("money", "number", "int")


def one_sided(template, values):
    """Whether a table made to compare got one offer alone, or the same amounts on both sides.

    Three internet plans became three goods of "Nhà cung cấp 1", which was the cheapest every
    time, and nothing was worked out for the year (2026-12-30).
    """
    for sheet in template["sheets"]:
        money = [
            column["key"]
            for column in asked_columns(sheet)
            if column.get("kind") in ("money", "number")
        ]
        rows = [
            [row[key] for key in money if row.get(key) is not None]
            for row in values["sheets"][sheet["id"]]["rows"]
        ]
        rows = [row for row in rows if row]
        if len(rows) > 1 and all(len(row) > 1 and len(set(row)) == 1 for row in rows):
            # The same plans as "Kỳ trước" and "Kỳ này", with no difference in any row.
            return True
        sides = {}
        for column in asked_columns(sheet):
            if column.get("group") and column.get("kind") == "money":
                sides.setdefault(column["title"], []).append(column["key"])
        for keys in sides.values():
            rows = values["sheets"][sheet["id"]]["rows"]
            filled = {key for row in rows for key in keys if row.get(key) is not None}
            if len(keys) > 2 and len(filled) == 1:
                return True
    return False


def mostly_unplaced(template, values, none, least=3):
    """Whether the table holds fewer of the user's facts than it leaves out.

    With ``least`` 2 as many left out as held is enough to look for a better template.
    """
    if only_notes(template, values):
        return True
    left = len({*values["left"], *none})
    held = sum(
        value is not None
        for part in values["sheets"].values()
        for value in part["inputs"].values()
    ) + sum(
        any(value is not None for value in row.values())
        for part in values["sheets"].values()
        for row in part["rows"]
    )
    return left >= least and left > held - (least < 3)


def without_echoes(rows):
    """The rows without those that only repeat what every row holds.

    Measured 2026-12-28: a duty roster of three days had four more rows with the shift alone.
    """
    shared = {
        key: value
        for key, value in (rows[0].items() if rows else ())
        if all(row.get(key) == value for row in rows)
    }
    if any(isinstance(value, (int, float)) for value in shared.values()):
        # Four people of the same pay whose names were not given.
        return rows
    own = [
        r for r in rows if any(v is not None and k not in shared for k, v in r.items())
    ]
    return own or rows


def number_rows(sheet, rows, size, source):
    """Name the rows "Phòng 1", "Phòng 2" when the user only says how many there are."""
    column = next((c for c in sheet["columns"] if c.get("others")), None)
    if column and rows and size:
        # Four people share the costs and two of them have a name.
        empty = {c["key"]: None for c in asked_columns(sheet)}
        for number in range(len(rows) + 1, int(min(size, MOST_GIVEN)) + 1):
            rows.append(empty | {column["key"]: f"{column['others']} {number}"})
    column = next((c for c in sheet["columns"] if c.get("numbered")), None)
    if not column:
        return
    plain = fold(source)
    word = next(
        (w for w in column["numbered"] if re.search(rf"\d {fold(w)}\b", plain)),
        column["numbered"][0],
    )
    # "Phòng 2" alone is left when CORE numbered the rooms and only some numbers were given.
    own = re.compile(rf"{word} \d+", re.IGNORECASE)
    named = [row[column["key"]] for row in rows if row.get(column["key"])]
    if len(named) == len(rows) > 0 or not all(map(own.fullmatch, named)):
        return
    if not rows and size:
        empty = {c["key"]: None for c in asked_columns(sheet)}
        rows.extend(dict(empty) for _ in range(int(min(size, MOST_GIVEN))))
    for number, row in enumerate(rows, 1):
        row[column["key"]] = f"{word} {number}"


def without_place(found, named, source):
    """The facts no cell holds: the host's own finds, then those CORE copied from the user."""
    said = f" {' '.join(plain_words(source))} "
    kept = []
    for phrase in (*found, *named):
        words = " ".join(plain_words(phrase))
        if not words or f" {words} " not in said:
            continue
        if not any(f" {words} " in f" {' '.join(plain_words(k))} " for k in kept):
            kept = [k for k in kept if " ".join(plain_words(k)) not in words]
            kept.append(" ".join(phrase.split()).strip(" ,.;:"))
    return kept


DAY_SAID = re.compile(
    r"(?<![\d/.,-])0?(?P<day>\d{1,2})(?:[/.-]| thang )0?(?P<month>\d{1,2})"
    r"(?:(?:[/.-]| nam )(?P<year>\d{4}))?(?![\d/])"
)
BEFORE_DAY = re.compile(r"\b(?:ngay|tu|den|toi|(?<!tra )truoc|sau|hom|vao|han)\s*$")


def lost_days(template, values, source):
    """The days the user names that stand in no cell, as typed ("01/01/2027")."""
    held = set()
    for sheet in template["sheets"]:
        part = values["sheets"][sheet["id"]]
        days = [c for c in sheet["columns"] if c.get("kind") == "date"]
        held |= {
            part["inputs"].get(i["key"])
            for i in sheet.get("inputs", ())
            if i.get("kind") == "date"
        }
        for row in part["rows"]:
            held |= {row.get(c["key"]) for c in days}
            for column in sheet["columns"]:
                first, count = row.get(column.get("until")), row.get(column["key"])
                if column.get("until") and first and count:
                    held.add(first + count - (0 if column.get("apart") else 1))
    days = {FIRST_DAY + timedelta(days=int(serial)) for serial in held if serial}
    known = {(day.day, day.month) for day in days}
    texts = [values["title"], values["period"], *values["left"]]
    for sheet in values["sheets"].values():
        cells = [*sheet["inputs"].values()]
        cells += [value for row in sheet["rows"] for value in row.values()]
        texts += [value for value in cells if isinstance(value, str)]
    for match in DAY_SAID.finditer(fold("\n".join(texts))):
        known.add((int(match["day"]), int(match["month"])))
    lost, plain = {}, fold(source)
    # ``fold`` keeps the place of each letter unless spaces were doubled.
    typed = " ".join(source.split())
    typed = typed if len(typed) == len(plain) else plain
    for match in DAY_SAID.finditer(plain):
        day, month = int(match["day"]), int(match["month"])
        sure = match["year"] or BEFORE_DAY.search(plain[: match.start()])
        if sure and 1 <= day <= 31 and 1 <= month <= 12 and (day, month) not in known:
            before = re.search(r"[^,;.:\n]*$", typed[: match.start()])[0]
            lost[day, month] = (before + typed[match.start() : match.end()]).strip()
    return list(lost.values())


def prices_from_notes(template, values):
    """Put "giá 95 nghìn" of a note into the empty price column of the same goods.

    Measured 2026-12-28: the price of cement stood in the notes of what came in, and the value
    of the stock stayed empty. The words of the note have to be words of the column title.
    """
    homes = [
        (sheet, column, name)
        for sheet in template["sheets"]
        if (name := goods_column(sheet))
        for column in asked_columns(sheet)
        if column.get("kind") == "money"
    ]
    for sheet in template["sheets"]:
        notes = [c["key"] for c in asked_columns(sheet) if c["key"] == "ghi_chu"]
        own = goods_column(sheet)
        for row in values["sheets"][sheet["id"]]["rows"] if notes and own else ():
            match = AMOUNT.search(row.get("ghi_chu") or "")
            readings = amounts(match[0]) if match else set()
            words = AMOUNT.sub(" ", row.get("ghi_chu") or "")
            words = set(plain_words(words))
            if len(readings) != 1 or not words:
                continue
            for home, column, name in homes:
                if not words <= set(plain_words(column["title"])):
                    continue
                same = [
                    other
                    for other in values["sheets"][home["id"]]["rows"]
                    if fold(other.get(name["key"]) or "")
                    == fold(row.get(own["key"]) or "")
                    and other.get(name["key"])
                    and other.get(column["key"]) is None
                ]
                if len(same) == 1:
                    same[0][column["key"]], row["ghi_chu"] = float(*readings), None
                    break


def prices_by_word(template, values, source):
    """Move "12 bao giá 310 nghìn" from the column of a whole cost to the price of one unit."""
    said = {
        value
        for match in AMOUNT.finditer(source)
        if fold(source[: match.start()]).split()[-1:] == ["gia"]
        for value in amounts(match[0])
    }
    for sheet in template["sheets"]:
        money = [c for c in asked_columns(sheet) if c.get("kind") == "money"]
        prices = [c["key"] for c in money if fold(c["title"]) == "don gia"]
        for row in values["sheets"][sheet["id"]]["rows"] if prices else ():
            wrong = [
                c["key"]
                for c in money
                if row.get(c["key"]) in said and c["key"] != prices[0]
            ]
            if len(wrong) == 1 and row.get(prices[0]) is None:
                row[prices[0]], row[wrong[0]] = row[wrong[0]], None


def days_by_word(template, values, source):
    """Move a day to the column the word before it names: "giao 05/01" is no "Ngày đặt"."""
    plain = fold(source)
    for sheet in template["sheets"]:
        days = [c for c in asked_columns(sheet) if c.get("kind") == "date"]
        for row in values["sheets"][sheet["id"]]["rows"] if len(days) > 1 else ():
            for column in days:
                if (serial := row.get(column["key"])) is None:
                    continue
                day = FIRST_DAY + timedelta(days=serial)
                before = re.findall(
                    rf"([a-z]+) (?:ngay |vao |hom )*0?{day.day}(?:[/.-]| thang )0?{day.month}\b",
                    plain,
                )
                if len(before) != 1 or before[0] in plain_words(column["title"]):
                    continue
                homes = [
                    c["key"]
                    for c in days
                    if before[0] in plain_words(c["title"])
                    and row.get(c["key"]) is None
                ]
                if len(homes) == 1:
                    row[homes[0]], row[column["key"]] = serial, None


def goods_column(sheet):
    """The text column titled as a name ("Tên hàng", "Họ và tên"), or the first one."""
    texts = [
        c for c in asked_columns(sheet) if c.get("kind", "text") in ("text", "short")
    ]
    named = (c for c in texts if "ten" in plain_words(c["title"]))
    return next(named, name_column(sheet))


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


def list_groups(template, values):
    """Give a summary one row for each group that stands in the data it adds up.

    Measured 2026-12-29: CORE listed two of the four pairs of seller and goods, and the summary
    came to 10 million of the 21 million sold.
    """
    for sheet in template["sheets"]:
        columns = asked_columns(sheet)
        others = {(c.get("like") or "").partition("!")[0] for c in columns}
        if "open" not in sheet["rows"] or len(others) != 1 or "" in others:
            continue
        keys = [(c["key"], c["like"].partition("!")[2]) for c in columns]
        part, groups = values["sheets"][sheet["id"]], {}
        data = values["sheets"][others.pop()]["rows"]
        named = [{key: row.get(theirs) for key, theirs in keys} for row in data]
        named = [row for row in named if all(row.values())]
        # A group of CORE's own ("Tháng 10" among the regions) adds nothing up.
        for row in named or part["rows"]:
            if all(row.get(key) for key, _ in keys):
                name = tuple(str(row[key]).casefold() for key, _ in keys)
                groups.setdefault(name, row)
        part["rows"] = list(groups.values())


def lost_measures(template, values, request):
    """The figures said with the word of a column that stands empty: "34 tuổi" under "Tuổi"."""
    empty, held = set(), set()
    for sheet in template["sheets"]:
        rows = values["sheets"][sheet["id"]]["rows"]
        # "3 người" are the three rows, not the empty "Số người phụ thuộc".
        held.add(str(len(rows)))
        for row in rows:
            for value in row.values():
                held.update(re.findall(r"\d+", str(value)))
        for column in asked_columns(sheet) if rows else ():
            if all(row.get(column["key"]) is None for row in rows):
                empty.update(plain_words(column["title"]))
    said = re.finditer(r"(?<![\d.,/])(\d{1,3})\s+([^\W\d_]+)", request)
    return list(
        dict.fromkeys(
            match[0]
            for match in said
            if match[1] not in held and set(plain_words(match[2])) & empty
        )
    )


# ---------------------------------------------------------------------------------------------
# Writing the workbook.


COUNTED = re.compile(r"(?<![\d.,/-])(\d{2,6})\s+([^\W\d_]+)")
NO_COUNT = frozenset(
    "nghin ngan trieu ty dong d vnd k ngay thang nam tuan gio phut quy den toi".split()
)


def lost_counts(values, request):
    """The numbers of things the user gave that stand in no cell: "200 cái".

    A count under a title that has not the user's word for it was lost without a word.
    """
    held = held_figures(values)
    text = " ".join(str(item) for item in values["left"])
    for part in values["sheets"].values():
        held.add(float(len(part["rows"])))
        for value in (
            *part["inputs"].values(),
            *(v for r in part["rows"] for v in r.values()),
        ):
            if isinstance(value, str):
                text += f" {value}"
    noted = {float(figure) for figure in re.findall(r"\d+", text)}
    return list(
        dict.fromkeys(
            match[0]
            for match in COUNTED.finditer(request)
            if fold(match[2]) not in NO_COUNT and float(match[1]) not in held | noted
        )
    )


def without_held(values, phrases):
    """The phrases said to have no cell without those whose figures all stand in the cells."""
    held, kept = held_figures(values), []
    # "Báo mặt hàng nào dưới 100" is the limit above the table.
    inputs = {
        float(value)
        for part in values["sheets"].values()
        for value in part["inputs"].values()
        if isinstance(value, (int, float)) and value > 1
    }
    for part in values["sheets"].values():
        for row in part["rows"]:
            for value in row.values():
                if isinstance(value, str):
                    held |= {float(figure) for figure in re.findall(r"\d+", value)}
    for phrase in phrases:
        if any(round(12 * rate, 6) / 100 in held for rate in monthly_rates(phrase)):
            # "Lãi 0,5% một tháng" stands as 6% a year.
            continue
        said = [float(f) for f in re.findall(r"(?<![\d.,])\d+(?![\d.,%])", phrase)]
        placed = said and set(said) <= inputs
        if "%" in phrase or not placed and (len(said) < 2 or not set(said) <= held):
            kept.append(phrase)
    return kept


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
        self.notes = list(sheet.get("notes", ()))
        asked = (values.get("charts") or {}).get(sheet["id"]) or ()
        self.charts = [*sheet.get("charts", ()), *asked]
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
    if kind == "money" and value is not None and float(value) % 1:
        shown = "#,##0.00"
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
    for chart in page.charts:
        charts.append(drawn_chart(page, chart, f"A{row + 2}"))
        row += CHART_ROWS + 1
    notes = []
    for text in page.notes:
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


DATED = "Ngày ... tháng ... năm ..."


def write_signs(page, rows, merges, heights, row):
    """Places to sign under the table, spread over its width."""
    signs = page.sheet.get("signs") or ()
    if not signs or page.wide < len(signs):
        return row
    official = bool(page.sheet.get("form"))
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
    if len(signs) == 1:
        # One person signs on the right, as on the forms of the law, with room for the title.
        at = page.wide - 1
        while at and sum(page.widths[at:]) < len(signs[0]) + 4:
            at -= 1
        starts = [at]
    if official:
        # The forms are dated over the last signature.
        dated = [{"value": None} for _ in range(page.wide)]
        dated[starts[-1]] = {"value": DATED, "italic": True, "align": "center"}
        rows[row] = dated
        if page.wide - starts[-1] > 1:
            last = column_letters(page.wide)
            merges.append(f"{column_letters(starts[-1] + 1)}{row}:{last}{row}")
        row += 1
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
    start, last = page.first, page.last
    if chart.get("rows"):
        start, last = (page.first + place for place in chart["rows"])
    elif "open" in page.sheet["rows"]:
        filled = [place for place, row in enumerate(page.rows) if row.get("cells")]
        last = page.first + filled[-1] if filled else page.last
    first, end = page.letters[chart["values"][0]], page.letters[chart["values"][-1]]
    names = page.letters[chart["names"]]
    return dict(
        type=chart["type"],
        title=chart["title"],
        data=f"{first}{start if chart.get('rows') else page.header[1]}:{end}{last}",
        categories=f"{names}{start}:{names}{last}",
        titles_from_data=not chart.get("rows"),
        anchor=anchor,
    )


def workbook(template, values):
    """The decoded workbook plan of a template with the checked values of the user."""
    pages = [Page(sheet, values) for sheet in template["sheets"]]
    # A printed form of the law gets no line of its own; the answer still names the facts.
    if values.get("left") and not pages[0].sheet.get("form"):
        pages[0].notes.append(f"Thông tin khác: {'; '.join(values['left'])}.")
    writer = Writer(pages)
    sheets = [write_sheet(page, writer) for page in pages]
    if pivot := template.get("pivot"):
        data = next(page for page in pages if page.sheet["id"] == pivot["data"])
        table = sheet_pivot.pivot_sheet(pivot, data)
        sheets += [table] if table else []
    return {"title": values.get("title") or template["name"], "sheets": sheets}


# ---------------------------------------------------------------------------------------------
# What the answer must say.


def spoken_title(column):
    """The title of a column inside a sentence: "BHXH (công ty đóng)", "tiền thuê"."""
    title = " ".join(
        word if len(word) > 1 and word.isupper() else word.lower()
        for word in column["title"].split()
    )
    group = column.get("group")
    return f"{title} ({group.lower()})" if group else title


SHORT_DATE = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?:/\d{4})?(?![\d/])")


def without_reached_days(left, found):
    """The phrases without a place, less the days a formula of the table comes to.

    Measured 2026-12-29: "thuê 3/1 trả 5/1" is two days in the table, whose formula gives back
    05/01, and the answer said that "trả 5/1" had no cell. ``found`` is what ``results`` gives.
    """
    shown = " ; ".join(str(value) for part in found for _, value in part)
    reached = {(int(m[1]), int(m[2])) for m in SHORT_DATE.finditer(shown)}
    kept = []
    for phrase in left:
        days = {(int(m[1]), int(m[2])) for m in SHORT_DATE.finditer(phrase)}
        others = re.search(r"\d", SHORT_DATE.sub("", phrase))
        if not days or others or not days <= reached:
            kept.append(phrase)
    return kept


def results(template, values, today):
    """What the formulas come to: (name, shown value) of the totals, then of each named row.

    A result of 0 or none at all is not told: it says that the user still has to fill in.
    """
    pages = [Page(sheet, values) for sheet in template["sheets"]]
    found = Results(workbook(template, values), today)
    totals, lines = [], []

    def add(kept, name, page, field, row, column):
        value = found.shown(page.sheet["name"], row, column)
        kind = field.get("kind", "text")
        if kind == "money" and isinstance(value, float):
            # As the cell shows it: no part of a đồng.
            value = float(round(value))
        if isinstance(value, (int, float)) and value and kind != "text":
            kept.append((name, shown_value(field, value)))

    for page in pages:
        for item in page.items:
            if "formula" in item:
                row = page.input_rows[item["key"]]
                add(totals, item["label"], page, item, row, page.value_at)
        for place, row in enumerate(page.rows):
            name = next(iter(row.get("cells", {}).values()), None)
            at = page.first + place
            for number, column in enumerate(page.columns, 1):
                if row.get("sum") and column.get("by_row"):
                    title = f"{name}, {spoken_title(column)}"
                    add(totals, title, page, column, at, number)
        for place, total in enumerate(page.totals, 1):
            for number, column in enumerate(page.columns, 1):
                if column["key"] in total.get("cells", {}):
                    name = f"{total['label']}, {spoken_title(column)}"
                    add(totals, name, page, column, page.last + place, number)
        if "count" in page.sheet["rows"]:
            # The balance of the savings at the end: the last amount of the last period.
            ends = [
                (number, column)
                for number, column in enumerate(page.columns, 1)
                if column.get("kind") == "money" and not column.get("total")
            ]
            for number, column in ends[-1:]:
                title = f"Kỳ cuối, {spoken_title(column)}"
                add(totals, title, page, column, page.last, number)
        name = goods_column(page.sheet)
        given = values["sheets"][page.sheet["id"]]["rows"] if name else []
        for place, row in enumerate(given[:MOST_GIVEN]):
            for number, column in enumerate(page.columns, 1):
                if column.get("formula") and row.get(name["key"]):
                    title = f"{row[name['key']]}, {spoken_title(column)}"
                    add(lines, title, page, column, page.first + place, number)
    return totals, lines


def without_count(template, values):
    """The rows whose price is there and whose amount is not, and what they wait for.

    Only a product is an amount of the total: the cost of one order is a quotient.

    Measured 2026-12-28: a flight of 3.200.000 without a count was not in the total.
    """
    found = []
    for sheet in template["sheets"]:
        name = goods_column(sheet)
        asked = {c["key"]: c for c in asked_columns(sheet)}
        amounts_of = [
            [asked[key] for key in column["when"]]
            for column in sheet["columns"]
            if column.get("kind") == "money"
            and column.get("when")
            and "*" in str(column.get("formula"))
            and set(column["when"]) <= set(asked)
        ]
        for row in (values["sheets"].get(sheet["id"]) or {}).get("rows") or ():
            for needs in amounts_of if name and row.get(name["key"]) else ():
                empty = [c["title"] for c in needs if row.get(c["key"]) is None]
                money = [c for c in needs if c.get("kind") == "money"]
                if empty and any(row.get(c["key"]) is not None for c in money):
                    found.append(
                        f"{row[name['key']]} (thiếu {', '.join(empty).lower()})"
                    )
    return list(dict.fromkeys(found))


def waiting(template, values):
    """The names of the inputs and input columns that are still empty."""
    names = []
    for sheet in template["sheets"]:
        part = (values.get("sheets") or {}).get(sheet["id"]) or {}
        given, rows = part.get("inputs") or {}, part.get("rows") or []
        for item in asked_inputs(sheet):
            empty = given.get(item["key"]) is None and item.get("value") is None
            if empty and not item.get("optional"):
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
    if left := values.get("left"):
        lines.append(
            "CẢNH BÁO: mẫu không có ô riêng cho các thông tin sau, chúng chưa được tính vào bảng: "
            + "; ".join(left)
            + ". Hãy nói rõ."
        )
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
