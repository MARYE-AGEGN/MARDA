from __future__ import annotations

import base64
import io
import json
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.application.calendar_events import CalendarEventsService
from backend.application.events import EventBroker
from backend.application.reminders import ReminderService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.security.credential_store import InMemoryCredentialStore
from backend.security.permissions import PermissionBroker
from backend.services.personal.agent import PersonalAgentService
from backend.services.personal.calendar_sync import CalendarSyncService
from backend.services.personal.desktop_control import DesktopAndVoiceService
from backend.services.personal.knowledge import KnowledgeLibraryService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.planner import PlannerService
from backend.services.personal.projects import ProjectService
from backend.services.personal.research_trends import ResearchAndTrendsService
from backend.services.personal.routines import RoutineService
from backend.services.personal.settings_store import SettingsStore
from backend.services.personal.voice_media import VoiceMediaService
from backend.services.personal.windows_desktop import WindowsDesktopService


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path.cwd(),
        data_dir=tmp_path / "data",
        ai_provider="none",
        ai_model="",
        sqlite_busy_timeout_ms=5000,
        port=8000,
        session_ttl_seconds=1800,
        log_level="WARNING",
    )


def _agent_env(tmp_path: Path, *, chrome_transport: httpx.BaseTransport | None = None):
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    broker = EventBroker()
    creds = InMemoryCredentialStore()
    kl = KnowledgeLibraryService(db)
    tasks = WorkspaceTasksService(db)
    events = CalendarEventsService(db)
    rems = ReminderService(db)
    projs = ProjectService(db, tasks, kl)
    cal_sync = CalendarSyncService(db, events, creds)
    notifs = NotificationService(db, broker)
    perms = PermissionBroker(db)
    cfg = SettingsStore(db)
    planner = PlannerService(tasks, events, rems, projs, cal_sync, perms, cfg)
    research = ResearchAndTrendsService(db, kl, projs, notifs)
    routines = RoutineService(db, cfg, notifs, tasks, events, projs, kl, planner, research)

    def html_transport(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html><head><title>Wearable Gait Paper</title></head><body><p>IMU sensors measure clinical gait.</p></body></html>",
        )

    desktop_ctrl = DesktopAndVoiceService(settings, db, kl, projs, notifs, perms, transport=httpx.MockTransport(html_transport))
    wd = WindowsDesktopService(settings, perms, transport=chrome_transport)
    vm = VoiceMediaService(settings, wd)
    agent = PersonalAgentService(
        knowledge=kl, projects=projs, tasks=tasks, events=events, planner=planner,
        routines=routines, research=research, notifications=notifs, broker=perms,
        desktop=desktop_ctrl, settings=cfg, windows_desktop=wd, voice_media=vm,
    )
    return settings, db, perms, wd, vm, agent


