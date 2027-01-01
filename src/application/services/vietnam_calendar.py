"""Work out days of the week, weeks and Vietnamese holidays for the model (ADR-233).

The model knows today's date but adds days wrongly: asked on Sunday 27/12/2026 for "thứ sáu tuần
sau" it said 11/1/2027, a Monday, and it dated the 2027 lunar new year 27/1 instead of 6/2. The
host therefore writes the dates a message is about, and the model only copies them.

The lunar calendar follows the public astronomical method of Ho Ngoc Duc for time zone UTC+7,
which differs from the Chinese calendar in a few years. Pure functions: no I/O, no logging.
"""

from __future__ import annotations

import functools
import math
import re
from datetime import date, timedelta

from src.application.services.file_claim_guard import fold
from src.application.services.source_words import SOURCES
from src.application.services.stated_details import (
    DATE,
    DATE_CUE,
    SPELLED_DATE,
    looks_back,
    dates,
    meant_day,
    moved_dates,
    weekdays,
)

ZONE_HOURS = 7
NAMES = ("thứ Hai", "thứ Ba", "thứ Tư", "thứ Năm", "thứ Sáu", "thứ Bảy", "Chủ nhật")
SHORT = ("T2", "T3", "T4", "T5", "T6", "T7", "CN")
EPOCH = date(1970, 1, 1).toordinal()
EPOCH_JULIAN = 2440588
MAX_DATES = 6
# How far beside a date its cue ("từ ngày", "đến") may stand.
CUE_CHARS = 60
# A request stands at the start or the end of a message; what lies between is pasted text.
READ_CHARS = 3000


def _julian(day):
    return day.toordinal() - EPOCH + EPOCH_JULIAN


def _solar(julian):
    return date.fromordinal(julian - EPOCH_JULIAN + EPOCH)


@functools.lru_cache(maxsize=512)
def _new_moon(k):
    """The local Julian day of the k-th new moon after 1/1/1900."""
    t = k / 1236.85
    t2, t3, rad = t * t, t * t * t, math.pi / 180
    mean = 2415020.75933 + 29.53058868 * k + 0.0001178 * t2 - 0.000000155 * t3
    mean += 0.00033 * math.sin((166.56 + 132.87 * t - 0.009173 * t2) * rad)
    sun = 359.2242 + 29.10535608 * k - 0.0000333 * t2 - 0.00000347 * t3
    moon = 306.0253 + 385.81691806 * k + 0.0107306 * t2 + 0.00001236 * t3
    node = 21.2964 + 390.67050646 * k - 0.0016528 * t2 - 0.00000239 * t3
    shift = (0.1734 - 0.000393 * t) * math.sin(sun * rad)
    shift += 0.0021 * math.sin(2 * rad * sun) - 0.4068 * math.sin(moon * rad)
    shift += 0.0161 * math.sin(rad * 2 * moon) - 0.0004 * math.sin(rad * 3 * moon)
    shift += 0.0104 * math.sin(rad * 2 * node) - 0.0051 * math.sin(rad * (sun + moon))
    shift -= 0.0074 * math.sin(rad * (sun - moon))
    shift += 0.0004 * math.sin(rad * (2 * node + sun))
    shift -= 0.0004 * math.sin(rad * (2 * node - sun))
    shift -= 0.0006 * math.sin(rad * (2 * node + moon))
    shift += 0.0010 * math.sin(rad * (2 * node - moon))
    shift += 0.0005 * math.sin(rad * (2 * moon + sun))
    if t < -11:
        delta = 0.001 + 0.000839 * t + 0.0002261 * t2
        delta -= 0.00000845 * t3 + 0.000000081 * t * t3
    else:
        delta = -0.000278 + 0.000265 * t + 0.000262 * t2
    return math.floor(mean + shift - delta + 0.5 + ZONE_HOURS / 24)


def _sun_sector(julian):
    """The twelfth of the sun's yearly path (0-11) at local midnight."""
    t = (julian - 2451545.5 - ZONE_HOURS / 24) / 36525
    t2, rad = t * t, math.pi / 180
    mean = 357.52910 + 35999.05030 * t - 0.0001559 * t2 - 0.00000048 * t * t2
    longitude = 280.46645 + 36000.76983 * t + 0.0003032 * t2
    longitude += (1.914600 - 0.004817 * t - 0.000014 * t2) * math.sin(rad * mean)
    longitude += (0.019993 - 0.000101 * t) * math.sin(rad * 2 * mean)
    longitude += 0.000290 * math.sin(rad * 3 * mean)
    return math.floor((longitude * rad % (2 * math.pi)) / math.pi * 6)


