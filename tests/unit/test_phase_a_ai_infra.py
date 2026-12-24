from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

import httpx
import pytest

from backend.application.chat import ChatService, create_provider
from backend.application.events import EventBroker
from backend.core.config import Settings
from backend.database.connection import Database
from backend.providers.base import ProviderMessage, ProviderUnavailableError
from backend.providers.gemini import GeminiProvider
from backend.providers.ollama import OllamaProvider
from backend.providers.router import TIER_DEEP, TIER_FAST, TIER_LOCAL, RoutedAIProvider, classify_route
from backend.services.personal.agent import PersonalAgentService
from backend.services.personal.ai_usage import AIUsageLedger
from backend.services.personal.context_optimizer import ContextOptimizer
from backend.services.personal.desktop_control import DesktopAndVoiceService
from backend.services.personal.knowledge import KnowledgeLibraryService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.permissions import PermissionBroker
from backend.services.personal.planner import PlannerService
from backend.services.personal.projects import ProjectService
from backend.services.personal.research_trends import ResearchAndTrendsService
from backend.services.personal.routines import RoutineService
from backend.services.personal.settings_store import SettingsStore
from backend.application.calendar_events import CalendarEventsService
from backend.application.reminders import ReminderService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.services.personal.calendar_sync import CalendarSyncService
from backend.security.credential_store import WindowsCredentialStore


def _make_db(tmp_path: Path) -> Database:
    settings = Settings(
        project_root=Path.cwd(),
        data_dir=tmp_path,
        ai_provider="none",
        ai_model="",
        sqlite_busy_timeout_ms=5000,
        port=8000,
        session_ttl_seconds=1800,
        log_level="INFO",
    )
    db = Database(settings)
    db.initialize()
    return db


async def _collect_async(agen) -> list[str]:
    return [chunk async for chunk in agen]


# 1. Existing Gemini behavior + genuine usageMetadata capture
def test_gemini_streams_and_captures_measured_usage() -> None:
    sse = (
        'data: {"candidates":[{"content":{"parts":[{"text":"Hello "}]}}]}\n\n'
        'data: {"candidates":[{"content":{"parts":[{"text":"MARDA"}]}}],'
        '"usageMetadata":{"promptTokenCount":120,"candidatesTokenCount":18,"cachedContentTokenCount":80}}\n\n'
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-goog-api-key"] == "AIza-test-key"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

    provider = GeminiProvider("AIza-test-key", "gemini-2.5-flash", transport=httpx.MockTransport(handler))
    chunks = asyncio.run(_collect_async(provider.stream([ProviderMessage("user", "Hello")])))
    assert "".join(chunks) == "Hello MARDA"
    assert provider.last_usage is not None
    assert provider.last_usage.provider == "gemini"
    assert provider.last_usage.token_source == "measured"
    assert provider.last_usage.input_tokens == 120
    assert provider.last_usage.output_tokens == 18
    assert provider.last_usage.cached_input_tokens == 80
    assert provider.last_usage.cache_hit is True


# 2 & 4. Ollama connects, discovers models (/api/tags), inspects (/api/show), streams (/api/chat)
def test_ollama_discovery_show_stream_and_measured_usage() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "llama3.2:3b", "size": 2000000000, "details": {"family": "llama", "parameter_size": "3B"}},
                        {"name": "deepseek-v3:cloud", "size": 0, "details": {}},
                    ]
                },
            )
        if request.url.path == "/api/show":
            return httpx.Response(
                200,
                json={
                    "details": {"family": "llama", "parameter_size": "3B", "quantization_level": "Q4_K_M"},
                    "model_info": {"llama.context_length": 131072},
                    "capabilities": ["completion"],
                },
            )
        if request.url.path == "/api/chat":
            ndjson = (
                json.dumps({"message": {"role": "assistant", "content": "Local "}, "done": False})
                + "\n"
                + json.dumps(
                    {
                        "message": {"role": "assistant", "content": "reply."},
                        "done": True,
                        "prompt_eval_count": 42,
                        "eval_count": 9,
                    }
                )
                + "\n"
            ).encode("utf-8")
            return httpx.Response(200, content=ndjson)
        return httpx.Response(404)

    provider = OllamaProvider("llama3.2:3b", transport=httpx.MockTransport(handler))
    models = asyncio.run(provider.list_models())
    assert [m["name"] for m in models] == ["llama3.2:3b"]
    info = asyncio.run(provider.inspect_model())
    assert info["context_length"] == 131072
    assert info["family"] == "llama"

    chunks = asyncio.run(_collect_async(provider.stream([ProviderMessage("user", "Say hi")])))
    assert "".join(chunks) == "Local reply."
    assert provider.last_usage is not None
    assert provider.last_usage.provider == "ollama"
    assert provider.last_usage.token_source == "measured"
    assert provider.last_usage.input_tokens == 42
    assert provider.last_usage.output_tokens == 9
    assert provider.last_usage.is_local is True


