from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _require_timezone(value: datetime | None) -> datetime | None:
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise ValueError("Event times must include a timezone offset.")
    return value


def _require_iana_timezone(value: str | None) -> str | None:
    if value is None:
        return value
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("Timezone must be a recognized IANA timezone.") from exc
    return value


class CalendarEventCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=10000)
    starts_at: datetime
    ends_at: datetime
    timezone: str = Field(min_length=1, max_length=64)

    @field_validator("title")
    @classmethod
    def title_must_contain_text(cls, value: str) -> str:
        title = value.strip()
        if not title:
            raise ValueError("Title cannot contain only whitespace.")
        return title

    @field_validator("starts_at", "ends_at")
    @classmethod
    def event_time_must_include_timezone(cls, value: datetime) -> datetime:
        return _require_timezone(value)

    @field_validator("timezone")
    @classmethod
    def timezone_must_be_valid(cls, value: str) -> str:
        return _require_iana_timezone(value)

    @model_validator(mode="after")
    def end_must_follow_start(self) -> "CalendarEventCreate":
        if self.starts_at >= self.ends_at:
            raise ValueError("Event end must be later than its start.")
        return self


class CalendarEventUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=10000)
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("title")
    @classmethod
    def title_must_contain_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        title = value.strip()
        if not title:
            raise ValueError("Title cannot contain only whitespace.")
        return title

    @field_validator("starts_at", "ends_at")
    @classmethod
    def event_time_must_include_timezone(
        cls,
        value: datetime | None,
    ) -> datetime | None:
        return _require_timezone(value)

    @field_validator("timezone")
    @classmethod
    def timezone_must_be_valid(cls, value: str | None) -> str | None:
        return _require_iana_timezone(value)


class CalendarEventResponse(BaseModel):
    id: str
    title: str
    description: str
    starts_at: str
    ends_at: str
    timezone: str
    created_at: str
    updated_at: str
