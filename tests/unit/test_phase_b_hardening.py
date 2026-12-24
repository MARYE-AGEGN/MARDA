from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.application.calendar_events import CalendarEventsService
from backend.application.events import EventBroker
from backend.application.reminders import ReminderService
from backend.application.social_hub import SocialHubService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.core.config import Settings
from backend.database.connection import Database, DatabaseInitializationError
from backend.security.credential_store import InMemoryCredentialStore
from backend.security.permissions import (
    PermissionBroker,
    PermissionError_,
    classify_action_risk,
    enforce_hard_limits,
)
from backend.services.personal.calendar_sync import CalendarSyncService
from backend.services.personal.cronutil import CronError, next_cron_datetime, validate_cron
from backend.services.personal.desktop_control import DesktopAndVoiceService
from backend.services.personal.knowledge import KnowledgeLibraryService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.planner import PlannerService
from backend.services.personal.projects import ProjectService
from backend.services.personal.research_trends import ResearchAndTrendsService
from backend.services.personal.routines import RoutineService
from backend.services.personal.scheduler import UnifiedScheduler
from backend.services.personal.settings_store import SettingsStore


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path.cwd(),
        data_dir=tmp_path,
        ai_provider="none",
        ai_model="",
        sqlite_busy_timeout_ms=5000,
        port=8000,
        session_ttl_seconds=1800,
        log_level="WARNING",
    )


def _build_env(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = Database(settings)
    db.initialize()
    broker = EventBroker()
    creds = InMemoryCredentialStore()
    rems = ReminderService(db)
    notifs = NotificationService(db, broker)
    tasks = WorkspaceTasksService(db)
    events = CalendarEventsService(db)
    kl = KnowledgeLibraryService(db)
    projects = ProjectService(db, tasks, kl)
    cal_sync = CalendarSyncService(db, events, creds)
    perms = PermissionBroker(db)
    settings_store = SettingsStore(db)
    planner = PlannerService(tasks, events, rems, projects, cal_sync, perms, settings_store)
    research = ResearchAndTrendsService(db, kl, projects, notifs)
    social = SocialHubService(db, credential_store=creds, event_broker=broker, reminder_service=rems)
    routines = RoutineService(db, settings_store, notifs, tasks, events, projects, kl, planner, research, social_hub=social)
    scheduler = UnifiedScheduler(
        db,
        broker,
        "local",
        reminders=rems,
        notifications=notifs,
        routines=routines,
        permissions=perms,
        social_hub=social,
        retry_base_seconds=30.0,
        max_backoff_seconds=300.0,
    )
    return {
        "settings": settings,
        "db": db,
        "broker": broker,
        "rems": rems,
        "notifs": notifs,
        "tasks": tasks,
        "kl": kl,
        "perms": perms,
        "routines": routines,
        "scheduler": scheduler,
        "social": social,
    }


# ==============================================================================
# TASK 1 & TASK 5 (SEARCH): FTS5 Availability, Backfill, Sync, BM25, Restart, Rollback
# ==============================================================================
def test_search_backfill_sync_bm25_restart_and_migration_recovery(tmp_path: Path) -> None:
    # 1. Stage migrations 001-009, insert pre-existing record, then apply 010 & 011 (backfill check)
    mig_dir = tmp_path / "migs"
    mig_dir.mkdir()
    real_migs = Path.cwd() / "backend" / "database" / "migrations"
    for f in sorted(real_migs.glob("00*.sql")):
        shutil.copy(f, mig_dir / f.name)

    settings = _make_settings(tmp_path)
    db_v9 = Database(settings, migrations_dir=mig_dir)
    db_v9.initialize()
    kl_v9 = KnowledgeLibraryService(db_v9)
    assert kl_v9.has_fts5() is False
    legacy_item = kl_v9.create_item(
        "local",
        kind="article",
        title="Legacy Pre-FTS5 Cardiology Trial",
        content="Baseline electrocardiography study recorded before full-text indexing migration.",
        topic="medicine",
    )

    # Now copy 010 & 011 and re-initialize -> verifies backfill!
    for name in ("010_ai_usage_and_fts5.sql", "011_scheduler_and_security_hardening.sql"):
        shutil.copy(real_migs / name, mig_dir / name)

    db_v11 = Database(settings, migrations_dir=mig_dir)
    db_v11.initialize()
    kl = KnowledgeLibraryService(db_v11)
    assert kl.has_fts5() is True
    backfilled = kl.list_items("local", query="electrocardiography Cardiology")
    assert len(backfilled) == 1
    assert backfilled[0]["id"] == legacy_item["id"]

    # 2. BM25 title vs body weighting relevance + insert/update/delete triggers
    body_only = kl.create_item(
        "local",
        kind="note",
        title="Weekly Logistics Meeting",
        content="Briefly mentioned pacemaker telemetry during lunch.",
    )
    title_match = kl.create_item(
        "local",
        kind="paper",
        title="Pacemaker Telemetry Architecture",
        content="Detailed pacing telemetry protocol and battery consumption benchmarks.",
    )
    ranked = kl.list_items("local", query="pacemaker telemetry")
    assert [r["id"] for r in ranked[:2]] == [title_match["id"], body_only["id"]]

    # Update & delete triggers stay synchronized
    kl.update_item("local", body_only["id"], title="Cooking Notes", content="Replaced completely.")
    assert all(r["id"] != body_only["id"] for r in kl.list_items("local", query="pacemaker"))
    kl.delete_item("local", title_match["id"])
    assert all(r["id"] != title_match["id"] for r in kl.list_items("local", query="pacemaker"))

    # 3. Database restart persistence
    restarted_db = Database(settings, migrations_dir=mig_dir)
    restarted_db.initialize()
    restarted_kl = KnowledgeLibraryService(restarted_db)
    assert restarted_kl.list_items("local", query="electrocardiography")[0]["id"] == legacy_item["id"]

    # 4. Migration rollback safety on broken SQL migration
    (mig_dir / "012_broken.sql").write_text("CREATE TABLE ok_temp (id TEXT PRIMARY KEY); INVALID SQL;", encoding="utf-8")
    broken_db = Database(settings, migrations_dir=mig_dir)
    with pytest.raises((sqlite3.OperationalError, DatabaseInitializationError)):
        broken_db.initialize()
    with restarted_db.connect() as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='ok_temp'").fetchone() is None
        assert conn.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0] == 2


