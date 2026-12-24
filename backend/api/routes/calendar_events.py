from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from backend.api.schemas.calendar_events import (
    CalendarEventCreate,
    CalendarEventResponse,
    CalendarEventUpdate,
)
from backend.application.calendar_events import CalendarEventValidationError
from backend.application.chat import LOCAL_OWNER_ID
from backend.security.dependencies import require_session


router = APIRouter(
    prefix="/api/v1/calendar-events",
    tags=["calendar-events"],
    dependencies=[Depends(require_session)],
)


@router.get("", response_model=list[CalendarEventResponse])
def list_calendar_events(
    request: Request,
    start: str = Query(min_length=1, max_length=64),
    end: str = Query(min_length=1, max_length=64),
    limit: int = Query(default=100, ge=1, le=200),
) -> list[CalendarEventResponse]:
    try:
        events = request.app.state.calendar_events_service.list_events(
            LOCAL_OWNER_ID,
            start=datetime.fromisoformat(start),
            end=datetime.fromisoformat(end),
            limit=limit,
        )
    except (ValueError, CalendarEventValidationError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    return [CalendarEventResponse(**event) for event in events]


@router.post(
    "",
    response_model=CalendarEventResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_calendar_event(
    payload: CalendarEventCreate,
    request: Request,
) -> CalendarEventResponse:
    try:
        fields = payload.model_dump()
        timezone_name = fields.pop("timezone")
        event = request.app.state.calendar_events_service.create_event(
            LOCAL_OWNER_ID,
            **fields,
            timezone_name=timezone_name,
        )
    except CalendarEventValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    return CalendarEventResponse(**event)


@router.get("/{event_id}", response_model=CalendarEventResponse)
def get_calendar_event(event_id: UUID, request: Request) -> CalendarEventResponse:
    event = request.app.state.calendar_events_service.get_event(
        LOCAL_OWNER_ID,
        str(event_id),
    )
    if event is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Calendar event not found.",
        )
    return CalendarEventResponse(**event)


@router.patch("/{event_id}", response_model=CalendarEventResponse)
def update_calendar_event(
    event_id: UUID,
    payload: CalendarEventUpdate,
    request: Request,
) -> CalendarEventResponse:
    updates = payload.model_dump(exclude_unset=True)
    if not updates or any(value is None for value in updates.values()):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Provide at least one valid calendar-event field.",
        )
    try:
        event = request.app.state.calendar_events_service.update_event(
            LOCAL_OWNER_ID,
            str(event_id),
            updates,
        )
    except CalendarEventValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    if event is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Calendar event not found.",
        )
    return CalendarEventResponse(**event)


@router.delete(
    "/{event_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
def delete_calendar_event(
    event_id: UUID,
    request: Request,
    confirmed: bool = Query(...),
) -> Response:
    if not confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation is required to delete a calendar event.",
        )
    deleted = request.app.state.calendar_events_service.delete_event(
        LOCAL_OWNER_ID,
        str(event_id),
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Calendar event not found.",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
