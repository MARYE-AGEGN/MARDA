from datetime import datetime
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


ReminderRecurrence = Literal["daily", "weekly", "monthly"]


def _require_aware_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Reminder times must include a timezone offset.")
    return value


def _require_iana_timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("Timezone must be a recognized IANA timezone.") from exc
    return value


class ReminderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=10000)
    scheduled_at: datetime
    timezone: str = Field(min_length=1, max_length=64)
    recurrence_rule: ReminderRecurrence | None = None
    task_id: UUID | None = None
    event_id: UUID | None = None

    @field_validator("title")
    @classmethod
    def title_must_contain_text(cls, value: str) -> str:
        title = value.strip()
        if not title:
            raise ValueError("Reminder title cannot contain only whitespace.")
        return title

    @field_validator("scheduled_at")
    @classmethod
    def scheduled_time_must_include_timezone(cls, value: datetime) -> datetime:
        return _require_aware_datetime(value)

    @field_validator("timezone")
    @classmethod
    def timezone_must_be_valid(cls, value: str) -> str:
        return _require_iana_timezone(value)

    @model_validator(mode="after")
    def reminder_cannot_link_to_task_and_event(self) -> "ReminderCreate":
        if self.task_id is not None and self.event_id is not None:
            raise ValueError("A reminder can link to a task or an event, not both.")
        return self


class ReminderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=10000)
    scheduled_at: datetime | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    recurrence_rule: ReminderRecurrence | None = None
    task_id: UUID | None = None
    event_id: UUID | None = None

    @field_validator("title")
    @classmethod
    def title_must_contain_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        title = value.strip()
        if not title:
            raise ValueError("Reminder title cannot contain only whitespace.")
        return title

    @field_validator("scheduled_at")
    @classmethod
    def scheduled_time_must_include_timezone(
        cls,
        value: datetime | None,
    ) -> datetime | None:
        return None if value is None else _require_aware_datetime(value)

    @field_validator("timezone")
    @classmethod
    def timezone_must_be_valid(cls, value: str | None) -> str | None:
        return None if value is None else _require_iana_timezone(value)


class ReminderSnooze(BaseModel):
    model_config = ConfigDict(extra="forbid")

    until: datetime

    @field_validator("until")
    @classmethod
    def snooze_time_must_include_timezone(cls, value: datetime) -> datetime:
        return _require_aware_datetime(value)


class ReminderResponse(BaseModel):
    id: UUID
    title: str
    description: str
    task_id: UUID | None
    event_id: UUID | None
    scheduled_at: str
    timezone: str
    recurrence_rule: ReminderRecurrence | None
    snoozed_until: str | None
    status: Literal["scheduled", "completed", "dismissed"]
    last_fired_at: str | None
    created_at: str
    updated_at: str
    task_title: str | None
    event_title: str | None


class ReminderHistoryResponse(BaseModel):
    id: UUID
    action: Literal[
        "created",
        "updated",
        "snoozed",
        "fired",
        "dismissed",
        "deleted",
    ]
    changed_fields: list[str]
    created_at: str
