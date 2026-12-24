from __future__ import annotations

import types
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from backend.application.chat import LOCAL_OWNER_ID
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.providers.gemini import GeminiProvider
from backend.services.personal.gemini_agent import GeminiAgentOrchestrator


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path / "app-data",
    )


def test_self_window_exclusion_and_marda_targeting(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        bootstrap_token="ext-win-bootstrap-token-00000001",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))),
    )
    wd = app.state.windows_desktop

    marda_chrome = {
        "hwnd": 1001,
        "pid": 4001,
        "process": "chrome.exe",
        "executable": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        "window_class": "Chrome_WidgetWin_1",
        "title": "MARDA — Personal Workspace - Google Chrome",
        "is_marda": True,
        "minimized": False,
        "maximized": False,
        "foreground": True,
        "rect": [0, 0, 1280, 800],
    }
    program_manager = {
        "hwnd": 1002,
        "pid": 4002,
        "process": "explorer.exe",
        "executable": r"C:\Windows\explorer.exe",
        "window_class": "Progman",
        "title": "Program Manager",
        "is_marda": False,
        "minimized": False,
        "maximized": False,
        "foreground": False,
        "rect": [0, 0, 1920, 1080],
    }

    monkeypatch.setattr(wd, "list_running_applications", lambda: [marda_chrome, program_manager])

    # Asking for Chrome or File Explorer must NOT fall back to MARDA or Program Manager
    assert wd.find_window("chrome") is None
    assert wd.find_window("explorer") is None
    assert wd.find_window("file explorer") is None

    # Explicit targeting of MARDA MUST find MARDA's own window
    assert wd.find_window("marda")["hwnd"] == 1001

    # Closing "chrome" must NEVER post WM_CLOSE to MARDA's own window
    closed_hwnds: list[int] = []
    fake_win32gui = types.SimpleNamespace(PostMessage=lambda hwnd, msg, w, l: closed_hwnds.append(hwnd))
    fake_win32con = types.SimpleNamespace(WM_CLOSE=16)
    monkeypatch.setattr("backend.services.personal.windows_desktop._win32_modules", lambda: (fake_win32gui, fake_win32con, None, None))
    close_res = wd._exec_close_application(LOCAL_OWNER_ID, {"target": "chrome"})
    assert close_res["closed_windows"] == 0
    assert closed_hwnds == []


