from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from backend.application.calendar_events import CalendarEventsService
from backend.application.events import EventBroker
from backend.application.notes import KnowledgeNotesService
from backend.application.reminders import ReminderService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.core.config import Settings
from backend.database.connection import Database
from backend.security.credential_store import InMemoryCredentialStore
from backend.services.personal.calendar_sync import CalendarProviderError, CalendarSyncService
from backend.services.personal.desktop_control import DesktopAndVoiceService
from backend.services.personal.knowledge import KnowledgeDuplicateError, KnowledgeLibraryService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.permissions import PermissionBroker, PermissionError_
from backend.services.personal.planner import PlannerService
from backend.services.personal.projects import ProjectService
from backend.services.personal.research_trends import ResearchAndTrendsService
from backend.services.personal.routines import RoutineService
from backend.services.personal.scheduler import UnifiedScheduler
from backend.services.personal.settings_store import SettingsStore


@pytest.fixture
def env(tmp_path):
    settings = Settings(project_root=tmp_path, data_dir=tmp_path / "app-data")
    db = Database(settings)
    db.initialize()
    creds = InMemoryCredentialStore()
    events = EventBroker()
    notes = KnowledgeNotesService(db)
    tasks = WorkspaceTasksService(db)
    cal = CalendarEventsService(db)
    rems = ReminderService(db)
    store = SettingsStore(db)
    knowledge = KnowledgeLibraryService(db)
    notifs = NotificationService(db, events)
    broker = PermissionBroker(db)
    projects = ProjectService(db, tasks, knowledge)
    cal_sync = CalendarSyncService(db, cal, creds)
    planner = PlannerService(tasks, cal, rems, projects, cal_sync, broker, store)
    research = ResearchAndTrendsService(db, knowledge, projects, notifs)
    routines = RoutineService(db, store, notifs, tasks, cal, projects, knowledge, planner, research)
    desktop = DesktopAndVoiceService(
        settings, db, knowledge, projects, notifs, broker, allow_browser_launch=False
    )
    scheduler = UnifiedScheduler(
        db, events, "local", reminders=rems, notifications=notifs, routines=routines, permissions=broker
    )
    return {
        "settings": settings, "db": db, "creds": creds, "notes": notes, "tasks": tasks,
        "cal": cal, "rems": rems, "store": store, "knowledge": knowledge, "notifs": notifs,
        "broker": broker, "projects": projects, "cal_sync": cal_sync, "planner": planner,
        "research": research, "routines": routines, "desktop": desktop, "scheduler": scheduler,
    }


def test_knowledge_library_kinds_collections_semantic_dedup_export_and_retention(env) -> None:
    kl: KnowledgeLibraryService = env["knowledge"]
    legacy: KnowledgeNotesService = env["notes"]

    legacy.create_note("local", title="Legacy Lab Note", body="Calibration baseline drift notes.", tags=["ecg"])
    assert kl.import_legacy_notes("local") == 1
    assert kl.import_legacy_notes("local") == 0  # idempotent

    p1 = kl.create_item(
        "local",
        title="Ultra-Low-Power Wearable ECG Sensor Architecture",
        kind="paper",
        content="Reduces motion artifact and baseline wander for outpatient arrhythmia screening.",
        url="https://arxiv.org/abs/2601.0001?utm_source=feed",
        origin="arxiv",
        topic="Medical Devices",
        tags=["ECG", "Wearables"],
    )
    # Duplicate detection normalizes tracking params
    with pytest.raises(KnowledgeDuplicateError):
        kl.create_item("local", title="Duplicate URL", kind="link", url="https://arxiv.org/abs/2601.0001")

    # Merge on duplicate preserves existing record and updates notes/tags
    merged = kl.create_item(
        "local",
        title="Duplicate URL",
        kind="paper",
        url="https://arxiv.org/abs/2601.0001",
        user_notes="Verified key benchmark",
        tags=["cardiology"],
        on_duplicate="merge",
    )
    assert merged["id"] == p1["id"]
    assert "cardiology" in merged["tags"]

    col = kl.create_collection("local", name="Wearable Sensing")
    assert kl.set_collection_membership("local", col["id"], p1["id"], member=True)

    # Semantic retrieval matches conceptually related terms even without exact phrase
    hits = kl.list_items("local", query="arrhythmia wearable screening")
    assert len(hits) >= 1 and hits[0]["id"] == p1["id"]
    assert len(kl.list_items("local", collection_id=col["id"])) == 1

    # Export JSON, CSV, Markdown
    for fmt, mime in (("json", "application/json"), ("csv", "text/csv"), ("markdown", "text/markdown")):
        data, ctype, _ = kl.export_items("local", fmt=fmt)
        assert ctype == mime and b"ECG" in data

    # Retention purge removes expired items only
    old_item = kl.create_item("local", title="Ephemeral snippet", kind="opportunity", retention_days=1)
    with env["db"].connect() as conn:
        old_dt = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
        conn.execute("UPDATE knowledge_items SET created_at = ? WHERE id = ?", (old_dt, old_item["id"]))
    assert kl.purge_expired("local") == 1
    assert kl.get_item("local", old_item["id"]) is None
    assert kl.get_item("local", p1["id"]) is not None


