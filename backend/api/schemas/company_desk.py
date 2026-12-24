from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


CompanyStatus = Literal["active", "paused", "archived"]
DeskChannel = Literal["website_chat", "website_review", "website_form", "email", "social"]
DeskStatus = Literal["open", "pending", "snoozed", "resolved"]
DeskPriority = Literal["low", "normal", "high", "urgent"]


class CompanyCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=2, max_length=160)
    website_url: str = Field(default="", max_length=500)
    industry: str = Field(default="", max_length=120)
    brand_color: str = Field(default="#4f46e5", max_length=24)
    description: str = Field(default="", max_length=2000)


class CompanyUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=2, max_length=160)
    website_url: str | None = Field(default=None, max_length=500)
    industry: str | None = Field(default=None, max_length=120)
    brand_color: str | None = Field(default=None, max_length=24)
    description: str | None = Field(default=None, max_length=2000)
    status: CompanyStatus | None = None


class CompanyChannelsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    social_account_ids: list[str] = Field(default_factory=list, max_length=50)


class CompanyWebsiteConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["connect", "disconnect", "rotate_token"]
    website_url: str | None = Field(default=None, max_length=500)
    clear_url: bool = False
    rotate_token: bool = False


class PublicIntakeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: Literal["website_chat", "website_review", "website_form"] = "website_chat"
    sender_name: str = Field(min_length=1, max_length=120)
    sender_email: str = Field(default="", max_length=180)
    sender_phone: str = Field(default="", max_length=40)
    subject: str = Field(default="", max_length=200)
    body: str = Field(min_length=1, max_length=5000)
    rating: int | None = Field(default=None, ge=1, le=5)
    page_url: str = Field(default="", max_length=1000)


class DeskMessageCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=8000)
    is_private: bool = False
    sender_name: str = Field(default="Owner", max_length=100)


class DeskConversationUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: DeskStatus | None = None
    priority: DeskPriority | None = None
    labels: list[str] | None = None
    csat_score: int | None = Field(default=None, ge=1, le=5)


class DeskAiDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    style: Literal["professional", "friendly", "concise", "empathetic", "technical", "diplomatic"] = "professional"


class DeskLiveReplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=8000)
    approved: bool = False
    sender_name: str = Field(default="Owner", max_length=100)


class DeskAiTriageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    apply_changes: bool = True


class ContactAiSummaryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    save_to_notes: bool = True


class ContactUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notes: str | None = Field(default=None, max_length=4000)
    tags: list[str] | None = None


class CannedResponseCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company_id: str | None = None
    short_code: str = Field(min_length=1, max_length=40)
    title: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=4000)
