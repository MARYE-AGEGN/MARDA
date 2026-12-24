import logging
from typing import Any, Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse

from backend.api.schemas.social_hub import (
    AiAutoPostRequest,
    ApprovalDecisionRequest,
    AssistantCommandRequest,
    AutomationPolicyRequest,
    ConnectAccessTokenRequest,
    DraftAdaptRequest,
    FollowupReminderRequest,
    ForwardWebsiteRequest,
    InboxItemUpdateRequest,
    InboxReactRequest,
    NotificationPreferencesRequest,
    OAuthAppConfigureRequest,
    OAuthAppResponse,
    OAuthStartRequest,
    OAuthStartResponse,
    OwnerProfileRequest,
    PublicationStageRequest,
    ReportGenerateRequest,
    ResponseDraftCreateRequest,
    ResponseDraftUpdateRequest,
    ResponseSendRequest,
    ResponseTransformRequest,
    SocialAccountCreate,
    SocialAccountResponse,
    SocialAuditEventResponse,
    SocialDraftCreate,
    SocialDraftResponse,
    SocialDraftUpdate,
    SocialPlatform,
    SocialPlatformResponse,
    SocialReviewDecision,
    StudioAssistRequest,
    TelegramConnectRequest,
    TelegramPersonal2FARequest,
    TelegramPersonalConfigRequest,
    TelegramPersonalDeleteMessageRequest,
    TelegramPersonalEditMessageRequest,
    TelegramPersonalPhoneStartRequest,
    TelegramPersonalPhoneVerifyRequest,
    WhatsAppConnectRequest,
    WhatsAppQrRequest,
    WhatsAppWebhookConfigRequest,
)
from backend.application.chat import LOCAL_OWNER_ID
from backend.application.reminders import ReminderConflictError
from backend.application.social_hub import (
    SocialHubConflictError,
    SocialHubIntegrationError,
)
from backend.security.dependencies import require_session


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/social-hub", tags=["social-hub"])
authenticated = [Depends(require_session)]


# ------------------------------------------------------------------
# Platforms, OAuth Apps & Account Connection Hub
# ------------------------------------------------------------------


@router.get("/platforms", response_model=list[SocialPlatformResponse], dependencies=authenticated)
def list_platforms(request: Request) -> list[SocialPlatformResponse]:
    platforms = _svc(request).list_platforms()
    return [SocialPlatformResponse(**platform) for platform in platforms]


@router.get("/oauth-apps", response_model=list[OAuthAppResponse], dependencies=authenticated)
def list_oauth_apps(request: Request) -> list[OAuthAppResponse]:
    return [OAuthAppResponse(**app) for app in _svc(request).list_oauth_apps(LOCAL_OWNER_ID)]


