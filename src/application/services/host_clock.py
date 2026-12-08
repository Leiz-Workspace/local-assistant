"""Render the server clock as a date line (measured or quiet) and, only when asked, the current minute (ADR-206)."""

import functools
import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

LOGGER = logging.getLogger(__name__)
HOST_TIMEZONE = "Asia/Ho_Chi_Minh"
# Vietnam has kept UTC+7 without daylight saving since 1975, so the fixed offset is exact
# when the host has no time zone database (the stack image does not install tzdata).
FALLBACK_TIMEZONE = timezone(timedelta(hours=7), HOST_TIMEZONE)
WEEKDAYS = ("thứ Hai", "thứ Ba", "thứ Tư", "thứ Năm", "thứ Sáu", "thứ Bảy", "Chủ nhật")
WEEKDAYS_EN = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
# A question about the current clock time, in Vietnamese (accented or not) or English.
# "bây giờ" alone means "now" and is not a time question; a date question needs no minute
# because the date is already in the system prompt. Every arm needs a now-anchor ("rồi",
# "bây giờ", "hiện tại", "is it", a leading "time now"), so a duration ("mất bao nhiêu
# giờ", "mấy giờ mỗi ngày"), a schedule ("họp lúc mấy giờ", "what time does it open") or
# "time complexity" never gets the minute; a missed question still has time.now.
_HOUR = r"(?:gi[oờ]|h)"
_NOT_CLOCK = r"(?!\s*(?:complexit|zones?\b|limits?\b|frames?\b|differen|series\b))"
_CLOCK_PHRASES = (
    r"\bwhat(?:'|\u2019)?s\s+the\s+time\b",
    r"\bwhat\s+is\s+the\s+time\b",
    r"\btell\s+me\s+the\s+time\b",
    r"\bcurrent\s+time\b",
)
_ASKS_TIME = re.compile(
    r"\bm[aấ]y\s*" + _HOUR + r"\s+r[oồ]i\b"
    r"|\b(?:b[aâ]y\s+gi[oờ]|hi[eệ]n\s+t[aạ]i|gi[oờ](?:\s+n[aà]y)?)\s+(?:l[aà]\s+)?"
    r"(?:m[aấ]y|bao\s+nhi[eê]u)\s*" + _HOUR + r"\b"
    r"|\bgi[oờ]\s+hi[eệ]n\s+t[aạ]i\b"
    r"|\bth[oờ]i\s+gian\s+hi[eệ]n\s+t[aạ]i\b"
    r"|\btime\s+is\s+it\b"
    r"|^\W*time\s+(?:right\s+)?now\b|"
    + "|".join(phrase + _NOT_CLOCK for phrase in _CLOCK_PHRASES),
    re.IGNORECASE,
)


@functools.cache
def host_timezone():
    """Return the host time zone, falling back to its fixed offset when tz data is missing."""
    try:
        return ZoneInfo(HOST_TIMEZONE)
    except ZoneInfoNotFoundError:
        LOGGER.warning("host_clock_timezone_database_missing fallback=utc_plus_7")
        return FALLBACK_TIMEZONE


def host_now():
    """Read the server clock in the host time zone; a client never supplies the time."""
    return datetime.now(host_timezone())


def local_time(now):
    """Convert an aware instant to host time and refuse naive or non-datetime values."""
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("invalid_host_clock")
    return now.astimezone(host_timezone())


def date_line(now, identity=False):
    """Return the system date line; day precision keeps the system prefix cacheable all day.

    A decision, plan or structured request (``identity`` false) gets the measured Vietnamese
    line, byte-identical to origin/production: on the live W/en ablation of 2026-12-08 the
    English line alone scored 18/20 and the Vietnamese line with the production action
    policies 20/20 (ADR-206 §2.5). A user-visible answer (``identity`` true) gets the quiet
    English fact that goes with the Aevra answer policy.
    """
    local = local_time(now)
    if not identity:
        return (
            f"Hôm nay là {local:%Y-%m-%d} ({WEEKDAYS[local.weekday()]}), "
            f"múi giờ {HOST_TIMEZONE}."
        )
    return (
        f"Date: {local:%Y-%m-%d} ({WEEKDAYS_EN[local.weekday()]}), "
        f"time zone {HOST_TIMEZONE}."
    )


def asks_time(text):
    """Whether a user message asks for the current clock time (Vietnamese or English)."""
    if not isinstance(text, str):
        return False
    return bool(_ASKS_TIME.search(unicodedata.normalize("NFC", text)))


def offset_text(moment):
    """Render the UTC offset of an aware datetime as UTC+07:00 (UTC for a zero offset)."""
    offset = moment.strftime("%z")
    if not offset or offset in ("+0000", "-0000"):
        return "UTC"
    return f"UTC{offset[:3]}:{offset[3:5]}"


def time_line(now):
    """Return the line closing a current user turn that asks the time, with the exact minute.

    The date comes from the system line built from the same instant. The line names the zone
    and its UTC offset, so a question about another city's time is never answered by echoing
    the host minute as if it were that city's.
    """
    local = local_time(now)
    return f"Current time: {local:%H:%M} ({HOST_TIMEZONE}, {offset_text(local)})."