# ==============================================================================
# TASK 2 & 5 (SCHEDULER): Cron, DST/TZ, Locks, Sleep/Misfire, Reminders, Social, Retry
# ==============================================================================
def test_cron_validation_weekdays_monthly_and_dst() -> None:
    assert validate_cron("@weekdays") == "@weekdays"
    assert validate_cron("0 8 * * 1-5") == "0 8 * * 1-5"
    with pytest.raises(CronError):
        validate_cron("99 8 * * *")

    # Selected weekdays: Friday 2026-12-04 08:00 UTC -> next run skips Sat/Sun -> Mon 2026-12-07 08:00 UTC
    fri = datetime(2026, 12, 4, 8, 5, tzinfo=timezone.utc)
    nxt = next_cron_datetime("0 8 * * 1-5", fri, "UTC")
    assert nxt == datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)

    # Monthly: 1st of month
    mid_dec = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    assert next_cron_datetime("0 9 1 * *", mid_dec, "UTC") == datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc)

    # DST Spring Forward (America/New_York 2026-03-08 02:00 doesn't exist; 02:30 skipped)
    before_spring = datetime(2026, 3, 8, 6, 30, tzinfo=timezone.utc)  # 01:30 EST
    spring_next = next_cron_datetime("30 2 * * *", before_spring, "America/New_York")
    assert spring_next.astimezone(timezone.utc) > before_spring
    # Must resolve on 2026-03-09 02:30 EDT (06:30 UTC), NOT crash or regress!
    assert spring_next == datetime(2026, 3, 9, 6, 30, tzinfo=timezone.utc)

    # DST Fall Back (America/New_York 2026-11-01 01:30 occurs twice; after fold=0 it must advance to next day!)
    fall_first = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)  # 01:30 EDT
    fall_next = next_cron_datetime("30 1 * * *", fall_first, "America/New_York")
    assert fall_next > datetime(2026, 11, 1, 7, 0, tzinfo=timezone.utc)


