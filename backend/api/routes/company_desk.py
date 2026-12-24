from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from backend.api.schemas.company_desk import (
    CannedResponseCreateRequest,
    CompanyChannelsRequest,
    CompanyCreateRequest,
    CompanyUpdateRequest,
    CompanyWebsiteConnectionRequest,
    ContactAiSummaryRequest,
    ContactUpdateRequest,
    DeskAiDraftRequest,
    DeskAiTriageRequest,
    DeskChannel,
    DeskConversationUpdateRequest,
    DeskLiveReplyRequest,
    DeskMessageCreateRequest,
    DeskPriority,
    PublicIntakeRequest,
)
from backend.application.chat import LOCAL_OWNER_ID
from backend.security.dependencies import require_session


router = APIRouter(prefix="/api/v1/company-desk", tags=["company-desk"])
authenticated = [Depends(require_session)]


def _svc(request: Request):
    return request.app.state.company_desk_service


# ------------------------------------------------------------------
# Companies & Channel Linking
# ------------------------------------------------------------------
@router.get("/companies", dependencies=authenticated)
def list_companies(request: Request) -> list[dict[str, Any]]:
    return _svc(request).list_companies(LOCAL_OWNER_ID)


@router.post("/companies", status_code=status.HTTP_201_CREATED, dependencies=authenticated)
def create_company(payload: CompanyCreateRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).create_company(LOCAL_OWNER_ID, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.patch("/companies/{company_id}", dependencies=authenticated)
def update_company(company_id: str, payload: CompanyUpdateRequest, request: Request) -> dict[str, Any]:
    try:
        comp = _svc(request).update_company(LOCAL_OWNER_ID, company_id, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    if comp is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
    return comp


@router.delete("/companies/{company_id}", dependencies=authenticated)
def delete_company(company_id: str, request: Request) -> dict[str, bool]:
    if not _svc(request).delete_company(LOCAL_OWNER_ID, company_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
    return {"deleted": True}


@router.post("/companies/{company_id}/website-connection", dependencies=authenticated)
def set_company_website_connection(
    company_id: str,
    payload: CompanyWebsiteConnectionRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        comp = _svc(request).set_website_connection(
            LOCAL_OWNER_ID,
            company_id,
            action=payload.action,
            website_url=payload.website_url,
            clear_url=payload.clear_url,
            rotate_token=payload.rotate_token,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    if comp is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
    return comp


@router.delete("/companies/{company_id}/website-checks", dependencies=authenticated)
def clear_company_website_checks(company_id: str, request: Request) -> dict[str, int]:
    comp = _svc(request).get_company(LOCAL_OWNER_ID, company_id)
    if comp is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
    return {"cleared": _svc(request).clear_website_checks(LOCAL_OWNER_ID, company_id)}


@router.post("/conversations/clear", dependencies=authenticated)
def clear_conversations(
    request: Request,
    company_id: str | None = None,
    resolved_only: bool = True,
) -> dict[str, int]:
    cleared = _svc(request).clear_conversations(
        LOCAL_OWNER_ID,
        company_id=company_id or None,
        resolved_only=resolved_only,
    )
    return {"cleared": cleared}


@router.delete("/conversations/{conversation_id}", dependencies=authenticated)
def delete_conversation(conversation_id: str, request: Request) -> dict[str, bool]:
    if not _svc(request).delete_conversation(LOCAL_OWNER_ID, conversation_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    return {"deleted": True}


@router.delete("/contacts/{contact_id}", dependencies=authenticated)
def delete_contact(contact_id: str, request: Request) -> dict[str, bool]:
    if not _svc(request).delete_contact(LOCAL_OWNER_ID, contact_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Contact not found.")
    return {"deleted": True}


@router.put("/companies/{company_id}/channels", dependencies=authenticated)
def set_company_channels(company_id: str, payload: CompanyChannelsRequest, request: Request) -> dict[str, Any]:
    svc = _svc(request)
    comp = svc.set_company_channels(LOCAL_OWNER_ID, company_id, payload.social_account_ids)
    if comp is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
    sync_res = svc.sync_linked_channels(LOCAL_OWNER_ID, company_id=company_id)
    out = svc.get_company(LOCAL_OWNER_ID, company_id) or comp
    out["synced_imported"] = int(sync_res.get("imported") or 0)
    return out


@router.post("/sync-channels", dependencies=authenticated)
def sync_all_linked_channels(request: Request, company_id: str | None = None) -> dict[str, Any]:
    return _svc(request).sync_linked_channels(LOCAL_OWNER_ID, company_id=company_id or None)


@router.post("/companies/{company_id}/sync-channels", dependencies=authenticated)
def sync_company_linked_channels(company_id: str, request: Request) -> dict[str, Any]:
    comp = _svc(request).get_company(LOCAL_OWNER_ID, company_id)
    if comp is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
    return _svc(request).sync_linked_channels(LOCAL_OWNER_ID, company_id=company_id)


@router.post("/companies/{company_id}/check-website", dependencies=authenticated)
def check_company_website(company_id: str, request: Request) -> dict[str, Any]:
    try:
        res = _svc(request).check_company_website(LOCAL_OWNER_ID, company_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
    return res


@router.post("/companies/{company_id}/analyze", dependencies=authenticated)
def analyze_company(company_id: str, request: Request) -> dict[str, Any]:
    res = _svc(request).analyze_company(
        LOCAL_OWNER_ID,
        company_id,
        gemini_agent=getattr(request.app.state, "gemini_agent", None),
    )
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found.")
    return res


# ------------------------------------------------------------------
# Omnichannel Desk Conversations, Messages & AI Draft
# ------------------------------------------------------------------
@router.get("/conversations", dependencies=authenticated)
def list_conversations(
    request: Request,
    company_id: str | None = None,
    conv_status: str | None = Query(default=None, alias="status"),
    channel: DeskChannel | None = None,
    priority: DeskPriority | None = None,
    label: str | None = None,
    query: str | None = None,
    limit: int = Query(default=80, ge=1, le=200),
) -> list[dict[str, Any]]:
    return _svc(request).list_conversations(
        LOCAL_OWNER_ID,
        company_id=company_id,
        status=conv_status,
        channel=channel,
        priority=priority,
        label=label,
        query=query,
        limit=limit,
    )


@router.get("/conversations/{conversation_id}", dependencies=authenticated)
def get_conversation_detail(conversation_id: str, request: Request) -> dict[str, Any]:
    detail = _svc(request).get_conversation_detail(LOCAL_OWNER_ID, conversation_id)
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    return detail


@router.patch("/conversations/{conversation_id}", dependencies=authenticated)
def update_conversation(conversation_id: str, payload: DeskConversationUpdateRequest, request: Request) -> dict[str, Any]:
    detail = _svc(request).update_conversation(LOCAL_OWNER_ID, conversation_id, **payload.model_dump())
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    return detail


@router.post("/conversations/{conversation_id}/messages", status_code=status.HTTP_201_CREATED, dependencies=authenticated)
def add_conversation_message(conversation_id: str, payload: DeskMessageCreateRequest, request: Request) -> dict[str, Any]:
    detail = _svc(request).add_message(
        LOCAL_OWNER_ID,
        conversation_id,
        body=payload.body,
        is_private=payload.is_private,
        sender_name=payload.sender_name,
    )
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    return detail


@router.post("/conversations/{conversation_id}/send-live", dependencies=authenticated)
def send_live_conversation_reply(
    conversation_id: str,
    payload: DeskLiveReplyRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        res = _svc(request).send_live_reply(
            LOCAL_OWNER_ID,
            conversation_id,
            body=payload.body,
            approved=payload.approved,
            sender_name=payload.sender_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    return res


@router.post("/conversations/{conversation_id}/ai-draft", dependencies=authenticated)
def ai_draft_conversation_reply(conversation_id: str, payload: DeskAiDraftRequest, request: Request) -> dict[str, Any]:
    res = _svc(request).ai_draft_reply(
        LOCAL_OWNER_ID,
        conversation_id,
        style=payload.style,
        gemini_agent=getattr(request.app.state, "gemini_agent", None),
    )
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    return res


@router.post("/conversations/{conversation_id}/ai-triage", dependencies=authenticated)
def ai_triage_conversation(conversation_id: str, payload: DeskAiTriageRequest, request: Request) -> dict[str, Any]:
    res = _svc(request).ai_triage_conversation(
        LOCAL_OWNER_ID,
        conversation_id,
        apply_changes=payload.apply_changes,
        gemini_agent=getattr(request.app.state, "gemini_agent", None),
    )
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    return res


# ------------------------------------------------------------------
# Contacts & Canned Responses
# ------------------------------------------------------------------
@router.get("/contacts", dependencies=authenticated)
def list_contacts(request: Request, company_id: str | None = None, query: str | None = None) -> list[dict[str, Any]]:
    return _svc(request).list_contacts(LOCAL_OWNER_ID, company_id=company_id, query=query)


@router.patch("/contacts/{contact_id}", dependencies=authenticated)
def update_contact(contact_id: str, payload: ContactUpdateRequest, request: Request) -> dict[str, Any]:
    updated = _svc(request).update_contact(LOCAL_OWNER_ID, contact_id, **payload.model_dump())
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Contact not found.")
    return updated


@router.post("/contacts/{contact_id}/ai-summary", dependencies=authenticated)
def ai_summarize_contact(contact_id: str, payload: ContactAiSummaryRequest, request: Request) -> dict[str, Any]:
    res = _svc(request).ai_summarize_contact(
        LOCAL_OWNER_ID,
        contact_id,
        save_to_notes=payload.save_to_notes,
        gemini_agent=getattr(request.app.state, "gemini_agent", None),
    )
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Contact not found.")
    return res


@router.get("/canned-responses", dependencies=authenticated)
def list_canned_responses(request: Request, company_id: str | None = None) -> list[dict[str, Any]]:
    return _svc(request).list_canned_responses(LOCAL_OWNER_ID, company_id=company_id)


@router.post("/canned-responses", status_code=status.HTTP_201_CREATED, dependencies=authenticated)
def create_canned_response(payload: CannedResponseCreateRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).create_canned_response(LOCAL_OWNER_ID, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.delete("/canned-responses/{response_id}", dependencies=authenticated)
def delete_canned_response(response_id: str, request: Request) -> dict[str, bool]:
    if not _svc(request).delete_canned_response(LOCAL_OWNER_ID, response_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Canned response not found.")
    return {"deleted": True}


# ------------------------------------------------------------------
# Public Token-Gated Website Widget Script & Intake
# ------------------------------------------------------------------
@router.get("/widget/{widget_token}.js", include_in_schema=False)
def get_widget_script(widget_token: str, request: Request) -> Response:
    base_url = str(request.base_url).rstrip("/")
    js = _svc(request).render_widget_script(widget_token, base_url)
    if js is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Widget not found.")
    return Response(content=js, media_type="application/javascript")


@router.options("/public/intake/{widget_token}", include_in_schema=False)
def public_intake_options() -> Response:
    return Response(
        status_code=204,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        },
    )


@router.post("/public/intake/{widget_token}", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def public_intake(widget_token: str, payload: PublicIntakeRequest, request: Request, response: Response) -> dict[str, Any]:
    response.headers["Access-Control-Allow-Origin"] = "*"
    try:
        return _svc(request).ingest_public_message(widget_token, **payload.model_dump())
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
