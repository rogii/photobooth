# Copyright (C) 2026 Jonas Brehmer

"""Daily TV playback windows shared by Gallery and the offline player."""

from datetime import datetime
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HH_MM = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def schedule_timezone(name):
    if not name or len(name) > 100 or name.startswith(("posix/", "right/")) or name in {"localtime", "posixrules"}:
        raise ValueError("Invalid time zone")
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        raise ValueError("Invalid time zone") from None


def slideshow_active(schedule, now=None):
    if not schedule:
        return True
    try:
        zone = schedule_timezone(schedule["timezone"])
        start, end = schedule["start"], schedule["end"]
        if not HH_MM.fullmatch(start) or not HH_MM.fullmatch(end) or start == end:
            return True
    except (KeyError, TypeError, ValueError):
        return True
    local = now.astimezone(zone) if now is not None else datetime.now(zone)
    minute = local.strftime("%H:%M")
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end
