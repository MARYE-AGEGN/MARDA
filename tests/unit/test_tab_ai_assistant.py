from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from backend.application.chat import LOCAL_OWNER_ID
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.providers.gemini import GeminiProvider


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path / "app-data",
    )


def test_tab_planner_project_and_routine_tools_and_tab_context(tmp_path: Path) -> None:
    seen_payloads: list[dict[str, Any]] = []

    def gemini_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": "Planned your schedule on the Planner tab."}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 14},
            },
        )

    settings = _make_settings(tmp_path)
    headers = {"Origin": "http://127.0.0.1:8000"}
    app = create_app(
        settings,
        bootstrap_token="tab-ai-bootstrap-token-0000000000001",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(gemini_handler)),
    )

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/api/v1/session", json={"bootstrap_token": "tab-ai-bootstrap-token-0000000000001"}, headers=headers).status_code == 200
        ga = app.state.gemini_agent

        # 1. Create a task (auto or pending), project, milestone
        env_proj = ga._execute_tool(  # noqa: SLF001
            LOCAL_OWNER_ID,
            "create_project",
            {"name": "Thesis Writing", "description": "Finish chapters 1-3", "goals": "Draft methods; Run stats", "priority": "high", "stage": "in_progress"},
        )
        assert env_proj["status"] == "SUCCESS_VERIFIED"
        assert env_proj["data"]["project"]["name"] == "Thesis Writing"

        env_list = ga._execute_tool(LOCAL_OWNER_ID, "list_projects", {})  # noqa: SLF001
        assert env_list["status"] == "SUCCESS_VERIFIED"
        assert env_list["data"]["count"] >= 1

        env_ms = ga._execute_tool(  # noqa: SLF001
            LOCAL_OWNER_ID,
            "add_project_milestone",
            {"project_id_or_name": "Thesis Writing", "title": "Complete Methods Draft"},
        )
        assert env_ms["status"] == "SUCCESS_VERIFIED"
        assert env_ms["data"]["milestone"]["title"] == "Complete Methods Draft"

        # 2. Seed an open workspace task & test planner / allocate / reschedule / routines
        task = app.state.workspace_tasks_service.create_task(
            LOCAL_OWNER_ID,
            title="Write methods section",
            description="Draft methods",
            priority="high",
            due_at=datetime.now(timezone.utc) + timedelta(hours=3),
        )

        env_daily = ga._execute_tool(LOCAL_OWNER_ID, "get_daily_plan", {})  # noqa: SLF001
        assert env_daily["status"] == "SUCCESS_VERIFIED"
        assert "free_slots" in env_daily["data"]

        env_weekly = ga._execute_tool(LOCAL_OWNER_ID, "get_weekly_plan", {})  # noqa: SLF001
        assert env_weekly["status"] == "SUCCESS_VERIFIED"

        env_overdue = ga._execute_tool(LOCAL_OWNER_ID, "get_overdue_tasks", {})  # noqa: SLF001
        assert env_overdue["status"] == "SUCCESS_VERIFIED"

        env_plan_day = ga._execute_tool(LOCAL_OWNER_ID, "propose_day_schedule", {})  # noqa: SLF001
        assert env_plan_day["status"] in {"AWAITING_APPROVAL", "SUCCESS_VERIFIED"}

        env_alloc = ga._execute_tool(  # noqa: SLF001
            LOCAL_OWNER_ID,
            "allocate_project_time",
            {"project_id_or_name": "Thesis Writing", "hours": 2, "days": 3},
        )
        assert env_alloc["status"] == "AWAITING_APPROVAL"
        assert env_alloc["approval_required"] is True
        assert env_alloc["data"]["proposal"]["action_type"] == "plan.apply"
        assert len(env_alloc["data"]["blocks"]) >= 1

        env_resched = ga._execute_tool(  # noqa: SLF001
            LOCAL_OWNER_ID,
            "reschedule_task",
            {"task_query": task["title"], "new_due": "tomorrow 10am"},
        )
        assert env_resched["status"] == "AWAITING_APPROVAL"
        assert env_resched["approval_required"] is True
        assert env_resched["data"]["proposal"]["action_type"] == "task.update"

        env_routines = ga._execute_tool(LOCAL_OWNER_ID, "manage_routines", {"action": "list"})  # noqa: SLF001
        assert env_routines["status"] == "SUCCESS_VERIFIED"
        assert len(env_routines["data"]["routines"]) >= 1
        first_routine_name = env_routines["data"]["routines"][0]["name"]

        env_disable = ga._execute_tool(  # noqa: SLF001
            LOCAL_OWNER_ID,
            "manage_routines",
            {"action": "disable", "routine_name_or_kind": first_routine_name},
        )
        assert env_disable["status"] == "SUCCESS_VERIFIED"
        assert env_disable["data"]["routine"]["enabled"] is False

        env_enable = ga._execute_tool(  # noqa: SLF001
            LOCAL_OWNER_ID,
            "manage_routines",
            {"action": "enable", "routine_name_or_kind": first_routine_name},
        )
        assert env_enable["status"] == "SUCCESS_VERIFIED"
        assert env_enable["data"]["routine"]["enabled"] is True

        # 3. Verify POST /agent/command preserves active_section + page_context into Gemini prompt
        r_cmd = client.post(
            "/api/v1/personal/agent/command",
            headers=headers,
            json={
                "message": "Check my schedule",
                "conversation_id": "tab-planner",
                "active_section": "planner",
                "page_context": {"selected_date": "2026-12-07", "alloc_hours": "3"},
            },
        )
        assert r_cmd.status_code == 200
        assert r_cmd.json()["handled"] is True
        user_turn_text = seen_payloads[-1]["contents"][-1]["parts"][0]["text"]
        assert "Active MARDA Tab: planner" in user_turn_text
        assert "selected_date" in user_turn_text


