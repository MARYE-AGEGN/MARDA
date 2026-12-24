import sqlite3
from pathlib import Path

import pytest

from backend.core.config import Settings
from backend.database.connection import Database, DatabaseInitializationError


def create_settings(tmp_path) -> Settings:
    return Settings(
        project_root=tmp_path,
        data_dir=tmp_path / "app-data",
    )


def test_initialization_creates_sqlite_schema_and_is_ready(tmp_path) -> None:
    database = Database(create_settings(tmp_path))

    database.initialize()

    assert database.check()
    with database.connect() as connection:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        versions = connection.execute(
            "SELECT version FROM schema_migrations"
        ).fetchall()

    assert {
        "conversations",
        "messages",
        "memories",
        "user_preferences",
        "tasks",
        "task_events",
        "scheduled_jobs",
        "connected_accounts",
        "permissions",
        "approvals",
        "audit_events",
        "legacy_mysql_imports",
        "knowledge_notes",
        "knowledge_note_tags",
        "workspace_tasks",
        "workspace_projects",
        "workspace_task_categories",
        "workspace_task_category_assignments",
        "workspace_task_dependencies",
        "workspace_task_history",
        "workspace_calendar_events",
        "workspace_reminders",
        "workspace_reminder_history",
        "social_drafts",
        "social_draft_approvals",
        "social_oauth_apps",
        "social_account_capabilities",
        "social_sync_runs",
        "social_draft_versions",
        "social_posts",
        "social_scheduled_posts",
        "social_conversations",
        "social_inbox_items",
        "social_response_drafts",
        "social_post_metrics",
        "social_analytics_snapshots",
        "social_notifications",
        "social_notification_preferences",
        "social_audience_insights",
        "social_automation_policies",
        "social_reports",
        "social_owner_profile",
        "knowledge_items",
        "knowledge_item_tags",
        "knowledge_collections",
        "knowledge_collection_items",
        "project_milestones",
        "project_decisions",
        "project_knowledge_links",
        "project_history",
        "calendar_connections",
        "calendar_sync_log",
        "planner_proposals",
        "routines",
        "routine_runs",
        "app_notifications",
        "permission_requests",
        "permission_audit",
        "research_sources",
        "trend_reports",
        "scheduler_jobs",
        "system_settings",
        "ai_usage_ledger",
        "knowledge_items_fts",
        "social_inbox_fts",
        "messages_fts",
        "scheduler_job_history",
        "notification_app_rules",
        "notification_listener_state",
        "voice_command_logs",
        "voice_acceptance_runs",
        "agent_conversation_turns",
        "media_registry",
        "agent_conversations",
        "long_term_memories",
        "tool_execution_audit",
        "laptop_activity_events",
        "security_alerts",
        "security_integrity_baselines",
        "security_guard_settings",
        "video_studio_projects",
    }.issubset(tables)
    assert [row["version"] for row in versions] == [
        "001_initial_schema",
        "002_knowledge_notes",
        "003_workspace_tasks",
        "004_productivity_core",
        "005_productivity_recurrence_and_events",
        "006_reminders",
        "007_social_foundation",
        "008_social_media_module",
        "009_personal_intelligence",
        "010_ai_usage_and_fts5",
        "011_scheduler_and_security_hardening",
        "012_windows_notifications",
        "013_voice_sessions",
        "014_gemini_agent_memory",
        "015_reliability_media_memory",
        "016_phase_f_social_platforms",
        "017_command_notch_utilities",
        "018_screen_time_and_files",
        "019_companies_customer_desk",
        "020_security_guard_and_activity",
        "021_video_studio",
    ]


def test_initialization_applies_custom_migration_once(tmp_path) -> None:
    settings = create_settings(tmp_path)
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    migration = migrations / "001_example.sql"
    migration.write_text(
        "CREATE TABLE example (id INTEGER PRIMARY KEY);",
        encoding="utf-8",
    )
    database = Database(settings, migrations_dir=migrations)

    database.initialize()
    database.initialize()

    with database.connect() as connection:
        count = connection.execute(
            """
            SELECT COUNT(*) AS count
            FROM schema_migrations
            WHERE version = '001_example'
            """
        ).fetchone()["count"]
    assert count == 1


