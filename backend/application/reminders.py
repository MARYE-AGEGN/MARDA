import json
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.application.recurrence import next_recurrence_datetime
from backend.database.connection import DatabaseService


class ReminderConflictError(ValueError):
    pass


class ReminderService:
    def __init__(self, database: DatabaseService) -> None:
        self._database = database

    def list_reminders(
        self,
        owner_id: str,
        *,
        include_inactive: bool = True,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        sql = """
            SELECT r.id, r.title, r.description, r.task_id, r.event_id,
                   r.scheduled_at, r.timezone, r.recurrence_rule,
                   r.snoozed_until, r.status, r.last_fired_at,
                   r.created_at, r.updated_at,
                   t.title AS task_title, e.title AS event_title
            FROM workspace_reminders AS r
            LEFT JOIN workspace_tasks AS t ON t.id = r.task_id
            LEFT JOIN workspace_calendar_events AS e ON e.id = r.event_id
            WHERE r.owner_id = ?
        """
        parameters: list[object] = [owner_id]
        if not include_inactive:
            sql += " AND r.status = 'scheduled'"
        sql += """
            ORDER BY COALESCE(r.snoozed_until, r.scheduled_at), r.id
            LIMIT ?
        """
        parameters.append(limit)
        with self._database.connect() as connection:
            rows = connection.execute(sql, parameters).fetchall()
        return [dict(row) for row in rows]

    def get_reminder(
        self,
        owner_id: str,
        reminder_id: str,
    ) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                """
                SELECT r.id, r.title, r.description, r.task_id, r.event_id,
                       r.scheduled_at, r.timezone, r.recurrence_rule,
                       r.snoozed_until, r.status, r.last_fired_at,
                       r.created_at, r.updated_at,
                       t.title AS task_title, e.title AS event_title
                FROM workspace_reminders AS r
                LEFT JOIN workspace_tasks AS t ON t.id = r.task_id
                LEFT JOIN workspace_calendar_events AS e ON e.id = r.event_id
                WHERE r.id = ? AND r.owner_id = ?
                """,
                (reminder_id, owner_id),
            ).fetchone()
        return None if row is None else dict(row)

    def create_reminder(
        self,
        owner_id: str,
        *,
        title: str,
        description: str,
        scheduled_at: datetime,
        timezone_name: str,
        recurrence_rule: str | None = None,
        task_id: str | None = None,
        event_id: str | None = None,
    ) -> dict[str, object]:
        scheduled_value = self._normalize_datetime(scheduled_at)
        self._validate_reminder(
            owner_id,
            timezone_name,
            recurrence_rule,
            task_id,
            event_id,
        )
        if scheduled_at.astimezone(timezone.utc) <= datetime.now(timezone.utc):
            raise ReminderConflictError("Reminder time must be in the future.")
        reminder_id = str(uuid4())
        with self._database.connect() as connection:
            connection.execute(
                """
                INSERT INTO workspace_reminders
                    (id, owner_id, title, description, task_id, event_id,
                     scheduled_at, timezone, recurrence_rule)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    reminder_id,
                    owner_id,
                    title,
                    description,
                    task_id,
                    event_id,
                    scheduled_value,
                    timezone_name,
                    recurrence_rule,
                ),
            )
            self._write_history(
                connection,
                owner_id,
                reminder_id,
                "created",
                ["created"],
            )
        reminder = self.get_reminder(owner_id, reminder_id)
        if reminder is None:
            raise RuntimeError("The created reminder could not be read back.")
        return reminder

    def update_reminder(
        self,
        owner_id: str,
        reminder_id: str,
        updates: dict[str, object],
    ) -> dict[str, object] | None:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT title, description, task_id, event_id, scheduled_at,
                       timezone, recurrence_rule, status
                FROM workspace_reminders
                WHERE id = ? AND owner_id = ?
                """,
                (reminder_id, owner_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["status"] != "scheduled":
                raise ReminderConflictError(
                    "Only scheduled reminders can be edited."
                )

            values: dict[str, object] = {
                "title": row["title"],
                "description": row["description"],
                "task_id": row["task_id"],
                "event_id": row["event_id"],
                "scheduled_at": row["scheduled_at"],
                "timezone": row["timezone"],
                "recurrence_rule": row["recurrence_rule"],
            }
            values.update(updates)
            if isinstance(values["scheduled_at"], datetime):
                values["scheduled_at"] = self._normalize_datetime(
                    values["scheduled_at"]
                )
            timezone_name = values["timezone"]
            recurrence_rule = values["recurrence_rule"]
            task_id = values["task_id"]
            event_id = values["event_id"]
            if not isinstance(timezone_name, str):
                raise ReminderConflictError("A reminder timezone is required.")
            if recurrence_rule is not None and not isinstance(recurrence_rule, str):
                raise ReminderConflictError("Invalid reminder recurrence rule.")
            if task_id is not None and not isinstance(task_id, str):
                raise ReminderConflictError("Invalid task reference.")
            if event_id is not None and not isinstance(event_id, str):
                raise ReminderConflictError("Invalid event reference.")
            self._validate_reminder(
                owner_id,
                timezone_name,
                recurrence_rule,
                task_id,
                event_id,
                connection=connection,
            )
            scheduled_value = values["scheduled_at"]
            if not isinstance(scheduled_value, str):
                raise ReminderConflictError("A reminder time is required.")
            fields = (
                "title",
                "description",
                "task_id",
                "event_id",
                "scheduled_at",
                "timezone",
                "recurrence_rule",
            )
            connection.execute(
                """
                UPDATE workspace_reminders
                SET title = ?, description = ?, task_id = ?, event_id = ?,
                    scheduled_at = ?, timezone = ?, recurrence_rule = ?,
                    snoozed_until = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (
                    values["title"],
                    values["description"],
                    task_id,
                    event_id,
                    scheduled_value,
                    timezone_name,
                    recurrence_rule,
                    reminder_id,
                    owner_id,
                ),
            )
            self._write_history(
                connection,
                owner_id,
                reminder_id,
                "updated",
                list(updates) if updates else list(fields),
            )
            connection.commit()
        return self.get_reminder(owner_id, reminder_id)

    def snooze_reminder(
        self,
        owner_id: str,
        reminder_id: str,
        *,
        until: datetime,
    ) -> dict[str, object] | None:
        until_value = self._normalize_datetime(until)
        if until.astimezone(timezone.utc) <= datetime.now(timezone.utc):
            raise ReminderConflictError("Snooze time must be in the future.")
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE workspace_reminders
                SET snoozed_until = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ? AND status = 'scheduled'
                """,
                (until_value, reminder_id, owner_id),
            )
            if cursor.rowcount == 0:
                exists = connection.execute(
                    "SELECT 1 FROM workspace_reminders WHERE id = ? AND owner_id = ?",
                    (reminder_id, owner_id),
                ).fetchone()
                if exists is None:
                    connection.rollback()
                    return None
                raise ReminderConflictError("Only scheduled reminders can be snoozed.")
            self._write_history(
                connection,
                owner_id,
                reminder_id,
                "snoozed",
                ["snoozed_until"],
            )
            connection.commit()
        return self.get_reminder(owner_id, reminder_id)

    def dismiss_reminder(self, owner_id: str, reminder_id: str) -> bool:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE workspace_reminders
                SET status = 'dismissed', snoozed_until = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ? AND status = 'scheduled'
                """,
                (reminder_id, owner_id),
            )
            if cursor.rowcount == 0:
                connection.rollback()
                return False
            self._write_history(
                connection,
                owner_id,
                reminder_id,
                "dismissed",
                ["status"],
            )
            connection.commit()
        return True

    def delete_reminder(self, owner_id: str, reminder_id: str) -> bool:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            exists = connection.execute(
                "SELECT 1 FROM workspace_reminders WHERE id = ? AND owner_id = ?",
                (reminder_id, owner_id),
            ).fetchone()
            if exists is None:
                connection.rollback()
                return False
            self._write_history(
                connection,
                owner_id,
                reminder_id,
                "deleted",
                ["deleted"],
            )
            connection.execute(
                "DELETE FROM workspace_reminders WHERE id = ? AND owner_id = ?",
                (reminder_id, owner_id),
            )
            connection.commit()
        return True

    def list_history(
        self,
        owner_id: str,
        reminder_id: str,
    ) -> list[dict[str, object]]:
        with self._database.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, action, changed_fields, created_at
                FROM workspace_reminder_history
                WHERE owner_id = ? AND reminder_id = ?
                ORDER BY sequence
                """,
                (owner_id, reminder_id),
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

    def fire_due_reminders(
        self,
        owner_id: str,
        *,
        now: datetime | None = None,
    ) -> list[dict[str, object]]:
        moment = now or datetime.now(timezone.utc)
        now_value = self._normalize_datetime(moment)
        fired: list[dict[str, object]] = []
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT id, title, description, task_id, event_id, scheduled_at,
                       timezone, recurrence_rule, snoozed_until
                FROM workspace_reminders
                WHERE owner_id = ? AND status = 'scheduled'
                  AND COALESCE(snoozed_until, scheduled_at) <= ?
                ORDER BY COALESCE(snoozed_until, scheduled_at), id
                LIMIT 100
                """,
                (owner_id, now_value),
            ).fetchall()
            for row in rows:
                due_base = datetime.fromisoformat(row["snoozed_until"] or row["scheduled_at"]).astimezone(timezone.utc)
                overdue_seconds = max(0.0, (moment.astimezone(timezone.utc) - due_base).total_seconds())
                if row["recurrence_rule"] is None:
                    status = "completed"
                    next_scheduled = row["scheduled_at"]
                else:
                    status = "scheduled"
                    next_time = next_recurrence_datetime(
                        datetime.fromisoformat(row["scheduled_at"]),
                        row["recurrence_rule"],
                        row["timezone"],
                    )
                    while next_time <= moment.astimezone(timezone.utc):
                        next_time = next_recurrence_datetime(
                            next_time,
                            row["recurrence_rule"],
                            row["timezone"],
                        )
                    next_scheduled = self._normalize_datetime(next_time)
                connection.execute(
                    """
                    UPDATE workspace_reminders
                    SET status = ?, scheduled_at = ?, snoozed_until = NULL,
                        last_fired_at = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ? AND status = 'scheduled'
                    """,
                    (status, next_scheduled, now_value, row["id"], owner_id),
                )
                self._write_history(
                    connection,
                    owner_id,
                    row["id"],
                    "fired",
                    ["scheduled_at", "last_fired_at"],
                )
                fired.append(
                    {
                        "id": row["id"],
                        "title": row["title"],
                        "description": row["description"],
                        "task_id": row["task_id"],
                        "event_id": row["event_id"],
                        "scheduled_at": row["scheduled_at"],
                        "timezone": row["timezone"],
                        "recurrence_rule": row["recurrence_rule"],
                        "overdue_seconds": round(overdue_seconds, 1),
                        "was_missed": overdue_seconds >= 60.0,
                    }
                )
            connection.commit()
        return fired

    def list_overdue_reminders(
        self,
        owner_id: str,
        *,
        now: datetime | None = None,
    ) -> list[dict[str, object]]:
        """Return both pending due reminders and fired-after-sleep missed reminders so none vanish silently."""
        moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_value = self._normalize_datetime(moment)
        with self._database.connect() as connection:
            rows = connection.execute(
                """
                SELECT r.id, r.title, r.description, r.scheduled_at, r.snoozed_until,
                       r.timezone, r.status, r.last_fired_at
                FROM workspace_reminders AS r
                WHERE r.owner_id = ?
                  AND (
                    (r.status = 'scheduled' AND COALESCE(r.snoozed_until, r.scheduled_at) <= ?)
                    OR (r.status = 'completed' AND r.last_fired_at IS NOT NULL AND r.last_fired_at > r.scheduled_at)
                  )
                ORDER BY COALESCE(r.snoozed_until, r.scheduled_at) ASC
                LIMIT 100
                """,
                (owner_id, now_value),
            ).fetchall()
        out: list[dict[str, object]] = []
        for row in rows:
            target = datetime.fromisoformat(str(row["snoozed_until"] or row["scheduled_at"])).astimezone(timezone.utc)
            if row["status"] == "scheduled":
                overdue_sec = max(0.0, (moment - target).total_seconds())
                state = "pending_overdue"
            else:
                fired_at = datetime.fromisoformat(str(row["last_fired_at"])).astimezone(timezone.utc)
                overdue_sec = max(0.0, (fired_at - target).total_seconds())
                if overdue_sec < 60.0:
                    continue
                state = "missed_delivered_overdue"
            out.append({**dict(row), "overdue_state": state, "overdue_seconds": round(overdue_sec, 1)})
        return out

    def _validate_reminder(
        self,
        owner_id: str,
        timezone_name: str,
        recurrence_rule: str | None,
        task_id: str | None,
        event_id: str | None,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        if recurrence_rule not in {None, "daily", "weekly", "monthly"}:
            raise ReminderConflictError("Unsupported reminder recurrence rule.")
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ReminderConflictError(
                "The reminder timezone is not recognized."
            ) from exc
        if task_id is not None and event_id is not None:
            raise ReminderConflictError(
                "A reminder can be linked to a task or an event, not both."
            )
        if connection is None:
            with self._database.connect() as active_connection:
                self._validate_owner_references(
                    active_connection,
                    owner_id,
                    task_id,
                    event_id,
                )
        else:
            self._validate_owner_references(connection, owner_id, task_id, event_id)

    @staticmethod
    def _validate_owner_references(
        connection: sqlite3.Connection,
        owner_id: str,
        task_id: str | None,
        event_id: str | None,
    ) -> None:
        if task_id is not None and connection.execute(
            "SELECT 1 FROM workspace_tasks WHERE id = ? AND owner_id = ?",
            (task_id, owner_id),
        ).fetchone() is None:
            raise ReminderConflictError("The linked task is unavailable.")
        if event_id is not None and connection.execute(
            "SELECT 1 FROM workspace_calendar_events WHERE id = ? AND owner_id = ?",
            (event_id, owner_id),
        ).fetchone() is None:
            raise ReminderConflictError("The linked calendar event is unavailable.")

    @staticmethod
    def _normalize_datetime(value: datetime) -> str:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ReminderConflictError("Reminder times must include a timezone.")
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")

    @staticmethod
    def _write_history(
        connection: sqlite3.Connection,
        owner_id: str,
        reminder_id: str,
        action: str,
        changed_fields: list[str],
    ) -> None:
        connection.execute(
            """
            INSERT INTO workspace_reminder_history
                (id, owner_id, reminder_id, action, changed_fields)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                owner_id,
                reminder_id,
                action,
                json.dumps(sorted(set(changed_fields))),
            ),
        )