@functools.lru_cache(maxsize=128)
def _month_eleven(year):
    """The first Julian day of the lunar month that holds the winter solstice of ``year``."""
    k = math.floor((_julian(date(year, 12, 31)) - 2415021) / 29.530588853)
    start = _new_moon(k)
    return _new_moon(k - 1) if _sun_sector(start) >= 9 else start


def _leap_offset(start):
    """How many months after month eleven the leap month of a 13-month year comes."""
    k = math.floor((start - 2415021.076998695) / 29.530588853 + 0.5)
    offset, arc = 1, _sun_sector(_new_moon(k + 1))
    while offset < 14:
        last, offset = arc, offset + 1
        arc = _sun_sector(_new_moon(k + offset))
        if arc == last:
            break
    return offset - 1


def to_lunar(day):
    """The lunar (day, month, year, leap) of a solar date."""
    number = _julian(day)
    k = math.floor((number - 2415021.076998695) / 29.530588853)
    start = _new_moon(k + 1)
    if start > number:
        start = _new_moon(k)
    first = _month_eleven(day.year)
    if first >= start:
        year, first, following = day.year, _month_eleven(day.year - 1), first
    else:
        year, following = day.year + 1, _month_eleven(day.year + 1)
    passed, leap = (start - first) // 29, False
    month = passed + 11
    if following - first > 365:
        offset = _leap_offset(first)
        if passed >= offset:
            month, leap = passed + 10, passed == offset
    if month > 12:
        month -= 12
    if month >= 11 and passed < 4:
        year -= 1
    return number - start + 1, month, year, leap


def from_lunar(day, month, year):
    """The solar date of a day in an ordinary (not leap) lunar month."""
    first = _month_eleven(year - 1 if month < 11 else year)
    following = _month_eleven(year if month < 11 else year + 1)
    offset = month - 11 if month >= 11 else month + 1
    if following - first > 365 and offset >= _leap_offset(first):
        offset += 1
    k = math.floor(0.5 + (first - 2415021.076998695) / 29.530588853)
    return _solar(_new_moon(k + offset) + day - 1)


# (name, words in folded text, lunar?, day, month)
HOLIDAYS = (
    ("Tết Dương lịch", r"tet (?:duong|tay)|duong lich|nam moi", False, 1, 1),
    (
        "mùng 1 Tết Nguyên Đán",
        r"tet(?! (?:duong|tay|trung|thieu|doan|nguyen tieu))|nguyen dan|giao thua|"
        r"am lich|lunar new year|tat nien",
        True,
        1,
        1,
    ),
    ("Rằm tháng Giêng", r"nguyen tieu|ram thang gieng", True, 15, 1),
    ("Quốc tế Phụ nữ", r"quoc te phu nu|(?<!\d)0?8[/-]0?3(?!\d)", False, 8, 3),
    ("Giỗ Tổ Hùng Vương", r"gio to|hung vuong", True, 10, 3),
    ("Ngày Giải phóng miền Nam", r"giai phong|(?<!\d)30[/-]0?4(?!\d)", False, 30, 4),
    ("Quốc tế Lao động", r"quoc te lao dong|(?<!\d)0?1[/-]0?5(?!\d)", False, 1, 5),
    ("Quốc tế Thiếu nhi", r"thieu nhi|(?<!\d)0?1[/-]0?6(?!\d)", False, 1, 6),
    ("Tết Đoan Ngọ", r"doan ngo", True, 5, 5),
    ("Lễ Vu Lan", r"vu lan|ram thang bay", True, 15, 7),
    ("Quốc khánh", r"quoc khanh|(?<!\d)0?2[/-]0?9(?!\d)", False, 2, 9),
    ("Tết Trung Thu", r"trung thu", True, 15, 8),
    ("Ngày Phụ nữ Việt Nam", r"phu nu viet nam|(?<!\d)20[/-]10(?!\d)", False, 20, 10),
    ("Ngày Nhà giáo Việt Nam", r"nha giao|(?<!\d)20[/-]11(?!\d)", False, 20, 11),
    ("Lễ Giáng Sinh", r"giang sinh|noel|christmas", False, 25, 12),
)
EVE = r"\bgiao thua\b|\btat nien\b"
WEEK_WORDS = re.compile(
    r"\btuan (?:nay|sau|toi|truoc|roi|vua|ke)\b|\bcuoi tuan\b|\bdau tuan\b|"
    r"\b(?:this|next|last) (?:week|weekend|(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b"
)
DAY_WORDS = re.compile(
    r"\bngay (?:mai|kia|mot|hom sau)\b|\bhom (?:qua|kia|truoc)\b|\bsang mai\b|"
    r"\b(?:chieu|toi|trua) mai\b|\b(?:tomorrow|yesterday)\b"
)
PLAIN_DAYS = re.compile(
    r"\bthu (?:hai|ba|tu|nam|sau|bay) tuan\b|\b(?:tu|den|tu ngay) thu (?:hai|ba|tu|nam|sau|bay)\b"
)


