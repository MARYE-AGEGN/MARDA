from __future__ import annotations

import base64
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.application.chat import LOCAL_OWNER_ID
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.providers.gemini import GeminiProvider
from backend.services.personal.gemini_agent import GeminiAgentOrchestrator
from backend.services.personal.storage_manager import StorageManager


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path / "app-data",
    )


def _png_bytes(width: int = 32, height: int = 24, color: tuple[int, int, int] = (20, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


def test_truthful_tool_envelopes_reject_false_successes(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    provider = GeminiProvider("secret-key", sync_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"candidates": []})))
    app = create_app(
        settings,
        bootstrap_token="rel-test-bootstrap-token-0001",
        database=Database(settings),
        provider=provider,
    )

    with TestClient(app, base_url="http://127.0.0.1:8000"):
        ga: GeminiAgentOrchestrator = app.state.gemini_agent
        sm: StorageManager = app.state.storage_manager

        # 1. Failed app launch (missing window confirmation) must return VERIFICATION_FAILED, never success=True
        monkeypatch.setattr(
            app.state.windows_desktop,
            "open_application",
            lambda app_name, **_kw: {
                "ok": False,
                "app": app_name,
                "pid": 99999,
                "hwnd": None,
                "verified": False,
                "launch_state": "not_verified",
                "verification_method": "win32_window_and_pid_poll",
                "error": "No visible window verified.",
            },
        )
        res_app = ga._execute_tool(LOCAL_OWNER_ID, "launch_application", {"app_name": "chrome"})
        assert res_app["success"] is False
        assert res_app["verified"] is False
        assert res_app["status"] == "VERIFICATION_FAILED"

        # 2. Corrupt/unverified screenshot never reports verified=True
        monkeypatch.setattr(
            app.state.windows_desktop,
            "capture_screenshot",
            lambda *_a, **_kw: {
                "ok": False,
                "verified": False,
                "verification_method": "pil_file_decode_and_stat",
                "error": "Screenshot PNG verification failed.",
            },
        )
        res_shot = ga._execute_tool(LOCAL_OWNER_ID, "capture_screen", {})
        assert res_shot["success"] is False
        assert res_shot["status"] == "VERIFICATION_FAILED"

        # 3. Camera hardware actions never claim SUCCESS_VERIFIED prematurely without browser verification
        res_cam = ga._execute_tool(LOCAL_OWNER_ID, "control_camera", {"action": "open"})
        assert res_cam["status"] == "UNAVAILABLE"
        assert res_cam["verified"] is False

        # 4. Corrupt snapshot bytes rejected cleanly by PIL verification in VoiceMediaService
        with pytest.raises(ValueError, match="decoded"):
            app.state.voice_media.save_snapshot(b"\x89PNG\r\n\x1a\ncorrupt-body-not-png")

        # 5. Secret redaction in tool_execution_audit
        sm.record_tool_execution(
            LOCAL_OWNER_ID,
            execution_id="exec-redact-1",
            conversation_id="conv-1",
            user_request="Connect x-goog-api-key: secret",
            tool_name="launch_application",
            arguments={"app_name": "chrome", "api_key": "AIzaSecret123", "token": "tok-abc"},
            permission_decision="allowed",
            status="SUCCESS_VERIFIED",
            success=True,
            verified=True,
            verification_method="test",
            evidence={"ok": True},
        )
        audits = sm.list_tool_executions(LOCAL_OWNER_ID, limit=5)
        assert audits[0]["arguments"]["api_key"] == "[REDACTED]"
        assert audits[0]["arguments"]["token"] == "[REDACTED]"
        assert "AIzaSecret123" not in json.dumps(audits)


