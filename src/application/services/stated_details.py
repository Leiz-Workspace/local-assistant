"""Times, days, dates, telephone numbers and amounts that a user states (ADR-203 §30).

A file must keep them, in whatever form it writes them: "7 gio 30 toi" is "19 giờ 30". Used by
the review of new files (``plan_review``) and by the facts of document templates.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date

from src.application.services.file_claim_guard import fold
from src.application.services.unaccented_request import is_unaccented
from src.application.services.vietnamese_money import amounts

SHOWN = 6
TIME = re.compile(
    r"(?<![\w.,/:])(?P<hour>[01]?\d|2[0-4])(?: ?(?:gio|h|g)\b|(?:h|g|:)(?=\d\d(?!\d)))"
    r"(?: ?(?P<minute>[0-5]\d)(?![\d/.]| ?(?:/|-|thang\b|nguoi\b))(?: ?(?:phut|p)\b)?)?"
    r"(?P<half> ruoi)?(?: (?P<part>sang|trua|chieu|toi|dem)\b)?"
)
# "trong 2 giờ", "8 giờ làm việc" are lengths, not times of day.
LENGTH_BEFORE = re.compile(
    r"\b(?:trong|suot|them|moi|khoang|keo dai|dai|toi da|du)\s*$"
)
LENGTH_AFTER = re.compile(r"^ ?(?:lam|hoc|day|cong|lien|dong ho|moi|/|mot)\b")
DAYS = {
    "hai": 2,
    "ba": 3,
    "tu": 4,
    "nam": 5,
    "sau": 6,
    "bay": 7,
}
DAY_NAMES = {
    2: "thứ hai",
    3: "thứ ba",
    4: "thứ tư",
    5: "thứ năm",
    6: "thứ sáu",
    7: "thứ bảy",
    8: "chủ nhật",
}
WEEKDAY = re.compile(
    r"(?<!lần )(?<!điều )(?<!người )(?<!hạng )(?<!bên )\bthứ:? (hai|ba|tư|năm|sáu|bảy|bẩy|[2-7])\b"
    r"|\b(chủ nhật)\b"
)
# Without accents "thu nam" is also "thu năm" (doanh thu năm), so the day needs a cue.
WEEKDAY_PLAIN = re.compile(
    r"(?:\b(?:sang|trua|chieu|toi|dem|ngay|vao|gio|h)|\d ?h) thu (hai|ba|tu|nam|sau|bay|[2-7])\b"
    r"|\b(chu nhat)\b"
)
DATE = re.compile(
    r"(?<![\d/.])(?P<day>[0-3]?\d)(?:(?: thang )(?P<month>1[0-2]|0?[1-9])\b"
    r"|(?P<mark>[/-])(?P<other>1[0-2]|0?[1-9])(?:(?P=mark)(?P<year>\d{4}))?(?![\d/]))"
)
DATE_YEAR = re.compile(
    r"(?<![\d/.])([0-3]?\d)(?: thang |[/-])(1[0-2]|0?[1-9])(?: nam |[/-])(\d{4})(?!\d)"
)
DATE_CUE = re.compile(
    r"(?:\b(?:ngay|hom|gio|sang|trua|chieu|toi|dem|nhat|thu \w+)|\d ?h),? $"
)
PHONE = re.compile(r"(?<![\d.,])0\d(?:[ .]?\d){7,9}(?!\d)")
# A year, a room or a code ("KH-7391") is not an amount.
NOT_MONEY = re.compile(
    r"[^\W\d_]+[-_/.]?\d[\d.]*"
    r"|(?<![\d.,])\d{4}(?![.,]?\d)(?! ?(?:đ|đồng|k|nghìn|ngàn|triệu|tr|tỷ|tỉ|vnd)\b)",
    re.IGNORECASE,
)


def flat(text):
    """One line of NFC text, so positions match its folded form."""
    return " ".join(unicodedata.normalize("NFC", str(text or "")).split())


PARTS = {
    "sang": ("sáng", "am"),
    "trua": ("trưa", None),
    "chieu": ("chiều", "pm"),
    "toi": ("tối", "pm"),
    "dem": ("đêm", None),
}


def times(text, stated=False):
    """Times of day as (hour on a 12-hour clock, minute, "am", "pm" or None, label).

    ``stated`` leaves out lengths of time, for the user's own words.
    """
    plain, found = fold(text), []
    for match in TIME.finditer(plain):
        if stated and (
            LENGTH_BEFORE.search(plain[: match.start()])
            or LENGTH_AFTER.search(plain[match.end() :])
        ):
            continue
        hour = int(match["hour"])
        minute = 30 if match["half"] else int(match["minute"] or 0)
        word, half = PARTS.get(match["part"], ("", None))
        label = f"{hour} giờ" + (f" {minute:02d}" if minute else "")
        label += f" {word}" if word else ""
        found.append((hour % 12, minute, "pm" if hour > 12 else half, label))
    return found


def same_time(given, shown):
    """True when ``shown`` keeps the ``given`` time: "19 giờ" for "7 giờ tối".

    "7 giờ" alone does not keep it, since it reads as the morning.
    """
    if given[:2] != shown[:2]:
        return False
    return given[2] in (None, shown[2]) or (given[2] == "am" and shown[2] is None)


def weekdays(text):
    """The days of the week a text names, as {number: name}."""
    line = flat(text).lower()
    if is_unaccented(line):
        matches = WEEKDAY_PLAIN.finditer(fold(line))
    else:
        matches = WEEKDAY.finditer(line)
    found = {}
    for match in matches:
        word = fold(match[1] or "")
        number = 8 if match[2] else int(word) if word.isdigit() else DAYS[word]
        found[number] = DAY_NAMES[number]
    return found


def dates(text, stated=False):
    """Day and month pairs a text names, as {(day, month): label}."""
    plain, found = fold(text), {}
    for match in DATE.finditer(plain):
        day, month = int(match["day"]), int(match["month"] or match["other"])
        if not 1 <= day <= 31:
            continue
        # "1/2" may be a half and "24/7" a phrase: a bare pair needs a day or time before it.
        if stated and match["mark"] and not match["year"]:
            if not DATE_CUE.search(plain[: match.start()]):
                continue
        label = f"ngày {day}/{month}" + (f"/{match['year']}" if match["year"] else "")
        found.setdefault((day, month), label)
    return found


# A day of the week right before or after a whole date.
DAY_WORD = r"(?:thứ (?:hai|ba|tư|năm|sáu|bảy|[2-7])|chủ nhật)"
WHOLE_DATE = (
    r"(?:ngày )?(?P<day>[0-3]?\d)(?: tháng |[/-])(?P<month>1[0-2]|0?[1-9])"
    r"(?: năm |[/-])(?P<year>\d{4})(?!\d)"
)
DAY_BY_DATE = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        rf"(?<!\w)(?P<name>{DAY_WORD})(?P<rest>,? \(?{WHOLE_DATE})",
        rf"(?<![\d/])(?P<rest>{WHOLE_DATE},? \(?)(?P<name>{DAY_WORD})(?!\w)",
    )
)


def right_weekdays(text, request):
    """``text`` with the day of the week that each whole date really has.

    Live 2026-12-25: a notice said "28 tháng 12 năm 2026 (Thứ Bảy)", a Monday. A day the user
    named stays: the user may have the date wrong instead.
    """
    named = weekdays(request)

    def replace(match):
        said = weekdays(match["name"])
        try:
            moment = date(int(match["year"]), int(match["month"]), int(match["day"]))
        except ValueError:
            return match[0]
        number = moment.weekday() + 2
        if not said or number in said or set(said) & set(named):
            return match[0]
        name = DAY_NAMES[number]
        if match["name"].isupper():
            name = name.upper()
        elif match["name"].istitle():
            name = name.title()
        elif match["name"][0].isupper():
            name = name.capitalize()
        start = match.start("name") - match.start()
        end = match.end("name") - match.start()
        return match[0][:start] + name + match[0][end:]

    for pattern in DAY_BY_DATE:
        text = pattern.sub(replace, text)
    return text


def phones(text):
    """Telephone numbers a text holds, as {digits: label}."""
    return {re.sub(r"\D", "", m[0]): m[0] for m in PHONE.finditer(flat(text))}


def money(text):
    """Amounts of at least a thousand, as {amount: label}; never a year or a code."""
    line = NOT_MONEY.sub(" ", PHONE.sub(" ", flat(text)))
    return {
        value: f"{value:,}".replace(",", ".")
        for value in amounts(line)
        if value >= 1000
    }


def missing_details(request, texts):
    """Times, days, dates, telephone numbers and amounts of the request the file lacks."""
    page = "\n".join(texts)
    shown = times(page)
    missing = [
        time[3]
        for time in times(request, stated=True)
        if not any(same_time(time, other) for other in shown)
    ]
    for stated, shown in (
        (weekdays(request), weekdays(page)),
        (dates(request, stated=True), dates(page)),
        (phones(request), phones(page)),
    ):
        missing += [label for key, label in stated.items() if key not in shown]
    figures = {re.sub(r"\D", "", figure) for figure in re.findall(r"\d[\d.,]*", page)}
    shown = amounts(flat(page))
    missing += [
        label
        for value, label in money(request).items()
        if value not in shown and str(value) not in figures
    ]
    return list(dict.fromkeys(missing))[:SHOWN]


def only_moment(request):
    """The one time of day a user gave, with its day and date, or "" when there are several."""
    hours = {time[:2]: time[3] for time in times(request, stated=True)}
    days, named = weekdays(request), dates(request, stated=True)
    if len(hours) != 1 or len(days) > 1 or len(named) > 1:
        return ""
    return ", ".join([*hours.values(), *days.values(), *named.values()])


def stated_moment(value, request, today):
    """The value without its times, days and dates when the user gave each of them, else None.

    The planner writes "19 giờ 30, thứ Sáu ngày 08/01/2027" for "7 gio 30 toi thu sau ngay
    8/1": the same moment, with the year of the coming day. A day of the week the user did not
    name must be the right one for the date.
    """
    given = times(request)
    if not all(any(same_time(one, time) for one in given) for time in times(value)):
        return None
    named, known = dates(value), dates(request)
    if not set(named) <= set(known) or not (named or times(value) or weekdays(value)):
        return None
    days = set(weekdays(request))
    for match in DATE_YEAR.finditer(fold(value)):
        day, month, year = (int(part) for part in match.groups())
        typed = re.search(rf"(?<!\d){year}(?!\d)", request)
        try:
            moment = date(year, month, day)
        except ValueError:
            return None
        if not typed and not 0 <= (moment - today).days <= 366:
            return None
        # Python counts Monday as 0; "thứ hai" is 2 and "chủ nhật" 8.
        days.add(moment.weekday() + 2)
    if not set(weekdays(value)) <= days:
        return None
    rest = DATE_YEAR.sub(" ", fold(value))
    rest = re.sub(r"\b(?:thu (?:hai|ba|tu|nam|sau|bay|[2-7])|chu nhat)\b", " ", rest)
    rest = DATE.sub(" ", TIME.sub(" ", rest))
    return " ".join(re.sub(r"\b(?:luc|vao|ngay|tu|den)\b|[^\w ]", " ", rest).split())