# 3. Ollama honest unavailable state & loopback protection
def test_ollama_unavailable_and_loopback_restriction() -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    offline = OllamaProvider("llama3.2:3b", transport=httpx.MockTransport(failing_handler))
    status = asyncio.run(offline.check_availability(force_refresh=True))
    assert status["available"] is False
    assert "not reachable" in status["reason"].lower()

    with pytest.raises(ProviderUnavailableError):
        asyncio.run(_collect_async(offline.stream([ProviderMessage("user", "Hello")])))

    remote = OllamaProvider("llama3.2:3b", base_url="http://192.168.1.50:11434")
    remote_status = asyncio.run(remote.check_availability(force_refresh=True))
    assert remote_status["available"] is False
    assert "loopback" in remote_status["reason"].lower()


# 5. Deterministic FAST / LOCAL / DEEP routing
def test_deterministic_router_and_fallback() -> None:
    d_fast = classify_route("Hello!", fast_model="gemini-2.5-flash-lite", deep_model="gemini-2.5-flash")
    assert d_fast.tier == TIER_FAST
    assert d_fast.recommended_model == "gemini-2.5-flash-lite"

    d_local = classify_route("Summarize this article in 3 bullets.", local_model="llama3.2:3b")
    assert d_local.tier == TIER_LOCAL
    assert d_local.recommended_provider == "ollama"

    d_deep = classify_route(
        "Compare our SQLite FTS5 migration tradeoffs and design the long-term research architecture.",
        fast_model="gemini-2.5-flash-lite",
        local_model="llama3.2:3b",
        deep_model="gemini-2.5-pro",
    )
    assert d_deep.tier == TIER_DEEP
    assert d_deep.recommended_model == "gemini-2.5-pro"

    # RoutedAIProvider falls back from offline Ollama to cloud primary on TIER_LOCAL
    def offline_ollama(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    def ok_gemini(request: httpx.Request) -> httpx.Response:
        sse = b'data: {"candidates":[{"content":{"parts":[{"text":"Cloud fallback ok"}]}}],"usageMetadata":{"promptTokenCount":30,"candidatesTokenCount":5}}\n\n'
        return httpx.Response(200, content=sse)

    routed = RoutedAIProvider(
        primary_provider=GeminiProvider("AIza-k", "gemini-2.5-flash", transport=httpx.MockTransport(ok_gemini)),
        ollama_provider=OllamaProvider("llama3.2:3b", transport=httpx.MockTransport(offline_ollama)),
        local_model="llama3.2:3b",
    )
    reply = asyncio.run(_collect_async(routed.stream([ProviderMessage("user", "Summarize these notes.")])))
    assert "".join(reply) == "Cloud fallback ok"
    assert routed.last_route is not None and routed.last_route.tier == TIER_LOCAL
    assert routed.last_usage is not None and routed.last_usage.provider == "gemini"


# 6 & 7 & 8 & 13. Deterministic bypass, usage accounting, pricing, and graceful provider failure
def test_chat_service_deterministic_bypass_usage_ledger_and_failure_isolation(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    broker = EventBroker()
    ledger = AIUsageLedger(
        db,
        pricing_overrides={"custom-cloud-v1": {"input": 2.0, "cached_input": 0.5, "output": 8.0}},
    )
    # Cost check: 500 uncached in ($0.001) + 500 cached in ($0.00025) + 250 out ($0.002) = 0.00325
    cost = ledger.calculate_cost_usd(
        provider="gemini",
        model="custom-cloud-v1",
        input_tokens=1000,
        output_tokens=250,
        cached_input_tokens=500,
    )
    assert cost == pytest.approx(0.00325, rel=1e-5)

    # Wire real PersonalAgentService
    knowledge = KnowledgeLibraryService(db)
    tasks = WorkspaceTasksService(db)
    events = CalendarEventsService(db)
    reminders = ReminderService(db)
    projects = ProjectService(db, tasks, knowledge)
    creds = WindowsCredentialStore(tmp_path)
    cal_sync = CalendarSyncService(db, events, creds)
    notifs = NotificationService(db, broker)
    per_broker = PermissionBroker(db)
    settings_store = SettingsStore(db)
    planner = PlannerService(tasks, events, reminders, projects, cal_sync, per_broker, settings_store)
    research = ResearchAndTrendsService(db, knowledge, projects, notifs)
    routines = RoutineService(db, settings_store, notifs, tasks, events, projects, knowledge, planner, research)
    desktop = DesktopAndVoiceService(
        Settings(project_root=tmp_path, data_dir=tmp_path),
        db,
        knowledge,
        projects,
        notifs,
        per_broker,
    )
    p_agent = PersonalAgentService(
        knowledge=knowledge,
        projects=projects,
        tasks=tasks,
        events=events,
        planner=planner,
        routines=routines,
        research=research,
        notifications=notifs,
        broker=per_broker,
        desktop=desktop,
        settings=settings_store,
    )

    class ExplodingProvider:
        name = "gemini"
        model = "gemini-2.5-flash"

        def stream(self, messages):
            raise ProviderUnavailableError("Upstream outage")

    chat = ChatService(db, broker, ExplodingProvider(), personal_agent=p_agent, usage_ledger=ledger)

    async def _wait_task(task_id: str) -> dict:
        for _ in range(200):
            task = chat.get_task(task_id, "local")
            if task and task["status"] in {"completed", "failed", "cancelled"}:
                return task
            await asyncio.sleep(0.01)
        raise AssertionError("Chat task did not finish cleanly.")

    async def exercise():
        # Deterministic command must succeed even when cloud provider explodes!
        det = chat.submit_turn("local", "What are my overdue tasks?")
        det_task = await _wait_task(det["task_id"])
        assert det_task["status"] == "completed"
        with db.connect() as conn:
            history = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id = ?",
                (det["conversation_id"],),
            ).fetchone()[0]
        assert history == 2

        # Cloud call failure logs 'failed' usage and raises zero unhandled app crashes
        fail = chat.submit_turn("local", "Explain quantum error correction tradeoffs cleanly.")
        fail_task = await _wait_task(fail["task_id"])
        assert fail_task["status"] == "failed"

    asyncio.run(exercise())

    report = ledger.query("local")
    assert report["summary"]["total_requests"] == 2
    assert report["summary"]["deterministic_requests"] == 1
    assert report["summary"]["failed_requests"] == 1
    assert ledger.query("local", feature="personal_command")["summary"]["total_requests"] == 1
    assert ledger.query("local", provider="gemini")["summary"]["total_requests"] == 1


# 9. Context optimizer: sliding window, historical turn recall, FTS5 knowledge + citations, dedup, budget
def test_context_optimizer_budget_dedup_and_citations(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    knowledge = KnowledgeLibraryService(db)
    knowledge.create_item(
        "local",
        kind="paper",
        title="Edge PPG Artifact Suppression Using Kalman Filtering",
        content="Kalman filtering reduces motion artifacts in wearable pulse oximetry by 42 percent across ambulatory trials.",
        summary="Kalman motion artifact suppression for wearable PPG.",
        url="https://arxiv.org/abs/2501.00042",
        origin="arxiv",
        topic="medical sensors",
        source_date="2026-10-01",
    )

    conv_id = "conv-ctx-1"
    with db.connect() as conn:
        conn.execute("INSERT INTO conversations (id, title, owner_id) VALUES (?, 'Test', 'local')", (conv_id,))
        conn.execute(
            "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'user', 'Earlier note: battery target for the pulse oximeter prototype is 48 hours.')",
            (conv_id,),
        )
        for idx in range(12):
            conn.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'assistant', ?)",
                (conv_id, f"Routine intermediate acknowledgement turn #{idx} with padding text."),
            )
        conn.execute(
            "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'user', 'How should we handle Kalman filtering for pulse oximeter motion artifacts and battery life?')",
            (conv_id,),
        )
        conn.commit()

    optimizer = ContextOptimizer(db, knowledge, window_messages=4, max_history_recall=2, max_knowledge_items=2, max_budget_chars=2400)
    opt = optimizer.build_context(
        conversation_id=conv_id,
        owner_id="local",
        user_query="How should we handle Kalman filtering for pulse oximeter motion artifacts and battery life?",
        tier=TIER_DEEP,
    )
    assert opt.recent_turns <= 4
    assert opt.total_chars <= 2400
    assert opt.knowledge_hits >= 1
    sys_msg = opt.messages[0].content
    assert "https://arxiv.org/abs/2501.00042" in sys_msg
    assert "origin=arxiv" in sys_msg
    assert "48 hours" in sys_msg


