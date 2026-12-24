import logging
import re
import sqlite3
from contextlib import contextmanager
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Iterator, Protocol

from backend.core.config import Settings


_MIGRATION_NAME_PATTERN = re.compile(r"^[0-9A-Za-z_-]+$")
logger = logging.getLogger(__name__)


class DatabaseInitializationError(RuntimeError):
    """Raised when the local SQLite database or its schema cannot be initialized."""


class DatabaseService(Protocol):
    initialized: bool

    def initialize(self) -> None: ...

    def check(self) -> bool: ...

    def connect(self) -> AbstractContextManager[sqlite3.Connection]: ...

    def has_legacy_mysql_import(self) -> bool: ...


def _split_sql_statements(sql_text: str) -> list[str]:
    """Split SQL migrations into single statements while preserving trigger BEGIN...END blocks."""
    statements: list[str] = []
    buffer = ""
    parts = sql_text.split(";")
    for idx, part in enumerate(parts):
        suffix = ";" if idx < len(parts) - 1 else ""
        buffer += part + suffix
        candidate = buffer.strip()
        if not candidate:
            buffer = ""
            continue
        if sqlite3.complete_statement(candidate):
            non_comment = [
                line
                for line in candidate.splitlines()
                if line.strip() and not line.lstrip().startswith("--")
            ]
            if non_comment:
                statements.append(candidate)
            buffer = ""
    remainder = buffer.strip()
    if remainder:
        non_comment = [
            line
            for line in remainder.splitlines()
            if line.strip() and not line.lstrip().startswith("--")
        ]
        if non_comment:
            statements.append(remainder)
    return statements


class Database:
    def __init__(
        self,
        settings: Settings,
        migrations_dir: Path | None = None,
    ) -> None:
        self._settings = settings
        self._migrations_dir = migrations_dir or (
            Path(__file__).resolve().parent / "migrations"
        )
        self.initialized = False

    def initialize(self) -> None:
        try:
            self._settings.database_path.parent.mkdir(parents=True, exist_ok=True)
            with self.connect() as connection:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version TEXT PRIMARY KEY,
                        applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                self._apply_migrations(connection)
        except (OSError, sqlite3.Error) as exc:
            self.initialized = False
            logger.error("Local SQLite initialization failed.")
            raise DatabaseInitializationError(
                "Could not initialize the local SQLite database. Check that the "
                "application data directory is writable and migrations are valid."
            ) from exc

        self.initialized = True
        logger.info("Local SQLite database and schema are ready.")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(
            self._settings.database_path,
            timeout=self._settings.sqlite_busy_timeout_ms / 1000,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            f"PRAGMA busy_timeout = {self._settings.sqlite_busy_timeout_ms}"
        )
        try:
            yield connection
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def check(self) -> bool:
        if not self.initialized or not self._settings.database_path.is_file():
            return False
        try:
            with self.connect() as connection:
                connection.execute("SELECT 1").fetchone()
        except sqlite3.Error:
            logger.warning("Local SQLite readiness check failed.")
            return False
        return True

    def has_legacy_mysql_import(self) -> bool:
        if not self.check():
            return False
        try:
            with self.connect() as connection:
                row = connection.execute(
                    "SELECT 1 FROM legacy_mysql_imports LIMIT 1"
                ).fetchone()
        except sqlite3.Error:
            logger.warning("Could not read the legacy MySQL import status.")
            return False
        return row is not None

    def _apply_migrations(self, connection: sqlite3.Connection) -> None:
        migration_files = sorted(self._migrations_dir.glob("*.sql"))
        if not migration_files:
            raise DatabaseInitializationError(
                f"No SQL migrations found in {self._migrations_dir}."
            )

        for migration_file in migration_files:
            version = migration_file.stem
            if not _MIGRATION_NAME_PATTERN.fullmatch(version):
                raise DatabaseInitializationError(
                    "Migration filenames may contain only letters, numbers, "
                    "underscores, and hyphens."
                )
            applied = connection.execute(
                "SELECT version FROM schema_migrations WHERE version = ?",
                (version,),
            ).fetchone()
            if applied:
                continue

            sql_text = migration_file.read_text(encoding="utf-8")
            statements = _split_sql_statements(sql_text)
            if not statements:
                raise DatabaseInitializationError(
                    f"Migration {version} contains no SQL statements."
                )

            disable_fk = sql_text.lstrip().lower().startswith("-- pragma:foreign_keys=off")
            if disable_fk:
                connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("BEGIN IMMEDIATE")
            try:
                for statement in statements:
                    connection.execute(statement)
                connection.execute(
                    "INSERT INTO schema_migrations (version) VALUES (?)",
                    (version,),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                if disable_fk:
                    connection.execute("PRAGMA foreign_keys = ON")
            if disable_fk:
                violations = connection.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise sqlite3.IntegrityError(
                        f"Migration {version} left foreign key violations."
                    )
