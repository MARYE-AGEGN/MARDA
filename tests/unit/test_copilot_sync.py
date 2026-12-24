from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from backend.application.chat import LOCAL_OWNER_ID
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.providers.gemini import GeminiProvider
from backend.services.personal.voice_media import sanitize_for_speech


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path / "app-data",
    )


def test_sanitize_for_speech_strips_tool_logs_paths_uuids_and_markdown() -> None:
    raw = (
        "### **Your Result**\n"
        "That is your right hand. Check C:\\Users\\Owner\\AppData\\Local\\MARDA\\snap.png "
        "or /api/v1/personal/media/snapshots/cam-1.png (id 67a3f4e2-6323-4550-9c2b-eefbbf55b9ec).\n"
        "[Executed tools: inspect_camera_view({\"question\": \"left or right\"}) | "
        "Results: [{\"execution_id\": \"787f3b8b-e85d-4f11-9257-2e2d091fc221\", \"ok\": true}]]"
    )
    cleaned = sanitize_for_speech(raw, max_chars=420)
    assert "Executed tools" not in cleaned
    assert "C:\\Users" not in cleaned
    assert "/api/v1/" not in cleaned
    assert "67a3f4e2" not in cleaned
    assert "**" not in cleaned
    assert "###" not in cleaned
    assert "That is your right hand." in cleaned


def test_voice_stop_command_stops_tts_immediately_without_synthesizing(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        bootstrap_token="stop-cmd-test-bootstrap-token-0001",
        database=Database(settings),
    )
    vm = app.state.voice_media
    pa = app.state.personal_agent

    stopped_calls = 0

    def fake_stop() -> dict[str, Any]:
        nonlocal stopped_calls
        stopped_calls += 1
        return {"stopped": True, "was_speaking": True, "is_speaking": False}

    monkeypatch.setattr(vm, "stop_speaking", fake_stop)
    synth_calls = 0
    monkeypatch.setattr(vm, "synthesize_wav", lambda *a, **k: (synth_calls := synth_calls + 1) and {"ok": True})

    with TestClient(app, base_url="http://127.0.0.1:8000"):
        for phrase in ("stop", "Stopped", "Stop talking please", "Be quiet"):
            res = pa.handle_voice_command(LOCAL_OWNER_ID, phrase, speak_reply=True, generate_audio=True)
            assert res["intent"] == "stop_speaking"
            assert res["ui_action"] == "stop_speaking"
            assert res["verified"] is True
            assert res["audio"]["ok"] is False

    assert stopped_calls == 4
    assert synth_calls == 0