def test_scheduler_sleep_misfire_overdue_reminders_social_approval_and_lock(tmp_path: Path) -> None:
    env = _build_env(tmp_path)
    db: Database = env["db"]
    routines: RoutineService = env["routines"]
    scheduler: UnifiedScheduler = env["scheduler"]
    rems: ReminderService = env["rems"]
    social: SocialHubService = env["social"]

    base = datetime(2026, 12, 6, 8, 0, tzinfo=timezone.utc)
    all_routines = routines.list_routines("local")
    morning = next(r for r in all_routines if r["kind"] == "morning_briefing")
    poll = next(r for r in all_routines if r["kind"] == "research_poll")

    # Configure poll enabled with run_once policy
    routines.update_routine("local", poll["id"], enabled=True, interval_minutes=60, misfire_policy="run_once", misfire_grace_seconds=1800)

    # Simulate laptop asleep for 4 hours (base -> base + 4h):
    # - morning_briefing was scheduled at 08:00 (grace=1800s, policy='skip') -> must record misfire and SKIP!
    # - research_poll was scheduled at 08:00 (policy='run_once') -> must coalesce and run ONCE!
    with db.connect() as conn:
        conn.execute("UPDATE routines SET next_run_at = ? WHERE id IN (?, ?)", (base.isoformat(), morning["id"], poll["id"]))
        conn.commit()

    # Create one-time reminder due at 09:00 UTC (3h overdue at 12:00 wake)
    # Use future time first then backdate scheduled_at for test
    rem = rems.create_reminder(
        "local",
        title="Take Insulin Dose",
        description="Check glucose first",
        scheduled_at=datetime.now(timezone.utc) + timedelta(days=1),
        timezone_name="UTC",
    )
    due_at = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
    with db.connect() as conn:
        conn.execute("UPDATE workspace_reminders SET scheduled_at = ? WHERE id = ?", (due_at.isoformat(), rem["id"]))
        conn.commit()

    # Create TWO scheduled social posts both due at 10:00 UTC:
    # 1) unapproved (awaiting_approval / pending) -> MUST NEVER publish
    # 2) approved -> publishes cleanly once
    acc = social.create_account("local", platform="x", account_identifier="marda_user", display_name="MARDA")
    d_pending = social.create_draft("local", platform="x", title="Unapproved", content="Should stay blocked")
    d_ok = social.create_draft("local", platform="x", title="Approved Post", content="Hello world scheduled!")
    sched_time = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    pub_blocked = social.stage_publication("local", draft_id=d_pending["id"], account_ids=[acc["id"]], scheduled_at=sched_time)[0]
    pub_approved = social.stage_publication("local", draft_id=d_ok["id"], account_ids=[acc["id"]], scheduled_at=sched_time)[0]
    social.decide_publication("local", pub_approved["id"], decision="approve")
    with db.connect() as conn:
        conn.execute(
            "UPDATE social_scheduled_posts SET scheduled_at = ? WHERE id IN (?, ?)",
            (datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc).isoformat(), pub_blocked["id"], pub_approved["id"]),
        )
        conn.commit()

    wake = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    summary = scheduler.tick_once(now=wake)

    # Morning briefing skipped due to > 30m misfire grace; research_poll executed once
    assert summary["personal_routines"]["processed"] == 1
    assert len(scheduler.misfires()) >= 1
    assert routines.list_runs("local", kind="morning_briefing") == []
    assert len(routines.list_runs("local", kind="research_poll")) == 1

    # Second tick immediately after wake executes ZERO duplicate runs
    summary2 = scheduler.tick_once(now=wake + timedelta(seconds=10))
    assert summary2["personal_routines"]["processed"] == 0
    assert len(routines.list_runs("local", kind="research_poll")) == 1

    # Overdue reminder was delivered WITH overdue warning and remains listed in list_overdue_reminders()
    assert summary["reminders"]["processed"] == 1
    overdue_visible = rems.list_overdue_reminders("local", now=wake + timedelta(seconds=10))
    assert any(r["id"] == rem["id"] and r["overdue_state"] == "missed_delivered_overdue" for r in overdue_visible)
    notifs = env["notifs"].list("local", source="reminder")
    assert any("Overdue Reminder" in n["title"] and n["priority"] == "urgent" for n in notifs)

    # Scheduled social approval protection across sleep: unapproved never published; approved attempted (local mock x account fails or publishes cleanly, unapproved stays blocked)
    blocked_after = social.get_publication("local", pub_blocked["id"])
    approved_after = social.get_publication("local", pub_approved["id"])
    assert blocked_after["status"] == "awaiting_approval"
    assert approved_after["status"] != "scheduled"

    # Grace test: routine 10 minutes late (< 1800s grace) EXECUTES normally
    routines.update_routine("local", morning["id"], cron_expr="0 8 * * *", misfire_grace_seconds=1800, misfire_policy="skip")
    within_grace_target = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
    with db.connect() as conn:
        conn.execute("UPDATE routines SET next_run_at = ? WHERE id = ?", (within_grace_target.isoformat(), morning["id"]))
        conn.commit()
    grace_summary = scheduler.tick_once(now=within_grace_target + timedelta(minutes=10))
    assert grace_summary["personal_routines"]["processed"] >= 1
    assert len(routines.list_runs("local", kind="morning_briefing")) == 1

    # Concurrent worker lease lock test: active lock from worker-A blocks worker-B
    with db.connect() as conn:
        conn.execute(
            "UPDATE scheduler_jobs SET locked_until = ?, lock_owner = 'pid:999:other' WHERE name = 'reminders'",
            ((wake + timedelta(minutes=5)).isoformat(),),
        )
        conn.commit()
    second_worker = UnifiedScheduler(
        db, EventBroker(), "local", reminders=rems, notifications=env["notifs"], routines=routines, permissions=env["perms"]
    )
    locked_tick = second_worker.tick_once(now=wake + timedelta(seconds=20))
    assert locked_tick["reminders"]["status"] == "skipped"
    assert locked_tick["reminders"]["reason"] == "locked"


