from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


TaskStatus = Literal["queued", "running", "completed", "failed", "cancelled"]


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=12000)
    conversation_id: UUID | None = None

    @field_validator("message")
    @classmethod
    def message_must_contain_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Message cannot contain only whitespace.")
        return value


class ChatAccepted(BaseModel):
    task_id: UUID
    conversation_id: UUID
    status: TaskStatus


class TaskStatusResponse(BaseModel):
    id: UUID
    conversation_id: UUID | None
    status: TaskStatus
    result: str | None
    error_code: str | None
    created_at: str
    updated_at: str


class TaskCancellationResponse(BaseModel):
    accepted: bool
