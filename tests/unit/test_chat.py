import asyncio

import pytest

from backend.application.chat import ChatService, ConversationNotFoundError
from backend.application.events import EventBroker
from backend.core.config import Settings
from backend.database.connection import Database
from backend.providers.base import ProviderMessage


class StreamingProvider:
    name = "test"

    def __init__(self) -> None:
        self.messages: tuple[ProviderMessage, ...] = ()
        self.completed = asyncio.Event()

    def stream(self, messages):
        self.messages = tuple(messages)

        async def chunks():
            yield "Hello"
            yield " MARDA"
            self.completed.set()

        return chunks()


class BlockingProvider:
    name = "test"

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def stream(self, messages):
        async def chunks():
            self.started.set()
            yield "working"
            await self.release.wait()
            yield "done"

        return chunks()


def create_database(tmp_path) -> Database:
    database = Database(
        Settings(
            project_root=tmp_path,
            data_dir=tmp_path / "app-data",
        )
    )
    database.initialize()
    return database


def test_chat_streams_and_persists_response_for_only_its_owner(tmp_path) -> None:
    async def scenario() -> None:
        database = create_database(tmp_path)
        provider = StreamingProvider()
        broker = EventBroker()
        queue = broker.subscribe("session-one")
        service = ChatService(database, broker, provider)

        created = service.submit_turn(
            "local",
            "Hello?",
            event_recipient="session-one",
        )
        await asyncio.wait_for(provider.completed.wait(), timeout=1)
        for _ in range(100):
            task = service.get_task(created["task_id"], "local")
            if task is not None and task["status"] == "completed":
                break
            await asyncio.sleep(0.01)

        task = service.get_task(created["task_id"], "local")
        assert task is not None
        assert task["status"] == "completed"
        assert task["result"] == "Hello MARDA"
        assert service.get_task(created["task_id"], "session-one") is None
        assert [message.role for message in provider.messages] == ["user"]
        assert provider.messages[0].content == "Hello?"

        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        assert [event["type"] for event in events] == [
            "task.queued",
            "task.started",
            "agent.delta",
            "agent.delta",
            "task.completed",
        ]
        assert [event["sequence"] for event in events] == [1, 2, 3, 4, 5]

        with database.connect() as connection:
            messages = connection.execute(
                """
                SELECT role, content FROM messages
                WHERE conversation_id = ?
                ORDER BY id
                """,
                (created["conversation_id"],),
            ).fetchall()
        assert [(row["role"], row["content"]) for row in messages] == [
            ("user", "Hello?"),
            ("assistant", "Hello MARDA"),
        ]

    asyncio.run(scenario())


def test_chat_cancellation_stops_provider_stream(tmp_path) -> None:
    async def scenario() -> None:
        database = create_database(tmp_path)
        provider = BlockingProvider()
        broker = EventBroker()
        service = ChatService(database, broker, provider)

        created = service.submit_turn("owner", "Please stop")
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        assert service.cancel_task(created["task_id"], "owner")
        for _ in range(100):
            task = service.get_task(created["task_id"], "owner")
            if task is not None and task["status"] == "cancelled":
                break
            await asyncio.sleep(0.01)

        task = service.get_task(created["task_id"], "owner")
        assert task is not None
        assert task["status"] == "cancelled"
        assert task["result"] is None

    asyncio.run(scenario())


def test_chat_rejects_another_owners_conversation_without_writing(tmp_path) -> None:
    async def scenario() -> None:
        database = create_database(tmp_path)
        provider = BlockingProvider()
        service = ChatService(database, EventBroker(), provider)
        created = service.submit_turn("owner-one", "Private turn")
        await asyncio.wait_for(provider.started.wait(), timeout=1)

        with pytest.raises(ConversationNotFoundError):
            service.submit_turn(
                "owner-two",
                "Attempted access",
                created["conversation_id"],
            )

        with database.connect() as connection:
            message_count = connection.execute(
                "SELECT COUNT(*) FROM messages"
            ).fetchone()[0]
            task_count = connection.execute(
                "SELECT COUNT(*) FROM tasks"
            ).fetchone()[0]
        assert message_count == 1
        assert task_count == 1
        await service.shutdown()

    asyncio.run(scenario())