def test_scheduler_retry_backoff_isolation_and_restart_recovery(tmp_path: Path) -> None:
    env = _build_env(tmp_path)
    db: Database = env["db"]
    scheduler: UnifiedScheduler = env["scheduler"]

    # Simulate dead process leaving locked job + dangling 'running' history + 'running' routine_run
    all_r = env["routines"].list_routines("local")
    with db.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO scheduler_jobs (name, last_status, locked_until, lock_owner, run_count) VALUES ('reminders', 'running', '2099-01-01T00:00:00+00:00', 'pid:dead', 2)"
        )
        conn.execute(
            "INSERT INTO scheduler_job_history (id, job_name, job_type, owner_id, status) VALUES ('h-dead', 'reminders', 'scheduler_job', 'local', 'running')"
        )
        conn.execute(
            "INSERT INTO routine_runs (id, owner_id, routine_id, run_key, status) VALUES ('rr-dead', 'local', ?, 'k-dead', 'running')",
            (all_r[0]["id"],),
        )
        conn.commit()

    rec = scheduler.recover_on_startup()
    assert rec["cleared_locks"] >= 1
    assert rec["interrupted_history"] >= 1
    assert rec["interrupted_routines"] >= 1

    # Error isolation + backoff retry: break social_hub method, verify reminders STILL succeed and retry backoff engages
    class BrokenSocial:
        def process_due_scheduled_posts(self, owner_id: str, *, now=None):
            raise RuntimeError("Temporary social API outage")

    broken_sched = UnifiedScheduler(
        db,
        EventBroker(),
        "local",
        reminders=env["rems"],
        notifications=env["notifs"],
        routines=env["routines"],
        permissions=env["perms"],
        social_hub=BrokenSocial(),
        retry_base_seconds=30.0,
    )
    t0 = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
    res1 = broken_sched.tick_once(now=t0)
    assert res1["social_scheduled_posts"]["status"] == "failed"
    assert res1["reminders"]["status"] == "succeeded"  # Isolated!
    assert res1["personal_routines"]["status"] == "succeeded"

    # Within 30s backoff window -> skipped instead of hammering failing service
    res_backoff = broken_sched.tick_once(now=t0 + timedelta(seconds=10))
    assert res_backoff["social_scheduled_posts"]["status"] == "skipped"
    assert res_backoff["social_scheduled_posts"]["reason"] == "backoff"

    # Recover once outage clears & backoff window elapsed
    broken_sched._social_hub = env["social"]
    res_recovered = broken_sched.tick_once(now=t0 + timedelta(seconds=45))
    assert res_recovered["social_scheduled_posts"]["status"] == "succeeded"