def test_knowledge_migration_preserves_existing_database_rows(tmp_path) -> None:
    settings = create_settings(tmp_path)
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    project_migrations = (
        Path(__file__).resolve().parents[2]
        / "backend"
        / "database"
        / "migrations"
    )
    (migrations / "001_initial_schema.sql").write_text(
        (project_migrations / "001_initial_schema.sql").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    first_database = Database(settings, migrations_dir=migrations)
    first_database.initialize()
    with first_database.connect() as connection:
        connection.execute(
            "INSERT INTO conversations (id, title) VALUES (?, ?)",
            ("existing-conversation", "Before notes migration"),
        )

    (migrations / "002_knowledge_notes.sql").write_text(
        (project_migrations / "002_knowledge_notes.sql").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    upgraded_database = Database(settings, migrations_dir=migrations)
    upgraded_database.initialize()
    with upgraded_database.connect() as connection:
        title = connection.execute(
            "SELECT title FROM conversations WHERE id = ?",
            ("existing-conversation",),
        ).fetchone()["title"]
        migration_versions = [
            row["version"]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
    assert title == "Before notes migration"
    assert migration_versions == ["001_initial_schema", "002_knowledge_notes"]


def test_productivity_migration_preserves_existing_data(tmp_path) -> None:
    settings = create_settings(tmp_path)
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    project_migrations = (
        Path(__file__).resolve().parents[2]
        / "backend"
        / "database"
        / "migrations"
    )
    for migration_name in ("001_initial_schema.sql", "002_knowledge_notes.sql"):
        (migrations / migration_name).write_text(
            (project_migrations / migration_name).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    first_database = Database(settings, migrations_dir=migrations)
    first_database.initialize()
    with first_database.connect() as connection:
        connection.execute(
            "INSERT INTO conversations (id, title) VALUES (?, ?)",
            ("existing-conversation", "Before task migration"),
        )
        connection.execute(
            """
            INSERT INTO knowledge_notes (id, owner_id, title, body)
            VALUES (?, ?, ?, ?)
            """,
            ("existing-note", "local", "Existing note", "Keep this note."),
        )

    (migrations / "003_workspace_tasks.sql").write_text(
        (project_migrations / "003_workspace_tasks.sql").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    upgraded_database = Database(settings, migrations_dir=migrations)
    upgraded_database.initialize()
    with upgraded_database.connect() as connection:
        connection.execute(
            """
            INSERT INTO workspace_tasks (id, owner_id, title, description)
            VALUES (?, ?, ?, ?)
            """,
            ("existing-task", "local", "Preserve task", "Keep task data."),
        )

    for migration_name in (
        "004_productivity_core.sql",
        "005_productivity_recurrence_and_events.sql",
        "006_reminders.sql",
    ):
        (migrations / migration_name).write_text(
            (project_migrations / migration_name).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    productivity_database = Database(settings, migrations_dir=migrations)
    productivity_database.initialize()

    with productivity_database.connect() as connection:
        conversation = connection.execute(
            "SELECT title FROM conversations WHERE id = ?",
            ("existing-conversation",),
        ).fetchone()["title"]
        note = connection.execute(
            "SELECT body FROM knowledge_notes WHERE id = ?",
            ("existing-note",),
        ).fetchone()["body"]
        migration_versions = [
            row["version"]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
        workspace_task_table = connection.execute(
            """
            SELECT COUNT(*) AS count
            FROM sqlite_master
            WHERE type = 'table' AND name = 'workspace_tasks'
            """
        ).fetchone()["count"]
        task = connection.execute(
            """
            SELECT title, progress, project_id, parent_task_id
            FROM workspace_tasks WHERE id = ?
            """,
            ("existing-task",),
        ).fetchone()
        recurrence_fields = connection.execute(
            """
            SELECT recurrence_rule, recurrence_timezone,
                   recurrence_parent_id, recurrence_next_task_id
            FROM workspace_tasks WHERE id = ?
            """,
            ("existing-task",),
        ).fetchone()
        projects_table = connection.execute(
            """
            SELECT COUNT(*) AS count
            FROM sqlite_master
            WHERE type = 'table' AND name = 'workspace_projects'
            """
        ).fetchone()["count"]
    assert conversation == "Before task migration"
    assert note == "Keep this note."
    assert workspace_task_table == 1
    assert dict(task) == {
        "title": "Preserve task",
        "progress": 0,
        "project_id": None,
        "parent_task_id": None,
    }
    assert dict(recurrence_fields) == {
        "recurrence_rule": None,
        "recurrence_timezone": None,
        "recurrence_parent_id": None,
        "recurrence_next_task_id": None,
    }
    assert projects_table == 1
    assert migration_versions == [
        "001_initial_schema",
        "002_knowledge_notes",
        "003_workspace_tasks",
        "004_productivity_core",
        "005_productivity_recurrence_and_events",
        "006_reminders",
    ]


def test_failed_migration_rolls_back_its_schema_changes(tmp_path) -> None:
    settings = create_settings(tmp_path)
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_broken.sql").write_text(
        "CREATE TABLE partial (id INTEGER PRIMARY KEY);"
        "INVALID SQL;",
        encoding="utf-8",
    )
    database = Database(settings, migrations_dir=migrations)

    with pytest.raises(DatabaseInitializationError):
        database.initialize()

    assert not database.initialized
    with sqlite3.connect(settings.database_path) as connection:
        result = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'partial'"
        ).fetchone()
    assert result is None


def test_foreign_keys_are_enabled_for_each_connection(tmp_path) -> None:
    database = Database(create_settings(tmp_path))
    database.initialize()

    with database.connect() as connection:
        enabled = connection.execute("PRAGMA foreign_keys").fetchone()[0]

    assert enabled == 1


def test_readiness_does_not_recreate_a_missing_database_file(tmp_path) -> None:
    settings = create_settings(tmp_path)
    database = Database(settings)
    database.initialize()
    settings.database_path.unlink()

    assert not database.check()
    assert not settings.database_path.exists()
