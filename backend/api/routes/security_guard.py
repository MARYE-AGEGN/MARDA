"""Authenticated REST API for MARDA Security & Activity Guard."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from backend.application.chat import LOCAL_OWNER_ID
from backend.security.dependencies import require_session

router = APIRouter(
    prefix="/api/v1/personal/security",
    tags=["security"],
    dependencies=[Depends(require_session)],
)


def _guard(request: Request):
    return request.app.state.security_guard


class AwayModeRequest(BaseModel):
    enabled: bool


class AlertResolveRequest(BaseModel):
    status: str = Field(default="acknowledged", max_length=32)
    trust_app: bool = False


class SecuritySettingsPatch(BaseModel):
    enabled: bool | None = None
    away_mode: bool | None = None
    screenshot_on_suspicious: bool | None = None
    alert_sound: bool | None = None
    off_hours_enabled: bool | None = None
    off_hours_start: str | None = Field(default=None, max_length=5)
    off_hours_end: str | None = Field(default=None, max_length=5)
    watch_social_media: bool | None = None
    watch_remote_tools: bool | None = None
    watch_malware_indicators: bool | None = None
    watch_startup_persistence: bool | None = None
    watch_file_integrity: bool | None = None
    prompt_injection_guard: bool | None = None
    dlp_secret_redaction: bool | None = None
    retention_days: int | None = Field(default=None, ge=1, le=90)
    trusted_apps: list[str] | None = None


class ScanRequest(BaseModel):
    include_defender: bool = True


class BaselineAcceptRequest(BaseModel):
    kind: str = Field(default="all", max_length=32)


@router.get("/overview")
def security_overview(request: Request) -> dict[str, Any]:
    return _guard(request).get_overview(LOCAL_OWNER_ID)


@router.get("/activity")
def list_security_activity(
    request: Request,
    category: str = Query(default="all", max_length=32),
    suspicious_only: bool = Query(default=False),
    search: str = Query(default="", max_length=120),
    hours: int = Query(default=24, ge=1, le=720),
    limit: int = Query(default=120, ge=1, le=500),
) -> dict[str, Any]:
    items = _guard(request).list_activity(
        LOCAL_OWNER_ID,
        category=category,
        suspicious_only=suspicious_only,
        search=search,
        hours=hours,
        limit=limit,
    )
    return {"items": items, "count": len(items)}


@router.delete("/activity")
def clear_security_activity(
    request: Request,
    category: str = Query(default="all", max_length=32),
) -> dict[str, Any]:
    return _guard(request).clear_activity_history(LOCAL_OWNER_ID, category=category)


@router.get("/alerts")
def list_security_alerts(
    request: Request,
    status_filter: str = Query(default="all", alias="status", max_length=32),
    limit: int = Query(default=80, ge=1, le=300),
) -> dict[str, Any]:
    items = _guard(request).list_alerts(LOCAL_OWNER_ID, status=status_filter, limit=limit)
    return {"items": items, "count": len(items)}


@router.post("/alerts/{alert_id}/resolve")
def resolve_security_alert(alert_id: str, payload: AlertResolveRequest, request: Request) -> dict[str, Any]:
    try:
        res = _guard(request).update_alert_status(
            LOCAL_OWNER_ID,
            alert_id,
            payload.status,
            trust_app=payload.trust_app,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=res.get("error") or "Alert not found.")
    return res


@router.delete("/alerts/resolved")
def clear_resolved_security_alerts(request: Request) -> dict[str, Any]:
    return _guard(request).clear_resolved_alerts(LOCAL_OWNER_ID)


@router.delete("/alerts/{alert_id}/screenshot")
def delete_security_alert_screenshot(alert_id: str, request: Request) -> dict[str, Any]:
    res = _guard(request).delete_alert_screenshot(LOCAL_OWNER_ID, alert_id)
    if not res.get("ok"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=res.get("error") or "Alert not found.")
    return res


@router.get("/evidence/{filename}")
def get_security_evidence_file(filename: str, request: Request) -> FileResponse:
    path = _guard(request).resolve_evidence_file(filename)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Evidence screenshot not found.")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.delete("/evidence")
def purge_security_evidence(request: Request) -> dict[str, Any]:
    return _guard(request).purge_all_evidence(LOCAL_OWNER_ID)


@router.get("/settings")
def get_security_settings(request: Request) -> dict[str, Any]:
    return _guard(request).get_settings(LOCAL_OWNER_ID)


@router.patch("/settings")
def patch_security_settings(payload: SecuritySettingsPatch, request: Request) -> dict[str, Any]:
    return _guard(request).update_settings(LOCAL_OWNER_ID, payload.model_dump(exclude_none=True))


@router.post("/away-mode")
def toggle_away_mode(payload: AwayModeRequest, request: Request) -> dict[str, Any]:
    return _guard(request).set_away_mode(LOCAL_OWNER_ID, payload.enabled)


@router.post("/scan")
def trigger_security_scan(payload: ScanRequest, request: Request) -> dict[str, Any]:
    return _guard(request).run_security_scan(LOCAL_OWNER_ID, include_defender=payload.include_defender)


@router.post("/defender/quick-scan")
def trigger_defender_quick_scan(request: Request) -> dict[str, Any]:
    return _guard(request).run_defender_quick_scan(LOCAL_OWNER_ID)


@router.post("/baselines/accept")
def accept_security_baselines(payload: BaselineAcceptRequest, request: Request) -> dict[str, Any]:
    return _guard(request).accept_baselines(LOCAL_OWNER_ID, payload.kind)
