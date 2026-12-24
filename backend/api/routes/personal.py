from __future__ import annotations

import base64
import logging
from datetime import date, datetime
from typing import Any

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse

from backend.services.personal.windows_desktop import DesktopSessionUnavailableError

from backend.api.schemas.personal import (
    AgentCommandRequest,
    AIAssistWriteRequest,
    AIWritingFlowRequest,
    AlarmSnoozeRequest,
    AlarmTestRequest,
    AllocateTimeRequest,
    AnalyzeTrendsRequest,
    BackupCreateRequest,
    BluetoothActionRequest,
    CalendarConnectRequest,
    CalendarConflictQuery,
    CameraAnalyzeRequest,
    CameraRpcResultRequest,
    CameraSnapshotRequest,
    CameraStateRequest,
    ChromeNavigateRequest,
    ChromeSearchRequest,
    ChromeTabTargetRequest,
    CollectionCreate,
    CollectionMembershipRequest,
    CompareDirectionsRequest,
    ConversationCreateRequest,
    ConversationRenameRequest,
    DesktopActionRequest,
    DesktopNotificationRequest,
    DesktopTypeTextRequest,
    InspectUrlRequest,
    KnowledgeItemCreate,
    KnowledgeItemUpdate,
    LinkDecisionRequest,
    MediaClearTempRequest,
    MediaRenameRequest,
    MediaSaveRequest,
    MemoryCreateRequest,
    MemoryForgetTopicRequest,
    MemoryUpdateRequest,
    MilestoneCreate,
    MilestoneUpdate,
    NotificationRuleRequest,
    NotificationToggleRequest,
    OpenUrlRequest,
    PlanDayRequest,
    ProjectCreateExtended,
    ProjectDecisionCreate,
    ProjectUpdateExtended,
    RecordAudioRequest,
    ResearchSourceCreate,
    ResearchSourceUpdate,
    RestoreRequest,
    RoutineUpdateRequest,
    ScreenshotRequest,
    SettingsUpdateRequest,
    SocialReplyProposalRequest,
    SpeakRequest,
    StorageCleanupRequest,
    SynthesizeAudioRequest,
    TaskMilestoneRequest,
    VoiceAcceptanceRecordRequest,
    VoiceCommandRequest,
    VoiceDeviceSelectRequest,
    VoicePlaybackEventRequest,
    VoiceTestRequest,
    VoiceTranscribeRequest,
    ApprovalConfirmRequest,
    ApprovalEditRequest,
)
from backend.application.chat import LOCAL_OWNER_ID
from backend.security.dependencies import require_session
from backend.services.personal.calendar_sync import CalendarProviderError
from backend.services.personal.knowledge import KnowledgeDuplicateError, KnowledgeError
from backend.services.personal.permissions import PermissionError_
from backend.services.personal.projects import ProjectError
from backend.services.personal.research_trends import ResearchError
from backend.services.personal.routines import RoutineError

router = APIRouter(prefix="/api/v1/personal", tags=["personal"], dependencies=[Depends(require_session)])


# ------------------------------------------------------------------ System/Meta
@router.get("/system/status")
def system_status(request: Request) -> dict[str, Any]:
    s = request.app.state
    accounts = s.social_hub_service.list_accounts(LOCAL_OWNER_ID)
    return {
        "owner_id": LOCAL_OWNER_ID,
        "database_ready": s.database.check(),
        "ai_provider": s.chat_service.provider_name,
        "knowledge": s.knowledge_library.stats(LOCAL_OWNER_ID),
        "projects_active": len(s.workspace_tasks_service.list_projects(LOCAL_OWNER_ID)),
        "overdue_tasks": len(s.planner_service.overdue(LOCAL_OWNER_ID)),
        "pending_approvals": len(s.permission_broker.list(LOCAL_OWNER_ID, status="pending")),
        "unread_notifications": s.notification_service.unread_count(LOCAL_OWNER_ID),
        "calendar_sync": s.calendar_sync_service.status(LOCAL_OWNER_ID),
        "social_accounts": {
            "total": len(accounts),
            "connected": sum(1 for a in accounts if a["connection_status"] == "connected"),
            "issues": [
                {"platform": a["platform"], "status": a["connection_status"], "error": a.get("last_error", "")}
                for a in accounts
                if a["connection_status"] != "connected" or a.get("last_error")
            ],
        },
        "research_sources": s.research_service.list_sources(LOCAL_OWNER_ID),
        "scheduler_jobs": s.unified_scheduler.status(),
        "chrome": s.desktop_service.chrome_status(),
        "voice": s.desktop_service.voice_status(),
        "fts5_enabled": s.knowledge_library.has_fts5(),
        "ai_usage": s.ai_usage_ledger.summary(LOCAL_OWNER_ID),
        "backups": s.desktop_service.list_backups()[:5],
    }


@router.get("/system/backups")
def list_backups(request: Request) -> list[dict[str, Any]]:
    return request.app.state.desktop_service.list_backups()


