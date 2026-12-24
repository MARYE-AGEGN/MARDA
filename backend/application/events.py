import asyncio
from datetime import datetime, timezone
from typing import Any


class EventBroker:
    def __init__(self, queue_size: int = 128) -> None:
        self._queue_size = queue_size
        self._queues: dict[str, set[tuple[asyncio.Queue[dict[str, Any]], asyncio.AbstractEventLoop | None]]] = {}
        self._sequences: dict[str, int] = {}

    def subscribe(self, owner_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=self._queue_size
        )
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        self._queues.setdefault(owner_id, set()).add((queue, loop))
        return queue

    def unsubscribe(
        self,
        owner_id: str,
        queue: asyncio.Queue[dict[str, Any]],
    ) -> None:
        queues = self._queues.get(owner_id)
        if queues is None:
            return
        to_remove = [entry for entry in queues if entry[0] is queue]
        for entry in to_remove:
            queues.discard(entry)
        if not queues:
            self._queues.pop(owner_id, None)

    def has_subscribers(self) -> bool:
        return any(bool(entries) for entries in self._queues.values())

    @staticmethod
    def _enqueue(
        queue: asyncio.Queue[dict[str, Any]],
        event: dict[str, Any],
        task_id: str | None,
    ) -> None:
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            while not queue.empty():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            queue.put_nowait(
                {
                    **event,
                    "type": "task.reconciliation_required",
                    "data": {"task_id": task_id},
                }
            )

    def publish(
        self,
        owner_id: str,
        task_id: str | None,
        event_type: str,
        data: dict[str, Any],
    ) -> None:
        sequence = self._sequences.get(owner_id, 0) + 1
        self._sequences[owner_id] = sequence
        event = {
            "event_id": str(sequence),
            "sequence": sequence,
            "task_id": task_id,
            "type": event_type,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": data,
        }

        for queue, loop in tuple(self._queues.get(owner_id, ())):
            if loop is not None and loop.is_running():
                try:
                    loop.call_soon_threadsafe(self._enqueue, queue, event, task_id)
                    continue
                except RuntimeError:
                    pass
            self._enqueue(queue, event, task_id)

    def publish_all(
        self,
        event_type: str,
        data: dict[str, Any],
    ) -> None:
        for owner_id in tuple(self._queues):
            self.publish(owner_id, None, event_type, data)
