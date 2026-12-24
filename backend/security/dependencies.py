from fastapi import HTTPException, Request, status


def require_session(request: Request) -> None:
    session_manager = request.app.state.session_manager
    session_id = request.cookies.get("marda_session")
    if not session_manager.is_authenticated(session_id):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A local MARDA session is required.",
        )
