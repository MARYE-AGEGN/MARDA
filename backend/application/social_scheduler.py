from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import Any

from backend.application.events import EventBroker
from backend.application.social_hub import SocialHubService


logger = logging.getLogger(__name__)


class SocialScheduler:
    """Background worker that executes due approved scheduled social posts."""

    def __init__(
        self,
        social_hub: SocialHubService,
        event_broker: EventBroker,
        owner_id: str,
        *,
        interval_seconds: float = 15,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("Scheduler interval must be greater than zero.")
        self._social_hub = social_hub
        self._event_broker = event_broker
        self._owner_id = owner_id
        self._interval_seconds = interval_seconds

    async def run(self) -> None:
        while True:
            try:
                processed = await asyncio.to_thread(
                    self._social_hub.process_due_scheduled_posts,
                    self._owner_id,
                )
            except (sqlite3.Error, ValueError):
                logger.exception("Social scheduler failed while processing due posts.")
            else:
                for item in processed:
                    event_type = (
                        "social.publish.succeeded"
                        if item.get("status") == "published"
                        else "social.publish.failed"
                    )
                    self._event_broker.publish_all(event_type, self._event_data(item))
            await asyncio.sleep(self._interval_seconds)

    @staticmethod
    def _event_data(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": item.get("id"),
            "platform": item.get("platform"),
            "status": item.get("status"),
            "title": item.get("adapted_title"),
            "external_url": item.get("external_url"),
            "last_error": item.get("last_error"),
        }
