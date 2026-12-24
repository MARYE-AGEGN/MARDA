from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.application.calendar_events import CalendarEventsService
from backend.application.chat import LOCAL_OWNER_ID
from backend.application.events import EventBroker
from backend.application.reminders import ReminderService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.services.personal.notifications import NotificationService
from backend.services.personal.permissions import PermissionBroker
from backend.services.personal.projects import ProjectService
from backend.services.personal.research_trends import ResearchAndTrendsService
from backend.services.personal.routines import RoutineService
from backend.services.personal.schedule_alarms import (
    ScheduleAlarmService,
    generate_alarm_wav_bytes,
)
from backend.services.personal.scheduler import UnifiedScheduler
from backend.services.personal.settings_store import ALARM_SOUNDS, SettingsStore
from backend.services.personal.knowledge import KnowledgeLibraryService


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path,
        port=8000,
        session_ttl_seconds=3600,
        ai_provider="none",
        ai_model="",
    )


def _build_env(tmp_path: Path) -> dict[str, object]:
    db = Database(_make_settings(tmp_path))
    db.initialize()
    events = EventBroker()
    settings = SettingsStore(db)
    rems = ReminderService(db)
    tasks = WorkspaceTasksService(db)
    cal = CalendarEventsService(db)
    knowledge = KnowledgeLibraryService(db)
    projects = ProjectService(db, tasks, knowledge)
    notifs = NotificationService(db, events)
    perms = PermissionBroker(db)
    research = ResearchAndTrendsService(db, knowledge, projects, notifs)
    routines = RoutineService(
        db,
        settings,
        notifs,
        tasks,
        cal,
        projects,
        knowledge,
        None,
        research,
    )
    alarms = ScheduleAlarmService(
        db,
        notifs,
        settings,
        events,
        reminders=rems,
    )
    scheduler = UnifiedScheduler(
        db,
        events,
        LOCAL_OWNER_ID,
        reminders=rems,
        notifications=notifs,
        routines=routines,
        permissions=perms,
        schedule_alarms=alarms,
    )
    return {
        "db": db,
        "events": events,
        "settings": settings,
        "rems": rems,
        "tasks": tasks,
        "cal": cal,
        "projects": projects,
        "notifs": notifs,
        "alarms": alarms,
        "scheduler": scheduler,
    }


def test_alarm_settings_validation_and_wav_generation(tmp_path: Path) -> None:
    db = Database(_make_settings(tmp_path))
    db.initialize()
    store = SettingsStore(db)

    cfg = store.alarm_config(LOCAL_OWNER_ID)
    assert cfg["enabled"] is True
    assert cfg["sound"] == "chime"
    assert cfg["ending_lead_minutes"] == 5
    assert cfg["ring_repeat"] is True
    assert cfg["desktop_beep"] is True
    assert cfg["voice_announce"] is False

    store.set(LOCAL_OWNER_ID, "alarm_sound", "BELL")
    store.set(LOCAL_OWNER_ID, "alarm_ending_lead_minutes", "10")
    store.set(LOCAL_OWNER_ID, "alarm_enabled", "FALSE")
    updated = store.alarm_config(LOCAL_OWNER_ID)
    assert updated["sound"] == "bell"
    assert updated["ending_lead_minutes"] == 10
    assert updated["enabled"] is False

    with pytest.raises(ValueError):
        store.set(LOCAL_OWNER_ID, "alarm_sound", "klaxon")
    with pytest.raises(ValueError):
        store.set(LOCAL_OWNER_ID, "alarm_ending_lead_minutes", "0")
    with pytest.raises(ValueError):
        store.set(LOCAL_OWNER_ID, "alarm_enabled", "maybe")

    for snd in ALARM_SOUNDS:
        wav = generate_alarm_wav_bytes(snd)
        if snd == "silent":
            assert wav == b""
        else:
            assert wav.startswith(b"RIFF")
            assert b"WAVE" in wav[:16]
            assert len(wav) > 1000


