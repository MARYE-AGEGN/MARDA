from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, time, timedelta, timezone
from typing import Any
from uuid import uuid4

from backend.application.calendar_events import CalendarEventsService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.database.connection import DatabaseService
from backend.services.personal.cronutil import CronError, next_cron_datetime, validate_cron
from backend.services.personal.knowledge import KnowledgeLibraryService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.planner import PlannerService
from backend.services.personal.projects import ProjectService
from backend.services.personal.research_trends import ResearchAndTrendsService
from backend.services.personal.settings_store import SettingsStore
from backend.services.personal.timeutil import day_bounds, get_zone

logger = logging.getLogger(__name__)

DEFAULT_ROUTINES = (
    {
        "kind": "morning_briefing",
        "name": "Morning Briefing",
        "enabled": True,
        "time_of_day": "08:00",
        "weekday": None,
        "interval_minutes": None,
        "cron_expr": "0 8 * * *",
        "misfire_grace_seconds": 1800,
        "misfire_policy": "skip",
    },
    {
        "kind": "daily_review",
        "name": "Daily Review",
        "enabled": True,
        "time_of_day": "18:30",
        "weekday": None,
        "interval_minutes": None,
        "cron_expr": "30 18 * * *",
        "misfire_grace_seconds": 1800,
        "misfire_policy": "skip",
    },
    {
        "kind": "weekly_review",
        "name": "Weekly Review",
        "enabled": True,
        "time_of_day": "18:00",
        "weekday": 6,
        "interval_minutes": None,
        "cron_expr": "0 18 * * 0",
        "misfire_grace_seconds": 1800,
        "misfire_policy": "skip",
    },
    {
        "kind": "research_poll",
        "name": "Research Source Monitor",
        "enabled": False,
        "time_of_day": "09:00",
        "weekday": None,
        "interval_minutes": 180,
        "cron_expr": "",
        "misfire_grace_seconds": 1800,
        "misfire_policy": "run_once",
    },
    {
        "kind": "retention_purge",
        "name": "Knowledge Retention Check",
        "enabled": True,
        "time_of_day": "03:00",
        "weekday": None,
        "interval_minutes": None,
        "cron_expr": "0 3 * * *",
        "misfire_grace_seconds": 3600,
        "misfire_policy": "run_once",
    },
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _compute_next_run(
    *,
    now: datetime,
    time_of_day: str,
    weekday: int | None,
    interval_minutes: int | None,
    tz_name: str,
    cron_expr: str = "",
) -> str:
    clean_cron = (cron_expr or "").strip()
    if clean_cron and not interval_minutes:
        return next_cron_datetime(clean_cron, now, tz_name).isoformat()
    zone = get_zone(tz_name)
    local_now = now.astimezone(zone)
    if interval_minutes:
        return (now + timedelta(minutes=interval_minutes)).astimezone(timezone.utc).isoformat()
    try:
        hh, mm = (int(x) for x in time_of_day.split(":"))
        target_time = time(hh, mm)
    except (ValueError, AttributeError):
        target_time = time(8, 0)
    candidate_date = local_now.date()
    if weekday is not None:
        days_ahead = (weekday - candidate_date.weekday()) % 7
        candidate_date = candidate_date + timedelta(days=days_ahead)
    candidate = datetime.combine(candidate_date, target_time, tzinfo=zone)
    if candidate <= local_now:
        candidate += timedelta(days=7 if weekday is not None else 1)
    return candidate.astimezone(timezone.utc).isoformat()


class RoutineError(ValueError):
    pass


class RoutineService:
    """Owner-controlled proactive briefings, reviews, research polling and retention checks."""

    def __init__(
        self,
        database: DatabaseService,
        settings: SettingsStore,
        notifications: NotificationService,
        tasks: WorkspaceTasksService,
        events: CalendarEventsService,
        projects: ProjectService,
        knowledge: KnowledgeLibraryService,
        planner: PlannerService,
        research: ResearchAndTrendsService,
        social_hub: Any | None = None,
    ) -> None:
        self._db = database
        self._settings = settings
        self._notifications = notifications
        self._tasks = tasks
        self._events = events
        self._projects = projects
        self._knowledge = knowledge
        self._planner = planner
        self._research = research
        self._social_hub = social_hub

    def ensure_defaults(self, owner_id: str) -> None:
        tz = self._settings.get(owner_id, "timezone")
        now = _now()
        with self._db.connect() as connection:
            for item in DEFAULT_ROUTINES:
                existing = connection.execute(
                    "SELECT id FROM routines WHERE owner_id = ? AND kind = ?",
                    (owner_id, item["kind"]),
                ).fetchone()
                if existing is not None:
                    continue
                next_run = _compute_next_run(
                    now=now,
                    time_of_day=item["time_of_day"],
                    weekday=item["weekday"],
                    interval_minutes=item["interval_minutes"],
                    tz_name=tz,
                    cron_expr=str(item.get("cron_expr") or ""),
                )
                connection.execute(
                    """
                    INSERT INTO routines (
                        id, owner_id, kind, name, enabled, time_of_day, weekday,
                        interval_minutes, timezone, next_run_at,
                        cron_expr, misfire_grace_seconds, misfire_policy
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid4()), owner_id, item["kind"], item["name"],
                        1 if item["enabled"] else 0, item["time_of_day"], item["weekday"],
                        item["interval_minutes"], tz, next_run,
                        str(item.get("cron_expr") or ""),
                        int(item.get("misfire_grace_seconds") or 1800),
                        str(item.get("misfire_policy") or "skip"),
                    ),
                )

    def list_routines(self, owner_id: str) -> list[dict[str, Any]]:
        self.ensure_defaults(owner_id)
        with self._db.connect() as connection:
            rows = connection.execute("SELECT * FROM routines WHERE owner_id = ? ORDER BY kind", (owner_id,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d["enabled"])
            out.append(d)
        return out

    def update_routine(
        self,
        owner_id: str,
        routine_id: str,
        *,
        name: str | None = None,
        enabled: bool | None = None,
        time_of_day: str | None = None,
        weekday: int | None = None,
        weekday_supplied: bool = False,
        interval_minutes: int | None = None,
        interval_supplied: bool = False,
        timezone_name: str | None = None,
        cron_expr: str | None = None,
        cron_supplied: bool = False,
        misfire_grace_seconds: int | None = None,
        misfire_policy: str | None = None,
    ) -> dict[str, Any] | None:
        self.ensure_defaults(owner_id)
        with self._db.connect() as connection:
            row = connection.execute("SELECT * FROM routines WHERE id = ? AND owner_id = ?", (routine_id, owner_id)).fetchone()
            if row is None:
                return None
            new_name = name.strip() if name is not None and name.strip() else row["name"]
            new_enabled = (1 if enabled else 0) if enabled is not None else row["enabled"]
            new_time = time_of_day if time_of_day is not None else row["time_of_day"]
            if new_time:
                try:
                    hh, mm = (int(p) for p in new_time.split(":"))
                    if not (0 <= hh <= 23 and 0 <= mm <= 59):
                        raise ValueError
                except ValueError as exc:
                    raise RoutineError("time_of_day must be HH:MM (24h).") from exc
            new_weekday = weekday if weekday_supplied else row["weekday"]
            if new_weekday is not None and not (0 <= new_weekday <= 6):
                raise RoutineError("weekday must be between 0 (Mon) and 6 (Sun).")
            new_interval = interval_minutes if interval_supplied else row["interval_minutes"]
            if new_interval is not None and new_interval < 5:
                raise RoutineError("interval_minutes must be at least 5.")
            new_tz = timezone_name or row["timezone"]
            row_keys = set(row.keys())
            new_cron = str(row["cron_expr"] if "cron_expr" in row_keys else "")
            if cron_supplied:
                cleaned = (cron_expr or "").strip()
                if cleaned:
                    try:
                        new_cron = validate_cron(cleaned)
                    except CronError as exc:
                        raise RoutineError(str(exc)) from exc
                else:
                    new_cron = ""
            elif time_of_day is not None or weekday_supplied or interval_supplied:
                # Re-syncing simple time/weekday/interval fields clears an older custom cron unless explicitly supplied.
                new_cron = ""

            new_grace = int(row["misfire_grace_seconds"] if "misfire_grace_seconds" in row_keys else 1800)
            if misfire_grace_seconds is not None:
                if misfire_grace_seconds < 0:
                    raise RoutineError("misfire_grace_seconds cannot be negative.")
                new_grace = int(misfire_grace_seconds)

            new_policy = str(row["misfire_policy"] if "misfire_policy" in row_keys else "skip")
            if misfire_policy is not None:
                if misfire_policy not in {"skip", "run_once"}:
                    raise RoutineError("misfire_policy must be 'skip' or 'run_once'.")
                new_policy = misfire_policy

            next_run = _compute_next_run(
                now=_now(),
                time_of_day=new_time,
                weekday=new_weekday,
                interval_minutes=new_interval,
                tz_name=new_tz,
                cron_expr=new_cron,
            )
            connection.execute(
                """
                UPDATE routines
                SET name = ?, enabled = ?, time_of_day = ?, weekday = ?, interval_minutes = ?,
                    timezone = ?, next_run_at = ?, cron_expr = ?, misfire_grace_seconds = ?,
                    misfire_policy = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (
                    new_name, new_enabled, new_time, new_weekday, new_interval,
                    new_tz, next_run, new_cron, new_grace, new_policy, routine_id, owner_id,
                ),
            )
            updated = connection.execute("SELECT * FROM routines WHERE id = ?", (routine_id,)).fetchone()
        res = dict(updated)
        res["enabled"] = bool(res["enabled"])
        return res

    def list_runs(self, owner_id: str, *, kind: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        sql = """
            SELECT rr.*, r.kind, r.name
            FROM routine_runs rr JOIN routines r ON r.id = rr.routine_id
            WHERE rr.owner_id = ?
        """
        params: list[Any] = [owner_id]
        if kind:
            sql += " AND r.kind = ?"
            params.append(kind)
        sql += " ORDER BY rr.started_at DESC LIMIT ?"
        params.append(limit)
        with self._db.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["output"] = json.loads(d.pop("output_json") or "{}")
            out.append(d)
        return out

    def run_by_kind(self, owner_id: str, kind: str, *, run_key: str | None = None) -> dict[str, Any]:
        self.ensure_defaults(owner_id)
        with self._db.connect() as connection:
            row = connection.execute("SELECT id FROM routines WHERE owner_id = ? AND kind = ?", (owner_id, kind)).fetchone()
        if row is None:
            raise RoutineError(f"Unknown routine kind '{kind}'.")
        return self.run_now(owner_id, row["id"], run_key=run_key)

    def run_now(self, owner_id: str, routine_id: str, *, run_key: str | None = None) -> dict[str, Any]:
        self.ensure_defaults(owner_id)
        with self._db.connect() as connection:
            routine = connection.execute("SELECT * FROM routines WHERE id = ? AND owner_id = ?", (routine_id, owner_id)).fetchone()
        if routine is None:
            raise RoutineError("Routine not found.")
        key = run_key or f"manual:{uuid4()}"
        run_id = str(uuid4())
        with self._db.connect() as connection:
            try:
                connection.execute(
                    "INSERT INTO routine_runs (id, owner_id, routine_id, run_key, status) VALUES (?, ?, ?, ?, 'running')",
                    (run_id, owner_id, routine_id, key),
                )
            except sqlite3.IntegrityError:
                existing = connection.execute(
                    "SELECT rr.*, r.kind, r.name FROM routine_runs rr JOIN routines r ON r.id = rr.routine_id WHERE rr.routine_id = ? AND rr.run_key = ?",
                    (routine_id, key),
                ).fetchone()
                d = dict(existing)
                d["output"] = json.loads(d.pop("output_json") or "{}")
                d["duplicate_skipped"] = True
                return d

        try:
            output = self._execute_kind(owner_id, routine["kind"], routine["timezone"])
            with self._db.connect() as connection:
                connection.execute(
                    "UPDATE routine_runs SET status = 'succeeded', output_json = ?, finished_at = ? WHERE id = ?",
                    (json.dumps(output, default=str), _now().isoformat(), run_id),
                )
                connection.execute(
                    "UPDATE routines SET last_run_at = ?, last_status = 'succeeded' WHERE id = ?",
                    (_now().isoformat(), routine_id),
                )
        except Exception as exc:  # noqa: BLE001
            with self._db.connect() as connection:
                connection.execute(
                    "UPDATE routine_runs SET status = 'failed', error = ?, finished_at = ? WHERE id = ?",
                    (str(exc)[:500], _now().isoformat(), run_id),
                )
                connection.execute(
                    "UPDATE routines SET last_run_at = ?, last_status = 'failed' WHERE id = ?",
                    (_now().isoformat(), routine_id),
                )
            raise
        with self._db.connect() as connection:
            done_row = connection.execute(
                "SELECT rr.*, r.kind, r.name FROM routine_runs rr JOIN routines r ON r.id = rr.routine_id WHERE rr.id = ?",
                (run_id,),
            ).fetchone()
        d = dict(done_row)
        d["output"] = json.loads(d.pop("output_json") or "{}")
        d["duplicate_skipped"] = False
        return d

    def recover_interrupted_runs(self, owner_id: str) -> int:
        with self._db.connect() as connection:
            cur = connection.execute(
                """
                UPDATE routine_runs
                SET status = 'failed',
                    error = 'Interrupted by process restart',
                    finished_at = ?
                WHERE owner_id = ? AND status = 'running'
                """,
                (_now().isoformat(), owner_id),
            )
            return int(cur.rowcount or 0)

    def _record_misfire(
        self,
        *,
        owner_id: str,
        kind: str,
        scheduled_for: str,
        run_key: str,
        policy: str,
        overdue_seconds: float,
    ) -> None:
        detail = (
            f"Routine '{kind}' missed scheduled run {scheduled_for} by {int(overdue_seconds)}s; "
            f"policy={policy}."
        )
        now_iso = _now().isoformat()
        with self._db.connect() as connection:
            try:
                connection.execute(
                    """
                    INSERT INTO scheduler_job_history (
                        id, job_name, job_type, owner_id, run_key, status,
                        scheduled_for, started_at, finished_at, duration_ms, detail
                    )
                    VALUES (?, ?, 'routine', ?, ?, 'misfired', ?, ?, ?, 0.0, ?)
                    """,
                    (str(uuid4()), f"routine:{kind}", owner_id, run_key, scheduled_for, now_iso, now_iso, detail),
                )
                connection.execute(
                    """
                    UPDATE scheduler_jobs
                    SET misfire_count = misfire_count + 1
                    WHERE name = 'personal_routines'
                    """
                )
            except sqlite3.IntegrityError:
                pass
            except sqlite3.Error:
                logger.warning("Could not write misfire record for routine '%s'.", kind)

    def run_due(self, owner_id: str, *, now: datetime | None = None) -> list[dict[str, Any]]:
        self.ensure_defaults(owner_id)
        moment = (now or _now()).astimezone(timezone.utc)
        now_iso = moment.isoformat()
        results: list[dict[str, Any]] = []
        with self._db.connect() as connection:
            due = connection.execute(
                "SELECT * FROM routines WHERE owner_id = ? AND enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ?",
                (owner_id, now_iso),
            ).fetchall()
        for r in due:
            row_keys = set(r.keys())
            cron_expr = str(r["cron_expr"] if "cron_expr" in row_keys else "")
            grace = int(r["misfire_grace_seconds"] if "misfire_grace_seconds" in row_keys else 1800)
            policy = str(r["misfire_policy"] if "misfire_policy" in row_keys else "skip")
            scheduled_dt = _parse_iso(r["next_run_at"]) or moment
            overdue_seconds = max(0.0, (moment - scheduled_dt).total_seconds())
            is_misfire = grace > 0 and overdue_seconds > grace

            next_run = _compute_next_run(
                now=moment,
                time_of_day=r["time_of_day"],
                weekday=r["weekday"],
                interval_minutes=r["interval_minutes"],
                tz_name=r["timezone"],
                cron_expr=cron_expr,
            )

            if is_misfire:
                self._record_misfire(
                    owner_id=owner_id,
                    kind=r["kind"],
                    scheduled_for=str(r["next_run_at"]),
                    run_key=f"misfire:{r['next_run_at']}",
                    policy=policy,
                    overdue_seconds=overdue_seconds,
                )
                if policy == "skip":
                    with self._db.connect() as connection:
                        connection.execute(
                            "UPDATE routines SET next_run_at = ?, last_status = 'misfired', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                            (next_run, r["id"]),
                        )
                    self._notifications.publish(
                        owner_id,
                        source="routine",
                        category="routine_misfire",
                        priority="low",
                        title=f"Missed {r['name']} skipped after grace window",
                        body=f"Scheduled {r['next_run_at']} was overdue by {int(overdue_seconds // 60)} min (grace {grace // 60} min); rescheduled for {next_run}.",
                        reference_type="routine",
                        reference_id=str(r["kind"]),
                        event_key=f"misfire:{r['kind']}:{r['next_run_at']}",
                    )
                    continue

            run_key = f"sched:{r['next_run_at']}"
            res = self.run_now(owner_id, r["id"], run_key=run_key)
            if is_misfire:
                res["misfire_recovered"] = True
                res["overdue_seconds"] = round(overdue_seconds, 1)
            with self._db.connect() as connection:
                connection.execute("UPDATE routines SET next_run_at = ? WHERE id = ?", (next_run, r["id"]))
            results.append(res)
        return results

    # --------------------------------------------------------------- payloads
    def _execute_kind(self, owner_id: str, kind: str, tz_name: str) -> dict[str, Any]:
        if kind == "morning_briefing":
            return self._morning_briefing(owner_id, tz_name)
        if kind == "daily_review":
            return self._daily_review(owner_id, tz_name)
        if kind == "weekly_review":
            return self._weekly_review(owner_id, tz_name)
        if kind == "research_poll":
            res = self._research.fetch_all(owner_id, only_enabled=True)
            return {"kind": kind, "sources": res, "total_added": sum(x.get("added", 0) for x in res)}
        if kind == "retention_purge":
            removed = self._knowledge.purge_expired(owner_id, default_retention_days=self._settings.retention_days(owner_id))
            return {"kind": kind, "purged": removed}
        raise RoutineError(f"Unsupported routine '{kind}'.")

    def _morning_briefing(self, owner_id: str, tz_name: str) -> dict[str, Any]:
        zone = get_zone(tz_name)
        today = _now().astimezone(zone).date()
        daily = self._planner.daily_planner(owner_id, today)
        unread_notifs = self._notifications.list(owner_id, unread_only=True, limit=15)
        important_msgs = self._important_messages(owner_id)
        deadlines = [
            {"id": t["id"], "title": t["title"], "due_at": t["due_at"], "priority": t["priority"]}
            for t in self._tasks.list_tasks(owner_id, limit=200)
            if t["status"] != "completed" and t["due_at"] and t["due_at"] <= (day_bounds(today + timedelta(days=3), tz_name)[1]).isoformat()
        ]
        recent_research = self._knowledge.list_items(owner_id, kind="paper", limit=5)
        trends = self._research.latest_trend_report(owner_id) or self._research.analyze_trends(owner_id, window_days=14)
        priorities = sorted(
            [*daily["overdue"], *daily["tasks_due"]],
            key=lambda t: (0 if t["priority"] == "high" else 1, t["due_at"] or "9999"),
        )[:5]
        social_digest = (
            self._social_hub.get_communication_digest(owner_id, period="morning", tz_name=tz_name)
            if self._social_hub is not None
            else None
        )
        briefing = {
            "kind": "morning_briefing", "date": today.isoformat(), "timezone": tz_name,
            "important_notifications": [n for n in unread_notifs if n["priority"] in {"high", "urgent"}][:8],
            "unread_notifications_count": len(unread_notifs),
            "important_messages": important_msgs[:8],
            "social_communication_digest": social_digest,
            "todays_commitments": daily["events"],
            "upcoming_deadlines": deadlines[:8],
            "relevant_research": [{"id": r["id"], "title": r["title"], "origin": r["origin"], "url": r["url"]} for r in recent_research],
            "important_trends": [s["label"] + ": " + s["interpretation"]["summary"] for s in trends.get("signals", [])[:3]],
            "recommended_priorities": [{"id": p["id"], "title": p["title"], "priority": p["priority"], "due_at": p["due_at"]} for p in priorities],
        }
        urgent_social = int((social_digest or {}).get("total_urgent") or 0)
        self._notifications.publish(
            owner_id, source="routine", category="morning_briefing", priority="high" if urgent_social > 0 else "normal",
            title=f"Morning Briefing ({today.isoformat()})",
            body=f"{len(daily['events'])} event(s), {len(deadlines)} upcoming deadline(s), {len(unread_notifs)} unread notification(s), {urgent_social} urgent social/email item(s).",
            reference_type="routine", reference_id="morning_briefing",
            event_key=f"morning_briefing:{today.isoformat()}",
        )
        return briefing

    def _daily_review(self, owner_id: str, tz_name: str) -> dict[str, Any]:
        zone = get_zone(tz_name)
        today = _now().astimezone(zone).date()
        start, end = day_bounds(today, tz_name)
        tasks = self._tasks.list_tasks(owner_id, limit=300)
        completed_today = [t for t in tasks if t["status"] == "completed" and t.get("completed_at") and start.isoformat() <= t["completed_at"] < end.isoformat()]
        unfinished = [t for t in tasks if t["status"] != "completed"]
        tomorrow = self._planner.daily_planner(owner_id, today + timedelta(days=1))
        knowledge_today = [k for k in self._knowledge.list_items(owner_id, limit=100) if str(k.get("created_at", ""))[:10] == today.isoformat()]
        projects = [{"id": p["id"], "name": p["name"], "progress": p["progress"]} for p in self._projects.list_projects(owner_id)]
        social_digest = (
            self._social_hub.get_communication_digest(owner_id, period="day_long", tz_name=tz_name)
            if self._social_hub is not None
            else None
        )
        review = {
            "kind": "daily_review", "date": today.isoformat(), "timezone": tz_name,
            "completed_tasks": completed_today, "unfinished_tasks": unfinished[:15],
            "important_messages_followup": self._important_messages(owner_id)[:8],
            "social_communication_digest": social_digest,
            "project_progress": projects,
            "new_knowledge_saved": knowledge_today[:10],
            "tomorrow_preparation": tomorrow,
        }
        urgent_social = int((social_digest or {}).get("total_urgent") or 0)
        self._notifications.publish(
            owner_id, source="routine", category="daily_review", priority="normal",
            title=f"Daily Review ({today.isoformat()})",
            body=f"{len(completed_today)} task(s) completed, {len(unfinished)} open, {len(knowledge_today)} knowledge item(s) saved today, {urgent_social} urgent message(s) across accounts.",
            reference_type="routine", reference_id="daily_review",
            event_key=f"daily_review:{today.isoformat()}",
        )
        return review

    def _weekly_review(self, owner_id: str, tz_name: str) -> dict[str, Any]:
        today = _now().astimezone(get_zone(tz_name)).date()
        week_key = f"{today.isocalendar().year}-W{today.isocalendar().week:02d}"
        projects = [{"id": p["id"], "name": p["name"], "progress": p["progress"], "stage": p.get("stage")} for p in self._projects.list_projects(owner_id)]
        trends = self._research.analyze_trends(owner_id, window_days=7)
        missed = self._planner.overdue(owner_id, this_week_only=True)
        social_perf = self._social_hub.get_analytics_overview(owner_id) if self._social_hub is not None else {"status": "unavailable"}
        opportunities = self._knowledge.list_items(owner_id, kind="opportunity", limit=10)
        next_actions = []
        if missed:
            next_actions.append(f"Reschedule or complete {len(missed)} overdue task(s) from this week.")
        suggested_links = self._projects.list_suggested_links(owner_id)
        if suggested_links:
            next_actions.append(f"Review {len(suggested_links)} suggested knowledge-to-project link(s).")
        if projects:
            next_actions.append(f"Allocate focus blocks for '{projects[0]['name']}'.")
        review = {
            "kind": "weekly_review", "week": week_key, "timezone": tz_name,
            "project_progress": projects,
            "research_developments": self._knowledge.list_items(owner_id, kind="paper", limit=8),
            "social_performance": social_perf,
            "emerging_opportunities": opportunities,
            "trends": trends,
            "missed_tasks": missed,
            "recommended_next_actions": next_actions,
        }
        self._notifications.publish(
            owner_id, source="routine", category="weekly_review", priority="normal",
            title=f"Weekly Review ({week_key})",
            body=f"{len(projects)} active project(s), {len(missed)} missed task(s), {len(opportunities)} opportunity item(s).",
            reference_type="routine", reference_id="weekly_review",
            event_key=f"weekly_review:{week_key}",
        )
        return review

    def _important_messages(self, owner_id: str) -> list[dict[str, Any]]:
        if self._social_hub is None:
            return []
        try:
            items = self._social_hub.list_inbox(owner_id, unanswered=True, limit=30)
        except Exception:  # noqa: BLE001
            return []
        return [
            {
                "id": it["id"], "platform": it["platform"], "sender_name": it["sender_name"],
                "priority": it["priority"], "intent": it["intent"], "body": str(it["body"])[:180],
            }
            for it in items
            if it.get("priority") in {"high", "urgent"} or it.get("is_opportunity") or it.get("escalated_to_owner")
        ]
