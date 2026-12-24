from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, SecretStr

from backend.application.chat import LOCAL_OWNER_ID
from backend.security.dependencies import require_session

router = APIRouter(
    prefix="/api/v1/notch",
    tags=["notch"],
    dependencies=[Depends(require_session)],
)


def _svc(request: Request):
    return request.app.state.command_notch_service


class KeepAwakeRequest(BaseModel):
    enabled: bool


class MediaControlRequest(BaseModel):
    action: str = Field(min_length=1, max_length=32)


class WeatherConfigRequest(BaseModel):
    city: str = Field(min_length=1, max_length=100)
    unit: str = Field(default="C", min_length=1, max_length=1)


class ClipboardCaptureRequest(BaseModel):
    content: str = Field(min_length=1, max_length=65536)
    clean_if_url: bool = False


class CleanLinkRequest(BaseModel):
    url: str = Field(min_length=1, max_length=4096)


class ScratchpadRequest(BaseModel):
    title: str = Field(default="Quick Scratchpad", max_length=120)
    content: str = Field(default="", max_length=200000)


class ShelfTextRequest(BaseModel):
    label: str = Field(default="", max_length=120)
    text_content: str = Field(min_length=1, max_length=50000)


class FocusSessionRequest(BaseModel):
    mode: str = Field(default="focus", max_length=32)
    label: str = Field(default="", max_length=160)
    project_id: str = Field(default="", max_length=120)
    planned_minutes: int = Field(default=25, ge=1, le=480)
    actual_seconds: int = Field(default=0, ge=0, le=86400)
    status: str = Field(default="completed", max_length=32)


class NotchPreferencesRequest(BaseModel):
    weather_city: str | None = Field(default=None, max_length=100)
    weather_unit: str | None = Field(default=None, max_length=1)
    notch_theme: str | None = Field(default=None, max_length=32)
    notch_scale: str | None = Field(default=None, max_length=24)
    notch_tagline: str | None = Field(default=None, max_length=48)
    notch_enabled: bool | None = None
    clipboard_capture_enabled: bool | None = None
    screen_time_enabled: bool | None = None
    water_reminder_minutes: int | None = Field(default=None, ge=0, le=240)


class OpenLocalFileRequest(BaseModel):
    file_path: str = Field(min_length=1, max_length=1024)
    reveal_in_explorer: bool = False


class FounderRevenueConfigRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=24)
    api_key: SecretStr


class FounderAnalyticsConfigRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=24)
    site_id: str = Field(min_length=1, max_length=200)
    api_key: SecretStr
    base_url: str = Field(default="", max_length=300)


@router.get("/system")
def get_system_metrics(request: Request) -> dict[str, Any]:
    return _svc(request).get_system_metrics()


@router.post("/keep-awake")
def set_keep_awake(payload: KeepAwakeRequest, request: Request) -> dict[str, Any]:
    return _svc(request).set_keep_awake(payload.enabled)


