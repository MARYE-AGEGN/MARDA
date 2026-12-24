from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from backend.application.chat import LOCAL_OWNER_ID
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.providers.gemini import DEFAULT_GEMINI_MODEL, GeminiProvider
from backend.services.personal.ai_usage import AIUsageLedger
from backend.services.personal.gemini_agent import GeminiAgentOrchestrator


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path / "app-data",
    )


def _gemini_fc_response(
    calls: list[dict[str, Any]],
    *,
    prompt_tokens: int = 40,
    output_tokens: int = 15,
    signature: str = "sig-test-xyz",
) -> dict[str, Any]:
    parts = [
        {
            "functionCall": {
                "id": f"call_{idx}",
                "name": c["name"],
                "args": c.get("args") or {},
            },
            "thoughtSignature": signature,
        }
        for idx, c in enumerate(calls, 1)
    ]
    return {
        "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
        "usageMetadata": {
            "promptTokenCount": prompt_tokens,
            "candidatesTokenCount": output_tokens,
            "totalTokenCount": prompt_tokens + output_tokens,
        },
    }


def _gemini_text_response(text: str, *, prompt_tokens: int = 75, output_tokens: int = 18) -> dict[str, Any]:
    return {
        "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}],
        "usageMetadata": {
            "promptTokenCount": prompt_tokens,
            "candidatesTokenCount": output_tokens,
            "totalTokenCount": prompt_tokens + output_tokens,
        },
    }


def test_gemini_aq_key_falls_back_to_ai_studio_and_new_model() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        url = str(request.url)
        if "aiplatform.googleapis.com" in url:
            return httpx.Response(403, json={"error": {"message": "Vertex disabled"}})
        if "gemini-2.5-flash" in url:
            return httpx.Response(404, json={"error": {"message": "Model retired"}})
        return httpx.Response(200, json=_gemini_text_response("OK"))

    provider = GeminiProvider(
        "AQ.test-ai-studio",
        model="gemini-2.5-flash",
        sync_transport=httpx.MockTransport(handler),
    )
    res = provider.generate_with_tools(
        [{"role": "user", "parts": [{"text": "Say OK"}]}],
        tools=[],
    )
    assert res["text"] == "OK"
    assert res["model"] == DEFAULT_GEMINI_MODEL
    assert any("aiplatform.googleapis.com" in u for u in seen)
    assert any("generativelanguage.googleapis.com" in u and DEFAULT_GEMINI_MODEL in u for u in seen)


def test_gemini_agent_multi_tool_chain_thought_signature_and_memory(tmp_path) -> None:
    seen_payloads: list[dict[str, Any]] = []
    call_step = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_step
        body = json.loads(request.content)
        seen_payloads.append(body)
        call_step += 1
        if call_step == 1:
            return httpx.Response(
                200,
                json=_gemini_fc_response(
                    [
                        {"name": "create_task", "args": {"title": "Review Q3 report", "priority": "high"}},
                        {"name": "save_to_knowledge", "args": {"title": "Q3 Notes", "content": "Key findings saved."}},
                    ],
                    signature="sig-round-1",
                ),
            )
        if call_step == 2:
            # Verify raw thoughtSignature and id round-tripped intact
            model_turn = body["contents"][-2]
            fr_turn = body["contents"][-1]
            assert model_turn["role"] == "model"
            assert model_turn["parts"][0]["thoughtSignature"] == "sig-round-1"
            assert fr_turn["parts"][0]["functionResponse"]["id"] == "call_1"
            return httpx.Response(200, json=_gemini_text_response("I created the high-priority task and saved your note."))
        # Turn 2 in same conversation_id should see prior turn context
        assert len(body["contents"]) >= 3
        return httpx.Response(
            200,
            json=_gemini_text_response("That task was 'Review Q3 report'."),
        )

    settings = _make_settings(tmp_path)
    db = Database(settings)
    provider = GeminiProvider("secret-key", sync_transport=httpx.MockTransport(handler))
    app = create_app(
        settings,
        bootstrap_token="gemini-test-bootstrap-token-0001",
        database=db,
        provider=provider,
    )

    with TestClient(app, base_url="http://127.0.0.1:8000"):
        ga: GeminiAgentOrchestrator = app.state.gemini_agent
        assert ga is not None

        r1 = app.state.personal_agent.handle_voice_command(
            LOCAL_OWNER_ID,
            "Create a high priority task to review the Q3 report and save Q3 notes",
            conversation_id="conv-alpha",
            generate_audio=False,
        )
        assert r1["verified"] is True
        assert "Review Q3 report" in str(r1)
        assert len(r1["data"]["tool_calls"]) == 2
        assert r1["data"]["orchestrator"] == "gemini"

        # Follow-up turn in same conversation preserves memory
        r2 = app.state.personal_agent.handle_command(
            LOCAL_OWNER_ID,
            "What task did I ask you to create?",
            conversation_id="conv-alpha",
        )
        assert "Review Q3 report" in r2["reply"]
        turns = ga.list_conversation_turns(LOCAL_OWNER_ID, "conv-alpha")
        assert len(turns) == 2

        # Ledger recorded usage
        ledger: AIUsageLedger = app.state.ai_usage_ledger
        summary = ledger.summary(LOCAL_OWNER_ID)
        assert summary["total_requests"] >= 2
        assert summary["input_tokens"] > 0


