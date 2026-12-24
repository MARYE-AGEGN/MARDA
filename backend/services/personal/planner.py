from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from backend.application.calendar_events import CalendarEventsService
from backend.application.reminders import ReminderService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.services.personal.calendar_sync import CalendarSyncService
from backend.services.personal.permissions import PermissionBroker
from backend.services.personal.projects import ProjectService
from backend.services.personal.settings_store import SettingsStore
from backend.services.personal.timeutil import day_bounds, free_slots, get_zone, parse_when

_PRIORITY_ORDER = {"high": 0, "normal": 1, "low": 2}


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _hhmm(value: str, fallback: time) -> time:
    try:
        h, m = value.split(":")
        return time(int(h), int(m))
    except (ValueError, AttributeError):
        return fallback


class PlannerService:
    """Daily/weekly planning and approval-gated scheduling. Never overwrites calendar commitments."""

    def __init__(
        self,
        tasks: WorkspaceTasksService,
        events: CalendarEventsService,
        reminders: ReminderService,
        projects: ProjectService,
        calendar_sync: CalendarSyncService,
        broker: PermissionBroker,
        settings: SettingsStore,
    ) -> None:
        self._tasks, self._events, self._reminders = tasks, events, reminders
        self._projects, self._calendar, self._broker, self._settings = projects, calendar_sync, broker, settings
        broker.register("task.create", self._exec_task_create)
        broker.register("task.update", self._exec_task_update)
        broker.register("reminder.create", self._exec_reminder_create)
        broker.register("calendar.event.create", self._exec_event_create)
        broker.register("project.create", self._exec_project_create)
        broker.register("plan.apply", self._exec_plan_apply)
        broker.register("knowledge.link_project", self._exec_link)
        broker.register("calendar.event.push", self._exec_event_push)

    # ------------------------------------------------------------- context
    def _tz(self, owner_id: str) -> str:
        return self._settings.get(owner_id, "timezone")

    def _window(self, owner_id: str) -> tuple[time, time]:
        cfg = self._settings.all(owner_id)
        return _hhmm(cfg["work_start"], time(9, 0)), _hhmm(cfg["work_end"], time(18, 0))

    def _open_tasks(self, owner_id: str) -> list[dict[str, Any]]:
        return [t for t in self._tasks.list_tasks(owner_id, limit=500) if t["status"] != "completed"]

    def _busy(self, owner_id: str, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        return [(_dt(e["starts_at"]), _dt(e["ends_at"])) for e in self._events.list_events(owner_id, start=start, end=end, limit=500)]

    # --------------------------------------------------------------- views
    def daily_planner(self, owner_id: str, day: date | None = None) -> dict[str, Any]:
        tz = self._tz(owner_id)
        zone = get_zone(tz)
        day = day or datetime.now(zone).date()
        start, end = day_bounds(day, tz)
        events = self._events.list_events(owner_id, start=start, end=end, limit=200)
        tasks = self._open_tasks(owner_id)
        due, overdue = [], []
        for t in tasks:
            d = _dt(t["due_at"])
            if d is None:
                continue
            if start <= d < end:
                due.append(t)
            elif d < start:
                overdue.append(t)
        reminders = [r for r in self._reminders.list_reminders(owner_id, include_inactive=False) if (rd := _dt(r["scheduled_at"])) and start <= rd < end]
        with self._tasks._database.connect() as connection:  # milestones due that day
            ms = [dict(r) for r in connection.execute("SELECT m.id, m.title, m.due_at, p.name AS project_name FROM project_milestones m JOIN workspace_projects p ON p.id = m.project_id WHERE m.owner_id = ? AND m.status = 'open' AND m.due_at IS NOT NULL", (owner_id,))]
        milestones = [m for m in ms if (md := _dt(m["due_at"])) and start <= md < end]
        ws, we = self._window(owner_id)
        slots = free_slots(day, [(_dt(e["starts_at"]), _dt(e["ends_at"])) for e in events], tz_name=tz, work_start=ws, work_end=we)
        return {
            "date": day.isoformat(), "timezone": tz, "events": events, "tasks_due": sorted(due, key=lambda t: _PRIORITY_ORDER.get(t["priority"], 1)),
            "overdue": overdue, "reminders": reminders, "milestones": milestones,
            "free_slots": [{"start": s.isoformat(), "end": e.isoformat(), "minutes": int((e - s).total_seconds() // 60)} for s, e in slots],
        }

    def weekly_planner(self, owner_id: str, week_start: date | None = None) -> dict[str, Any]:
        tz = self._tz(owner_id)
        today = datetime.now(get_zone(tz)).date()
        week_start = week_start or today - timedelta(days=today.weekday())
        days = [self.daily_planner(owner_id, week_start + timedelta(days=i)) for i in range(7)]
        return {"week_start": week_start.isoformat(), "timezone": tz, "days": days}

    def overdue(self, owner_id: str, *, this_week_only: bool = False) -> list[dict[str, Any]]:
        tz = self._tz(owner_id)
        now = datetime.now(timezone.utc)
        floor = None
        if this_week_only:
            local = now.astimezone(get_zone(tz))
            floor = day_bounds(local.date() - timedelta(days=local.weekday()), tz)[0]
        out = []
        for t in self._open_tasks(owner_id):
            d = _dt(t["due_at"])
            if d and d < now and (floor is None or d >= floor):
                out.append({**t, "days_overdue": max(1, (now - d).days)})
        return sorted(out, key=lambda t: t["due_at"])

    def month_calendar(self, owner_id: str, year: int, month: int) -> dict[str, Any]:
        tz = self._tz(owner_id)
        first = date(year, month, 1)
        nxt = date(year + (month == 12), (month % 12) + 1, 1)
        start, end = day_bounds(first, tz)[0], day_bounds(nxt, tz)[0]
        events = self._events.list_events(owner_id, start=start, end=end, limit=500)
        tasks = [t for t in self._open_tasks(owner_id) if (d := _dt(t["due_at"])) and start <= d < end]
        return {"year": year, "month": month, "timezone": tz, "events": events, "tasks": tasks}

    # ------------------------------------------------------- recommendations
    def plan_day(self, owner_id: str, day: date | None = None, *, block_minutes: int | None = None) -> dict[str, Any]:
        """Recommend focus blocks in free time. Creates ONE approval request - nothing is written to the calendar."""
        tz = self._tz(owner_id)
        zone = get_zone(tz)
        now = datetime.now(zone)
        day = day or now.date()
        minutes = block_minutes or int(self._settings.get(owner_id, "default_task_minutes") or 60)
        start, end = day_bounds(day, tz)
        busy = self._busy(owner_id, start, end)
        ws, we = self._window(owner_id)
        candidates = sorted(self._open_tasks(owner_id), key=lambda t: (_PRIORITY_ORDER.get(t["priority"], 1), t["due_at"] or "9999"))
        slots = free_slots(day, busy, tz_name=tz, work_start=ws, work_end=we, not_before=now if day == now.date() else None)
        blocks, remaining = [], list(candidates)
        for s, e in slots:
            cursor = s
            while remaining and e - cursor >= timedelta(minutes=min(minutes, 30)):
                task = remaining.pop(0)
                length = min(timedelta(minutes=minutes), e - cursor)
                blocks.append({"task_id": task["id"], "title": f"Focus: {task['title']}", "starts_at": cursor.isoformat(), "ends_at": (cursor + length).isoformat(), "timezone": tz, "priority": task["priority"], "due_at": task["due_at"]})
                cursor += length + timedelta(minutes=10)
        rationale = (f"{len(blocks)} focus block(s) placed only in free time between {ws:%H:%M}-{we:%H:%M} on {day.isoformat()}, ordered by priority then deadline. "
                     f"{len(busy)} existing commitment(s) were left untouched. {len(remaining)} task(s) did not fit.")
        result: dict[str, Any] = {"date": day.isoformat(), "timezone": tz, "blocks": blocks, "unscheduled": [t["title"] for t in remaining[:20]], "rationale": rationale, "proposal": None}
        if blocks:
            result["proposal"] = self._broker.request(owner_id, action_type="plan.apply", summary=f"Schedule {len(blocks)} focus block(s) for {day.isoformat()}", payload={"events": blocks}, risk="medium", requested_by="planner")
        return result

    def allocate_time(self, owner_id: str, project_id: str, *, hours: float = 4.0, days: int = 5, label: str | None = None) -> dict[str, Any]:
        project = self._tasks.get_project(owner_id, project_id)
        if project is None:
            raise ValueError("Project not found.")
        tz = self._tz(owner_id)
        zone = get_zone(tz)
        now = datetime.now(zone)
        ws, we = self._window(owner_id)
        needed, blocks = timedelta(hours=hours), []
        for offset in range(days + 2):
            if needed <= timedelta(0):
                break
            day = now.date() + timedelta(days=offset)
            if day.weekday() >= 5:
                continue
            start, end = day_bounds(day, tz)
            slots = free_slots(day, self._busy(owner_id, start, end) + [(datetime.fromisoformat(b["starts_at"]), datetime.fromisoformat(b["ends_at"])) for b in blocks], tz_name=tz, work_start=ws, work_end=we, min_minutes=45, not_before=now if offset == 0 else None)
            if not slots:
                continue
            s, e = max(slots, key=lambda x: x[1] - x[0])
            length = min(needed, e - s, timedelta(hours=2))
            blocks.append({"title": f"{label or 'Work on'}: {project['name']}", "starts_at": s.isoformat(), "ends_at": (s + length).isoformat(), "timezone": tz})
            needed -= length
        placed = hours - needed.total_seconds() / 3600
        result: dict[str, Any] = {"project": project["name"], "hours_requested": hours, "hours_placed": round(placed, 2), "blocks": blocks, "proposal": None,
                                  "rationale": f"Placed {placed:.1f}h of {hours:.1f}h in free weekday slots only (max 2h per day). Existing events were not moved."}
        if blocks:
            result["proposal"] = self._broker.request(owner_id, action_type="plan.apply", summary=f"Schedule {placed:.1f}h for project '{project['name']}'", payload={"events": blocks}, requested_by="planner")
        return result

    def reading_or_writing_schedule(self, owner_id: str, kind: str, topic: str, *, hours: float = 3.0) -> dict[str, Any]:
        with self._tasks._database.connect() as connection:
            row = connection.execute("SELECT id FROM workspace_projects WHERE owner_id = ? AND status = 'active' ORDER BY updated_at DESC LIMIT 1", (owner_id,)).fetchone()
        placeholder = {"id": row["id"] if row else None, "name": topic or kind}
        if placeholder["id"] is None:
            raise ValueError("Create a project first so time can be allocated to it.")
        return self.allocate_time(owner_id, placeholder["id"], hours=hours, label="Reading" if kind == "reading" else "Writing")

    # ---------------------------------------------------------- proposals
    def propose_task(self, owner_id: str, *, title: str, description: str = "", priority: str = "normal", due_at: datetime | None = None, project_id: str | None = None, requested_by: str = "agent", rationale: str = "") -> dict[str, Any]:
        return self._broker.request(owner_id, action_type="task.create", summary=f"Create task: {title}" + (f" ({rationale})" if rationale else ""), payload={"title": title, "description": description, "priority": priority, "due_at": due_at.isoformat() if due_at else None, "project_id": project_id}, risk="low", requested_by=requested_by)

    def propose_reschedule(self, owner_id: str, task_id: str, new_due: datetime) -> dict[str, Any]:
        task = self._tasks.get_task(owner_id, task_id)
        if task is None:
            raise ValueError("Task not found.")
        return self._broker.request(owner_id, action_type="task.update", summary=f"Move '{task['title']}' to {new_due.astimezone(get_zone(self._tz(owner_id))):%a %d %b %H:%M}", payload={"task_id": task_id, "due_at": new_due.isoformat()}, risk="low", requested_by="planner")

    def propose_reminder(self, owner_id: str, *, title: str, when: datetime, description: str = "", requested_by: str = "agent") -> dict[str, Any]:
        return self._broker.request(owner_id, action_type="reminder.create", summary=f"Remind you: {title} ({when.astimezone(get_zone(self._tz(owner_id))):%a %d %b %H:%M})", payload={"title": title, "description": description, "scheduled_at": when.isoformat(), "timezone": self._tz(owner_id)}, risk="low", requested_by=requested_by)

    def find_task(self, owner_id: str, text: str) -> dict[str, Any] | None:
        needle = text.strip().lower().strip("'\"")
        matches = [t for t in self._open_tasks(owner_id) if needle and (needle in t["title"].lower() or t["title"].lower() in needle)]
        return matches[0] if len(matches) >= 1 else None

    # ----------------------------------------------------------- executors
    def _exec_task_create(self, owner_id: str, p: dict[str, Any]) -> dict[str, Any]:
        task = self._tasks.create_task(owner_id, title=p["title"], description=p.get("description", ""), priority=p.get("priority", "normal"), due_at=_dt(p.get("due_at")), project_id=p.get("project_id"))
        if p.get("milestone_id"):
            self._projects.assign_task_to_milestone(owner_id, str(task["id"]), p["milestone_id"])
        return {"task_id": task["id"], "title": task["title"]}

    def _exec_task_update(self, owner_id: str, p: dict[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if "due_at" in p:
            fields.update(due_at=_dt(p["due_at"]), due_at_supplied=True)
        for key in ("status", "priority", "title"):
            if key in p:
                fields[key] = p[key]
        updated = self._tasks.update_task(owner_id, p["task_id"], **fields)
        if updated is None:
            raise ValueError("Task no longer exists.")
        return {"task_id": p["task_id"], "due_at": updated["due_at"]}

    def _exec_reminder_create(self, owner_id: str, p: dict[str, Any]) -> dict[str, Any]:
        reminder = self._reminders.create_reminder(owner_id, title=p["title"], description=p.get("description", ""), scheduled_at=_dt(p["scheduled_at"]), timezone_name=p.get("timezone", "UTC"), task_id=p.get("task_id"))
        return {"reminder_id": reminder["id"]}

    def _exec_event_create(self, owner_id: str, p: dict[str, Any]) -> dict[str, Any]:
        starts, ends = _dt(p["starts_at"]), _dt(p["ends_at"])
        clashes = self._calendar.conflicts(owner_id, starts, ends)
        if clashes and not p.get("allow_conflict"):
            raise ValueError(f"Conflicts with existing commitment '{clashes[0]['title']}'. Nothing was changed.")
        event = self._events.create_event(owner_id, title=p["title"], description=p.get("description", ""), starts_at=starts, ends_at=ends, timezone_name=p.get("timezone", "UTC"))
        return {"event_id": event["id"]}

    def _exec_project_create(self, owner_id: str, p: dict[str, Any]) -> dict[str, Any]:
        project = self._projects.create_project(owner_id, name=p["name"], description=p.get("description", ""), goals=p.get("goals"), priority=p.get("priority", "normal"), deadline_at=p.get("deadline_at"))
        for index, m in enumerate(p.get("milestones", [])):
            self._projects.add_milestone(owner_id, project["id"], title=m["title"], due_at=m.get("due_at"))
        created_tasks = []
        for t in p.get("tasks", []):
            ms = None
            if t.get("milestone") is not None:
                ms_list = self._projects.get_project(owner_id, project["id"])["milestones"]
                ms = next((m["id"] for m in ms_list if m["title"] == t["milestone"]), None)
            task = self._tasks.create_task(owner_id, title=t["title"], description=t.get("description", ""), priority=t.get("priority", "normal"), due_at=_dt(t.get("due_at")), project_id=project["id"])
            if ms:
                self._projects.assign_task_to_milestone(owner_id, str(task["id"]), ms)
            created_tasks.append(task["id"])
        return {"project_id": project["id"], "tasks": created_tasks}

    def _exec_plan_apply(self, owner_id: str, p: dict[str, Any]) -> dict[str, Any]:
        created, skipped = [], []
        for ev in p.get("events", []):
            starts, ends = _dt(ev["starts_at"]), _dt(ev["ends_at"])
            clashes = self._calendar.conflicts(owner_id, starts, ends)
            if clashes:
                skipped.append({"title": ev["title"], "conflicts_with": clashes[0]["title"]})
                continue
            event = self._events.create_event(owner_id, title=ev["title"][:200], description=ev.get("description", ""), starts_at=starts, ends_at=ends, timezone_name=ev.get("timezone", "UTC"))
            created.append(event["id"])
        if p.get("events") and not created and skipped:
            raise ValueError("Every proposed block now conflicts with an existing commitment. Nothing was changed.")
        return {"created_events": created, "skipped_due_to_conflict": skipped}

    def _exec_link(self, owner_id: str, p: dict[str, Any]) -> dict[str, Any]:
        link = self._projects.decide_link(owner_id, p["link_id"], accept=True)
        if link is None:
            raise ValueError("Link suggestion no longer exists.")
        return {"link_id": link["id"], "status": link["status"]}

    def _exec_event_push(self, owner_id: str, p: dict[str, Any]) -> dict[str, Any]:
        return self._calendar.push_event(owner_id, p["event_id"])