@router.post("/media")
def control_media(payload: MediaControlRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).control_media(payload.action)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.get("/weather")
def get_weather(
    request: Request,
    city: str | None = None,
    unit: str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    return _svc(request).get_weather(
        LOCAL_OWNER_ID,
        city=city,
        unit=unit,
        force_refresh=refresh,
    )


@router.put("/weather/config")
def update_weather_config(payload: WeatherConfigRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).update_weather_config(
            LOCAL_OWNER_ID,
            city=payload.city,
            unit=payload.unit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.get("/ai-pulse")
def get_ai_pulse(
    request: Request,
    project_window: str = Query(default="today"),
    source: str = Query(default="combined"),
) -> dict[str, Any]:
    return _svc(request).get_ai_consistency_pulse(
        LOCAL_OWNER_ID,
        project_window=project_window,
        source=source,
    )


@router.get("/now-playing")
def get_now_playing(
    request: Request,
    include_lyrics: bool = True,
) -> dict[str, Any]:
    return _svc(request).get_now_playing(include_lyrics=include_lyrics)


@router.get("/lyrics")
def get_synced_lyrics(
    request: Request,
    title: str = Query(min_length=1, max_length=200),
    artist: str = Query(default="", max_length=200),
    duration_sec: float | None = Query(default=None, ge=0, le=36000),
) -> dict[str, Any]:
    return _svc(request).get_synced_lyrics(
        artist=artist,
        title=title,
        duration_sec=duration_sec,
    )


@router.get("/files")
def get_opened_and_recent_files(
    request: Request,
    limit: int = Query(default=25, ge=1, le=60),
) -> dict[str, Any]:
    return _svc(request).get_opened_and_recent_files(LOCAL_OWNER_ID, limit=limit)


@router.post("/files/open")
def open_local_file(payload: OpenLocalFileRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).open_local_file(
            LOCAL_OWNER_ID,
            file_path=payload.file_path,
            reveal_in_explorer=payload.reveal_in_explorer,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.get("/screen-time")
def get_screen_time(
    request: Request,
    period: str = Query(default="today"),
) -> dict[str, Any]:
    return _svc(request).get_screen_time(LOCAL_OWNER_ID, period=period)


@router.get("/founder/revenue")
def get_founder_revenue(
    request: Request,
    period: str = Query(default="30d"),
    refresh: bool = False,
) -> dict[str, Any]:
    return _svc(request).get_founder_revenue(LOCAL_OWNER_ID, period=period, force_refresh=refresh)


@router.put("/founder/revenue/config")
def save_founder_revenue_config(
    payload: FounderRevenueConfigRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return _svc(request).save_founder_revenue_config(
            LOCAL_OWNER_ID,
            provider=payload.provider,
            api_key=payload.api_key.get_secret_value(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.delete("/founder/revenue/config")
def disconnect_founder_revenue(request: Request) -> dict[str, Any]:
    return _svc(request).disconnect_founder_revenue(LOCAL_OWNER_ID)


@router.get("/founder/web-analytics")
def get_founder_web_analytics(
    request: Request,
    period: str = Query(default="today"),
    refresh: bool = False,
) -> dict[str, Any]:
    return _svc(request).get_founder_web_analytics(LOCAL_OWNER_ID, period=period, force_refresh=refresh)


@router.put("/founder/web-analytics/config")
def save_founder_analytics_config(
    payload: FounderAnalyticsConfigRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return _svc(request).save_founder_analytics_config(
            LOCAL_OWNER_ID,
            provider=payload.provider,
            site_id=payload.site_id,
            api_key=payload.api_key.get_secret_value(),
            base_url=payload.base_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.delete("/founder/web-analytics/config")
def disconnect_founder_analytics(request: Request) -> dict[str, Any]:
    return _svc(request).disconnect_founder_analytics(LOCAL_OWNER_ID)


@router.get("/analytics")
def get_workspace_analytics(
    request: Request,
    period: str = Query(default="today"),
) -> dict[str, Any]:
    return _svc(request).get_workspace_analytics(LOCAL_OWNER_ID, period=period)


@router.get("/clipboard")
def list_clipboard(
    request: Request,
    search: str = "",
    poll: bool = True,
    limit: int = Query(default=40, ge=1, le=100),
) -> list[dict[str, Any]]:
    return _svc(request).list_clipboard(LOCAL_OWNER_ID, search=search, poll=poll, limit=limit)


@router.post("/clipboard/capture", status_code=status.HTTP_201_CREATED)
def capture_clipboard(payload: ClipboardCaptureRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).capture_clipboard_text(
            LOCAL_OWNER_ID,
            payload.content,
            clean_if_url=payload.clean_if_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.post("/clipboard/{item_id}/copy")
def copy_clipboard_item(item_id: str, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).copy_clipboard_item(LOCAL_OWNER_ID, item_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/clipboard/{item_id}/pin")
def toggle_pin_clipboard(item_id: str, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).toggle_pin_clipboard(LOCAL_OWNER_ID, item_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/clipboard/{item_id}")
def delete_clipboard_item(item_id: str, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).delete_clipboard_item(LOCAL_OWNER_ID, item_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/clipboard/clear")
def clear_unpinned_clipboard(request: Request) -> dict[str, Any]:
    return _svc(request).clear_unpinned_clipboard(LOCAL_OWNER_ID)


@router.post("/clean-link")
def clean_tracking_link(payload: CleanLinkRequest) -> dict[str, Any]:
    from backend.services.personal.command_notch import clean_url

    try:
        return clean_url(payload.url)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.get("/scratchpad")
def get_scratchpad(request: Request) -> dict[str, Any]:
    return _svc(request).get_scratchpad(LOCAL_OWNER_ID)


@router.put("/scratchpad")
def save_scratchpad(payload: ScratchpadRequest, request: Request) -> dict[str, Any]:
    return _svc(request).save_scratchpad(
        LOCAL_OWNER_ID,
        title=payload.title,
        content=payload.content,
    )


@router.get("/shelf")
def list_shelf(request: Request) -> list[dict[str, Any]]:
    return _svc(request).list_shelf(LOCAL_OWNER_ID)


@router.post("/shelf/text", status_code=status.HTTP_201_CREATED)
def add_shelf_text(payload: ShelfTextRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).add_shelf_text(
            LOCAL_OWNER_ID,
            label=payload.label,
            text_content=payload.text_content,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.post("/shelf/file", status_code=status.HTTP_201_CREATED)
async def add_shelf_file(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    raw = await file.read()
    try:
        return _svc(request).add_shelf_file(
            LOCAL_OWNER_ID,
            filename=file.filename or "drop_file",
            mime_type=file.content_type or "application/octet-stream",
            raw_bytes=raw,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.get("/shelf/{item_id}/download")
def download_shelf_file(item_id: str, request: Request) -> FileResponse:
    try:
        path, label, mime = _svc(request).get_shelf_file(LOCAL_OWNER_ID, item_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return FileResponse(path, media_type=mime, filename=label)


@router.delete("/shelf/{item_id}")
def delete_shelf_item(item_id: str, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).delete_shelf_item(LOCAL_OWNER_ID, item_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/shelf/clear")
def clear_shelf(request: Request) -> dict[str, Any]:
    return _svc(request).clear_shelf(LOCAL_OWNER_ID)


@router.post("/image-convert")
async def convert_image(
    request: Request,
    file: UploadFile = File(...),
    target_format: str = Form("webp"),
    quality: int = Form(88),
    max_width: int | None = Form(None),
) -> Response:
    raw = await file.read()
    try:
        out_bytes, out_name, mime, width, height = _svc(request).convert_image(
            raw,
            file.filename or "image",
            target_format=target_format,
            quality=quality,
            max_width=max_width,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    return Response(
        content=out_bytes,
        media_type=mime,
        headers={
            "Content-Disposition": f'attachment; filename="{out_name}"',
            "X-Converted-Filename": out_name,
            "X-Converted-Width": str(width),
            "X-Converted-Height": str(height),
            "X-Converted-Bytes": str(len(out_bytes)),
        },
    )


@router.get("/focus-sessions")
def list_focus_sessions(
    request: Request,
    limit: int = Query(default=30, ge=1, le=100),
) -> list[dict[str, Any]]:
    return _svc(request).list_focus_sessions(LOCAL_OWNER_ID, limit=limit)


@router.post("/focus-sessions", status_code=status.HTTP_201_CREATED)
def record_focus_session(payload: FocusSessionRequest, request: Request) -> dict[str, Any]:
    return _svc(request).record_focus_session(
        LOCAL_OWNER_ID,
        mode=payload.mode,
        label=payload.label,
        project_id=payload.project_id,
        planned_minutes=payload.planned_minutes,
        actual_seconds=payload.actual_seconds,
        status=payload.status,
    )


@router.get("/preferences")
def get_notch_preferences(request: Request) -> dict[str, Any]:
    return request.app.state.settings_store.notch_config(LOCAL_OWNER_ID)


@router.put("/preferences")
def update_notch_preferences(payload: NotchPreferencesRequest, request: Request) -> dict[str, Any]:
    store = request.app.state.settings_store
    try:
        if payload.weather_city is not None:
            store.set(LOCAL_OWNER_ID, "weather_city", payload.weather_city)
        if payload.weather_unit is not None:
            store.set(LOCAL_OWNER_ID, "weather_unit", payload.weather_unit)
        if payload.notch_theme is not None:
            store.set(LOCAL_OWNER_ID, "notch_theme", payload.notch_theme)
        if payload.notch_scale is not None:
            store.set(LOCAL_OWNER_ID, "notch_scale", payload.notch_scale)
        if payload.notch_tagline is not None:
            store.set(LOCAL_OWNER_ID, "notch_tagline", payload.notch_tagline)
        if payload.notch_enabled is not None:
            store.set(LOCAL_OWNER_ID, "notch_enabled", "true" if payload.notch_enabled else "false")
        if payload.clipboard_capture_enabled is not None:
            store.set(
                LOCAL_OWNER_ID,
                "clipboard_capture_enabled",
                "true" if payload.clipboard_capture_enabled else "false",
            )
        if payload.screen_time_enabled is not None:
            store.set(
                LOCAL_OWNER_ID,
                "screen_time_enabled",
                "true" if payload.screen_time_enabled else "false",
            )
        if payload.water_reminder_minutes is not None:
            store.set(LOCAL_OWNER_ID, "water_reminder_minutes", str(payload.water_reminder_minutes))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    return store.notch_config(LOCAL_OWNER_ID)