NUMBERS = {"hai": 0, "ba": 1, "tu": 2, "nam": 3, "sau": 4, "bay": 5}
WEEK = r"(?: (?P<week>tuan (?:nay|sau|toi|ke|truoc|roi|vua roi)))?"
NAMED_DAY = re.compile(
    rf"\b(?:thu (?P<name>hai|ba|tu|nam|sau|bay|[2-7])|(?P<sunday>chu nhat))\b{WEEK}"
)
# Typed without accents "thu nam" is also "thu nam" of "doanh thu nam": it needs a cue.
PLAIN_CUE = re.compile(
    r"(?:\b(?:sang|trua|chieu|toi|dem|ngay|vao|gio|h|tu|den|toi|het|hom)|\d ?h) $"
)
# "thứ sáu 17" and "thứ năm ngày 12" name the day too; "thứ sáu 17h" names an hour.
DAY_AFTER = re.compile(
    r"(?=,? (?P<word>ngay )?),? (?:ngay )?(\d{1,2})(?!\d|:|/|-| thang\b| ?(?:h|g|gio|am|pm)\b)"
)
SPAN = re.compile(
    r"\b(\d{1,2}|mot|hai|ba|bon|nam|sau|bay|muoi) (ngay|tuan) (?:ke )?(?:tu|bat dau)\b"
)
SPANS = dict(mot=1, hai=2, ba=3, bon=4, nam=5, sau=6, bay=7, muoi=10)


def named_days(text, today, unknown=None):
    """The days a message names by weekday, as [(words, date)], each once.

    A weekday alone is the next one, today included; "tuần sau" is the week after this one.
    "Thứ sáu ngày 17" is the 17th of this month or the next, when that is a Friday. With
    ``unknown``, a list, a number that is not that of the next Friday goes there as (words,
    weekday, number, the near date or None); without it "thứ sáu 17" stays the next Friday,
    because 17 may count something.
    """
    line = " ".join(text.lower().split())
    plain = fold(line)
    if len(plain) != len(line):
        return []
    accented, found = plain != line, []
    monday = today - timedelta(days=today.weekday())
    for match in NAMED_DAY.finditer(plain):
        words = line[match.start() : match.end()]
        if accented:
            if not words.startswith(("thứ", "chủ nhật")) or re.search(
                r"(?:lần|điều|người|hạng|bên|khoản) $", line[: match.start()]
            ):
                continue
        elif not (
            match["week"] or match["sunday"] or PLAIN_CUE.search(plain[: match.start()])
        ):
            continue
        name = match["name"]
        number = 6 if match["sunday"] else NUMBERS.get(name)
        number = int(name) - 2 if number is None else number
        week = match["week"] or ""
        if not week:
            day = today + timedelta(days=(number - today.weekday()) % 7)
        else:
            shift = (
                0
                if week.endswith("nay")
                else -7
                if week.endswith(("truoc", "roi"))
                else 7
            )
            day = monday + timedelta(days=shift + number)
        given = DAY_AFTER.match(plain, match.end())
        if (
            given
            and int(given[2]) != day.day
            and (given["word"] or unknown is not None)
        ):
            asked = int(given[2])
            near = (today + timedelta(days=shift) for shift in range(1 - today.day, 62))
            near = (d for d in near if d.day == asked and d.weekday() == number)
            day = next(near, None) if given["word"] else None
            if unknown is not None:
                words = line[match.start() : given.end()]
                unknown.append((words, number, asked, day))
                continue
            if day is None:
                continue
        if (words, day) not in found:
            found.append((words, day))
    return found[:MAX_DATES]


def day_lines(text, today, unknown=None):
    """One line for each day a message names, and for a length of days that starts there."""
    days = named_days(text, today, unknown)
    lines = [f"“{words}” = {day_text(day)}" for words, day in days]
    span = SPAN.search(fold(text))
    starts = [day for _, day in days] or stated_dates(fold(text), today)
    if span and len(starts) == 1:
        count = int(span[1]) if span[1].isdigit() else SPANS[span[1]]
        length = f"{count} {'tuần' if span[2] == 'tuan' else 'ngày'}"
        last = starts[0] + timedelta(days=count * (7 if span[2] == "tuan" else 1) - 1)
        lines.append(
            f"{length}: từ {day_text(starts[0])} đến hết {day_text(last)}; ngày ngay sau đó "
            f"là {day_text(last + timedelta(days=1))}"
        )
    return lines


