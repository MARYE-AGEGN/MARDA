"""Authenticated REST API for MARDA AI Concept & Medical-Tech Video Studio."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from backend.application.chat import LOCAL_OWNER_ID
from backend.security.dependencies import require_session

router = APIRouter(
    prefix="/api/v1/personal/video-studio",
    tags=["video-studio"],
    dependencies=[Depends(require_session)],
)


def _svc(request: Request):
    return request.app.state.video_studio_service


class GenerateVideoRequest(BaseModel):
    topic: str = Field(min_length=3, max_length=1200)
    domain: str = Field(default="medical_tech", max_length=40)
    aspect_ratio: str = Field(default="16:9", max_length=8)
    visual_style: str = Field(default="realistic_3d_medical", max_length=48)
    voice_name: str = Field(default="en-GB-SoniaNeural", max_length=48)
    scene_count: int = Field(default=5, ge=3, le=7)
    generate_ai_images: bool = True
    company_id: str = Field(default="", max_length=80)
    brand_name: str = Field(default="", max_length=120)
    brand_website: str = Field(default="", max_length=300)
    brand_color: str = Field(default="", max_length=16)
    cta_text: str = Field(default="", max_length=160)
    show_marda_badge: bool = True


class UpdateSceneRequest(BaseModel):
    title: str | None = Field(default=None, max_length=80)
    badge: str | None = Field(default=None, max_length=24)
    narration: str | None = Field(default=None, max_length=500)
    bullets: list[str] | None = None
    animation_type: str | None = Field(default=None, max_length=40)
    resynthesize_audio: bool = True


class RegenImageRequest(BaseModel):
    custom_prompt: str = Field(default="", max_length=600)


class PublicationLinkRequest(BaseModel):
    platform: str = Field(default="website", max_length=32)
    url: str = Field(min_length=4, max_length=500)
    website_page: str = Field(default="", max_length=500)
    views: int = Field(default=0, ge=0)
    clicks: int = Field(default=0, ge=0)
    engagement: int = Field(default=0, ge=0)
    notes: str = Field(default="", max_length=200)


class PublicationMetricsPatch(BaseModel):
    url: str | None = Field(default=None, max_length=500)
    views: int | None = Field(default=None, ge=0)
    clicks: int | None = Field(default=None, ge=0)
    engagement: int | None = Field(default=None, ge=0)
    notes: str | None = Field(default=None, max_length=200)


@router.get("/projects")
def list_video_projects(
    request: Request,
    company_id: str = Query(default="", max_length=80),
) -> dict[str, Any]:
    svc = _svc(request)
    items = svc.list_projects(LOCAL_OWNER_ID, company_id=company_id)
    summary = svc.get_attribution_summary(LOCAL_OWNER_ID)
    return {"items": items, "count": len(items), "summary": summary}


@router.get("/attribution/summary")
def video_attribution_summary(request: Request) -> dict[str, Any]:
    return _svc(request).get_attribution_summary(LOCAL_OWNER_ID)


@router.get("/projects/{project_id}")
def get_video_project(project_id: str, request: Request) -> dict[str, Any]:
    proj = _svc(request).get_project(LOCAL_OWNER_ID, project_id)
    if proj is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video project not found.")
    return proj


@router.post("/projects/generate")
def generate_video_project(payload: GenerateVideoRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).generate_project(LOCAL_OWNER_ID, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.patch("/projects/{project_id}/scenes/{scene_index}")
def update_video_scene(
    project_id: str,
    scene_index: int,
    payload: UpdateSceneRequest,
    request: Request,
) -> dict[str, Any]:
    data = payload.model_dump(exclude_none=True)
    resynth = bool(data.pop("resynthesize_audio", True))
    try:
        proj = _svc(request).update_scene(LOCAL_OWNER_ID, project_id, scene_index, data, resynthesize_audio=resynth)
    except IndexError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if proj is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video project not found.")
    return proj


@router.post("/projects/{project_id}/scenes/{scene_index}/regenerate-image")
def regenerate_video_scene_image(
    project_id: str,
    scene_index: int,
    payload: RegenImageRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        proj = _svc(request).regenerate_scene_image(LOCAL_OWNER_ID, project_id, scene_index, payload.custom_prompt)
    except IndexError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if proj is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video project not found.")
    return proj


@router.post("/projects/{project_id}/publications")
def add_video_publication(
    project_id: str,
    payload: PublicationLinkRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        proj = _svc(request).record_publication_link(LOCAL_OWNER_ID, project_id, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if proj is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video project not found.")
    return proj


@router.patch("/projects/{project_id}/publications/{pub_id}")
def patch_video_publication(
    project_id: str,
    pub_id: str,
    payload: PublicationMetricsPatch,
    request: Request,
) -> dict[str, Any]:
    proj = _svc(request).update_publication_metrics(
        LOCAL_OWNER_ID,
        project_id,
        pub_id,
        payload.model_dump(exclude_none=True),
    )
    if proj is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project or publication not found.")
    return proj


@router.delete("/projects/{project_id}/publications/{pub_id}")
def remove_video_publication(project_id: str, pub_id: str, request: Request) -> dict[str, Any]:
    proj = _svc(request).delete_publication_link(LOCAL_OWNER_ID, project_id, pub_id)
    if proj is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video project not found.")
    return proj


@router.get("/projects/{project_id}/srt")
def download_video_srt(project_id: str, request: Request) -> Response:
    srt = _svc(request).get_srt(LOCAL_OWNER_ID, project_id)
    if srt is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video project not found.")
    return Response(
        content=srt,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="marda_{project_id[:8]}.srt"'},
    )


@router.get("/projects/{project_id}/assets/{filename}")
def get_video_studio_asset(project_id: str, filename: str, request: Request) -> FileResponse:
    path = _svc(request).resolve_asset(project_id, filename)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found.")
    ext = path.suffix.lower()
    mime = "image/jpeg" if ext in {".jpg", ".jpeg"} else (
        "audio/mpeg" if ext == ".mp3" else (
            "video/mp4" if ext == ".mp4" else "video/webm"
        )
    )
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "no-store"})


@router.post("/projects/{project_id}/render-mp4")
def render_project_mp4(project_id: str, request: Request) -> dict[str, Any]:
    try:
        proj = _svc(request).render_mp4_server_side(LOCAL_OWNER_ID, project_id, fps=15)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if proj is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video project not found.")
    return proj


@router.post("/projects/{project_id}/video")
async def upload_rendered_video(
    project_id: str,
    request: Request,
    file: UploadFile = File(...),
) -> dict[str, Any]:
    raw = await file.read()
    try:
        proj = _svc(request).save_rendered_video(LOCAL_OWNER_ID, project_id, file.filename or "video.webm", raw)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if proj is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video project not found.")
    return proj


@router.delete("/projects/{project_id}")
def delete_video_project(project_id: str, request: Request) -> dict[str, bool]:
    deleted = _svc(request).delete_project(LOCAL_OWNER_ID, project_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video project not found.")
    return {"ok": True, "deleted": True}
