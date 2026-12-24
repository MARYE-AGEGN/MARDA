import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any

from backend.application.events import EventBroker
from backend.database.connection import DatabaseService
from backend.providers.base import (
    AIProvider,
    ProviderError,
    ProviderMessage,
    ProviderUnavailableError,
    ProviderUsage,
    UnconfiguredProvider,
    estimate_token_count,
)
from backend.providers.ollama import DEFAULT_OLLAMA_URL, OllamaProvider
from backend.providers.router import (
    TIER_DEEP,
    TIER_FAST,
    RoutedAIProvider,
    classify_route,
)
from backend.services.personal.ai_usage import AIUsageLedger
from backend.services.personal.context_optimizer import ContextOptimizer
from backend.services.social_media.agent import SocialMediaManagerAgent


_CONTEXT_MESSAGE_LIMIT = 20
_MAX_CHUNK_BYTES = 4096
_MAX_RESPONSE_BYTES = 40000
_ACTIVE_STATES = {"queued", "running"}
LOCAL_OWNER_ID = "local"
logger = logging.getLogger(__name__)


class ConversationNotFoundError(LookupError):
    pass


class ChatTaskNotFoundError(LookupError):
    pass


class ChatTaskCancelledError(RuntimeError):
    pass


class ChatService:
    def __init__(
        self,
        database: DatabaseService,
        event_broker: EventBroker,
        provider: AIProvider | None = None,
        social_hub: Any | None = None,
        personal_agent: Any | None = None,
        context_optimizer: ContextOptimizer | None = None,
        usage_ledger: AIUsageLedger | None = None,
    ) -> None:
        self._database = database
        self._event_broker = event_broker
        self._provider = provider or UnconfiguredProvider()
        self._social_hub = social_hub
        self._personal_agent = personal_agent
        self._context_optimizer = context_optimizer or ContextOptimizer(
            database,
            window_messages=int(os.getenv("AI_CONTEXT_WINDOW", "8") or 8),
            max_budget_chars=int(os.getenv("AI_CONTEXT_MAX_CHARS", "10000") or 10000),
        )
        self._usage_ledger = usage_ledger or AIUsageLedger(database)
        self._running_tasks: dict[str, asyncio.Task[None]] = {}
        self._cancellations: dict[str, asyncio.Event] = {}

    @property
    def provider_name(self) -> str:
        return self._provider.name

    def submit_turn(
        self,
        owner_id: str,
        content: str,
        conversation_id: str | None = None,
        *,
        event_recipient: str | None = None,
    ) -> dict[str, str]:
        task_id = str(uuid.uuid4())
        conversation_id = conversation_id or str(uuid.uuid4())
        event_recipient = event_recipient or owner_id

        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT owner_id FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
            if existing is not None and existing["owner_id"] != owner_id:
                raise ConversationNotFoundError
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO conversations (id, title, owner_id)
                    VALUES (?, 'Conversation', ?)
                    """,
                    (conversation_id, owner_id),
                )

            cursor = connection.execute(
                """
                INSERT INTO messages (conversation_id, role, content)
                VALUES (?, 'user', ?)
                """,
                (conversation_id, content),
            )
            connection.execute(
                """
                UPDATE conversations
                SET updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (conversation_id, owner_id),
            )
            message_id = cursor.lastrowid
            connection.execute(
                """
                INSERT INTO tasks (
                    id, task_type, status, payload, conversation_id, owner_id
                )
                VALUES (?, 'chat', 'queued', ?, ?, ?)
                """,
                (
                    task_id,
                    json.dumps({"message_id": message_id}, separators=(",", ":")),
                    conversation_id,
                    owner_id,
                ),
            )
            self._record_event(connection, task_id, "task.queued", {})
            connection.commit()

        cancellation = asyncio.Event()
        self._cancellations[task_id] = cancellation
        self._event_broker.publish(event_recipient, task_id, "task.queued", {})
        task = asyncio.create_task(
            self._run_task(
                task_id,
                owner_id,
                event_recipient,
                conversation_id,
                cancellation,
            )
        )
        self._running_tasks[task_id] = task
        task.add_done_callback(lambda _: self._forget_task(task_id))
        return {"task_id": task_id, "conversation_id": conversation_id}

    def get_task(self, task_id: str, owner_id: str) -> dict[str, Any] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                """
                SELECT id, conversation_id, status, result, error_code,
                       created_at, updated_at
                FROM tasks
                WHERE id = ? AND owner_id = ?
                """,
                (task_id, owner_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def cancel_task(self, task_id: str, owner_id: str) -> bool:
        task = self.get_task(task_id, owner_id)
        if task is None:
            raise ChatTaskNotFoundError
        if task["status"] not in _ACTIVE_STATES:
            return False

        cancellation = self._cancellations.get(task_id)
        if cancellation is None:
            self._set_terminal_state(
                task_id,
                owner_id,
                "cancelled",
                "task.cancelled",
                {},
            )
        else:
            cancellation.set()
        return True

    def recover_interrupted_tasks(self) -> None:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT id, owner_id FROM tasks WHERE status IN ('queued', 'running')"
            ).fetchall()
            connection.execute(
                """
                UPDATE tasks
                SET status = 'failed',
                    error_code = 'interrupted',
                    updated_at = CURRENT_TIMESTAMP
                WHERE status IN ('queued', 'running')
                """
            )
            for row in rows:
                self._record_event(
                    connection,
                    row["id"],
                    "task.failed",
                    {"code": "interrupted"},
                )
            connection.commit()

    async def shutdown(self) -> None:
        for cancellation in self._cancellations.values():
            cancellation.set()
        if self._running_tasks:
            await asyncio.gather(
                *tuple(self._running_tasks.values()),
                return_exceptions=True,
            )

    async def _run_task(
        self,
        task_id: str,
        owner_id: str,
        event_recipient: str,
        conversation_id: str,
        cancellation: asyncio.Event,
    ) -> None:
        output: list[str] = []
        started = time.perf_counter()
        request_id = str(uuid.uuid4())
        route_tier = TIER_DEEP
        messages: Sequence[ProviderMessage] = []
        try:
            self._set_running(task_id, owner_id)
            self._publish_persisted(
                event_recipient,
                task_id,
                "task.started",
                {},
            )
            recent_messages = self._load_context(conversation_id, owner_id)
            last_user = next(
                (m.content for m in reversed(recent_messages) if m.role == "user"),
                "",
            )
            if (
                self._social_hub is not None
                and last_user
                and SocialMediaManagerAgent.is_social_command(last_user)
            ):
                agent = SocialMediaManagerAgent(self._social_hub)
                report = await asyncio.to_thread(
                    agent.execute_command,
                    owner_id,
                    last_user,
                )
                lines = [str(report["summary"])]
                if report.get("accounts_checked"):
                    lines.append("Accounts checked: " + "; ".join(report["accounts_checked"]))
                if report.get("actions_performed"):
                    lines.append("Actions: " + "; ".join(report["actions_performed"]))
                if report.get("pending_items"):
                    lines.append("Pending: " + "; ".join(report["pending_items"]))
                if report.get("limitations"):
                    lines.append("Limitations: " + "; ".join(report["limitations"]))
                result = "\n".join(lines)
                self._event_broker.publish(
                    event_recipient,
                    task_id,
                    "agent.delta",
                    {"text": result},
                )
                self._complete_task(task_id, owner_id, conversation_id, result)
                self._usage_ledger.record(
                    owner_id=owner_id,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    task_id=task_id,
                    provider="deterministic",
                    model="social_manager_agent",
                    tier="DETERMINISTIC",
                    feature="social_command",
                    status="completed",
                    token_source="none",
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    is_local=True,
                )
                self._publish_persisted(
                    event_recipient,
                    task_id,
                    "task.completed",
                    {"status": "completed"},
                )
                return

            if (
                self._personal_agent is not None
                and last_user
                and (
                    self._personal_agent.is_personal_command(last_user)
                    or (
                        not isinstance(self._provider, UnconfiguredProvider)
                        and getattr(self._personal_agent, "has_live_gemini_agent", lambda: False)()
                    )
                )
            ):
                personal_res = await asyncio.to_thread(
                    self._personal_agent.handle_command,
                    owner_id,
                    last_user,
                    source="chat",
                    conversation_id=conversation_id,
                )
                if personal_res.get("handled"):
                    result = str(personal_res["reply"])
                    pdata = personal_res.get("data") or {}
                    usage_info = pdata.get("usage") or {}
                    is_gem = pdata.get("orchestrator") == "gemini"
                    self._event_broker.publish(
                        event_recipient,
                        task_id,
                        "agent.delta",
                        {"text": result},
                    )
                    self._complete_task(task_id, owner_id, conversation_id, result)
                    self._usage_ledger.record(
                        owner_id=owner_id,
                        request_id=request_id,
                        conversation_id=conversation_id,
                        task_id=task_id,
                        provider="gemini" if is_gem else "deterministic",
                        model=str(pdata.get("model") or ("gemini" if is_gem else "personal_agent")),
                        tier="agent" if is_gem else "DETERMINISTIC",
                        feature="chat_gemini_agent" if is_gem else "personal_command",
                        status="completed",
                        input_tokens=int(usage_info.get("input_tokens") or 0),
                        output_tokens=int(usage_info.get("output_tokens") or 0),
                        cached_input_tokens=int(usage_info.get("cached_input_tokens") or 0),
                        token_source="measured" if is_gem else "none",
                        latency_ms=(time.perf_counter() - started) * 1000.0,
                        is_local=not is_gem,
                    )
                    self._publish_persisted(
                        event_recipient,
                        task_id,
                        "task.completed",
                        {"status": "completed", "proposals": personal_res.get("proposals", [])},
                    )
                    return

            if isinstance(self._provider, RoutedAIProvider):
                decision = self._provider.decide([ProviderMessage(role="user", content=last_user)])
                route_tier = decision.tier
            else:
                decision = classify_route(last_user, primary_provider=self._provider.name)
                route_tier = decision.tier

            messages = self._load_context(
                conversation_id,
                owner_id,
                user_query=last_user,
                tier=route_tier,
            )

            stream = self._provider.stream(messages).__aiter__()

            while True:
                chunk = await self._next_chunk(stream, cancellation)
                if chunk is None:
                    break
                if not isinstance(chunk, str):
                    raise ProviderError("Provider returned a non-text response.")
                if len(chunk.encode("utf-8")) > _MAX_CHUNK_BYTES:
                    raise ProviderError("Provider response chunk exceeded the limit.")

                output.append(chunk)
                response = "".join(output)
                if len(response.encode("utf-8")) > _MAX_RESPONSE_BYTES:
                    raise ProviderError("Provider response exceeded the limit.")
                self._event_broker.publish(
                    event_recipient,
                    task_id,
                    "agent.delta",
                    {"text": chunk},
                )

            result = "".join(output)
            if not result.strip():
                raise ProviderError("Provider returned an empty response.")
            self._complete_task(task_id, owner_id, conversation_id, result)
            usage: ProviderUsage | None = getattr(self._provider, "last_usage", None)
            if usage is not None:
                self._usage_ledger.record(
                    owner_id=owner_id,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    task_id=task_id,
                    provider=usage.provider,
                    model=usage.model,
                    tier=route_tier,
                    feature="chat",
                    status="completed",
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cached_input_tokens=usage.cached_input_tokens,
                    token_source=usage.token_source,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    is_local=usage.is_local,
                )
            else:
                prompt_text = "\n".join(m.content for m in messages)
                self._usage_ledger.record(
                    owner_id=owner_id,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    task_id=task_id,
                    provider=self._provider.name,
                    model=getattr(self._provider, "model", ""),
                    tier=route_tier,
                    feature="chat",
                    status="completed",
                    input_tokens=estimate_token_count(prompt_text),
                    output_tokens=estimate_token_count(result),
                    token_source="estimated",
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    is_local=(self._provider.name == "ollama"),
                )
            self._publish_persisted(
                event_recipient,
                task_id,
                "task.completed",
                {"status": "completed"},
            )
        except ChatTaskCancelledError:
            self._set_terminal_state(
                task_id,
                owner_id,
                "cancelled",
                "task.cancelled",
                {},
            )
            self._event_broker.publish(
                event_recipient,
                task_id,
                "task.cancelled",
                {"status": "cancelled"},
            )
        except ProviderUnavailableError as exc:
            self._usage_ledger.record(
                owner_id=owner_id,
                request_id=request_id,
                conversation_id=conversation_id,
                task_id=task_id,
                provider=self._provider.name,
                model=getattr(self._provider, "model", ""),
                tier=route_tier,
                feature="chat",
                status="failed",
                token_source="none",
                latency_ms=(time.perf_counter() - started) * 1000.0,
                is_local=(self._provider.name == "ollama"),
                error_code=exc.code,
            )
            self._set_terminal_state(
                task_id,
                owner_id,
                "failed",
                "task.failed",
                {"code": exc.code},
                error_code=exc.code,
            )
            self._event_broker.publish(
                event_recipient,
                task_id,
                "task.failed",
                {"code": exc.code, "message": exc.public_message},
            )
        except ProviderError as exc:
            self._set_terminal_state(
                task_id,
                owner_id,
                "failed",
                "task.failed",
                {"code": exc.code},
                error_code=exc.code,
            )
            self._event_broker.publish(
                event_recipient,
                task_id,
                "task.failed",
                {
                    "code": exc.code,
                    "message": exc.public_message,
                },
            )
        except Exception:
            logger.error("Chat task failed unexpectedly.")
            self._set_terminal_state(
                task_id,
                owner_id,
                "failed",
                "task.failed",
                {"code": "internal_error"},
                error_code="internal_error",
            )
            self._event_broker.publish(
                event_recipient,
                task_id,
                "task.failed",
                {
                    "code": "internal_error",
                    "message": "The request failed unexpectedly.",
                },
            )

    async def _next_chunk(
        self,
        stream: AsyncIterator[str],
        cancellation: asyncio.Event,
    ) -> str | None:
        next_chunk = asyncio.create_task(stream.__anext__())
        cancel_wait = asyncio.create_task(cancellation.wait())
        done, _ = await asyncio.wait(
            {next_chunk, cancel_wait},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_wait in done:
            next_chunk.cancel()
            await asyncio.gather(next_chunk, return_exceptions=True)
            raise ChatTaskCancelledError

        cancel_wait.cancel()
        await asyncio.gather(cancel_wait, return_exceptions=True)
        try:
            return next_chunk.result()
        except StopAsyncIteration:
            return None

    def _load_context(
        self,
        conversation_id: str,
        owner_id: str,
        *,
        user_query: str = "",
        tier: str = TIER_FAST,
    ) -> Sequence[ProviderMessage]:
        optimized = self._context_optimizer.build_context(
            conversation_id=conversation_id,
            owner_id=owner_id,
            user_query=user_query,
            tier=tier,
        )
        return optimized.messages

    def _set_running(self, task_id: str, owner_id: str) -> None:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE tasks
                SET status = 'running', updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ? AND status = 'queued'
                """,
                (task_id, owner_id),
            )
            self._record_event(connection, task_id, "task.started", {})
            connection.commit()

    def _complete_task(
        self,
        task_id: str,
        owner_id: str,
        conversation_id: str,
        result: str,
    ) -> None:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO messages (conversation_id, role, content)
                VALUES (?, 'assistant', ?)
                """,
                (conversation_id, result),
            )
            connection.execute(
                """
                UPDATE conversations
                SET updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (conversation_id, owner_id),
            )
            connection.execute(
                """
                UPDATE tasks
                SET status = 'completed',
                    result = ?,
                    error_code = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (result, task_id, owner_id),
            )
            self._record_event(
                connection,
                task_id,
                "task.completed",
                {"status": "completed"},
            )
            connection.commit()

    def _set_terminal_state(
        self,
        task_id: str,
        owner_id: str,
        status: str,
        event_type: str,
        details: dict[str, str],
        *,
        error_code: str | None = None,
    ) -> None:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE tasks
                SET status = ?, error_code = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (status, error_code, task_id, owner_id),
            )
            self._record_event(connection, task_id, event_type, details)
            connection.commit()

    @staticmethod
    def _record_event(
        connection: Any,
        task_id: str,
        event_type: str,
        details: dict[str, str],
    ) -> None:
        connection.execute(
            """
            INSERT INTO task_events (task_id, event_type, details)
            VALUES (?, ?, ?)
            """,
            (
                task_id,
                event_type,
                json.dumps(details, separators=(",", ":")),
            ),
        )

    def _publish_persisted(
        self,
        event_recipient: str,
        task_id: str,
        event_type: str,
        data: dict[str, str],
    ) -> None:
        self._event_broker.publish(event_recipient, task_id, event_type, data)

    def _forget_task(self, task_id: str) -> None:
        self._running_tasks.pop(task_id, None)
        self._cancellations.pop(task_id, None)