def day_text(day):
    """One date as the model should copy it."""
    return f"{NAMES[day.weekday()]} {day.day}/{day.month}/{day.year}"


def away(day, today):
    """How far a date is from today, in words."""
    days = (day - today).days
    if not days:
        return "hôm nay"
    return f"còn {days} ngày nữa" if days > 0 else f"đã qua {-days} ngày"


def next_holiday(lunar, day, month, today):
    """The first such holiday that is not past."""
    for year in range(today.year - 1, today.year + 3):
        moment = from_lunar(day, month, year) if lunar else date(year, month, day)
        if moment >= today:
            return moment
    raise ValueError("holiday_not_found")


def week_line(name, monday):
    """The seven dates of one week that starts on ``monday``."""
    days = (monday + timedelta(days=shift) for shift in range(7))
    return f"{name}: " + ", ".join(
        f"{short} {day.day}/{day.month}/{day.year}"
        for short, day in zip(SHORT, days, strict=True)
    )


# "từ 28/12 đến 3/1" and "3 ngày từ 8/1", but not "từ 1/2 đến 3/4 cốc".
SPAN_START = re.compile(r"\b(?:tu|bat dau|from) $")
SPAN_END = re.compile(r"\d{1,2}/\d{1,2}(?:/\d{4})? (?:den|toi|den het|to|-) $")
AMOUNT_AFTER = re.compile(
    r"^ (?:(?:den|toi|-) \d{1,2}/\d{1,2} )?(?:kg|g|gam|lit|ml|coc|ly|chen|muong|thia|trai|qua|"
    r"m|cm|km|so|phan|luong|doan duong|cup|cups|of)\b"
)


def stated_dates(plain, today):
    """The dates a message gives in figures; without a year, the one it means."""
    found = []
    for match in DATE.finditer(plain):
        if len(set(found)) >= MAX_DATES:
            break
        day, month = int(match["day"]), int(match["month"] or match["other"])
        after = re.match(
            r" ?(?:nam |/|-)(\d{4})(?!\d)", plain[match.end() : match.end() + 10]
        )
        year = match["year"] or (after and after[1])
        # "1/2 kg" and "24/7" are no dates: a bare pair needs a day or a time before it.
        if match["mark"] and not year:
            before = plain[max(0, match.start() - CUE_CHARS) : match.start()]
            after = plain[match.end() : match.end() + CUE_CHARS]
            if AMOUNT_AFTER.search(after) or not (
                DATE_CUE.search(before)
                or SPAN_START.search(before)
                or (found and SPAN_END.search(before))
            ):
                continue
        if not year:
            moment = meant_day(day, month, today)
        else:
            try:
                moment = date(int(year), month, day)
            except ValueError:
                moment = None
        if moment:
            found.append(moment)
    return list(dict.fromkeys(found))[:MAX_DATES]


LUNAR_NUMBERS = {
    word: number
    for number, word in enumerate(
        "mot hai ba bon nam sau bay tam chin muoi".split(), start=1
    )
}
# "Mùng 5", "28 Tết", "từ 28 đến mùng 5", "23 tháng Chạp"; "28/1" is a day of the other calendar.
FIRST_DAYS = re.compile(
    r"\b(?:mung|mong) (\d{1,2}|mot|hai|ba|bon|nam|sau|bay|tam|chin|muoi)\b"
    r"(?! ?(?:/|-|thang) ?\d)"
)
LAST_DAYS = re.compile(
    r"(?<![\d/.,])(2\d|30)(?= (?:am )?(?:tet|thang chap|chap)\b| ?(?:-|den|toi)(?: het)? "
    r"(?:mung|mong)\b)"
)
LUNAR_DATE = re.compile(
    r"(?<![\d/])(\d{1,2})(?:/| thang )(\d{1,2})(?:/\d{4})? ?(?:\()?(?:am lich|am)\b"
)