def test_projects_milestones_decisions_and_explained_suggestions_without_auto_assign(env) -> None:
    kl: KnowledgeLibraryService = env["knowledge"]
    ps: ProjectService = env["projects"]
    tasks: WorkspaceTasksService = env["tasks"]

    proj = ps.create_project(
        "local",
        name="Clinical ECG Edge Prototype",
        description="Build a wearable ECG denoising & arrhythmia detection device.",
        goals=["Keep power below 15mW", "Validate sensitivity on PhysioNet"],
        priority="high",
        stage="planning",
    )
    ms = ps.add_milestone("local", proj["id"], title="Hardware Analog Front-End Complete")
    t1 = tasks.create_task("local", title="Test AFE noise floor", project_id=proj["id"])
    assert ps.assign_task_to_milestone("local", str(t1["id"]), ms["id"])
    dec = ps.add_decision("local", proj["id"], title="Use ADS1293 AFE", rationale="Lower quiescent current.")
    assert dec["title"] == "Use ADS1293 AFE"

    item = kl.create_item(
        "local",
        title="Real-time ECG denoising for wearable clinical monitors",
        kind="article",
        content="Evaluates wearable ECG filtering pipelines on PhysioNet.",
        origin="manual",
    )
    suggestions = ps.suggest_links_for_item("local", item["id"], threshold=0.05)
    assert len(suggestions) == 1
    assert "Shares key terms" in suggestions[0]["reason"]

    # Must stay suggested (not auto-accepted!) until owner approves
    detail_before = ps.get_project("local", proj["id"])
    assert detail_before["linked_knowledge"] == []
    assert len(detail_before["suggested_knowledge"]) == 1

    ps.decide_link("local", suggestions[0]["id"], accept=True)
    ps.update_milestone("local", ms["id"], status="done")
    detail_after = ps.get_project("local", proj["id"])
    assert len(detail_after["linked_knowledge"]) == 1
    assert detail_after["progress"]["milestones_done"] == 1
    assert any(h["action"] == "knowledge_linked" for h in detail_after["history"])


def test_planner_never_overwrites_commitments_and_calendar_sync_errors(env) -> None:
    cal: CalendarEventsService = env["cal"]
    tasks: WorkspaceTasksService = env["tasks"]
    planner: PlannerService = env["planner"]
    broker: PermissionBroker = env["broker"]
    creds: InMemoryCredentialStore = env["creds"]

    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date()
    busy_start = datetime.combine(tomorrow, datetime.min.time(), tzinfo=timezone.utc).replace(hour=9, minute=0)
    busy_end = busy_start.replace(hour=12, minute=0)
    existing = cal.create_event(
        "local", title="Hospital Clinic Meeting", description="Fixed", starts_at=busy_start, ends_at=busy_end, timezone_name="UTC"
    )
    tasks.create_task("local", title="Write FDA 510k Draft", priority="high", due_at=busy_start)

    plan = planner.plan_day("local", tomorrow, block_minutes=60)
    assert plan["proposal"] is not None
    # Proposed focus block must start at/after 12:00, never overlapping 09:00-12:00
    block_start = datetime.fromisoformat(plan["blocks"][0]["starts_at"])
    assert block_start >= busy_end

    # Even before approval, event does not exist yet
    assert len(cal.list_events("local", start=busy_start - timedelta(hours=1), end=busy_start + timedelta(days=1))) == 1
    approved = broker.approve("local", plan["proposal"]["id"])
    assert approved["status"] == "executed"
    assert cal.get_event("local", str(existing["id"])) is not None

    # External Calendar Sync: unauthenticated cannot fake connected; mock pull, 401 expiry, network failure
    def gcal_handler(state: dict[str, str]):
        def handler(req: httpx.Request) -> httpx.Response:
            if state["mode"] == "401":
                return httpx.Response(401, json={"error": {"message": "Expired"}})
            if state["mode"] == "neterr":
                raise httpx.ConnectError("offline", request=req)
            if "/calendars/primary/events" in str(req.url) and req.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "gcal_1",
                                "summary": "External Review Board",
                                "start": {"dateTime": (busy_start + timedelta(days=2)).isoformat(), "timeZone": "UTC"},
                                "end": {"dateTime": (busy_start + timedelta(days=2, hours=1)).isoformat(), "timeZone": "UTC"},
                            }
                        ]
                    },
                )
            if "/calendars/primary" in str(req.url):
                return httpx.Response(200, json={"id": "primary", "summary": "Owner Calendar"})
            return httpx.Response(404)
        return httpx.MockTransport(handler)

    mode = {"mode": "ok"}
    sync = CalendarSyncService(env["db"], cal, creds, transport=gcal_handler(mode))
    assert sync.status("local")["status"] == "not_connected"

    mode["mode"] = "401"
    with pytest.raises(CalendarProviderError):
        sync.connect("local", access_token="bad_tok")
    assert sync.status("local")["status"] == "error"

    mode["mode"] = "ok"
    st = sync.connect("local", access_token="good_tok")
    assert st["status"] == "connected"
    pulled = sync.pull("local")
    assert pulled["created"] == 1

    # Network failure reported truthfully
    mode["mode"] = "neterr"
    with pytest.raises(CalendarProviderError, match="network"):
        sync.pull("local")
    assert "network" in sync.status("local")["last_error"].lower()


