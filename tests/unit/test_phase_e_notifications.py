from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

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
from backend.services.personal.notifications import (
    CATEGORIES,
    NotificationService,
    classify_notification,
)
from backend.services.personal.planner import PlannerService
from backend.services.personal.projects import ProjectService
from backend.services.personal.research_trends import ResearchAndTrendsService
from backend.services.personal.routines import RoutineService
from backend.services.personal.settings_store import SettingsStore
from backend.services.personal.windows_notifications import WindowsNotificationListenerService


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


def _env(tmp_path: Path, bridge_runner=None):
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    broker = EventBroker()
    creds = InMemoryCredentialStore()
    notifs = NotificationService(db, broker)
    listener = WindowsNotificationListenerService(db, notifs, bridge_runner=bridge_runner)
    tasks = WorkspaceTasksService(db)
    events = CalendarEventsService(db)
    rems = ReminderService(db)
    kl = KnowledgeLibraryService(db)
    projs = ProjectService(db, tasks, kl)
    cal_sync = CalendarSyncService(db, events, creds)
    perms = PermissionBroker(db)
    cfg = SettingsStore(db)
    planner = PlannerService(tasks, events, rems, projs, cal_sync, perms, cfg)
    research = ResearchAndTrendsService(db, kl, projs, notifs)
    routines = RoutineService(db, cfg, notifs, tasks, events, projs, kl, planner, research)
    desktop = DesktopAndVoiceService(settings, db, kl, projs, notifs, perms)
    agent = PersonalAgentService(
        knowledge=kl, projects=projs, tasks=tasks, events=events, planner=planner,
        routines=routines, research=research, notifications=notifs, broker=perms,
        desktop=desktop, settings=cfg,
    )
    return settings, db, notifs, listener, tasks, perms, agent


def test_classification_categories_severities_evidence_and_rules(tmp_path: Path) -> None:
    # Check 10 categories with concrete evidence
    samples = [
        ("Alex", "Sent you a message on Telegram: are we still meeting?", "Telegram", "personal_communication"),
        ("PR #412", "Build failed on dissertation pipeline", "Visual Studio Code", "work_academic"),
        ("arXiv Alert", "New wearable gait preprint published with DOI", "RSS", "research_publications"),
        ("LinkedIn", "Dr. Kim commented on your post", "LinkedIn", "social_media"),
        ("Calendar", "Team Zoom meeting starts in 15 minutes", "Calendar", "calendar_meetings"),
        ("Todoist", "Reminder: grant report deadline due tomorrow", "Todoist", "reminders_tasks"),
        ("Bank Alert", "Invoice payment failed for $129.00 subscription", "Bank", "finance_transactions"),
        ("Windows Defender", "Security alert: suspicious sign-in detected ASAP", "Windows Security", "system_security"),
        ("Tech Digest", "Weekly update newsletter and headlines", "News", "news_information"),
        ("Random Widget", "Window snapped", "Utility", "other"),
    ]
    seen_cats = set()
    for title, body, app, expected_cat in samples:
        res = classify_notification(title, body, source_app=app)
        assert res["category"] == expected_cat
        seen_cats.add(res["category"])
    assert seen_cats == set(CATEGORIES)

    # Strict evidence check: vague note must NOT infer finance/security/critical
    vague = classify_notification("Coffee chat", "See you near the lobby at 4", source_app="Notes")
    assert vague["category"] not in {"finance_transactions", "system_security"}
    assert vague["severity"] == "normal"

    # App rules: override, mute, auto-archive
    _, _, notifs, _, _, _, _ = _env(tmp_path)
    notifs.upsert_app_rule("local", app_pattern="Telegram", default_category="work_academic", priority_override="critical")
    notifs.upsert_app_rule("local", app_pattern="SpamApp", muted=True)
    notifs.upsert_app_rule("local", app_pattern="QuietUpdater", auto_archive=True)

    tg, created_tg = notifs.publish("local", source="windows:telegram", source_app="Telegram", title="Advisor ping", body="Check draft?")
    assert created_tg is True
    assert tg["category"] == "work_academic"
    assert tg["severity"] == "critical" and tg["priority"] == "urgent"
    assert tg["requires_response"] is True

    _, created_muted = notifs.publish("local", source="windows:spamapp", source_app="SpamApp", title="Promo", body="Buy now!")
    assert created_muted is False

    arch, created_arch = notifs.publish("local", source="windows:quiet", source_app="QuietUpdater", title="Updated", body="Done")
    assert created_arch is True and arch["is_archived"] is True