def lunar_days(plain, today):
    """The days a message gives in the lunar calendar, as [(words, solar date)].

    "Nghỉ Tết từ 28 đến mùng 5" became 28/2 to 5/3 in a notice (measured 2026-12-31).
    """
    found = []
    if re.search(r"\b(?:tet|chap|thang gieng)\b", plain):
        start = next_holiday(True, 1, 1, today - timedelta(days=15))
        for match in LAST_DAYS.finditer(plain):
            day = from_lunar(int(match[1]), 12, start.year - 1)
            # A short last month has no thirtieth day.
            if day < start:
                found.append((f"{match[1]} tháng Chạp", day))
        for match in FIRST_DAYS.finditer(plain):
            number = LUNAR_NUMBERS.get(match[1]) or int(match[1])
            if 1 <= number <= 10:
                found.append((f"mùng {number} Tết", start + timedelta(days=number - 1)))
    for match in LUNAR_DATE.finditer(plain):
        day, month = int(match[1]), int(match[2])
        if 1 <= day <= 30 and 1 <= month <= 12:
            moment = next_holiday(True, day, month, today)
            found.append((f"{day}/{month} âm lịch", moment))
    return list(dict.fromkeys(found))[:MAX_DATES]


def with_new_days(old, new, today):
    """``new`` with the date and weekday of a lunar day that alone was changed."""
    was, now = (
        [day for _, day in lunar_days(f"{fold(text)} tet", today)]
        for text in (old, new)
    )
    # A line may name more lunar days, "28 tháng Chạp đến mùng 5"; one of them changed.
    changed = {pair for pair in zip(was, now) if pair[0] != pair[1]}
    if len(was) != len(now) or len(changed) != 1:
        return new
    ((first, last),) = changed
    shift, held = last - first, new
    for match, day in reversed(list(written_dates(new))):
        if day not in (first, first + timedelta(days=1)):
            continue
        moved = day + shift
        if match[0] not in old:
            continue
        text = f"{moved.day:0{len(match['day'])}d}{match['one']}"
        text += f"{moved.month:0{len(match['month'])}d}{match['two']}{moved.year}"
        held = held[: match.start()] + text + held[match.end() :]
        # The weekday stands before the date, in the same sentence.
        begin = max(held.rfind(". ", 0, match.start()), match.start() - 60, 0)
        before = held[begin : match.start()]
        names = [*re.finditer(rf"(?i){NAMES[day.weekday()]}", before)]
        if names:
            at, right = names[-1], NAMES[moved.weekday()]
            right = right[0].upper() + right[1:] if at[0][0].isupper() else right
            before = before[: at.start()] + right + before[at.end() :]
            held = held[:begin] + before + held[match.start() :]
    return held


DATED = re.compile(
    r"(?<![\d/.-])(?P<day>\d{1,2})(?:[/-]| tháng )(?P<month>\d{1,2})"
    r"(?:(?:[/-]| năm )(?P<year>\d{4}))?(?![\d/-])"
)
ANY_WEEKDAY = re.compile("|".join(NAMES), re.IGNORECASE)


def _named_dates(text):
    """[(weekday match, date match)] for each date with a weekday before it in its sentence."""
    found, last = [], 0
    for match in DATED.finditer(text):
        begin = max(text.rfind(". ", 0, match.start()), match.start() - 60, last)
        names = [*ANY_WEEKDAY.finditer(text, begin, match.start())]
        last = match.end()
        if names:
            found.append((names[-1], match))
    return found


def _is_right(name, match, year):
    day = make_date(match["day"], match["month"], match["year"] or year)
    return day and NAMES[day.weekday()].lower() == name[0].lower()


def with_right_weekdays(old, new, today):
    """``new`` with the weekday of every date that it changed.

    "Đổi mùng 5 thành mùng 6" gave the new date behind the weekday of the old one (measured
    2026-12-31). A date without a year is of the year in which the old line was right.
    """
    before = _named_dates(old)
    years = [today.year, today.year + 1, today.year - 1]
    year = next((y for y in years if any(_is_right(*pair, y) for pair in before)), None)
    held, dates = new, {match[0] for match in DATED.finditer(old)}
    for name, match in reversed(_named_dates(new)):
        if match[0] in dates or not (match["year"] or year):
            continue
        day = make_date(match["day"], match["month"], match["year"] or year)
        if day is None or _is_right(name, match, year):
            continue
        right = NAMES[day.weekday()]
        right = right[0].upper() + right[1:] if name[0][0].isupper() else right
        held = held[: name.start()] + right + held[name.end() :]
    return held