def test_app_allowlist_and_file_search_scoping(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    perms = PermissionBroker(db)
    wd = WindowsDesktopService(settings, perms)

    # Disallowed shell tools must raise cleanly
    for blocked in ("powershell", "cmd", "bash", "regedit"):
        with pytest.raises(ValueError, match="allowlist"):
            wd.open_application(blocked)

    # Permitted folder/file search works inside project_root and ignores .env
    hits = wd.search_files("desktop", folders_only=False, limit=10)
    assert any("windows_desktop" in h["name"].lower() for h in hits)
    assert all(".env" not in Path(h["path"]).name.lower() for h in hits)

    # Secret files & outside directories blocked
    with pytest.raises(PermissionError):
        wd.open_folder_or_file(str(Path.cwd() / ".env"))
    with pytest.raises(PermissionError):
        wd.open_folder_or_file(r"C:\Windows\System32")


def test_real_windows_notepad_lifecycle_and_printwindow_screenshot(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    perms = PermissionBroker(db)
    wd = WindowsDesktopService(settings, perms)

    launched = wd.open_application("notepad", wait_seconds=3.5)
    assert launched["ok"] is True
    assert launched["app"] == "notepad"
    assert launched["pid"] > 0
    try:
        # Wait briefly if window handle needed extra moment
        win = wd.find_window("notepad")
        if win is not None:
            m = wd.minimize_window("notepad")
            assert m["minimized"] is True
            r = wd.restore_window("notepad")
            assert r["minimized"] is False
            shot = wd.capture_screenshot(window_target="notepad")
            assert Path(shot["path"]).is_file()
            assert shot["size_bytes"] > 100
            img = Image.open(shot["path"])
            assert img.width > 10 and img.height > 10
        # Closing application requires PermissionBroker approval!
        prop = wd.request_close_application("local", "notepad")
        assert prop["status"] == "pending"
        assert prop["action_type"] == "desktop.app.close"
        approved = perms.approve("local", prop["id"], expected_content_hash=prop["content_hash"])
        assert approved["status"] == "executed"
    finally:
        # Guarantee notepad test process does not linger even if assertion failed
        subprocess.run(["taskkill", "/PID", str(launched["pid"]), "/F"], capture_output=True)


def test_chrome_devtools_tabs_and_voice_commands(tmp_path: Path) -> None:
    opened_urls: list[str] = []
    activated: list[str] = []
    closed_tabs: list[str] = []

    def chrome_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/json/list":
            tabs = [
                t
                for t in (
                    {"id": "tab-1", "type": "page", "title": "Wearable Gait Study", "url": "https://example.org/gait"},
                    {"id": "tab-2", "type": "page", "title": "GitHub", "url": "https://github.com"},
                )
                if t["id"] not in closed_tabs
            ]
            return httpx.Response(200, json=tabs)
        if path.startswith("/json/new"):
            opened_urls.append(str(req.url))
            return httpx.Response(200, json={"id": "tab-3", "url": "https://www.google.com/search?q=wearable+gait"})
        if path.startswith("/json/activate/"):
            activated.append(path.rsplit("/", 1)[-1])
            return httpx.Response(200, text="Target activated")
        if path.startswith("/json/close/"):
            closed_tabs.append(path.rsplit("/", 1)[-1])
            return httpx.Response(200, text="Target is closing")
        return httpx.Response(404)

    _, _, perms, wd, vm, agent = _agent_env(tmp_path, chrome_transport=httpx.MockTransport(chrome_handler))

    # Chrome DevTools helpers
    tabs = wd.chrome_list_tabs()
    assert tabs["connected"] is True and len(tabs["tabs"]) == 2
    assert wd.chrome_switch_tab("GitHub")["tab"]["id"] == "tab-2"
    assert activated == ["tab-2"]
    assert wd.chrome_close_tab("tab-2")["ok"] is True
    assert closed_tabs == ["tab-2"]

    # Voice commands (search Google, open YouTube/LinkedIn, read page, find folder, camera/mic, list apps)
    r_google = agent.handle_voice_command("local", "Search Google for wearable gait analysis.")
    assert r_google["tool"] == "chrome.google_search" and r_google["verified"] is True
    assert any("wearable" in u for u in opened_urls)

    r_yt = agent.handle_voice_command("local", "Open YouTube.")
    assert r_yt["tool"] == "chrome.open_url" and "youtube.com" in str(r_yt["parameters"])

    r_li = agent.handle_voice_command("local", "Open LinkedIn.")
    assert r_li["tool"] == "chrome.open_url" and "linkedin.com" in str(r_li["parameters"])
    assert "read-only" in r_li["reply"].lower()

    r_page = agent.handle_voice_command("local", "Read the current browser page.")
    assert r_page["tool"] == "chrome.read_current_page" and r_page["verified"] is True
    assert "Wearable Gait" in r_page["reply"]

    r_find = agent.handle_voice_command("local", "Find my personal folder")
    assert r_find["tool"] == "desktop.search_files" and r_find["verified"] is True

    r_apps = agent.handle_voice_command("local", "What applications are currently running?")
    assert r_apps["tool"] == "desktop.list_windows" and r_apps["verified"] is True

    r_mic = agent.handle_voice_command("local", "Check my microphone.")
    assert r_mic["tool"] == "voice.device_status"
    assert "microphones" in r_mic["data"]

    r_cam_open = agent.handle_voice_command("local", "Open my camera.")
    assert r_cam_open["ui_action"] == "camera_open"

    r_cam_snap = agent.handle_voice_command("local", "Take a picture.")
    assert r_cam_snap["ui_action"] == "camera_snapshot"

    r_cam_close = agent.handle_voice_command("local", "Close the camera.")
    assert r_cam_close["ui_action"] == "camera_close"

    # Snapshot validation rejects garbage and stores genuine PNG
    with pytest.raises(ValueError, match="header"):
        vm.save_snapshot(b"not-a-real-image-0000")
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color=(10, 120, 200)).save(buf, format="PNG")
    snap = vm.save_snapshot(buf.getvalue(), camera_name="Integrated Camera")
    assert Path(snap["path"]).is_file()


def test_phase_c_api_endpoints_and_security(tmp_path: Path) -> None:
    frontend = tmp_path / "frontend"
    (frontend / "assets").mkdir(parents=True)
    (frontend / "index.html").write_text("<html>MARDA</html>", encoding="utf-8")
    settings = Settings(project_root=Path.cwd(), data_dir=tmp_path / "data")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(settings, bootstrap_token="phase-c-test-bootstrap-token-1234567890", database=Database(settings))

    # Avoid slow external powershell subprocesses inside REST endpoint test by checking desktop/windows & snapshot upload
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        login = client.post(
            "/api/v1/session",
            json={"bootstrap_token": "phase-c-test-bootstrap-token-1234567890"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert login.status_code == 200

        assert client.get("/api/v1/personal/desktop/windows").status_code == 200
        assert client.get("/api/v1/personal/desktop/system").status_code == 200
        assert client.get("/api/v1/personal/voice/devices").status_code == 200
        assert client.get("/api/v1/personal/scheduler/history").status_code == 200

        # Blocked shell command returns 422
        bad = client.post(
            "/api/v1/personal/desktop/action",
            json={"action": "open_app", "target": "powershell"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert bad.status_code == 422

        # Save PNG snapshot and fetch FileResponse
        buf = io.BytesIO()
        Image.new("RGB", (24, 24), color=(50, 180, 90)).save(buf, format="PNG")
        b64 = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        up = client.post(
            "/api/v1/personal/media/camera/snapshot",
            json={"image_base64": b64, "camera_name": "Integrated Camera"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert up.status_code == 201
        snap_url = up.json()["url"]
        fetched = client.get(snap_url)
        assert fetched.status_code == 200
        assert fetched.content.startswith(b"\x89PNG")