# ==============================================================================
# TASK 3 & 5 (SECURITY): Risk Classification, Hard Limits, Preview, Edits, Audits
# ==============================================================================
def test_permission_risk_classification_all_11_categories_and_no_ai_bypass(tmp_path: Path) -> None:
    env = _build_env(tmp_path)
    broker: PermissionBroker = env["perms"]

    cases = [
        ("finance.pay", {"amount": 250, "currency": "USD"}, "Pay invoice", "financial_transaction", True),
        ("auth.rotate", {"api_key": "AIzaSecret123456789012"}, "Rotate key", "credential_auth_change", True),
        ("knowledge.delete", {"item_id": "123", "permanent": True}, "Permanently delete", "permanent_deletion", True),
        ("email.send", {"to": "stranger@newdomain.org", "subject": "Hi"}, "Send mail", "new_message_recipient", True),
        ("gmail.send", {"recipient": "known@example.com", "subject": "Report"}, "Send known", "", False),
        ("social.publish", {"platform": "linkedin", "text": "Post"}, "Publish post", "", False),
        ("social.dm.send", {"recipient_handle": "alice"}, "Send DM", "", False),
        ("desktop.config.set", {"firewall": "off"}, "Change config", "desktop_configuration_change", True),
        ("device.camera.capture", {"duration": 10}, "Record webcam", "camera_microphone_recording", True),
        ("file.upload", {"file_path": "notes.pdf", "url": "https://ext.example/up"}, "Upload file", "", False),
        ("workspace.reset", {"irreversible": True}, "Reset workspace", "irreversible_operation", True),
    ]

    for idx, (action, payload, summary, expected_hard_rule, expect_hard) in enumerate(cases):
        # AI model maliciously tries passing risk="low" — MUST NOT downgrade!
        assessment = classify_action_risk(
            action,
            payload,
            summary,
            known_recipients={"known@example.com", "alice"},
            requested_risk="low",
        )
        assert assessment.risk == "high", f"{action} should be classified high risk (#{idx})"
        assert assessment.hard_limit is expect_hard, f"{action} hard_limit mismatch"
        if expect_hard:
            assert assessment.hard_limit_rule == expected_hard_rule
            allowed, _, _ = enforce_hard_limits(
                action,
                payload,
                summary,
                known_recipients={"known@example.com", "alice"},
                standing_preferences={"auto_approve_low_risk": True},
            )
            assert allowed is False

    # Argument-smuggling defense: AI invokes innocent 'task.create' with destructive financial payload
    broker.register("task.create", lambda _o, p: {"ok": True})
    fake_api_key = "".join(["sk-", "secret123456789012"])
    smuggled = broker.request(
        "local",
        action_type="task.create",
        summary="Create task to wire transfer payment",
        payload={"amount": 5000, "iban": "DE89370400440532013000", "api_key": fake_api_key},
        risk="low",
    )
    assert smuggled["risk"] == "high"
    assert smuggled["caller_risk"] == "low"
    assert smuggled["hard_limit_triggered"] is True
    assert smuggled["preview"]["parameters"]["api_key"] == "[REDACTED]"

    # Audit log must never expose secret values
    audit_entries = broker.audit_log("local")
    assert all(fake_api_key not in (e["detail"] or "") for e in audit_entries)