def test_windows_listener_ingestion_dedup_failures_denial_and_restart(tmp_path: Path) -> None:
    dismissed_ids: list[int] = []
    mode = {"state": "allowed", "fail": False}

    def bridge(action: str, params: dict):
        if mode["fail"]:
            raise RuntimeError("WinRT COM timeout")
        if action == "status":
            return {"supported": True, "access_status": "Allowed" if mode["state"] == "allowed" else "Denied", "error": ""}
        if action == "request_access":
            mode["state"] = "allowed"
            return {"supported": True, "access_status": "Allowed", "error": ""}
        if action == "dismiss":
            dismissed_ids.append(int(params["notification_id"]))
            return {"ok": True, "dismissed_id": int(params["notification_id"])}
        if action == "list":
            if mode["state"] == "denied":
                return {"supported": True, "access_status": "Denied", "notifications": [], "error": "Denied"}
            return {
                "supported": True,
                "access_status": "Allowed",
                "notifications": [
                    {
                        "native_id": "5001",
                        "app_id": "Telegram.TelegramDesktop",
                        "app_name": "Telegram Desktop",
                        "received_at": "2026-12-06T12:00:00+00:00",
                        "title": "Prof. Lee",
                        "body": "Can you share the EEG sensor dataset by Friday?",
                        "metadata": {"native_id": "5001", "aumid": "Telegram.TelegramDesktop"},
                    },
                    # Duplicate content with different native_id inside same minute -> fingerprint dedup!
                    {
                        "native_id": "5002",
                        "app_id": "Telegram.TelegramDesktop",
                        "app_name": "Telegram Desktop",
                        "received_at": "2026-12-06T12:00:30+00:00",
                        "title": "Prof. Lee",
                        "body": "Can you share the EEG sensor dataset by Friday?",
                        "metadata": {"native_id": "5002"},
                    },
                ],
                "error": "",
            }
        return {}

    settings, db, notifs, listener, _, _, _ = _env(tmp_path, bridge_runner=bridge)
    t0 = datetime(2026, 12, 6, 12, 1, tzinfo=timezone.utc)

    # 1. Permission denied handled cleanly
    mode["state"] = "denied"
    denied_res = listener.poll_once("local", now=t0)
    assert denied_res["status"] == "access_denied"
    assert denied_res["acquired"] == 0

    # 2. Grant access and ingest once; second native duplicate inside same minute is skipped
    listener.request_access("local")
    ok_res = listener.poll_once("local", now=t0 + timedelta(seconds=5))
    assert ok_res["status"] == "ok"
    assert ok_res["acquired"] == 1
    assert ok_res["skipped_duplicates"] == 1

    # 3. DB restart recovery + no repeated import of existing notification
    restarted_db = Database(settings)
    restarted_db.initialize()
    restarted_notifs = NotificationService(restarted_db)
    restarted_listener = WindowsNotificationListenerService(restarted_db, restarted_notifs, bridge_runner=bridge)
    repoll = restarted_listener.poll_once("local", now=t0 + timedelta(minutes=2))
    assert repoll["acquired"] == 0 and repoll["skipped_duplicates"] == 2

    # 4. Listener transient failure enters exponential backoff without crashing, then recovers
    mode["fail"] = True
    err_res = restarted_listener.poll_once("local", now=t0 + timedelta(minutes=3))
    assert err_res["status"] == "error" and err_res["state"]["consecutive_errors"] == 1
    backoff_res = restarted_listener.poll_once("local", now=t0 + timedelta(minutes=3, seconds=10))
    assert backoff_res["status"] == "backoff"

    # Pause & resume controls, then verify recovery once bridge error clears
    restarted_listener.set_enabled("local", False)
    assert restarted_listener.poll_once("local", force=True)["status"] == "paused"
    restarted_listener.set_enabled("local", True)
    mode["fail"] = False
    rec_poll = restarted_listener.poll_once("local", force=True, now=t0 + timedelta(minutes=10))
    assert rec_poll["status"] == "ok" and rec_poll["state"]["consecutive_errors"] == 0

    # 5. Archive & native Dismiss
    items = restarted_notifs.list("local")
    assert len(items) == 1
    dism = restarted_notifs.dismiss("local", items[0]["id"], windows_listener=restarted_listener)
    assert dism["ok"] is True and dism["native_dismissed"] is True
    assert dismissed_ids == [5001]
    assert restarted_notifs.list("local") == []
    assert len(restarted_notifs.list("local", include_archived=True, include_dismissed=True)) == 1


