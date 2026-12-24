from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def get_zone(name: str | None):
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return timezone.utc


def _time_from(text: str) -> time | None:
    match = re.search(r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", text)
    if not match:
        return None
    hour, minute, meridiem = int(match.group(1)), int(match.group(2) or 0), match.group(3)
    if meridiem == "pm" and hour < 12:
        hour += 12
    if meridiem == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


def parse_when(text: str, now: datetime, tz_name: str = "UTC", default_time: time = time(9, 0)) -> datetime | None:
    """Parse a small, predictable set of natural-language times. Returns an aware datetime or None."""
    zone = get_zone(tz_name)
    local_now = now.astimezone(zone)
    lowered = text.lower()
    at = _time_from(lowered)
    relative = re.search(r"\bin\s+(\d+)\s+(minute|hour|day|week)s?\b", lowered)
    if relative:
        amount, unit = int(relative.group(1)), relative.group(2)
        delta = {"minute": timedelta(minutes=amount), "hour": timedelta(hours=amount), "day": timedelta(days=amount), "week": timedelta(weeks=amount)}[unit]
        result = local_now + delta
        if unit in {"day", "week"}:
            result = datetime.combine(result.date(), at or default_time, tzinfo=zone)
        return result
    target: date | None = None
    iso = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", lowered)
    if iso:
        target = date.fromisoformat(iso.group(1))
    elif "tomorrow" in lowered:
        target = local_now.date() + timedelta(days=1)
    elif "today" in lowered or "tonight" in lowered:
        target = local_now.date()
    elif "next week" in lowered:
        target = local_now.date() + timedelta(days=7 - local_now.weekday())
    else:
        for index, day in enumerate(WEEKDAYS):
            if re.search(rf"\b{day}\b", lowered):
                ahead = (index - local_now.weekday()) % 7 or 7
                target = local_now.date() + timedelta(days=ahead)
                break
    if target is None:
        return None
    return datetime.combine(target, at or default_time, tzinfo=zone)


def day_bounds(day: date, tz_name: str = "UTC") -> tuple[datetime, datetime]:
    zone = get_zone(tz_name)
    start = datetime.combine(day, time(0, 0), tzinfo=zone)
    return start, start + timedelta(days=1)


def free_slots(
    day: date,
    busy: list[tuple[datetime, datetime]],
    *,
    tz_name: str = "UTC",
    work_start: time = time(9, 0),
    work_end: time = time(18, 0),
    min_minutes: int = 30,
    not_before: datetime | None = None,
) -> list[tuple[datetime, datetime]]:
    zone = get_zone(tz_name)
    window_start = datetime.combine(day, work_start, tzinfo=zone)
    window_end = datetime.combine(day, work_end, tzinfo=zone)
    if not_before is not None:
        window_start = max(window_start, not_before.astimezone(zone))
    merged: list[tuple[datetime, datetime]] = []
    for s, e in sorted((s.astimezone(zone), e.astimezone(zone)) for s, e in busy):
        if e <= window_start or s >= window_end:
            continue
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    slots, cursor = [], window_start
    for s, e in merged:
        if s - cursor >= timedelta(minutes=min_minutes):
            slots.append((cursor, s))
        cursor = max(cursor, e)
    if window_end - cursor >= timedelta(minutes=min_minutes):
        slots.append((cursor, window_end))
    return slots
