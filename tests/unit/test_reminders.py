from datetime import datetime, timedelta, timezone

from backend.application.reminders import ReminderService
from backend.core.config import Settings
from backend.database.connection import Database


def create_service(tmp_path) -> tuple[Database, ReminderService]:
    settings = Settings(
        project_root=tmp_path,
        data_dir=tmp_path / "app-data",
    )
    database = Database(settings)
    database.initialize()
    return database, ReminderService(database)


def test_one_time_reminder_fires_once_and_records_redacted_history(tmp_path) -> None:
    database, reminders = create_service(tmp_path)
    now = datetime.now(timezone.utc)
    reminder = reminders.create_reminder(
        "local",
        title="Review plan",
        description="Sensitive detail remains in the reminder itself.",
        scheduled_at=now + timedelta(hours=1),
        timezone_name="UTC",
    )
    due_at = (now - timedelta(minutes=1)).isoformat(timespec="microseconds")
    with database.connect() as connection:
        connection.execute(
            "UPDATE workspace_reminders SET scheduled_at = ? WHERE id = ?",
            (due_at, reminder["id"]),
        )

    fired = reminders.fire_due_reminders("local", now=now)

    assert [item["id"] for item in fired] == [reminder["id"]]
    assert reminders.fire_due_reminders("local", now=now) == []
    stored = reminders.get_reminder("local", reminder["id"])
    assert stored["status"] == "completed"
    history = reminders.list_history("local", reminder["id"])
    assert [entry["action"] for entry in history] == ["created", "fired"]
    assert all(
        "Sensitive detail" not in str(entry)
        for entry in history
    )


def test_recurring_reminder_skips_missed_occurrences_to_next_future_time(
    tmp_path,
) -> None:
    database, reminders = create_service(tmp_path)
    now = datetime.now(timezone.utc)
    reminder = reminders.create_reminder(
        "local",
        title="Weekly review",
        description="",
        scheduled_at=now + timedelta(hours=1),
        timezone_name="UTC",
        recurrence_rule="weekly",
    )
    due_at = (now - timedelta(days=14)).isoformat(timespec="microseconds")
    with database.connect() as connection:
        connection.execute(
            "UPDATE workspace_reminders SET scheduled_at = ? WHERE id = ?",
            (due_at, reminder["id"]),
        )

    fired = reminders.fire_due_reminders("local", now=now)

    assert len(fired) == 1
    updated = reminders.get_reminder("local", reminder["id"])
    assert updated["status"] == "scheduled"
    assert datetime.fromisoformat(updated["scheduled_at"]) > now
    assert [entry["action"] for entry in reminders.list_history(
        "local",
        reminder["id"],
    )] == ["created", "fired"]


def test_snoozed_reminder_waits_until_snooze_deadline(tmp_path) -> None:
    _, reminders = create_service(tmp_path)
    now = datetime.now(timezone.utc)
    reminder = reminders.create_reminder(
        "local",
        title="Follow up",
        description="",
        scheduled_at=now + timedelta(hours=1),
        timezone_name="UTC",
    )
    snooze_until = now + timedelta(hours=2)
    reminders.snooze_reminder(
        "local",
        reminder["id"],
        until=snooze_until,
    )

    assert reminders.fire_due_reminders(
        "local",
        now=now + timedelta(minutes=90),
    ) == []
    assert len(
        reminders.fire_due_reminders(
            "local",
            now=now + timedelta(hours=3),
        )
    ) == 1
