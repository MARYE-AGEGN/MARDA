import sqlite3
from datetime import datetime

import pymysql
import pytest

from backend.core.config import LegacyMySQLSettings, Settings
from backend.application.social_hub import SocialHubService
from backend.database.connection import Database
from backend.database.mysql_migration import (
    MySQLMigrationError,
    MySQLToSQLiteMigrator,
    backup_existing_sqlite,
)


SOURCE_COLUMNS = {
    "conversations": ("id", "title", "created_at", "updated_at"),
    "messages": ("id", "conversation_id", "role", "content", "created_at"),
    "memories": ("id", "content", "approved", "created_at", "updated_at"),
    "user_preferences": ("preference_key", "preference_value", "updated_at"),
    "tasks": ("id", "task_type", "status", "payload", "created_at", "updated_at"),
    "task_events": ("id", "task_id", "event_type", "details", "created_at"),
    "scheduled_jobs": (
        "id",
        "job_type",
        "schedule_spec",
        "payload",
        "enabled",
        "next_run_at",
        "created_at",
    ),
    "connected_accounts": (
        "id",
        "platform",
        "account_identifier",
        "granted_scopes",
        "connection_status",
        "created_at",
        "updated_at",
    ),
    "permissions": ("id", "subject", "capability", "decision", "created_at"),
    "approvals": (
        "id",
        "action_type",
        "payload_digest",
        "action_payload",
        "state",
        "expires_at",
        "decided_at",
        "created_at",
    ),
    "audit_events": (
        "id",
        "event_type",
        "subject",
        "outcome",
        "details",
        "created_at",
    ),
}


class FakeMySQLCursor:
    def __init__(self, rows_by_table, missing_tables=()) -> None:
        self.rows_by_table = rows_by_table
        self.missing_tables = set(missing_tables)
        self.description = ()
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        return None

    def execute(self, query, parameters=None) -> None:
        if query.startswith("SET TRANSACTION") or query.startswith("START TRANSACTION"):
            self.rows = []
            return
        if "information_schema.tables" in query:
            self.rows = [
                (name,)
                for name in SOURCE_COLUMNS
                if name not in self.missing_tables
            ]
            self.description = (("TABLE_NAME",),)
            return

        table = query.split("`")[1]
        if query.startswith("SELECT COUNT(*)"):
            self.rows = [(len(self.rows_by_table.get(table, ())),)]
            self.description = (("COUNT(*)",),)
            return
        columns = SOURCE_COLUMNS[table]
        self.description = tuple((name,) for name in columns)
        self.rows = list(self.rows_by_table.get(table, ()))

    def fetchall(self):
        return self.rows

    def fetchone(self):
        if not self.rows:
            return None
        return self.rows.pop(0)

    def fetchmany(self, size):
        result = self.rows[:size]
        self.rows = self.rows[size:]
        return result


class FakeMySQLConnection:
    def __init__(self, rows_by_table, missing_tables=()) -> None:
        self.rows_by_table = rows_by_table
        self.missing_tables = missing_tables
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return FakeMySQLCursor(self.rows_by_table, self.missing_tables)

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


def create_database(tmp_path) -> Database:
    database = Database(
        Settings(
            project_root=tmp_path,
            data_dir=tmp_path / "app-data",
        )
    )
    database.initialize()
    return database


def source_settings() -> LegacyMySQLSettings:
    return LegacyMySQLSettings(
        host="127.0.0.1",
        name="marda",
        user="test-user",
        password="test-password",
    )


def install_fake_mysql(monkeypatch, fake_connection) -> None:
    monkeypatch.setattr(pymysql, "connect", lambda **kwargs: fake_connection)


