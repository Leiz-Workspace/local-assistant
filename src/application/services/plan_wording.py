"""Wording a file plan must not hold: notes to the user and deadlines nobody gave (ADR-203 §32).

Live 2026-12-26 a notice said "(Người dùng cần điền ngày cụ thể)" next to its open date, and two
notices asked for opinions "trước 17 giờ" although the user gave no such time. The host drops
the note, writes dots for the deadline of a notice, and names the deadline of any other file.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import re
from datetime import date

from src.application.services.file_claim_guard import fold
from src.application.services.stated_details import dates, same_time, times, weekdays

OPEN = re.compile(r"…|\.{3}|_{3}|\[[^\[\]\n]{2,40}\]")
ASIDE = re.compile(r"[ \t]*\((?P<note>[^()\n]{4,160})\)")
FILL = r"\b(?:dien|bo sung|cap nhat|chinh sua|thay|xac nhan|kiem tra)\b"
# "(Người dùng cần điền ngày cụ thể)" speaks to the author, never to the reader of the file.
TO_AUTHOR = re.compile(rf"^(?:nguoi (?:dung|soan(?: thao)?)|user)\b.*{FILL}")
# "(bạn cần điền đủ 12 số)" may guide the reader of a form, so these need one more cue.
MAYBE_AUTHOR = re.compile(
    rf"^(?:ban|can|vui long|hay|se)\b.*{FILL}.*"
    r"\b(?:cu the|sau|truoc khi|cho trong|vao day|cho nay|thuc te)\b"
)

LEAD = (
    r"(?<!\w)(?P<lead>(?:trước|chậm nhất|muộn nhất|"
    r"hạn (?:chót|cuối|nộp|góp ý|đăng ký|phản hồi|trả lời))"
    r"(?: ?:)?(?: (?:là|vào|lúc|đến|hết|khi))* )"
)
CLOCK = (
    r"(?:[01]?\d|2[0-3])(?: ?giờ(?: [0-5]\d(?![\d/])(?: phút)?)?|h(?:[0-5]\d)?(?!\w)"
    r"|:[0-5]\d(?!\d))(?: (?:sáng|trưa|chiều|tối|đêm)(?!\w| nay| mai))?"
)
DAY = (
    r"[0-3]?\d(?: tháng |[/-])(?:1[0-2]|0?[1-9])(?!\d)"
    r"(?:(?: năm |[/-])(?P<year>\d{4})(?!\d))?(?![/\d])"
)
BY_TIME = re.compile(
    rf"{LEAD}(?P<said>{CLOCK})(?! (?:làm việc|đồng hồ))", re.IGNORECASE
)
BY_DAY = re.compile(
    rf"{LEAD}(?P<between>(?:(?:{CLOCK}|…… giờ)[^.;\n\d]{{0,30}}?)?(?:ngày )?)(?P<said>{DAY})",
    re.IGNORECASE,
)
OPEN_DEADLINE = re.compile(
    r"(?<!\w)(?:trước|chậm nhất|muộn nhất|hạn)(?: [^\W\d_]+| ?:){0,4} (?:…… giờ|……/……)",
    re.IGNORECASE,
)
# "báo trước 5 giờ" is a length unless a day follows.
NOTICE_LENGTH = re.compile(r"\bbáo $", re.IGNORECASE)
ON_A_DAY = re.compile(r",? (?:cùng ngày|ngày|thứ|chủ nhật|hôm)\b", re.IGNORECASE)
# The user asks for a deadline counted from something else: "có mặt trước 15 phút".
COUNTED = re.compile(
    r"\b(?:\d+|mot|hai|ba|nua) ?(?:phut|tieng|gio|ngay|tuan|h|p)\b.{0,12}\btruoc\b"
    r"|\btruoc\b.{0,20}\b(?:\d+|mot|hai|ba|nua) ?(?:phut|tieng|ngay|tuan)\b"
)
# A day said without its date: the planner works the date out.
RELATIVE = re.compile(
    r"\b(?:ngay mai|ngay kia|ngay mot|hom nay|hom sau|cuoi (?:tuan|thang|nam)|"
    r"dau (?:tuan|thang|nam)|(?:tuan|thang) (?:nay|sau|toi)|trong vong|\d+ ngay)\b"
)
NOTICE = re.compile(r"\b(?:thong bao|giay moi|thu moi|cong van|thu ngo)\b")
# These files are made of times the planner is asked to propose.
SCHEDULE = re.compile(
    r"\b(?:noi quy|quy dinh|quy che|quy trinh|ke hoach|lich|chuong trinh|tien do|lo trinh|"
    r"thoi gian bieu|thoi khoa bieu)\b"
)


def without_asides(text, request):
    """``text`` without a bracketed note that asks its author to fill something in.

    Dots take the note's place when nothing else in the text shows the open place. A user who
    writes about "người dùng" may want such a sentence, so then nothing is dropped.
    """
    if re.search(r"\bnguoi (?:dung|soan)\b", fold(request)):
        return text

    def drop(match):
        note = fold(match["note"])
        if not (TO_AUTHOR.search(note) or MAYBE_AUTHOR.search(note)):
            return match[0]
        rest = text[: match.start()] + text[match.end() :]
        return "" if OPEN.search(rest) else " ……"

    return ASIDE.sub(drop, text)


def is_notice(subject):
    """True for a notice, an invitation or a letter, whose deadline is a fact of the user."""
    words = fold(subject)
    return bool(NOTICE.search(words)) and not SCHEDULE.search(words)


def _invented(source, today):
    """Return the two tests for a deadline's time and for its date."""
    words = fold(source)
    counted, relative = COUNTED.search(words), RELATIVE.search(words)
    given, days, named = times(source), dates(source), set(weekdays(source))

    def by_time(match):
        before, after = match.string[: match.start()], match.string[match.end() :]
        if NOTICE_LENGTH.search(before) and not ON_A_DAY.match(after):
            return False
        shown = times(match["said"])
        return not counted and not any(
            same_time(one, time) for one in given for time in shown
        )

    def by_day(match):
        found = list(dates(match["said"]))
        if counted or relative or not found or found[0] in days:
            return False
        day, month = found[0]
        try:
            moment = date(int(match["year"] or today.year), month, day)
        except ValueError:
            return False
        # A past date is a fact about the past ("xây trước ngày 15/10/1993"), not a deadline.
        past = match["year"] and moment < today
        return not past and moment.weekday() + 2 not in named

    return by_time, by_day


