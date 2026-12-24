from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr

KnowledgeKind = Literal[
    "paper", "article", "social_discussion", "reddit_post", "telegram_message",
    "linkedin_discussion", "link", "document", "note", "media", "idea",
    "explanation", "opportunity", "decision", "lesson", "email", "other",
]
ProjectStage = Literal["idea", "planning", "in_progress", "on_hold", "completed"]
PriorityLevel = Literal["low", "normal", "high"]
MilestoneStatus = Literal["open", "done"]
SourceKind = Literal["rss", "arxiv"]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class KnowledgeItemCreate(_StrictModel):
    title: str = Field(min_length=1, max_length=300)
    kind: KnowledgeKind = "note"
    content: str = Field(default="", max_length=100000)
    summary: str = Field(default="", max_length=5000)
    url: str = Field(default="", max_length=2000)
    origin: str = Field(default="manual", max_length=80)
    origin_ref: str = Field(default="", max_length=200)
    topic: str = Field(default="", max_length=120)
    project_id: str | None = None
    user_notes: str = Field(default="", max_length=20000)
    source_date: str | None = None
    tags: list[str] = Field(default_factory=list, max_length=20)
    retention_days: int | None = Field(default=None, ge=1, le=36500)
    on_duplicate: Literal["reject", "merge"] = "reject"
    suggest_projects: bool = True


