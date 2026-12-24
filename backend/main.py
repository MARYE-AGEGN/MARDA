import os

from fastapi import FastAPI
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from backend.api.routes.chat import router as chat_router
from backend.api.routes.calendar_events import router as calendar_events_router
from backend.api.routes.events import router as events_router
from backend.api.routes.gmail import router as gmail_router
from backend.api.routes.health import router as health_router
from backend.api.routes.notes import router as notes_router
from backend.api.routes.notch import router as notch_router
from backend.api.routes.personal import router as personal_router
from backend.api.routes.company_desk import router as company_desk_router
from backend.api.routes.reminders import router as reminders_router
from backend.api.routes.security_guard import router as security_guard_router
from backend.api.routes.video_studio import router as video_studio_router
from backend.api.routes.session import router as session_router
from backend.api.routes.social_hub import router as social_hub_router
from backend.api.routes.workspace_tasks import router as workspace_tasks_router
from backend.api.routes.workspace_projects import (
    categories_router as workspace_task_categories_router,
    projects_router as workspace_projects_router,
)
from backend.application.chat import LOCAL_OWNER_ID, ChatService, create_provider
from backend.application.calendar_events import CalendarEventsService
from backend.application.events import EventBroker
from backend.application.gmail import GmailService
from backend.application.notes import KnowledgeNotesService
from backend.application.reminder_scheduler import ReminderScheduler
from backend.application.reminders import ReminderService
from backend.application.social_hub import SocialHubService
from backend.application.social_scheduler import SocialScheduler
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.core.config import Settings
from backend.core.lifecycle import create_lifespan
from backend.database.connection import Database, DatabaseService
from backend.middleware.security_headers import LocalSecurityMiddleware
from backend.providers.base import AIProvider
from backend.providers.gemini import GeminiProvider
from backend.providers.ollama import DEFAULT_OLLAMA_URL, OllamaProvider
from backend.providers.router import RoutedAIProvider
from backend.security.credential_store import CredentialStore, WindowsCredentialStore
from backend.security.sessions import SessionManager
from backend.services.personal.agent import PersonalAgentService
from backend.services.personal.ai_usage import AIUsageLedger
from backend.services.personal.calendar_sync import CalendarSyncService
from backend.services.personal.command_notch import CommandNotchService
from backend.services.personal.company_desk import CompanyDeskService
from backend.services.personal.context_optimizer import ContextOptimizer
from backend.services.personal.desktop_control import DesktopAndVoiceService
from backend.services.personal.gemini_agent import GeminiAgentOrchestrator
from backend.services.personal.knowledge import KnowledgeLibraryService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.permissions import PermissionBroker
from backend.services.personal.planner import PlannerService
from backend.services.personal.projects import ProjectService
from backend.services.personal.research_trends import ResearchAndTrendsService
from backend.services.personal.routines import RoutineService
from backend.services.personal.schedule_alarms import ScheduleAlarmService
from backend.services.personal.scheduler import UnifiedScheduler
from backend.services.personal.security_guard import SecurityGuardService
from backend.services.personal.video_studio import VideoStudioService
from backend.services.personal.settings_store import SettingsStore
from backend.services.personal.storage_manager import StorageManager
from backend.services.personal.voice_media import VoiceMediaService
from backend.services.personal.windows_desktop import WindowsDesktopService
from backend.services.personal.windows_notifications import WindowsNotificationListenerService