@router.put("/oauth-apps/{platform}", response_model=OAuthAppResponse, dependencies=authenticated)
def configure_oauth_app(
    platform: SocialPlatform,
    payload: OAuthAppConfigureRequest,
    request: Request,
) -> OAuthAppResponse:
    try:
        res = _svc(request).configure_oauth_app(
            LOCAL_OWNER_ID,
            platform=platform,
            client_id=payload.client_id,
            client_secret=payload.client_secret.get_secret_value(),
            redirect_uri=payload.redirect_uri,
            scopes=payload.scopes,
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    return OAuthAppResponse(**res)


@router.get("/accounts", response_model=list[SocialAccountResponse], dependencies=authenticated)
def list_accounts(request: Request) -> list[SocialAccountResponse]:
    accounts = _svc(request).list_accounts(LOCAL_OWNER_ID)
    return [SocialAccountResponse(**account) for account in accounts]


@router.post(
    "/accounts",
    response_model=SocialAccountResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=authenticated,
)
def create_account_reference(
    payload: SocialAccountCreate,
    request: Request,
) -> SocialAccountResponse:
    try:
        account = _svc(request).create_account(LOCAL_OWNER_ID, **payload.model_dump())
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return SocialAccountResponse(**account)


@router.get("/accounts/{account_id}", response_model=SocialAccountResponse, dependencies=authenticated)
def get_account(account_id: str, request: Request) -> SocialAccountResponse:
    account = _svc(request).get_account(LOCAL_OWNER_ID, account_id)
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found.")
    return SocialAccountResponse(**account)


@router.get("/accounts/{account_id}/capabilities", dependencies=authenticated)
def get_account_capabilities(account_id: str, request: Request) -> list[dict[str, str]]:
    caps = _svc(request).get_account_capabilities(LOCAL_OWNER_ID, account_id)
    if caps is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found.")
    return caps


@router.post("/oauth/connect", response_model=OAuthStartResponse, dependencies=authenticated)
def start_oauth_connect(
    payload: OAuthStartRequest,
    request: Request,
) -> OAuthStartResponse:
    try:
        res = _svc(request).start_oauth_connect(
            LOCAL_OWNER_ID,
            platform=payload.platform,
            account_id=payload.account_id,
            scopes=payload.scopes,
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return OAuthStartResponse(**res)


@router.get("/oauth/{platform}/callback", include_in_schema=False)
def oauth_callback(
    platform: SocialPlatform,
    request: Request,
    state: str | None = None,
    code: str | None = None,
    error: str | None = None,
) -> Response:
    svc = _svc(request)
    if error:
        if state:
            svc.cancel_oauth_connect(state)
        return RedirectResponse(f"/?social_oauth_result=denied&platform={platform}", status_code=status.HTTP_303_SEE_OTHER)
    if not state or not code:
        return RedirectResponse(f"/?social_oauth_result=failed&platform={platform}", status_code=status.HTTP_303_SEE_OTHER)
    try:
        svc.complete_oauth_callback(platform, state=state, code=code)
    except (SocialHubConflictError, SocialHubIntegrationError) as exc:
        logger.warning("Social OAuth callback failed for %s: %s", platform, exc)
        reason = quote(str(exc)[:180], safe="")
        return RedirectResponse(
            f"/?social_oauth_result=failed&platform={platform}&reason={reason}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(f"/?social_oauth_result=connected&platform={platform}", status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/accounts/telegram/connect",
    response_model=SocialAccountResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=authenticated,
)
def connect_telegram_bot(
    payload: TelegramConnectRequest,
    request: Request,
) -> SocialAccountResponse:
    try:
        acc = _svc(request).connect_telegram_bot(
            LOCAL_OWNER_ID,
            bot_token=payload.bot_token.get_secret_value(),
            default_chat_id=payload.default_chat_id,
            display_name=payload.display_name,
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return SocialAccountResponse(**acc)


@router.post(
    "/accounts/whatsapp/connect",
    response_model=SocialAccountResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=authenticated,
)
def connect_whatsapp_cloud(
    payload: WhatsAppConnectRequest,
    request: Request,
) -> SocialAccountResponse:
    try:
        acc = _svc(request).connect_whatsapp_cloud(
            LOCAL_OWNER_ID,
            access_token=payload.access_token.get_secret_value(),
            phone_number_id=payload.phone_number_id,
            default_recipient=payload.default_recipient,
            display_name=payload.display_name,
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return SocialAccountResponse(**acc)


@router.post("/accounts/{account_id}/verify", dependencies=authenticated)
def verify_account_connection(account_id: str, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).verify_account_connection(LOCAL_OWNER_ID, account_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/accounts/verify-all", dependencies=authenticated)
def verify_all_account_connections(request: Request) -> list[dict[str, Any]]:
    return _svc(request).verify_all_connections(LOCAL_OWNER_ID)


@router.post(
    "/accounts/{platform}/connect-token",
    response_model=SocialAccountResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=authenticated,
)
def connect_with_access_token(
    platform: SocialPlatform,
    payload: ConnectAccessTokenRequest,
    request: Request,
) -> SocialAccountResponse:
    try:
        acc = _svc(request).connect_with_access_token(
            LOCAL_OWNER_ID,
            platform=platform,
            access_token=payload.access_token.get_secret_value(),
            refresh_token=payload.refresh_token.get_secret_value() if payload.refresh_token else "",
            scopes=payload.scopes,
            display_name=payload.display_name,
            external_account_id=payload.external_account_id,
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return SocialAccountResponse(**acc)


@router.get("/telegram/personal/config", dependencies=authenticated)
def get_telegram_personal_config(request: Request) -> dict[str, Any]:
    return _svc(request).get_telegram_personal_config(LOCAL_OWNER_ID)


@router.get("/telegram/personal/state", dependencies=authenticated)
def get_telegram_personal_state(request: Request) -> dict[str, Any]:
    return _svc(request).get_telegram_personal_state(LOCAL_OWNER_ID)


@router.get("/telegram/personal/chats", dependencies=authenticated)
def list_telegram_personal_chats(
    request: Request,
    chat_type: str | None = None,
    unread_only: bool = False,
    search: str = "",
    limit: int = Query(default=40, ge=1, le=100),
) -> list[dict[str, Any]]:
    try:
        return _svc(request).list_telegram_personal_chats(
            LOCAL_OWNER_ID,
            chat_type=chat_type,
            unread_only=unread_only,
            search=search,
            limit=limit,
        )
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get("/telegram/personal/chats/{chat_id}/messages", dependencies=authenticated)
def get_telegram_personal_chat_messages(
    chat_id: str,
    request: Request,
    limit: int = Query(default=30, ge=1, le=100),
) -> dict[str, Any]:
    try:
        return _svc(request).get_telegram_personal_history(LOCAL_OWNER_ID, chat_id, limit=limit)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get("/telegram/personal/search", dependencies=authenticated)
def search_telegram_personal_messages(
    request: Request,
    query: str = "",
    contact_or_chat: str = "",
    chat_id: str | None = None,
    limit: int = Query(default=30, ge=1, le=50),
) -> list[dict[str, Any]]:
    try:
        return _svc(request).search_telegram_personal_messages(
            LOCAL_OWNER_ID,
            query=query,
            contact_or_chat=contact_or_chat,
            chat_id=chat_id,
            limit=limit,
        )
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/telegram/personal/messages/edit", dependencies=authenticated)
def edit_telegram_personal_message(
    payload: TelegramPersonalEditMessageRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return _svc(request).edit_telegram_personal_message(
            LOCAL_OWNER_ID,
            chat_id=payload.chat_id,
            message_id=payload.message_id,
            text=payload.text,
            user_confirmed=payload.user_confirmed,
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/telegram/personal/messages/delete", dependencies=authenticated)
def delete_telegram_personal_messages(
    payload: TelegramPersonalDeleteMessageRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return _svc(request).delete_telegram_personal_messages(
            LOCAL_OWNER_ID,
            chat_id=payload.chat_id,
            message_ids=payload.message_ids,
            revoke=payload.revoke,
            user_confirmed=payload.user_confirmed,
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.put("/telegram/personal/config", dependencies=authenticated)
def save_telegram_personal_config(
    payload: TelegramPersonalConfigRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return _svc(request).save_telegram_personal_config(
            LOCAL_OWNER_ID,
            api_id=payload.api_id,
            api_hash=payload.api_hash.get_secret_value(),
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post("/telegram/personal/qr/start", dependencies=authenticated)
def start_telegram_personal_qr(request: Request) -> dict[str, Any]:
    try:
        return _svc(request).start_telegram_personal_qr(LOCAL_OWNER_ID)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get("/telegram/personal/qr/{login_id}/status", dependencies=authenticated)
def poll_telegram_personal_qr(login_id: str, request: Request) -> dict[str, Any]:
    return _svc(request).poll_telegram_personal_qr(LOCAL_OWNER_ID, login_id)


@router.post("/telegram/personal/phone/start", dependencies=authenticated)
def start_telegram_personal_phone(
    payload: TelegramPersonalPhoneStartRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return _svc(request).start_telegram_personal_phone(LOCAL_OWNER_ID, payload.phone_number)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/telegram/personal/phone/verify", dependencies=authenticated)
def verify_telegram_personal_phone(
    payload: TelegramPersonalPhoneVerifyRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return _svc(request).verify_telegram_personal_phone(
            LOCAL_OWNER_ID,
            login_id=payload.login_id,
            code=payload.code,
            password=payload.password.get_secret_value() if payload.password else "",
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/telegram/personal/2fa", dependencies=authenticated)
def submit_telegram_personal_2fa(
    payload: TelegramPersonal2FARequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return _svc(request).submit_telegram_personal_2fa(
            LOCAL_OWNER_ID,
            login_id=payload.login_id,
            password=payload.password.get_secret_value(),
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/whatsapp/qr", dependencies=authenticated)
def generate_whatsapp_qr(
    payload: WhatsAppQrRequest,
) -> dict[str, Any]:
    from backend.services.social_media.telegram_personal import _render_qr_data_url

    if payload.mode == "web_companion":
        target_url = "https://web.whatsapp.com"
        qr_img = _render_qr_data_url(target_url)
        return {
            "ok": True,
            "mode": "web_companion",
            "target_url": target_url,
            "qr_image_data_url": qr_img,
            "official_api_qr_supported": False,
            "instructions": (
                "Meta does not offer a third-party personal WhatsApp QR API. "
                "Open Official WhatsApp Web or WhatsApp Desktop and scan WhatsApp's own "
                "Linked Devices QR code from your phone (WhatsApp -> Linked Devices -> Link a Device)."
            ),
        }

    digits = "".join(ch for ch in (payload.phone_e164 or "") if ch.isdigit())
    if len(digits) < 7 or len(digits) > 15:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Enter a valid international phone number (7 to 15 digits, e.g. +251911223344).",
        )
    target_url = f"https://wa.me/{digits}"
    text = (payload.prefill_text or "").strip()
    if text:
        target_url = f"{target_url}?text={quote(text)}"
    qr_img = _render_qr_data_url(target_url)
    return {
        "ok": True,
        "mode": "chat",
        "target_url": target_url,
        "qr_image_data_url": qr_img,
        "official_api_qr_supported": False,
        "note": "Official WhatsApp wa.me click-to-chat QR code. Scan with any phone camera or WhatsApp scanner to open the chat.",
    }


@router.get("/webhooks/whatsapp/config", dependencies=authenticated)
def get_whatsapp_webhook_config(request: Request) -> dict[str, Any]:
    return _svc(request).get_whatsapp_webhook_config(LOCAL_OWNER_ID)


@router.put("/webhooks/whatsapp/config", dependencies=authenticated)
def configure_whatsapp_webhook(
    payload: WhatsAppWebhookConfigRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return _svc(request).configure_whatsapp_webhook(
            LOCAL_OWNER_ID,
            verify_token=payload.verify_token.get_secret_value(),
            app_secret=payload.app_secret.get_secret_value() if payload.app_secret else "",
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.get("/webhooks/whatsapp", include_in_schema=False)
def verify_whatsapp_webhook_handshake(
    request: Request,
    mode: str = Query(default="", alias="hub.mode"),
    verify_token: str = Query(default="", alias="hub.verify_token"),
    challenge: str = Query(default="", alias="hub.challenge"),
) -> PlainTextResponse:
    try:
        out = _svc(request).verify_whatsapp_webhook(
            LOCAL_OWNER_ID,
            mode=mode,
            verify_token=verify_token,
            challenge=challenge,
        )
        return PlainTextResponse(content=out, status_code=200)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.post("/webhooks/whatsapp", include_in_schema=False)
async def receive_whatsapp_webhook(request: Request) -> dict[str, Any]:
    raw_body = await request.body()
    sig = request.headers.get("X-Hub-Signature-256", "")
    try:
        return _svc(request).ingest_whatsapp_webhook(
            LOCAL_OWNER_ID,
            raw_body=raw_body,
            signature_header=sig,
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.get("/whatsapp/delivery-status", dependencies=authenticated)
def list_whatsapp_delivery_statuses(
    request: Request,
    limit: int = Query(default=30, ge=1, le=100),
) -> list[dict[str, Any]]:
    return _svc(request).list_whatsapp_delivery_statuses(LOCAL_OWNER_ID, limit=limit)


@router.post("/accounts/gmail/link", response_model=SocialAccountResponse, dependencies=authenticated)
def link_gmail_account(request: Request) -> SocialAccountResponse:
    try:
        acc = _svc(request).connect_gmail_from_service(LOCAL_OWNER_ID)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return SocialAccountResponse(**acc)


@router.post("/accounts/{account_id}/disconnect", response_model=SocialAccountResponse, dependencies=authenticated)
def disconnect_account(
    account_id: str,
    request: Request,
    confirmed: bool = Query(...),
) -> SocialAccountResponse:
    if not confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation is required to disconnect an account.",
        )
    acc = _svc(request).disconnect_account(LOCAL_OWNER_ID, account_id)
    if acc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found.")
    return SocialAccountResponse(**acc)


@router.post("/accounts/{account_id}/logout", response_model=SocialAccountResponse, dependencies=authenticated)
def logout_account_session(
    account_id: str,
    request: Request,
    confirmed: bool = Query(default=True),
) -> SocialAccountResponse:
    if not confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation is required to log out of an account session.",
        )
    acc = _svc(request).disconnect_account(LOCAL_OWNER_ID, account_id)
    if acc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found.")
    return SocialAccountResponse(**acc)


@router.post("/accounts/{account_id}/reconnect", response_model=OAuthStartResponse, dependencies=authenticated)
def reconnect_account(account_id: str, request: Request) -> OAuthStartResponse:
    acc = _svc(request).get_account(LOCAL_OWNER_ID, account_id)
    if acc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found.")
    try:
        res = _svc(request).start_oauth_connect(
            LOCAL_OWNER_ID,
            platform=str(acc["platform"]),
            account_id=account_id,
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return OAuthStartResponse(**res)


@router.post("/accounts/{account_id}/refresh-permissions", response_model=SocialAccountResponse, dependencies=authenticated)
def refresh_account_permissions(account_id: str, request: Request) -> SocialAccountResponse:
    acc = _svc(request).refresh_account_capabilities(LOCAL_OWNER_ID, account_id)
    if acc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found.")
    return SocialAccountResponse(**acc)


@router.post("/accounts/{account_id}/sync", dependencies=authenticated)
def sync_account(account_id: str, request: Request) -> dict[str, object]:
    try:
        return _svc(request).sync_account(LOCAL_OWNER_ID, account_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/sync-all", dependencies=authenticated)
def sync_all_accounts(request: Request) -> list[dict[str, object]]:
    return _svc(request).sync_all_accounts(LOCAL_OWNER_ID)


@router.delete(
    "/accounts/{account_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    dependencies=authenticated,
)
def delete_account_reference(
    account_id: str,
    request: Request,
    confirmed: bool = Query(...),
) -> Response:
    if not confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation is required to remove an account reference.",
        )
    deleted = _svc(request).delete_account(LOCAL_OWNER_ID, account_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account reference not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------------
# Unified Dashboard & Chronological Activity Feed
# ------------------------------------------------------------------


@router.get("/dashboard", dependencies=authenticated)
def get_dashboard(request: Request) -> dict[str, object]:
    return _svc(request).get_dashboard_overview(LOCAL_OWNER_ID)


@router.get("/channel-activity", dependencies=authenticated)
def get_channel_activity(
    request: Request,
    platform: SocialPlatform | None = None,
    account_id: str | None = None,
    sync_first: bool = False,
) -> dict[str, Any]:
    return _svc(request).get_channel_activity(
        LOCAL_OWNER_ID,
        platform=platform,
        account_id=account_id,
        sync_first=sync_first,
    )


@router.get("/digest", dependencies=authenticated)
def get_communication_digest(
    request: Request,
    period: Literal["morning", "day_long", "all_unread"] = "morning",
    platform: SocialPlatform | None = None,
    account_id: str | None = None,
    sync_first: bool = False,
) -> dict[str, Any]:
    tz_name = "UTC"
    if hasattr(request.app.state, "settings_store"):
        tz_name = request.app.state.settings_store.get(LOCAL_OWNER_ID, "timezone") or "UTC"
    return _svc(request).get_communication_digest(
        LOCAL_OWNER_ID,
        period=period,
        platform=platform,
        account_id=account_id,
        sync_first=sync_first,
        tz_name=tz_name,
    )


@router.get("/activity", dependencies=authenticated)
def get_activity_feed(
    request: Request,
    platform: SocialPlatform | None = None,
    account_id: str | None = None,
    activity_type: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    is_read: bool | None = None,
    priority: str | None = None,
    requires_response: bool | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, object]]:
    return _svc(request).get_activity_feed(
        LOCAL_OWNER_ID,
        platform=platform,
        account_id=account_id,
        activity_type=activity_type,
        date_from=date_from,
        date_to=date_to,
        is_read=is_read,
        priority=priority,
        requires_response=requires_response,
        limit=limit,
    )


# ------------------------------------------------------------------
# Unified Inbox & AI Response Assistant
# ------------------------------------------------------------------


@router.get("/inbox", dependencies=authenticated)
def list_inbox(
    request: Request,
    platform: SocialPlatform | None = None,
    account_id: str | None = None,
    item_type: str | None = None,
    filter_tag: str | None = None,
    unread: bool | None = None,
    unanswered: bool | None = None,
    priority: str | None = None,
    search: str | None = None,
    limit: int = Query(default=100, ge=1, le=200),
) -> list[dict[str, Any]]:
    return _svc(request).list_inbox(
        LOCAL_OWNER_ID,
        platform=platform,
        account_id=account_id,
        item_type=item_type,
        filter_tag=filter_tag,
        unread=unread,
        unanswered=unanswered,
        priority=priority,
        search=search,
        limit=limit,
    )


@router.get("/inbox/{item_id}", dependencies=authenticated)
def get_inbox_item(item_id: str, request: Request) -> dict[str, Any]:
    item = _svc(request).get_inbox_item(LOCAL_OWNER_ID, item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inbox item not found.")
    return item


@router.get("/inbox/{item_id}/thread", dependencies=authenticated)
def get_inbox_item_thread(item_id: str, request: Request) -> dict[str, Any]:
    try:
        thread = _svc(request).get_gmail_thread(LOCAL_OWNER_ID, item_id)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    if thread is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inbox item not found.")
    return thread


@router.patch("/inbox/{item_id}", dependencies=authenticated)
def update_inbox_item(
    item_id: str,
    payload: InboxItemUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        item = _svc(request).update_inbox_item(LOCAL_OWNER_ID, item_id, payload.model_dump(exclude_unset=True))
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inbox item not found.")
    return item


@router.post("/inbox/{item_id}/react", dependencies=authenticated)
def react_to_inbox_item(
    item_id: str,
    payload: InboxReactRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        item = _svc(request).react_to_inbox_item(LOCAL_OWNER_ID, item_id, reaction=payload.reaction)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inbox item not found.")
    return item


@router.post("/inbox/{item_id}/analyze", dependencies=authenticated)
def analyze_inbox_item(item_id: str, request: Request) -> dict[str, Any]:
    item = _svc(request).analyze_inbox_item(LOCAL_OWNER_ID, item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inbox item not found.")
    return item


@router.post("/inbox/{item_id}/responses", status_code=status.HTTP_201_CREATED, dependencies=authenticated)
def create_response_draft(
    item_id: str,
    payload: ResponseDraftCreateRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return _svc(request).create_response_draft(
            LOCAL_OWNER_ID,
            item_id,
            style=payload.style,
            reply_mode=payload.reply_mode,
            custom_text=payload.custom_text,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.patch("/responses/{response_id}", dependencies=authenticated)
def update_response_draft(
    response_id: str,
    payload: ResponseDraftUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        res = _svc(request).update_response_draft(
            LOCAL_OWNER_ID,
            response_id,
            edited_content=payload.edited_content,
            style=payload.style,
            reply_mode=payload.reply_mode,
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Response draft not found.")
    return res


@router.post("/responses/{response_id}/transform", dependencies=authenticated)
def transform_response_draft(
    response_id: str,
    payload: ResponseTransformRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        res = _svc(request).transform_response_draft(
            LOCAL_OWNER_ID,
            response_id,
            action=payload.action,
            style=payload.style,
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Response draft not found.")
    return res


@router.get("/responses", dependencies=authenticated)
def list_response_drafts(
    request: Request,
    status_filter: str | None = Query(default=None, alias="status"),
    platform: SocialPlatform | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, Any]]:
    return _svc(request).list_response_drafts(
        LOCAL_OWNER_ID,
        status=status_filter,
        platform=platform,
        limit=limit,
    )


@router.post("/responses/{response_id}/request-approval", dependencies=authenticated)
def request_response_approval(response_id: str, request: Request) -> dict[str, Any]:
    try:
        res = _svc(request).request_response_approval(LOCAL_OWNER_ID, response_id)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Response draft not found.")
    return res


@router.post("/responses/{response_id}/decision", dependencies=authenticated)
def decide_response_approval(
    response_id: str,
    payload: ApprovalDecisionRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        res = _svc(request).decide_response_approval(LOCAL_OWNER_ID, response_id, decision=payload.decision)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Response draft not found.")
    return res


@router.post("/responses/{response_id}/send", dependencies=authenticated)
def send_approved_response(
    response_id: str,
    request: Request,
    payload: ResponseSendRequest | None = None,
) -> dict[str, Any]:
    try:
        res = _svc(request).send_approved_response(
            LOCAL_OWNER_ID,
            response_id,
            approve_now=bool(payload and payload.approve_now),
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Response draft not found.")
    return res


@router.post("/inbox/{item_id}/ai-assess", dependencies=authenticated)
def ai_assess_inbox_item(
    item_id: str,
    request: Request,
    style: str = Query(default="professional"),
) -> dict[str, Any]:
    ga = getattr(request.app.state, "gemini_agent", None)
    res = _svc(request).ai_assess_inbox_item(
        LOCAL_OWNER_ID,
        item_id,
        gemini_agent=ga,
        style=style,
    )
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inbox item not found.")
    return res


@router.post("/inbox/{item_id}/followup-reminder", status_code=status.HTTP_201_CREATED, dependencies=authenticated)
def create_followup_reminder(
    item_id: str,
    payload: FollowupReminderRequest,
    request: Request,
) -> dict[str, object]:
    try:
        return _svc(request).create_followup_reminder(
            LOCAL_OWNER_ID,
            item_id,
            scheduled_at=payload.scheduled_at,
            timezone_name=payload.timezone_name,
            title=payload.title,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (SocialHubConflictError, ReminderConflictError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


# ------------------------------------------------------------------
# Content Studio: Drafts, Versions, Validation, Previews, AI Assist
# ------------------------------------------------------------------


@router.get("/drafts", response_model=list[SocialDraftResponse], dependencies=authenticated)
def list_drafts(request: Request) -> list[SocialDraftResponse]:
    drafts = _svc(request).list_drafts(LOCAL_OWNER_ID)
    return [SocialDraftResponse(**draft) for draft in drafts]


@router.post(
    "/drafts",
    response_model=SocialDraftResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=authenticated,
)
def create_draft(
    payload: SocialDraftCreate,
    request: Request,
) -> SocialDraftResponse:
    draft = _svc(request).create_draft(LOCAL_OWNER_ID, **payload.model_dump())
    return SocialDraftResponse(**draft)


@router.get("/drafts/{draft_id}", response_model=SocialDraftResponse, dependencies=authenticated)
def get_draft(draft_id: UUID, request: Request) -> SocialDraftResponse:
    draft = _svc(request).get_draft(LOCAL_OWNER_ID, str(draft_id))
    if draft is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Social draft not found.")
    return SocialDraftResponse(**draft)


@router.patch("/drafts/{draft_id}", response_model=SocialDraftResponse, dependencies=authenticated)
def update_draft(
    draft_id: UUID,
    payload: SocialDraftUpdate,
    request: Request,
) -> SocialDraftResponse:
    updates = payload.model_dump(exclude_unset=True)
    if not updates or any(value is None for value in updates.values()):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide at least one draft field with a non-null value.",
        )
    try:
        draft = _svc(request).update_draft(LOCAL_OWNER_ID, str(draft_id), updates)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if draft is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Social draft not found.")
    return SocialDraftResponse(**draft)


@router.delete(
    "/drafts/{draft_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    dependencies=authenticated,
)
def delete_draft(
    draft_id: UUID,
    request: Request,
    confirmed: bool = Query(...),
) -> Response:
    if not confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation is required to delete a social draft.",
        )
    deleted = _svc(request).delete_draft(LOCAL_OWNER_ID, str(draft_id))
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Social draft not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/drafts/{draft_id}/versions", dependencies=authenticated)
def list_draft_versions(draft_id: UUID, request: Request) -> list[dict[str, Any]]:
    return _svc(request).list_draft_versions(LOCAL_OWNER_ID, str(draft_id))


@router.post("/drafts/{draft_id}/validate", dependencies=authenticated)
def validate_draft(
    draft_id: UUID,
    request: Request,
    platform: SocialPlatform | None = None,
) -> dict[str, object]:
    res = _svc(request).validate_draft_for_platform(LOCAL_OWNER_ID, str(draft_id), platform=platform)
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Social draft not found.")
    return res


@router.post("/drafts/{draft_id}/preview", dependencies=authenticated)
def preview_draft(
    draft_id: UUID,
    request: Request,
    payload: DraftAdaptRequest | None = None,
) -> dict[str, Any]:
    res = _svc(request).preview_draft(
        LOCAL_OWNER_ID,
        str(draft_id),
        platforms=list(payload.target_platforms) if payload else None,
    )
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Social draft not found.")
    return res


@router.post("/drafts/{draft_id}/adapt", dependencies=authenticated)
def adapt_draft(
    draft_id: UUID,
    payload: DraftAdaptRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return _svc(request).adapt_draft_for_platforms(
            LOCAL_OWNER_ID,
            str(draft_id),
            list(payload.target_platforms),
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/studio/assist", dependencies=authenticated)
def studio_assist(payload: StudioAssistRequest, request: Request) -> dict[str, Any]:
    return _svc(request).assist_content(
        LOCAL_OWNER_ID,
        **payload.model_dump(),
        gemini_agent=getattr(request.app.state, "gemini_agent", None),
    )


@router.post("/studio/ai-auto-post", status_code=status.HTTP_201_CREATED, dependencies=authenticated)
def ai_auto_post(payload: AiAutoPostRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).ai_generate_and_stage_post(
            LOCAL_OWNER_ID,
            topic=payload.topic,
            tone=payload.tone,
            account_ids=payload.account_ids,
            scheduled_at=payload.scheduled_at,
            timezone_name=payload.timezone,
            source_note_id=payload.source_note_id,
            media=payload.media,
            link_url=payload.link_url,
            adapt_per_platform=payload.adapt_per_platform,
            gemini_agent=getattr(request.app.state, "gemini_agent", None),
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.post(
    "/drafts/{draft_id}/request-review",
    response_model=SocialDraftResponse,
    dependencies=authenticated,
)
def request_draft_review(draft_id: UUID, request: Request) -> SocialDraftResponse:
    try:
        draft = _svc(request).request_review(LOCAL_OWNER_ID, str(draft_id))
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if draft is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Social draft not found.")
    return SocialDraftResponse(**draft)


@router.post(
    "/drafts/{draft_id}/decision",
    response_model=SocialDraftResponse,
    dependencies=authenticated,
)
def decide_draft_review(
    draft_id: UUID,
    payload: SocialReviewDecision,
    request: Request,
) -> SocialDraftResponse:
    try:
        draft = _svc(request).decide_review(
            LOCAL_OWNER_ID,
            str(draft_id),
            str(payload.approval_id),
            decision=payload.decision,
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if draft is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pending draft review not found.")
    return SocialDraftResponse(**draft)


# ------------------------------------------------------------------
# Multi-Platform Publishing & Calendar
# ------------------------------------------------------------------


@router.get("/publications", dependencies=authenticated)
def list_publications(
    request: Request,
    pub_status: str | None = Query(default=None, alias="status"),
    platform: SocialPlatform | None = None,
) -> list[dict[str, Any]]:
    return _svc(request).list_publications(LOCAL_OWNER_ID, status=pub_status, platform=platform)


@router.post("/publications", status_code=status.HTTP_201_CREATED, dependencies=authenticated)
def stage_publication(payload: PublicationStageRequest, request: Request) -> list[dict[str, Any]]:
    try:
        return _svc(request).stage_publication(
            LOCAL_OWNER_ID,
            account_ids=payload.account_ids,
            draft_id=payload.draft_id,
            title=payload.title,
            content=payload.content,
            media=payload.media,
            hashtags=payload.hashtags,
            mentions=payload.mentions,
            link_url=payload.link_url,
            scheduled_at=payload.scheduled_at,
            timezone_name=payload.timezone,
            adapt_per_platform=payload.adapt_per_platform,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post("/publications/{publication_id}/decision", dependencies=authenticated)
def decide_publication(
    publication_id: str,
    payload: ApprovalDecisionRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        pub = _svc(request).decide_publication(LOCAL_OWNER_ID, publication_id, decision=payload.decision)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if pub is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Publication not found.")
    return pub


@router.post("/publications/{publication_id}/approve-and-publish", dependencies=authenticated)
def approve_and_publish_publication(publication_id: str, request: Request) -> dict[str, Any]:
    try:
        pub = _svc(request).approve_and_publish(LOCAL_OWNER_ID, publication_id)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    if pub is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Publication not found.")
    return pub


@router.post("/publications/{publication_id}/publish", dependencies=authenticated)
def execute_publication(publication_id: str, request: Request) -> dict[str, Any]:
    try:
        pub = _svc(request).execute_publication(LOCAL_OWNER_ID, publication_id)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SocialHubIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    if pub is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Publication not found.")
    return pub


@router.post("/publications/{publication_id}/cancel", dependencies=authenticated)
def cancel_publication(publication_id: str, request: Request) -> dict[str, Any]:
    try:
        pub = _svc(request).cancel_publication(LOCAL_OWNER_ID, publication_id)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if pub is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Publication not found.")
    return pub


@router.get("/calendar", dependencies=authenticated)
def get_calendar(
    request: Request,
    view: str = Query(default="weekly", pattern="^(daily|weekly|monthly)$"),
    anchor_date: str | None = None,
) -> dict[str, Any]:
    return _svc(request).get_calendar_view(LOCAL_OWNER_ID, view=view, anchor_date=anchor_date)


# ------------------------------------------------------------------
# Analytics, Audience Insights, Notifications, Reports, Automation & AI Manager
# ------------------------------------------------------------------


@router.get("/analytics/overview", dependencies=authenticated)
def analytics_overview(
    request: Request,
    platform: SocialPlatform | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    return _svc(request).get_analytics_overview(LOCAL_OWNER_ID, platform=platform, account_id=account_id)


@router.get("/analytics/ai-analysis", dependencies=authenticated)
def analytics_ai_analysis(
    request: Request,
    platform: SocialPlatform | None = None,
) -> dict[str, Any]:
    return _svc(request).get_ai_performance_analysis(LOCAL_OWNER_ID, platform=platform)


@router.get("/audience-insights", dependencies=authenticated)
def list_audience_insights(
    request: Request,
    limit: int = Query(default=30, ge=1, le=100),
) -> list[dict[str, Any]]:
    return _svc(request).list_audience_insights(LOCAL_OWNER_ID, limit=limit)


@router.post("/audience-insights/generate", dependencies=authenticated)
def generate_audience_insights(
    request: Request,
    platform: SocialPlatform | None = None,
) -> list[dict[str, Any]]:
    return _svc(request).generate_audience_insights(LOCAL_OWNER_ID, platform=platform)


@router.get("/notifications", dependencies=authenticated)
def list_notifications(
    request: Request,
    unread_only: bool = False,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, Any]]:
    return _svc(request).list_notifications(LOCAL_OWNER_ID, unread_only=unread_only, limit=limit)


@router.post("/notifications/{notification_id}/read", dependencies=authenticated)
def mark_notification_read(notification_id: str, request: Request) -> dict[str, bool]:
    ok = _svc(request).mark_notification_read(LOCAL_OWNER_ID, notification_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found.")
    return {"read": True}


@router.post("/notifications/read-all", dependencies=authenticated)
def mark_all_notifications_read(request: Request) -> dict[str, int]:
    count = _svc(request).mark_all_notifications_read(LOCAL_OWNER_ID)
    return {"marked_read": count}


@router.get("/notifications/preferences", dependencies=authenticated)
def get_notification_preferences(request: Request) -> dict[str, Any]:
    return _svc(request).get_notification_preferences(LOCAL_OWNER_ID)


@router.put("/notifications/preferences", dependencies=authenticated)
def update_notification_preferences(
    payload: NotificationPreferencesRequest,
    request: Request,
) -> dict[str, Any]:
    return _svc(request).update_notification_preferences(
        LOCAL_OWNER_ID,
        payload.model_dump(exclude_unset=True),
    )


@router.get("/reports", dependencies=authenticated)
def list_reports(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
) -> list[dict[str, Any]]:
    return _svc(request).list_reports(LOCAL_OWNER_ID, limit=limit)


@router.post("/reports/generate", status_code=status.HTTP_201_CREATED, dependencies=authenticated)
def generate_report(payload: ReportGenerateRequest, request: Request) -> dict[str, Any]:
    return _svc(request).generate_report(
        LOCAL_OWNER_ID,
        period_type=payload.period_type,
        date_from=payload.date_from,
        date_to=payload.date_to,
    )


@router.get("/reports/{report_id}", dependencies=authenticated)
def get_report(report_id: str, request: Request) -> dict[str, Any]:
    rep = _svc(request).get_report(LOCAL_OWNER_ID, report_id)
    if rep is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found.")
    return rep


@router.get("/reports/{report_id}/export", dependencies=authenticated)
def export_report(
    report_id: str,
    request: Request,
    format: str = Query(default="csv", pattern="^(pdf|csv|xlsx|excel)$"),
) -> Response:
    try:
        exported = _svc(request).export_report(LOCAL_OWNER_ID, report_id, format)
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    if exported is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found.")
    data, media_type, filename = exported
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/automation-policies", dependencies=authenticated)
def list_automation_policies(request: Request) -> list[dict[str, Any]]:
    return _svc(request).list_automation_policies(LOCAL_OWNER_ID)


@router.put("/automation-policies", dependencies=authenticated)
def upsert_automation_policy(
    payload: AutomationPolicyRequest,
    request: Request,
) -> dict[str, Any]:
    return _svc(request).upsert_automation_policy(LOCAL_OWNER_ID, **payload.model_dump())


@router.post("/automation-policies/{policy_id}/revoke", dependencies=authenticated)
def revoke_automation_policy(policy_id: str, request: Request) -> dict[str, bool]:
    ok = _svc(request).revoke_automation_policy(LOCAL_OWNER_ID, policy_id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Automation policy not found.")
    return {"revoked": True}


@router.get("/owner-profile", dependencies=authenticated)
def get_owner_profile(request: Request) -> dict[str, Any]:
    return _svc(request).get_owner_profile(LOCAL_OWNER_ID)


@router.put("/owner-profile", dependencies=authenticated)
def update_owner_profile(payload: OwnerProfileRequest, request: Request) -> dict[str, Any]:
    return _svc(request).update_owner_profile(LOCAL_OWNER_ID, **payload.model_dump())


@router.post("/inbox/clear", dependencies=authenticated)
def clear_social_inbox(request: Request, scope: str = "read_or_archived") -> dict[str, int]:
    safe_scope = "all" if scope == "all" else "read_or_archived"
    return {"cleared": _svc(request).clear_inbox_history(LOCAL_OWNER_ID, scope=safe_scope)}


@router.post("/publications/clear-history", dependencies=authenticated)
def clear_social_publications_history(request: Request) -> dict[str, int]:
    return {"cleared": _svc(request).clear_publication_history(LOCAL_OWNER_ID)}


@router.post("/reports/clear", dependencies=authenticated)
def clear_social_reports(request: Request) -> dict[str, int]:
    return {"cleared": _svc(request).clear_reports(LOCAL_OWNER_ID)}


@router.post("/audit-log/clear", dependencies=authenticated)
def clear_social_audit_log(request: Request) -> dict[str, int]:
    return {"cleared": _svc(request).clear_audit_log(LOCAL_OWNER_ID)}


@router.post("/assistant/command", dependencies=authenticated)
def assistant_command(payload: AssistantCommandRequest, request: Request) -> dict[str, Any]:
    svc = _svc(request)
    ga = getattr(request.app.state, "gemini_agent", None)
    if ga is not None and hasattr(ga, "is_configured") and ga.is_configured():
        try:
            g_res = ga.run(
                LOCAL_OWNER_ID,
                payload.command,
                conversation_id="social-hub",
                channel="social_hub",
                active_section="social",
            )
            accounts = svc.list_accounts(LOCAL_OWNER_ID)
            return {
                "command": payload.command,
                "summary": str(g_res.get("reply") or ""),
                "gemini_powered": True,
                "model": g_res.get("model"),
                "verified": bool(g_res.get("verified")),
                "tool_calls": g_res.get("tool_calls") or [],
                "tool_results": g_res.get("tool_results") or [],
                "sync_hints": g_res.get("sync_hints") or {},
                "accounts_checked": [
                    f"{a['platform']}:{a['display_name']} ({a['connection_status']})"
                    for a in accounts
                ],
                "actions_performed": [
                    f"Executed {tc.get('name')}"
                    for tc in (g_res.get("tool_calls") or [])
                    if isinstance(tc, dict) and tc.get("name")
                ],
                "pending_items": [],
                "limitations": [],
                "retrieved": g_res.get("data") or {},
            }
        except Exception:
            logger.debug("Gemini Social Hub command fell back to deterministic manager.", exc_info=True)
    return svc.execute_manager_command(LOCAL_OWNER_ID, payload.command)


@router.post("/media/upload", status_code=status.HTTP_201_CREATED, dependencies=authenticated)
async def upload_social_media(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    raw = await file.read()
    try:
        return _svc(request).save_uploaded_media(
            LOCAL_OWNER_ID,
            file.filename or "attachment.bin",
            raw,
            mime_type=file.content_type or "",
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/media/uploads/{filename}", dependencies=authenticated)
def get_uploaded_social_media(filename: str, request: Request) -> FileResponse:
    path = _svc(request).resolve_uploaded_media(filename)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Uploaded media file not found.")
    return FileResponse(path, headers={"Cache-Control": "no-store"})


@router.get("/media/library", dependencies=authenticated)
def list_social_media_library(request: Request) -> dict[str, Any]:
    items = _svc(request).list_publishable_media_library(LOCAL_OWNER_ID)
    return {"items": items, "count": len(items)}


@router.post("/forward-to-website", dependencies=authenticated)
def forward_post_to_website(payload: ForwardWebsiteRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).forward_to_website(
            LOCAL_OWNER_ID,
            company_id=payload.company_id,
            website_url=payload.website_url,
            brand_name=payload.brand_name,
            title=payload.title,
            content=payload.content,
            media=payload.media,
            hashtags=payload.hashtags,
            webhook_url=payload.webhook_url,
            company_desk=getattr(request.app.state, "company_desk_service", None),
        )
    except SocialHubConflictError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/audit-events", response_model=list[SocialAuditEventResponse], dependencies=authenticated)
def list_audit_events(
    request: Request,
    limit: int = Query(default=100, ge=1, le=200),
) -> list[SocialAuditEventResponse]:
    events = _svc(request).list_audit_events(LOCAL_OWNER_ID, limit)
    return [SocialAuditEventResponse(**event) for event in events]


def _svc(request: Request):
    return request.app.state.social_hub_service
