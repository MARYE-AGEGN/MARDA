"""Real measured performance & reliability benchmark for MARDA Phase B.

Measures:
- SQLite FTS5 BM25 search latency at N=200 and N=500 records.
- UnifiedScheduler tick execution latency (normal, locked duplicate prevention, sleep misfire recovery).
- SQLite transactional write throughput (100 commits).
- PermissionBroker mandatory risk classification + request + approve + redacted audit overhead.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.application.calendar_events import CalendarEventsService
from backend.application.events import EventBroker
from backend.application.reminders import ReminderService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.core.config import Settings
from backend.database.connection import Database
from backend.security.credential_store import InMemoryCredentialStore
from backend.security.permissions import PermissionBroker, classify_action_risk
from backend.services.personal.calendar_sync import CalendarSyncService
from backend.services.personal.knowledge import KnowledgeLibraryService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.planner import PlannerService
from backend.services.personal.projects import ProjectService
from backend.services.personal.research_trends import ResearchAndTrendsService
from backend.services.personal.routines import RoutineService
from backend.services.personal.scheduler import UnifiedScheduler
from backend.services.personal.settings_store import SettingsStore


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        settings = Settings(project_root=Path.cwd(), data_dir=tmp_path, log_level="WARNING")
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
        routines = RoutineService(db, settings_store, notifs, tasks, events, projects, kl, planner, research)
        scheduler = UnifiedScheduler(
            db, broker, "local", reminders=rems, notifications=notifs, routines=routines, permissions=perms
        )

        topics = ["cardiology", "telemetry", "sensors", "scheduling", "security", "sqlite", "robotics", "biology"]

        def seed_to(target_count: int, existing: int) -> None:
            for idx in range(existing, target_count):
                t = topics[idx % len(topics)]
                kl.create_item(
                    "local",
                    kind="article",
                    title=f"{t.capitalize()} Reference Paper r{idx * 37 + 3} batch{idx}",
                    content=f"Empirical dataset alpha{idx} beta{idx * 11} measuring {t} latency and precision metric{idx}.",
                    url=f"https://example.org/bench/{t}/{idx}",
                    topic=t,
                )

        # 1. Knowledge search latency at N=200 and N=500
        seed_to(199, 0)
        target_item = kl.create_item(
            "local",
            kind="paper",
            title="Wearable Cardiac Telemetry SQLite Benchmark",
            content="Adaptive Kalman filter benchmarks on wearable ECG telemetry hardware.",
            topic="cardiology",
        )
        t_s200 = time.perf_counter()
        hits200 = kl.list_items("local", query="Wearable Cardiac Telemetry", limit=5)
        fts_200_ms = round((time.perf_counter() - t_s200) * 1000.0, 3)

        seed_to(500, 200)
        t_s500 = time.perf_counter()
        hits500 = kl.list_items("local", query="Wearable Cardiac Telemetry", limit=5)
        fts_500_ms = round((time.perf_counter() - t_s500) * 1000.0, 3)

        # 2. Transaction performance (100 SQLite BEGIN IMMEDIATE writes)
        t_tx = time.perf_counter()
        with db.connect() as conn:
            for idx in range(100):
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO app_notifications (id, owner_id, source, title, event_key) VALUES (?, 'local', 'bench', ?, ?)",
                    (f"n-tx-{idx}", f"Notification {idx}", f"bench-tx-{idx}"),
                )
                conn.commit()
        tx_100_ms = round((time.perf_counter() - t_tx) * 1000.0, 3)

        # 3. Scheduler execution, duplicate lock rejection, & missed sleep recovery latency
        t_tick = time.perf_counter()
        scheduler.tick_once(now=datetime.now(timezone.utc))
        tick_ms = round((time.perf_counter() - t_tick) * 1000.0, 3)

        # Simulate lock held -> duplicate prevention overhead
        with db.connect() as conn:
            conn.execute(
                "UPDATE scheduler_jobs SET locked_until = '2099-01-01T00:00:00+00:00', lock_owner = 'pid:other' WHERE name = 'reminders'"
            )
            conn.commit()
        t_dup = time.perf_counter()
        dup_res = scheduler.tick_once(now=datetime.now(timezone.utc))
        dup_prevent_ms = round((time.perf_counter() - t_dup) * 1000.0, 3)
        scheduler.recover_on_startup()

        # Missed-job sleep recovery latency
        morning = next(r for r in routines.list_routines("local") if r["kind"] == "morning_briefing")
        old_sched = datetime(2026, 12, 6, 8, 0, tzinfo=timezone.utc)
        with db.connect() as conn:
            conn.execute("UPDATE routines SET next_run_at = ? WHERE id = ?", (old_sched.isoformat(), morning["id"]))
            conn.commit()
        t_rec = time.perf_counter()
        scheduler.tick_once(now=old_sched + timedelta(hours=5))
        recovery_ms = round((time.perf_counter() - t_rec) * 1000.0, 3)

        # 4. Permission classification & request/approve/audit overhead
        perms.register("task.create", lambda _o, p: {"created": p.get("title", "")})
        t_cls = time.perf_counter()
        for idx in range(50):
            classify_action_risk("email.send", {"to": f"user{idx}@new.org", "api_key": "AIzaSecret123456"}, "Send")
        classify_50_ms = round((time.perf_counter() - t_cls) * 1000.0, 3)

        t_perm = time.perf_counter()
        req = perms.request("local", action_type="task.create", summary="Bench task", payload={"title": "Bench"}, risk="low")
        done = perms.approve("local", req["id"], expected_content_hash=req["content_hash"])
        perm_lifecycle_ms = round((time.perf_counter() - t_perm) * 1000.0, 3)

        print(
            json.dumps(
                {
                    "search_latency": {
                        "fts5_bm25_200_items_ms": fts_200_ms,
                        "top_hit_matches_target_200": bool(hits200 and hits200[0]["id"] == target_item["id"]),
                        "fts5_bm25_500_items_ms": fts_500_ms,
                        "top_hit_matches_target_500": bool(hits500 and hits500[0]["id"] == target_item["id"]),
                    },
                    "database_transactions": {
                        "commits_100_ms": tx_100_ms,
                        "avg_commit_ms": round(tx_100_ms / 100.0, 3),
                    },
                    "scheduler_performance": {
                        "full_4_job_tick_ms": tick_ms,
                        "duplicate_lock_prevention_tick_ms": dup_prevent_ms,
                        "reminders_skip_reason": dup_res["reminders"].get("reason", ""),
                        "sleep_misfire_recovery_tick_ms": recovery_ms,
                        "misfires_recorded": len(scheduler.misfires()),
                    },
                    "permission_overhead": {
                        "classify_50_actions_ms": classify_50_ms,
                        "classify_per_action_ms": round(classify_50_ms / 50.0, 4),
                        "request_approve_audit_lifecycle_ms": perm_lifecycle_ms,
                        "executed_status": done["status"] if done else "error",
                    },
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