def calendar_lines(text, today, files=False):
    """The dates a message is about, or nothing for a message that names no day.

    With ``files``, a day without its year or month is first looked for in them: "18/4" asked
    of a roster for April 2026 was read as 18/4/2027 (measured 2026-12-31).
    """
    plain = fold(text)
    unknown = [] if files else None
    lines = day_lines(text, today, unknown)
    weeks = (
        bool(WEEK_WORDS.search(plain))
        or bool(PLAIN_DAYS.search(plain))
        or (bool(weekdays(text)) and not unknown)
    )
    for words, weekday, number, near in unknown or ():
        lines.append(
            f"“{words}”: nếu {number} là ngày thì đó là ngày {number} vào {NAMES[weekday]} ghi "
            "trong tệp, tháng và năm lấy theo tệp"
            + (
                f"; tệp không có thì là {day_text(near)}"
                if near
                else "; không phải tháng này"
            )
        )
    if weeks:
        monday = today - timedelta(days=today.weekday())
        if re.search(r"\btuan (?:truoc|roi|vua)\b|\blast\b", plain):
            lines.append(week_line("Tuần trước", monday - timedelta(days=7)))
        lines.append(week_line("Tuần này", monday))
        lines.append(week_line("Tuần sau", monday + timedelta(days=7)))
    if weeks or DAY_WORDS.search(plain):
        lines.append(
            f"Hôm qua: {day_text(today - timedelta(days=1))}; "
            f"ngày mai: {day_text(today + timedelta(days=1))}; "
            f"ngày kia: {day_text(today + timedelta(days=2))}"
        )
    new_year = date(today.year + 1, 1, 1)
    given = stated_dates(plain, today)
    # "Lịch trực tết từ 28/12 đến 3/1" is about 1 January, not about the lunar new year.
    solar = len(given) > 1 and min(given) <= new_year <= max(given)
    if solar:
        lines.append(f"{day_text(new_year)}: Tết Dương lịch")
    moon = [] if solar else lunar_days(plain, today)
    for words, moment in moon:
        lines.append(f"{words} = {day_text(moment)} ({away(moment, today)})")
    if len(moon) == 2 and moon[0][1] < moon[1][1]:
        # The day a shop opens again, or the pupils come back.
        after = moon[1][1] + timedelta(days=1)
        lines.append(f"ngày ngay sau {moon[1][0]} = {day_text(after)}")
    for name, words, lunar, day, month in HOLIDAYS:
        if (
            solar
            and lunar
            and month == 1
            and not re.search("nguyen dan|am lich", plain)
        ):
            continue
        if re.search(rf"(?<!\w)(?:{words})(?!\w)", plain):
            moment = next_holiday(lunar, day, month, today)
            if lunar and (day, month) == (1, 1) and re.search(EVE, plain):
                eve = moment - timedelta(days=1)
                lines.append(f"giao thừa (đêm): {day_text(eve)} ({away(eve, today)})")
            lines.append(f"{name}: {day_text(moment)} ({away(moment, today)})")
    if re.search(r"\bam lich\b|\blunar\b", plain):
        day, month, year, leap = to_lunar(today)
        lines.append(
            f"Hôm nay âm lịch: ngày {day} tháng {month}{' nhuận' if leap else ''} "
            f"(năm âm lịch {year})"
        )
    for moment in stated_dates(LUNAR_DATE.sub(" ", plain), today):
        line = f"{day_text(moment)} ({away(moment, today)})"
        if files and str(moment.year) not in plain:
            short = f"{moment.day}/{moment.month}"
            line = (
                f"{short} (tin nhắn không ghi năm): nếu tệp có ngày {short} thì lấy năm và "
                f"thứ ghi trong tệp; nếu không thì là {line}"
            )
        lines.append(line)
    return list(dict.fromkeys(lines))


HEADER = (
    "[Host calendar, computed exactly by the server; copy these dates and never work a date "
    "out yourself. Weeks start on Monday.]"
)


def calendar_note(text, today, files=False):
    """The note that follows a user message about days, or "" for any other message.

    ``files`` says that the turn holds text of a file.
    """
    if not isinstance(text, str) or not text.strip():
        return ""
    if len(text) > 2 * READ_CHARS:
        text = f"{text[:READ_CHARS]}\n{text[-READ_CHARS:]}"
    try:
        lines = calendar_lines(text, today, files)
    except OverflowError:
        # A date at the end of the calendar, year 9999.
        return ""
    return HEADER + "\n" + "\n".join(lines) if lines else ""