@router.post("/system/backup", status_code=status.HTTP_201_CREATED)
def create_backup(payload: BackupCreateRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.desktop_service.backup_database(label=payload.label)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc


@router.post("/system/restore")
def restore_backup(payload: RestoreRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.desktop_service.restore_database(payload.backup_name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/settings")
def get_settings(request: Request) -> dict[str, str]:
    return request.app.state.settings_store.all(LOCAL_OWNER_ID)


@router.put("/settings")
def update_settings(payload: SettingsUpdateRequest, request: Request) -> dict[str, str]:
    store = request.app.state.settings_store
    try:
        for k, v in payload.values.items():
            store.set(LOCAL_OWNER_ID, k, v)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return store.all(LOCAL_OWNER_ID)


# ----------------------------------------------------------- Knowledge Library
@router.get("/knowledge")
def list_knowledge(
    request: Request,
    query: str = "",
    kind: str | None = None,
    origin: str | None = None,
    tag: str | None = None,
    topic: str | None = None,
    project_id: str | None = None,
    collection_id: str | None = None,
    semantic: bool = True,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict[str, Any]]:
    return request.app.state.knowledge_library.list_items(
        LOCAL_OWNER_ID,
        query=query,
        kind=kind,
        origin=origin,
        tag=tag,
        topic=topic,
        project_id=project_id,
        collection_id=collection_id,
        semantic=semantic,
        limit=limit,
    )


@router.post("/knowledge", status_code=status.HTTP_201_CREATED)
def create_knowledge_item(payload: KnowledgeItemCreate, request: Request) -> dict[str, Any]:
    s = request.app.state
    try:
        item = s.knowledge_library.create_item(
            LOCAL_OWNER_ID,
            title=payload.title,
            kind=payload.kind,
            content=payload.content,
            summary=payload.summary,
            url=payload.url,
            origin=payload.origin,
            origin_ref=payload.origin_ref,
            topic=payload.topic,
            project_id=payload.project_id,
            user_notes=payload.user_notes,
            source_date=payload.source_date,
            tags=payload.tags,
            retention_days=payload.retention_days,
            on_duplicate=payload.on_duplicate,
        )
    except KnowledgeDuplicateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except KnowledgeError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    suggestions = s.project_service.suggest_links_for_item(LOCAL_OWNER_ID, item["id"]) if payload.suggest_projects else []
    return {**item, "project_suggestions": suggestions}


@router.get("/knowledge/tags")
def list_knowledge_tags(request: Request) -> list[dict[str, Any]]:
    return request.app.state.knowledge_library.list_tags(LOCAL_OWNER_ID)


@router.get("/knowledge/collections")
def list_collections(request: Request) -> list[dict[str, Any]]:
    return request.app.state.knowledge_library.list_collections(LOCAL_OWNER_ID)


@router.post("/knowledge/collections", status_code=status.HTTP_201_CREATED)
def create_collection(payload: CollectionCreate, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.knowledge_library.create_collection(
            LOCAL_OWNER_ID, name=payload.name, description=payload.description
        )
    except KnowledgeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.delete("/knowledge/collections/{collection_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_collection(collection_id: str, request: Request) -> Response:
    if not request.app.state.knowledge_library.delete_collection(LOCAL_OWNER_ID, collection_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Collection not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/knowledge/collections/{collection_id}/items")
def set_collection_member(collection_id: str, payload: CollectionMembershipRequest, request: Request) -> dict[str, bool]:
    if not request.app.state.knowledge_library.set_collection_membership(
        LOCAL_OWNER_ID, collection_id, payload.item_id, member=payload.member
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Collection or item not found.")
    return {"ok": True}


@router.get("/knowledge/export")
def export_knowledge(
    request: Request,
    fmt: str = "json",
    kind: str | None = None,
    origin: str | None = None,
    query: str = "",
) -> Response:
    try:
        data, mime, fname = request.app.state.knowledge_library.export_items(
            LOCAL_OWNER_ID, fmt=fmt, kind=kind, origin=origin, query=query
        )
    except KnowledgeError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return Response(content=data, media_type=mime, headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@router.post("/knowledge/purge-expired")
def purge_expired_knowledge(request: Request) -> dict[str, int]:
    days = request.app.state.settings_store.retention_days(LOCAL_OWNER_ID)
    return {"purged": request.app.state.knowledge_library.purge_expired(LOCAL_OWNER_ID, default_retention_days=days)}


@router.post("/knowledge/import-notes")
def import_legacy_notes(request: Request) -> dict[str, int]:
    return {"imported": request.app.state.knowledge_library.import_legacy_notes(LOCAL_OWNER_ID)}


@router.get("/knowledge/{item_id}")
def get_knowledge_item(item_id: str, request: Request) -> dict[str, Any]:
    item = request.app.state.knowledge_library.get_item(LOCAL_OWNER_ID, item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge item not found.")
    return item


@router.patch("/knowledge/{item_id}")
def update_knowledge_item(item_id: str, payload: KnowledgeItemUpdate, request: Request) -> dict[str, Any]:
    fields = payload.model_dump(exclude_unset=True)
    try:
        item = request.app.state.knowledge_library.update_item(
            LOCAL_OWNER_ID,
            item_id,
            title=fields.get("title"),
            kind=fields.get("kind"),
            content=fields.get("content"),
            summary=fields.get("summary"),
            topic=fields.get("topic"),
            project_id=fields.get("project_id"),
            project_id_supplied="project_id" in fields,
            user_notes=fields.get("user_notes"),
            tags=fields.get("tags"),
            retention_days=fields.get("retention_days"),
            retention_supplied="retention_days" in fields,
        )
    except KnowledgeError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge item not found.")
    return item


@router.delete("/knowledge/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_knowledge_item(item_id: str, request: Request) -> Response:
    if not request.app.state.knowledge_library.delete_item(LOCAL_OWNER_ID, item_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge item not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/knowledge/{item_id}/similar")
def similar_knowledge(item_id: str, request: Request) -> list[dict[str, Any]]:
    return request.app.state.knowledge_library.find_similar(LOCAL_OWNER_ID, item_id)


@router.post("/knowledge/{item_id}/suggest-projects")
def suggest_projects_for_item(item_id: str, request: Request) -> list[dict[str, Any]]:
    return request.app.state.project_service.suggest_links_for_item(LOCAL_OWNER_ID, item_id)


# -------------------------------------------------------------------- Projects
@router.get("/projects")
def list_projects_extended(request: Request, include_archived: bool = False) -> list[dict[str, Any]]:
    return request.app.state.project_service.list_projects(LOCAL_OWNER_ID, include_archived=include_archived)


@router.post("/projects", status_code=status.HTTP_201_CREATED)
def create_project_extended(payload: ProjectCreateExtended, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.project_service.create_project(
            LOCAL_OWNER_ID,
            name=payload.name,
            description=payload.description,
            goals=payload.goals,
            priority=payload.priority,
            deadline_at=payload.deadline_at,
            stage=payload.stage,
        )
    except ProjectError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.get("/projects/suggestions")
def list_project_suggestions(request: Request) -> list[dict[str, Any]]:
    return request.app.state.project_service.list_suggested_links(LOCAL_OWNER_ID)


@router.post("/projects/suggestions/{link_id}/decide")
def decide_project_suggestion(link_id: str, payload: LinkDecisionRequest, request: Request) -> dict[str, Any]:
    res = request.app.state.project_service.decide_link(LOCAL_OWNER_ID, link_id, accept=payload.accept)
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Suggestion not found.")
    return res


@router.get("/projects/{project_id}")
def get_project_detail(project_id: str, request: Request) -> dict[str, Any]:
    project = request.app.state.project_service.get_project(LOCAL_OWNER_ID, project_id)
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found.")
    return project


@router.patch("/projects/{project_id}")
def update_project_extended(project_id: str, payload: ProjectUpdateExtended, request: Request) -> dict[str, Any]:
    fields = payload.model_dump(exclude_unset=True)
    try:
        res = request.app.state.project_service.update_project(
            LOCAL_OWNER_ID,
            project_id,
            name=fields.get("name"),
            description=fields.get("description"),
            goals=fields.get("goals"),
            priority=fields.get("priority"),
            deadline_at=fields.get("deadline_at"),
            deadline_supplied="deadline_at" in fields,
            stage=fields.get("stage"),
            status=fields.get("status"),
        )
    except ProjectError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found.")
    return res


@router.post("/projects/{project_id}/milestones", status_code=status.HTTP_201_CREATED)
def add_project_milestone(project_id: str, payload: MilestoneCreate, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.project_service.add_milestone(
            LOCAL_OWNER_ID, project_id, title=payload.title, description=payload.description, due_at=payload.due_at
        )
    except ProjectError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.patch("/milestones/{milestone_id}")
def update_milestone(milestone_id: str, payload: MilestoneUpdate, request: Request) -> dict[str, Any]:
    fields = payload.model_dump(exclude_unset=True)
    try:
        res = request.app.state.project_service.update_milestone(
            LOCAL_OWNER_ID,
            milestone_id,
            title=fields.get("title"),
            description=fields.get("description"),
            due_at=fields.get("due_at"),
            due_supplied="due_at" in fields,
            status=fields.get("status"),
        )
    except ProjectError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Milestone not found.")
    return res


@router.delete("/milestones/{milestone_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_milestone(milestone_id: str, request: Request) -> Response:
    if not request.app.state.project_service.delete_milestone(LOCAL_OWNER_ID, milestone_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Milestone not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/tasks/{task_id}/milestone")
def assign_task_milestone(task_id: str, payload: TaskMilestoneRequest, request: Request) -> dict[str, bool]:
    try:
        if not request.app.state.project_service.assign_task_to_milestone(LOCAL_OWNER_ID, task_id, payload.milestone_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")
    except ProjectError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/projects/{project_id}/decisions", status_code=status.HTTP_201_CREATED)
def add_project_decision(project_id: str, payload: ProjectDecisionCreate, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.project_service.add_decision(
            LOCAL_OWNER_ID, project_id, title=payload.title, rationale=payload.rationale
        )
    except ProjectError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


# --------------------------------------------------------- Planner & Calendar
@router.get("/planner/daily")
def get_daily_planner(request: Request, date_str: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    day = date.fromisoformat(date_str) if date_str else None
    return request.app.state.planner_service.daily_planner(LOCAL_OWNER_ID, day)


@router.get("/planner/weekly")
def get_weekly_planner(request: Request, week_start: str | None = None) -> dict[str, Any]:
    day = date.fromisoformat(week_start) if week_start else None
    return request.app.state.planner_service.weekly_planner(LOCAL_OWNER_ID, day)


@router.get("/planner/monthly")
def get_monthly_planner(request: Request, year: int, month: int = Query(ge=1, le=12)) -> dict[str, Any]:
    return request.app.state.planner_service.month_calendar(LOCAL_OWNER_ID, year, month)


@router.get("/planner/overdue")
def get_overdue_tasks(request: Request, this_week: bool = False) -> list[dict[str, Any]]:
    return request.app.state.planner_service.overdue(LOCAL_OWNER_ID, this_week_only=this_week)


@router.post("/planner/plan-day")
def propose_day_plan(payload: PlanDayRequest, request: Request) -> dict[str, Any]:
    day = date.fromisoformat(payload.date) if payload.date else None
    return request.app.state.planner_service.plan_day(LOCAL_OWNER_ID, day, block_minutes=payload.block_minutes)


@router.post("/planner/allocate")
def propose_time_allocation(payload: AllocateTimeRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.planner_service.allocate_time(
            LOCAL_OWNER_ID, payload.project_id, hours=payload.hours, days=payload.days, label=payload.label
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/calendar/sync/status")
def calendar_sync_status(request: Request) -> dict[str, Any]:
    return request.app.state.calendar_sync_service.status(LOCAL_OWNER_ID)


@router.post("/calendar/sync/connect")
def calendar_sync_connect(payload: CalendarConnectRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.calendar_sync_service.connect(
            LOCAL_OWNER_ID, access_token=payload.access_token.get_secret_value()
        )
    except CalendarProviderError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/calendar/sync/disconnect")
def calendar_sync_disconnect(request: Request) -> dict[str, Any]:
    return request.app.state.calendar_sync_service.disconnect(LOCAL_OWNER_ID)


@router.post("/calendar/sync/pull")
def calendar_sync_pull(request: Request) -> dict[str, Any]:
    try:
        return request.app.state.calendar_sync_service.pull(LOCAL_OWNER_ID)
    except CalendarProviderError as exc:
        code = status.HTTP_401_UNAUTHORIZED if exc.auth else status.HTTP_502_BAD_GATEWAY
        raise HTTPException(status_code=code, detail=str(exc)) from exc


@router.post("/calendar/sync/push/{event_id}")
def calendar_sync_push(event_id: str, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.calendar_sync_service.push_event(LOCAL_OWNER_ID, event_id)
    except CalendarProviderError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/calendar/conflicts")
def check_calendar_conflicts(payload: CalendarConflictQuery, request: Request) -> list[dict[str, Any]]:
    try:
        start = datetime.fromisoformat(payload.starts_at.replace("Z", "+00:00"))
        end = datetime.fromisoformat(payload.ends_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid ISO timestamps.") from exc
    return request.app.state.calendar_sync_service.conflicts(
        LOCAL_OWNER_ID, start, end, exclude_event_id=payload.exclude_event_id
    )


# ------------------------------------------------------------------- Routines
@router.get("/routines")
def list_routines(request: Request) -> list[dict[str, Any]]:
    return request.app.state.routine_service.list_routines(LOCAL_OWNER_ID)


@router.patch("/routines/{routine_id}")
def update_routine(routine_id: str, payload: RoutineUpdateRequest, request: Request) -> dict[str, Any]:
    fields = payload.model_dump(exclude_unset=True)
    try:
        res = request.app.state.routine_service.update_routine(
            LOCAL_OWNER_ID,
            routine_id,
            name=fields.get("name"),
            enabled=fields.get("enabled"),
            time_of_day=fields.get("time_of_day"),
            weekday=fields.get("weekday"),
            weekday_supplied="weekday" in fields,
            interval_minutes=fields.get("interval_minutes"),
            interval_supplied="interval_minutes" in fields,
            timezone_name=fields.get("timezone"),
            cron_expr=fields.get("cron_expr"),
            cron_supplied="cron_expr" in fields,
            misfire_grace_seconds=fields.get("misfire_grace_seconds"),
            misfire_policy=fields.get("misfire_policy"),
        )
    except RoutineError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Routine not found.")
    return res


@router.get("/scheduler/history")
def scheduler_history(
    request: Request,
    job_name: str | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=500),
) -> list[dict[str, Any]]:
    return request.app.state.unified_scheduler.history(job_name=job_name, status=status_filter, limit=limit)


@router.get("/scheduler/misfires")
def scheduler_misfires(request: Request, limit: int = Query(default=50, ge=1, le=500)) -> list[dict[str, Any]]:
    return request.app.state.unified_scheduler.misfires(limit=limit)


@router.post("/routines/{routine_id}/run")
def run_routine(routine_id: str, request: Request, run_key: str | None = None) -> dict[str, Any]:
    try:
        return request.app.state.routine_service.run_now(LOCAL_OWNER_ID, routine_id, run_key=run_key)
    except RoutineError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/routines/runs")
def list_routine_runs(request: Request, kind: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
    return request.app.state.routine_service.list_runs(LOCAL_OWNER_ID, kind=kind, limit=limit)


# ---------------------------------------------------------- Research & Trends
@router.get("/research/sources")
def list_research_sources(request: Request) -> list[dict[str, Any]]:
    return request.app.state.research_service.list_sources(LOCAL_OWNER_ID)


@router.post("/research/sources", status_code=status.HTTP_201_CREATED)
def create_research_source(payload: ResearchSourceCreate, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.research_service.add_source(
            LOCAL_OWNER_ID, kind=payload.kind, label=payload.label, target=payload.target, topic=payload.topic, enabled=payload.enabled
        )
    except ResearchError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.patch("/research/sources/{source_id}")
def update_research_source(source_id: str, payload: ResearchSourceUpdate, request: Request) -> dict[str, Any]:
    res = request.app.state.research_service.update_source(
        LOCAL_OWNER_ID, source_id, enabled=payload.enabled, label=payload.label, topic=payload.topic
    )
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found.")
    return res


@router.delete("/research/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_research_source(source_id: str, request: Request) -> Response:
    if not request.app.state.research_service.delete_source(LOCAL_OWNER_ID, source_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/research/sources/{source_id}/fetch")
def fetch_research_source(source_id: str, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.research_service.fetch_source(LOCAL_OWNER_ID, source_id)
    except ResearchError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/research/fetch-all")
def fetch_all_research(request: Request) -> list[dict[str, Any]]:
    return request.app.state.research_service.fetch_all(LOCAL_OWNER_ID)


@router.get("/research/trends")
def get_latest_trends(request: Request) -> dict[str, Any]:
    report = request.app.state.research_service.latest_trend_report(LOCAL_OWNER_ID)
    return report or request.app.state.research_service.analyze_trends(LOCAL_OWNER_ID)


@router.post("/research/trends/analyze")
def analyze_trends(payload: AnalyzeTrendsRequest, request: Request) -> dict[str, Any]:
    return request.app.state.research_service.analyze_trends(LOCAL_OWNER_ID, window_days=payload.window_days)


@router.post("/research/compare")
def compare_directions(payload: CompareDirectionsRequest, request: Request) -> dict[str, Any]:
    return request.app.state.research_service.compare_directions(
        LOCAL_OWNER_ID, project_id=payload.project_id, topic=payload.topic, limit=payload.limit
    )


# ---------------------------------------------- Notifications & Permission Gate
@router.get("/notifications")
def list_notifications(
    request: Request,
    unread_only: bool = False,
    source: str | None = None,
    category: str | None = None,
    priority: str | None = None,
    source_app: str | None = None,
    search: str | None = None,
    requires_response: bool = False,
    include_archived: bool = False,
    limit: int = Query(default=100, ge=1, le=200),
) -> list[dict[str, Any]]:
    return request.app.state.notification_service.list(
        LOCAL_OWNER_ID,
        unread_only=unread_only,
        source=source,
        category=category,
        priority=priority,
        source_app=source_app,
        search=search,
        requires_response=True if requires_response else None,
        include_archived=include_archived,
        limit=limit,
    )


@router.get("/notifications/summary")
def summarize_notifications(
    request: Request,
    unread_only: bool = False,
    today_only: bool = False,
) -> dict[str, Any]:
    return request.app.state.notification_service.summarize(
        LOCAL_OWNER_ID,
        unread_only=unread_only,
        today_only=today_only,
    )


@router.get("/notifications/listener/status")
def windows_notification_listener_status(request: Request, refresh: bool = False) -> dict[str, Any]:
    return request.app.state.windows_notifications.get_status(LOCAL_OWNER_ID, refresh=refresh)


@router.post("/notifications/listener/request-access")
def windows_notification_request_access(request: Request) -> dict[str, Any]:
    return request.app.state.windows_notifications.request_access(LOCAL_OWNER_ID)


@router.post("/notifications/listener/sync")
def windows_notification_sync(request: Request) -> dict[str, Any]:
    return request.app.state.windows_notifications.poll_once(LOCAL_OWNER_ID, force=True)


@router.post("/notifications/listener/toggle")
def windows_notification_toggle(payload: NotificationToggleRequest, request: Request) -> dict[str, Any]:
    return request.app.state.windows_notifications.set_enabled(LOCAL_OWNER_ID, payload.enabled)


@router.get("/notifications/rules")
def list_notification_rules(request: Request) -> list[dict[str, Any]]:
    return request.app.state.notification_service.list_app_rules(LOCAL_OWNER_ID)


@router.put("/notifications/rules")
def upsert_notification_rule(payload: NotificationRuleRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.notification_service.upsert_app_rule(
            LOCAL_OWNER_ID,
            app_pattern=payload.app_pattern,
            default_category=payload.default_category,
            priority_override=payload.priority_override,
            muted=payload.muted,
            auto_archive=payload.auto_archive,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.delete("/notifications/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_notification_rule(rule_id: str, request: Request) -> Response:
    if not request.app.state.notification_service.delete_app_rule(LOCAL_OWNER_ID, rule_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/notifications/desktop", status_code=status.HTTP_201_CREATED)
def ingest_desktop_notification(payload: DesktopNotificationRequest, request: Request) -> dict[str, Any]:
    return request.app.state.desktop_service.ingest_desktop_notification(
        LOCAL_OWNER_ID,
        app_name=payload.app_name,
        title=payload.title,
        body=payload.body,
        propose_reminder=payload.propose_reminder,
        reminder_at=payload.reminder_at,
    )


@router.post("/notifications/{notification_id}/read")
def mark_notification_read(notification_id: str, request: Request) -> dict[str, bool]:
    if not request.app.state.notification_service.mark_read(LOCAL_OWNER_ID, notification_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found.")
    return {"ok": True}


@router.post("/notifications/{notification_id}/archive")
def archive_notification(notification_id: str, request: Request) -> dict[str, bool]:
    if not request.app.state.notification_service.archive(LOCAL_OWNER_ID, notification_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found.")
    return {"ok": True}


@router.post("/notifications/{notification_id}/dismiss")
def dismiss_notification(notification_id: str, request: Request) -> dict[str, Any]:
    res = request.app.state.notification_service.dismiss(
        LOCAL_OWNER_ID,
        notification_id,
        windows_listener=request.app.state.windows_notifications,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=res.get("reason") or "Notification not found.")
    return res


@router.post("/notifications/{notification_id}/create-task", status_code=status.HTTP_201_CREATED)
def task_from_notification(notification_id: str, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.notification_service.create_task_from_notification(
            LOCAL_OWNER_ID,
            notification_id,
            request.app.state.workspace_tasks_service,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/notifications/{notification_id}/propose-reminder", status_code=status.HTTP_201_CREATED)
def reminder_proposal_from_notification(notification_id: str, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.notification_service.propose_reminder_from_notification(
            LOCAL_OWNER_ID,
            notification_id,
            request.app.state.planner_service,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/notifications/read-all")
def mark_all_notifications_read(request: Request) -> dict[str, int]:
    return {"updated": request.app.state.notification_service.mark_all_read(LOCAL_OWNER_ID)}


@router.get("/approvals")
def list_approvals(request: Request, status_filter: str | None = Query(default=None, alias="status")) -> list[dict[str, Any]]:
    return request.app.state.permission_broker.list(LOCAL_OWNER_ID, status=status_filter)


@router.post("/approvals/social-reply", status_code=status.HTTP_201_CREATED)
def queue_social_reply_approval(payload: SocialReplyProposalRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.permission_broker.request(
            LOCAL_OWNER_ID,
            action_type="social.response.send",
            summary=payload.summary,
            payload={"response_id": payload.response_id},
            risk="medium",
            requested_by="notifications",
        )
    except PermissionError_ as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.get("/approvals/{request_id}/preview")
def preview_approval(request_id: str, request: Request) -> dict[str, Any]:
    preview = request.app.state.permission_broker.preview(LOCAL_OWNER_ID, request_id)
    if preview is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval request not found.")
    return preview


@router.patch("/approvals/{request_id}")
def edit_approval(request_id: str, payload: ApprovalEditRequest, request: Request) -> dict[str, Any]:
    try:
        res = request.app.state.permission_broker.update_request(
            LOCAL_OWNER_ID,
            request_id,
            summary=payload.summary,
            payload=payload.payload,
        )
    except PermissionError_ as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval request not found.")
    return res


@router.post("/approvals/{request_id}/approve")
def approve_request(
    request_id: str,
    request: Request,
    payload: ApprovalConfirmRequest | None = None,
) -> dict[str, Any]:
    try:
        res = request.app.state.permission_broker.approve(
            LOCAL_OWNER_ID,
            request_id,
            expected_content_hash=payload.expected_content_hash if payload else None,
        )
    except PermissionError_ as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval request not found.")
    return res


@router.post("/approvals/{request_id}/deny")
def deny_request(request_id: str, request: Request) -> dict[str, Any]:
    try:
        res = request.app.state.permission_broker.deny(LOCAL_OWNER_ID, request_id)
    except PermissionError_ as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval request not found.")
    return res


@router.post("/approvals/{request_id}/revoke")
def revoke_request(request_id: str, request: Request) -> dict[str, Any]:
    try:
        res = request.app.state.permission_broker.revoke(LOCAL_OWNER_ID, request_id)
    except PermissionError_ as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval request not found.")
    return res


@router.get("/approvals/audit")
def approval_audit_log(request: Request) -> list[dict[str, Any]]:
    return request.app.state.permission_broker.audit_log(LOCAL_OWNER_ID)


@router.post("/approvals/clear-history")
def clear_approvals_history(request: Request, include_audit: bool = True) -> dict[str, int]:
    return request.app.state.permission_broker.clear_history(
        LOCAL_OWNER_ID,
        include_audit=include_audit,
    )


@router.post("/notifications/clear")
def clear_notifications_history(request: Request, read_only: bool = False) -> dict[str, int]:
    cleared = request.app.state.notification_service.clear_history(
        LOCAL_OWNER_ID,
        read_only=read_only,
    )
    return {"cleared": cleared}


# ----------------------------------------------- Agent, Desktop, Browser, Voice
@router.post("/agent/command")
def run_agent_command(payload: AgentCommandRequest, request: Request) -> dict[str, Any]:
    return request.app.state.personal_agent.handle_command(
        LOCAL_OWNER_ID,
        payload.message,
        conversation_id=payload.conversation_id,
        active_section=payload.active_section,
        page_context=payload.page_context,
        camera_frame_base64=payload.camera_frame_base64,
        camera_mime_type=payload.camera_mime_type,
    )


@router.get("/desktop/status")
def desktop_status(request: Request) -> dict[str, Any]:
    port = request.app.state.windows_desktop.active_chrome_debug_port()
    return {
        "chrome": request.app.state.desktop_service.chrome_status(debug_port=port),
        "voice": request.app.state.desktop_service.voice_status(),
    }


@router.post("/desktop/inspect-url")
def inspect_url(payload: InspectUrlRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.desktop_service.inspect_url(
            LOCAL_OWNER_ID,
            payload.url,
            save_to_knowledge=payload.save_to_knowledge,
            propose_followup=payload.propose_followup,
            topic=payload.topic,
            project_id=payload.project_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/desktop/open-url")
def propose_open_url(payload: OpenUrlRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.desktop_service.request_open_url(LOCAL_OWNER_ID, payload.url)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post("/voice/command")
def run_voice_command(payload: VoiceCommandRequest, request: Request) -> dict[str, Any]:
    return request.app.state.personal_agent.handle_voice_command(
        LOCAL_OWNER_ID,
        payload.transcript,
        speak_reply=payload.speak_reply,
        generate_audio=payload.generate_audio,
        server_playback=payload.server_playback,
        wait_for_speech=payload.wait_for_speech,
        speaker_name=payload.speaker_name,
        voice_name=payload.voice_name,
        mic_device=payload.mic_device,
        audio_duration=payload.audio_duration,
        input_mode=payload.input_mode,
        session_id=payload.session_id,
        conversation_id=payload.conversation_id,
        defer_ui_speech=payload.defer_ui_speech,
        interrupted_reply=payload.interrupted_reply,
        camera_frame_base64=payload.camera_frame_base64,
        camera_mime_type=payload.camera_mime_type,
    )


@router.get("/voice/conversations")
def list_voice_conversations(request: Request, search: str = "") -> list[dict[str, Any]]:
    sm = getattr(request.app.state, "storage_manager", None)
    if sm is not None:
        return sm.list_conversations(LOCAL_OWNER_ID, search=search)
    ga = getattr(request.app.state, "gemini_agent", None)
    return ga.list_conversations(LOCAL_OWNER_ID) if ga is not None else []


@router.post("/voice/conversations", status_code=status.HTTP_201_CREATED)
def create_voice_conversation(payload: ConversationCreateRequest, request: Request) -> dict[str, Any]:
    import uuid as _uuid

    cid = (payload.conversation_id or f"voice-{_uuid.uuid4().hex[:8]}").strip()
    return request.app.state.storage_manager.ensure_conversation(
        LOCAL_OWNER_ID, cid, title=payload.title, channel=payload.channel
    )


@router.patch("/voice/conversations/{conversation_id}")
def rename_voice_conversation(
    conversation_id: str, payload: ConversationRenameRequest, request: Request
) -> dict[str, Any]:
    try:
        return request.app.state.storage_manager.rename_conversation(
            LOCAL_OWNER_ID, conversation_id, payload.title
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.get("/voice/conversations/{conversation_id}")
def get_voice_conversation_turns(conversation_id: str, request: Request) -> list[dict[str, Any]]:
    ga = getattr(request.app.state, "gemini_agent", None)
    if ga is not None:
        return ga.list_conversation_turns(LOCAL_OWNER_ID, conversation_id, limit=50)
    # Fallback direct read if AI_PROVIDER=none in tests
    with request.app.state.knowledge_library._db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM agent_conversation_turns WHERE owner_id = ? AND conversation_id = ? ORDER BY id ASC LIMIT 50",
            (LOCAL_OWNER_ID, conversation_id),
        ).fetchall()
    return [dict(r) for r in rows]


@router.delete("/voice/conversations/{conversation_id}")
def clear_voice_conversation(conversation_id: str, request: Request) -> dict[str, Any]:
    res = request.app.state.storage_manager.delete_conversation(LOCAL_OWNER_ID, conversation_id)
    return {"cleared": res["turns_deleted"], **res}


@router.delete("/voice/conversations")
def delete_all_voice_conversations(request: Request, confirm: bool = False) -> dict[str, Any]:
    try:
        return request.app.state.storage_manager.delete_all_conversations(LOCAL_OWNER_ID, confirm=confirm)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/desktop/windows")
def list_desktop_windows(request: Request) -> dict[str, Any]:
    wd = request.app.state.windows_desktop
    try:
        return {
            "windows": wd.list_running_applications(),
            "allowed_apps": list(wd.ALLOWED_APPS),
            "permitted_roots": [str(p) for p in wd.permitted_roots()],
        }
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get("/desktop/session")
def desktop_session_status(request: Request) -> dict[str, Any]:
    return request.app.state.windows_desktop.session_diagnostics()


@router.get("/desktop/system")
def desktop_system_status(request: Request) -> dict[str, Any]:
    return request.app.state.windows_desktop.system_status()


@router.post("/desktop/action")
def run_desktop_action(payload: DesktopActionRequest, request: Request) -> dict[str, Any]:
    wd = request.app.state.windows_desktop
    try:
        if payload.action == "open_app":
            return wd.open_application(payload.target, url=payload.url)
        if payload.action == "focus":
            return wd.focus_window(payload.target)
        if payload.action == "minimize":
            return wd.minimize_window(payload.target)
        if payload.action == "maximize":
            return wd.maximize_window(payload.target)
        if payload.action == "restore":
            return wd.restore_window(payload.target)
        if payload.action == "open_folder":
            return wd.open_folder_or_file(payload.target)
        if payload.action == "close_app":
            return wd.request_close_application(LOCAL_OWNER_ID, payload.target)
        if payload.action == "close_now":
            return wd.close_application(payload.target)
        if payload.action == "close_all":
            return wd.close_all_applications()
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported desktop action.")


@router.post("/desktop/screenshot")
def take_desktop_screenshot(payload: ScreenshotRequest, request: Request) -> dict[str, Any]:
    try:
        res = request.app.state.windows_desktop.capture_screenshot(window_target=payload.window_target)
        sm = getattr(request.app.state, "storage_manager", None)
        if res.get("verified") and sm is not None and res.get("path"):
            reg = sm.register_media(
                LOCAL_OWNER_ID,
                media_type="screenshot",
                category="temporary_capture",
                source="desktop_screenshot",
                file_path=res["path"],
                title=f"Screenshot ({res.get('target_title') or 'Desktop'})",
                mime_type="image/png",
                width=int(res.get("width") or 0),
                height=int(res.get("height") or 0),
                metadata={"method": res.get("method"), "target_title": res.get("target_title")},
            )
            res["media_id"] = reg["media_id"]
            res["category"] = "temporary_capture"
            res["url"] = reg["url"]
        return res
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/desktop/screenshots")
def list_desktop_screenshots(request: Request, limit: int = Query(default=20, ge=1, le=100)) -> list[dict[str, Any]]:
    return request.app.state.windows_desktop.list_screenshots(limit=limit)


@router.get("/desktop/screenshots/{filename}")
def get_desktop_screenshot_file(filename: str, request: Request) -> FileResponse:
    path = request.app.state.windows_desktop.get_screenshot_path(filename)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Screenshot not found.")
    return FileResponse(path, media_type="image/png")


@router.get("/desktop/files/search")
def search_permitted_files(
    request: Request,
    query: str = Query(min_length=1, max_length=200),
    folders_only: bool = False,
    limit: int = Query(default=20, ge=1, le=50),
) -> list[dict[str, Any]]:
    return request.app.state.windows_desktop.search_files(query, folders_only=folders_only, limit=limit)


@router.post("/desktop/chrome/launch")
def launch_marda_chrome(request: Request, payload: OpenUrlRequest | None = None) -> dict[str, Any]:
    try:
        return request.app.state.windows_desktop.open_application(
            "chrome",
            url=payload.url if payload else None,
        )
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/desktop/chrome/search")
def chrome_search_google(payload: ChromeSearchRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.windows_desktop.chrome_google_search(payload.query)
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get("/desktop/chrome/tabs")
def chrome_list_tabs(request: Request) -> dict[str, Any]:
    try:
        return request.app.state.windows_desktop.chrome_list_tabs()
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post("/desktop/chrome/tabs/switch")
def chrome_switch_tab(payload: ChromeTabTargetRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.windows_desktop.chrome_switch_tab(payload.target)
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/desktop/chrome/tabs/close")
def chrome_close_tab(payload: ChromeTabTargetRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.windows_desktop.chrome_close_tab(payload.target)
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get("/desktop/chrome/current-page")
def chrome_current_page(request: Request) -> dict[str, Any]:
    try:
        return request.app.state.windows_desktop.chrome_read_current_page(request.app.state.desktop_service)
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post("/desktop/chrome/navigate")
def chrome_navigate_history(payload: ChromeNavigateRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.windows_desktop.chrome_navigate_history(payload.direction)
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/desktop/type")
def desktop_type_text(payload: DesktopTypeTextRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.windows_desktop.type_text(payload.text, target_window=payload.window_target)
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get("/desktop/bluetooth")
def get_bluetooth_status(request: Request, scan: bool = False) -> dict[str, Any]:
    try:
        return request.app.state.windows_desktop.bluetooth_status(include_devices=True, scan=scan)
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/desktop/bluetooth/action")
def run_bluetooth_action(payload: BluetoothActionRequest, request: Request) -> dict[str, Any]:
    wd = request.app.state.windows_desktop
    try:
        if payload.action == "open_settings":
            return wd.open_bluetooth_settings()
        if payload.action == "turn_on":
            return wd.bluetooth_set_power(True)
        if payload.action == "turn_off":
            return wd.bluetooth_set_power(False)
        if payload.action == "scan":
            return wd.bluetooth_status(include_devices=True, scan=True)
        if payload.action == "pair":
            return wd.bluetooth_pair(payload.device, pin=payload.pin)
        if payload.action == "connect":
            return wd.bluetooth_connect(payload.device)
        if payload.action == "disconnect":
            return wd.bluetooth_disconnect(payload.device)
        if payload.action == "unpair":
            return wd.bluetooth_unpair(payload.device)
    except DesktopSessionUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported Bluetooth action.")


@router.get("/voice/devices")
def voice_media_devices(request: Request, refresh: bool = False) -> dict[str, Any]:
    return {
        **request.app.state.voice_media.device_status(refresh=refresh),
        "voice_runtime": request.app.state.desktop_service.voice_status(),
    }


@router.get("/voice/status")
def voice_runtime_status(request: Request) -> dict[str, Any]:
    return request.app.state.voice_media.speech_runtime_state()


@router.post("/voice/devices/select")
def select_voice_devices(payload: VoiceDeviceSelectRequest, request: Request) -> dict[str, Any]:
    return request.app.state.voice_media.select_devices(
        mic_name=payload.mic_name,
        speaker_name=payload.speaker_name,
        voice_name=payload.voice_name,
        camera_name=payload.camera_name,
    )


@router.post("/voice/synthesize")
def voice_synthesize_wav(payload: SynthesizeAudioRequest, request: Request) -> dict[str, Any]:
    res = request.app.state.voice_media.synthesize_wav(
        payload.text,
        rate=payload.rate,
        voice_name=payload.voice_name,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=res.get("error") or "TTS WAV synthesis failed.")
    return res


@router.get("/voice/audio/{filename}")
def get_voice_tts_audio(filename: str, request: Request) -> FileResponse:
    path = request.app.state.voice_media.get_tts_audio_path(filename)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Synthesized audio file not found.")
    media_type = "audio/mpeg" if path.suffix.lower() == ".mp3" else "audio/wav"
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-store"})


@router.post("/voice/playback-event")
def record_voice_playback_event(payload: VoicePlaybackEventRequest, request: Request) -> dict[str, Any]:
    return request.app.state.personal_agent.record_playback_event(
        LOCAL_OWNER_ID,
        payload.log_id,
        playback_status=payload.playback_status,
        playback_engine=payload.playback_engine,
        speaker_device=payload.speaker_device,
        error=payload.error,
    )


@router.post("/voice/speak")
def voice_speak_reply(payload: SpeakRequest, request: Request) -> dict[str, Any]:
    return request.app.state.voice_media.speak(
        payload.text,
        rate=payload.rate,
        wait=payload.wait,
        speaker_name=payload.speaker_name,
        voice_name=payload.voice_name,
    )


@router.post("/voice/stop-speaking")
def voice_stop_speaking(request: Request) -> dict[str, Any]:
    return request.app.state.voice_media.stop_speaking()


@router.post("/voice/test-speaker")
def voice_test_speaker(request: Request, payload: VoiceTestRequest | None = None) -> dict[str, Any]:
    speaker = payload.speaker_name if payload else ""
    play_srv = payload.play_on_server if payload else False
    return request.app.state.voice_media.test_speaker(speaker_name=speaker, play_on_server=play_srv)


@router.post("/voice/test-microphone")
def voice_test_microphone(request: Request, payload: VoiceTestRequest | None = None) -> dict[str, Any]:
    dur = payload.duration_seconds if payload else 2.0
    return request.app.state.voice_media.test_microphone(duration_seconds=dur)


@router.post("/voice/stop-recording")
def voice_stop_recording(request: Request) -> dict[str, Any]:
    return request.app.state.voice_media.stop_recording()


@router.post("/voice/record")
def voice_record_and_transcribe(payload: RecordAudioRequest, request: Request) -> dict[str, Any]:
    from pathlib import Path as _Path

    vm = request.app.state.voice_media
    rec = vm.record_microphone_wav(
        duration_seconds=payload.duration_seconds,
        stop_on_silence=payload.stop_on_silence,
    )
    if not rec.get("ok"):
        return {"recorded": rec, "transcription": {"ok": False, "accepted": False, "transcript": "", "error": rec.get("error", "")}, "command_result": None}
    raw_path = str(rec.get("path") or "")
    try:
        trans = vm.transcribe_wav_offline(raw_path)
    finally:
        if raw_path:
            try:
                _Path(raw_path).unlink(missing_ok=True)
                rec["path"] = ""
                rec["ephemeral"] = True
            except OSError:
                pass
    cmd_res = None
    accepted = bool(trans.get("accepted", bool(trans.get("transcript"))))
    if payload.execute_command and accepted and trans.get("transcript"):
        cmd_res = request.app.state.personal_agent.handle_voice_command(
            LOCAL_OWNER_ID,
            trans["transcript"],
            speak_reply=payload.speak_reply,
            input_mode="offline_stt",
        )
    elif payload.execute_command and trans.get("needs_clarification"):
        cmd_res = request.app.state.personal_agent.handle_voice_command(
            LOCAL_OWNER_ID,
            "",
            speak_reply=payload.speak_reply,
            input_mode="offline_stt",
        )
    return {"recorded": rec, "transcription": trans, "command_result": cmd_res}


@router.post("/voice/transcribe")
def voice_transcribe_upload(payload: VoiceTranscribeRequest, request: Request) -> dict[str, Any]:
    raw_b64 = payload.audio_base64.strip()
    if "," in raw_b64 and raw_b64.lower().startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1]
    try:
        decoded = base64.b64decode(raw_b64, validate=True)
        res = request.app.state.voice_media.save_and_transcribe_wav_bytes(
            decoded, ephemeral=payload.ephemeral
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    cmd_res = None
    trans = res.get("transcription") or {}
    accepted = bool(trans.get("accepted", bool(trans.get("transcript"))))
    transcript = str(trans.get("transcript") or "")
    if payload.execute_command and accepted and transcript:
        cmd_res = request.app.state.personal_agent.handle_voice_command(
            LOCAL_OWNER_ID,
            transcript,
            speak_reply=payload.speak_reply,
            speaker_name=payload.speaker_name,
            input_mode="offline_stt_wav",
            session_id=payload.session_id,
            defer_ui_speech=payload.defer_ui_speech,
        )
    elif payload.execute_command and trans.get("needs_clarification"):
        cmd_res = request.app.state.personal_agent.handle_voice_command(
            LOCAL_OWNER_ID,
            "",
            speak_reply=payload.speak_reply,
            speaker_name=payload.speaker_name,
            input_mode="offline_stt_wav",
            session_id=payload.session_id,
            defer_ui_speech=payload.defer_ui_speech,
        )
    return {**res, "command_result": cmd_res}


@router.get("/voice/history")
def voice_command_history(request: Request, limit: int = Query(default=30, ge=1, le=100)) -> list[dict[str, Any]]:
    return request.app.state.personal_agent.list_voice_history(LOCAL_OWNER_ID, limit=limit)


@router.get("/voice/acceptance")
def voice_acceptance_status(request: Request) -> list[dict[str, Any]]:
    return request.app.state.personal_agent.get_acceptance_checklist(LOCAL_OWNER_ID)


@router.post("/voice/acceptance/record")
def voice_acceptance_record(payload: VoiceAcceptanceRecordRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.personal_agent.record_acceptance_step(
            LOCAL_OWNER_ID,
            payload.step_key,
            status=payload.status,
            transcript=payload.transcript,
            tool=payload.tool,
            verified=payload.verified,
            spoken_response=payload.spoken_response,
            notes=payload.notes,
            evidence_url=payload.evidence_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post("/media/camera/state")
def update_camera_state(payload: CameraStateRequest, request: Request) -> dict[str, Any]:
    return request.app.state.voice_media.set_camera_state(active=payload.active, camera_name=payload.camera_name)


@router.post("/media/camera/rpc-result")
def complete_camera_rpc_result(payload: CameraRpcResultRequest, request: Request) -> dict[str, Any]:
    result = payload.model_dump()
    if payload.action == "snapshot" and payload.ok and payload.image_base64.strip():
        raw_b64 = payload.image_base64.strip()
        if "," in raw_b64 and raw_b64.lower().startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            decoded = base64.b64decode(raw_b64, validate=True)
            snap = request.app.state.voice_media.save_snapshot(decoded, camera_name=payload.device_label)
            sm = getattr(request.app.state, "storage_manager", None)
            if sm is not None and snap.get("path"):
                reg = sm.register_media(
                    LOCAL_OWNER_ID,
                    media_type="camera_photo",
                    category="temporary_capture",
                    source="webcam_snapshot",
                    file_path=snap["path"],
                    title=f"Camera Photo ({snap.get('camera_name') or 'Webcam'})",
                    mime_type="image/jpeg" if snap["filename"].endswith(".jpg") else "image/png",
                    width=int(snap.get("width") or 0),
                    height=int(snap.get("height") or 0),
                    conversation_id=payload.conversation_id,
                )
                if payload.save_permanently:
                    reg = sm.save_media(LOCAL_OWNER_ID, reg["media_id"], title=None)
                snap["media_id"] = reg["media_id"]
                snap["category"] = reg["category"]
                snap["url"] = reg["url"]
            result.update(snap)
            result["verified"] = bool(snap.get("verified") and snap.get("url") and int(snap.get("width") or 0) > 0)
            result["image_base64"] = ""
        except ValueError as exc:
            result.update({"ok": False, "verified": False, "error": str(exc), "image_base64": ""})

    matched = request.app.state.voice_media.complete_browser_camera_rpc(payload.request_id, result)
    return {
        "ok": True,
        "matched": matched,
        "request_id": payload.request_id,
        "media_id": str(result.get("media_id") or ""),
        "url": str(result.get("url") or ""),
    }


@router.post("/media/camera/snapshot", status_code=status.HTTP_201_CREATED)
def save_camera_snapshot(payload: CameraSnapshotRequest, request: Request) -> dict[str, Any]:
    raw_b64 = payload.image_base64.strip()
    if "," in raw_b64 and raw_b64.lower().startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1]
    try:
        decoded = base64.b64decode(raw_b64, validate=True)
        snap = request.app.state.voice_media.save_snapshot(decoded, camera_name=payload.camera_name)
        sm = getattr(request.app.state, "storage_manager", None)
        if sm is not None and snap.get("path"):
            reg = sm.register_media(
                LOCAL_OWNER_ID,
                media_type="camera_photo",
                category="temporary_capture",
                source="webcam_snapshot",
                file_path=snap["path"],
                title=payload.title or f"Camera Photo ({snap.get('camera_name') or 'Webcam'})",
                mime_type="image/jpeg" if snap["filename"].endswith(".jpg") else "image/png",
                width=int(snap.get("width") or 0),
                height=int(snap.get("height") or 0),
                conversation_id=payload.conversation_id,
            )
            if payload.save_permanently:
                reg = sm.save_media(LOCAL_OWNER_ID, reg["media_id"], title=payload.title or None)
            snap["media_id"] = reg["media_id"]
            snap["category"] = reg["category"]
            snap["url"] = reg["url"]
        return snap
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post("/media/camera/analyze")
def analyze_live_camera_frame(payload: CameraAnalyzeRequest, request: Request) -> dict[str, Any]:
    ga = getattr(request.app.state, "gemini_agent", None)
    if ga is None or not ga.is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Gemini vision is not configured.",
        )
    try:
        res = ga.analyze_camera_frame(
            LOCAL_OWNER_ID,
            image_base64=payload.image_base64,
            prompt=payload.prompt,
            mime_type=payload.mime_type,
            conversation_id=payload.conversation_id,
            channel="voice",
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    if payload.generate_audio and res.get("reply"):
        vm = getattr(request.app.state, "voice_media", None)
        if vm is not None:
            try:
                res["audio"] = vm.synthesize_wav(str(res["reply"]), voice_name=payload.voice_name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Camera vision TTS synthesis failed cleanly: %s", exc)
    return res


@router.get("/media/snapshots")
def list_camera_snapshots(request: Request, limit: int = Query(default=20, ge=1, le=100)) -> list[dict[str, Any]]:
    return request.app.state.voice_media.list_snapshots(limit=limit)


@router.get("/media/snapshots/{filename}")
def get_camera_snapshot_file(filename: str, request: Request) -> FileResponse:
    path = request.app.state.voice_media.get_snapshot_path(filename)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Snapshot not found.")
    media = "image/jpeg" if path.suffix.lower() in {".jpg", ".jpeg"} else "image/png"
    return FileResponse(path, media_type=media, headers={"Cache-Control": "no-store"})


# ----------------------------------------- Media Registry, Memory, Audit & Storage
@router.get("/media/items")
def list_media_items(
    request: Request,
    category: str | None = None,
    media_type: str | None = None,
    search: str = "",
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, Any]]:
    return request.app.state.storage_manager.list_media(
        LOCAL_OWNER_ID,
        category=category or None,
        media_type=media_type or None,
        search=search,
        limit=limit,
    )


@router.get("/media/items/{media_id}/content")
def get_media_item_content(media_id: str, request: Request, download: bool = False) -> FileResponse:
    found = request.app.state.storage_manager.get_media_file(LOCAL_OWNER_ID, media_id)
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media item not found or expired.")
    item, path = found
    headers = {"Cache-Control": "no-store"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{path.name}"'
    return FileResponse(path, media_type=str(item.get("mime_type") or "application/octet-stream"), headers=headers)


@router.post("/media/items/{media_id}/save")
def save_media_item_permanently(media_id: str, payload: MediaSaveRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.storage_manager.save_media(LOCAL_OWNER_ID, media_id, title=payload.title)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.patch("/media/items/{media_id}")
def rename_media_item(media_id: str, payload: MediaRenameRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.storage_manager.rename_media(LOCAL_OWNER_ID, media_id, payload.title)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.delete("/media/items/{media_id}")
def delete_media_item(media_id: str, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.storage_manager.delete_media(LOCAL_OWNER_ID, media_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc


@router.post("/media/temporary/clear")
def clear_temporary_media(payload: MediaClearTempRequest, request: Request) -> dict[str, Any]:
    cats = tuple(payload.categories) if payload.categories else ("temporary_capture", "temporary_voice")
    return request.app.state.storage_manager.clear_temporary_media(
        LOCAL_OWNER_ID, expired_only=payload.expired_only, categories=cats
    )


@router.get("/memory")
def list_long_term_memories(
    request: Request,
    query: str = "",
    topic: str = "",
    origin_type: str = "",
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, Any]]:
    return request.app.state.storage_manager.list_memories(
        LOCAL_OWNER_ID, query=query, topic=topic, origin_type=origin_type, limit=limit
    )


@router.post("/memory", status_code=status.HTTP_201_CREATED)
def create_long_term_memory(payload: MemoryCreateRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.storage_manager.create_memory(
            LOCAL_OWNER_ID,
            content=payload.content,
            topic=payload.topic,
            category=payload.category,
            origin_type=payload.origin_type,
            source_conversation_id=payload.source_conversation_id,
            source_excerpt=payload.source_excerpt,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.patch("/memory/{memory_id}")
def update_long_term_memory(memory_id: str, payload: MemoryUpdateRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.storage_manager.update_memory(
            LOCAL_OWNER_ID,
            memory_id,
            content=payload.content,
            topic=payload.topic,
            origin_type=payload.origin_type,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.delete("/memory/{memory_id}")
def delete_long_term_memory(memory_id: str, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.storage_manager.delete_memory(LOCAL_OWNER_ID, memory_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/memory/forget-topic")
def forget_memory_topic_route(payload: MemoryForgetTopicRequest, request: Request) -> dict[str, Any]:
    return request.app.state.storage_manager.forget_topic(LOCAL_OWNER_ID, payload.topic)


@router.delete("/memory")
def clear_all_memories(request: Request, confirm: bool = False) -> dict[str, Any]:
    try:
        return request.app.state.storage_manager.clear_memories(LOCAL_OWNER_ID, confirm=confirm)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/agent/executions")
def list_tool_executions(
    request: Request,
    tool_name: str = "",
    status_filter: str = Query(default="", alias="status"),
    limit: int = Query(default=40, ge=1, le=200),
) -> list[dict[str, Any]]:
    return request.app.state.storage_manager.list_tool_executions(
        LOCAL_OWNER_ID, tool_name=tool_name, status=status_filter, limit=limit
    )


@router.get("/storage/summary")
def get_storage_summary(request: Request) -> dict[str, Any]:
    return request.app.state.storage_manager.storage_summary(LOCAL_OWNER_ID)


@router.post("/storage/cleanup")
def run_storage_cleanup(payload: StorageCleanupRequest, request: Request) -> dict[str, Any]:
    sm = request.app.state.storage_manager
    try:
        if payload.category == "expired_temp":
            return sm.clear_temporary_media(LOCAL_OWNER_ID, expired_only=True)
        if payload.category == "temp_captures":
            return sm.clear_temporary_media(LOCAL_OWNER_ID, expired_only=False, categories=("temporary_capture",))
        if payload.category == "temp_voice":
            return sm.clear_temporary_media(LOCAL_OWNER_ID, expired_only=False, categories=("temporary_voice",))
        if payload.category == "conversations":
            return sm.delete_all_conversations(LOCAL_OWNER_ID, confirm=payload.confirm)
        if payload.category == "memories":
            return sm.clear_memories(LOCAL_OWNER_ID, confirm=payload.confirm)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported storage cleanup category.")


# ------------------------------------------------ AI Provider & Usage Ledger
@router.get("/ai/status")
async def ai_infrastructure_status(request: Request, refresh: bool = False) -> dict[str, Any]:
    s = request.app.state
    ollama_status = await s.ollama_provider.check_availability(force_refresh=refresh)
    ga = getattr(s, "gemini_agent", None)
    return {
        "configured_provider": s.settings.ai_provider,
        "active_provider": s.chat_service.provider_name,
        "configured_model": s.settings.ai_model,
        "fts5_enabled": s.knowledge_library.has_fts5(),
        "ollama": ollama_status,
        "gemini_agent": ga.status(live_probe=False) if ga is not None else {"configured": False, "connected": False, "tools_registered": 0},
        "usage_summary": s.ai_usage_ledger.summary(LOCAL_OWNER_ID),
    }


@router.get("/ai/gemini-status")
def gemini_agent_status(request: Request, live: bool = False) -> dict[str, Any]:
    ga = getattr(request.app.state, "gemini_agent", None)
    if ga is None:
        return {
            "configured": False,
            "connected": False,
            "configured_model": request.app.state.settings.ai_model,
            "active_model": request.app.state.settings.ai_model,
            "endpoint": "none",
            "tools_registered": 0,
            "tool_names": [],
            "error": "Gemini agent is not configured (set AI_PROVIDER=gemini and GEMINI_API_KEY).",
        }
    return ga.status(live_probe=live)


@router.post("/ai/assist-write")
def ai_assist_write(payload: AIAssistWriteRequest, request: Request) -> dict[str, Any]:
    ga = getattr(request.app.state, "gemini_agent", None)
    if ga is None or not ga.is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Gemini AI Assistant is not configured.",
        )
    try:
        return ga.assist_write(
            LOCAL_OWNER_ID,
            section=payload.section,
            target_form=payload.target_form,
            instruction=payload.instruction,
            current_fields=payload.current_fields,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/ai/writing-flow")
def ai_writing_flow(payload: AIWritingFlowRequest, request: Request) -> dict[str, Any]:
    ga = getattr(request.app.state, "gemini_agent", None)
    if ga is None or not ga.is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Gemini AI Assistant is not configured.",
        )
    try:
        return ga.assist_writing_flow(
            LOCAL_OWNER_ID,
            action=payload.action,
            text=payload.text,
            title=payload.title,
            context=payload.context,
            tone=payload.tone,
            custom_prompt=payload.custom_prompt,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get("/ai/usage")
def ai_usage_report(
    request: Request,
    date_from: str | None = None,
    date_to: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    feature: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    return request.app.state.ai_usage_ledger.query(
        LOCAL_OWNER_ID,
        date_from=date_from or None,
        date_to=date_to or None,
        provider=provider or None,
        model=model or None,
        feature=feature or None,
        limit=limit,
    )


@router.post("/ai-usage/clear")
def clear_ai_usage_history(request: Request) -> dict[str, int]:
    cleared = request.app.state.ai_usage_ledger.clear_history(LOCAL_OWNER_ID)
    return {"cleared": cleared}


@router.get("/system/startup")
def get_windows_startup_status(request: Request) -> dict[str, Any]:
    from launch_marda import get_startup_status

    st = get_startup_status()
    cfg = request.app.state.settings
    return {
        "enabled": bool(st.get("enabled")),
        "command": str(st.get("command") or ""),
        "local_auto_login": bool(getattr(cfg, "local_auto_login", False)),
        "session_ttl_seconds": int(getattr(cfg, "session_ttl_seconds", 1800)),
    }


@router.post("/system/startup")
def set_windows_startup_status(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    from launch_marda import get_startup_status, register_startup_shortcut

    enable = bool(payload.get("enabled", False))
    try:
        message = register_startup_shortcut(enable=enable)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc
    st = get_startup_status()
    cfg = request.app.state.settings
    return {
        "enabled": bool(st.get("enabled")),
        "command": str(st.get("command") or ""),
        "message": message,
        "local_auto_login": bool(getattr(cfg, "local_auto_login", False)),
        "session_ttl_seconds": int(getattr(cfg, "session_ttl_seconds", 1800)),
    }


# ------------------------------------------------ Schedule Alarms & Notification Rings
@router.get("/alarms/upcoming")
def upcoming_schedule_alarms(
    request: Request,
    within_minutes: int = Query(default=180, ge=5, le=1440),
) -> dict[str, Any]:
    cfg = request.app.state.settings_store.alarm_config(LOCAL_OWNER_ID)
    upcoming = request.app.state.schedule_alarm_service.upcoming_alarms(
        LOCAL_OWNER_ID,
        within_minutes=within_minutes,
    )
    return {"config": cfg, "upcoming": upcoming}


@router.post("/alarms/test")
def test_schedule_alarm(payload: AlarmTestRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.schedule_alarm_service.trigger_test_alarm(
            LOCAL_OWNER_ID,
            sound=payload.sound,
            phase=payload.phase,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post("/alarms/snooze", status_code=status.HTTP_201_CREATED)
def snooze_schedule_alarm(payload: AlarmSnoozeRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.schedule_alarm_service.snooze_alarm(
            LOCAL_OWNER_ID,
            title=payload.title,
            minutes=payload.minutes,
            item_type=payload.item_type,
            item_id=payload.item_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post("/alarms/stop")
def stop_schedule_alarm_ring(request: Request) -> dict[str, bool]:
    return request.app.state.schedule_alarm_service.stop_ring()