def test_planned_event_begin_and_ending_soon_alarms_deduplicated(tmp_path: Path) -> None:
    env = _build_env(tmp_path)
    cal: CalendarEventsService = env["cal"]  # type: ignore[assignment]
    scheduler: UnifiedScheduler = env["scheduler"]  # type: ignore[assignment]
    events: EventBroker = env["events"]  # type: ignore[assignment]
    notifs: NotificationService = env["notifs"]  # type: ignore[assignment]

    captured: list[tuple[str, dict]] = []
    orig_pub = events.publish_all

    def spy_pub(event_type: str, data: dict) -> None:
        captured.append((event_type, data))
        orig_pub(event_type, data)

    events.publish_all = spy_pub  # type: ignore[method-assign]

    start = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 8, 11, 0, 0, tzinfo=timezone.utc)
    cal.create_event(
        LOCAL_OWNER_ID,
        title="Deep Work Block",
        description="Write architecture paper",
        starts_at=start,
        ends_at=end,
        timezone_name="UTC",
    )

    # Tick at exact start -> begin alarm fires once
    s1 = scheduler.tick_once(now=start)
    assert s1["schedule_alarms"]["processed"] == 1
    assert any(ev == "schedule.alarm" and d["phase"] == "begin" and "Deep Work Block" in d["title"] for ev, d in captured)

    # Tick 15s later -> deduplicated, no second ring
    s2 = scheduler.tick_once(now=start + timedelta(seconds=15), force=True)
    assert s2["schedule_alarms"]["processed"] == 0

    # Tick 4 minutes before end (within default 5m lead) -> ending_soon fires once
    captured.clear()
    s3 = scheduler.tick_once(now=end - timedelta(minutes=4), force=True)
    assert s3["schedule_alarms"]["processed"] == 1
    ending = [d for ev, d in captured if ev == "schedule.alarm" and d["phase"] == "ending_soon"]
    assert len(ending) == 1
    assert ending[0]["minutes_remaining"] == 4
    assert "Ending in 4m" in ending[0]["title"]

    # Tick 3 minutes before end -> deduplicated
    s4 = scheduler.tick_once(now=end - timedelta(minutes=3), force=True)
    assert s4["schedule_alarms"]["processed"] == 0

    # Short 1-minute event right at start -> begin only, not ending_soon simultaneously
    short_start = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
    short_end = short_start + timedelta(seconds=60)
    cal.create_event(
        LOCAL_OWNER_ID,
        title="Quick Sync",
        description="Fast standup",
        starts_at=short_start,
        ends_at=short_end,
        timezone_name="UTC",
    )
    captured.clear()
    scheduler.tick_once(now=short_start + timedelta(seconds=5), force=True)
    short_alarms = [d for ev, d in captured if ev == "schedule.alarm" and d["item_title"] == "Quick Sync"]
    assert [d["phase"] for d in short_alarms] == ["begin"]

    listed = notifs.list(LOCAL_OWNER_ID, limit=50)
    assert any(n["source"] == "schedule_alarm" for n in listed)


def test_task_project_and_milestone_alarms_and_no_old_overdue_flood(tmp_path: Path) -> None:
    env = _build_env(tmp_path)
    tasks: WorkspaceTasksService = env["tasks"]  # type: ignore[assignment]
    projects: ProjectService = env["projects"]  # type: ignore[assignment]
    alarms: ScheduleAlarmService = env["alarms"]  # type: ignore[assignment]
    db: Database = env["db"]  # type: ignore[assignment]

    t_start = datetime(2026, 12, 8, 14, 0, 0, tzinfo=timezone.utc)
    t_due = datetime(2026, 12, 8, 15, 0, 0, tzinfo=timezone.utc)
    task = tasks.create_task(
        LOCAL_OWNER_ID,
        title="Submit Grant Budget",
        description="Upload final CSV",
        priority="high",
        due_at=t_due,
    )
    # Historical overdue task (2 days ago) must NOT flood alarm ring
    tasks.create_task(
        LOCAL_OWNER_ID,
        title="Very Old Overdue Task",
        description="",
        priority="low",
        due_at=t_start - timedelta(days=2),
    )
    with db.connect() as conn:
        conn.execute(
            "UPDATE workspace_tasks SET started_at = ? WHERE id = ?",
            (t_start.isoformat(), task["id"]),
        )
        conn.commit()

    # Project with date-only deadline interpreted at default work_end 18:00 UTC
    proj = projects.create_project(
        LOCAL_OWNER_ID,
        name="MARDA Launch",
        deadline_at="2026-12-08",
        stage="in_progress",
    )
    # Milestone with ISO due_at
    ms_due = datetime(2026, 12, 8, 16, 0, 0, tzinfo=timezone.utc)
    projects.add_milestone(
        LOCAL_OWNER_ID,
        str(proj["id"]),
        title="Integration Signoff",
        due_at=ms_due.isoformat(),
    )

    # 1. Task begin at 14:00:10
    f1 = alarms.check_due_alarms(LOCAL_OWNER_ID, now=t_start + timedelta(seconds=10))
    assert any(a["item_type"] == "task" and a["phase"] == "begin" and a["item_title"] == "Submit Grant Budget" for a in f1)
    assert not any(a["item_title"] == "Very Old Overdue Task" for a in f1)

    # 2. Task ending_soon at 14:57:00
    f2 = alarms.check_due_alarms(LOCAL_OWNER_ID, now=t_due - timedelta(minutes=3))
    assert any(a["item_type"] == "task" and a["phase"] == "ending_soon" for a in f2)

    # 3. Task exact due at 15:00:20
    f3 = alarms.check_due_alarms(LOCAL_OWNER_ID, now=t_due + timedelta(seconds=20))
    assert any(a["item_type"] == "task" and a["phase"] == "due" for a in f3)

    # 4. Milestone ending_soon at 15:56:00 and due at 16:00:15
    f4 = alarms.check_due_alarms(LOCAL_OWNER_ID, now=ms_due - timedelta(minutes=4))
    assert any(a["item_type"] == "milestone" and a["phase"] == "ending_soon" and a["item_title"] == "Integration Signoff" for a in f4)
    f5 = alarms.check_due_alarms(LOCAL_OWNER_ID, now=ms_due + timedelta(seconds=15))
    assert any(a["item_type"] == "milestone" and a["phase"] == "due" for a in f5)

    # 5. Project date-only deadline ending_soon at 17:56:00 UTC and due at 18:00:15 UTC
    proj_due = datetime(2026, 12, 8, 18, 0, 0, tzinfo=timezone.utc)
    f6 = alarms.check_due_alarms(LOCAL_OWNER_ID, now=proj_due - timedelta(minutes=4))
    assert any(a["item_type"] == "project" and a["phase"] == "ending_soon" and a["item_title"] == "MARDA Launch" for a in f6)
    f7 = alarms.check_due_alarms(LOCAL_OWNER_ID, now=proj_due + timedelta(seconds=15))
    assert any(a["item_type"] == "project" and a["phase"] == "due" and a["item_title"] == "MARDA Launch" for a in f7)