DAY_THEN_DATE = re.compile(
    r"(?P<name>thứ (?:hai|ba|tư|năm|sáu|bảy|[2-7])|chủ nhật)"
    r"(?: tuần (?:này|sau|tới|kế))?,? \(?(?:ngày )?$",
    re.IGNORECASE,
)
# A date in a citation is a fact, however old.
CITED = re.compile(r"\b(?:so|can cu|nghi dinh|thong tu|luat|quyet dinh|ban hanh)\b")
PAST = re.compile(
    r"\b(?:(?:năm|lần|kỳ|đợt|họp|tháng) (?:trước|ngoái)|đã|trước đó|vừa qua|gần nhất)\b",
    re.IGNORECASE,
)
# What a notice asks for until some day: such a day cannot be past.
OPEN_UNTIL = re.compile(
    r"\b(?:dang ky|han (?:cuoi|chot|nop)|cham nhat|nop (?:ho so|truoc|ve)|"
    r"truoc (?:ngay|\d+ ?(?:gio|h)))\b"
)
PAST_SPAN = re.compile(
    r"(?P<head>từ (?:ngày )?)\d{1,2}(?: tháng |/)\d{1,2}(?= (?:đến|tới)(?: hết)? (?:ngày )?……)",
    re.IGNORECASE,
)


def written_dates(text):
    """Each whole date of a text with its match."""
    for match in SPELLED_DATE.finditer(text):
        day = make_date(match["day"], match["month"], match["year"])
        if day:
            yield match, day


def make_date(day, month, year):
    """The date, or None when there is no such day."""
    try:
        return date(int(year), int(month), int(day))
    except ValueError:
        return None


def planned_moves(texts, request, today, coming=False):
    """Whole dates of a file the planner worked out wrongly, as {wrong: right}.

    Besides ``moved_dates``: a date next to the one day the user named moves to that day
    ("thứ Hai tuần tới, ngày 05/01/2027" is 28/12/2026), and in a span the user gave without a
    year the days after New Year get the next year ("từ 28/12 đến 3/1" went on with
    01/01/2026).
    """
    moves = moved_dates(texts, request, today, coming)
    named, given = named_days(request, today), list(dates(request))
    if len(named) == 1 and not given:
        ((_, right),) = named
        # On a Sunday "thứ Sáu tuần này" of a notice may mean the coming one: leave it.
        for text in texts if not (coming and right < today) else ():
            for match, wrong in written_dates(text):
                beside = DAY_THEN_DATE.search(text[: match.start()])
                if beside and wrong not in (right, today):
                    if set(weekdays(beside["name"])) == {right.weekday() + 2}:
                        moves[wrong] = right
    if len(given) == 2 and not re.search(r"(?<!\d)(?:19|20)\d\d(?!\d)", request):
        first = coming_date(*given[0], today)
        last = first and coming_date(*given[1], first)
        # Only a span over the coming New Year: "từ 1/10 đến 15/11" of a report is past.
        crosses = last and first.year < last.year and (first - today).days <= SOON_DAYS
        if crosses and (last - first).days <= 200 and not looks_back(request):
            for text in texts:
                for _, wrong in written_dates(text):
                    right = make_date(wrong.day, wrong.month, wrong.year + 1)
                    if right and wrong < first <= right <= last:
                        moves[wrong] = right
    for text in texts:
        for match, day in written_dates(text):
            before = text[max(0, match.start() - 60) : match.start()].rpartition(".")[2]
            if day in moves and (CITED.search(fold(before)) or PAST.search(before)):
                # "Căn cứ Thông báo số 15 ngày 30/12/2025" is a fact, however old.
                del moves[day]
    return moves


DAY_ALONE = re.compile(
    r"\b(?P<name>thứ (?:hai|ba|tư|năm|sáu|bảy|[2-7])|chủ nhật)\b(?: tuần (?:này|sau|tới|kế))?"
    r"(?!,? \(?(?:ngày )?\d)",
    re.IGNORECASE,
)
MOMENT = re.compile(r"\bthời gian\b|\d ?(?:giờ|h)\b|\d{1,2}[:h]\d{2}\b", re.IGNORECASE)
# "Thứ Bảy: 8 giờ - 11 giờ" of a timetable is every Saturday.
OPENING = re.compile(
    r"mở cửa|đóng cửa|giờ làm việc|^\W*(?:thứ (?:hai|ba|tư|năm|sáu|bảy|[2-7])|chủ nhật)\s*:",
    re.IGNORECASE,
)
EVERY_WEEK = re.compile(r"\b(?:hang|moi|cac) (?:tuan|ngay|thu|chu nhat)\b|\bdinh ky\b")


