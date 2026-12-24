import getpass
import os

from fastapi import APIRouter, HTTPException, Request, Response, status

from backend.api.schemas.session import BootstrapRequest, SessionStatus


def _local_owner_name() -> str:
    try:
        name = getpass.getuser().strip()
        if name:
            return name
    except Exception:  # noqa: BLE001
        pass
    return (os.environ.get("USERNAME") or os.environ.get("USER") or "Owner").strip() or "Owner"


def _is_loopback_client(request: Request) -> bool:
    host = (request.client.host if request.client else "").strip().lower()
    return host in {"127.0.0.1", "::1", "localhost", "testclient"}


def _set_session_cookie(response: Response, session_id: str, max_age: int) -> None:
    response.set_cookie(
        key="marda_session",
        value=session_id,
        max_age=max_age,
        httponly=True,
        secure=False,
        samesite="strict",
        path="/",
    )


def _clear_signed_out_cookie(response: Response) -> None:
    response.delete_cookie(
        key="marda_signed_out",
        httponly=True,
        secure=False,
        samesite="strict",
        path="/",
    )


router = APIRouter(prefix="/api/v1/session", tags=["session"])


@router.get("", response_model=SessionStatus)
def get_session(request: Request, response: Response) -> SessionStatus:
    settings = request.app.state.settings
    sm = request.app.state.session_manager
    session_id = request.cookies.get("marda_session")
    authenticated = sm.is_authenticated(session_id)
    if authenticated:
        if getattr(settings, "local_auto_login", False):
            sm.touch(session_id)
            _set_session_cookie(response, str(session_id), settings.session_ttl_seconds)
        return SessionStatus(authenticated=True, owner_name=_local_owner_name())

    if (
        getattr(settings, "local_auto_login", False)
        and _is_loopback_client(request)
        and request.cookies.get("marda_signed_out") != "1"
    ):
        new_sid = sm.issue_local_session()
        _set_session_cookie(response, new_sid, settings.session_ttl_seconds)
        _clear_signed_out_cookie(response)
        return SessionStatus(authenticated=True, owner_name=_local_owner_name())

    return SessionStatus(authenticated=False, owner_name="")


def _record_session_audit(
    request: Request,
    *,
    event_type: str,
    detail: str,
    suspicious: bool = False,
    risk_reason: str = "",
) -> None:
    guard = getattr(request.app.state, "security_guard", None)
    if guard is None:
        return
    try:
        guard.record_auth_event(
            event_type=event_type,
            actor=_local_owner_name(),
            detail=detail,
            suspicious=suspicious,
            risk_reason=risk_reason,
        )
    except Exception:  # noqa: BLE001
        pass


@router.post("/local-unlock", response_model=SessionStatus)
def local_unlock(request: Request, response: Response) -> SessionStatus:
    settings = request.app.state.settings
    if not getattr(settings, "local_auto_login", False) or not _is_loopback_client(request):
        _record_session_audit(
            request,
            event_type="marda_login_failed",
            detail="Local unlock denied (disabled or non-loopback client)",
            suspicious=True,
            risk_reason="unauthorized_local_unlock",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="One-click local unlock is disabled. Sign in with the terminal bootstrap token.",
        )
    new_sid = request.app.state.session_manager.issue_local_session()
    _set_session_cookie(response, new_sid, settings.session_ttl_seconds)
    _clear_signed_out_cookie(response)
    _record_session_audit(request, event_type="marda_login", detail="Unlocked local MARDA session")
    return SessionStatus(authenticated=True, owner_name=_local_owner_name())


@router.post("", response_model=SessionStatus)
def create_session(
    payload: BootstrapRequest,
    request: Request,
    response: Response,
) -> SessionStatus:
    session_id = request.app.state.session_manager.exchange_bootstrap_token(
        payload.bootstrap_token,
        client_key=request.client.host if request.client else "local",
    )
    if session_id is None:
        _record_session_audit(
            request,
            event_type="marda_login_failed",
            detail="Invalid or reused bootstrap token submitted",
            suspicious=True,
            risk_reason="invalid_bootstrap_token",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="The one-time local bootstrap token is invalid or already used.",
        )

    _set_session_cookie(response, session_id, request.app.state.settings.session_ttl_seconds)
    _clear_signed_out_cookie(response)
    _record_session_audit(request, event_type="marda_login", detail="Authenticated via local bootstrap token")
    return SessionStatus(authenticated=True, owner_name=_local_owner_name())


@router.delete("")
def delete_session(request: Request, response: Response) -> dict[str, bool]:
    settings = request.app.state.settings
    session_id = request.cookies.get("marda_session")
    request.app.state.session_manager.revoke(session_id)
    _record_session_audit(request, event_type="marda_logout", detail="Signed out / locked MARDA workspace")
    response.delete_cookie(
        key="marda_session",
        httponly=True,
        secure=False,
        samesite="strict",
        path="/",
    )
    if getattr(settings, "local_auto_login", False):
        response.set_cookie(
            key="marda_signed_out",
            value="1",
            max_age=settings.session_ttl_seconds,
            httponly=True,
            secure=False,
            samesite="strict",
            path="/",
        )
    return {"authenticated": False}