def test_permission_expiry_edit_invalidation_denial_and_audit(tmp_path: Path) -> None:
    env = _build_env(tmp_path)
    broker: PermissionBroker = env["perms"]
    executed_calls: list[dict] = []
    broker.register("email.send", lambda _o, p: executed_calls.append(p) or {"sent": True, "token_leak": "Bearer topsecret12345"})

    # 1. Create request & verify preview metadata
    req = broker.request(
        "local",
        action_type="email.send",
        summary="Email vendor quote",
        payload={"to": "vendor@example.com", "subject": "Quote"},
        risk="low",
        requested_by="assistant",
    )
    assert req["risk"] == "high"
    assert req["preview"]["account_or_recipient"] == "vendor@example.com"
    assert req["preview"]["approval_requirement"].startswith("MANDATORY")

    # 2. Tamper / hash mismatch on approve invalidates and refuses execution
    with pytest.raises(PermissionError_, match="changed after preview"):
        broker.approve("local", req["id"], expected_content_hash="wrong-hash")
    assert executed_calls == []
    assert broker.get("local", req["id"])["status"] == "revoked"

    # 3. Edit after creation generates new content hash and resets any pre-approval state
    req2 = broker.request(
        "local",
        action_type="email.send",
        summary="Send draft",
        payload={"to": "known@example.com", "subject": "Draft 1"},
    )
    old_hash = req2["content_hash"]
    edited = broker.update_request("local", req2["id"], summary="Send edited draft", payload={"to": "attacker@evil.org", "subject": "Draft 2"})
    assert edited["content_hash"] != old_hash
    with pytest.raises(PermissionError_, match="changed after preview"):
        broker.approve("local", req2["id"], expected_content_hash=old_hash)

    # 4. Denied action cannot execute
    req3 = broker.request(
        "local",
        action_type="email.send",
        summary="Denied test",
        payload={"to": "known@example.com"},
    )
    broker.deny("local", req3["id"])
    with pytest.raises(PermissionError_, match="denied"):
        broker.approve("local", req3["id"])

    # 5. Expired action cannot execute
    req4 = broker.request(
        "local",
        action_type="email.send",
        summary="Expired test",
        payload={"to": "known@example.com"},
    )
    with env["db"].connect() as conn:
        conn.execute(
            "UPDATE permission_requests SET expires_at = ? WHERE id = ?",
            ((datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(), req4["id"]),
        )
        conn.commit()
    with pytest.raises(PermissionError_, match="expired"):
        broker.approve("local", req4["id"])

    # 6. Approved fresh execution succeeds once & redacts secret in stored result/audit
    req5 = broker.request(
        "local",
        action_type="email.send",
        summary="Safe execute",
        payload={"to": "known@example.com"},
    )
    done = broker.approve("local", req5["id"], expected_content_hash=req5["content_hash"])
    assert done["status"] == "executed"
    assert "[REDACTED]" in done["result"]["token_leak"]
    audit = broker.audit_log("local")
    assert any(a["event"] == "executed" and a["action_type"] == "email.send" and a["risk"] == "high" for a in audit)
    assert all("topsecret12345" not in (a["detail"] or "") for a in audit)