def with_named_date(text, request, today):
    """ "8 giờ sáng, chủ nhật" with the date of the one day the user named.

    Measured 2026-12-27: an invitation for "chủ nhật tuần sau" said "chủ nhật" and no date.
    """
    named = named_days(request, today)
    if len({day for _, day in named}) != 1 or stated_dates(fold(request), today):
        return text
    if any(EVERY_WEEK.search(fold(words)) for words in (request, text)) or (
        OPENING.search(request)
    ):
        return text
    day = named[0][1]
    if day < today:
        # On a Sunday "thứ sáu tuần này" may mean the coming one.
        return text

    def line_with_date(line):
        found = list(DAY_ALONE.finditer(line))
        if len(found) != 1 or not MOMENT.search(line) or OPENING.search(line):
            return line
        if any(written_dates(line)):
            return line
        if DATE.search(fold(line)) or set(weekdays(found[0]["name"])) != {
            day.weekday() + 2
        }:
            return line
        start, end = found[0].start(), found[0].end()
        shown = f"{found[0]['name']}, ngày {day.day:02}/{day.month:02}/{day.year}"
        return line[:start] + shown + line[end:]

    return "\n".join(map(line_with_date, text.split("\n")))


def coming_date(day, month, start):
    """The first such day at or after ``start``."""
    for year in (start.year, start.year + 1):
        found = make_date(day, month, year)
        if found and found >= start:
            return found
    return None


@functools.lru_cache(maxsize=SOURCES)
def _source_dates(source):
    """The dates a source names."""
    return frozenset(dates(source))


def open_past_days(text, source, today):
    """``text`` of a notice with dots for a day already past that nobody gave.

    A notice of 27/12/2026 took registrations "từ ngày 20 tháng 12 đến ngày 25 tháng 12 năm
    2026". A day in a citation and one a source names stay.
    """
    known = _source_dates(source)

    def replace(match):
        day = make_date(match["day"], match["month"], match["year"])
        if (
            day is None
            or not 0 < (today - day).days <= 366
            or (day.day, day.month) in known
        ):
            return match[0]
        # Only a term still open for the reader. "Cuộc họp trước, ngày 10/12/2026" is a fact.
        line = text[: match.start()].rpartition("\n")[2]
        before = re.split(r"[.!?;]\s", line)[-1]
        plain = fold(before)
        if (
            CITED.search(plain)
            or PAST.search(before)
            or not OPEN_UNTIL.search(plain[-90:])
        ):
            return match[0]
        return f"……{match['one']}……{match['two']}{match['year']}"

    opened = SPELLED_DATE.sub(replace, text)
    return opened if opened == text else PAST_SPAN.sub(r"\g<head>……/……", opened)


# A file about what is still to come; a report or a record is about days that are past.
AHEAD = re.compile(
    r"\bke hoach\b|\bkich ban\b|\blo trinh\b|\bthoi (?:khoa|gian) bieu\b|"
    r"\blich (?:truc|hoc|lam|trinh|thi|hop|cong tac|tap|don|tuoi|nghi|phat|phan cong|hoat dong|"
    r"sinh hoat|bao tri|bao duong|on tap|giao|kham|tiem|cat|thu)\b|"
    r"\b(?:giay|thu|thiep) moi\b|\bmoi (?:hop|du|tham (?:du|gia)|cuoi)\b"
)
# "mới" (new) and "mời" (invite) look the same without their marks, "đã" and "đá" too.
INVITES = re.compile(r"\bmời\b", re.IGNORECASE)
SOON_DAYS = 60


def looks_ahead(subject):
    """True for a plan, a roster or an invitation, whose days are never past."""
    ahead = AHEAD.search(fold(subject)) or INVITES.search(subject)
    return bool(ahead) and not looks_back(subject)


COUNTDOWN = re.compile(
    r",? (?:tức là |nghĩa là )?(?:chỉ )?còn \d+ ngày nữa(?: (?:từ|kể từ|tính từ)"
    r" (?:thời điểm hiện tại|hôm nay|bây giờ))?(?=[.;,]|$)|"
    r"\s*(?:Lưu ý rằng )?(?:Các )?tuần bắt đầu (?:từ|vào) thứ hai[^.\n]*\.|"
    r"\s*\((?:chỉ )?(?:còn|đã qua) (?:khoảng )?\d+ ngày[^()\n]{0,60}\)|"
    r"\s*\((?:hôm nay|ngày mai|hôm mai|hôm qua)\)",
    re.IGNORECASE,
)


def without_countdown(text, request):
    """``text`` without "(còn 41 ngày nữa)", which is true only on the day it is written.

    The host's calendar tells CORE how far a day is, and a notice of 2026-12-27 repeated it.
    """
    return text if "còn" in request.lower().split() else COUNTDOWN.sub("", text)