def test_alarm_api_endpoints_upcoming_test_snooze_stop_and_ui_hooks(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    token = "alarm-api-bootstrap-token-000001-verify"
    app = create_app(
        settings,
        bootstrap_token=token,
    )

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        auth = client.post(
            "/api/v1/session",
            json={"bootstrap_token": token},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert auth.status_code in (200, 201)

        # Update alarm settings via PUT /api/v1/personal/settings
        s_res = client.put(
            "/api/v1/personal/settings",
            json={
                "values": {
                    "alarm_enabled": "true",
                    "alarm_sound": "digital",
                    "alarm_ending_lead_minutes": "8",
                    "alarm_ring_repeat": "true",
                    "alarm_desktop_beep": "true",
                    "alarm_voice_announce": "false",
                }
            },
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert s_res.status_code == 200
        assert s_res.json()["alarm_sound"] == "digital"
        assert s_res.json()["alarm_ending_lead_minutes"] == "8"

        # Create a future event within 30 minutes and verify GET /alarms/upcoming returns begin & ending_soon
        soon_start = datetime.now(timezone.utc) + timedelta(minutes=25)
        soon_end = soon_start + timedelta(minutes=45)
        ev_res = client.post(
            "/api/v1/calendar-events",
            json={
                "title": "Evening Review Block",
                "description": "Review sprint",
                "starts_at": soon_start.isoformat(),
                "ends_at": soon_end.isoformat(),
                "timezone": "UTC",
            },
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert ev_res.status_code == 201
        ev_id = ev_res.json()["id"]

        up_res = client.get("/api/v1/personal/alarms/upcoming?within_minutes=180")
        assert up_res.status_code == 200
        up_json = up_res.json()
        assert up_json["config"]["sound"] == "digital"
        phases = [item["phase"] for item in up_json["upcoming"] if item["item_id"] == ev_id]
        assert "begin" in phases
        assert "ending_soon" in phases

        # POST /alarms/test
        test_res = client.post(
            "/api/v1/personal/alarms/test",
            json={"sound": "bell", "phase": "ending_soon"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert test_res.status_code == 200
        assert test_res.json()["sound"] == "bell"
        assert test_res.json()["is_test"] is True

        # POST /alarms/snooze creates a real future reminder
        snz_res = client.post(
            "/api/v1/personal/alarms/snooze",
            json={
                "title": "Evening Review Block",
                "minutes": 5,
                "item_type": "planned_event",
                "item_id": ev_id,
            },
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert snz_res.status_code == 201
        assert snz_res.json()["event_id"] == ev_id
        assert snz_res.json()["status"] == "scheduled"

        # POST /alarms/stop
        stop_res = client.post(
            "/api/v1/personal/alarms/stop",
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert stop_res.status_code == 200
        assert stop_res.json()["stopped"] is True

    # Verify frontend hooks exist
    root = Path(__file__).resolve().parents[2]
    html = (root / "frontend" / "index.html").read_text(encoding="utf-8")
    css = (root / "frontend" / "assets" / "css" / "personal.css").read_text(encoding="utf-8")
    app_js = (root / "frontend" / "assets" / "js" / "app.js").read_text(encoding="utf-8")
    personal_js = (root / "frontend" / "assets" / "js" / "personal.js").read_text(encoding="utf-8")

    for marker in ("marda-alarm-banner", "topbar-alarm-btn", "pi-planner-alarm-strip", "pi-set-alarm-sound", "pi-alarm-test-btn", "pi-alarm-stop-btn"):
        assert marker in html
    assert ".marda-alarm-banner" in css
    assert ".marda-alarm-ringing" in css
    assert "schedule.alarm" in app_js
    assert "mardaAlarmHandleEvent" in app_js and "mardaAlarmHandleEvent" in personal_js
    assert "playAlarmRingPattern" in personal_js
    assert "stopAlarmRing" in personal_js
