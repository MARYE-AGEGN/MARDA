"""Real measured benchmark comparing MARDA pre-Phase A vs Phase A AI infrastructure.

Runs strictly against real SQLite + Phase A modules in an isolated temporary directory
and prints actual measured token, character, routing, and FTS5 retrieval metrics.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

from backend.application.chat import ChatService
from backend.application.events import EventBroker
from backend.application.calendar_events import CalendarEventsService
from backend.application.reminders import ReminderService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.core.config import Settings
from backend.database.connection import Database
from backend.providers.base import ProviderMessage, estimate_token_count
from backend.providers.gemini import GeminiProvider
from backend.providers.ollama import OllamaProvider
from backend.providers.router import RoutedAIProvider, classify_route
from backend.security.credential_store import WindowsCredentialStore
from backend.services.personal.agent import PersonalAgentService
from backend.services.personal.ai_usage import AIUsageLedger
from backend.services.personal.calendar_sync import CalendarSyncService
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
from backend.services.personal.text import rank


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        settings = Settings(
            project_root=Path.cwd(),
            data_dir=tmp_path,
            ai_provider="gemini",
            ai_model="gemini-2.5-flash",
            sqlite_busy_timeout_ms=5000,
            port=8000,
            session_ttl_seconds=1800,
            log_level="WARNING",
        )
        db = Database(settings)
        db.initialize()

        knowledge = KnowledgeLibraryService(db)
        tasks = WorkspaceTasksService(db)
        events = CalendarEventsService(db)
        reminders = ReminderService(db)
        projects = ProjectService(db, tasks, knowledge)
        creds = WindowsCredentialStore(tmp_path)
        cal_sync = CalendarSyncService(db, events, creds)
        broker = EventBroker()
        notifs = NotificationService(db, broker)
        per_broker = PermissionBroker(db)
        settings_store = SettingsStore(db)
        planner = PlannerService(tasks, events, reminders, projects, cal_sync, per_broker, settings_store)
        research = ResearchAndTrendsService(db, knowledge, projects, notifs)
        routines = RoutineService(db, settings_store, notifs, tasks, events, projects, knowledge, planner, research)
        desktop = DesktopAndVoiceService(settings, db, knowledge, projects, notifs, per_broker)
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

        # Seed 150 knowledge items (including 3 directly relevant items).
        topics = [
            "finance", "logistics", "architecture", "compliance",
            "cooking", "horticulture", "astronomy", "acoustics", "hydrology",
        ]
        for idx in range(147):
            t_name = topics[idx % len(topics)]
            knowledge.create_item(
                "local",
                kind="article",
                title=f"{t_name.capitalize()} dossier code{idx * 31 + 7} section{idx}",
                content=(
                    f"Reference record alpha{idx} beta{idx * 17} gamma{idx * 29} in domain {t_name} "
                    f"describing metric{idx} delta{idx * 13} workflow."
                ),
                url=f"https://example.org/notes/{t_name}/{idx}",
                topic=t_name,
            )
        relevant_ids = []
        for idx, title in enumerate(
            [
                "Wearable PPG Motion Artifact Removal via Adaptive Kalman Filter",
                "Low-Power Bluetooth Telemetry for Clinical Sensor Nodes",
                "SQLite FTS5 BM25 Ranking in Local-First Assistive Agents",
            ]
        ):
            created = knowledge.create_item(
                "local",
                kind="paper",
                title=title,
                content=f"Empirical validation showing adaptive Kalman filter reduces wearable PPG noise and preserves clinical SpO2 fidelity (#{idx}).",
                summary=f"Summary of {title}",
                url=f"https://example.org/paper/{idx}",
                origin="arxiv",
                topic="sensors",
            )
            relevant_ids.append(created["id"])

        # Seed a 24-turn conversation (~14,000 chars uncompressed).
        conv_id = "bench-conv-1"
        with db.connect() as conn:
            conn.execute("INSERT INTO conversations (id, title, owner_id) VALUES (?, 'Bench', 'local')", (conv_id,))
            conn.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'user', 'Design constraint: wearable pulse oximeter battery budget is strictly 48 hours per charge.')",
                (conv_id,),
            )
            for idx in range(22):
                role = "user" if idx % 2 == 0 else "assistant"
                conn.execute(
                    "INSERT INTO messages (conversation_id, role, content) VALUES (?, ?, ?)",
                    (conv_id, role, f"Turn {idx}: general status review and formatting discussion. " * 10),
                )
            conn.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'user', 'Summarize how adaptive Kalman filtering helps our wearable PPG telemetry within the battery budget.')",
                (conv_id,),
            )
            conn.commit()

        # Baseline BEFORE measurement: naive 20-message dump + top-10 unfiltered knowledge scan
        with db.connect() as conn:
            naive_rows = conn.execute(
                "SELECT role, content FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 20",
                (conv_id,),
            ).fetchall()
        naive_context_chars = sum(len(r["content"]) for r in reversed(naive_rows))
        naive_est_tokens = estimate_token_count("".join(r["content"] for r in naive_rows))

        # Python full-scan baseline timing for knowledge retrieval (semantic scan across all rows)
        with db.connect() as conn:
            all_docs = [
                (r["id"], f"{r['title']} {r['title']} {r['summary']} {r['content']}")
                for r in conn.execute("SELECT id, title, summary, content FROM knowledge_items WHERE owner_id='local'").fetchall()
            ]
        t_scan_start = time.perf_counter()
        python_scores = rank("Kalman wearable PPG telemetry", all_docs)
        python_ms = (time.perf_counter() - t_scan_start) * 1000.0
        python_top3 = [doc_id for doc_id, _ in sorted(python_scores.items(), key=lambda x: x[1], reverse=True)[:3]]

        # AFTER Phase A FTS5 BM25 retrieval timing & quality
        t_fts_start = time.perf_counter()
        fts_hits = knowledge.list_items("local", query="Kalman wearable PPG telemetry", limit=3)
        fts_ms = (time.perf_counter() - t_fts_start) * 1000.0
        fts_top3 = [item["id"] for item in fts_hits]
        relevant_recall_at_3 = sum(1 for item_id in relevant_ids if item_id in fts_top3)

        # Phase A ContextOptimizer measurement
        optimizer = ContextOptimizer(db, knowledge, window_messages=6, max_history_recall=2, max_knowledge_items=3, max_budget_chars=6000)
        deep_query = "Compare adaptive Kalman filtering tradeoffs for wearable PPG telemetry against our 48 hour battery budget."
        optimized = optimizer.build_context(
            conversation_id=conv_id,
            owner_id="local",
            user_query=deep_query,
            tier="DEEP",
        )

        # Simulate realistic provider workload of 5 representative turns (mocked HTTP transport, zero network calls)
        # Turn 1: Greeting -> FAST
        # Turn 2: Overdue task command -> DETERMINISTIC (bypass LLM)
        # Turn 3: Summarize text -> LOCAL (Ollama)
        # Turn 4: Classify inquiry -> LOCAL (Ollama)
        # Turn 5: Deep comparison -> DEEP (Gemini)
        def gemini_mock(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            chars = len(json.dumps(body))
            in_tok = max(10, chars // 4)
            sse = (
                f'data: {{"candidates":[{{"content":{{"parts":[{{"text":"Structured cloud response."}}]}}}}],'
                f'"usageMetadata":{{"promptTokenCount":{in_tok},"candidatesTokenCount":48,"cachedContentTokenCount":0}}}}\n\n'
            ).encode("utf-8")
            return httpx.Response(200, content=sse)

        def ollama_mock(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "llama3.2:3b", "size": 1000, "details": {}}]})
            body = json.loads(request.content.decode("utf-8"))
            in_tok = max(10, len(json.dumps(body)) // 4)
            ndjson = (
                json.dumps({"message": {"role": "assistant", "content": "Concise local summary."}, "done": True, "prompt_eval_count": in_tok, "eval_count": 24})
                + "\n"
            ).encode("utf-8")
            return httpx.Response(200, content=ndjson)

        ledger = AIUsageLedger(db)
        gemini = GeminiProvider("AIza-bench", "gemini-2.5-flash", transport=httpx.MockTransport(gemini_mock), max_retries=0)
        fast_gemini = GeminiProvider("AIza-bench", "gemini-2.5-flash-lite", transport=httpx.MockTransport(gemini_mock), max_retries=0)
        ollama = OllamaProvider("llama3.2:3b", transport=httpx.MockTransport(ollama_mock))
        routed = RoutedAIProvider(
            primary_provider=gemini,
            ollama_provider=ollama,
            fast_provider=fast_gemini,
            fast_model="gemini-2.5-flash-lite",
            local_model="llama3.2:3b",
            deep_model="gemini-2.5-flash",
        )
        chat = ChatService(db, broker, routed, personal_agent=p_agent, context_optimizer=optimizer, usage_ledger=ledger)

        prompts = [
            "Hello!",
            "What are my overdue tasks?",
            "Summarize this log into 3 short bullets.",
            "Classify this inquiry as bug or feature.",
            deep_query,
        ]

        async def run_turns() -> None:
            for p in prompts:
                submitted = chat.submit_turn("local", p, conversation_id=conv_id)
                for _ in range(300):
                    t = chat.get_task(submitted["task_id"], "local")
                    if t and t["status"] in {"completed", "failed", "cancelled"}:
                        break
                    await asyncio.sleep(0.01)

        asyncio.run(run_turns())
        after_summary = ledger.summary("local")

        # Baseline naive cost if ALL 5 prompts sent raw unoptimized 20-turn cloud context (~naive_est_tokens in + 48 out each) to gemini-2.5-flash
        baseline_total_in = naive_est_tokens * 5
        baseline_total_out = 48 * 5
        baseline_cost = ledger.calculate_cost_usd(
            provider="gemini",
            model="gemini-2.5-flash",
            input_tokens=baseline_total_in,
            output_tokens=baseline_total_out,
        )

        report = {
            "context_comparison": {
                "baseline_naive_20_turn_chars": naive_context_chars,
                "baseline_naive_est_input_tokens": naive_est_tokens,
                "phase_a_optimized_chars": optimized.total_chars,
                "phase_a_optimized_est_input_tokens": optimized.estimated_input_tokens,
                "phase_a_knowledge_citations_injected": optimized.knowledge_hits,
                "phase_a_older_turns_recalled": optimized.recalled_turns,
            },
            "retrieval_comparison": {
                "corpus_items": 150,
                "python_full_scan_ms": round(python_ms, 3),
                "sqlite_fts5_bm25_ms": round(fts_ms, 3),
                "relevant_in_top3_python": sum(1 for i in relevant_ids if i in python_top3),
                "relevant_in_top3_fts5": relevant_recall_at_3,
            },
            "workload_5_prompts": {
                "baseline_cloud_requests": 5,
                "baseline_local_requests": 0,
                "baseline_deterministic_bypasses": 0,
                "baseline_input_tokens_est": baseline_total_in,
                "baseline_output_tokens_est": baseline_total_out,
                "baseline_estimated_cost_usd": baseline_cost,
                "phase_a_total_recorded_turns": after_summary["total_requests"],
                "phase_a_cloud_requests": after_summary["cloud_requests"],
                "phase_a_local_requests": after_summary["local_requests"],
                "phase_a_deterministic_requests": after_summary["deterministic_requests"],
                "phase_a_input_tokens": after_summary["input_tokens"],
                "phase_a_output_tokens": after_summary["output_tokens"],
                "phase_a_avg_latency_ms": after_summary["avg_latency_ms"],
                "phase_a_estimated_cost_usd": after_summary["estimated_cost_usd"],
            },
        }
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