def test_open_application_chrome_explorer_and_reuse(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        bootstrap_token="ext-win-bootstrap-token-00000002",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))),
    )
    wd = app.state.windows_desktop

    monkeypatch.setattr(wd, "_resolve_app_executable", lambda app_key: (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        if "chrome" in app_key.lower()
        else r"C:\Windows\explorer.exe"
    ))
    monkeypatch.setattr(wd, "_try_focus_hwnd", lambda hwnd: True)

    state: dict[str, Any] = {
        "windows": [
            {
                "hwnd": 100,
                "pid": 500,
                "process": "chrome.exe",
                "executable": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                "window_class": "Chrome_WidgetWin_1",
                "title": "MARDA — Personal Workspace - Google Chrome",
                "is_marda": True,
                "minimized": False,
                "maximized": False,
                "foreground": True,
                "rect": [0, 0, 1280, 800],
            },
            {
                "hwnd": 101,
                "pid": 501,
                "process": "explorer.exe",
                "executable": r"C:\Windows\explorer.exe",
                "window_class": "Progman",
                "title": "Program Manager",
                "is_marda": False,
                "minimized": False,
                "maximized": False,
                "foreground": False,
                "rect": [0, 0, 1920, 1080],
            },
        ],
        "cdp_connected": False,
        "spawns": [],
    }

    monkeypatch.setattr(wd, "list_running_applications", lambda: list(state["windows"]))
    monkeypatch.setattr(
        wd,
        "_chrome_raw_tabs",
        lambda debug_port=9222: {"connected": state["cdp_connected"], "tabs": [{"id": "t1", "title": "New Tab", "url": "chrome://newtab"}] if state["cdp_connected"] else [], "error": ""},
    )

    def fake_popen(args: list[str], **_kw):
        state["spawns"].append(args)
        exe_low = args[0].lower()
        if "chrome.exe" in exe_low:
            state["cdp_connected"] = True
            state["windows"].append(
                {
                    "hwnd": 2001,
                    "pid": 8801,
                    "process": "chrome.exe",
                    "executable": args[0],
                    "window_class": "Chrome_WidgetWin_1",
                    "title": "New Tab - Google Chrome",
                    "is_marda": False,
                    "minimized": False,
                    "maximized": False,
                    "foreground": True,
                    "rect": [0, 0, 1200, 800],
                }
            )
            return types.SimpleNamespace(pid=8801)
        state["windows"].append(
            {
                "hwnd": 3001,
                "pid": 8802,
                "process": "explorer.exe",
                "executable": args[0],
                "window_class": "CabinetWClass",
                "title": "Home - File Explorer",
                "is_marda": False,
                "minimized": False,
                "maximized": False,
                "foreground": True,
                "rect": [0, 0, 1000, 700],
            }
        )
        return types.SimpleNamespace(pid=8802)

    monkeypatch.setattr("backend.services.personal.windows_desktop.subprocess.Popen", fake_popen)

    res_chrome = wd.open_application("chrome")
    assert res_chrome["ok"] is True
    assert res_chrome["verified"] is True
    assert res_chrome["hwnd"] == 2001
    assert res_chrome["pid"] == 8801
    assert res_chrome["is_external"] is True
    assert res_chrome["cdp_connected"] is True
    assert res_chrome["launch_state"] == "newly_launched"
    assert res_chrome["profile_mode"] == "dedicated_marda_profile"
    assert res_chrome["executable"].endswith("chrome.exe")

    # Second call reuses existing CDP external Chrome window without duplicate spawn
    res_chrome_2 = wd.open_application("chrome")
    assert res_chrome_2["launch_state"] == "already_running_focused"
    assert res_chrome_2["hwnd"] == 2001
    assert len(state["spawns"]) == 1

    # File Explorer ignores Program Manager shell window and opens real CabinetWClass
    res_exp = wd.open_application("explorer")
    assert res_exp["verified"] is True
    assert res_exp["hwnd"] == 3001
    assert res_exp["window_class"] == "CabinetWClass"
    assert state["spawns"][1][1] == "shell:MyComputerFolder"

    # Re-calling File Explorer reuses CabinetWClass rather than spawning duplicate
    res_exp_2 = wd.open_application("explorer")
    assert res_exp_2["launch_state"] == "already_running_focused"
    assert len(state["spawns"]) == 2


def test_agent_tools_and_routes_for_window_control_nav_and_type(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    headers = {"Origin": "http://127.0.0.1:8000"}
    app = create_app(
        settings,
        bootstrap_token="ext-win-bootstrap-token-00000003",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))),
    )

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/api/v1/session", json={"bootstrap_token": "ext-win-bootstrap-token-00000003"}, headers=headers).status_code == 200
        wd = app.state.windows_desktop
        ga: GeminiAgentOrchestrator = app.state.gemini_agent

        monkeypatch.setattr(wd, "focus_window", lambda q: {"ok": True, "verified": True, "hwnd": 77, "pid": 777, "title": "Google Chrome", "process": "chrome.exe"})
        monkeypatch.setattr(wd, "minimize_window", lambda q: {"ok": True, "verified": True, "hwnd": 77, "minimized": True, "title": "Google Chrome"})
        monkeypatch.setattr(wd, "restore_window", lambda q: {"ok": True, "verified": True, "hwnd": 77, "minimized": False, "title": "Google Chrome"})
        monkeypatch.setattr(wd, "chrome_switch_tab", lambda t: {"ok": True, "verified": True, "tab": {"id": "t1", "title": "Docs"}})
        monkeypatch.setattr(wd, "chrome_close_tab", lambda t: {"ok": True, "verified": True, "closed_tab_id": "t1"})
        monkeypatch.setattr(
            wd,
            "chrome_navigate_history",
            lambda d, debug_port=9222: {
                "ok": True,
                "verified": True,
                "verification_method": "cdp_navigation_history_verify",
                "direction": d,
                "previous_url": "https://example.org/2",
                "url": "https://example.org/1" if d == "back" else "https://example.org/2",
                "title": "Example",
                "error": "",
            },
        )
        monkeypatch.setattr(
            wd,
            "chrome_read_current_page",
            lambda desktop_service=None, debug_port=9222: {
                "connected": True,
                "verified": True,
                "verification_method": "cdp_dom_text_extraction",
                "title": "Wearable Gait Article",
                "url": "https://example.org/gait",
                "summary": "IMU sensors quantify stride variability.",
                "content": "IMU sensors quantify stride variability.",
                "findings": ["IMU sensors quantify stride variability."],
            },
        )
        monkeypatch.setattr(
            wd,
            "type_text",
            lambda text, target_window=None: {
                "ok": True,
                "verified": True,
                "verification_method": "win32_wm_gettext_readback",
                "hwnd": 88,
                "pid": 888,
                "title": "Notepad",
                "typed_chars": len(text),
            },
        )

        for tool_name, args in (
            ("focus_window", {"window_title": "chrome"}),
            ("minimize_window", {"window_title": "chrome"}),
            ("restore_window", {"window_title": "chrome"}),
            ("chrome_switch_tab", {"tab_id_or_title": "Docs"}),
            ("chrome_close_tab", {"tab_id_or_title": "t1"}),
            ("chrome_navigate_back", {}),
            ("chrome_navigate_forward", {}),
            ("chrome_read_current_page", {}),
            ("type_text", {"text": "Hello Windows", "window_title": "notepad"}),
        ):
            env = ga._execute_tool(LOCAL_OWNER_ID, tool_name, args)
            assert env["status"] == "SUCCESS_VERIFIED", f"{tool_name} failed: {env}"
            assert env["verified"] is True

        nav_resp = client.post("/api/v1/personal/desktop/chrome/navigate", json={"direction": "back"}, headers=headers)
        assert nav_resp.status_code == 200
        assert nav_resp.json()["verified"] is True

        type_resp = client.post("/api/v1/personal/desktop/type", json={"text": "Direct type check", "window_target": "notepad"}, headers=headers)
        assert type_resp.status_code == 200
        assert type_resp.json()["verified"] is True