def test_import_preserves_rows_and_converts_mysql_datetimes(tmp_path, monkeypatch) -> None:
    timestamp = datetime(2026, 12, 2, 10, 30)
    rows_by_table = {
        "conversations": [("conversation-1", "Conversation", timestamp, timestamp)],
        "messages": [(1, "conversation-1", "user", "hello", timestamp)],
    }
    mysql = FakeMySQLConnection(rows_by_table)
    install_fake_mysql(monkeypatch, mysql)
    database = create_database(tmp_path)

    counts = MySQLToSQLiteMigrator(database).migrate(source_settings())

    assert counts["conversations"] == 1
    assert counts["messages"] == 1
    assert all(value == 0 for table, value in counts.items() if table not in rows_by_table)
    assert mysql.closed
    with database.connect() as connection:
        message = connection.execute(
            "SELECT content, created_at FROM messages WHERE id = 1"
        ).fetchone()
        import_record = connection.execute(
            "SELECT source_name FROM legacy_mysql_imports"
        ).fetchone()
    assert message["content"] == "hello"
    assert message["created_at"] == "2026-12-02 10:30:00"
    assert import_record["source_name"] == "mysql://127.0.0.1:3306/marda"


def test_imported_legacy_account_is_only_exposed_as_local_reference(
    tmp_path,
    monkeypatch,
) -> None:
    timestamp = datetime(2026, 12, 2, 10, 30)
    mysql = FakeMySQLConnection(
        {
            "connected_accounts": [
                (
                    "legacy-account",
                    "linkedin",
                    "member-identifier",
                    "[]",
                    "connected",
                    timestamp,
                    timestamp,
                )
            ],
        }
    )
    install_fake_mysql(monkeypatch, mysql)
    database = create_database(tmp_path)

    counts = MySQLToSQLiteMigrator(database).migrate(source_settings())

    assert counts["connected_accounts"] == 1
    accounts = SocialHubService(database).list_accounts("local")
    assert len(accounts) == 1
    assert accounts[0]["connection_status"] == "pending_configuration"
    assert accounts[0]["display_name"] == "member-identifier"
    with database.connect() as connection:
        status = connection.execute(
            "SELECT connection_status FROM connected_accounts WHERE id = ?",
            ("legacy-account",),
        ).fetchone()["connection_status"]
    assert status == "pending_configuration"


def test_import_rejects_repeated_source_without_modifying_sqlite(
    tmp_path,
    monkeypatch,
) -> None:
    mysql = FakeMySQLConnection({})
    install_fake_mysql(monkeypatch, mysql)
    database = create_database(tmp_path)
    migrator = MySQLToSQLiteMigrator(database)
    migrator.migrate(source_settings())

    with pytest.raises(MySQLMigrationError, match="already been imported"):
        migrator.migrate(source_settings())

    assert mysql.closed
    with database.connect() as connection:
        count = connection.execute(
            "SELECT COUNT(*) AS count FROM legacy_mysql_imports"
        ).fetchone()["count"]
    assert count == 1


def test_import_rolls_back_sqlite_if_source_has_broken_relationships(
    tmp_path,
    monkeypatch,
) -> None:
    mysql = FakeMySQLConnection(
        {
            "messages": [(1, "missing-conversation", "user", "secret text", None)],
        }
    )
    install_fake_mysql(monkeypatch, mysql)
    database = create_database(tmp_path)

    with pytest.raises(MySQLMigrationError, match="source database was not modified"):
        MySQLToSQLiteMigrator(database).migrate(source_settings())

    assert mysql.rolled_back
    assert mysql.closed
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM legacy_mysql_imports"
            ).fetchone()[0]
            == 0
        )


def test_backup_existing_sqlite_uses_sqlite_backup_api(tmp_path) -> None:
    database_path = tmp_path / "marda.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('preserved')")

    backup_path = backup_existing_sqlite(
        database_path,
        tmp_path / "backups",
    )

    assert backup_path is not None
    with sqlite3.connect(backup_path) as connection:
        value = connection.execute("SELECT value FROM sample").fetchone()[0]
    assert value == "preserved"

    restored_path = tmp_path / "restored.sqlite3"
    with sqlite3.connect(backup_path) as backup, sqlite3.connect(
        restored_path
    ) as restored:
        backup.backup(restored)
    with sqlite3.connect(restored_path) as connection:
        restored_value = connection.execute(
            "SELECT value FROM sample"
        ).fetchone()[0]
    assert restored_value == "preserved"
