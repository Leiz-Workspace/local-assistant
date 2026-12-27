"""Check the days and shifts of a planned table against the calendar and the request (ADR-233).

Measured 2026-12-27 on two sets of requests: a roster put "Chủ Nhật" beside 28/12/2026, a
Monday, and moved every day after it; a study plan "trong 2 tuần" had seven days; a roster of
three shifts gave each day one. The host can count all of these.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import re

from src.application.services.file_claim_guard import fold
from src.application.services.stated_details import DAY_NAMES, weekdays
from src.application.services.vietnam_calendar import (
    SPANS,
    coming_date,
    make_date,
    stated_dates,
)

DAY_CELL = re.compile(
    r"^\s*(?:thứ (?:hai|ba|tư|năm|sáu|bảy|[2-7])|chủ nhật|t[2-7]|cn)\s*$", re.IGNORECASE
)
DATE_CELL = re.compile(
    r"^\s*(?:ngày )?(\d{1,2})(?:/| tháng )(\d{1,2})(?:(?:/| năm )(\d{4}))?\s*$",
    re.IGNORECASE,
)
ANY_DATE = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?:/\d{4})?(?![\d/])")
NUMBERED_DAY = re.compile(r"\bngay (\d{1,2})\b(?!/)")
WEEK_NUMBER = re.compile(r"\btuan (\d{1,2})\b")
COUNT = r"(?P<count>\d{1,2}|mot|hai|ba|bon|nam|sau|bay|muoi)"
LENGTH = re.compile(rf"\b{COUNT} (?P<unit>ngay|tuan)\b")
SHIFTS = re.compile(rf"\b(?:chia (?:thanh |lam )?|moi ngay |ngay )?{COUNT} ca\b")
BY_DAY = re.compile(
    r"\b(?:theo|tung|moi|cac) (?:ngay|thu)\b|\blich (?:trinh|truc|hoc|lam viec)\b"
)
DAY_TITLE = re.compile(r"\b(?:ngay|thu|thoi gian)\b")
MOST_DAYS = 31
# A roster may have started before it is typed.
STARTED_DAYS = 14
HALF_YEAR = 183


def _words(cell):
    """The text of one cell."""
    cell = cell.get("value") if type(cell) is dict else cell
    return cell if type(cell) is str else ""


def _tables(blocks):
    return [
        block
        for block in blocks or ()
        if type(block) is dict and block.get("type") == "table"
    ]


def possible_dates(day, month, year, today, years=()):
    """The dates a cell may mean; without a year of its own, the likeliest one is first.

    ``years`` are the years the request names. Otherwise a roster typed on the 27th may hold
    the first of this month, and a school year goes back to September.
    """
    if year:
        return [found] if (found := make_date(day, month, year)) else []
    if years:
        return [found for y in sorted(years) if (found := make_date(day, month, y))]
    coming = coming_date(int(day), int(month), today)
    past = [
        found
        for guess in (today.year, today.year - 1)
        if (found := make_date(day, month, guess))
        and 0 < (today - found).days <= HALF_YEAR
    ]
    started = [
        found
        for found in past
        if (today - found).days <= STARTED_DAYS or found.month == today.month
    ]
    return started + ([coming] if coming else []) + past


def with_right_day_cells(blocks, today, ahead=False, request=""):
    """Tables whose weekday cell is the day of the date in the same row.

    A date without a year is only used in a file about days to come (``ahead``), and only when
    the weekday fits none of the years it may be about.
    """
    years = {int(y) for y in re.findall(r"(?<!\d)(20\d\d)(?![\d/])", request)}

    def mended(row):
        days = [i for i, cell in enumerate(row) if DAY_CELL.match(_words(cell))]
        found = [(i, DATE_CELL.match(_words(cell))) for i, cell in enumerate(row)]
        found = [match for _, match in found if match]
        if len(days) != 1 or len(found) != 1:
            return row
        day, month, year = found[0].groups()
        moments = possible_dates(day, month, year, today, years)
        shown = _words(row[days[0]]).strip()
        if not moments or not (year or ahead) or not re.match(r"(?i)thứ|chủ", shown):
            return row
        if any(moment.weekday() + 2 in weekdays(shown) for moment in moments):
            return row
        if not year and len(years) > 1:
            return row
        number = moments[0].weekday() + 2
        name = DAY_NAMES[number]
        name = (
            name.upper()
            if shown.isupper()
            else " ".join(word.capitalize() for word in name.split())
            if shown.istitle()
            else name[0].upper() + name[1:]
            if shown[0].isupper()
            else name
        )
        row = list(row)
        cell = row[days[0]]
        row[days[0]] = {**cell, "value": name} if type(cell) is dict else name
        return row

    return [
        {**block, "rows": [mended(row) for row in block.get("rows") or []]}
        if block.get("type") == "table"
        else block
        for block in blocks
    ]


def days_asked(request, today):
    """How many days the request spans, or None when it does not say."""
    plain = fold(request)
    given = stated_dates(plain, today)
    if len(given) == 2 and re.search(r"\b(?:den|toi)\b|-", plain):
        days = (max(given) - min(given)).days + 1
        return days if 1 < days <= MOST_DAYS else None
    lengths = {
        _count(match["count"]) * (7 if match["unit"] == "tuan" else 1)
        for match in LENGTH.finditer(plain)
    }
    days = lengths.pop() if len(lengths) == 1 else None
    return days if days and 1 < days <= MOST_DAYS else None


TOTAL = re.compile(r"\btong (?:so|cong)\b|\btat ca (?:la )?\d")
# "bàn giao trước 2 ngày" is a term, not a length.
WHOLE_LENGTH = re.compile(
    r"(?<!truoc )(?<!sau )(?<!moi )(?<!trong )\b(\d{1,2}) ngay\b(?! (?:lam|nghi|hoc|truoc|sau))"
)


def without_wrong_totals(text, days, request=""):
    """``text`` without a sentence that adds up another number of days than the user gave.

    Measured 2026-12-27: a watering plan for one week, two times a day, said "28 lần (14 ngày
    nhân với 2 lần mỗi ngày)".
    """
    if not days or not TOTAL.search(fold(text)):
        return text
    # "10 người chỉ ở 3 ngày" is the user's own count, and "4 ngày tập" is a part of the week.
    given = {days, *map(int, re.findall(r"\b(\d{1,2}) ngay\b", fold(request)))}
    parts = re.split(r"(?<=[.!?])(\s+)", text)
    kept = [
        part
        for part in parts
        if not (
            TOTAL.search(fold(part))
            and any(
                int(n) > days and int(n) not in given
                for n in WHOLE_LENGTH.findall(fold(part))
            )
        )
    ]
    return "".join(kept).strip() if len(kept) < len(parts) else text


def _count(word):
    return int(word) if word.isdigit() else SPANS[word]


def _day_of(row):
    """What tells the day of a row from the others, or None."""
    text = fold(" | ".join(_words(cell) for cell in row[:3]))
    if match := ANY_DATE.search(text):
        return match[1].lstrip("0"), match[2].lstrip("0")
    week = WEEK_NUMBER.search(text)
    if match := NUMBERED_DAY.search(text):
        return "day", int(match[1])
    named = weekdays(" | ".join(_words(cell) for cell in row[:3]))
    if len(named) == 1:
        return (week and week[1]), next(iter(named))
    return None


def day_faults(request, blocks, today):
    """What a table by day lacks of the days and shifts the user asked for, for a second plan."""
    plain, tables = fold(request), _tables(blocks)
    if not re.search(r"\b(?:bang|lich|table)\b", plain):
        return []
    days, shifts = days_asked(request, today), SHIFTS.search(plain)
    by_day = [
        (table, [key for key in map(_day_of, table.get("rows") or []) if key])
        for table in tables
    ]
    best = max((len(set(keys)) for _, keys in by_day), default=0)
    faults = []
    if re.search(r"\btheo (?:ngay|thu)\b", plain) and not best:
        titled = any(
            DAY_TITLE.search(fold(_words(cell)))
            for table in tables
            for cell in table.get("header") or []
        )
        if not titled:
            faults.append(
                "the user asked for a table by day: give it a column “Ngày”, one row for each "
                "day, with dots where the date is not known"
            )
    if days and BY_DAY.search(plain) and tables and best < days:
        # Weekends may be left out of weeks of work or school.
        weeks = days // 7 if days % 7 == 0 and not stated_dates(plain, today) else 0
        if best < (weeks * 5 if weeks else days):
            faults.append(
                f"the table must have a row for every one of the {days} days, it has {best}"
            )
    if shifts and best:
        count = _count(shifts["count"])
        table, keys = max(by_day, key=lambda item: len(set(item[1])))
        titles = [
            title
            for title in map(fold, map(_words, table.get("header") or []))
            if re.search(r"\bca (?:\d|sang|trua|chieu|toi|dem|ngay|i)", title)
        ]
        if 1 < count <= 4 and len(titles) < count and len(keys) < best * count:
            faults.append(
                f"each day has {count} shifts: give the table one column for each shift "
                "(Ca 1, Ca 2, ...) and leave the names open with dots"
            )
    return faults
