from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


SocialPlatform = Literal[
    "linkedin",
    "facebook",
    "instagram",
    "youtube",
    "tiktok",
    "x",
    "telegram",
    "gmail",
    "whatsapp",
    "threads",
    "reddit",
]
DraftStatus = Literal["draft", "pending_review", "approved", "rejected"]
ReviewStatus = Literal[
    "pending",
    "approved",
    "rejected",
    "expired",
    "invalidated",
    "consumed",
]
CapabilitySupportStatus = Literal[
    "supported_operational",
    "requires_additional_permissions",
    "requires_developer_approval",
    "unavailable_via_api",
    "requires_manual_action",
]
ResponseStyle = Literal[
    "professional",
    "friendly",
    "concise",
    "detailed",
    "technical",
    "appreciative",
    "diplomatic",
    "business",
]
PublicationStatus = Literal[
    "draft",
    "awaiting_approval",
    "scheduled",
    "publishing",
    "published",
    "failed",
    "cancelled",
]


class PlatformCapabilityResponse(BaseModel):
    name: str
    status: CapabilitySupportStatus | str
    required_scope: str = ""
    notes: str = ""


class SocialPlatformResponse(BaseModel):
    platform: SocialPlatform
    display_name: str
    adapter_status: Literal["configured_adapter", "not_implemented"]
    auth_method: str = "oauth2"
    default_redirect_uri: str = ""
    default_scopes: list[str] = Field(default_factory=list)
    api_limitations: list[str] = Field(default_factory=list)
    rules: dict[str, Any] = Field(default_factory=dict)
    capabilities: list[PlatformCapabilityResponse]


class ConnectAccessTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_token: SecretStr = Field(min_length=5, max_length=4096)
    refresh_token: SecretStr | None = Field(default=None, max_length=4096)
    scopes: list[str] | None = None
    display_name: str = Field(default="", max_length=200)
    external_account_id: str = Field(default="", max_length=200)


class OAuthAppConfigureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=2, max_length=300)
    client_secret: SecretStr = Field(min_length=1, max_length=512)
    redirect_uri: str = Field(default="", max_length=500)
    scopes: list[str] | None = None


class OAuthAppResponse(BaseModel):
    id: str
    platform: SocialPlatform
    client_id: str
    redirect_uri: str
    scopes: list[str]
    configured: bool
    updated_at: str


class OAuthStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: SocialPlatform
    account_id: str | None = None
    scopes: list[str] | None = None


class OAuthStartResponse(BaseModel):
    authorization_url: str
    state: str
    platform: SocialPlatform


class TelegramConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_token: SecretStr = Field(min_length=10, max_length=200)
    default_chat_id: str = Field(default="", max_length=100)
    display_name: str = Field(default="", max_length=200)


class TelegramPersonalConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_id: int = Field(gt=0)
    api_hash: SecretStr = Field(min_length=16, max_length=128)


class TelegramPersonalPhoneStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone_number: str = Field(min_length=7, max_length=40)


class TelegramPersonalPhoneVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login_id: str = Field(default="", max_length=120)
    code: str = Field(min_length=3, max_length=20)
    password: SecretStr | None = Field(default=None, max_length=256)


class TelegramPersonal2FARequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login_id: str = Field(default="", max_length=120)
    password: SecretStr = Field(min_length=1, max_length=256)


class TelegramPersonalEditMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: str = Field(min_length=1, max_length=64)
    message_id: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=4096)
    user_confirmed: bool = False


class TelegramPersonalDeleteMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: str = Field(min_length=1, max_length=64)
    message_ids: list[str] = Field(min_length=1, max_length=50)
    revoke: bool = True
    user_confirmed: bool = False


class WhatsAppWebhookConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verify_token: SecretStr = Field(min_length=6, max_length=256)
    app_secret: SecretStr | None = Field(default=None, max_length=256)


class WhatsAppConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_token: SecretStr = Field(min_length=10, max_length=4096)
    phone_number_id: str = Field(min_length=4, max_length=100)
    default_recipient: str = Field(default="", max_length=40)
    display_name: str = Field(default="", max_length=200)


class SocialAccountCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: SocialPlatform
    account_identifier: str = Field(min_length=1, max_length=200)
    display_name: str = Field(min_length=1, max_length=200)

    @field_validator("account_identifier", "display_name")
    @classmethod
    def values_must_contain_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Account name and identifier cannot be blank.")
        return normalized


class SocialAccountResponse(BaseModel):
    id: str
    platform: SocialPlatform
    account_identifier: str
    display_name: str
    username: str = ""
    profile_image_url: str = ""
    profile_url: str = ""
    connection_status: Literal[
        "pending_configuration",
        "connected",
        "disconnected",
        "error",
        "expired",
    ]
    connection_kind: str = ""
    auth_status: str = "unauthenticated"
    auth_method: str = "none"
    granted_scopes: list[str] = Field(default_factory=list)
    last_synced_at: str | None = None
    token_expires_at: str | None = None
    has_refresh_token: bool = False
    followers_count: int | None = None
    last_error: str = ""
    api_limitations: list[str] = Field(default_factory=list)
    capabilities: list[PlatformCapabilityResponse] = Field(default_factory=list)
    connection_note: str
    created_at: str
    updated_at: str


class SocialDraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: SocialPlatform
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(default="", max_length=20000)
    account_id: str | None = None
    content_type: Literal["text", "image", "video", "link", "document"] = "text"
    media: list[dict[str, Any]] = Field(default_factory=list)
    hashtags: list[str] = Field(default_factory=list)
    mentions: list[str] = Field(default_factory=list)
    link_url: str = Field(default="", max_length=2000)
    source_note_id: str | None = None

    @field_validator("title")
    @classmethod
    def title_must_contain_text(cls, value: str) -> str:
        title = value.strip()
        if not title:
            raise ValueError("Draft title cannot be blank.")
        return title


class SocialDraftUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: SocialPlatform | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    content: str | None = Field(default=None, max_length=20000)
    account_id: str | None = None
    content_type: Literal["text", "image", "video", "link", "document"] | None = None
    media: list[dict[str, Any]] | None = None
    hashtags: list[str] | None = None
    mentions: list[str] | None = None
    link_url: str | None = Field(default=None, max_length=2000)
    source_note_id: str | None = None

    @field_validator("title")
    @classmethod
    def title_must_contain_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        title = value.strip()
        if not title:
            raise ValueError("Draft title cannot be blank.")
        return title


class SocialReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: UUID
    decision: Literal["approve", "reject"]


class SocialDraftResponse(BaseModel):
    id: UUID
    platform: SocialPlatform
    title: str
    content: str
    status: DraftStatus
    account_id: str | None = None
    content_type: str = "text"
    media: list[dict[str, Any]] = Field(default_factory=list)
    hashtags: list[str] = Field(default_factory=list)
    mentions: list[str] = Field(default_factory=list)
    link_url: str = ""
    source_note_id: str | None = None
    version: int = 1
    duplicate_warning: str | None = None
    approval_id: UUID | None = None
    approval_status: ReviewStatus | None = None
    approval_expires_at: str | None = None
    created_at: str
    updated_at: str


class SocialAuditEventResponse(BaseModel):
    id: int
    event_type: str
    subject: str | None
    outcome: str
    details: dict[str, object]
    created_at: str


class InboxItemUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_read: bool | None = None
    is_answered: bool | None = None
    is_saved: bool | None = None
    is_archived: bool | None = None
    is_flagged: bool | None = None
    priority: Literal["low", "normal", "high", "urgent"] | None = None


class InboxReactRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reaction: Literal["like", "love", "celebrate"] = "like"


class ResponseDraftCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    style: ResponseStyle = "professional"
    reply_mode: Literal["public", "private"] = "public"
    custom_text: str | None = Field(default=None, max_length=10000)


class ResponseDraftUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edited_content: str | None = Field(default=None, min_length=1, max_length=10000)
    style: ResponseStyle | None = None
    reply_mode: Literal["public", "private"] | None = None


class ResponseTransformRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["regenerate", "shorter", "detailed", "change_tone"]
    style: ResponseStyle | None = None


class ApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]


class ResponseSendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve_now: bool = False


class FollowupReminderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scheduled_at: datetime
    timezone_name: str = Field(default="UTC", min_length=1, max_length=64)
    title: str | None = Field(default=None, max_length=200)


class StudioAssistRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal[
        "ideas",
        "draft",
        "rewrite",
        "headline",
        "caption",
        "hashtags",
        "cta",
        "summarize",
        "from_note",
        "linkedin_post",
        "video_metadata",
    ]
    topic: str = Field(default="", max_length=500)
    draft_title: str = Field(default="", max_length=200)
    draft_content: str = Field(default="", max_length=20000)
    platform: SocialPlatform = "linkedin"
    source_note_id: str | None = None


class DraftAdaptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_platforms: list[SocialPlatform] = Field(min_length=1, max_length=8)


class PublicationStageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_ids: list[str] = Field(min_length=1, max_length=20)
    draft_id: str | None = None
    title: str = Field(default="", max_length=200)
    content: str = Field(default="", max_length=20000)
    media: list[dict[str, Any]] = Field(default_factory=list)
    hashtags: list[str] = Field(default_factory=list)
    mentions: list[str] = Field(default_factory=list)
    link_url: str = Field(default="", max_length=2000)
    scheduled_at: str | None = None
    timezone: str = Field(default="UTC", max_length=64)
    adapt_per_platform: bool = True


class NotificationPreferencesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled_categories: list[str] | None = None
    min_priority: Literal["low", "normal", "high", "urgent"] | None = None
    desktop_notifications: bool | None = None
    sound_enabled: bool | None = None
    quiet_hours_start: str | None = Field(default=None, max_length=10)
    quiet_hours_end: str | None = Field(default=None, max_length=10)
    frequency: Literal["realtime", "hourly_digest", "daily_digest"] | None = None


class ReportGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period_type: Literal["daily", "weekly", "monthly"] = "weekly"
    date_from: str | None = None
    date_to: str | None = None


class AutomationPolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: SocialPlatform
    account_id: str = Field(default="*", max_length=100)
    enabled: bool = False
    permitted_categories: list[str] = Field(default_factory=list)
    require_owner_review: bool = True
    max_replies_per_hour: int = Field(default=5, ge=1, le=50)


class OwnerProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    professional_bio: str = Field(default="", max_length=2000)
    expertise_topics: list[str] = Field(default_factory=list)
    default_tone: ResponseStyle = "professional"
    platform_tones: dict[str, str] = Field(default_factory=dict)
    signature_notes: str = Field(default="", max_length=500)


class AssistantCommandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str = Field(min_length=1, max_length=1000)


class WhatsAppQrRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["chat", "web_companion"] = "chat"
    phone_e164: str = Field(default="", max_length=32)
    prefill_text: str = Field(default="", max_length=500)


class AiAutoPostRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=2, max_length=6000)
    tone: ResponseStyle = "professional"
    account_ids: list[str] = Field(min_length=1, max_length=20)
    scheduled_at: str | None = None
    timezone: str = Field(default="UTC", max_length=64)
    source_note_id: str | None = None
    media: list[dict[str, Any]] = Field(default_factory=list)
    link_url: str = Field(default="", max_length=2000)
    adapt_per_platform: bool = True


class ForwardWebsiteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company_id: str = Field(default="", max_length=80)
    website_url: str = Field(default="", max_length=500)
    brand_name: str = Field(default="", max_length=120)
    title: str = Field(default="", max_length=200)
    content: str = Field(default="", max_length=10000)
    media: list[dict[str, Any]] = Field(default_factory=list)
    hashtags: list[str] = Field(default_factory=list)
    webhook_url: str = Field(default="", max_length=500)
