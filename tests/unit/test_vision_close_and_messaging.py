from __future__ import annotations

import base64
import io
import json
import types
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
from backend.security.permissions import PermissionBroker
from backend.services.personal.desktop_bridge import DesktopBridgeServer


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path / "app-data",
    )


def _sample_jpeg_b64() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color=(30, 120, 200)).save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_fast_inline_camera_vision_and_analyze_endpoint(tmp_path: Path) -> None:
    seen_bodies: list[dict[str, Any]] = []

    def vision_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": "You are raising 3 fingers on your right hand."}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 12},
            },
        )

    settings = _make_settings(tmp_path)
    headers = {"Origin": "http://127.0.0.1:8000"}
    app = create_app(
        settings,
        bootstrap_token="vision-test-bootstrap-token-000001",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(vision_handler)),
    )

    jpeg_b64 = _sample_jpeg_b64()
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/api/v1/session", json={"bootstrap_token": "vision-test-bootstrap-token-000001"}, headers=headers).status_code == 200

        # 1. Single-shot inline frame via /voice/command -> omits tool schemas, writes 0 snapshot files
        r_voice = client.post(
            "/api/v1/personal/voice/command",
            headers=headers,
            json={
                "transcript": "How many fingers am I raising?",
                "speak_reply": False,
                "generate_audio": False,
                "camera_frame_base64": jpeg_b64,
                "camera_mime_type": "image/jpeg",
            },
        )
        assert r_voice.status_code == 200
        v_body = r_voice.json()
        assert v_body["verified"] is True
        assert "3 fingers" in v_body["reply"]
        assert v_body["data"]["saved_to_disk"] is False
        assert v_body["data"]["vision_verified"] is True
        assert list((settings.data_dir / "snapshots").glob("*")) == []
        # Fast path omits heavy tool declarations
        assert "tools" not in seen_bodies[-1]
        assert seen_bodies[-1]["contents"][-1]["parts"][1]["inlineData"]["mimeType"] == "image/jpeg"

        # 2. Direct /media/camera/analyze endpoint
        r_analyze = client.post(
            "/api/v1/personal/media/camera/analyze",
            headers=headers,
            json={
                "image_base64": f"data:image/jpeg;base64,{jpeg_b64}",
                "prompt": "What do you see right now?",
                "generate_audio": False,
            },
        )
        assert r_analyze.status_code == 200
        a_body = r_analyze.json()
        assert a_body["verified"] is True
        assert a_body["intent"] == "camera.vision"
        assert a_body["data"]["saved_to_disk"] is False

        # Usage ledger recorded vision usage
        usage = app.state.ai_usage_ledger.query(LOCAL_OWNER_ID, feature="voice_camera_vision")
        assert usage["summary"]["total_requests"] >= 2

        # Rejects invalid/non-image base64 with HTTP 422
        r_bad = client.post(
            "/api/v1/personal/media/camera/analyze",
            headers=headers,
            json={"image_base64": base64.b64encode(b"not-an-image-bytes-1234567890").decode("ascii"), "prompt": "hi", "generate_audio": False},
        )
        assert r_bad.status_code == 422

        # Fallback inspect_camera_view without active browser WS reports UNAVAILABLE truthfully (no fake ui_action)
        ga = app.state.gemini_agent
        env_cam = ga._execute_tool(LOCAL_OWNER_ID, "inspect_camera_view", {"question": "Count fingers"})  # noqa: SLF001
        assert env_cam["status"] == "UNAVAILABLE"
        assert env_cam["verified"] is False
        assert "ui_action" not in (env_cam.get("data") or {})


