from calendar import monthrange
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def next_recurrence_datetime(
    value: datetime,
    recurrence_rule: str,
    timezone_name: str,
) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Recurring times must include a timezone.")
    local_value = value.astimezone(ZoneInfo(timezone_name))
    if recurrence_rule == "daily":
        next_local = local_value + timedelta(days=1)
    elif recurrence_rule == "weekly":
        next_local = local_value + timedelta(weeks=1)
    elif recurrence_rule == "monthly":
        year = local_value.year + (local_value.month // 12)
        month = local_value.month % 12 + 1
        day = min(local_value.day, monthrange(year, month)[1])
        next_local = local_value.replace(year=year, month=month, day=day)
    else:
        raise ValueError("Unsupported recurrence rule.")
    return next_local.astimezone(timezone.utc)
