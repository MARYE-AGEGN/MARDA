from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from backend.application.events import EventBroker
from backend.application.reminders import ReminderService
from backend.database.connection import DatabaseService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.permissions import PermissionBroker
from backend.services.personal.routines import RoutineService

logger = logging.getLogger(__name__)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


class UnifiedScheduler:
    """Single hardened background scheduler with atomic DB locks, backoff retries, misfire tracking, and restart recovery."""

    def __init__(
        self,
        database: DatabaseService,
        event_broker: EventBroker,
        owner_id: str,
        *,
        reminders: ReminderService,
        notifications: NotificationService,
        routines: RoutineService,
        permissions: PermissionBroker,
        social_hub: Any | None = None,
        windows_notifications: Any | None = None,
        storage_manager: Any | None = None,
        schedule_alarms: Any | None = None,
        security_guard: Any | None = None,
        interval_seconds: float = 5.0,
        lease_seconds: float = 120.0,
        retry_base_seconds: float = 15.0,
        max_backoff_seconds: float = 300.0,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("Scheduler interval must be positive.")
        self._db = database
        self._events = event_broker
        self._owner_id = owner_id
        self._reminders = reminders
        self._notifications = notifications
        self._routines = routines
        self._permissions = permissions
        self._social_hub = social_hub
        self._windows_notifications = windows_notifications
        self._storage_manager = storage_manager
        self._schedule_alarms = schedule_alarms
        self._security_guard = security_guard
        self._interval = interval_seconds
        self._lease_seconds = max(5.0, float(lease_seconds))
        self._retry_base = max(1.0, float(retry_base_seconds))
        self._max_backoff = max(self._retry_base, float(max_backoff_seconds))
        self._worker_id = f"pid:{os.getpid()}:{uuid4().hex[:8]}"
        self._shutdown_event = threading.Event()
        self._cancelled_jobs: set[str] = set()

    @property
    def worker_id(self) -> str:
        return self._worker_id

    def cancel_job(self, name: str) -> None:
        self._cancelled_jobs.add(name)
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            with self._db.connect() as connection:
                connection.execute(
                    """
                    INSERT INTO scheduler_job_history (id, job_name, job_type, owner_id, status, started_at, finished_at, detail)
                    VALUES (?, ?, 'scheduler_job', ?, 'cancelled', ?, ?, 'Cancelled by operator/lifecycle')
                    """,
                    (str(uuid4()), name, self._owner_id, now_iso, now_iso),
                )
        except sqlite3.Error:
            pass

    def uncancel_job(self, name: str) -> None:
        self._cancelled_jobs.discard(name)

    def request_shutdown(self) -> None:
        self._shutdown_event.set()

    def recover_on_startup(self) -> dict[str, int]:
        """Clear dead worker locks and mark interrupted in-flight executions cleanly on startup."""
        now_iso = datetime.now(timezone.utc).isoformat()
        cleared_locks = 0
        interrupted_history = 0
        try:
            with self._db.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                c1 = connection.execute(
                    """
                    UPDATE scheduler_jobs
                    SET locked_until = NULL,
                        lock_owner = '',
                        last_status = CASE WHEN last_status = 'running' THEN 'failed' ELSE last_status END,
                        last_error = CASE WHEN last_status = 'running' THEN 'Interrupted by process restart' ELSE last_error END,
                        last_finished_at = CASE WHEN last_status = 'running' THEN ? ELSE last_finished_at END
                    WHERE locked_until IS NOT NULL OR last_status = 'running'
                    """,
                    (now_iso,),
                )
                cleared_locks = int(c1.rowcount or 0)
                c2 = connection.execute(
                    """
                    UPDATE scheduler_job_history
                    SET status = 'failed',
                        error = 'Interrupted by process restart',
                        finished_at = ?
                    WHERE status = 'running'
                    """,
                    (now_iso,),
                )
                interrupted_history = int(c2.rowcount or 0)
                connection.commit()
        except sqlite3.Error as exc:
            logger.warning("Scheduler startup recovery warning: %s", exc)
        interrupted_routines = self._routines.recover_interrupted_runs(self._owner_id)
        return {
            "cleared_locks": cleared_locks,
            "interrupted_history": interrupted_history,
            "interrupted_routines": interrupted_routines,
        }

    def tick_once(
        self,
        *,
        now: datetime | None = None,
        force: bool = False,
        record_all: bool = False,
    ) -> dict[str, Any]:
        moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        summary: dict[str, Any] = {}
        summary["reminders"] = self._run_job(
            "reminders",
            lambda: self._tick_reminders(moment),
            moment=moment,
            force=force,
            record_all=record_all,
        )
        if self._schedule_alarms is not None:
            summary["schedule_alarms"] = self._run_job(
                "schedule_alarms",
                lambda: len(self._schedule_alarms.check_due_alarms(self._owner_id, now=moment)),
                moment=moment,
                force=force,
                record_all=record_all,
            )
        summary["social_scheduled_posts"] = self._run_job(
            "social_scheduled_posts",
            lambda: self._tick_social(moment),
            moment=moment,
            force=force,
            record_all=record_all,
        )
        summary["personal_routines"] = self._run_job(
            "personal_routines",
            lambda: len(self._routines.run_due(self._owner_id, now=moment)),
            moment=moment,
            force=force,
            record_all=record_all,
        )
        summary["permission_expiry"] = self._run_job(
            "permission_expiry",
            lambda: self._permissions.expire_stale(self._owner_id),
            moment=moment,
            force=force,
            record_all=record_all,
        )
        if self._windows_notifications is not None:
            summary["windows_notifications"] = self._run_job(
                "windows_notifications",
                lambda: int(self._windows_notifications.poll_once(self._owner_id, force=force, now=moment).get("acquired") or 0),
                moment=moment,
                force=force,
                record_all=record_all,
            )
        if self._storage_manager is not None:
            summary["storage_cleanup"] = self._run_job(
                "storage_cleanup",
                lambda: int(self._storage_manager.clear_temporary_media(self._owner_id, expired_only=True).get("removed_count") or 0),
                moment=moment,
                force=force,
                record_all=record_all,
            )
        if self._security_guard is not None:
            summary["security_guard"] = self._run_job(
                "security_guard",
                lambda: int(self._security_guard.scheduled_tick(self._owner_id) or 0),
                moment=moment,
                force=force,
                record_all=record_all,
            )
        return summary

    def _tick_reminders(self, moment: datetime) -> int:
        due = self._reminders.fire_due_reminders(self._owner_id, now=moment)
        for rem in due:
            overdue_sec = float(rem.get("overdue_seconds") or 0.0)
            was_missed = bool(rem.get("was_missed"))
            if was_missed:
                late_mins = max(1, int(overdue_sec // 60))
                title = f"Overdue Reminder ({late_mins}m late): {rem['title']}"
                priority = "urgent" if overdue_sec >= 300 else "high"
                desc = str(rem.get("description") or "")
                body = f"Missed scheduled time {rem['scheduled_at']}. {desc}".strip()
            else:
                title = f"Reminder: {rem['title']}"
                priority = "high"
                body = str(rem.get("description") or "")

            self._notifications.publish(
                self._owner_id,
                source="reminder",
                category="reminder_due",
                priority=priority,
                title=title,
                body=body,
                reference_type="reminder",
                reference_id=str(rem["id"]),
                event_key=f"reminder:{rem['id']}:{rem['scheduled_at']}",
            )
            self._events.publish_all(
                "reminder.due",
                {
                    "id": rem["id"],
                    "title": rem["title"],
                    "description": rem["description"],
                    "task_id": rem["task_id"],
                    "event_id": rem["event_id"],
                    "scheduled_at": rem["scheduled_at"],
                    "timezone": rem["timezone"],
                    "overdue_seconds": overdue_sec,
                    "was_missed": was_missed,
                },
            )
        if due and self._schedule_alarms is not None:
            self._schedule_alarms.ring_for_reminder(self._owner_id, due[0])
        return len(due)

    def _tick_social(self, moment: datetime) -> int:
        if self._social_hub is None:
            return 0
        processed = self._social_hub.process_due_scheduled_posts(self._owner_id, now=moment)
        for item in processed:
            ok = item.get("status") == "published"
            self._notifications.publish(
                self._owner_id,
                source="social",
                category="scheduled_publish",
                priority="normal" if ok else "high",
                title=f"Scheduled {item.get('platform')} post {'published' if ok else 'failed'}",
                body=str(item.get("adapted_title") or item.get("last_error") or ""),
                reference_type="scheduled_post",
                reference_id=str(item.get("id") or ""),
                event_key=f"social_pub:{item.get('id')}:{item.get('status')}",
            )
            self._events.publish_all(
                "social.publish.succeeded" if ok else "social.publish.failed",
                {
                    "id": item.get("id"),
                    "platform": item.get("platform"),
                    "status": item.get("status"),
                    "title": item.get("adapted_title"),
                    "external_url": item.get("external_url"),
                    "last_error": item.get("last_error"),
                },
            )
        return len(processed)

    def _acquire_job_slot(
        self,
        name: str,
        moment: datetime,
        *,
        force: bool = False,
    ) -> tuple[bool, str, dict[str, Any]]:
        now_iso = moment.isoformat()
        lease_until = (moment + timedelta(seconds=self._lease_seconds)).isoformat()
        try:
            with self._db.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    """
                    SELECT last_status, run_count, consecutive_failures, retry_after, locked_until, lock_owner
                    FROM scheduler_jobs
                    WHERE name = ?
                    """,
                    (name,),
                ).fetchone()
                if row is not None:
                    locked_dt = _parse_iso(row["locked_until"])
                    if locked_dt is not None and locked_dt > moment and row["lock_owner"]:
                        connection.rollback()
                        return False, "locked", dict(row)
                    retry_dt = _parse_iso(row["retry_after"])
                    if not force and retry_dt is not None and moment < retry_dt:
                        connection.rollback()
                        return False, "backoff", dict(row)
                    prev_meta = dict(row)
                else:
                    prev_meta = {"last_status": "idle", "run_count": 0, "consecutive_failures": 0}

                connection.execute(
                    """
                    INSERT INTO scheduler_jobs (name, last_started_at, last_status, locked_until, lock_owner)
                    VALUES (?, ?, 'running', ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                        last_started_at = excluded.last_started_at,
                        last_status = 'running',
                        locked_until = excluded.locked_until,
                        lock_owner = excluded.lock_owner
                    """,
                    (name, now_iso, lease_until, self._worker_id),
                )
                connection.commit()
                return True, "acquired", prev_meta
        except sqlite3.Error as exc:
            logger.warning("Could not acquire scheduler lock for '%s': %s", name, exc)
            return True, "unlocked_fallback", {"last_status": "idle", "run_count": 0, "consecutive_failures": 0}

    def _run_job(
        self,
        name: str,
        fn: Any,
        *,
        moment: datetime,
        force: bool = False,
        record_all: bool = False,
    ) -> dict[str, Any]:
        if self._shutdown_event.is_set() or name in self._cancelled_jobs:
            return {"status": "cancelled", "error": "", "processed": 0}

        acquired, skip_reason, prev_meta = self._acquire_job_slot(name, moment, force=force)
        if not acquired:
            return {
                "status": "skipped",
                "reason": skip_reason,
                "error": "",
                "processed": 0,
            }

        t0 = time.perf_counter()
        started_iso = moment.isoformat()
        status, error, count = "succeeded", "", 0
        attempt = int(prev_meta.get("consecutive_failures") or 0) + 1
        try:
            count = int(fn() or 0)
        except Exception as exc:  # noqa: BLE001
            status, error = "failed", str(exc)[:400]
            logger.exception("Unified scheduler job '%s' failed (attempt %d).", name, attempt)

        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        finished_iso = datetime.now(timezone.utc).isoformat()
        failures = 0 if status == "succeeded" else attempt
        retry_after = (
            (moment + timedelta(seconds=min(self._max_backoff, self._retry_base * (2 ** min(failures - 1, 6))))).isoformat()
            if status == "failed"
            else None
        )

        try:
            with self._db.connect() as connection:
                connection.execute(
                    """
                    UPDATE scheduler_jobs
                    SET last_finished_at = ?,
                        last_status = ?,
                        last_error = ?,
                        run_count = run_count + 1,
                        locked_until = NULL,
                        lock_owner = '',
                        consecutive_failures = ?,
                        retry_after = ?,
                        last_duration_ms = ?
                    WHERE name = ?
                    """,
                    (finished_iso, status, error, failures, retry_after, duration_ms, name),
                )
                prev_status = str(prev_meta.get("last_status") or "idle")
                prev_runs = int(prev_meta.get("run_count") or 0)
                if record_all or count > 0 or status != "succeeded" or prev_status != status or prev_runs == 0:
                    connection.execute(
                        """
                        INSERT INTO scheduler_job_history (
                            id, job_name, job_type, owner_id, status, scheduled_for,
                            started_at, finished_at, duration_ms, attempt, processed_count, error
                        )
                        VALUES (?, ?, 'scheduler_job', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(uuid4()),
                            name,
                            self._owner_id,
                            status,
                            started_iso,
                            started_iso,
                            finished_iso,
                            duration_ms,
                            attempt,
                            count,
                            error,
                        ),
                    )
        except sqlite3.Error:
            logger.warning("Could not persist scheduler state for '%s'.", name)

        res: dict[str, Any] = {
            "status": status,
            "error": error,
            "processed": count,
            "duration_ms": duration_ms,
            "attempt": attempt,
        }
        if retry_after is not None:
            res["retry_after"] = retry_after
        return res

    def status(self) -> list[dict[str, Any]]:
        try:
            with self._db.connect() as connection:
                rows = connection.execute("SELECT * FROM scheduler_jobs ORDER BY name").fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error:
            return []

    def history(
        self,
        *,
        job_name: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = ["owner_id = ?"]
        params: list[Any] = [self._owner_id]
        if job_name:
            clauses.append("job_name = ?")
            params.append(job_name)
        if status:
            clauses.append("status = ?")
            params.append(status)
        capped = max(1, min(int(limit), 500))
        try:
            with self._db.connect() as connection:
                rows = connection.execute(
                    f"""
                    SELECT * FROM scheduler_job_history
                    WHERE {' AND '.join(clauses)}
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    [*params, capped],
                ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error:
            return []

    def misfires(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return self.history(status="misfired", limit=limit)

    async def run(self) -> None:
        self._shutdown_event.clear()
        while not self._shutdown_event.is_set():
            try:
                await asyncio.to_thread(self.tick_once)
            except Exception:  # noqa: BLE001
                logger.exception("Unified scheduler tick failed.")
            await asyncio.sleep(self._interval)