def test_ai_assist_write_route_and_ui_presence(tmp_path: Path) -> None:
    def gemini_writer_handler(req: httpx.Request) -> httpx.Response:
        # Return fenced JSON plus an extra non-allowlisted key to confirm strict filtering
        payload = {
            "fields": {
                "title": "Design Review Sprint",
                "description": "Review sensor fusion latency benchmarks and prepare test matrix.",
                "starts_at": "2026-12-08T10:00",
                "ends_at": "2026-12-08T11:00",
                "unexpected_key": "must_be_filtered",
            },
            "summary": "Drafted a 1-hour Design Review Sprint for tomorrow at 10:00.",
        }
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": f"```json\n{json.dumps(payload)}\n```"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 55, "candidatesTokenCount": 42},
            },
        )

    settings = _make_settings(tmp_path)
    headers = {"Origin": "http://127.0.0.1:8000"}
    app = create_app(
        settings,
        bootstrap_token="assist-write-bootstrap-tok-000000001",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(gemini_writer_handler)),
    )

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/api/v1/session", json={"bootstrap_token": "assist-write-bootstrap-tok-000000001"}, headers=headers).status_code == 200

        r = client.post(
            "/api/v1/personal/ai/assist-write",
            headers=headers,
            json={
                "section": "calendar",
                "target_form": "calendar-event-form",
                "instruction": "Draft a 1-hour design review tomorrow at 10am",
                "current_fields": {"title": "Design Review"},
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["verified"] is True
        assert body["target_form"] == "calendar-event-form"
        assert body["fields"]["title"] == "Design Review Sprint"
        assert "unexpected_key" not in body["fields"]
        assert body["summary"].startswith("Drafted")

        # Unsupported form target -> 422
        r_bad = client.post(
            "/api/v1/personal/ai/assist-write",
            headers=headers,
            json={"section": "calendar", "target_form": "unknown-form", "instruction": "hi"},
        )
        assert r_bad.status_code == 422

        # Usage ledger recorded calendar_ai_assist_write
        usage_report = app.state.ai_usage_ledger.query(LOCAL_OWNER_ID, feature="calendar_ai_assist_write")
        assert usage_report["summary"]["total_requests"] >= 1

    # Unconfigured Gemini returns 503 cleanly
    app_no_ai = create_app(
        _make_settings(tmp_path / "noai"),
        bootstrap_token="assist-write-noai-bootstrap-00000001",
        database=Database(_make_settings(tmp_path / "noai")),
    )
    app_no_ai.state.gemini_agent = None
    with TestClient(app_no_ai, base_url="http://127.0.0.1:8000") as client_no_ai:
        assert client_no_ai.post("/api/v1/session", json={"bootstrap_token": "assist-write-noai-bootstrap-00000001"}, headers=headers).status_code == 200
        r_503 = client_no_ai.post(
            "/api/v1/personal/ai/assist-write",
            headers=headers,
            json={"section": "tasks", "target_form": "workspace-task-form", "instruction": "Write task"},
        )
        assert r_503.status_code == 503

    # Verify HTML wiring across Planner/Calendar/Tasks/Reminders/Projects/Knowledge/Research/Social
    html = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(encoding="utf-8")
    for expected in (
        'id="marda-tab-copilot"',
        'id="topbar-ai-copilot-btn"',
        'data-ai-write-form="workspace-task-form"',
        'data-ai-write-form="calendar-event-form"',
        'data-ai-write-form="reminder-form"',
        'data-ai-write-form="pi-project-form"',
        'data-ai-write-form="pi-kl-form"',
        'data-ai-write-form="note-form"',
        'data-ai-write-form="pi-research-source-form"',
        'data-ai-write-form="social-draft-form"',
        'data-ai-write-form="social-publish-form"',
    ):
        assert expected in html


def test_ai_writing_flow_humanize_continue_and_ideas(tmp_path: Path) -> None:
    seen_prompts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        user_txt = body["contents"][-1]["parts"][0]["text"]
        seen_prompts.append(user_txt)
        if "Brainstorm 4 to 6" in user_txt:
            reply = "- **Start with the problem**: Open with one real gap from clinic testing.\n- **Show trade-offs**: Explain why you picked your approach."
        elif "next 1 to 2 natural paragraphs" in user_txt:
            reply = "Once your main claim feels sharp, sketch the figures before writing full prose. That keeps the story tight."
        else:
            reply = "Start by asking what single result a reader should remember after scanning your conference paper."
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": reply}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 28},
            },
        )

    settings = _make_settings(tmp_path)
    headers = {"Origin": "http://127.0.0.1:8000"}
    app = create_app(
        settings,
        bootstrap_token="writing-flow-bootstrap-tok-0000001",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(handler)),
    )

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/api/v1/session", json={"bootstrap_token": "writing-flow-bootstrap-tok-0000001"}, headers=headers).status_code == 200

        for action, check_word in [
            ("humanize", "conference paper"),
            ("continue", "figures"),
            ("ideas", "Start with the problem"),
        ]:
            r = client.post(
                "/api/v1/personal/ai/writing-flow",
                headers=headers,
                json={
                    "action": action,
                    "text": "write baout hwo write cionference paper",
                    "title": "Conference Paper Guide",
                    "context": "Knowledge Library",
                    "tone": "natural",
                },
            )
            assert r.status_code == 200
            data = r.json()
            assert data["ok"] is True and data["ai_powered"] is True
            assert check_word in data["result"]

        assert len(seen_prompts) == 3
        usage_report = app.state.ai_usage_ledger.query(LOCAL_OWNER_ID, feature="writing_flow_humanize")
        assert usage_report["summary"]["total_requests"] >= 1

