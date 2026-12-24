from backend.core.config import LegacyMySQLSettings, Settings
from backend.database.connection import Database
from backend.database.mysql_migration import (
    MySQLToSQLiteMigrator,
    backup_existing_sqlite,
)


def main() -> None:
    settings = Settings.from_environment()
    legacy_settings = LegacyMySQLSettings.from_environment(settings.project_root)
    database = Database(settings)
    if settings.data_dir is None:
        raise RuntimeError("The local application data directory is not configured.")

    backup_path = backup_existing_sqlite(
        settings.database_path,
        settings.data_dir / "backups",
    )
    database.initialize()
    row_counts = MySQLToSQLiteMigrator(database).migrate(legacy_settings)

    if backup_path is not None:
        print(f"SQLite pre-import backup: {backup_path}")
    print(f"SQLite database: {settings.database_path}")
    print("Imported rows by table:")
    for table, count in row_counts.items():
        print(f"  {table}: {count}")


if __name__ == "__main__":
    main()
