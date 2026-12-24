from uuid import UUID

from pydantic import BaseModel, Field, field_validator


def _validate_tags(tags: list[str]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        value = tag.strip()
        if not value:
            raise ValueError("Tags cannot be empty.")
        if len(value) > 40:
            raise ValueError("Tags must be 40 characters or fewer.")
        key = value.casefold()
        if key not in seen:
            normalized.append(value)
            seen.add(key)
    if len(normalized) > 20:
        raise ValueError("A note can have at most 20 tags.")
    return normalized


class NoteCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=50000)
    tags: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("title")
    @classmethod
    def title_must_contain_text(cls, value: str) -> str:
        title = value.strip()
        if not title:
            raise ValueError("Title cannot contain only whitespace.")
        return title

    @field_validator("tags")
    @classmethod
    def tags_must_be_valid(cls, value: list[str]) -> list[str]:
        return _validate_tags(value)


class NoteUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    body: str | None = Field(default=None, max_length=50000)
    tags: list[str] | None = Field(default=None, max_length=20)

    @field_validator("title")
    @classmethod
    def title_must_contain_text(cls, value: str | None) -> str | None:
        if value is None:
            return value
        title = value.strip()
        if not title:
            raise ValueError("Title cannot contain only whitespace.")
        return title

    @field_validator("tags")
    @classmethod
    def tags_must_be_valid(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _validate_tags(value)


class NoteResponse(BaseModel):
    id: UUID
    title: str
    body: str
    tags: list[str]
    created_at: str
    updated_at: str
