from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from backend.api.schemas.notes import NoteCreate, NoteResponse, NoteUpdate
from backend.application.chat import LOCAL_OWNER_ID
from backend.security.dependencies import require_session


router = APIRouter(
    prefix="/api/v1/notes",
    tags=["notes"],
    dependencies=[Depends(require_session)],
)


@router.get("", response_model=list[NoteResponse])
def list_notes(
    request: Request,
    query: str = Query(default="", max_length=200),
    tag: str | None = Query(default=None, max_length=40),
    limit: int = Query(default=50, ge=1, le=100),
) -> list[NoteResponse]:
    notes = request.app.state.notes_service.list_notes(
        LOCAL_OWNER_ID,
        query=query.strip(),
        tag=tag.strip() if tag else None,
        limit=limit,
    )
    return [NoteResponse(**note) for note in notes]


@router.post(
    "",
    response_model=NoteResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_note(payload: NoteCreate, request: Request) -> NoteResponse:
    note = request.app.state.notes_service.create_note(
        LOCAL_OWNER_ID,
        title=payload.title,
        body=payload.body,
        tags=payload.tags,
    )
    return NoteResponse(**note)


@router.get("/{note_id}", response_model=NoteResponse)
def get_note(note_id: UUID, request: Request) -> NoteResponse:
    note = request.app.state.notes_service.get_note(
        LOCAL_OWNER_ID,
        str(note_id),
    )
    if note is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Note not found.",
        )
    return NoteResponse(**note)


@router.patch("/{note_id}", response_model=NoteResponse)
def update_note(
    note_id: UUID,
    payload: NoteUpdate,
    request: Request,
) -> NoteResponse:
    updates = payload.model_dump(exclude_unset=True)
    if not updates or any(value is None for value in updates.values()):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide at least one note field with a non-null value.",
        )
    note = request.app.state.notes_service.update_note(
        LOCAL_OWNER_ID,
        str(note_id),
        **updates,
    )
    if note is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Note not found.",
        )
    return NoteResponse(**note)


@router.delete(
    "/{note_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
def delete_note(
    note_id: UUID,
    request: Request,
    confirmed: bool = Query(...),
) -> Response:
    if not confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation is required to delete a note.",
        )
    deleted = request.app.state.notes_service.delete_note(
        LOCAL_OWNER_ID,
        str(note_id),
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Note not found.",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
