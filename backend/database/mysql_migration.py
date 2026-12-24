import logging
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pymysql

from backend.core.config import LegacyMySQLSettings
from backend.database.connection import Database


_TABLES = (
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
)
_BATCH_SIZE = 500
logger = logging.getLogger(__name__)


class MySQLMigrationError(RuntimeError):
    """Raised when a non-destructive MySQL-to-SQLite import cannot complete."""


def backup_existing_sqlite(database_path: Path, backup_dir: Path) -> Path | None:
    if not database_path.exists() or database_path.stat().st_size == 0:
        return None

    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / (
        "marda-before-import-" + datetime.now().strftime("%Y%m%dT%H%M%S%f") + ".sqlite3"
    )
    with sqlite3.connect(database_path) as source, sqlite3.connect(backup_path) as target:
        source.backup(target)
    return backup_path


class MySQLToSQLiteMigrator:
    def __init__(self, database: Database) -> None:
        self._database = database

    def migrate(self, source: LegacyMySQLSettings) -> dict[str, int]:
        if not self._database.check():
            raise MySQLMigrationError(
                "The SQLite database is not initialized or is not ready."
            )

        source_name = f"mysql://{source.host}:{source.port}/{source.name}"
        try:
            mysql = pymysql.connect(
                host=source.host,
                port=source.port,
                user=source.user,
                password=source.password,
                database=source.name,
                charset="utf8mb4",
                connect_timeout=5,
                read_timeout=30,
                cursorclass=pymysql.cursors.SSCursor,
                autocommit=False,
            )
        except pymysql.MySQLError as exc:
            logger.error("Could not connect to the configured legacy MySQL database.")
            raise MySQLMigrationError(
                "Could not connect to the configured legacy MySQL database."
            ) from exc

        row_counts: dict[str, int] = {}
        try:
            with self._database.connect() as sqlite:
                imported = sqlite.execute(
                    "SELECT 1 FROM legacy_mysql_imports WHERE source_name = ?",
                    (source_name,),
                ).fetchone()
                if imported:
                    raise MySQLMigrationError(
                        "This MySQL database has already been imported into SQLite."
                    )

                sqlite.execute("BEGIN IMMEDIATE")
                try:
                    with mysql.cursor() as cursor:
                        cursor.execute(
                            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
                        )
                        cursor.execute(
                            "START TRANSACTION WITH CONSISTENT SNAPSHOT"
                        )
                        self._verify_source_tables(cursor, source.name)
                        for table in _TABLES:
                            row_counts[table] = self._copy_table(
                                cursor,
                                sqlite,
                                table,
                            )

                    sqlite.execute(
                        """
                        INSERT INTO legacy_mysql_imports (source_name, row_counts)
                        VALUES (?, ?)
                        """,
                        (
                            source_name,
                            ";".join(
                                f"{table}={count}"
                                for table, count in row_counts.items()
                            ),
                        ),
                    )
                    sqlite.commit()
                except Exception:
                    sqlite.rollback()
                    mysql.rollback()
                    raise
        except (sqlite3.Error, pymysql.MySQLError) as exc:
            logger.error("MySQL-to-SQLite import failed; the MySQL source is unchanged.")
            raise MySQLMigrationError(
                "MySQL-to-SQLite import failed. The source database was not modified."
            ) from exc
        finally:
            mysql.close()

        logger.info("Imported legacy MySQL rows into SQLite: %s", row_counts)
        return row_counts

    def _verify_source_tables(self, cursor: Any, source_name: str) -> None:
        cursor.execute(
            """
            SELECT TABLE_NAME
            FROM information_schema.tables
            WHERE TABLE_SCHEMA = %s
            """,
            (source_name,),
        )
        table_names = {row[0] for row in cursor.fetchall()}
        missing_tables = sorted(set(_TABLES) - table_names)
        if missing_tables:
            raise MySQLMigrationError(
                "Legacy MySQL schema is missing expected tables: "
                + ", ".join(missing_tables)
            )

    def _copy_table(
        self,
        cursor: Any,
        sqlite: sqlite3.Connection,
        table: str,
    ) -> int:
        cursor.execute(f"SELECT COUNT(*) FROM `{table}`")
        expected_count = cursor.fetchone()[0]
        cursor.fetchall()
        cursor.execute(f"SELECT * FROM `{table}`")
        source_columns = [column[0] for column in cursor.description]
        sqlite_columns = {
            row["name"]
            for row in sqlite.execute(f'PRAGMA table_info("{table}")').fetchall()
        }
        columns = [column for column in source_columns if column in sqlite_columns]
        if not columns:
            raise MySQLMigrationError(
                f"Legacy table {table} has no columns compatible with SQLite."
            )

        quoted_columns = ", ".join(f'"{column}"' for column in columns)
        placeholders = ", ".join("?" for _ in columns)
        column_indexes = [source_columns.index(column) for column in columns]
        insert_sql = (
            f'INSERT INTO "{table}" ({quoted_columns}) '
            f"VALUES ({placeholders})"
        )
        count = 0
        connection_status_position = (
            columns.index("connection_status")
            if table == "connected_accounts" and "connection_status" in columns
            else None
        )
        while rows := cursor.fetchmany(_BATCH_SIZE):
            batch = []
            for row in rows:
                values = [
                    self._normalize_value(row[index]) for index in column_indexes
                ]
                if (
                    connection_status_position is not None
                    and values[connection_status_position] == "connected"
                ):
                    values[connection_status_position] = "pending_configuration"
                batch.append(tuple(values))
            sqlite.executemany(insert_sql, batch)
            count += len(batch)
        if count != expected_count:
            raise MySQLMigrationError(
                f"Row-count verification failed for legacy table {table}."
            )
        return count

    @staticmethod
    def _normalize_value(value: Any) -> Any:
        if isinstance(value, (datetime, date)):
            if isinstance(value, datetime):
                return value.isoformat(sep=" ")
            return value.isoformat()
        if isinstance(value, memoryview):
            return value.tobytes()
        return value
