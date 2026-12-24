from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.application.chat import LOCAL_OWNER_ID
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.providers.gemini import GeminiProvider
from backend.security.permissions import PermissionBroker
from backend.services.personal.desktop_bridge import (
    DesktopBridgeClient,
    DesktopBridgeServer,
    acquire_named_mutex,
    bridge_state_path,
    release_mutex,
)
from backend.services.personal.gemini_agent import GeminiAgentOrchestrator
from backend.services.personal.windows_desktop import (
    DESKTOP_CONTROLLER_DISCONNECTED_MSG,
    DesktopSessionUnavailableError,
    WindowsDesktopService,
)


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path / "app-data",
    )


def test_desktop_bridge_auth_allowlist_and_mutex(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    calls: list[tuple[str, Any]] = []

    class _StubDesktop:
        def list_running_applications(self) -> list[dict[str, Any]]:
            calls.append(("list_windows", None))
            return [{"hwnd": 4242, "title": "Google Chrome", "process": "chrome.exe", "is_marda": False}]

        def open_application(self, app_name: str, **_kw: Any) -> dict[str, Any]:
            calls.append(("open_application", app_name))
            if app_name == "bad_val":
                raise ValueError("invalid app")
            return {"ok": True, "verified": True, "app": app_name, "hwnd": 4242, "pid": 9001}

        def focus_window(self, query: str) -> dict[str, Any]:
            calls.append(("focus_window", query))
            if query == "missing":
                raise LookupError("window missing")
            return {"ok": True, "verified": True, "hwnd": 4242}

    bridge = DesktopBridgeServer(
        settings,
        port=0,
        token="test-bridge-secret-token",
        desktop_executor=_StubDesktop(),
        enforce_mutex=False,
    )
    bridge.start_background()
    try:
        assert bridge._httpd.server_address[0] == "127.0.0.1"
        base_url = f"http://127.0.0.1:{bridge.port}"

        # Unauthenticated or wrong-token requests must be rejected with HTTP 401
        r_no_auth = httpx.get(f"{base_url}/health", timeout=2.0)
        assert r_no_auth.status_code == 401

        r_bad_auth = httpx.post(
            f"{base_url}/execute",
            headers={"X-MARDA-Bridge-Token": "wrong-token"},
            json={"action": "list_windows", "params": {}},
            timeout=2.0,
        )
        assert r_bad_auth.status_code == 401

        # Authorized GET /health and /diagnostics return HTTP 200 with session info
        r_health = httpx.get(
            f"{base_url}/health",
            headers={"X-MARDA-Bridge-Token": "test-bridge-secret-token"},
            timeout=2.0,
        )
        assert r_health.status_code == 200
        assert r_health.json()["ok"] is True
        assert "pid" in r_health.json()
        assert "session_id" in r_health.json()

        r_diag = httpx.get(
            f"{base_url}/diagnostics",
            headers={"X-MARDA-Bridge-Token": "test-bridge-secret-token"},
            timeout=2.0,
        )
        assert r_diag.status_code == 200
        assert "thread_desktop" in r_diag.json()

        # Disallowed action rejected cleanly with HTTP 403
        r_forbid = httpx.post(
            f"{base_url}/execute",
            headers={"X-MARDA-Bridge-Token": "test-bridge-secret-token"},
            json={"action": "run_powershell", "params": {}},
            timeout=2.0,
        )
        assert r_forbid.status_code == 403

        # DesktopBridgeClient dispatches allowed actions and propagates errors cleanly
        client = DesktopBridgeClient(settings.data_dir)
        st = client.status()
        assert st["connected"] is True
        assert st["heartbeat_ok"] is True
        assert bool(st["heartbeat_at"])
        assert st["port"] == bridge.port

        wins = client.call("list_windows")
        assert wins[0]["hwnd"] == 4242

        opened = client.call("open_application", {"app_name": "chrome"})
        assert opened["verified"] is True

        with pytest.raises(ValueError, match="invalid app"):
            client.call("open_application", {"app_name": "bad_val"})

        with pytest.raises(LookupError, match="window missing"):
            client.call("focus_window", {"query": "missing"})

        assert ("list_windows", None) in calls
        assert ("open_application", "chrome") in calls
    finally:
        bridge.stop()

    # State file is removed cleanly by bridge.stop()
    assert not bridge_state_path(settings.data_dir).exists()

    # Dead-PID stale desktop_bridge.json is detected & cleaned immediately without waiting for HTTP timeout
    stale_path = bridge_state_path(settings.data_dir)
    stale_path.parent.mkdir(parents=True, exist_ok=True)
    stale_path.write_text(
        json.dumps({"port": 8765, "token": "stale-token", "pid": 99999999, "session_id": 1, "thread_desktop": "Default"}),
        encoding="utf-8",
    )
    stale_st = DesktopBridgeClient(settings.data_dir).status()
    assert stale_st["connected"] is False
    assert stale_st["heartbeat_ok"] is False
    assert not stale_path.exists()

    # Single-instance named kernel mutex blocks duplicate lock until released
    mutex_name = "Local\\MARDA_Test_DesktopBridge_Mutex_01"
    h1 = acquire_named_mutex(mutex_name)
    assert h1 is not None
    h2 = acquire_named_mutex(mutex_name)
    assert h2 is None
    release_mutex(h1)
    h3 = acquire_named_mutex(mutex_name)
    assert h3 is not None
    release_mutex(h3)


def test_isolated_desktop_blocks_fake_success_across_service_routes_and_gemini(tmp_path: Path, monkeypatch) -> None:
    isolated_sess = {
        "pid": 2222,
        "session_id": 1,
        "active_console_session_id": 1,
        "thread_desktop": "exebox-ISOLATEDTEST",
        "active_input_desktop": "Default",
        "input_desktop_accessible": True,
        "on_active_interactive_desktop": False,
    }
    monkeypatch.setattr("backend.services.personal.windows_desktop.inspect_current_process_session", lambda: dict(isolated_sess))
    monkeypatch.setattr("backend.services.personal.desktop_bridge.inspect_current_process_session", lambda: dict(isolated_sess))
    monkeypatch.setattr("backend.services.personal.windows_desktop.inspect_key_processes", lambda: {"chrome": [{"pid": 1536, "session_id": 1}]})

    call_idx = {"n": 0}

    def gemini_handler(req: httpx.Request) -> httpx.Response:
        call_idx["n"] += 1
        if call_idx["n"] == 1:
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
                                            "id": "call-chrome-1",
                                            "name": "launch_application",
                                            "args": {"app_name": "chrome"},
                                        }
                                    }
                                ],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 14},
                },
            )
        body = json.loads(req.content.decode("utf-8"))
        fn_resp = body["contents"][-1]["parts"][0]["functionResponse"]["response"]["result"]
        assert fn_resp["status"] == "VERIFICATION_FAILED"
        assert fn_resp["success"] is False
        assert fn_resp["verified"] is False
        assert fn_resp["message"] == DESKTOP_CONTROLLER_DISCONNECTED_MSG
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"text": DESKTOP_CONTROLLER_DISCONNECTED_MSG}],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 60, "candidatesTokenCount": 18},
            },
        )

    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        bootstrap_token="bridge-iso-bootstrap-token-00001",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(gemini_handler)),
    )
    # Force interactive enforcement explicitly as in production (outside PYTEST_CURRENT_TEST)
    wd = WindowsDesktopService(
        settings,
        app.state.permission_broker,
        enforce_interactive_session=True,
        use_bridge=True,
    )
    app.state.windows_desktop = wd
    app.state.gemini_agent._win = wd  # noqa: SLF001

    diag = wd.session_diagnostics()
    assert diag["controller_connected"] is False
    assert diag["effective_mode"] == "isolated_disconnected"
    assert diag["message"] == DESKTOP_CONTROLLER_DISCONNECTED_MSG

    with pytest.raises(DesktopSessionUnavailableError, match="not connected to your active desktop session"):
        wd.open_application("chrome")
    with pytest.raises(DesktopSessionUnavailableError, match="not connected to your active desktop session"):
        wd.focus_window("chrome")
    with pytest.raises(DesktopSessionUnavailableError, match="not connected to your active desktop session"):
        wd.list_running_applications()

    headers = {"Origin": "http://127.0.0.1:8000"}
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/api/v1/session", json={"bootstrap_token": "bridge-iso-bootstrap-token-00001"}, headers=headers).status_code == 200
        r_sess = client.get("/api/v1/personal/desktop/session", headers=headers)
        assert r_sess.status_code == 200
        assert r_sess.json()["controller_connected"] is False
        assert r_sess.json()["backend"]["thread_desktop"] == "exebox-ISOLATEDTEST"

        r_wins = client.get("/api/v1/personal/desktop/windows", headers=headers)
        assert r_wins.status_code == 503
        assert DESKTOP_CONTROLLER_DISCONNECTED_MSG in r_wins.json()["detail"]

        r_act = client.post("/api/v1/personal/desktop/action", headers=headers, json={"action": "open_app", "target": "chrome"})
        assert r_act.status_code == 503
        assert DESKTOP_CONTROLLER_DISCONNECTED_MSG in r_act.json()["detail"]

    turn = app.state.gemini_agent.run(LOCAL_OWNER_ID, "Open Chrome")
    assert turn["reply"] == DESKTOP_CONTROLLER_DISCONNECTED_MSG
    assert turn["verified"] is False
    assert turn["data"]["execution_statuses"] == ["VERIFICATION_FAILED"]
    assert turn["data"]["tool_results"][0]["status"] == "VERIFICATION_FAILED"
    assert turn["data"]["tool_results"][0]["verified"] is False


