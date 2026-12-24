from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from backend.application.workspace_tasks import WorkspaceTasksService
from backend.database.connection import DatabaseService
from backend.services.personal.knowledge import KnowledgeLibraryService
from backend.services.personal.text import overlap_terms, rank

STAGES = ("idea", "planning", "in_progress", "on_hold", "completed")


class ProjectError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ProjectService:
    """Project workspace layered on the existing workspace projects/tasks tables."""

    def __init__(self, database: DatabaseService, tasks: WorkspaceTasksService, knowledge: KnowledgeLibraryService) -> None:
        self._db = database
        self._tasks = tasks
        self._knowledge = knowledge

    # ---------------------------------------------------------------- projects
    def create_project(
        self,
        owner_id: str,
        *,
        name: str,
        description: str = "",
        goals: list[str] | None = None,
        priority: str = "normal",
        deadline_at: str | None = None,
        stage: str = "planning",
    ) -> dict[str, Any]:
        if stage not in STAGES:
            raise ProjectError("Invalid project stage.")
        project = self._tasks.create_project(owner_id, name=name.strip(), description=description)
        with self._db.connect() as connection:
            connection.execute(
                "UPDATE workspace_projects SET goals = ?, priority = ?, deadline_at = ?, stage = ? WHERE id = ? AND owner_id = ?",
                (json.dumps([g.strip() for g in (goals or []) if g.strip()]), priority, deadline_at, stage, project["id"], owner_id),
            )
        self._history(owner_id, str(project["id"]), "created", name)
        return self.get_project(owner_id, str(project["id"])) or {}

    def update_project(
        self,
        owner_id: str,
        project_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        goals: list[str] | None = None,
        priority: str | None = None,
        deadline_at: str | None = None,
        deadline_supplied: bool = False,
        stage: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any] | None:
        if stage is not None and stage not in STAGES:
            raise ProjectError("Invalid project stage.")
        if self._tasks.get_project(owner_id, project_id) is None:
            return None
        if name is not None or description is not None or status is not None:
            self._tasks.update_project(owner_id, project_id, name=name, description=description, status=status)
        sets: list[str] = []
        params: list[Any] = []
        for column, value in (("priority", priority), ("stage", stage)):
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(value)
        if goals is not None:
            sets.append("goals = ?")
            params.append(json.dumps([g.strip() for g in goals if g.strip()]))
        if deadline_supplied:
            sets.append("deadline_at = ?")
            params.append(deadline_at)
        if sets:
            with self._db.connect() as connection:
                connection.execute(f"UPDATE workspace_projects SET {', '.join(sets)}, updated_at = ? WHERE id = ? AND owner_id = ?", [*params, _now(), project_id, owner_id])
        self._history(owner_id, project_id, "updated", ", ".join(k for k, v in (("name", name), ("description", description), ("goals", goals), ("priority", priority), ("stage", stage), ("status", status)) if v is not None))
        return self.get_project(owner_id, project_id)

    def get_project(self, owner_id: str, project_id: str) -> dict[str, Any] | None:
        with self._db.connect() as connection:
            row = connection.execute("SELECT * FROM workspace_projects WHERE id = ? AND owner_id = ?", (project_id, owner_id)).fetchone()
            if row is None:
                return None
            milestones = [dict(r) for r in connection.execute("SELECT * FROM project_milestones WHERE project_id = ? AND owner_id = ? ORDER BY position, created_at", (project_id, owner_id))]
            decisions = [dict(r) for r in connection.execute("SELECT * FROM project_decisions WHERE project_id = ? AND owner_id = ? ORDER BY decided_at DESC", (project_id, owner_id))]
            history = [dict(r) for r in connection.execute("SELECT action, detail, created_at FROM project_history WHERE project_id = ? AND owner_id = ? ORDER BY sequence DESC LIMIT 50", (project_id, owner_id))]
            links = [dict(r) for r in connection.execute(
                """
                SELECT l.id, l.knowledge_id, l.relevance_score, l.reason, l.status, k.title, k.kind, k.url, k.origin, k.source_date
                FROM project_knowledge_links l JOIN knowledge_items k ON k.id = l.knowledge_id
                WHERE l.project_id = ? AND l.owner_id = ? ORDER BY l.relevance_score DESC
                """,
                (project_id, owner_id),
            )]
            doc_count = connection.execute("SELECT COUNT(*) AS c FROM knowledge_items WHERE project_id = ? AND owner_id = ?", (project_id, owner_id)).fetchone()["c"]
        tasks = self._tasks.list_tasks(owner_id, project_id=project_id, limit=500)
        project = {k: row[k] for k in row.keys()}
        project["goals"] = json.loads(project.get("goals") or "[]")
        project.update(
            milestones=milestones, decisions=decisions, history=history, tasks=tasks,
            knowledge_links=links, linked_knowledge=[l for l in links if l["status"] == "accepted"],
            suggested_knowledge=[l for l in links if l["status"] == "suggested"],
            attached_item_count=doc_count, progress=self._progress(tasks, milestones),
        )
        return project

    def list_projects(self, owner_id: str, *, include_archived: bool = False) -> list[dict[str, Any]]:
        out = []
        for base in self._tasks.list_projects(owner_id, include_archived=include_archived):
            detail = self.get_project(owner_id, str(base["id"]))
            if detail:
                detail = {k: v for k, v in detail.items() if k not in {"history", "knowledge_links"}}
                out.append(detail)
        return out

    @staticmethod
    def _progress(tasks: list[dict[str, Any]], milestones: list[dict[str, Any]]) -> dict[str, Any]:
        done_tasks = sum(1 for t in tasks if t["status"] == "completed")
        done_ms = sum(1 for m in milestones if m["status"] == "done")
        parts = []
        if tasks:
            parts.append(done_tasks / len(tasks))
        if milestones:
            parts.append(done_ms / len(milestones))
        return {"percent": round(100 * sum(parts) / len(parts)) if parts else 0, "tasks_done": done_tasks, "tasks_total": len(tasks), "milestones_done": done_ms, "milestones_total": len(milestones)}

    # -------------------------------------------------------------- milestones
    def add_milestone(self, owner_id: str, project_id: str, *, title: str, description: str = "", due_at: str | None = None) -> dict[str, Any]:
        self._require_project(owner_id, project_id)
        if not title.strip():
            raise ProjectError("Milestone title is required.")
        milestone_id = str(uuid4())
        with self._db.connect() as connection:
            position = connection.execute("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM project_milestones WHERE project_id = ?", (project_id,)).fetchone()["p"]
            connection.execute(
                "INSERT INTO project_milestones (id, owner_id, project_id, title, description, due_at, position) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (milestone_id, owner_id, project_id, title.strip(), description, due_at, position),
            )
            row = connection.execute("SELECT * FROM project_milestones WHERE id = ?", (milestone_id,)).fetchone()
        self._history(owner_id, project_id, "milestone_added", title)
        return dict(row)

    def update_milestone(self, owner_id: str, milestone_id: str, *, title: str | None = None, description: str | None = None, due_at: str | None = None, due_supplied: bool = False, status: str | None = None) -> dict[str, Any] | None:
        if status is not None and status not in {"open", "done"}:
            raise ProjectError("Milestone status must be open or done.")
        with self._db.connect() as connection:
            row = connection.execute("SELECT * FROM project_milestones WHERE id = ? AND owner_id = ?", (milestone_id, owner_id)).fetchone()
            if row is None:
                return None
            sets, params = [], []
            for column, value in (("title", title), ("description", description), ("status", status)):
                if value is not None:
                    sets.append(f"{column} = ?")
                    params.append(value)
            if due_supplied:
                sets.append("due_at = ?")
                params.append(due_at)
            if status is not None:
                sets.append("completed_at = ?")
                params.append(_now() if status == "done" else None)
            if sets:
                connection.execute(f"UPDATE project_milestones SET {', '.join(sets)}, updated_at = ? WHERE id = ?", [*params, _now(), milestone_id])
            updated = connection.execute("SELECT * FROM project_milestones WHERE id = ?", (milestone_id,)).fetchone()
        if status is not None:
            self._history(owner_id, row["project_id"], f"milestone_{status}", updated["title"])
        return dict(updated)

    def delete_milestone(self, owner_id: str, milestone_id: str) -> bool:
        with self._db.connect() as connection:
            return connection.execute("DELETE FROM project_milestones WHERE id = ? AND owner_id = ?", (milestone_id, owner_id)).rowcount == 1

    def assign_task_to_milestone(self, owner_id: str, task_id: str, milestone_id: str | None) -> bool:
        with self._db.connect() as connection:
            if milestone_id and connection.execute("SELECT 1 FROM project_milestones WHERE id = ? AND owner_id = ?", (milestone_id, owner_id)).fetchone() is None:
                raise ProjectError("Milestone not found.")
            return connection.execute("UPDATE workspace_tasks SET milestone_id = ? WHERE id = ? AND owner_id = ?", (milestone_id, task_id, owner_id)).rowcount == 1

    # --------------------------------------------------------------- decisions
    def add_decision(self, owner_id: str, project_id: str, *, title: str, rationale: str = "") -> dict[str, Any]:
        self._require_project(owner_id, project_id)
        decision_id = str(uuid4())
        with self._db.connect() as connection:
            connection.execute("INSERT INTO project_decisions (id, owner_id, project_id, title, rationale) VALUES (?, ?, ?, ?, ?)", (decision_id, owner_id, project_id, title.strip(), rationale))
            row = connection.execute("SELECT * FROM project_decisions WHERE id = ?", (decision_id,)).fetchone()
        self._history(owner_id, project_id, "decision", title)
        return dict(row)

    # ------------------------------------------------- relevance (never silent)
    def project_corpus(self, owner_id: str, project_id: str) -> str:
        project = self.get_project(owner_id, project_id)
        if project is None:
            return ""
        parts = [project["name"], project["name"], project["description"], " ".join(project["goals"])]
        parts += [m["title"] for m in project["milestones"]] + [t["title"] for t in project["tasks"][:50]]
        parts += [l["title"] for l in project["linked_knowledge"]]
        return " ".join(parts)

    def suggest_links_for_item(self, owner_id: str, knowledge_id: str, *, threshold: float = 0.12, max_projects: int = 3) -> list[dict[str, Any]]:
        """Propose (never auto-assign) projects an item may be relevant to, with an explanation."""
        item = self._knowledge.get_item(owner_id, knowledge_id)
        if item is None:
            return []
        item_text = f"{item['title']} {item['summary']} {item['content'][:1500]} {item['topic']} {' '.join(item['tags'])}"
        projects = self._tasks.list_projects(owner_id)
        corpora = [(str(p["id"]), self.project_corpus(owner_id, str(p["id"]))) for p in projects]
        scores = rank(item_text, corpora)
        created: list[dict[str, Any]] = []
        for project_id, score in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:max_projects]:
            if score < threshold:
                continue
            corpus = dict(corpora)[project_id]
            terms = overlap_terms(item_text, corpus)
            name = next(p["name"] for p in projects if str(p["id"]) == project_id)
            reason = f"Shares key terms with project '{name}': {', '.join(terms)}." if terms else f"Textually similar to project '{name}'."
            with self._db.connect() as connection:
                existing = connection.execute("SELECT id, status FROM project_knowledge_links WHERE project_id = ? AND knowledge_id = ?", (project_id, knowledge_id)).fetchone()
                if existing is not None:
                    continue
                link_id = str(uuid4())
                connection.execute(
                    "INSERT INTO project_knowledge_links (id, owner_id, project_id, knowledge_id, relevance_score, reason) VALUES (?, ?, ?, ?, ?, ?)",
                    (link_id, owner_id, project_id, knowledge_id, round(score, 4), reason),
                )
            created.append({"id": link_id, "project_id": project_id, "project_name": name, "knowledge_id": knowledge_id, "relevance_score": round(score, 4), "reason": reason, "status": "suggested"})
        return created

    def decide_link(self, owner_id: str, link_id: str, *, accept: bool) -> dict[str, Any] | None:
        with self._db.connect() as connection:
            row = connection.execute("SELECT * FROM project_knowledge_links WHERE id = ? AND owner_id = ?", (link_id, owner_id)).fetchone()
            if row is None:
                return None
            connection.execute("UPDATE project_knowledge_links SET status = ?, decided_at = ? WHERE id = ?", ("accepted" if accept else "rejected", _now(), link_id))
            updated = connection.execute("SELECT * FROM project_knowledge_links WHERE id = ?", (link_id,)).fetchone()
        if accept:
            self._history(owner_id, row["project_id"], "knowledge_linked", row["reason"])
        return dict(updated)

    def list_suggested_links(self, owner_id: str) -> list[dict[str, Any]]:
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT l.id, l.project_id, p.name AS project_name, l.knowledge_id, k.title, k.origin, k.source_date, k.url,
                       l.relevance_score, l.reason, l.status
                FROM project_knowledge_links l
                JOIN knowledge_items k ON k.id = l.knowledge_id
                JOIN workspace_projects p ON p.id = l.project_id
                WHERE l.owner_id = ? AND l.status = 'suggested' ORDER BY l.relevance_score DESC LIMIT 100
                """,
                (owner_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ----------------------------------------------------------------- helpers
    def _require_project(self, owner_id: str, project_id: str) -> None:
        if self._tasks.get_project(owner_id, project_id) is None:
            raise ProjectError("Project not found.")

    def _history(self, owner_id: str, project_id: str, action: str, detail: str) -> None:
        with self._db.connect() as connection:
            connection.execute("INSERT INTO project_history (id, owner_id, project_id, action, detail) VALUES (?, ?, ?, ?, ?)", (str(uuid4()), owner_id, project_id, action, detail[:500]))
