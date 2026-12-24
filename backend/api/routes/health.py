from fastapi import APIRouter, Depends, Request

from backend.security.dependencies import require_session


router = APIRouter(prefix="/api/v1")


@router.get("/health")
def health(request: Request) -> dict[str, str]:
    database_ready = request.app.state.database.check()
    return {
        "status": "ready" if database_ready else "degraded",
        "stage": "stage2",
        "database": "ready" if database_ready else "unavailable",
    }


@router.get("/capabilities", dependencies=[Depends(require_session)])
def capabilities(request: Request) -> dict[str, dict[str, str]]:
    s = request.app.state
    provider = s.settings.ai_provider
    provider_active = s.chat_service.provider_name
    if provider == "none":
        chat_status = "not_configured"
        chat_desc = "No AI provider is configured (local planning & retrieval commands work offline)."
    elif provider_active == "gemini":
        chat_status = "available"
        chat_desc = "Google Gemini API is configured alongside local planning & deterministic routing."
    elif provider_active == "ollama":
        chat_status = "available"
        chat_desc = "Local Ollama HTTP provider is configured alongside deterministic routing."
    else:
        chat_status = "unsupported"
        chat_desc = f"The configured {provider} adapter is not available in this build."
    mysql_import_status = (
        "available"
        if s.database.has_legacy_mysql_import()
        else "pending"
    )
    cal_status = s.calendar_sync_service.status("local")
    voice_info = s.desktop_service.voice_status()
    db_ok = s.database.check()
    return {
        "dashboard": {
            "status": "available",
            "description": "Authenticated local dashboard and API.",
        },
        "sqlite": {
            "status": "available" if db_ok else "unavailable",
            "description": "Local SQLite database and versioned schema migrations.",
        },
        "legacy_mysql_import": {
            "status": mysql_import_status,
            "description": (
                "The existing MySQL database is preserved until its records are "
                "verified in SQLite."
            ),
        },
        "chat": {
            "status": chat_status,
            "description": chat_desc,
        },
        "knowledge_notes": {
            "status": "available" if db_ok else "unavailable",
            "description": (
                "Searchable Personal Knowledge Library with collections, tags, full-text & semantic retrieval, and legacy notes."
            ),
        },
        "workspace_tasks": {
            "status": "available" if db_ok else "unavailable",
            "description": (
                "Projects with goals/milestones/decisions and tasks with priorities, dependencies, recurrence, and history."
            ),
        },
        "calendar_events": {
            "status": "available" if db_ok else "unavailable",
            "description": (
                f"Local calendar & planner ready; external Google Calendar sync is {cal_status['status']}."
            ),
        },
        "reminders": {
            "status": "available" if db_ok else "unavailable",
            "description": (
                "Durable one-time and recurring reminders delivered through the unified scheduler & notification center."
            ),
        },
        "voice": {
            "status": voice_info["status"],
            "description": voice_info["message"],
        },
        "automation": {
            "status": "available" if db_ok else "unavailable",
            "description": "Approval-gated Permission Broker, scheduled personal routines, and Chrome/URL inspection.",
        },
        "social_media": {
            "status": (
                "available"
                if any(
                    a["connection_status"] == "connected"
                    for a in s.social_hub_service.list_accounts("local")
                )
                else "partial"
            ),
            "description": (
                "Unified Social Hub with encrypted credential vault, 8 platform adapters, "
                "unified inbox, AI response assistant, content studio, scheduling, analytics, "
                "audience insights, notifications, and reports."
            ),
        },
        "memory": {
            "status": "available" if db_ok else "unavailable",
            "description": "Persistent Personal Knowledge Library, project relevance links, and SQLite backup/restore.",
        },
        "scheduler": {
            "status": "available" if db_ok else "unavailable",
            "description": (
                "Unified background scheduler managing reminders, scheduled social posts, personal routines, and approval expiry."
            ),
        },
    }