def test_gemini_agent_permission_gating_and_no_silent_rule_fallback(tmp_path) -> None:
    def handler_close(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if any(
            p.get("functionResponse")
            for c in body.get("contents", [])
            for p in c.get("parts", [])
        ):
            return httpx.Response(200, json=_gemini_text_response("Approval request submitted to PermissionBroker."))
        return httpx.Response(
            200,
            json=_gemini_fc_response([{"name": "request_close_application", "args": {"app_name": "notepad"}}]),
        )

    settings = _make_settings(tmp_path)
    provider = GeminiProvider("secret-key", sync_transport=httpx.MockTransport(handler_close))
    app = create_app(
        settings,
        bootstrap_token="gemini-test-bootstrap-token-0002",
        database=Database(settings),
        provider=provider,
    )

    with TestClient(app, base_url="http://127.0.0.1:8000"):
        res = app.state.personal_agent.handle_command(
            LOCAL_OWNER_ID,
            "Please close Notepad right now",
            conversation_id="conv-sec",
        )
        assert res["data"]["approval_required"] is True
        assert len(res["proposals"]) == 1
        assert res["proposals"][0]["action_type"] == "desktop.app.close"

    # Now verify Gemini failure NEVER falls back silently to hardcoded regex rules ("open chrome")
    bad_provider = GeminiProvider(
        "bad-key",
        sync_transport=httpx.MockTransport(lambda req: httpx.Response(403, json={"error": {"message": "Forbidden"}})),
    )
    settings_bad = _make_settings(tmp_path / "bad")
    app_bad = create_app(
        settings_bad,
        bootstrap_token="gemini-test-bootstrap-token-0003",
        database=Database(settings_bad),
        provider=bad_provider,
    )
    with TestClient(app_bad, base_url="http://127.0.0.1:8000"):
        failed = app_bad.state.personal_agent.handle_voice_command(
            LOCAL_OWNER_ID,
            "Open Chrome",
            generate_audio=False,
        )
        assert failed["verified"] is False
        assert failed["intent"] == "gemini_error"
        assert "Gemini" in failed["reply"]


def test_gemini_status_and_conversation_endpoints(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"models": [{"name": "models/gemini-3.5-flash-lite", "supportedGenerationMethods": ["generateContent"]}]})
        return httpx.Response(200, json=_gemini_text_response("OK"))

    settings = _make_settings(tmp_path)
    provider = GeminiProvider("secret-key", sync_transport=httpx.MockTransport(handler))
    app = create_app(
        settings,
        bootstrap_token="gemini-test-bootstrap-token-0004",
        database=Database(settings),
        provider=provider,
    )
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        boot = client.post(
            "/api/v1/session",
            json={"bootstrap_token": "gemini-test-bootstrap-token-0004"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert boot.status_code == 200

        st = client.get("/api/v1/personal/ai/gemini-status?live=true")
        assert st.status_code == 200
        body = st.json()
        assert body["connected"] is True
        assert body["tools_registered"] >= 25
        assert "secret-key" not in json.dumps(body)

        cmd = client.post(
            "/api/v1/personal/voice/command",
            json={"transcript": "Hello there", "conversation_id": "conv-ui-1", "generate_audio": False},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert cmd.status_code == 200
        assert cmd.json()["data"]["conversation_id"] == "conv-ui-1"

        turns = client.get("/api/v1/personal/voice/conversations/conv-ui-1")
        assert turns.status_code == 200
        assert len(turns.json()) == 1

        cleared = client.delete(
            "/api/v1/personal/voice/conversations/conv-ui-1",
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert cleared.status_code == 200
        assert cleared.json()["cleared"] == 1

        ga: GeminiAgentOrchestrator = app.state.gemini_agent
        cam_open = ga._execute_tool(LOCAL_OWNER_ID, "control_camera", {"action": "open"})
        assert cam_open["status"] == "UNAVAILABLE" and cam_open["verified"] is False
        cam_snap = ga._execute_tool(LOCAL_OWNER_ID, "control_camera", {"action": "snapshot"})
        assert cam_snap["status"] == "UNAVAILABLE" and cam_snap["verified"] is False
        cam_close = ga._execute_tool(LOCAL_OWNER_ID, "control_camera", {"action": "close"})
        assert cam_close["status"] == "UNAVAILABLE" and cam_close["verified"] is False