def open_deadlines(text, source, today):
    """``text`` with dots for each deadline that no source gives."""
    by_time, by_day = _invented(source, today)
    text = BY_TIME.sub(
        lambda m: f"{m['lead']}…… giờ" if by_time(m) else m[0],
        text,
    )
    return BY_DAY.sub(
        lambda m: (
            f"{m['lead']}{m['between']}……/……" + (f"/{m['year']}" if m["year"] else "")
            if by_day(m)
            else m[0]
        ),
        text,
    )


def invented_deadlines(texts, source, today):
    """The deadlines of a file that no source gives, each once."""
    by_time, by_day = _invented(source, today)
    found = {}
    for text in texts:
        for pattern, test in ((BY_TIME, by_time), (BY_DAY, by_day)):
            found |= {
                m[0].strip().lower(): None for m in pattern.finditer(text) if test(m)
            }
    return list(found)


def open_labels(text):
    """The open deadlines a text shows, for the answer: "trước …… giờ"."""
    return [match[0] for match in OPEN_DEADLINE.finditer(text)]


def rewrite(value, change):
    """``value`` with ``change`` applied to every text of its lists and mappings."""
    if type(value) is str:
        return change(value)
    if type(value) is list:
        return [rewrite(item, change) for item in value]
    if type(value) is dict:
        return {key: rewrite(item, change) for key, item in value.items()}
    return value


def all_texts(value):
    """Every text inside a value, in order."""
    found = []
    rewrite(value, lambda text: found.append(text) or text)
    return found
