import json
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.application.recurrence import next_recurrence_datetime
from backend.database.connection import DatabaseService


class WorkspaceTaskConflictError(ValueError):
    pass


class WorkspaceTasksService:
    def __init__(self, database: DatabaseService) -> None:
        self._database = database

    def list_projects(
        self,
        owner_id: str,
        *,
        include_archived: bool = False,
    ) -> list[dict[str, object]]:
        sql = """
            SELECT id, name, description, status, created_at, updated_at
            FROM workspace_projects
            WHERE owner_id = ?
        """
        parameters: list[object] = [owner_id]
        if not include_archived:
            sql += " AND status = 'active'"
        sql += " ORDER BY updated_at DESC, name COLLATE NOCASE, id"
        with self._database.connect() as connection:
            rows = connection.execute(sql, parameters).fetchall()
        return [dict(row) for row in rows]

    def get_project(self, owner_id: str, project_id: str) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                """
                SELECT id, name, description, status, created_at, updated_at
                FROM workspace_projects WHERE id = ? AND owner_id = ?
                """,
                (project_id, owner_id),
            ).fetchone()
        return None if row is None else dict(row)

    def create_project(
        self,
        owner_id: str,
        *,
        name: str,
        description: str = "",
    ) -> dict[str, object]:
        project_id = str(uuid4())
        with self._database.connect() as connection:
            connection.execute(
                """
                INSERT INTO workspace_projects (id, owner_id, name, description)
                VALUES (?, ?, ?, ?)
                """,
                (project_id, owner_id, name, description),
            )
        project = self.get_project(owner_id, project_id)
        if project is None:
            raise RuntimeError("The created workspace project could not be read back.")
        return project

    def update_project(
        self,
        owner_id: str,
        project_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        status: str | None = None,
    ) -> dict[str, object] | None:
        updates: list[str] = []
        parameters: list[object] = []
        for field, value in (
            ("name", name),
            ("description", description),
            ("status", status),
        ):
            if value is not None:
                updates.append(f"{field} = ?")
                parameters.append(value)
        if not updates:
            return self.get_project(owner_id, project_id)
        updates.append("updated_at = CURRENT_TIMESTAMP")
        with self._database.connect() as connection:
            cursor = connection.execute(
                f"UPDATE workspace_projects SET {', '.join(updates)} "
                "WHERE id = ? AND owner_id = ?",
                [*parameters, project_id, owner_id],
            )
            if cursor.rowcount == 0:
                return None
        return self.get_project(owner_id, project_id)

    def archive_project(self, owner_id: str, project_id: str) -> bool:
        with self._database.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE workspace_projects
                SET status = 'archived', updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ? AND status = 'active'
                """,
                (project_id, owner_id),
            )
        return cursor.rowcount == 1

    def list_categories(self, owner_id: str) -> list[dict[str, object]]:
        with self._database.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, name, created_at, updated_at
                FROM workspace_task_categories
                WHERE owner_id = ?
                ORDER BY name COLLATE NOCASE, id
                """,
                (owner_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def create_category(self, owner_id: str, *, name: str) -> dict[str, object]:
        category_id = str(uuid4())
        try:
            with self._database.connect() as connection:
                connection.execute(
                    """
                    INSERT INTO workspace_task_categories (id, owner_id, name)
                    VALUES (?, ?, ?)
                    """,
                    (category_id, owner_id, name),
                )
        except sqlite3.IntegrityError:
            with self._database.connect() as connection:
                duplicate = connection.execute(
                    """
                    SELECT 1 FROM workspace_task_categories
                    WHERE owner_id = ? AND name = ? COLLATE NOCASE
                    """,
                    (owner_id, name),
                ).fetchone()
            if duplicate:
                raise WorkspaceTaskConflictError(
                    "A task category with this name already exists."
                ) from None
            raise
        category = self._get_category(owner_id, category_id)
        if category is None:
            raise RuntimeError("The created task category could not be read back.")
        return category

    def update_category(
        self,
        owner_id: str,
        category_id: str,
        *,
        name: str,
    ) -> dict[str, object] | None:
        try:
            with self._database.connect() as connection:
                cursor = connection.execute(
                    """
                    UPDATE workspace_task_categories
                    SET name = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ?
                    """,
                    (name, category_id, owner_id),
                )
        except sqlite3.IntegrityError:
            with self._database.connect() as connection:
                duplicate = connection.execute(
                    """
                    SELECT 1 FROM workspace_task_categories
                    WHERE owner_id = ? AND name = ? COLLATE NOCASE AND id != ?
                    """,
                    (owner_id, name, category_id),
                ).fetchone()
            if duplicate:
                raise WorkspaceTaskConflictError(
                    "A task category with this name already exists."
                ) from None
            raise
        if cursor.rowcount == 0:
            return None
        return self._get_category(owner_id, category_id)

    def delete_category(self, owner_id: str, category_id: str) -> bool:
        with self._database.connect() as connection:
            cursor = connection.execute(
                "DELETE FROM workspace_task_categories WHERE id = ? AND owner_id = ?",
                (category_id, owner_id),
            )
        return cursor.rowcount == 1

    def list_tasks(
        self,
        owner_id: str,
        *,
        query: str = "",
        status: str | None = None,
        project_id: str | None = None,
        category_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        sql = """
            SELECT t.id, t.title, t.description, t.priority, t.status, t.due_at,
                   t.started_at, t.completed_at, t.created_at, t.updated_at,
                   t.project_id, t.parent_task_id, t.progress,
                   t.recurrence_rule, t.recurrence_timezone,
                   t.recurrence_parent_id, t.recurrence_next_task_id,
                   p.name AS project_name
            FROM workspace_tasks AS t
            LEFT JOIN workspace_projects AS p ON p.id = t.project_id
            WHERE t.owner_id = ?
        """
        parameters: list[object] = [owner_id]
        if query:
            escaped_query = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            pattern = f"%{escaped_query}%"
            sql += " AND (t.title LIKE ? ESCAPE '!' OR t.description LIKE ? ESCAPE '!')"
            parameters.extend((pattern, pattern))
        if status:
            sql += " AND t.status = ?"
            parameters.append(status)
        if project_id:
            sql += " AND t.project_id = ?"
            parameters.append(project_id)
        if category_id:
            sql += """
                AND EXISTS (
                    SELECT 1 FROM workspace_task_category_assignments AS a
                    WHERE a.task_id = t.id AND a.category_id = ?
                )
            """
            parameters.append(category_id)
        sql += """
            ORDER BY CASE WHEN t.due_at IS NULL THEN 1 ELSE 0 END,
                     t.due_at, t.updated_at DESC, t.id
            LIMIT ?
        """
        parameters.append(limit)
        with self._database.connect() as connection:
            rows = connection.execute(sql, parameters).fetchall()
            return [
                self._serialize(connection, owner_id, row)
                for row in rows
            ]

    def get_task(
        self,
        owner_id: str,
        task_id: str,
    ) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                """
                SELECT t.id, t.title, t.description, t.priority, t.status, t.due_at,
                       t.started_at, t.completed_at, t.created_at, t.updated_at,
                       t.project_id, t.parent_task_id, t.progress,
                       t.recurrence_rule, t.recurrence_timezone,
                       t.recurrence_parent_id, t.recurrence_next_task_id,
                       p.name AS project_name
                FROM workspace_tasks AS t
                LEFT JOIN workspace_projects AS p ON p.id = t.project_id
                WHERE t.id = ? AND t.owner_id = ?
                """,
                (task_id, owner_id),
            ).fetchone()
            return None if row is None else self._serialize(connection, owner_id, row)

    def create_task(
        self,
        owner_id: str,
        *,
        title: str,
        description: str = "",
        priority: str = "normal",
        due_at: datetime | None = None,
        project_id: str | None = None,
        parent_task_id: str | None = None,
        category_ids: list[str] | None = None,
        progress: int = 0,
        recurrence_rule: str | None = None,
        recurrence_timezone: str | None = None,
    ) -> dict[str, object]:
        task_id = str(uuid4())
        category_ids = self._unique_ids(category_ids or [])
        self._validate_recurrence(due_at, recurrence_rule, recurrence_timezone)
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._validate_project(connection, owner_id, project_id)
            self._validate_parent(connection, owner_id, task_id, parent_task_id)
            self._validate_categories(connection, owner_id, category_ids)
            connection.execute(
                """
                INSERT INTO workspace_tasks
                    (id, owner_id, title, description, priority, due_at,
                     project_id, parent_task_id, progress, recurrence_rule,
                     recurrence_timezone)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    owner_id,
                    title,
                    description,
                    priority,
                    self._normalize_datetime(due_at),
                    project_id,
                    parent_task_id,
                    progress,
                    recurrence_rule,
                    recurrence_timezone,
                ),
            )
            self._replace_categories(connection, task_id, category_ids)
            self._write_history(connection, owner_id, task_id, "created", ["created"])
            connection.commit()
        task = self.get_task(owner_id, task_id)
        if task is None:
            raise RuntimeError("The created workspace task could not be read back.")
        return task

    def update_task(
        self,
        owner_id: str,
        task_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        priority: str | None = None,
        status: str | None = None,
        due_at: datetime | None = None,
        due_at_supplied: bool = False,
        project_id: str | None = None,
        project_id_supplied: bool = False,
        parent_task_id: str | None = None,
        parent_task_id_supplied: bool = False,
        category_ids: list[str] | None = None,
        category_ids_supplied: bool = False,
        progress: int | None = None,
        recurrence_rule: str | None = None,
        recurrence_rule_supplied: bool = False,
        recurrence_timezone: str | None = None,
        recurrence_timezone_supplied: bool = False,
    ) -> dict[str, object] | None:
        updates: list[str] = []
        parameters: list[object] = []
        changed_fields: list[str] = []
        for field, value in (
            ("title", title),
            ("description", description),
            ("priority", priority),
            ("status", status),
            ("progress", progress),
        ):
            if value is not None:
                updates.append(f"{field} = ?")
                parameters.append(value)
                changed_fields.append(field)
        if due_at_supplied:
            updates.append("due_at = ?")
            parameters.append(self._normalize_datetime(due_at))
            changed_fields.append("due_at")
        if project_id_supplied:
            updates.append("project_id = ?")
            parameters.append(project_id)
            changed_fields.append("project_id")
        if parent_task_id_supplied:
            updates.append("parent_task_id = ?")
            parameters.append(parent_task_id)
            changed_fields.append("parent_task_id")
        if category_ids_supplied:
            category_ids = self._unique_ids(category_ids or [])
            changed_fields.append("category_ids")

        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT status, started_at, completed_at, due_at,
                       recurrence_rule, recurrence_timezone,
                       recurrence_next_task_id, title, description, priority,
                       project_id, parent_task_id, progress
                FROM workspace_tasks
                WHERE id = ? AND owner_id = ?
                """,
                (task_id, owner_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None

            if project_id_supplied:
                self._validate_project(connection, owner_id, project_id)
            if parent_task_id_supplied:
                self._validate_parent(
                    connection,
                    owner_id,
                    task_id,
                    parent_task_id,
                )
            if category_ids_supplied:
                self._validate_categories(connection, owner_id, category_ids or [])
            effective_due_at = (
                self._normalize_datetime(due_at)
                if due_at_supplied
                else row["due_at"]
            )
            effective_recurrence_rule = (
                recurrence_rule
                if recurrence_rule_supplied
                else row["recurrence_rule"]
            )
            effective_recurrence_timezone = (
                recurrence_timezone
                if recurrence_timezone_supplied
                else row["recurrence_timezone"]
            )
            self._validate_recurrence(
                None
                if effective_due_at is None
                else datetime.fromisoformat(effective_due_at),
                effective_recurrence_rule,
                effective_recurrence_timezone,
            )
            if status == "completed":
                self._validate_dependencies_completed(connection, owner_id, task_id)

            should_create_next_occurrence = (
                status == "completed"
                and row["status"] != "completed"
                and effective_recurrence_rule is not None
                and row["recurrence_next_task_id"] is None
            )
            next_task_id = str(uuid4()) if should_create_next_occurrence else None
            next_due_at = (
                self._next_recurrence_due_at(
                    effective_due_at,
                    effective_recurrence_rule,
                    effective_recurrence_timezone,
                )
                if should_create_next_occurrence
                else None
            )
            if recurrence_rule_supplied:
                updates.append("recurrence_rule = ?")
                parameters.append(recurrence_rule)
                changed_fields.append("recurrence_rule")
            if recurrence_timezone_supplied:
                updates.append("recurrence_timezone = ?")
                parameters.append(recurrence_timezone)
                changed_fields.append("recurrence_timezone")
            if status is not None:
                next_started_at = row["started_at"]
                next_completed_at = row["completed_at"]
                now = datetime.now(timezone.utc).isoformat()
                if status == "in_progress" and next_started_at is None:
                    next_started_at = now
                if status == "completed":
                    if next_started_at is None:
                        next_started_at = now
                    if row["status"] != "completed":
                        next_completed_at = now
                else:
                    next_completed_at = None
                updates.extend(("started_at = ?", "completed_at = ?"))
                parameters.extend((next_started_at, next_completed_at))

            if updates:
                updates.append("updated_at = CURRENT_TIMESTAMP")
                connection.execute(
                    f"UPDATE workspace_tasks SET {', '.join(updates)} "
                    "WHERE id = ? AND owner_id = ?",
                    [*parameters, task_id, owner_id],
                )
            if category_ids_supplied:
                self._replace_categories(connection, task_id, category_ids or [])
            if next_task_id is not None and next_due_at is not None:
                connection.execute(
                    """
                    INSERT INTO workspace_tasks
                        (id, owner_id, title, description, priority, due_at,
                         project_id, parent_task_id, progress, recurrence_rule,
                         recurrence_timezone, recurrence_parent_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        next_task_id,
                        owner_id,
                        title if title is not None else row["title"],
                        description if description is not None else row["description"],
                        priority if priority is not None else row["priority"],
                        next_due_at,
                        project_id if project_id_supplied else row["project_id"],
                        parent_task_id
                        if parent_task_id_supplied
                        else row["parent_task_id"],
                        effective_recurrence_rule,
                        effective_recurrence_timezone,
                        task_id,
                    ),
                )
                category_rows = connection.execute(
                    """
                    SELECT category_id FROM workspace_task_category_assignments
                    WHERE task_id = ?
                    """,
                    (task_id,),
                ).fetchall()
                self._replace_categories(
                    connection,
                    next_task_id,
                    [category["category_id"] for category in category_rows],
                )
                self._write_history(
                    connection,
                    owner_id,
                    next_task_id,
                    "created",
                    ["created", "recurrence_occurrence"],
                )
                connection.execute(
                    """
                    UPDATE workspace_tasks
                    SET recurrence_next_task_id = ?
                    WHERE id = ? AND owner_id = ?
                    """,
                    (next_task_id, task_id, owner_id),
                )
                changed_fields.append("recurrence_next_task_id")
            if changed_fields:
                self._write_history(
                    connection,
                    owner_id,
                    task_id,
                    "updated",
                    changed_fields,
                )
            connection.commit()
        return self.get_task(owner_id, task_id)

    def set_task_dependencies(
        self,
        owner_id: str,
        task_id: str,
        depends_on_task_ids: list[str],
    ) -> list[str] | None:
        dependencies = self._unique_ids(depends_on_task_ids)
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = connection.execute(
                "SELECT 1 FROM workspace_tasks WHERE id = ? AND owner_id = ?",
                (task_id, owner_id),
            ).fetchone()
            if task is None:
                connection.rollback()
                return None
            self._validate_task_ids(connection, owner_id, dependencies)
            graph = self._dependency_graph(connection, owner_id)
            graph[task_id] = set(dependencies)
            if self._has_cycle(graph):
                raise WorkspaceTaskConflictError(
                    "Task dependencies cannot contain a cycle."
                )
            connection.execute(
                "DELETE FROM workspace_task_dependencies WHERE owner_id = ? AND task_id = ?",
                (owner_id, task_id),
            )
            connection.executemany(
                """
                INSERT INTO workspace_task_dependencies
                    (owner_id, task_id, depends_on_task_id)
                VALUES (?, ?, ?)
                """,
                [(owner_id, task_id, dependency) for dependency in dependencies],
            )
            self._write_history(
                connection,
                owner_id,
                task_id,
                "updated",
                ["dependencies"],
            )
            connection.commit()
            return dependencies

    def list_task_history(
        self,
        owner_id: str,
        task_id: str,
    ) -> list[dict[str, object]]:
        with self._database.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, action, changed_fields, created_at
                FROM workspace_task_history
                WHERE owner_id = ? AND task_id = ?
                ORDER BY sequence
                """,
                (owner_id, task_id),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "action": row["action"],
                "changed_fields": json.loads(row["changed_fields"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def delete_task(self, owner_id: str, task_id: str) -> bool:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            exists = connection.execute(
                "SELECT 1 FROM workspace_tasks WHERE id = ? AND owner_id = ?",
                (task_id, owner_id),
            ).fetchone()
            if exists is None:
                connection.rollback()
                return False
            self._write_history(
                connection,
                owner_id,
                task_id,
                "deleted",
                ["deleted"],
            )
            connection.execute(
                "DELETE FROM workspace_tasks WHERE id = ? AND owner_id = ?",
                (task_id, owner_id),
            )
            connection.commit()
        return True

    def clear_completed(self, owner_id: str) -> int:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cur = connection.execute(
                "DELETE FROM workspace_tasks WHERE owner_id = ? AND status = 'completed'",
                (owner_id,),
            )
            connection.commit()
        return int(cur.rowcount)

    def _serialize(self, connection, owner_id: str, row) -> dict[str, object]:
        categories = connection.execute(
            """
            SELECT c.id, c.name
            FROM workspace_task_categories AS c
            JOIN workspace_task_category_assignments AS a ON a.category_id = c.id
            WHERE a.task_id = ? AND c.owner_id = ?
            ORDER BY c.name COLLATE NOCASE, c.id
            """,
            (row["id"], owner_id),
        ).fetchall()
        dependencies = connection.execute(
            """
            SELECT d.depends_on_task_id
            FROM workspace_task_dependencies AS d
            JOIN workspace_tasks AS t ON t.id = d.depends_on_task_id
            WHERE d.owner_id = ? AND d.task_id = ? AND t.owner_id = ?
            ORDER BY d.depends_on_task_id
            """,
            (owner_id, row["id"], owner_id),
        ).fetchall()
        return {
            "id": row["id"],
            "title": row["title"],
            "description": row["description"],
            "priority": row["priority"],
            "status": row["status"],
            "due_at": row["due_at"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "project_id": row["project_id"],
            "project_name": row["project_name"],
            "parent_task_id": row["parent_task_id"],
            "progress": row["progress"],
            "recurrence_rule": row["recurrence_rule"],
            "recurrence_timezone": row["recurrence_timezone"],
            "recurrence_parent_id": row["recurrence_parent_id"],
            "recurrence_next_task_id": row["recurrence_next_task_id"],
            "categories": [dict(category) for category in categories],
            "depends_on_task_ids": [
                dependency["depends_on_task_id"] for dependency in dependencies
            ],
        }

    def _get_category(self, owner_id: str, category_id: str) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                """
                SELECT id, name, created_at, updated_at
                FROM workspace_task_categories
                WHERE id = ? AND owner_id = ?
                """,
                (category_id, owner_id),
            ).fetchone()
        return None if row is None else dict(row)

    def _validate_project(self, connection, owner_id: str, project_id: str | None) -> None:
        if project_id is None:
            return
        project = connection.execute(
            """
            SELECT 1 FROM workspace_projects
            WHERE id = ? AND owner_id = ? AND status = 'active'
            """,
            (project_id, owner_id),
        ).fetchone()
        if project is None:
            raise WorkspaceTaskConflictError(
                "The project is unavailable or archived."
            )

    def _validate_parent(
        self,
        connection,
        owner_id: str,
        task_id: str,
        parent_task_id: str | None,
    ) -> None:
        if parent_task_id is None:
            return
        if parent_task_id == task_id:
            raise WorkspaceTaskConflictError("A task cannot be its own parent.")
        parent = connection.execute(
            """
            SELECT parent_task_id FROM workspace_tasks
            WHERE id = ? AND owner_id = ?
            """,
            (parent_task_id, owner_id),
        ).fetchone()
        if parent is None:
            raise WorkspaceTaskConflictError("The parent task is unavailable.")
        current_id: str | None = parent_task_id
        visited: set[str] = set()
        while current_id is not None:
            if current_id == task_id:
                raise WorkspaceTaskConflictError("Subtasks cannot contain a cycle.")
            if current_id in visited:
                raise WorkspaceTaskConflictError("The existing subtask tree is invalid.")
            visited.add(current_id)
            row = connection.execute(
                "SELECT parent_task_id FROM workspace_tasks WHERE id = ? AND owner_id = ?",
                (current_id, owner_id),
            ).fetchone()
            current_id = None if row is None else row["parent_task_id"]

    def _validate_categories(
        self,
        connection,
        owner_id: str,
        category_ids: list[str],
    ) -> None:
        if not category_ids:
            return
        placeholders = ",".join("?" for _ in category_ids)
        rows = connection.execute(
            f"""
            SELECT id FROM workspace_task_categories
            WHERE owner_id = ? AND id IN ({placeholders})
            """,
            [owner_id, *category_ids],
        ).fetchall()
        if len(rows) != len(category_ids):
            raise WorkspaceTaskConflictError(
                "One or more task categories are unavailable."
            )

    def _validate_task_ids(
        self,
        connection,
        owner_id: str,
        task_ids: list[str],
    ) -> None:
        if not task_ids:
            return
        placeholders = ",".join("?" for _ in task_ids)
        rows = connection.execute(
            f"""
            SELECT id FROM workspace_tasks
            WHERE owner_id = ? AND id IN ({placeholders})
            """,
            [owner_id, *task_ids],
        ).fetchall()
        if len(rows) != len(task_ids):
            raise WorkspaceTaskConflictError(
                "One or more dependency tasks are unavailable."
            )

    def _validate_dependencies_completed(
        self,
        connection,
        owner_id: str,
        task_id: str,
    ) -> None:
        blockers = connection.execute(
            """
            SELECT dependency.title
            FROM workspace_task_dependencies AS d
            JOIN workspace_tasks AS dependency
              ON dependency.id = d.depends_on_task_id
            WHERE d.owner_id = ? AND d.task_id = ?
              AND dependency.owner_id = ? AND dependency.status != 'completed'
            LIMIT 1
            """,
            (owner_id, task_id, owner_id),
        ).fetchone()
        if blockers is not None:
            raise WorkspaceTaskConflictError(
                "Complete the task's dependencies before completing it."
            )

    def _dependency_graph(self, connection, owner_id: str) -> dict[str, set[str]]:
        rows = connection.execute(
            """
            SELECT t.id, d.depends_on_task_id
            FROM workspace_tasks AS t
            LEFT JOIN workspace_task_dependencies AS d
              ON d.task_id = t.id AND d.owner_id = t.owner_id
            WHERE t.owner_id = ?
            """,
            (owner_id,),
        ).fetchall()
        graph: dict[str, set[str]] = {}
        for row in rows:
            graph.setdefault(row["id"], set())
            if row["depends_on_task_id"] is not None:
                graph[row["id"]].add(row["depends_on_task_id"])
        return graph

    @staticmethod
    def _has_cycle(graph: dict[str, set[str]]) -> bool:
        dependents: dict[str, list[str]] = {node: [] for node in graph}
        remaining_dependencies = {
            node: len(dependencies) for node, dependencies in graph.items()
        }
        for task_id, dependencies in graph.items():
            for dependency_id in dependencies:
                dependents.setdefault(dependency_id, []).append(task_id)
                remaining_dependencies.setdefault(dependency_id, 0)
        ready = [
            task_id
            for task_id, count in remaining_dependencies.items()
            if count == 0
        ]
        visited = 0
        while ready:
            completed = ready.pop()
            visited += 1
            for dependent in dependents.get(completed, []):
                remaining_dependencies[dependent] -= 1
                if remaining_dependencies[dependent] == 0:
                    ready.append(dependent)
        return visited != len(remaining_dependencies)

    @staticmethod
    def _replace_categories(
        connection,
        task_id: str,
        category_ids: list[str],
    ) -> None:
        connection.execute(
            "DELETE FROM workspace_task_category_assignments WHERE task_id = ?",
            (task_id,),
        )
        connection.executemany(
            """
            INSERT INTO workspace_task_category_assignments (task_id, category_id)
            VALUES (?, ?)
            """,
            [(task_id, category_id) for category_id in category_ids],
        )

    @staticmethod
    def _write_history(
        connection,
        owner_id: str,
        task_id: str,
        action: str,
        changed_fields: list[str],
    ) -> None:
        connection.execute(
            """
            INSERT INTO workspace_task_history
                (id, owner_id, task_id, action, changed_fields)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                owner_id,
                task_id,
                action,
                json.dumps(sorted(set(changed_fields))),
            ),
        )

    @staticmethod
    def _unique_ids(values: list[str]) -> list[str]:
        return list(dict.fromkeys(str(value) for value in values))

    @staticmethod
    def _normalize_datetime(value: datetime | None) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Task due dates must include a timezone.")
        return value.astimezone(timezone.utc).isoformat()

    @staticmethod
    def _validate_recurrence(
        due_at: datetime | None,
        recurrence_rule: str | None,
        recurrence_timezone: str | None,
    ) -> None:
        if recurrence_rule is None:
            return
        if recurrence_rule not in {"daily", "weekly", "monthly"}:
            raise WorkspaceTaskConflictError("Unsupported task recurrence rule.")
        if due_at is None:
            raise WorkspaceTaskConflictError(
                "Recurring tasks must have a due date and time."
            )
        if not recurrence_timezone:
            raise WorkspaceTaskConflictError(
                "Recurring tasks must have an IANA timezone."
            )
        try:
            ZoneInfo(recurrence_timezone)
        except ZoneInfoNotFoundError as exc:
            raise WorkspaceTaskConflictError(
                "The task timezone is not recognized."
            ) from exc

    @staticmethod
    def _next_recurrence_due_at(
        due_at: str | None,
        recurrence_rule: str | None,
        recurrence_timezone: str | None,
    ) -> str:
        if due_at is None or recurrence_rule is None or recurrence_timezone is None:
            raise RuntimeError("Recurring task data is incomplete.")
        return next_recurrence_datetime(
            datetime.fromisoformat(due_at),
            recurrence_rule,
            recurrence_timezone,
        ).isoformat()
