from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app


@pytest.fixture
def client(tmp_path):
    frontend = tmp_path / "frontend"
    assets = frontend / "assets"
    assets.mkdir(parents=True)
    (frontend / "index.html").write_text(
        "<title>MARDA</title><input autocomplete='off' name='bootstrap-token'>",
        encoding="utf-8",
    )
    (assets / "app.css").write_text("", encoding="utf-8")
    settings = Settings(
        project_root=tmp_path,
        data_dir=tmp_path / "app-data",
        port=8000,
        session_ttl_seconds=60,
        log_level="WARNING",
    )
    app = create_app(
        settings,
        bootstrap_token="test-bootstrap-token-value-123456789",
        database=Database(settings),
    )
    with TestClient(app) as test_client:
        yield test_client


def test_dashboard_is_served_and_reports_foundation_readiness(client) -> None:
    page = client.get("/")

    assert page.status_code == 200
    assert "MARDA" in page.text
    assert "bootstrap-token" in page.text

    health = client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.json() == {
        "status": "ready",
        "stage": "stage2",
        "database": "ready",
    }


def test_capabilities_require_an_authenticated_session(client) -> None:
    response = client.get("/api/v1/capabilities")

    assert response.status_code == 401


def test_one_time_bootstrap_token_creates_session_and_cannot_be_reused(client) -> None:
    origin = {"Origin": "http://127.0.0.1:8000"}
    response = client.post(
        "/api/v1/session",
        headers=origin,
        json={"bootstrap_token": "test-bootstrap-token-value-123456789"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["authenticated"] is True
    assert isinstance(body["owner_name"], str) and body["owner_name"]
    assert set(body.keys()) == {"authenticated", "owner_name"}
    assert "httponly" in response.headers["set-cookie"].lower()
    assert "samesite=strict" in response.headers["set-cookie"].lower()

    with TestClient(client.app) as second_client:
        second = second_client.post(
            "/api/v1/session",
            headers=origin,
            json={"bootstrap_token": "test-bootstrap-token-value-123456789"},
        )
    assert second.status_code == 401

    capabilities = client.get("/api/v1/capabilities")
    assert capabilities.status_code == 200
    assert capabilities.json()["chat"]["status"] == "not_configured"


def test_sign_out_revokes_session(client) -> None:
    client.post(
        "/api/v1/session",
        headers={"Origin": "http://127.0.0.1:8000"},
        json={"bootstrap_token": "test-bootstrap-token-value-123456789"},
    )

    response = client.delete(
        "/api/v1/session",
        headers={"Origin": "http://127.0.0.1:8000"},
    )

    assert response.status_code == 200
    assert client.get("/api/v1/capabilities").status_code == 401


def test_state_changing_requests_reject_missing_or_untrusted_origin(client) -> None:
    request = {"bootstrap_token": "test-bootstrap-token"}

    assert client.post("/api/v1/session", json=request).status_code == 403
    response = client.post(
        "/api/v1/session",
        headers={"Origin": "https://attacker.example"},
        json=request,
    )
    assert response.status_code == 403


def test_authenticated_websocket_reports_service_status(client) -> None:
    client.post(
        "/api/v1/session",
        headers={"Origin": "http://127.0.0.1:8000"},
        json={"bootstrap_token": "test-bootstrap-token-value-123456789"},
    )

    with client.websocket_connect(
        "/api/v1/events",
        headers={"Origin": "http://127.0.0.1:8000"},
    ) as websocket:
        event = websocket.receive_json()
        assert event["type"] == "service.status"
        assert event["data"]["status"] == "ready"
        assert event["sequence"] == 0


def test_websocket_rejects_missing_session(client) -> None:
    with pytest.raises(WebSocketDisconnect) as error:
        with client.websocket_connect(
            "/api/v1/events",
            headers={"Origin": "http://127.0.0.1:8000"},
        ):
            pass

    assert error.value.code == 1008


def test_chat_creates_owner_scoped_task_and_reports_provider_unconfigured(client) -> None:
    client.post(
        "/api/v1/session",
        headers={"Origin": "http://127.0.0.1:8000"},
        json={"bootstrap_token": "test-bootstrap-token-value-123456789"},
    )

    response = client.post(
        "/api/v1/chat",
        headers={"Origin": "http://127.0.0.1:8000"},
        json={"message": "Hello MARDA"},
    )

    assert response.status_code == 202
    task = response.json()
    assert task["status"] == "queued"

    status_response = client.get(f"/api/v1/tasks/{task['task_id']}")
    assert status_response.status_code == 200
    assert status_response.json()["status"] == "failed"
    assert status_response.json()["error_code"] == "provider_unavailable"
    assert status_response.json()["result"] is None
    with client.app.state.database.connect() as connection:
        owner_id = connection.execute(
            "SELECT owner_id FROM tasks WHERE id = ?",
            (task["task_id"],),
        ).fetchone()["owner_id"]
    assert owner_id == "local"


def test_chat_rejects_blank_messages_and_missing_session(client) -> None:
    body = {"message": "   "}
    unauthenticated = client.post(
        "/api/v1/chat",
        headers={"Origin": "http://127.0.0.1:8000"},
        json=body,
    )
    assert unauthenticated.status_code == 401

    client.post(
        "/api/v1/session",
        headers={"Origin": "http://127.0.0.1:8000"},
        json={"bootstrap_token": "test-bootstrap-token-value-123456789"},
    )
    blank = client.post(
        "/api/v1/chat",
        headers={"Origin": "http://127.0.0.1:8000"},
        json=body,
    )
    assert blank.status_code == 422


def authenticate(
    client,
    token: str = "test-bootstrap-token-value-123456789",
) -> None:
    response = client.post(
        "/api/v1/session",
        headers={"Origin": "http://127.0.0.1:8000"},
        json={"bootstrap_token": token},
    )
    assert response.status_code == 200


def test_notes_require_an_authenticated_session(client) -> None:
    assert client.get("/api/v1/notes").status_code == 401
    assert client.post(
        "/api/v1/notes",
        headers={"Origin": "http://127.0.0.1:8000"},
        json={"title": "Private"},
    ).status_code == 401


def test_notes_create_search_update_and_delete(client) -> None:
    authenticate(client)
    created = client.post(
        "/api/v1/notes",
        headers={"Origin": "http://127.0.0.1:8000"},
        json={
            "title": "Biomedical research",
            "body": "Keep these device study references together.",
            "tags": [" Research ", "health", "research"],
        },
    )
    assert created.status_code == 201
    note = created.json()
    assert note["title"] == "Biomedical research"
    assert note["tags"] == ["health", "Research"]

    searched = client.get("/api/v1/notes", params={"query": "device"})
    assert [item["id"] for item in searched.json()] == [note["id"]]
    tagged = client.get("/api/v1/notes", params={"tag": "HEALTH"})
    assert [item["id"] for item in tagged.json()] == [note["id"]]
    escaped_wildcard = client.get("/api/v1/notes", params={"query": "%"})
    assert escaped_wildcard.json() == []

    updated = client.patch(
        f"/api/v1/notes/{note['id']}",
        headers={"Origin": "http://127.0.0.1:8000"},
        json={"title": "Updated research", "body": "", "tags": ["priority"]},
    )
    assert updated.status_code == 200
    assert updated.json()["title"] == "Updated research"
    assert updated.json()["body"] == ""
    assert updated.json()["tags"] == ["priority"]

    assert client.get(f"/api/v1/notes/{note['id']}").status_code == 200
    unconfirmed_delete = client.delete(
        f"/api/v1/notes/{note['id']}",
        headers={"Origin": "http://127.0.0.1:8000"},
    )
    assert unconfirmed_delete.status_code == 422
    deleted = client.delete(
        f"/api/v1/notes/{note['id']}?confirmed=true",
        headers={"Origin": "http://127.0.0.1:8000"},
    )
    assert deleted.status_code == 204
    assert client.get(f"/api/v1/notes/{note['id']}").status_code == 404


def test_notes_validate_inputs_and_enforce_owner_scope(client) -> None:
    authenticate(client)
    invalid = client.post(
        "/api/v1/notes",
        headers={"Origin": "http://127.0.0.1:8000"},
        json={"title": "   "},
    )
    assert invalid.status_code == 422

    other_owner_note = client.app.state.notes_service.create_note(
        "another-owner",
        title="Private note",
        body="Not visible to the local user.",
        tags=[],
    )
    assert client.get(f"/api/v1/notes/{other_owner_note['id']}").status_code == 404


def test_notes_persist_across_application_restart(tmp_path) -> None:
    frontend = tmp_path / "frontend"
    assets = frontend / "assets"
    assets.mkdir(parents=True)
    (frontend / "index.html").write_text("<title>MARDA</title>", encoding="utf-8")
    (assets / "app.css").write_text("", encoding="utf-8")
    settings = Settings(
        project_root=tmp_path,
        data_dir=tmp_path / "app-data",
        port=8000,
        session_ttl_seconds=60,
        log_level="WARNING",
    )

    first_app = create_app(
        settings,
        bootstrap_token="first-test-bootstrap-token-123456789",
        database=Database(settings),
    )
    with TestClient(first_app) as first_client:
        authenticate(first_client, "first-test-bootstrap-token-123456789")
        created = first_client.post(
            "/api/v1/notes",
            headers={"Origin": "http://127.0.0.1:8000"},
            json={"title": "Survives restart", "body": "Stored in SQLite."},
        )
        assert created.status_code == 201
        note_id = created.json()["id"]

    second_app = create_app(
        settings,
        bootstrap_token="second-test-bootstrap-token-123456789",
        database=Database(settings),
    )
    with TestClient(second_app) as second_client:
        authenticate(second_client, "second-test-bootstrap-token-123456789")
        persisted = second_client.get(f"/api/v1/notes/{note_id}")
        assert persisted.status_code == 200
        assert persisted.json()["title"] == "Survives restart"


def test_workspace_tasks_are_separate_owner_scoped_and_confirm_delete(client) -> None:
    authenticate(client)
    origin = {"Origin": "http://127.0.0.1:8000"}
    invalid_due_date = client.post(
        "/api/v1/workspace-tasks",
        headers=origin,
        json={"title": "Review plan", "due_at": "2030-04-03T09:00:00"},
    )
    assert invalid_due_date.status_code == 422

    created = client.post(
        "/api/v1/workspace-tasks",
        headers=origin,
        json={
            "title": "  Review launch plan  ",
            "description": "Check the approved scope.",
            "priority": "high",
            "due_at": "2030-04-03T09:00:00+03:00",
        },
    )
    assert created.status_code == 201
    task = created.json()
    assert task["title"] == "Review launch plan"
    assert task["priority"] == "high"
    assert task["status"] == "open"
    assert task["due_at"] == "2030-04-03T06:00:00+00:00"

    with client.app.state.database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM workspace_tasks").fetchone()[0] == 1

    searched = client.get(
        "/api/v1/workspace-tasks",
        params={"query": "approved scope", "status": "open"},
    )
    assert [item["id"] for item in searched.json()] == [task["id"]]

    started = client.patch(
        f"/api/v1/workspace-tasks/{task['id']}",
        headers=origin,
        json={"status": "in_progress"},
    )
    assert started.status_code == 200
    assert started.json()["started_at"] is not None
    assert started.json()["completed_at"] is None

    completed = client.patch(
        f"/api/v1/workspace-tasks/{task['id']}",
        headers=origin,
        json={"status": "completed"},
    )
    assert completed.status_code == 200
    assert completed.json()["completed_at"] is not None

    reopened = client.patch(
        f"/api/v1/workspace-tasks/{task['id']}",
        headers=origin,
        json={"status": "open", "due_at": None},
    )
    assert reopened.status_code == 200
    assert reopened.json()["started_at"] == started.json()["started_at"]
    assert reopened.json()["completed_at"] is None
    assert reopened.json()["due_at"] is None

    other_owner_task = client.app.state.workspace_tasks_service.create_task(
        "another-owner",
        title="Private task",
        description="Not visible to the local user.",
        priority="normal",
        due_at=None,
    )
    assert client.get(
        f"/api/v1/workspace-tasks/{other_owner_task['id']}"
    ).status_code == 404

    unconfirmed_delete = client.delete(
        f"/api/v1/workspace-tasks/{task['id']}",
        headers=origin,
    )
    assert unconfirmed_delete.status_code == 422
    deleted = client.delete(
        f"/api/v1/workspace-tasks/{task['id']}?confirmed=true",
        headers=origin,
    )
    assert deleted.status_code == 204
    assert client.get(f"/api/v1/workspace-tasks/{task['id']}").status_code == 404
    history = client.get(f"/api/v1/workspace-tasks/{task['id']}/history")
    assert [entry["action"] for entry in history.json()][-1] == "deleted"


def test_recurring_task_creates_one_timezone_safe_linked_occurrence(client) -> None:
    authenticate(client)
    origin = {"Origin": "http://127.0.0.1:8000"}
    prerequisite = client.post(
        "/api/v1/workspace-tasks",
        headers=origin,
        json={"title": "Finish prerequisite"},
    ).json()
    recurring = client.post(
        "/api/v1/workspace-tasks",
        headers=origin,
        json={
            "title": "Daily review",
            "due_at": "2030-03-09T09:30:00-05:00",
            "recurrence_rule": "daily",
            "recurrence_timezone": "America/New_York",
        },
    )
    assert recurring.status_code == 201
    recurring_task = recurring.json()
    assert recurring_task["recurrence_rule"] == "daily"
    assert recurring_task["recurrence_next_task_id"] is None

    dependencies = client.put(
        f"/api/v1/workspace-tasks/{recurring_task['id']}/dependencies",
        headers=origin,
        json={"depends_on_task_ids": [prerequisite["id"]]},
    )
    assert dependencies.status_code == 200
    blocked = client.patch(
        f"/api/v1/workspace-tasks/{recurring_task['id']}",
        headers=origin,
        json={"status": "completed"},
    )
    assert blocked.status_code == 409
    assert client.get(
        f"/api/v1/workspace-tasks/{recurring_task['id']}"
    ).json()["recurrence_next_task_id"] is None

    client.patch(
        f"/api/v1/workspace-tasks/{prerequisite['id']}",
        headers=origin,
        json={"status": "completed"},
    )
    completed = client.patch(
        f"/api/v1/workspace-tasks/{recurring_task['id']}",
        headers=origin,
        json={"status": "completed"},
    )
    assert completed.status_code == 200
    next_task_id = completed.json()["recurrence_next_task_id"]
    assert next_task_id is not None
    occurrence = client.get(f"/api/v1/workspace-tasks/{next_task_id}").json()
    assert occurrence["recurrence_parent_id"] == recurring_task["id"]
    assert occurrence["recurrence_rule"] == "daily"
    assert occurrence["status"] == "open"
    next_due = datetime.fromisoformat(occurrence["due_at"]).astimezone(
        ZoneInfo("America/New_York")
    )
    assert next_due.isoformat() == "2030-03-10T09:30:00-04:00"

    repeated_completion = client.patch(
        f"/api/v1/workspace-tasks/{recurring_task['id']}",
        headers=origin,
        json={"status": "completed"},
    )
    assert repeated_completion.status_code == 200
    assert repeated_completion.json()["recurrence_next_task_id"] == next_task_id
    assert len(client.get("/api/v1/workspace-tasks").json()) == 3


def test_monthly_task_recurrence_clamps_to_last_day_of_month(client) -> None:
    authenticate(client)
    created = client.post(
        "/api/v1/workspace-tasks",
        headers={"Origin": "http://127.0.0.1:8000"},
        json={
            "title": "Monthly review",
            "due_at": "2030-01-31T09:00:00-05:00",
            "recurrence_rule": "monthly",
            "recurrence_timezone": "America/New_York",
        },
    )
    assert created.status_code == 201
    completed = client.patch(
        f"/api/v1/workspace-tasks/{created.json()['id']}",
        headers={"Origin": "http://127.0.0.1:8000"},
        json={"status": "completed"},
    )
    next_task = client.get(
        f"/api/v1/workspace-tasks/{completed.json()['recurrence_next_task_id']}"
    ).json()
    next_due = datetime.fromisoformat(next_task["due_at"]).astimezone(
        ZoneInfo("America/New_York")
    )
    assert next_due.isoformat() == "2030-02-28T09:00:00-05:00"


def test_calendar_events_validate_timezones_ranges_and_confirmation(client) -> None:
    authenticate(client)
    origin = {"Origin": "http://127.0.0.1:8000"}
    invalid = client.post(
        "/api/v1/calendar-events",
        headers=origin,
        json={
            "title": "Invalid event",
            "starts_at": "2030-04-03T10:00:00+03:00",
            "ends_at": "2030-04-03T09:00:00+03:00",
            "timezone": "Europe/Istanbul",
        },
    )
    assert invalid.status_code == 422

    created = client.post(
        "/api/v1/calendar-events",
        headers=origin,
        json={
            "title": "Planning meeting",
            "description": "Review the local plan.",
            "starts_at": "2030-04-03T09:00:00+03:00",
            "ends_at": "2030-04-03T10:00:00+03:00",
            "timezone": "Europe/Istanbul",
        },
    )
    assert created.status_code == 201
    event = created.json()
    assert event["starts_at"] == "2030-04-03T06:00:00.000000+00:00"
    assert event["ends_at"] == "2030-04-03T07:00:00.000000+00:00"

    matching = client.get(
        "/api/v1/calendar-events",
        params={
            "start": "2030-04-03T06:30:00+00:00",
            "end": "2030-04-03T06:45:00+00:00",
        },
    )
    assert [item["id"] for item in matching.json()] == [event["id"]]
    outside_range = client.get(
        "/api/v1/calendar-events",
        params={
            "start": "2030-04-03T07:00:00+00:00",
            "end": "2030-04-03T08:00:00+00:00",
        },
    )
    assert outside_range.json() == []

    invalid_update = client.patch(
        f"/api/v1/calendar-events/{event['id']}",
        headers=origin,
        json={"ends_at": "2030-04-03T05:30:00+00:00"},
    )
    assert invalid_update.status_code == 422
    assert client.get(f"/api/v1/calendar-events/{event['id']}").json()["ends_at"] == (
        "2030-04-03T07:00:00.000000+00:00"
    )

    unconfirmed = client.delete(
        f"/api/v1/calendar-events/{event['id']}?confirmed=false",
        headers=origin,
    )
    assert unconfirmed.status_code == 400
    deleted = client.delete(
        f"/api/v1/calendar-events/{event['id']}?confirmed=true",
        headers=origin,
    )
    assert deleted.status_code == 204
    assert client.get(f"/api/v1/calendar-events/{event['id']}").status_code == 404


def test_reminders_are_authenticated_editable_snoozable_and_audited(client) -> None:
    origin = {"Origin": "http://127.0.0.1:8000"}
    assert client.get("/api/v1/reminders").status_code == 401
    authenticate(client)

    task = client.post(
        "/api/v1/workspace-tasks",
        headers=origin,
        json={"title": "Prepare follow-up"},
    ).json()
    scheduled_at = (
        datetime.now(timezone.utc) + timedelta(days=2)
    ).isoformat()
    invalid = client.post(
        "/api/v1/reminders",
        headers=origin,
        json={
            "title": "Invalid reminder",
            "scheduled_at": "2030-04-03T09:00:00",
            "timezone": "UTC",
        },
    )
    assert invalid.status_code == 422

    invalid_reference = client.post(
        "/api/v1/reminders",
        headers=origin,
        json={
            "title": "Invalid task link",
            "scheduled_at": scheduled_at,
            "timezone": "UTC",
            "task_id": "00000000-0000-0000-0000-000000000001",
        },
    )
    assert invalid_reference.status_code == 409

    created = client.post(
        "/api/v1/reminders",
        headers=origin,
        json={
            "title": "Review follow-up",
            "description": "Check the prepared work.",
            "scheduled_at": scheduled_at,
            "timezone": "UTC",
            "recurrence_rule": "weekly",
            "task_id": task["id"],
        },
    )
    assert created.status_code == 201
    reminder = created.json()
    assert reminder["task_id"] == task["id"]
    assert reminder["task_title"] == "Prepare follow-up"
    assert reminder["recurrence_rule"] == "weekly"

    updated = client.patch(
        f"/api/v1/reminders/{reminder['id']}",
        headers=origin,
        json={"title": "Updated follow-up", "timezone": "America/New_York"},
    )
    assert updated.status_code == 200
    assert updated.json()["title"] == "Updated follow-up"
    assert updated.json()["timezone"] == "America/New_York"

    snoozed = client.post(
        f"/api/v1/reminders/{reminder['id']}/snooze",
        headers=origin,
        json={
            "until": (
                datetime.now(timezone.utc) + timedelta(hours=4)
            ).isoformat()
        },
    )
    assert snoozed.status_code == 200
    assert snoozed.json()["snoozed_until"] is not None
    history = client.get(f"/api/v1/reminders/{reminder['id']}/history")
    assert [entry["action"] for entry in history.json()] == [
        "created",
        "updated",
        "snoozed",
    ]
    assert "Check the prepared work." not in history.text

    dismissed = client.post(
        f"/api/v1/reminders/{reminder['id']}/dismiss",
        headers=origin,
    )
    assert dismissed.status_code == 204
    assert client.post(
        f"/api/v1/reminders/{reminder['id']}/dismiss",
        headers=origin,
    ).status_code == 409
    assert client.delete(
        f"/api/v1/reminders/{reminder['id']}?confirmed=false",
        headers=origin,
    ).status_code == 400
    deleted = client.delete(
        f"/api/v1/reminders/{reminder['id']}?confirmed=true",
        headers=origin,
    )
    assert deleted.status_code == 204
    assert client.get(f"/api/v1/reminders/{reminder['id']}").status_code == 404
    assert client.get(
        f"/api/v1/reminders/{reminder['id']}/history"
    ).json()[-1]["action"] == "deleted"


def test_authenticated_websocket_receives_reminder_delivery_event(client) -> None:
    authenticate(client)

    with client.websocket_connect(
        "/api/v1/events",
        headers={"Origin": "http://127.0.0.1:8000"},
    ) as websocket:
        assert websocket.receive_json()["type"] == "service.status"
        client.app.state.event_broker.publish_all(
            "reminder.due",
            {"id": "reminder-1", "title": "Test reminder"},
        )
        event = websocket.receive_json()

    assert event["type"] == "reminder.due"
    assert event["data"]["title"] == "Test reminder"


def test_workspace_tasks_require_session_and_survive_restart(tmp_path) -> None:
    frontend = tmp_path / "frontend"
    assets = frontend / "assets"
    assets.mkdir(parents=True)
    (frontend / "index.html").write_text("<title>MARDA</title>", encoding="utf-8")
    (assets / "app.css").write_text("", encoding="utf-8")
    settings = Settings(
        project_root=tmp_path,
        data_dir=tmp_path / "app-data",
        port=8000,
        session_ttl_seconds=60,
        log_level="WARNING",
    )

    first_app = create_app(
        settings,
        bootstrap_token="first-test-bootstrap-token-123456789",
        database=Database(settings),
    )
    with TestClient(first_app) as first_client:
        assert first_client.get("/api/v1/workspace-tasks").status_code == 401
        authenticate(first_client, "first-test-bootstrap-token-123456789")
        created = first_client.post(
            "/api/v1/workspace-tasks",
            headers={"Origin": "http://127.0.0.1:8000"},
            json={"title": "Survives restart"},
        )
        assert created.status_code == 201
        task_id = created.json()["id"]

    second_app = create_app(
        settings,
        bootstrap_token="second-test-bootstrap-token-123456789",
        database=Database(settings),
    )
    with TestClient(second_app) as second_client:
        authenticate(second_client, "second-test-bootstrap-token-123456789")
        persisted = second_client.get(f"/api/v1/workspace-tasks/{task_id}")
        assert persisted.status_code == 200
        assert persisted.json()["title"] == "Survives restart"


def test_workspace_projects_task_relations_progress_history_and_dependencies(client) -> None:
    authenticate(client)
    origin = {"Origin": "http://127.0.0.1:8000"}
    project = client.post(
        "/api/v1/workspace-projects",
        headers=origin,
        json={"name": "Home renovation", "description": "Local project."},
    )
    assert project.status_code == 201
    project_id = project.json()["id"]

    categories = [
        client.post(
            "/api/v1/workspace-task-categories",
            headers=origin,
            json={"name": name},
        )
        for name in ("Planning", "Urgent")
    ]
    assert [response.status_code for response in categories] == [201, 201]
    duplicate_category = client.post(
        "/api/v1/workspace-task-categories",
        headers=origin,
        json={"name": "planning"},
    )
    assert duplicate_category.status_code == 409
    invalid_progress = client.post(
        "/api/v1/workspace-tasks",
        headers=origin,
        json={"title": "Invalid progress", "progress": 101},
    )
    assert invalid_progress.status_code == 422

    parent = client.post(
        "/api/v1/workspace-tasks",
        headers=origin,
        json={
            "title": "Choose contractor",
            "project_id": project_id,
            "category_ids": [categories[0].json()["id"], categories[1].json()["id"]],
            "progress": 25,
        },
    )
    assert parent.status_code == 201
    parent_task = parent.json()
    assert parent_task["progress"] == 25
    assert {item["id"] for item in parent_task["categories"]} == {
        response.json()["id"] for response in categories
    }
    filtered_tasks = client.get(
        "/api/v1/workspace-tasks",
        params={"project_id": project_id, "category_id": categories[0].json()["id"]},
    )
    assert [task["id"] for task in filtered_tasks.json()] == [parent_task["id"]]

    child = client.post(
        "/api/v1/workspace-tasks",
        headers=origin,
        json={
            "title": "Request estimates",
            "project_id": project_id,
            "parent_task_id": parent_task["id"],
        },
    )
    assert child.status_code == 201
    child_task = child.json()
    assert child_task["parent_task_id"] == parent_task["id"]

    dependencies = client.put(
        f"/api/v1/workspace-tasks/{child_task['id']}/dependencies",
        headers=origin,
        json={"depends_on_task_ids": [parent_task["id"]]},
    )
    assert dependencies.status_code == 200
    assert dependencies.json()["depends_on_task_ids"] == [parent_task["id"]]

    cyclic = client.put(
        f"/api/v1/workspace-tasks/{parent_task['id']}/dependencies",
        headers=origin,
        json={"depends_on_task_ids": [child_task["id"]]},
    )
    assert cyclic.status_code == 409

    blocked = client.patch(
        f"/api/v1/workspace-tasks/{child_task['id']}",
        headers=origin,
        json={"status": "completed"},
    )
    assert blocked.status_code == 409

    parent_done = client.patch(
        f"/api/v1/workspace-tasks/{parent_task['id']}",
        headers=origin,
        json={"status": "completed", "progress": 100},
    )
    assert parent_done.status_code == 200
    child_done = client.patch(
        f"/api/v1/workspace-tasks/{child_task['id']}",
        headers=origin,
        json={"status": "completed"},
    )
    assert child_done.status_code == 200

    history = client.get(
        f"/api/v1/workspace-tasks/{parent_task['id']}/history"
    )
    assert history.status_code == 200
    assert [entry["action"] for entry in history.json()] == ["created", "updated"]
    assert all("description" not in entry for entry in history.json())

    archived = client.delete(
        f"/api/v1/workspace-projects/{project_id}",
        headers=origin,
    )
    assert archived.status_code == 204
    listed_projects = client.get(
        "/api/v1/workspace-projects",
        params={"include_archived": True},
    )
    assert listed_projects.json()[0]["status"] == "archived"

    category_deleted = client.delete(
        f"/api/v1/workspace-task-categories/{categories[0].json()['id']}?confirmed=true",
        headers=origin,
    )
    assert category_deleted.status_code == 204
    refreshed_parent = client.get(
        f"/api/v1/workspace-tasks/{parent_task['id']}"
    )
    assert [item["id"] for item in refreshed_parent.json()["categories"]] == [
        categories[1].json()["id"]
    ]
