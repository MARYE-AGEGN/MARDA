from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status

from backend.api.schemas.chat import (
    ChatAccepted,
    ChatRequest,
    TaskCancellationResponse,
    TaskStatusResponse,
)
from backend.application.chat import (
    ChatTaskNotFoundError,
    ConversationNotFoundError,
    LOCAL_OWNER_ID,
)
from backend.security.dependencies import require_session


router = APIRouter(prefix="/api/v1", tags=["chat"])


@router.post(
    "/chat",
    response_model=ChatAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_session)],
)
async def submit_chat(
    payload: ChatRequest,
    request: Request,
) -> ChatAccepted:
    session_id = _session_id(request)
    try:
        task = request.app.state.chat_service.submit_turn(
            LOCAL_OWNER_ID,
            payload.message,
            str(payload.conversation_id) if payload.conversation_id else None,
            event_recipient=session_id,
        )
    except ConversationNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found.",
        ) from exc

    return ChatAccepted(
        task_id=UUID(task["task_id"]),
        conversation_id=UUID(task["conversation_id"]),
        status="queued",
    )


@router.get(
    "/tasks/{task_id}",
    response_model=TaskStatusResponse,
    dependencies=[Depends(require_session)],
)
def get_task(task_id: UUID, request: Request) -> TaskStatusResponse:
    task = request.app.state.chat_service.get_task(
        str(task_id),
        LOCAL_OWNER_ID,
    )
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found.",
        )
    return TaskStatusResponse(**task)


@router.post(
    "/tasks/{task_id}/cancel",
    response_model=TaskCancellationResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_session)],
)
def cancel_task(task_id: UUID, request: Request) -> TaskCancellationResponse:
    try:
        accepted = request.app.state.chat_service.cancel_task(
            str(task_id),
            LOCAL_OWNER_ID,
        )
    except ChatTaskNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found.",
        ) from exc
    return TaskCancellationResponse(accepted=accepted)


def _session_id(request: Request) -> str:
    session_id = request.cookies.get("marda_session")
    if session_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A local MARDA session is required.",
        )
    return session_id