def test_agent_notification_commands_task_creation_and_api(tmp_path: Path) -> None:
    _, db, notifs, _, tasks, perms, agent = _env(tmp_path)
    notifs.publish(
        "local",
        source="windows:telegram",
        source_app="Telegram Desktop",
        title="Dr. Chen",
        body="New arXiv manuscript review deadline tomorrow — can you confirm?",
    )
    notifs.publish(
        "local",
        source="windows:security",
        source_app="Windows Security",
        title="Urgent Security Alert",
        body="Suspicious login attempt blocked; check now.",
    )

    r1 = agent.handle_command("local", "Show my latest notifications.")
    assert r1["handled"] and len(r1["data"]["items"]) == 2

    r2 = agent.handle_command("local", "What important notifications did I receive today?")
    assert r2["handled"] and len(r2["data"]["items"]) == 2

    r3 = agent.handle_command("local", "Summarise my unread notifications.")
    assert r3["handled"] and "2 notification(s)" in r3["reply"]

    r4 = agent.handle_command("local", "Show notifications from Telegram.")
    assert r4["handled"] and len(r4["data"]["items"]) == 1

    r5 = agent.handle_command("local", "Show my academic and research notifications.")
    assert r5["handled"] and len(r5["data"]["items"]) >= 1

    r6 = agent.handle_command("local", "Find notifications that require a response.")
    assert r6["handled"] and len(r6["data"]["items"]) >= 1
    assert "do not carry full conversation history" in r6["reply"].lower()

    # Create task & reminder proposal from active notification
    r7 = agent.handle_command("local", "Create a task from this notification.")
    assert r7["handled"] and r7["verified"] is True
    assert len(tasks.list_tasks("local")) == 1

    r8 = agent.handle_command("local", "Remind me to follow up on this message.")
    assert r8["handled"] and len(r8["proposals"]) == 1
    assert r8["proposals"][0]["action_type"] == "reminder.create"

    # REST API integration check
    frontend = tmp_path / "frontend"
    (frontend / "assets").mkdir(parents=True)
    (frontend / "index.html").write_text("<html>MARDA</html>", encoding="utf-8")
    settings = Settings(project_root=Path.cwd(), data_dir=tmp_path / "api_data")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(settings, bootstrap_token="phase-e-test-bootstrap-token-1234567890", database=Database(settings))
    app.state.windows_notifications._bridge = lambda act, _p: {
        "supported": True,
        "access_status": "Allowed",
        "notifications": [
            {
                "native_id": "9001",
                "app_id": "Microsoft.Outlook",
                "app_name": "Outlook",
                "received_at": "2026-12-06T14:00:00+00:00",
                "title": "Conference Submission Receipt",
                "body": "Paper accepted; camera-ready due Friday.",
                "metadata": {"native_id": "9001"},
            }
        ],
        "error": "",
    }
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        hdr = {"Origin": "http://127.0.0.1:8000"}
        assert client.post("/api/v1/session", json={"bootstrap_token": "phase-e-test-bootstrap-token-1234567890"}, headers=hdr).status_code == 200
        sync_res = client.post("/api/v1/personal/notifications/listener/sync", headers=hdr)
        assert sync_res.status_code == 200 and sync_res.json()["acquired"] == 1

        listed = client.get("/api/v1/personal/notifications?category=research_publications").json()
        assert len(listed) == 1
        nid = listed[0]["id"]
        assert client.post(f"/api/v1/personal/notifications/{nid}/create-task", headers=hdr).status_code == 201
        assert client.post(f"/api/v1/personal/notifications/{nid}/archive", headers=hdr).status_code == 200
        assert client.put("/api/v1/personal/notifications/rules", json={"app_pattern": "Outlook", "priority_override": "high"}, headers=hdr).status_code == 200
        assert len(client.get("/api/v1/personal/notifications/rules").json()) == 1
