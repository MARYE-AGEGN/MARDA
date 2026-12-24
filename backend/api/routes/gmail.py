from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse

from backend.api.schemas.gmail import (
    GmailAuthorizationResponse,
    GmailMessageDetail,
    GmailMessageMetadata,
    GmailOAuthClientConfiguration,
    GmailSendRequestCreate,
    GmailSendRequestDecision,
    GmailSendRequestResponse,
    GmailStatusResponse,
)
from backend.application.chat import LOCAL_OWNER_ID
from backend.application.gmail import (
    GmailConflictError,
    GmailIntegrationError,
)
from backend.security.dependencies import require_session


router = APIRouter(prefix="/api/v1/social-hub/gmail", tags=["gmail"])
authenticated = [Depends(require_session)]


@router.get("/status", response_model=GmailStatusResponse, dependencies=authenticated)
def get_status(request: Request) -> dict[str, object]:
    return _service(request).status()


@router.put(
    "/oauth-client",
    response_model=GmailStatusResponse,
    dependencies=authenticated,
)
def configure_oauth_client(
    payload: GmailOAuthClientConfiguration,
    request: Request,
) -> dict[str, object]:
    try:
        _service(request).configure(
            payload.client_id,
            payload.client_secret.get_secret_value(),
        )
        return _service(request).status()
    except GmailConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except GmailIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post(
    "/connect",
    response_model=GmailAuthorizationResponse,
    dependencies=authenticated,
)
def start_authorization(request: Request) -> dict[str, str]:
    try:
        return {"authorization_url": _service(request).authorization_url()}
    except GmailConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except GmailIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get("/oauth/callback", include_in_schema=False)
def complete_authorization(
    request: Request,
    state: str | None = None,
    code: str | None = None,
    error: str | None = None,
) -> Response:
    service = _service(request)
    if error:
        if state:
            service.cancel_authorization(state)
        return RedirectResponse("/?gmail_result=denied", status_code=status.HTTP_303_SEE_OTHER)
    if not state or not code:
        return RedirectResponse("/?gmail_result=failed", status_code=status.HTTP_303_SEE_OTHER)
    try:
        email, token_bundle = service.complete_authorization_with_tokens(state, code)
        if hasattr(request.app.state, "social_hub_service"):
            try:
                request.app.state.social_hub_service.connect_gmail_account_with_tokens(
                    LOCAL_OWNER_ID,
                    email=email,
                    token_bundle=token_bundle,
                )
            except Exception:
                try:
                    request.app.state.social_hub_service.connect_gmail_from_service(LOCAL_OWNER_ID)
                except Exception:
                    pass
    except (GmailConflictError, GmailIntegrationError):
        return RedirectResponse("/?gmail_result=failed", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse("/?gmail_result=connected", status_code=status.HTTP_303_SEE_OTHER)


@router.delete(
    "/connection",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    dependencies=authenticated,
)
def disconnect(request: Request, confirmed: bool = Query(...)) -> Response:
    if not confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation is required to remove local Gmail access.",
        )
    try:
        _service(request).disconnect()
    except GmailIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/messages",
    response_model=list[GmailMessageMetadata],
    dependencies=authenticated,
)
def list_messages(
    request: Request,
    limit: int = Query(default=10, ge=1, le=20),
) -> list[dict[str, str]]:
    try:
        return _service(request).list_messages(limit)
    except GmailConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except GmailIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get(
    "/messages/{message_id}",
    response_model=GmailMessageDetail,
    dependencies=authenticated,
)
def get_message(message_id: str, request: Request) -> dict[str, str]:
    try:
        return _service(request).get_message(message_id)
    except GmailConflictError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except GmailIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get(
    "/send-requests",
    response_model=list[GmailSendRequestResponse],
    dependencies=authenticated,
)
def list_send_requests(request: Request) -> list[dict[str, object]]:
    return _service(request).list_send_requests(LOCAL_OWNER_ID)


@router.post(
    "/send-requests",
    response_model=GmailSendRequestResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=authenticated,
)
def create_send_request(
    payload: GmailSendRequestCreate,
    request: Request,
) -> dict[str, object]:
    try:
        return _service(request).create_send_request(
            LOCAL_OWNER_ID,
            payload.recipient,
            payload.subject,
            payload.body,
        )
    except GmailConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except GmailIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post(
    "/send-requests/{approval_id}/decision",
    response_model=GmailSendRequestResponse,
    dependencies=authenticated,
)
def decide_send_request(
    approval_id: str,
    payload: GmailSendRequestDecision,
    request: Request,
) -> dict[str, object]:
    try:
        result = _service(request).decide_send_request(
            LOCAL_OWNER_ID,
            approval_id,
            payload.decision,
        )
    except GmailConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except GmailIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email approval not found.")
    return result


@router.post(
    "/send-requests/{approval_id}/send",
    response_model=GmailSendRequestResponse,
    dependencies=authenticated,
)
def send_approved_request(approval_id: str, request: Request) -> dict[str, object]:
    try:
        result = _service(request).send_approved_request(LOCAL_OWNER_ID, approval_id)
    except GmailConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except GmailIntegrationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email approval not found.")
    return result


def _service(request: Request):
    return request.app.state.gmail_service
