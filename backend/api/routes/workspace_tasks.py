from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)

from backend.api.schemas.workspace_tasks import (
    TaskStatus,
    WorkspaceTaskDependenciesResponse,
    WorkspaceTaskDependenciesUpdate,
    WorkspaceTaskHistoryResponse,
    WorkspaceTaskCreate,
    WorkspaceTaskResponse,
    WorkspaceTaskUpdate,
)
from backend.application.chat import LOCAL_OWNER_ID
from backend.application.workspace_tasks import (
    WorkspaceTaskConflictError,
)
from backend.security.dependencies import require_session


router = APIRouter(
    prefix="/api/v1/workspace-tasks",
    tags=["workspace-tasks"],
    dependencies=[Depends(require_session)],
)


@router.get("", response_model=list[WorkspaceTaskResponse])
def list_workspace_tasks(
    request: Request,
    query: str = Query(default="", max_length=200),
    task_status: TaskStatus | None = Query(default=None, alias="status"),
    project_id: UUID | None = None,
    category_id: UUID | None = None,
    limit: int = Query(default=100, ge=1, le=200),
) -> list[WorkspaceTaskResponse]:
    tasks = request.app.state.workspace_tasks_service.list_tasks(
        LOCAL_OWNER_ID,
        query=query.strip(),
        status=task_status,
        project_id=None if project_id is None else str(project_id),
        category_id=None if category_id is None else str(category_id),
        limit=limit,
    )
    return [WorkspaceTaskResponse(**task) for task in tasks]


@router.post(
    "",
    response_model=WorkspaceTaskResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_workspace_task(
    payload: WorkspaceTaskCreate,
    request: Request,
) -> WorkspaceTaskResponse:
    fields = payload.model_dump()
    for field in ("project_id", "parent_task_id"):
        if fields[field] is not None:
            fields[field] = str(fields[field])
    fields["category_ids"] = [str(category_id) for category_id in fields["category_ids"]]
    try:
        task = request.app.state.workspace_tasks_service.create_task(
            LOCAL_OWNER_ID,
            **fields,
        )
    except WorkspaceTaskConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    return WorkspaceTaskResponse(**task)


@router.get("/{task_id}", response_model=WorkspaceTaskResponse)
def get_workspace_task(task_id: UUID, request: Request) -> WorkspaceTaskResponse:
    task = request.app.state.workspace_tasks_service.get_task(
        LOCAL_OWNER_ID,
        str(task_id),
    )
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace task not found.",
        )
    return WorkspaceTaskResponse(**task)


@router.patch("/{task_id}", response_model=WorkspaceTaskResponse)
def update_workspace_task(
    task_id: UUID,
    payload: WorkspaceTaskUpdate,
    request: Request,
) -> WorkspaceTaskResponse:
    updates = payload.model_dump(exclude_unset=True)
    if not updates or any(
        value is None
        and field not in (
            "due_at",
            "project_id",
            "parent_task_id",
            "recurrence_rule",
            "recurrence_timezone",
        )
        for field, value in updates.items()
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide at least one valid task field.",
        )
    due_at_supplied = "due_at" in updates
    project_id_supplied = "project_id" in updates
    parent_task_id_supplied = "parent_task_id" in updates
    category_ids_supplied = "category_ids" in updates
    recurrence_rule_supplied = "recurrence_rule" in updates
    recurrence_timezone_supplied = "recurrence_timezone" in updates
    if "project_id" in updates and updates["project_id"] is not None:
        updates["project_id"] = str(updates["project_id"])
    if "parent_task_id" in updates and updates["parent_task_id"] is not None:
        updates["parent_task_id"] = str(updates["parent_task_id"])
    if "category_ids" in updates:
        updates["category_ids"] = [
            str(category_id) for category_id in updates["category_ids"]
        ]
    try:
        task = request.app.state.workspace_tasks_service.update_task(
            LOCAL_OWNER_ID,
            str(task_id),
            due_at_supplied=due_at_supplied,
            project_id_supplied=project_id_supplied,
            parent_task_id_supplied=parent_task_id_supplied,
            category_ids_supplied=category_ids_supplied,
            recurrence_rule_supplied=recurrence_rule_supplied,
            recurrence_timezone_supplied=recurrence_timezone_supplied,
            **updates,
        )
    except WorkspaceTaskConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace task not found.",
        )
    return WorkspaceTaskResponse(**task)


@router.delete(
    "/{task_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
def delete_workspace_task(
    task_id: UUID,
    request: Request,
    confirmed: bool = Query(...),
) -> Response:
    if not confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation is required to delete a workspace task.",
        )
    deleted = request.app.state.workspace_tasks_service.delete_task(
        LOCAL_OWNER_ID,
        str(task_id),
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace task not found.",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/{task_id}/dependencies",
    response_model=WorkspaceTaskDependenciesResponse,
)
def set_workspace_task_dependencies(
    task_id: UUID,
    payload: WorkspaceTaskDependenciesUpdate,
    request: Request,
) -> WorkspaceTaskDependenciesResponse:
    try:
        dependencies = request.app.state.workspace_tasks_service.set_task_dependencies(
            LOCAL_OWNER_ID,
            str(task_id),
            [str(dependency_id) for dependency_id in payload.depends_on_task_ids],
        )
    except WorkspaceTaskConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    if dependencies is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace task not found.",
        )
    return WorkspaceTaskDependenciesResponse(
        depends_on_task_ids=dependencies,
    )


@router.get(
    "/{task_id}/history",
    response_model=list[WorkspaceTaskHistoryResponse],
)
def get_workspace_task_history(
    task_id: UUID,
    request: Request,
) -> list[WorkspaceTaskHistoryResponse]:
    history = request.app.state.workspace_tasks_service.list_task_history(
        LOCAL_OWNER_ID,
        str(task_id),
    )
    return [WorkspaceTaskHistoryResponse(**entry) for entry in history]


@router.post("/clear-completed")
def clear_completed_workspace_tasks(request: Request) -> dict[str, int]:
    cleared = request.app.state.workspace_tasks_service.clear_completed(LOCAL_OWNER_ID)
    return {"cleared": cleared}