def test_isolated_backend_routes_to_active_desktop_bridge(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings)
    db.initialize()
    broker = PermissionBroker(db)

    # Backend runs in isolated desktop; bridge process reports Default interactive desktop
    monkeypatch.setattr(
        "backend.services.personal.windows_desktop.inspect_current_process_session",
        lambda: {
            "pid": 3333,
            "session_id": 1,
            "active_console_session_id": 1,
            "thread_desktop": "exebox-BACKEND",
            "active_input_desktop": "Default",
            "input_desktop_accessible": True,
            "on_active_interactive_desktop": False,
        },
    )
    monkeypatch.setattr(
        "backend.services.personal.desktop_bridge.inspect_current_process_session",
        lambda: {
            "pid": 4444,
            "session_id": 1,
            "active_console_session_id": 1,
            "thread_desktop": "Default",
            "active_input_desktop": "Default",
            "input_desktop_accessible": True,
            "on_active_interactive_desktop": True,
        },
    )

    class _InteractiveStub:
        def list_running_applications(self) -> list[dict[str, Any]]:
            return [{"hwnd": 9101, "title": "Google Chrome", "process": "chrome.exe", "is_marda": False}]

        def open_application(self, app_name: str, **_kw: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "verified": True,
                "app": app_name,
                "hwnd": 9101,
                "pid": 5555,
                "foreground": True,
                "launch_mode": "native_desktop",
            }

    bridge = DesktopBridgeServer(
        settings,
        port=0,
        token="interactive-bridge-token-001",
        desktop_executor=_InteractiveStub(),
        enforce_mutex=False,
    )
    bridge.start_background()
    try:
        wd = WindowsDesktopService(
            settings,
            broker,
            enforce_interactive_session=True,
            use_bridge=True,
        )
        diag = wd.session_diagnostics()
        assert diag["controller_connected"] is True
        assert diag["effective_mode"] == "interactive_bridge"
        assert diag["bridge"]["connected"] is True
        assert diag["bridge"]["bridge_desktop"] == "Default"

        wins = wd.list_running_applications()
        assert len(wins) == 1
        assert wins[0]["hwnd"] == 9101

        res = wd.open_application("chrome")
        assert res["verified"] is True
        assert res["hwnd"] == 9101
    finally:
        bridge.stop()