def test_part5_14_point_media_memory_conversation_and_restart_recovery(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    headers = {"Origin": "http://127.0.0.1:8000"}

    def _mock_gemini_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        text_joined = json.dumps(body.get("contents") or [])
        if "PREFER_LATEX_SHORT" in text_joined:
            return httpx.Response(
                200,
                json={
                    "candidates": [{"content": {"role": "model", "parts": [{"text": "Memory verified: PREFER_LATEX_SHORT."}]}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 60, "candidatesTokenCount": 12},
                },
            )
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": "Recorded your message cleanly."}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 10},
            },
        )

    def _build_app(tok: str):
        provider = GeminiProvider("secret-key", sync_transport=httpx.MockTransport(_mock_gemini_handler))
        app = create_app(
            settings,
            bootstrap_token=tok,
            database=Database(settings),
            provider=provider,
        )

        # Deterministic real-PNG screenshot stub (writes actual decodable PNGs into screenshots_dir)
        counter = {"n": 0}

        def fake_shot(window_target: str | None = None) -> dict[str, Any]:
            counter["n"] += 1
            p = app.state.windows_desktop.screenshots_dir() / f"shot-test-{counter['n']}.png"
            p.write_bytes(_png_bytes(40 + counter["n"], 30, (counter["n"] * 30, 80, 120)))
            return {
                "ok": True,
                "verified": True,
                "verification_method": "pil_file_decode_and_stat",
                "filename": p.name,
                "path": str(p),
                "url": f"/api/v1/personal/desktop/screenshots/{p.name}",
                "width": 40 + counter["n"],
                "height": 30,
                "size_bytes": p.stat().st_size,
                "method": "desktop_screen",
                "target_title": window_target or "Desktop",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }

        monkeypatch.setattr(app.state.windows_desktop, "capture_screenshot", fake_shot)
        return app

    app1 = _build_app("rel-persist-bootstrap-token-0001")
    with TestClient(app1, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/api/v1/session", json={"bootstrap_token": "rel-persist-bootstrap-token-0001"}, headers=headers).status_code == 200

        # 1 & 2. Capture two temporary screenshots; newest leads temporary gallery
        s1 = client.post("/api/v1/personal/desktop/screenshot", json={}, headers=headers).json()
        s2 = client.post("/api/v1/personal/desktop/screenshot", json={}, headers=headers).json()
        assert s1["verified"] is True and s2["verified"] is True
        temps = client.get("/api/v1/personal/media/items?category=temporary_capture").json()
        assert len(temps) == 2
        assert temps[0]["media_id"] == s2["media_id"]
        assert client.get(s2["url"]).status_code == 200

        # 3. Promote s1 explicitly into Saved Media
        saved_s1 = client.post(
            f"/api/v1/personal/media/items/{s1['media_id']}/save",
            json={"title": "Pinned Architecture Shot"},
            headers=headers,
        ).json()
        assert saved_s1["category"] == "saved_media"
        assert saved_s1["is_pinned"] is True
        assert saved_s1["expires_at"] is None

        # 4. Clear temporary captures -> saved screenshot remains
        cleared = client.post(
            "/api/v1/personal/media/temporary/clear",
            json={"expired_only": False, "categories": ["temporary_capture"]},
            headers=headers,
        ).json()
        assert cleared["removed_count"] >= 1
        assert len(client.get("/api/v1/personal/media/items?category=temporary_capture").json()) == 0
        saved_list = client.get("/api/v1/personal/media/items?category=saved_media").json()
        assert any(i["media_id"] == s1["media_id"] for i in saved_list)

        # 5 & 6. Camera capture temporary + save another permanently, close camera state
        b64_cam = "data:image/png;base64," + base64.b64encode(_png_bytes(64, 48, (10, 200, 90))).decode("ascii")
        cam_temp = client.post(
            "/api/v1/personal/media/camera/snapshot",
            json={"image_base64": b64_cam, "save_permanently": False, "title": "Temp Cam"},
            headers=headers,
        ).json()
        cam_saved = client.post(
            "/api/v1/personal/media/camera/snapshot",
            json={"image_base64": b64_cam, "save_permanently": True, "title": "Kept Cam Photo"},
            headers=headers,
        ).json()
        assert client.post("/api/v1/personal/media/camera/state", json={"active": False}, headers=headers).json()["camera_active"] is False

        # 11. Delete temporary camera image and verify disk file is gone and URL 404s
        temp_path = Path(cam_temp["path"])
        assert temp_path.is_file()
        del_res = client.delete(f"/api/v1/personal/media/items/{cam_temp['media_id']}", headers=headers)
        assert del_res.status_code == 200 and del_res.json()["file_removed"] is True
        assert not temp_path.exists()
        assert client.get(cam_temp["url"]).status_code == 404

        # 7, 8, 9. Conversation persistence + new conversation leaves prior accessible + rename
        client.post("/api/v1/personal/voice/command", json={"transcript": "First message in conv A", "conversation_id": "conv-a", "generate_audio": False}, headers=headers)
        client.post("/api/v1/personal/voice/command", json={"transcript": "Second message in conv A", "conversation_id": "conv-a", "generate_audio": False}, headers=headers)
        client.post("/api/v1/personal/voice/command", json={"transcript": "Opening conv B", "conversation_id": "conv-b", "generate_audio": False}, headers=headers)
        client.patch("/api/v1/personal/voice/conversations/conv-a", json={"title": "Research Alpha"}, headers=headers)
        convs = client.get("/api/v1/personal/voice/conversations").json()
        assert any(c["conversation_id"] == "conv-a" and c["title"] == "Research Alpha" and c["turn_count"] == 2 for c in convs)
        assert any(c["conversation_id"] == "conv-b" for c in convs)

        # 10. Save explicit Long-Term Memory
        mem = client.post(
            "/api/v1/personal/memory",
            json={"content": "Always format summaries using PREFER_LATEX_SHORT.", "topic": "formatting", "origin_type": "confirmed_user_fact"},
            headers=headers,
        ).json()
        assert mem["topic"] == "formatting"

        # Backdate one expired temporary screenshot row directly to test 14 (expired temp cleanup without touching saved)
        exp_path = app1.state.windows_desktop.screenshots_dir() / "expired-temp-shot.png"
        exp_path.write_bytes(_png_bytes(16, 16))
        exp_reg = app1.state.storage_manager.register_media(
            LOCAL_OWNER_ID,
            media_type="screenshot",
            category="temporary_capture",
            source="test",
            file_path=exp_path,
            title="Expired Temp Shot",
        )
        past_iso = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
        with app1.state.storage_manager._db.connect() as conn:
            conn.execute("UPDATE media_registry SET expires_at = ? WHERE media_id = ?", (past_iso, exp_reg["media_id"]))

        clean_exp = client.post(
            "/api/v1/personal/storage/cleanup",
            json={"category": "expired_temp", "confirm": False},
            headers=headers,
        ).json()
        assert clean_exp["removed_count"] >= 1
        assert not exp_path.exists()

    # 13 & 10. Simulated full application restart: DB integrity, saved media, conversations & memory recalled!
    app2 = _build_app("rel-persist-bootstrap-token-0002")
    with TestClient(app2, base_url="http://127.0.0.1:8000") as client2:
        assert client2.post("/api/v1/session", json={"bootstrap_token": "rel-persist-bootstrap-token-0002"}, headers=headers).status_code == 200

        # Saved screenshot & saved camera photo survived restart and content serves HTTP 200
        saved_after = client2.get("/api/v1/personal/media/items?category=saved_media").json()
        ids_after = {i["media_id"]: i for i in saved_after}
        assert s1["media_id"] in ids_after
        assert cam_saved["media_id"] in ids_after
        assert client2.get(ids_after[cam_saved["media_id"]]["url"]).status_code == 200

        # Conversation history survived restart
        turns_a = client2.get("/api/v1/personal/voice/conversations/conv-a").json()
        assert len(turns_a) == 2

        # Long-term memory injected automatically into a brand-new conversation conv-c
        cmd_c = client2.post(
            "/api/v1/personal/voice/command",
            json={"transcript": "How should you format my summaries?", "conversation_id": "conv-c", "generate_audio": False},
            headers=headers,
        ).json()
        assert "PREFER_LATEX_SHORT" in cmd_c["reply"]

        # 12. Delete conversation conv-a cleanly
        del_conv = client2.delete("/api/v1/personal/voice/conversations/conv-a", headers=headers).json()
        assert del_conv["cleared"] == 2
        assert client2.get("/api/v1/personal/voice/conversations/conv-a").json() == []

        # Storage summary reports non-zero honest breakdown
        st_sum = client2.get("/api/v1/personal/storage/summary").json()
        assert st_sum["saved_media"]["count"] >= 2
        assert st_sum["long_term_memory"]["count"] >= 1
        assert st_sum["database"]["bytes"] > 0
