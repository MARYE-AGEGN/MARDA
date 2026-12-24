import asyncio
import logging
import sqlite3
from typing import Any

from backend.application.events import EventBroker
from backend.application.reminders import ReminderService


logger = logging.getLogger(__name__)


class ReminderScheduler:
    def __init__(
        self,
        reminder_service: ReminderService,
        event_broker: EventBroker,
        owner_id: str,
        *,
        interval_seconds: float = 5,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("Scheduler interval must be greater than zero.")
        self._reminder_service = reminder_service
        self._event_broker = event_broker
        self._owner_id = owner_id
        self._interval_seconds = interval_seconds

    async def run(self) -> None:
        while True:
            try:
                reminders = await asyncio.to_thread(
                    self._reminder_service.fire_due_reminders,
                    self._owner_id,
                )
            except (sqlite3.Error, ValueError):
                logger.exception("Reminder scheduler failed while checking due work.")
            else:
                for reminder in reminders:
                    self._event_broker.publish_all(
                        "reminder.due",
                        self._event_data(reminder),
                    )
            await asyncio.sleep(self._interval_seconds)

    @staticmethod
    def _event_data(reminder: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": reminder["id"],
            "title": reminder["title"],
            "description": reminder["description"],
            "task_id": reminder["task_id"],
            "event_id": reminder["event_id"],
            "scheduled_at": reminder["scheduled_at"],
            "timezone": reminder["timezone"],
        }