def test_notepad_title_with_marda_and_multiwindow_chrome_restore(tmp_path: Path, monkeypatch) -> None:
    from backend.services.personal.windows_desktop import _is_marda_window

    assert _is_marda_window("*MARDA notes - Notepad", "Notepad.exe") is False
    assert _is_marda_window("MARDA — Personal Workspace - Google Chrome", "chrome.exe") is True

    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        bootstrap_token="ext-win-bootstrap-token-00000004",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))),
    )
    wd = app.state.windows_desktop

    state = {
        "notepad": {
            "hwnd": 5001,
            "pid": 6001,
            "process": "Notepad.exe",
            "executable": r"C:\Windows\notepad.exe",
            "window_class": "Notepad",
            "title": "*MARDA notes - Notepad",
            "is_marda": False,
            "minimized": False,
            "maximized": False,
            "foreground": False,
            "rect": [0, 0, 800, 600],
        },
        "chrome_other": {
            "hwnd": 5002,
            "pid": 6002,
            "process": "chrome.exe",
            "executable": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            "window_class": "Chrome_WidgetWin_1",
            "title": "Other Browser Window - Google Chrome",
            "is_marda": False,
            "minimized": False,
            "maximized": False,
            "foreground": False,
            "rect": [0, 0, 900, 700],
        },
        "chrome_marda_ext": {
            "hwnd": 5003,
            "pid": 6003,
            "process": "chrome.exe",
            "executable": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            "window_class": "Chrome_WidgetWin_1",
            "title": "Example Domain - Google Chrome",
            "is_marda": False,
            "minimized": False,
            "maximized": False,
            "foreground": True,
            "rect": [0, 0, 1000, 750],
        },
    }
    wd._managed_chrome_hwnd = 5003
    monkeypatch.setattr(wd, "list_running_applications", lambda: [dict(state["notepad"]), dict(state["chrome_other"]), dict(state["chrome_marda_ext"])])
    monkeypatch.setattr(wd, "_try_focus_hwnd", lambda hwnd: True)

    assert wd.find_window("notepad")["hwnd"] == 5001

    def fake_show(hwnd: int, cmd: int) -> None:
        for w in state.values():
            if w["hwnd"] == hwnd:
                if cmd == 6:
                    w["minimized"] = True
                elif cmd == 9:
                    w["minimized"] = False

    fake_gui = types.SimpleNamespace(
        ShowWindow=fake_show,
        IsIconic=lambda hwnd: next(w["minimized"] for w in state.values() if w["hwnd"] == hwnd),
    )
    fake_con = types.SimpleNamespace(SW_MINIMIZE=6, SW_RESTORE=9)
    monkeypatch.setattr("backend.services.personal.windows_desktop._win32_modules", lambda: (fake_gui, fake_con, None, None))

    min_res = wd.minimize_window("chrome")
    assert min_res["verified"] is True
    assert min_res["hwnd"] == 5003
    assert min_res["minimized"] is True

    res_res = wd.restore_window("chrome")
    assert res_res["verified"] is True
    assert res_res["hwnd"] == 5003
    assert res_res["minimized"] is False


