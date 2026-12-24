import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


_EMAIL_PATTERN = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)


class GmailOAuthClientConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=10, max_length=300)
    client_secret: SecretStr = Field(min_length=1, max_length=512)


class GmailStatusResponse(BaseModel):
    configured: bool
    connected: bool
    email: str | None
    scopes: list[str]


class GmailAuthorizationResponse(BaseModel):
    authorization_url: str


class GmailMessageMetadata(BaseModel):
    id: str
    from_: str = Field(alias="from")
    subject: str
    date: str
    snippet: str

    model_config = ConfigDict(populate_by_name=True)


class GmailMessageDetail(GmailMessageMetadata):
    body: str
    html_body: str = ""
    links: list[dict[str, str]] = Field(default_factory=list)
    original_url: str = ""
    thread_id: str = ""
    is_read: bool = True


class GmailSendRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recipient: str = Field(min_length=3, max_length=254)
    subject: str = Field(min_length=1, max_length=998)
    body: str = Field(min_length=1, max_length=50000)

    @field_validator("recipient")
    @classmethod
    def recipient_must_be_one_email(cls, value: str) -> str:
        normalized = value.strip()
        if not _EMAIL_PATTERN.fullmatch(normalized):
            raise ValueError("Enter one valid recipient email address.")
        return normalized

    @field_validator("subject")
    @classmethod
    def subject_must_not_have_line_breaks(cls, value: str) -> str:
        if "\r" in value or "\n" in value:
            raise ValueError("The email subject cannot contain line breaks.")
        return value

    @field_validator("body")
    @classmethod
    def body_must_contain_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Email body cannot be blank.")
        return value


class GmailSendRequestDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]


class GmailSendRequestResponse(BaseModel):
    id: str
    recipient: str
    subject: str
    body: str
    message_id: str | None
    state: Literal[
        "pending",
        "approved",
        "rejected",
        "expired",
        "invalidated",
        "sending",
        "sent",
        "failed",
        "uncertain",
    ]
    expires_at: str
    created_at: str