def test_open_application_returns_six_stage_activation_lifecycle_for_telegram_and_whatsapp(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        bootstrap_token="six-stage-bootstrap-token-0001",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))),
    )
    wd = app.state.windows_desktop

    installed_mock = [
        {
            "canonical": "whatsapp",
            "name": "WhatsApp",
            "kind": "uwp",
            "executable": "",
            "app_id": "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App",
            "source": "start_apps",
        },
        {
            "canonical": "telegram",
            "name": "Telegram Desktop",
            "kind": "exe",
            "executable": r"C:\Users\Owner\AppData\Roaming\Telegram Desktop\Telegram.exe",
            "app_id": "",
            "source": "disk_path",
        },
    ]
    monkeypatch.setattr(wd, "discover_installed_applications", lambda refresh=False: list(installed_mock))
    monkeypatch.setattr(wd, "_try_focus_hwnd", lambda hwnd: True)

    # Pretend Telegram already had a running PID before launch_requested -> existing_instance_activated=True
    monkeypatch.setattr(
        "backend.services.personal.windows_desktop.running_pids_for_process_names",
        lambda names: [8102] if any("telegram" in n.lower() for n in names) else [],
    )

    state: dict[str, Any] = {"windows": []}
    monkeypatch.setattr(wd, "list_running_applications", lambda: list(state["windows"]))

    def fake_popen(args: list[str], **_kw: Any):
        cmd_str = " ".join(args)
        if "5319275A.WhatsAppDesktop" in cmd_str:
            state["windows"].append(
                {
                    "hwnd": 7301,
                    "pid": 8301,
                    "process": "WhatsApp.Root.exe",
                    "executable": r"C:\Program Files\WindowsApps\WhatsApp\WhatsApp.Root.exe",
                    "window_class": "WinUIDesktopWin32WindowClass",
                    "title": "WhatsApp",
                    "is_marda": False,
                    "minimized": False,
                    "maximized": False,
                    "foreground": True,
                    "rect": [0, 0, 1000, 700],
                }
            )
            return types.SimpleNamespace(pid=8301)
        if "Telegram.exe" in cmd_str:
            state["windows"].append(
                {
                    "hwnd": 7302,
                    "pid": 8102,
                    "process": "Telegram.exe",
                    "executable": r"C:\Users\Owner\AppData\Roaming\Telegram Desktop\Telegram.exe",
                    "window_class": "Qt51515QWindowIcon",
                    "title": "Telegram",
                    "is_marda": False,
                    "minimized": False,
                    "maximized": False,
                    "foreground": True,
                    "rect": [0, 0, 950, 700],
                }
            )
            return types.SimpleNamespace(pid=9998)
        return types.SimpleNamespace(pid=9999)

    monkeypatch.setattr("backend.services.personal.windows_desktop.subprocess.Popen", fake_popen)

    res_wa = wd.open_application("whatsapp")
    assert res_wa["verified"] is True
    assert res_wa["activation_stages"] == {
        "app_installed": True,
        "process_running": True,
        "launch_requested": True,
        "existing_instance_activated": False,
        "visible_window_identified": True,
        "window_focused": True,
    }

    res_tg = wd.open_application("telegram")
    assert res_tg["verified"] is True
    assert res_tg["activation_stages"] == {
        "app_installed": True,
        "process_running": True,
        "launch_requested": True,
        "existing_instance_activated": True,
        "visible_window_identified": True,
        "window_focused": True,
    }
