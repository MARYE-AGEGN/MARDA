from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.database.connection import DatabaseService


class CalendarEventValidationError(ValueError):
    pass


class CalendarEventsService:
    def __init__(self, database: DatabaseService) -> None:
        self._database = database

    def list_events(
        self,
        owner_id: str,
        *,
        start: datetime,
        end: datetime,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        start_value = self._normalize_datetime(start)
        end_value = self._normalize_datetime(end)
        if start_value >= end_value:
            raise CalendarEventValidationError("The range start must precede its end.")
        with self._database.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, title, description, starts_at, ends_at, timezone,
                       created_at, updated_at
                FROM workspace_calendar_events
                WHERE owner_id = ? AND starts_at < ? AND ends_at > ?
                ORDER BY starts_at, id
                LIMIT ?
                """,
                (owner_id, end_value, start_value, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_event(self, owner_id: str, event_id: str) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                """
                SELECT id, title, description, starts_at, ends_at, timezone,
                       created_at, updated_at
                FROM workspace_calendar_events
                WHERE id = ? AND owner_id = ?
                """,
                (event_id, owner_id),
            ).fetchone()
        return None if row is None else dict(row)

    def create_event(
        self,
        owner_id: str,
        *,
        title: str,
        description: str,
        starts_at: datetime,
        ends_at: datetime,
        timezone_name: str,
    ) -> dict[str, object]:
        start_value = self._normalize_datetime(starts_at)
        end_value = self._normalize_datetime(ends_at)
        self._validate_event(start_value, end_value, timezone_name)
        event_id = str(uuid4())
        with self._database.connect() as connection:
            connection.execute(
                """
                INSERT INTO workspace_calendar_events
                    (id, owner_id, title, description, starts_at, ends_at, timezone)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    owner_id,
                    title,
                    description,
                    start_value,
                    end_value,
                    timezone_name,
                ),
            )
        event = self.get_event(owner_id, event_id)
        if event is None:
            raise RuntimeError("The created calendar event could not be read back.")
        return event

    def update_event(
        self,
        owner_id: str,
        event_id: str,
        updates: dict[str, object],
    ) -> dict[str, object] | None:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT title, description, starts_at, ends_at, timezone
                FROM workspace_calendar_events
                WHERE id = ? AND owner_id = ?
                """,
                (event_id, owner_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None

            title = updates.get("title", row["title"])
            description = updates.get("description", row["description"])
            starts_at = updates.get("starts_at", row["starts_at"])
            ends_at = updates.get("ends_at", row["ends_at"])
            timezone_name = updates.get("timezone", row["timezone"])
            if isinstance(starts_at, datetime):
                starts_at = self._normalize_datetime(starts_at)
            if isinstance(ends_at, datetime):
                ends_at = self._normalize_datetime(ends_at)
            if not isinstance(starts_at, str) or not isinstance(ends_at, str):
                raise CalendarEventValidationError("Event times must be provided.")
            if not isinstance(timezone_name, str):
                raise CalendarEventValidationError("An event timezone is required.")
            self._validate_event(starts_at, ends_at, timezone_name)
            if not isinstance(title, str) or not isinstance(description, str):
                raise CalendarEventValidationError("Event text fields must be strings.")
            connection.execute(
                """
                UPDATE workspace_calendar_events
                SET title = ?, description = ?, starts_at = ?, ends_at = ?,
                    timezone = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (
                    title,
                    description,
                    starts_at,
                    ends_at,
                    timezone_name,
                    event_id,
                    owner_id,
                ),
            )
            connection.commit()
        return self.get_event(owner_id, event_id)

    def delete_event(self, owner_id: str, event_id: str) -> bool:
        with self._database.connect() as connection:
            cursor = connection.execute(
                """
                DELETE FROM workspace_calendar_events
                WHERE id = ? AND owner_id = ?
                """,
                (event_id, owner_id),
            )
        return cursor.rowcount == 1

    @staticmethod
    def _normalize_datetime(value: datetime) -> str:
        if value.tzinfo is None or value.utcoffset() is None:
            raise CalendarEventValidationError(
                "Calendar event times must include a timezone."
            )
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")

    @staticmethod
    def _validate_event(
        starts_at: str,
        ends_at: str,
        timezone_name: str,
    ) -> None:
        if starts_at >= ends_at:
            raise CalendarEventValidationError(
                "The event end must be later than its start."
            )
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise CalendarEventValidationError(
                "The event timezone is not recognized."
            ) from exc
