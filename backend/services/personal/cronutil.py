from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from backend.services.personal.timeutil import get_zone


class CronError(ValueError):
    """Raised when a cron expression cannot be parsed or matched."""


_ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@weekdays": "0 8 * * 1-5",
}

_MONTH_NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# Standard POSIX cron weekday numbering: 0 (and 7) = Sunday, 1 = Monday .. 6 = Saturday.
_DOW_NAMES = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}


def _parse_token(
    token: str,
    minimum: int,
    maximum: int,
    *,
    names: dict[str, int] | None = None,
    wrap_seven: bool = False,
) -> int:
    clean = token.strip().lower()
    if names and clean in names:
        val = names[clean]
    else:
        try:
            val = int(clean)
        except ValueError as exc:
            raise CronError(f"Invalid cron value '{token}'.") from exc
    if wrap_seven and val == 7:
        val = 0
    if val < minimum or val > maximum:
        raise CronError(f"Cron value '{token}' out of range [{minimum}, {maximum}].")
    return val


def _parse_field(
    expr: str,
    minimum: int,
    maximum: int,
    *,
    names: dict[str, int] | None = None,
    wrap_seven: bool = False,
) -> tuple[frozenset[int], bool]:
    text = expr.strip()
    if not text:
        raise CronError("Empty cron field.")
    if text == "*":
        return frozenset(range(minimum, maximum + 1)), True

    values: set[int] = set()
    for part in text.split(","):
        piece = part.strip()
        if not piece:
            raise CronError(f"Empty element in cron field '{expr}'.")
        step = 1
        if "/" in piece:
            base, step_str = piece.split("/", 1)
            try:
                step = int(step_str)
            except ValueError as exc:
                raise CronError(f"Invalid cron step '{piece}'.") from exc
            if step <= 0:
                raise CronError(f"Cron step must be positive in '{piece}'.")
        else:
            base = piece

        if base == "*":
            start, end = minimum, maximum
        elif "-" in base:
            lo_raw, hi_raw = base.split("-", 1)
            start = _parse_token(lo_raw, minimum, maximum, names=names, wrap_seven=False)
            end = _parse_token(hi_raw, minimum, maximum, names=names, wrap_seven=False)
            if wrap_seven and start == 7:
                start = 0
            if start > end:
                raise CronError(f"Invalid cron range '{piece}'.")
        else:
            single = _parse_token(base, minimum, maximum, names=names, wrap_seven=wrap_seven)
            start = end = single

        for v in range(start, end + 1, step):
            values.add(0 if (wrap_seven and v == 7) else v)

    return frozenset(values), False


@dataclass(frozen=True)
class CronSchedule:
    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_wildcard: bool
    dow_wildcard: bool

    def matches_day(self, year: int, month: int, day: int) -> bool:
        # Python weekday(): Mon=0..Sun=6 -> POSIX cron Sun=0, Mon=1..Sat=6
        posix_dow = (datetime(year, month, day).weekday() + 1) % 7
        dom_ok = day in self.days_of_month
        dow_ok = posix_dow in self.days_of_week
        if not self.dom_wildcard and not self.dow_wildcard:
            return dom_ok or dow_ok
        return dom_ok and dow_ok


def parse_cron(expr: str) -> CronSchedule:
    raw = " ".join((expr or "").strip().split())
    if not raw:
        raise CronError("Cron expression cannot be empty.")
    expanded = _ALIASES.get(raw.lower(), raw)
    parts = expanded.split(" ")
    if len(parts) != 5:
        raise CronError(f"Cron expression must have 5 fields (minute hour dom month dow): '{expr}'.")

    minutes, _ = _parse_field(parts[0], 0, 59)
    hours, _ = _parse_field(parts[1], 0, 23)
    doms, dom_wild = _parse_field(parts[2], 1, 31)
    months, _ = _parse_field(parts[3], 1, 12, names=_MONTH_NAMES)
    dows, dow_wild = _parse_field(parts[4], 0, 7, names=_DOW_NAMES, wrap_seven=True)
    return CronSchedule(
        expression=raw,
        minutes=minutes,
        hours=hours,
        days_of_month=doms,
        months=months,
        days_of_week=dows,
        dom_wildcard=dom_wild,
        dow_wildcard=dow_wild,
    )


