from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from backend.api.schemas.reminders import (
    ReminderCreate,
    ReminderHistoryResponse,
    ReminderResponse,
    ReminderSnooze,
    ReminderUpdate,
)
from backend.application.chat import LOCAL_OWNER_ID
from backend.application.reminders import ReminderConflictError
from backend.security.dependencies import require_session


router = APIRouter(
    prefix="/api/v1/reminders",
    tags=["reminders"],
    dependencies=[Depends(require_session)],
)


@router.get("", response_model=list[ReminderResponse])
def list_reminders(
    request: Request,
    include_inactive: bool = True,
    limit: int = Query(default=100, ge=1, le=200),
) -> list[ReminderResponse]:
    reminders = request.app.state.reminder_service.list_reminders(
        LOCAL_OWNER_ID,
        include_inactive=include_inactive,
        limit=limit,
    )
    return [ReminderResponse(**reminder) for reminder in reminders]


@router.post(
    "",
    response_model=ReminderResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_reminder(
    payload: ReminderCreate,
    request: Request,
) -> ReminderResponse:
    fields = payload.model_dump()
    fields["timezone_name"] = fields.pop("timezone")
    for field in ("task_id", "event_id"):
        if fields[field] is not None:
            fields[field] = str(fields[field])
    try:
        reminder = request.app.state.reminder_service.create_reminder(
            LOCAL_OWNER_ID,
            **fields,
        )
    except ReminderConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    return ReminderResponse(**reminder)


@router.get("/{reminder_id}", response_model=ReminderResponse)
def get_reminder(reminder_id: UUID, request: Request) -> ReminderResponse:
    reminder = request.app.state.reminder_service.get_reminder(
        LOCAL_OWNER_ID,
        str(reminder_id),
    )
    if reminder is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reminder not found.",
        )
    return ReminderResponse(**reminder)


@router.patch("/{reminder_id}", response_model=ReminderResponse)
def update_reminder(
    reminder_id: UUID,
    payload: ReminderUpdate,
    request: Request,
) -> ReminderResponse:
    updates = payload.model_dump(exclude_unset=True)
    nullable_fields = {"recurrence_rule", "task_id", "event_id"}
    if not updates or any(
        value is None and field not in nullable_fields
        for field, value in updates.items()
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide at least one valid reminder field.",
        )
    for field in ("task_id", "event_id"):
        if field in updates and updates[field] is not None:
            updates[field] = str(updates[field])
    try:
        reminder = request.app.state.reminder_service.update_reminder(
            LOCAL_OWNER_ID,
            str(reminder_id),
            updates,
        )
    except ReminderConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    if reminder is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reminder not found.",
        )
    return ReminderResponse(**reminder)


@router.post("/{reminder_id}/snooze", response_model=ReminderResponse)
def snooze_reminder(
    reminder_id: UUID,
    payload: ReminderSnooze,
    request: Request,
) -> ReminderResponse:
    try:
        reminder = request.app.state.reminder_service.snooze_reminder(
            LOCAL_OWNER_ID,
            str(reminder_id),
            until=payload.until,
        )
    except ReminderConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    if reminder is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reminder not found.",
        )
    return ReminderResponse(**reminder)


@router.post("/{reminder_id}/dismiss", status_code=status.HTTP_204_NO_CONTENT)
def dismiss_reminder(reminder_id: UUID, request: Request) -> Response:
    dismissed = request.app.state.reminder_service.dismiss_reminder(
        LOCAL_OWNER_ID,
        str(reminder_id),
    )
    if not dismissed:
        reminder = request.app.state.reminder_service.get_reminder(
            LOCAL_OWNER_ID,
            str(reminder_id),
        )
        if reminder is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Reminder not found.",
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only scheduled reminders can be dismissed.",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/{reminder_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
def delete_reminder(
    reminder_id: UUID,
    request: Request,
    confirmed: bool = Query(...),
) -> Response:
    if not confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation is required to delete a reminder.",
        )
    deleted = request.app.state.reminder_service.delete_reminder(
        LOCAL_OWNER_ID,
        str(reminder_id),
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reminder not found.",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{reminder_id}/history",
    response_model=list[ReminderHistoryResponse],
)
def get_reminder_history(
    reminder_id: UUID,
    request: Request,
) -> list[ReminderHistoryResponse]:
    history = request.app.state.reminder_service.list_history(
        LOCAL_OWNER_ID,
        str(reminder_id),
    )
    return [ReminderHistoryResponse(**entry) for entry in history]