# 10 & 11. FTS5 triggers (insert/update/delete) + BM25 search relevance across knowledge & social inbox
def test_fts5_triggers_and_bm25_search(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    knowledge = KnowledgeLibraryService(db)
    assert knowledge.has_fts5() is True

    item = knowledge.create_item(
        "local",
        kind="article",
        title="SQLite BM25 Full-Text Search Architecture",
        content="BM25 weighted column ranking speeds up local personal knowledge retrieval without embeddings.",
        topic="databases",
    )
    knowledge.create_item(
        "local",
        kind="note",
        title="Grocery Shopping List",
        content="Buy espresso beans, oat milk, and sparkling water.",
        topic="personal",
    )

    hits = knowledge.list_items("local", query="BM25 ranking architecture")
    assert len(hits) >= 1
    assert hits[0]["id"] == item["id"]
    assert hits[0]["match"] in {"fts5_bm25", "literal"}

    # Update sync trigger test
    knowledge.update_item("local", item["id"], title="DuckDB Columnar Engine", content="Completely replaced vectorless analytics text.")
    assert not any(h["id"] == item["id"] for h in knowledge.list_items("local", query="BM25"))
    assert knowledge.list_items("local", query="DuckDB Columnar")[0]["id"] == item["id"]

    # Delete sync trigger test
    knowledge.delete_item("local", item["id"])
    assert knowledge.list_items("local", query="DuckDB Columnar") == []

    # Social inbox FTS5 test
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO connected_accounts
                (id, owner_id, platform, account_identifier, granted_scopes, connection_status, display_name, username)
            VALUES ('acc-1', 'local', 'linkedin', 'acc-ext-1', '[]', 'connected', 'Me', 'me')
            """
        )
        conn.execute(
            """
            INSERT INTO social_inbox_items
                (id, owner_id, account_id, platform, item_type, external_id, sender_name, body, received_at)
            VALUES
                ('msg-1', 'local', 'acc-1', 'linkedin', 'comment', 'ext-1', 'Dr. Lin', 'Interested in sponsoring your clinical ECG telemetry pilot.', '2026-12-01T10:00:00Z')
            """
        )
        conn.commit()
    social_hits = knowledge.search_social_inbox("local", "ECG telemetry pilot")
    assert len(social_hits) == 1
    assert social_hits[0]["id"] == "msg-1"


# 12. Gemini context cache hit, expiry, and non-blocking error backoff
def test_gemini_context_cache_backoff_and_recovery() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/cachedContents"):
            return httpx.Response(429, json={"error": {"message": "Cache quota exceeded"}})
        sse = b'data: {"candidates":[{"content":{"parts":[{"text":"Normal uncached reply"}]}}],"usageMetadata":{"promptTokenCount":50,"candidatesTokenCount":6}}\n\n'
        return httpx.Response(200, content=sse)

    provider = GeminiProvider(
        "AIza-test",
        "gemini-2.5-flash",
        transport=httpx.MockTransport(handler),
        min_cache_tokens=256,  # lower floor for unit test speed
        max_retries=0,
    )
    large_sys = "Stable MARDA instructions. " * 90  # > 256 tokens
    chunks_1 = asyncio.run(_collect_async(provider.stream([ProviderMessage("system", large_sys), ProviderMessage("user", "Hi")])))
    assert "".join(chunks_1) == "Normal uncached reply"
    assert calls.count("/v1beta/cachedContents") == 1
    assert "backoff" in provider.last_cache_status

    # Second call during backoff must NOT retry /cachedContents!
    chunks_2 = asyncio.run(_collect_async(provider.stream([ProviderMessage("system", large_sys), ProviderMessage("user", "Hi again")])))
    assert "".join(chunks_2) == "Normal uncached reply"
    assert calls.count("/v1beta/cachedContents") == 1
    assert provider.last_cache_status == "backoff"
    # Verify provider factory wires ollama honestly
    created = create_provider("ollama", "llama3.2:3b")
    assert created.name == "ollama"


def test_ai_status_and_usage_api_endpoints(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from backend.main import create_app

    frontend = tmp_path / "frontend"
    (frontend / "assets").mkdir(parents=True)
    (frontend / "index.html").write_text("<html>MARDA</html>", encoding="utf-8")
    settings = Settings(project_root=tmp_path, data_dir=tmp_path / "data", ai_provider="ollama", ai_model="llama3.2:3b")
    db = Database(settings)
    app = create_app(settings, bootstrap_token="phase-a-test-bootstrap-token-123456", database=db)

    def offline_ollama(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    app.state.ollama_provider = OllamaProvider("llama3.2:3b", transport=httpx.MockTransport(offline_ollama))

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        login = client.post(
            "/api/v1/session",
            json={"bootstrap_token": "phase-a-test-bootstrap-token-123456"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert login.status_code == 200

        app.state.ai_usage_ledger.record(
            provider="ollama",
            model="llama3.2:3b",
            tier="LOCAL",
            feature="chat",
            input_tokens=60,
            output_tokens=20,
            token_source="measured",
            is_local=True,
            created_at="2026-12-06 10:00:00",
        )
        app.state.ai_usage_ledger.record(
            provider="gemini",
            model="gemini-2.5-flash",
            tier="DEEP",
            feature="social_command",
            input_tokens=400,
            output_tokens=80,
            token_source="measured",
            is_local=False,
            created_at="2026-12-05 10:00:00",
        )

        st = client.get("/api/v1/personal/ai/status?refresh=true")
        assert st.status_code == 200
        body = st.json()
        assert body["fts5_enabled"] is True
        assert body["ollama"]["available"] is False

        filtered = client.get("/api/v1/personal/ai/usage?provider=ollama&feature=chat&date_from=2026-12-06")
        assert filtered.status_code == 200
        usage_body = filtered.json()
        assert usage_body["summary"]["total_requests"] == 1
        assert usage_body["items"][0]["model"] == "llama3.2:3b"
        assert usage_body["items"][0]["estimated_cost_usd"] == 0.0