def test_installed_app_resolver_whatsapp_telegram_gmail_and_security(tmp_path: Path, monkeypatch) -> None:
    import pytest

    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        bootstrap_token="ext-win-bootstrap-token-00000005",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))),
    )
    wd = app.state.windows_desktop
    ga: GeminiAgentOrchestrator = app.state.gemini_agent

    installed_mock = [
        {"canonical": "whatsapp", "name": "WhatsApp", "kind": "uwp", "executable": "", "app_id": "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App", "source": "start_apps"},
        {"canonical": "telegram", "name": "Telegram Desktop", "kind": "exe", "executable": r"C:\Users\Owner\AppData\Roaming\Telegram Desktop\Telegram.exe", "app_id": "", "source": "disk_path"},
    ]
    monkeypatch.setattr(wd, "discover_installed_applications", lambda refresh=False: list(installed_mock))
    monkeypatch.setattr(wd, "_try_focus_hwnd", lambda hwnd: True)

    # Blocked shell binaries rejected cleanly
    for bad in ("powershell", "cmd", "regedit"):
        with pytest.raises(ValueError, match="allowlist"):
            wd.resolve_application(bad)
        env_bad = ga._execute_tool(LOCAL_OWNER_ID, "launch_application", {"app_name": bad})
        assert env_bad["status"] == "FAILED"
        assert env_bad["verified"] is False
        assert env_bad["permission_decision"] == "denied_blocked_binary"

    # Uninstalled app reports UNAVAILABLE
    env_missing = ga._execute_tool(LOCAL_OWNER_ID, "launch_application", {"app_name": "nonexistent_app_xyz"})
    assert env_missing["status"] == "UNAVAILABLE"
    assert env_missing["verified"] is False

    # Gmail falls back explicitly to external Chrome web service when no Gmail PWA installed
    monkeypatch.setattr(
        wd,
        "chrome_open_url",
        lambda url, debug_port=None, new_tab=True: {
            "ok": True,
            "verified": True,
            "verification_method": "cdp_tab_create_and_eval",
            "url": url,
            "title": "Gmail",
            "hwnd": 7010,
            "pid": 7710,
            "executable": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            "cdp_connected": True,
        },
    )
    env_gmail = ga._execute_tool(LOCAL_OWNER_ID, "launch_application", {"app_name": "gmail"})
    assert env_gmail["status"] == "SUCCESS_VERIFIED"
    assert env_gmail["verified"] is True
    assert env_gmail["data"]["launch_mode"] == "external_browser_web_service"
    assert env_gmail["data"]["native_installed"] is False
    assert "mail.google.com" in env_gmail["data"]["url"]

    # Mock external launching & window confirmation for WhatsApp (UWP) & Telegram (.exe)
    state: dict[str, Any] = {"windows": []}
    monkeypatch.setattr(wd, "list_running_applications", lambda: list(state["windows"]))

    def fake_popen(args: list[str], **_kw):
        cmd_str = " ".join(args)
        if "5319275A.WhatsAppDesktop" in cmd_str:
            state["windows"].append(
                {
                    "hwnd": 7101,
                    "pid": 8101,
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
            return types.SimpleNamespace(pid=8101)
        if "Telegram.exe" in cmd_str:
            state["windows"].append(
                {
                    "hwnd": 7102,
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
            return types.SimpleNamespace(pid=8102)
        return types.SimpleNamespace(pid=9999)

    monkeypatch.setattr("backend.services.personal.windows_desktop.subprocess.Popen", fake_popen)

    env_wa = ga._execute_tool(LOCAL_OWNER_ID, "launch_application", {"app_name": "WhatsApp"})
    assert env_wa["status"] == "SUCCESS_VERIFIED"
    assert env_wa["data"]["launch_mode"] == "microsoft_store_uwp"
    assert env_wa["data"]["hwnd"] == 7101

    env_tg = ga._execute_tool(LOCAL_OWNER_ID, "launch_application", {"app_name": "Telegram"})
    assert env_tg["status"] == "SUCCESS_VERIFIED"
    assert env_tg["data"]["launch_mode"] == "native_desktop"
    assert env_tg["data"]["hwnd"] == 7102


def test_immediate_permitted_folder_launch_telegram_min_restore_and_dynamic_gemini_wake(tmp_path: Path, monkeypatch) -> None:
    import json

    def gemini_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": "I'm here and ready to help with your Windows desktop."}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 12},
            },
        )

    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        bootstrap_token="ext-win-bootstrap-token-00000006",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(gemini_handler)),
    )
    with TestClient(app, base_url="http://127.0.0.1:8000"):
        wd = app.state.windows_desktop
        ga: GeminiAgentOrchestrator = app.state.gemini_agent

        # Create/verify permitted folders & resolve_permitted_folder + immediate Explorer launch
        assert wd.resolve_permitted_folder("my Downloads") == (Path.home() / "Downloads").resolve()
        assert wd.resolve_permitted_folder("my Desktop") == wd._known_user_folders()["desktop"].resolve()
        docs_tmp = settings.data_dir / "Documents"
        docs_tmp.mkdir(parents=True, exist_ok=True)
        assert wd.resolve_permitted_folder(str(docs_tmp)) == docs_tmp.resolve()

        state = {
            "windows": [
                {
                    "hwnd": 8102,
                    "pid": 9102,
                    "process": "Telegram.exe",
                    "executable": r"C:\Users\Owner\AppData\Roaming\Telegram Desktop\Telegram.exe",
                    "window_class": "Qt51515QWindowIcon",
                    "title": "Telegram",
                    "is_marda": False,
                    "minimized": False,
                    "maximized": False,
                    "foreground": False,
                    "rect": [0, 0, 950, 700],
                }
            ]
        }
        monkeypatch.setattr(wd, "list_running_applications", lambda: list(state["windows"]))
        monkeypatch.setattr(wd, "_try_focus_hwnd", lambda hwnd: True)

        def fake_popen_exp(args: list[str], **_kw):
            state["windows"].append(
                {
                    "hwnd": 8201,
                    "pid": 9201,
                    "process": "explorer.exe",
                    "executable": r"C:\Windows\explorer.exe",
                    "window_class": "CabinetWClass",
                    "title": "Downloads - File Explorer",
                    "is_marda": False,
                    "minimized": False,
                    "maximized": False,
                    "foreground": True,
                    "rect": [0, 0, 1000, 700],
                }
            )
            return types.SimpleNamespace(pid=9201)

        monkeypatch.setattr("backend.services.personal.windows_desktop.subprocess.Popen", fake_popen_exp)

        folder_env = ga._execute_tool(LOCAL_OWNER_ID, "open_file_or_folder", {"path": "my Downloads"})
        assert folder_env["status"] == "SUCCESS_VERIFIED"
        assert folder_env["approval_required"] is False
        assert folder_env["data"]["hwnd"] == 8201

        # Minimize & restore Telegram targeting identical hwnd
        def fake_show(hwnd: int, cmd: int) -> None:
            for w in state["windows"]:
                if w["hwnd"] == hwnd:
                    if cmd == 6:
                        w["minimized"] = True
                    elif cmd == 9:
                        w["minimized"] = False

        fake_gui = types.SimpleNamespace(
            ShowWindow=fake_show,
            IsIconic=lambda hwnd: next(w["minimized"] for w in state["windows"] if w["hwnd"] == hwnd),
        )
        fake_con = types.SimpleNamespace(SW_MINIMIZE=6, SW_RESTORE=9)
        monkeypatch.setattr("backend.services.personal.windows_desktop._win32_modules", lambda: (fake_gui, fake_con, None, None))

        min_tg = ga._execute_tool(LOCAL_OWNER_ID, "minimize_window", {"window_title": "telegram"})
        assert min_tg["status"] == "SUCCESS_VERIFIED" and min_tg["data"]["minimized"] is True
        res_tg = ga._execute_tool(LOCAL_OWNER_ID, "restore_window", {"window_title": "telegram"})
        assert res_tg["status"] == "SUCCESS_VERIFIED" and res_tg["data"]["minimized"] is False

        # Wake-only phrase goes dynamically to Gemini when gemini_agent is active (never hardcoded canned string)
        wake_res = app.state.personal_agent.handle_voice_command(LOCAL_OWNER_ID, "Hey MARDA", speak_reply=False, generate_audio=False)
        assert wake_res["tool"] == "gemini.agent"
        assert "Windows desktop" in wake_res["reply"]