def create_provider(provider_name: str, model: str = "") -> AIProvider:
    if provider_name == "none":
        return UnconfiguredProvider()
    ollama_url = os.getenv("OLLAMA_BASE_URL", DEFAULT_OLLAMA_URL)
    ollama_model = (os.getenv("OLLAMA_MODEL", "") or (model if provider_name == "ollama" else "")).strip()
    ollama_provider = OllamaProvider(model=ollama_model, base_url=ollama_url)

    if provider_name == "ollama":
        if os.getenv("AI_ENABLE_ROUTING", "true").strip().lower() in {"1", "true", "yes"}:
            return RoutedAIProvider(
                primary_provider=ollama_provider,
                ollama_provider=ollama_provider,
                fast_model=os.getenv("AI_FAST_MODEL", "") or ollama_model,
                local_model=os.getenv("AI_LOCAL_MODEL", "") or ollama_model,
                deep_model=os.getenv("AI_DEEP_MODEL", "") or ollama_model,
            )
        return ollama_provider

    if provider_name == "gemini":
        from backend.providers.gemini import DEFAULT_GEMINI_MODEL, GeminiProvider

        api_key = (
            os.getenv("GEMINI_API_KEY", "")
            or os.getenv("GOOGLE_API_KEY", "")
            or os.getenv("Gemini_API_Key", "")
        )
        if not api_key.strip():
            return UnconfiguredProvider("GEMINI_API_KEY is not set in the .env file.")
        deep_model = (model or os.getenv("AI_DEEP_MODEL", "") or os.getenv("GEMINI_MODEL", "") or DEFAULT_GEMINI_MODEL).strip()
        fast_model = (os.getenv("AI_FAST_MODEL", "") or deep_model).strip()
        local_model = (os.getenv("AI_LOCAL_MODEL", "") or ollama_model).strip()
        cache_enabled = os.getenv("GEMINI_CACHE_ENABLED", "true").strip().lower() in {"1", "true", "yes"}
        min_cache_tokens = int(os.getenv("GEMINI_CACHE_MIN_TOKENS", "4096") or 4096)

        primary = GeminiProvider(
            api_key,
            deep_model,
            enable_context_cache=cache_enabled,
            min_cache_tokens=min_cache_tokens,
        )
        fast_provider = (
            GeminiProvider(
                api_key,
                fast_model,
                enable_context_cache=cache_enabled,
                min_cache_tokens=min_cache_tokens,
            )
            if fast_model != deep_model
            else primary
        )
        if os.getenv("AI_ENABLE_ROUTING", "true").strip().lower() in {"1", "true", "yes"}:
            return RoutedAIProvider(
                primary_provider=primary,
                ollama_provider=ollama_provider if local_model else None,
                fast_provider=fast_provider,
                fast_model=fast_model,
                local_model=local_model,
                deep_model=deep_model,
            )
        return primary
    return UnconfiguredProvider(
        f"The {provider_name} provider adapter is not available in this build."
    )
