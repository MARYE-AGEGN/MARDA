from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from backend.api.schemas.workspace_tasks import (
    WorkspaceProjectCreate,
    WorkspaceProjectResponse,
    WorkspaceProjectUpdate,
    WorkspaceTaskCategoryCreate,
    WorkspaceTaskCategoryResponse,
    WorkspaceTaskCategoryUpdate,
)
from backend.application.chat import LOCAL_OWNER_ID
from backend.application.workspace_tasks import WorkspaceTaskConflictError
from backend.security.dependencies import require_session


projects_router = APIRouter(
    prefix="/api/v1/workspace-projects",
    tags=["workspace-projects"],
    dependencies=[Depends(require_session)],
)
categories_router = APIRouter(
    prefix="/api/v1/workspace-task-categories",
    tags=["workspace-task-categories"],
    dependencies=[Depends(require_session)],
)


@projects_router.get("", response_model=list[WorkspaceProjectResponse])
def list_workspace_projects(
    request: Request,
    include_archived: bool = False,
) -> list[WorkspaceProjectResponse]:
    projects = request.app.state.workspace_tasks_service.list_projects(
        LOCAL_OWNER_ID,
        include_archived=include_archived,
    )
    return [WorkspaceProjectResponse(**project) for project in projects]


@projects_router.post(
    "",
    response_model=WorkspaceProjectResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_workspace_project(
    payload: WorkspaceProjectCreate,
    request: Request,
) -> WorkspaceProjectResponse:
    project = request.app.state.workspace_tasks_service.create_project(
        LOCAL_OWNER_ID,
        **payload.model_dump(),
    )
    return WorkspaceProjectResponse(**project)


@projects_router.get("/{project_id}", response_model=WorkspaceProjectResponse)
def get_workspace_project(
    project_id: UUID,
    request: Request,
) -> WorkspaceProjectResponse:
    project = request.app.state.workspace_tasks_service.get_project(
        LOCAL_OWNER_ID,
        str(project_id),
    )
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace project not found.",
        )
    return WorkspaceProjectResponse(**project)


@projects_router.patch("/{project_id}", response_model=WorkspaceProjectResponse)
def update_workspace_project(
    project_id: UUID,
    payload: WorkspaceProjectUpdate,
    request: Request,
) -> WorkspaceProjectResponse:
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide at least one valid project field.",
        )
    project = request.app.state.workspace_tasks_service.update_project(
        LOCAL_OWNER_ID,
        str(project_id),
        **updates,
    )
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active workspace project not found.",
        )
    return WorkspaceProjectResponse(**project)


@projects_router.delete(
    "/{project_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
def archive_workspace_project(
    project_id: UUID,
    request: Request,
) -> Response:
    archived = request.app.state.workspace_tasks_service.archive_project(
        LOCAL_OWNER_ID,
        str(project_id),
    )
    if not archived:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active workspace project not found.",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@categories_router.get("", response_model=list[WorkspaceTaskCategoryResponse])
def list_workspace_task_categories(
    request: Request,
) -> list[WorkspaceTaskCategoryResponse]:
    categories = request.app.state.workspace_tasks_service.list_categories(
        LOCAL_OWNER_ID,
    )
    return [WorkspaceTaskCategoryResponse(**category) for category in categories]


@categories_router.post(
    "",
    response_model=WorkspaceTaskCategoryResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_workspace_task_category(
    payload: WorkspaceTaskCategoryCreate,
    request: Request,
) -> WorkspaceTaskCategoryResponse:
    try:
        category = request.app.state.workspace_tasks_service.create_category(
            LOCAL_OWNER_ID,
            **payload.model_dump(),
        )
    except WorkspaceTaskConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    return WorkspaceTaskCategoryResponse(**category)


@categories_router.patch(
    "/{category_id}",
    response_model=WorkspaceTaskCategoryResponse,
)
def update_workspace_task_category(
    category_id: UUID,
    payload: WorkspaceTaskCategoryUpdate,
    request: Request,
) -> WorkspaceTaskCategoryResponse:
    try:
        category = request.app.state.workspace_tasks_service.update_category(
            LOCAL_OWNER_ID,
            str(category_id),
            **payload.model_dump(),
        )
    except WorkspaceTaskConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    if category is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace task category not found.",
        )
    return WorkspaceTaskCategoryResponse(**category)


@categories_router.delete(
    "/{category_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
def delete_workspace_task_category(
    category_id: UUID,
    request: Request,
    confirmed: bool = Query(...),
) -> Response:
    if not confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation is required to delete a task category.",
        )
    deleted = request.app.state.workspace_tasks_service.delete_category(
        LOCAL_OWNER_ID,
        str(category_id),
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace task category not found.",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