def test_tool_leak_removed_and_propose_approve_cross_tab_sync(tmp_path: Path) -> None:
    seen_contents: list[list[dict[str, Any]]] = []
    phase = {"step": "propose"}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_contents.append(body.get("contents") or [])
        contents = body.get("contents") or []
        has_tool_resp = any(
            isinstance(p, dict) and "functionResponse" in p
            for c in contents
            for p in (c.get("parts") or [])
        )
        if phase["step"] == "propose":
            if not has_tool_resp:
                return httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "id": "call_prop_1",
                                                "name": "propose_day_schedule",
                                                "args": {"day": "2026-12-08", "block_minutes": 60},
                                            },
                                            "thoughtSignature": "sig-p1",
                                        }
                                    ],
                                }
                            }
                        ],
                        "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 20},
                    },
                )
            # Even if Gemini hallucinates an [Executed tools: ...] suffix, orchestrator strips it
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "text": "I proposed focus blocks for 2026-12-08.\n[Executed tools: propose_day_schedule() | Results: [{\"ok\": true}]]"
                                    }
                                ],
                            }
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 70, "candidatesTokenCount": 25},
                },
            )

        if phase["step"] == "approve":
            if not has_tool_resp:
                return httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "id": "call_app_1",
                                                "name": "resolve_pending_approval",
                                                "args": {"request_id_or_latest": "latest", "decision": "approve"},
                                            },
                                            "thoughtSignature": "sig-a1",
                                        }
                                    ],
                                }
                            }
                        ],
                        "usageMetadata": {"promptTokenCount": 60, "candidatesTokenCount": 20},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "candidates": [{"content": {"role": "model", "parts": [{"text": "Committed your focus blocks to your calendar for 2026-12-08."}]}}],
                    "usageMetadata": {"promptTokenCount": 80, "candidatesTokenCount": 18},
                },
            )

        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [{"text": "Done."}]}}]})

    settings = _make_settings(tmp_path)
    headers = {"Origin": "http://127.0.0.1:8000"}
    app = create_app(
        settings,
        bootstrap_token="copilot-sync-test-bootstrap-token-01",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(handler)),
    )

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/api/v1/session", json={"bootstrap_token": "copilot-sync-test-bootstrap-token-01"}, headers=headers).status_code == 200
        # Seed a pending workspace task so propose_day_schedule produces a proposal
        app.state.workspace_tasks_service.create_task(LOCAL_OWNER_ID, title="Write gait paper", priority="high")

        # 1. Propose day schedule
        r_prop = client.post(
            "/api/v1/personal/agent/command",
            headers=headers,
            json={"message": "Plan my work for 2026-12-08", "conversation_id": "tab-planner", "active_section": "planner"},
        )
        assert r_prop.status_code == 200
        b_prop = r_prop.json()
        assert "[Executed tools:" not in b_prop["reply"]
        assert b_prop["sync_hints"]["focus_date"] == "2026-12-08"
        assert "planner" in b_prop["sync_hints"]["refresh_sections"]
        assert len(b_prop["proposals"]) == 1

        # 2. Approve via Gemini resolve_pending_approval tool and verify history turn does NOT inject [Executed tools: ...] into model parts
        phase["step"] = "approve"
        seen_contents.clear()
        r_app = client.post(
            "/api/v1/personal/agent/command",
            headers=headers,
            json={"message": "Yes, commit them", "conversation_id": "tab-planner", "active_section": "planner"},
        )
        assert r_app.status_code == 200
        b_app = r_app.json()
        assert b_app["verified"] is True
        assert b_app["sync_hints"]["suggested_tab"] == "calendar"
        assert b_app["sync_hints"]["focus_date"] == "2026-12-08"

        # Check model history sent to Gemini never contains [Executed tools:
        model_hist_texts = [
            str(p.get("text") or "")
            for c in seen_contents[0]
            if c.get("role") == "model"
            for p in (c.get("parts") or [])
        ]
        assert all("[Executed tools:" not in t for t in model_hist_texts)

        # Verify events were actually committed into Calendar / Daily Planner
        day_plan = client.get("/api/v1/personal/planner/daily?date=2026-12-08").json()
        assert len(day_plan["events"]) >= 1

        # 3. Direct cross-tab Social & Knowledge tools
        ga = app.state.gemini_agent
        draft_env = ga._execute_tool(  # noqa: SLF001
            LOCAL_OWNER_ID,
            "create_social_draft",
            {"platform": "linkedin", "title": "Wearable Gait Findings", "content": "New benchmark results.", "hashtags": "AI,Biomechanics"},
        )
        assert draft_env["status"] == "SUCCESS_VERIFIED"
        assert draft_env["data"]["suggested_tab"] == "social"

        list_env = ga._execute_tool(LOCAL_OWNER_ID, "list_social_drafts", {})  # noqa: SLF001
        assert list_env["status"] == "SUCCESS_VERIFIED"
        assert list_env["evidence"]["draft_count"] == 1

        stage_env = ga._execute_tool(LOCAL_OWNER_ID, "stage_social_publication", {"draft_id_or_title": "latest"})  # noqa: SLF001
        assert stage_env["status"] == "UNAVAILABLE"
        assert "Connected Accounts" in stage_env["message"]

        app.state.knowledge_library.create_item(
            LOCAL_OWNER_ID,
            title="IMU Placement Study",
            kind="paper",
            content="Shank IMU gives 96% accuracy.",
            summary="Shank IMU gives 96% accuracy.",
            origin="manual",
        )
        fwd_env = ga._execute_tool(LOCAL_OWNER_ID, "forward_knowledge_to_task", {"knowledge_query": "IMU Placement", "priority": "high"})  # noqa: SLF001
        assert fwd_env["status"] in {"AWAITING_APPROVAL", "SUCCESS_VERIFIED"}
        if fwd_env["status"] == "AWAITING_APPROVAL":
            comm_env = ga._execute_tool(LOCAL_OWNER_ID, "resolve_pending_approval", {"request_id_or_latest": "latest", "decision": "approve"})  # noqa: SLF001
            assert comm_env["status"] == "SUCCESS_VERIFIED"
            assert comm_env["data"]["suggested_tab"] == "tasks" or comm_env["evidence"]["action_type"] == "task.create"
        tasks_list = app.state.workspace_tasks_service.list_tasks(LOCAL_OWNER_ID, query="IMU Placement")
        assert len(tasks_list) == 1


def test_ui_colored_tabs_markdown_and_sync_hooks_present() -> None:
    root = Path(__file__).resolve().parents[2]
    css = (root / "frontend" / "assets" / "css" / "personal.css").read_text(encoding="utf-8")
    html = (root / "frontend" / "index.html").read_text(encoding="utf-8")
    js = (root / "frontend" / "assets" / "js" / "personal.js").read_text(encoding="utf-8")
    app_js = (root / "frontend" / "assets" / "js" / "app.js").read_text(encoding="utf-8")

    sections = [
        "overview", "assistant", "social", "inbox", "research", "knowledge",
        "projects", "tasks", "calendar", "planner", "reminders", "notifications",
        "desktop", "voice", "accounts", "automation", "settings",
    ]
    for sec in sections:
        assert f'[data-section="{sec}"]' in css, f"Missing colored nav rule for {sec}"
        assert f'[data-active-section="{sec}"]' in css, f"Missing active section accent for {sec}"

    assert 'id="topbar-approvals-badge"' in html
    assert 'id="marda-copilot-pending-bar"' in html
    assert 'id="pi-planner-proposals"' in html
    assert "function renderMardaMarkdown(" in js
    assert "function isStopSpeakingPhrase(" in js
    assert "function sanitizeSpeechTextJs(" in js
    assert "window.mardaRefreshRelatedSections =" in app_js