class KnowledgeItemUpdate(_StrictModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    kind: KnowledgeKind | None = None
    content: str | None = Field(default=None, max_length=100000)
    summary: str | None = Field(default=None, max_length=5000)
    topic: str | None = Field(default=None, max_length=120)
    project_id: str | None = None
    user_notes: str | None = Field(default=None, max_length=20000)
    tags: list[str] | None = Field(default=None, max_length=20)
    retention_days: int | None = Field(default=None, ge=1, le=36500)


class CollectionCreate(_StrictModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=1000)


class CollectionMembershipRequest(_StrictModel):
    item_id: str
    member: bool = True


class ProjectCreateExtended(_StrictModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=10000)
    goals: list[str] = Field(default_factory=list, max_length=25)
    priority: PriorityLevel = "normal"
    deadline_at: str | None = None
    stage: ProjectStage = "planning"


class ProjectUpdateExtended(_StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=10000)
    goals: list[str] | None = Field(default=None, max_length=25)
    priority: PriorityLevel | None = None
    deadline_at: str | None = None
    stage: ProjectStage | None = None
    status: Literal["active", "archived"] | None = None


class MilestoneCreate(_StrictModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=5000)
    due_at: str | None = None


class MilestoneUpdate(_StrictModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    due_at: str | None = None
    status: MilestoneStatus | None = None


class TaskMilestoneRequest(_StrictModel):
    milestone_id: str | None = None


class ProjectDecisionCreate(_StrictModel):
    title: str = Field(min_length=1, max_length=200)
    rationale: str = Field(default="", max_length=10000)


class LinkDecisionRequest(_StrictModel):
    accept: bool


class PlanDayRequest(_StrictModel):
    date: str | None = None
    block_minutes: int | None = Field(default=None, ge=15, le=240)


class AllocateTimeRequest(_StrictModel):
    project_id: str
    hours: float = Field(default=3.0, gt=0.25, le=40.0)
    days: int = Field(default=5, ge=1, le=30)
    label: str | None = Field(default=None, max_length=80)


class CalendarConnectRequest(_StrictModel):
    access_token: SecretStr


class CalendarConflictQuery(_StrictModel):
    starts_at: str
    ends_at: str
    exclude_event_id: str | None = None


class RoutineUpdateRequest(_StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    enabled: bool | None = None
    time_of_day: str | None = Field(default=None, max_length=5)
    weekday: int | None = Field(default=None, ge=0, le=6)
    interval_minutes: int | None = Field(default=None, ge=5, le=10080)
    timezone: str | None = Field(default=None, max_length=64)
    cron_expr: str | None = Field(default=None, max_length=64)
    misfire_grace_seconds: int | None = Field(default=None, ge=0, le=86400)
    misfire_policy: Literal["skip", "run_once"] | None = None


class ResearchSourceCreate(_StrictModel):
    kind: SourceKind
    label: str = Field(min_length=1, max_length=120)
    target: str = Field(min_length=1, max_length=500)
    topic: str = Field(default="", max_length=120)
    enabled: bool = True


class ResearchSourceUpdate(_StrictModel):
    enabled: bool | None = None
    label: str | None = Field(default=None, min_length=1, max_length=120)
    topic: str | None = Field(default=None, max_length=120)


class AnalyzeTrendsRequest(_StrictModel):
    window_days: int = Field(default=30, ge=1, le=365)


class CompareDirectionsRequest(_StrictModel):
    project_id: str | None = None
    topic: str = Field(default="", max_length=300)
    limit: int = Field(default=3, ge=1, le=5)


class DesktopNotificationRequest(_StrictModel):
    app_name: str = Field(default="Windows", min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=1000)
    propose_reminder: bool = True
    reminder_at: str | None = None


class InspectUrlRequest(_StrictModel):
    url: str = Field(min_length=4, max_length=2000)
    save_to_knowledge: bool = True
    propose_followup: bool = True
    topic: str = Field(default="", max_length=120)
    project_id: str | None = None


class OpenUrlRequest(_StrictModel):
    url: str = Field(min_length=4, max_length=2000)


class AgentCommandRequest(_StrictModel):
    message: str = Field(min_length=1, max_length=4000)
    conversation_id: str = Field(default="assistant-default", max_length=120)
    active_section: str = Field(default="", max_length=60)
    page_context: dict[str, Any] | None = None
    camera_frame_base64: str = Field(default="", max_length=2_500_000)
    camera_mime_type: str = Field(default="image/jpeg", max_length=40)


class AIAssistWriteRequest(_StrictModel):
    section: str = Field(min_length=1, max_length=60)
    target_form: str = Field(min_length=1, max_length=80)
    instruction: str = Field(default="", max_length=2000)
    current_fields: dict[str, Any] = Field(default_factory=dict)


class AIWritingFlowRequest(_StrictModel):
    action: Literal["humanize", "continue", "ideas", "expand", "clarify"] = "humanize"
    text: str = Field(min_length=1, max_length=20000)
    title: str = Field(default="", max_length=300)
    context: str = Field(default="", max_length=500)
    tone: Literal["natural", "warm", "academic", "conversational", "professional", "concise"] = "natural"
    custom_prompt: str = Field(default="", max_length=600)


class VoiceCommandRequest(_StrictModel):
    transcript: str = Field(min_length=0, max_length=4000)
    speak_reply: bool = False
    generate_audio: bool = True
    server_playback: bool = False
    wait_for_speech: bool = False
    speaker_name: str = Field(default="", max_length=200)
    voice_name: str = Field(default="", max_length=200)
    mic_device: str = Field(default="", max_length=200)
    audio_duration: float = Field(default=0.0, ge=0.0, le=60.0)
    input_mode: str = Field(default="voice", max_length=40)
    session_id: str = Field(default="default", max_length=80)
    conversation_id: str = Field(default="voice-default", max_length=120)
    defer_ui_speech: bool = False
    interrupted_reply: str = Field(default="", max_length=1200)
    camera_frame_base64: str = Field(default="", max_length=2_500_000)
    camera_mime_type: str = Field(default="image/jpeg", max_length=40)


class CameraAnalyzeRequest(_StrictModel):
    image_base64: str = Field(min_length=32, max_length=2_500_000)
    prompt: str = Field(default="What do you see?", min_length=1, max_length=1000)
    mime_type: str = Field(default="image/jpeg", max_length=40)
    conversation_id: str = Field(default="voice-default", max_length=120)
    generate_audio: bool = True
    voice_name: str = Field(default="", max_length=200)
    speaker_name: str = Field(default="", max_length=200)


class SynthesizeAudioRequest(_StrictModel):
    text: str = Field(min_length=1, max_length=1200)
    rate: int = Field(default=185, ge=80, le=320)
    voice_name: str = Field(default="", max_length=200)


class VoicePlaybackEventRequest(_StrictModel):
    log_id: str = Field(default="", max_length=80)
    playback_status: Literal["started", "ended", "interrupted", "error"]
    playback_engine: str = Field(default="browser_audio_wav", max_length=80)
    speaker_device: str = Field(default="", max_length=200)
    error: str = Field(default="", max_length=400)


class DesktopActionRequest(_StrictModel):
    action: Literal["open_app", "focus", "minimize", "maximize", "restore", "open_folder", "close_app", "close_now", "close_all"]
    target: str = Field(min_length=1, max_length=300)
    url: str | None = Field(default=None, max_length=2000)


class ScreenshotRequest(_StrictModel):
    window_target: str | None = Field(default=None, max_length=200)


class ChromeSearchRequest(_StrictModel):
    query: str = Field(min_length=1, max_length=500)


class ChromeTabTargetRequest(_StrictModel):
    target: str = Field(min_length=1, max_length=300)


class ChromeNavigateRequest(_StrictModel):
    direction: Literal["back", "forward"]


class DesktopTypeTextRequest(_StrictModel):
    text: str = Field(min_length=1, max_length=1500)
    window_target: str | None = Field(default=None, max_length=200)


class BluetoothActionRequest(_StrictModel):
    action: Literal[
        "open_settings",
        "turn_on",
        "turn_off",
        "scan",
        "pair",
        "connect",
        "disconnect",
        "unpair",
    ]
    device: str = Field(default="", max_length=200)
    pin: str | None = Field(default=None, max_length=32)


class SpeakRequest(_StrictModel):
    text: str = Field(min_length=1, max_length=1200)
    rate: int = Field(default=185, ge=80, le=320)
    wait: bool = False
    speaker_name: str = Field(default="", max_length=200)
    voice_name: str = Field(default="", max_length=200)


class RecordAudioRequest(_StrictModel):
    duration_seconds: float = Field(default=4.0, ge=1.0, le=12.0)
    execute_command: bool = False
    stop_on_silence: bool = True
    speak_reply: bool = False


class VoiceDeviceSelectRequest(_StrictModel):
    mic_name: str | None = Field(default=None, max_length=200)
    speaker_name: str | None = Field(default=None, max_length=200)
    voice_name: str | None = Field(default=None, max_length=200)
    camera_name: str | None = Field(default=None, max_length=200)


class VoiceTestRequest(_StrictModel):
    speaker_name: str = Field(default="", max_length=200)
    duration_seconds: float = Field(default=2.0, ge=1.0, le=4.0)
    play_on_server: bool = False


class VoiceTranscribeRequest(_StrictModel):
    audio_base64: str = Field(min_length=16, max_length=20_000_000)
    execute_command: bool = False
    speak_reply: bool = False
    speaker_name: str = Field(default="", max_length=200)
    session_id: str = Field(default="default", max_length=80)
    defer_ui_speech: bool = False
    ephemeral: bool = True


class VoiceAcceptanceRecordRequest(_StrictModel):
    step_key: str = Field(min_length=1, max_length=80)
    status: Literal["pending", "passed", "failed", "blocked"]
    transcript: str = Field(default="", max_length=2000)
    tool: str = Field(default="", max_length=120)
    verified: bool = False
    spoken_response: str = Field(default="", max_length=1200)
    notes: str = Field(default="", max_length=2000)
    evidence_url: str = Field(default="", max_length=500)


class CameraStateRequest(_StrictModel):
    active: bool
    camera_name: str = Field(default="", max_length=200)


class CameraSnapshotRequest(_StrictModel):
    image_base64: str = Field(min_length=16, max_length=14_000_000)
    camera_name: str = Field(default="", max_length=200)
    save_permanently: bool = False
    conversation_id: str = Field(default="", max_length=120)
    title: str = Field(default="", max_length=200)


class CameraRpcResultRequest(_StrictModel):
    request_id: str = Field(min_length=4, max_length=120)
    action: Literal["open", "close", "snapshot", "frame"]
    ok: bool = False
    verified: bool = False
    camera_active: bool = False
    device_label: str = Field(default="", max_length=200)
    video_width: int = Field(default=0, ge=0, le=10000)
    video_height: int = Field(default=0, ge=0, le=10000)
    active_tracks: int = Field(default=0, ge=0, le=16)
    image_base64: str = Field(default="", max_length=14_000_000)
    mime_type: str = Field(default="image/jpeg", max_length=40)
    save_permanently: bool = False
    conversation_id: str = Field(default="", max_length=120)
    message: str = Field(default="", max_length=500)
    error: str = Field(default="", max_length=500)


class NotificationToggleRequest(_StrictModel):
    enabled: bool


class NotificationRuleRequest(_StrictModel):
    app_pattern: str = Field(min_length=1, max_length=120)
    default_category: str = Field(default="", max_length=60)
    priority_override: str = Field(default="", max_length=20)
    muted: bool = False
    auto_archive: bool = False


class SettingsUpdateRequest(_StrictModel):
    values: dict[str, str]


class BackupCreateRequest(_StrictModel):
    label: str = Field(default="", max_length=24)


class RestoreRequest(_StrictModel):
    backup_name: str = Field(min_length=1, max_length=160)


class SocialReplyProposalRequest(_StrictModel):
    response_id: str
    summary: str = Field(min_length=1, max_length=300)


class ApprovalEditRequest(_StrictModel):
    summary: str | None = Field(default=None, min_length=1, max_length=300)
    payload: dict[str, Any] | None = None


class ApprovalConfirmRequest(_StrictModel):
    expected_content_hash: str | None = Field(default=None, max_length=128)


class MediaSaveRequest(_StrictModel):
    title: str | None = Field(default=None, max_length=200)


class MediaRenameRequest(_StrictModel):
    title: str = Field(min_length=1, max_length=200)


class MediaClearTempRequest(_StrictModel):
    expired_only: bool = False
    categories: list[Literal["temporary_capture", "temporary_voice"]] | None = None


class ConversationCreateRequest(_StrictModel):
    conversation_id: str | None = Field(default=None, max_length=120)
    title: str = Field(default="New Voice Conversation", min_length=1, max_length=160)
    channel: str = Field(default="voice", max_length=40)


class ConversationRenameRequest(_StrictModel):
    title: str = Field(min_length=1, max_length=160)


class MemoryCreateRequest(_StrictModel):
    content: str = Field(min_length=1, max_length=2000)
    topic: str = Field(default="general", min_length=1, max_length=100)
    category: str = Field(default="preference", max_length=60)
    origin_type: Literal["confirmed_user_fact", "ai_inference", "project_decision", "workflow_rule"] = "confirmed_user_fact"
    source_conversation_id: str = Field(default="", max_length=120)
    source_excerpt: str = Field(default="", max_length=400)


class MemoryUpdateRequest(_StrictModel):
    content: str | None = Field(default=None, min_length=1, max_length=2000)
    topic: str | None = Field(default=None, min_length=1, max_length=100)
    origin_type: Literal["confirmed_user_fact", "ai_inference", "project_decision", "workflow_rule"] | None = None


class MemoryForgetTopicRequest(_StrictModel):
    topic: str = Field(min_length=1, max_length=100)


class StorageCleanupRequest(_StrictModel):
    category: Literal["expired_temp", "temp_captures", "temp_voice", "conversations", "memories"]
    confirm: bool = False


class AlarmTestRequest(_StrictModel):
    sound: Literal["chime", "bell", "digital", "gentle", "silent"] | None = None
    phase: Literal["begin", "ending_soon", "due"] = "begin"


class AlarmSnoozeRequest(_StrictModel):
    title: str = Field(min_length=1, max_length=200)
    minutes: int = Field(default=5, ge=1, le=120)
    item_type: str = Field(default="", max_length=40)
    item_id: str = Field(default="", max_length=120)