def test_close_application_close_all_and_messaging_workflow(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    headers = {"Origin": "http://127.0.0.1:8000"}
    app = create_app(
        settings,
        bootstrap_token="close-msg-bootstrap-token-000001",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))),
    )

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/api/v1/session", json={"bootstrap_token": "close-msg-bootstrap-token-000001"}, headers=headers).status_code == 200
        wd = app.state.windows_desktop
        ga = app.state.gemini_agent

        win_state: list[dict[str, Any]] = [
            {"hwnd": 100, "pid": 9001, "process": "chrome.exe", "window_class": "Chrome_WidgetWin_1", "title": "MARDA - Google Chrome", "is_marda": True},
            {"hwnd": 101, "pid": 9002, "process": "explorer.exe", "window_class": "Progman", "title": "Program Manager", "is_marda": False},
            {"hwnd": 201, "pid": 5001, "process": "Notepad.exe", "window_class": "Notepad", "title": "Untitled - Notepad", "is_marda": False},
            {"hwnd": 202, "pid": 5002, "process": "Telegram.exe", "window_class": "Qt51515QWindowIcon", "title": "Telegram", "is_marda": False},
            {"hwnd": 203, "pid": 5003, "process": "WhatsApp.Root.exe", "window_class": "WinUIDesktopWin32WindowClass", "title": "WhatsApp", "is_marda": False},
        ]
        monkeypatch.setattr(wd, "list_running_applications", lambda: list(win_state))

        posted_close: list[int] = []
        fake_win32gui = types.SimpleNamespace(
            PostMessage=lambda hwnd, msg, w, l: (
                posted_close.append(hwnd),
                win_state[:] and win_state.__setitem__(slice(None), [row for row in win_state if row["hwnd"] != hwnd]),
            )
        )
        fake_win32con = types.SimpleNamespace(WM_CLOSE=16)
        monkeypatch.setattr("backend.services.personal.windows_desktop._win32_modules", lambda: (fake_win32gui, fake_win32con, None, None))

        # 1. Close single app (Notepad) cleanly via Gemini close_application tool
        env_close_one = ga._execute_tool(LOCAL_OWNER_ID, "close_application", {"app_name": "notepad"})  # noqa: SLF001
        assert env_close_one["status"] == "SUCCESS_VERIFIED"
        assert env_close_one["verified"] is True
        assert 201 in posted_close
        assert all(w["hwnd"] != 201 for w in win_state)

        # 2. Close all remaining external apps via API desktop/action close_all -> spares MARDA & Progman
        r_close_all = client.post("/api/v1/personal/desktop/action", headers=headers, json={"action": "close_all", "target": "all"})
        assert r_close_all.status_code == 200
        ca = r_close_all.json()
        assert ca["verified"] is True
        assert ca["closed_windows"] == 2
        remaining_hwnds = {w["hwnd"] for w in win_state}
        assert remaining_hwnds == {100, 101}

        # 3. Unified search & message tool across Gmail, Telegram, WhatsApp
        monkeypatch.setattr(wd, "chrome_open_url", lambda url, new_tab=True: {"ok": True, "verified": True, "url": url, "hwnd": 3001, "pid": 3002})
        monkeypatch.setattr(wd, "_try_focus_hwnd", lambda hwnd: True)
        monkeypatch.setattr("backend.services.personal.windows_desktop.WindowsDesktopService._send_hotkey", staticmethod(lambda *vks: None))
        monkeypatch.setattr("backend.services.personal.windows_desktop.WindowsDesktopService._send_vk", staticmethod(lambda vk: None))
        monkeypatch.setattr(wd, "_send_unicode_text", lambda txt: len(txt))

        env_gmail_msg = ga._execute_tool(  # noqa: SLF001
            LOCAL_OWNER_ID,
            "search_and_message_app",
            {"platform": "gmail", "contact": "alex@example.com", "subject": "Update", "message": "Sending the report now", "send": True},
        )
        assert env_gmail_msg["status"] == "SUCCESS_VERIFIED"
        assert env_gmail_msg["data"]["sent"] is True
        assert "view=cm" in env_gmail_msg["data"]["url"]
        assert "alex%40example.com" in env_gmail_msg["data"]["url"]

        # Simulate open WhatsApp & Telegram windows when messaging
        win_state.append({"hwnd": 401, "pid": 6001, "process": "WhatsApp.Root.exe", "window_class": "WinUIDesktopWin32WindowClass", "title": "WhatsApp", "is_marda": False})
        win_state.append({"hwnd": 402, "pid": 6002, "process": "Telegram.exe", "window_class": "Qt51515QWindowIcon", "title": "Telegram", "is_marda": False})
        monkeypatch.setattr(wd, "open_application", lambda app_name, **_kw: {"ok": True, "verified": True, "hwnd": 401 if app_name == "whatsapp" else 402, "pid": 6001, "title": app_name.title()})

        env_wa = ga._execute_tool(  # noqa: SLF001
            LOCAL_OWNER_ID,
            "search_and_message_app",
            {"platform": "whatsapp", "contact": "Mom", "message": "On my way home", "send": True},
        )
        assert env_wa["status"] == "SUCCESS_VERIFIED"
        assert env_wa["data"]["stages"] == {
            "app_opened": True,
            "searched_contact": True,
            "chat_opened": True,
            "message_typed": True,
            "message_sent": True,
        }

        env_tg = ga._execute_tool(  # noqa: SLF001
            LOCAL_OWNER_ID,
            "search_and_message_app",
            {"platform": "telegram", "contact": "John", "message": "Check this", "send": False},
        )
        assert env_tg["status"] == "SUCCESS_VERIFIED"
        assert env_tg["data"]["stages"]["message_typed"] is True
        assert env_tg["data"]["sent"] is False
