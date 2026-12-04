"""Render the server clock as a day-precision policy line and a minute-precision current-turn line (QW2)."""

import functools
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

LOGGER = logging.getLogger(__name__)
HOST_TIMEZONE = "Asia/Ho_Chi_Minh"
# Vietnam has kept UTC+7 without daylight saving since 1975, so the fixed offset is exact
# when the host has no time zone database (the stack image does not install tzdata).
FALLBACK_TIMEZONE = timezone(timedelta(hours=7), HOST_TIMEZONE)
WEEKDAYS = ("thứ Hai", "thứ Ba", "thứ Tư", "thứ Năm", "thứ Sáu", "thứ Bảy", "Chủ nhật")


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


def date_line(now):
    """Return the system policy line; day precision keeps the system prefix cacheable all day."""
    local = local_time(now)
    return (
        f"Hôm nay là {local:%Y-%m-%d} ({WEEKDAYS[local.weekday()]}), "
        f"múi giờ {HOST_TIMEZONE}."
    )


def offset_text(moment):
    """Render the UTC offset of an aware datetime as UTC+07:00 (UTC for a zero offset)."""
    offset = moment.strftime("%z")
    if not offset or offset in ("+0000", "-0000"):
        return "UTC"
    return f"UTC{offset[:3]}:{offset[3:5]}"


def time_line(now):
    """Return the host-written line closing the current user turn with the exact minute.

    The date comes from the policy line built from the same instant. The line names the zone
    and its UTC offset, so a question about another city's time is never answered by echoing
    the host minute as if it were that city's.
    """
    local = local_time(now)
    return (
        f"[Host] Bây giờ là {local:%H:%M} giờ Việt Nam "
        f"({HOST_TIMEZONE}, {offset_text(local)})."
    )