def create_app(
    settings: Settings,
    *,
    bootstrap_token: str,
    database: DatabaseService | None = None,
    provider: AIProvider | None = None,
    credential_store: CredentialStore | None = None,
) -> FastAPI:
    database_instance = database or Database(settings)
    event_broker = EventBroker()
    cred_store = credential_store or WindowsCredentialStore(settings.data_dir)
    app = FastAPI(
        title="MARDA",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=create_lifespan(settings, database_instance),
    )
    app.state.settings = settings
    app.state.database = database_instance
    app.state.event_broker = event_broker
    app.state.credential_store = cred_store
    app.state.reminder_service = ReminderService(database_instance)
    app.state.reminder_scheduler = ReminderScheduler(
        app.state.reminder_service,
        event_broker,
        LOCAL_OWNER_ID,
    )
    app.state.notes_service = KnowledgeNotesService(database_instance)
    app.state.workspace_tasks_service = WorkspaceTasksService(database_instance)
    app.state.calendar_events_service = CalendarEventsService(database_instance)
    app.state.gmail_service = GmailService(
        database_instance,
        settings.port,
        credential_store=cred_store,
    )
    app.state.social_hub_service = SocialHubService(
        database_instance,
        credential_store=cred_store,
        event_broker=event_broker,
        reminder_service=app.state.reminder_service,
        gmail_service=app.state.gmail_service,
        data_dir=settings.data_dir,
        port=settings.port,
    )
    app.state.social_scheduler = SocialScheduler(
        app.state.social_hub_service,
        event_broker,
        LOCAL_OWNER_ID,
    )
    app.state.settings_store = SettingsStore(database_instance)
    app.state.knowledge_library = KnowledgeLibraryService(database_instance)
    app.state.ai_usage_ledger = AIUsageLedger(database_instance)
    app.state.context_optimizer = ContextOptimizer(
        database_instance,
        app.state.knowledge_library,
    )
    app.state.ollama_provider = OllamaProvider(
        model=os.getenv("OLLAMA_MODEL", "") or (settings.ai_model if settings.ai_provider == "ollama" else ""),
        base_url=os.getenv("OLLAMA_BASE_URL", DEFAULT_OLLAMA_URL),
    )
    app.state.notification_service = NotificationService(database_instance, event_broker)
    app.state.permission_broker = PermissionBroker(database_instance)
    app.state.project_service = ProjectService(
        database_instance,
        app.state.workspace_tasks_service,
        app.state.knowledge_library,
    )
    app.state.calendar_sync_service = CalendarSyncService(
        database_instance,
        app.state.calendar_events_service,
        cred_store,
    )
    app.state.planner_service = PlannerService(
        app.state.workspace_tasks_service,
        app.state.calendar_events_service,
        app.state.reminder_service,
        app.state.project_service,
        app.state.calendar_sync_service,
        app.state.permission_broker,
        app.state.settings_store,
    )
    app.state.research_service = ResearchAndTrendsService(
        database_instance,
        app.state.knowledge_library,
        app.state.project_service,
        app.state.notification_service,
    )
    app.state.routine_service = RoutineService(
        database_instance,
        app.state.settings_store,
        app.state.notification_service,
        app.state.workspace_tasks_service,
        app.state.calendar_events_service,
        app.state.project_service,
        app.state.knowledge_library,
        app.state.planner_service,
        app.state.research_service,
        social_hub=app.state.social_hub_service,
    )
    app.state.desktop_service = DesktopAndVoiceService(
        settings,
        database_instance,
        app.state.knowledge_library,
        app.state.project_service,
        app.state.notification_service,
        app.state.permission_broker,
    )
    app.state.windows_desktop = WindowsDesktopService(
        settings,
        app.state.permission_broker,
        enforce_interactive_session=not bool(os.getenv("PYTEST_CURRENT_TEST")),
    )
    app.state.windows_notifications = WindowsNotificationListenerService(
        database_instance,
        app.state.notification_service,
    )
    app.state.voice_media = VoiceMediaService(
        settings,
        app.state.windows_desktop,
    )
    app.state.voice_media.attach_event_broker(event_broker)
    app.state.schedule_alarm_service = ScheduleAlarmService(
        database_instance,
        app.state.notification_service,
        app.state.settings_store,
        event_broker,
        reminders=app.state.reminder_service,
        voice_media=app.state.voice_media,
    )
    app.state.storage_manager = StorageManager(
        database_instance,
        app.state.settings_store,
        settings,
    )
    app.state.command_notch_service = CommandNotchService(
        settings,
        database_instance,
        app.state.settings_store,
        credential_store=cred_store,
    )
    app.state.security_guard = SecurityGuardService(
        settings,
        database_instance,
        app.state.notification_service,
        event_broker=event_broker,
        windows_desktop=app.state.windows_desktop,
        schedule_alarms=app.state.schedule_alarm_service,
    )
    app.state.command_notch_service.attach_security_guard(app.state.security_guard)
    resolved_provider = provider or create_provider(settings.ai_provider, settings.ai_model)
    gemini_provider: GeminiProvider | None = None
    if isinstance(resolved_provider, GeminiProvider):
        gemini_provider = resolved_provider
    elif isinstance(resolved_provider, RoutedAIProvider):
        for candidate in (
            getattr(resolved_provider, "_primary", None),
            getattr(resolved_provider, "_fast", None),
        ):
            if isinstance(candidate, GeminiProvider):
                gemini_provider = candidate
                break

    app.state.company_desk_service = CompanyDeskService(
        database_instance,
        social_hub=app.state.social_hub_service,
        notifications=app.state.notification_service,
        event_broker=event_broker,
        settings=settings,
    )
    app.state.company_desk_service.attach_security_guard(app.state.security_guard)
    app.state.video_studio_service = VideoStudioService(
        settings,
        database_instance,
        gemini_provider=gemini_provider,
        company_desk=app.state.company_desk_service,
        social_hub=app.state.social_hub_service,
    )
    app.state.gemini_agent = (
        GeminiAgentOrchestrator(
            database=database_instance,
            usage_ledger=app.state.ai_usage_ledger,
            windows_desktop=app.state.windows_desktop,
            voice_media=app.state.voice_media,
            desktop_service=app.state.desktop_service,
            broker=app.state.permission_broker,
            planner=app.state.planner_service,
            tasks=app.state.workspace_tasks_service,
            reminders=app.state.reminder_service,
            events=app.state.calendar_events_service,
            knowledge=app.state.knowledge_library,
            notifications=app.state.notification_service,
            settings=app.state.settings_store,
            provider=gemini_provider,
            event_broker=event_broker,
            storage_manager=app.state.storage_manager,
            projects=app.state.project_service,
            routines=app.state.routine_service,
            research=app.state.research_service,
            social_hub=app.state.social_hub_service,
            gmail_service=app.state.gmail_service,
            command_notch=app.state.command_notch_service,
            company_desk=app.state.company_desk_service,
            security_guard=app.state.security_guard,
            video_studio=app.state.video_studio_service,
        )
        if gemini_provider is not None
        else None
    )
    app.state.personal_agent = PersonalAgentService(
        knowledge=app.state.knowledge_library,
        projects=app.state.project_service,
        tasks=app.state.workspace_tasks_service,
        events=app.state.calendar_events_service,
        planner=app.state.planner_service,
        routines=app.state.routine_service,
        research=app.state.research_service,
        notifications=app.state.notification_service,
        broker=app.state.permission_broker,
        desktop=app.state.desktop_service,
        settings=app.state.settings_store,
        social_hub=app.state.social_hub_service,
        windows_desktop=app.state.windows_desktop,
        voice_media=app.state.voice_media,
        database=database_instance,
        gemini_agent=app.state.gemini_agent,
    )
    app.state.unified_scheduler = UnifiedScheduler(
        database_instance,
        event_broker,
        LOCAL_OWNER_ID,
        reminders=app.state.reminder_service,
        notifications=app.state.notification_service,
        routines=app.state.routine_service,
        permissions=app.state.permission_broker,
        social_hub=app.state.social_hub_service,
        windows_notifications=app.state.windows_notifications,
        storage_manager=app.state.storage_manager,
        schedule_alarms=app.state.schedule_alarm_service,
        security_guard=app.state.security_guard,
    )
    app.state.chat_service = ChatService(
        database_instance,
        event_broker,
        resolved_provider,
        social_hub=app.state.social_hub_service,
        personal_agent=app.state.personal_agent,
        context_optimizer=app.state.context_optimizer,
        usage_ledger=app.state.ai_usage_ledger,
    )
    app.state.session_manager = SessionManager(
        bootstrap_token,
        settings.session_ttl_seconds,
    )
    app.add_middleware(LocalSecurityMiddleware, settings=settings)
    app.include_router(health_router)
    app.include_router(notes_router)
    app.include_router(workspace_tasks_router)
    app.include_router(workspace_projects_router)
    app.include_router(workspace_task_categories_router)
    app.include_router(calendar_events_router)
    app.include_router(reminders_router)
    app.include_router(session_router)
    app.include_router(gmail_router)
    app.include_router(social_hub_router)
    app.include_router(company_desk_router)
    app.include_router(notch_router)
    app.include_router(security_guard_router)
    app.include_router(video_studio_router)
    app.include_router(personal_router)
    app.include_router(events_router)
    app.include_router(chat_router)

    frontend_root = settings.project_root / "frontend"
    assets_root = frontend_root / "assets"
    app.mount("/assets", StaticFiles(directory=assets_root), name="assets")

    @app.get("/", include_in_schema=False)
    def dashboard() -> FileResponse:
        return FileResponse(
            frontend_root / "index.html",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        ico = assets_root / "marda.ico"
        if ico.is_file():
            return FileResponse(ico, media_type="image/x-icon")
        return Response(status_code=204)

    return app