def validate_cron(expr: str) -> str:
    schedule = parse_cron(expr)
    # Confirm at least one valid match exists within 8 years (e.g. catches Feb 31).
    next_cron_datetime(schedule.expression, datetime(2026, 1, 1, tzinfo=timezone.utc), "UTC")
    return schedule.expression


def next_cron_datetime(expr: str, after: datetime, tz_name: str = "UTC") -> datetime:
    """Compute next timezone-aware UTC occurrence strictly after ``after``, skipping DST gaps."""
    schedule = parse_cron(expr)
    zone = get_zone(tz_name)
    after_utc = after.replace(tzinfo=timezone.utc) if after.tzinfo is None else after.astimezone(timezone.utc)
    cursor = after_utc.astimezone(zone).replace(second=0, microsecond=0) + timedelta(minutes=1)
    max_year = cursor.year + 8

    while cursor.year <= max_year:
        if cursor.month not in schedule.months:
            next_months = [m for m in sorted(schedule.months) if m > cursor.month]
            if next_months:
                cursor = cursor.replace(month=next_months[0], day=1, hour=0, minute=0)
            else:
                cursor = cursor.replace(year=cursor.year + 1, month=min(schedule.months), day=1, hour=0, minute=0)
            continue

        days_in_month = calendar.monthrange(cursor.year, cursor.month)[1]
        if cursor.day > days_in_month or not schedule.matches_day(cursor.year, cursor.month, cursor.day):
            next_day = cursor.replace(hour=0, minute=0) + timedelta(days=1)
            cursor = datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=zone)
            continue

        if cursor.hour not in schedule.hours:
            next_hours = [h for h in sorted(schedule.hours) if h > cursor.hour]
            if next_hours:
                cursor = cursor.replace(hour=next_hours[0], minute=0)
            else:
                next_day = cursor.replace(hour=0, minute=0) + timedelta(days=1)
                cursor = datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=zone)
            continue

        if cursor.minute not in schedule.minutes:
            next_mins = [m for m in sorted(schedule.minutes) if m > cursor.minute]
            if next_mins:
                cursor = cursor.replace(minute=next_mins[0])
            else:
                next_hr = cursor.replace(minute=0) + timedelta(hours=1)
                cursor = datetime(next_hr.year, next_hr.month, next_hr.day, next_hr.hour, 0, tzinfo=zone)
            continue

        # Verify wall clock is real (not skipped by DST spring-forward) and strictly > after_utc.
        candidate_naive = (cursor.year, cursor.month, cursor.day, cursor.hour, cursor.minute)
        localized = datetime(*candidate_naive, tzinfo=zone, fold=0)
        cand_utc = localized.astimezone(timezone.utc)
        roundtrip = cand_utc.astimezone(zone)
        if (roundtrip.year, roundtrip.month, roundtrip.day, roundtrip.hour, roundtrip.minute) == candidate_naive:
            if cand_utc > after_utc:
                return cand_utc
        else:
            # Handle ambiguous fold=1 if spring/fall transition edge shifted minute
            localized_f1 = datetime(*candidate_naive, tzinfo=zone, fold=1)
            cand_utc_f1 = localized_f1.astimezone(timezone.utc)
            rt_f1 = cand_utc_f1.astimezone(zone)
            if (rt_f1.year, rt_f1.month, rt_f1.day, rt_f1.hour, rt_f1.minute) == candidate_naive and cand_utc_f1 > after_utc:
                return cand_utc_f1

        cursor = datetime(*candidate_naive, tzinfo=zone) + timedelta(minutes=1)

    raise CronError(f"No matching occurrence found within 8 years for '{expr}'.")
