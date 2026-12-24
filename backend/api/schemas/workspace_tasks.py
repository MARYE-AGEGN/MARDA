from datetime import datetime
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


Priority = Literal["low", "normal", "high"]
TaskStatus = Literal["open", "in_progress", "completed"]
RecurrenceRule = Literal["daily", "weekly", "monthly"]


def _require_timezone(value: datetime | None) -> datetime | None:
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise ValueError("Due dates must include a timezone offset.")
    return value


def _require_iana_timezone(value: str | None) -> str | None:
    if value is None:
        return value
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("Timezone must be a recognized IANA timezone.") from exc
    return value


class WorkspaceTaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=10000)
    priority: Priority = "normal"
    due_at: datetime | None = None
    project_id: UUID | None = None
    parent_task_id: UUID | None = None
    category_ids: list[UUID] = Field(default_factory=list, max_length=50)
    progress: int = Field(default=0, ge=0, le=100)
    recurrence_rule: RecurrenceRule | None = None
    recurrence_timezone: str | None = Field(default=None, max_length=64)

    @field_validator("title")
    @classmethod
    def title_must_contain_text(cls, value: str) -> str:
        title = value.strip()
        if not title:
            raise ValueError("Title cannot contain only whitespace.")
        return title

    @field_validator("due_at")
    @classmethod
    def due_date_must_include_timezone(
        cls,
        value: datetime | None,
    ) -> datetime | None:
        return _require_timezone(value)

    @field_validator("recurrence_timezone")
    @classmethod
    def recurrence_timezone_must_be_valid(cls, value: str | None) -> str | None:
        return _require_iana_timezone(value)

    @model_validator(mode="after")
    def recurrence_requires_due_date_and_timezone(self) -> "WorkspaceTaskCreate":
        if self.recurrence_rule is not None and (
            self.due_at is None or self.recurrence_timezone is None
        ):
            raise ValueError(
                "Recurring tasks require a due date and an IANA timezone."
            )
        return self


class WorkspaceTaskUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=10000)
    priority: Priority | None = None
    status: TaskStatus | None = None
    due_at: datetime | None = None
    project_id: UUID | None = None
    parent_task_id: UUID | None = None
    category_ids: list[UUID] | None = Field(default=None, max_length=50)
    progress: int | None = Field(default=None, ge=0, le=100)
    recurrence_rule: RecurrenceRule | None = None
    recurrence_timezone: str | None = Field(default=None, max_length=64)

    @field_validator("title")
    @classmethod
    def title_must_contain_text(cls, value: str | None) -> str | None:
        if value is None:
            return value
        title = value.strip()
        if not title:
            raise ValueError("Title cannot contain only whitespace.")
        return title

    @field_validator("due_at")
    @classmethod
    def due_date_must_include_timezone(
        cls,
        value: datetime | None,
    ) -> datetime | None:
        return _require_timezone(value)

    @field_validator("recurrence_timezone")
    @classmethod
    def recurrence_timezone_must_be_valid(cls, value: str | None) -> str | None:
        return _require_iana_timezone(value)


class WorkspaceTaskCategorySummary(BaseModel):
    id: UUID
    name: str


class WorkspaceTaskResponse(BaseModel):
    id: UUID
    title: str
    description: str
    priority: Priority
    status: TaskStatus
    due_at: str | None
    started_at: str | None
    completed_at: str | None
    created_at: str
    updated_at: str
    project_id: UUID | None
    project_name: str | None
    parent_task_id: UUID | None
    progress: int
    recurrence_rule: RecurrenceRule | None
    recurrence_timezone: str | None
    recurrence_parent_id: UUID | None
    recurrence_next_task_id: UUID | None
    categories: list["WorkspaceTaskCategorySummary"]
    depends_on_task_ids: list[UUID]


class WorkspaceProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=10000)

    @field_validator("name")
    @classmethod
    def name_must_contain_text(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("Project name cannot contain only whitespace.")
        return name


class WorkspaceProjectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=10000)
    status: Literal["active", "archived"] | None = None

    @field_validator("name")
    @classmethod
    def name_must_contain_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        name = value.strip()
        if not name:
            raise ValueError("Project name cannot contain only whitespace.")
        return name


class WorkspaceProjectResponse(BaseModel):
    id: UUID
    name: str
    description: str
    status: Literal["active", "archived"]
    created_at: str
    updated_at: str


class WorkspaceTaskCategoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)

    @field_validator("name")
    @classmethod
    def name_must_contain_text(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("Category name cannot contain only whitespace.")
        return name


class WorkspaceTaskCategoryUpdate(WorkspaceTaskCategoryCreate):
    pass


class WorkspaceTaskCategoryResponse(BaseModel):
    id: UUID
    name: str
    created_at: str
    updated_at: str


class WorkspaceTaskDependenciesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    depends_on_task_ids: list[UUID] = Field(max_length=100)


class WorkspaceTaskDependenciesResponse(BaseModel):
    depends_on_task_ids: list[UUID]


class WorkspaceTaskHistoryResponse(BaseModel):
    id: UUID
    action: Literal["created", "updated", "deleted"]
    changed_fields: list[str]
    created_at: str