def test_routines_scheduler_persistence_and_idempotency(env) -> None:
    routines: RoutineService = env["routines"]
    scheduler: UnifiedScheduler = env["scheduler"]

    items = routines.list_routines("local")
    morning = next(r for r in items if r["kind"] == "morning_briefing")
    updated = routines.update_routine("local", morning["id"], time_of_day="07:30", enabled=True)
    assert updated["time_of_day"] == "07:30"

    # Identical run_key prevents duplicate routine runs
    r1 = routines.run_now("local", morning["id"], run_key="sched:2026-12-06")
    r2 = routines.run_now("local", morning["id"], run_key="sched:2026-12-06")
    assert r1["duplicate_skipped"] is False
    assert r2["duplicate_skipped"] is True

    # Unified scheduler runs jobs and persists status in SQLite across new service instance
    with env["db"].connect() as conn:
        conn.execute(
            "UPDATE routines SET next_run_at = ? WHERE id = ?",
            ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), morning["id"]),
        )
    summary = scheduler.tick_once()
    assert summary["personal_routines"]["processed"] >= 1
    fresh_scheduler = UnifiedScheduler(
        env["db"], EventBroker(), "local", reminders=env["rems"], notifications=env["notifs"],
        routines=routines, permissions=env["broker"],
    )
    assert len(fresh_scheduler.status()) == 4


def test_research_trends_comparison_and_api_failure(env) -> None:
    arxiv_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/abs/2612.1001v1</id>
        <published>2026-12-02T00:00:00Z</published>
        <title>Edge AI for Wearable Medical Device Monitoring</title>
        <summary>Low latency calibration and generalization benchmark showing an open validation gap in clinical AI wearables.</summary>
        <link rel="alternate" href="http://arxiv.org/abs/2612.1001v1"/>
        <category term="cs.LG"/>
      </entry>
      <entry>
        <id>http://arxiv.org/abs/2612.1002v1</id>
        <published>2026-12-03T00:00:00Z</published>
        <title>Point-of-Care Diagnostic Biosensor Calibration</title>
        <summary>Addresses sensor drift bottleneck and FDA 510k clinical workflow product opportunity.</summary>
        <link rel="alternate" href="http://arxiv.org/abs/2612.1002v1"/>
      </entry>
    </feed>"""

    def handler(req: httpx.Request) -> httpx.Response:
        if "fail" in str(req.url):
            return httpx.Response(503, text="Upstream down")
        return httpx.Response(200, text=arxiv_xml)

    research = ResearchAndTrendsService(
        env["db"], env["knowledge"], env["projects"], env["notifs"], transport=httpx.MockTransport(handler)
    )
    src = research.add_source("local", kind="arxiv", label="Clinical Wearables", target="all:wearable", topic="Medical Devices")
    res = research.fetch_source("local", src["id"])
    assert res["status"] == "succeeded" and res["added"] == 2

    bad_src = research.add_source("local", kind="rss", label="Broken Feed", target="https://fail.example/rss")
    bad_res = research.fetch_source("local", bad_src["id"])
    assert bad_res["status"] == "failed"

    trends = research.analyze_trends("local")
    assert "facts" in trends and "interpretation" in trends
    assert trends["facts"]["knowledge_items_analyzed"] >= 2
    assert any(s["category"] in {"medical_devices", "ai_healthcare", "research_gaps"} for s in trends["signals"])

    comp = research.compare_directions("local", topic="wearable calibration")
    assert len(comp["directions"]) >= 1
    assert "evidence" in comp["directions"][0]["facts"]


def test_permission_broker_lifecycle_and_backup_restore(env) -> None:
    broker: PermissionBroker = env["broker"]
    desktop: DesktopAndVoiceService = env["desktop"]
    kl: KnowledgeLibraryService = env["knowledge"]

    broker.register("flaky.op", lambda _o, _p: (_ for _ in ()).throw(RuntimeError("boom")))
    req_fail = broker.request("local", action_type="flaky.op", summary="Test fail", payload={"a": 1})
    failed = broker.approve("local", req_fail["id"])
    assert failed["status"] == "failed" and "boom" in failed["result"]["error"]

    # Revoke blocks later approval
    req_rev = broker.request("local", action_type="flaky.op", summary="Revoke me", payload={"a": 2})
    broker.revoke("local", req_rev["id"])
    with pytest.raises(PermissionError_, match="revoked"):
        broker.approve("local", req_rev["id"])

    # Backup and restore round-trip
    saved = kl.create_item("local", title="Critical Research Finding Before Backup", kind="decision")
    backup = desktop.backup_database("unit")
    assert backup["integrity"] == "ok"

    assert kl.delete_item("local", saved["id"])
    assert kl.get_item("local", saved["id"]) is None

    restored = desktop.restore_database(backup["name"])
    assert restored["status"] == "restored"
    assert kl.get_item("local", saved["id"]) is not None
