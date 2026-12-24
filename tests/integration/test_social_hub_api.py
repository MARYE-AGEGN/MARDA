import pytest
from fastapi.testclient import TestClient

from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app


@pytest.fixture
def client(tmp_path):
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
    app = create_app(
        settings,
        bootstrap_token="test-social-bootstrap-token-123456789",
        database=Database(settings),
    )
    with TestClient(app) as test_client:
        yield test_client


def authenticate(client: TestClient) -> None:
    client.headers.update({"Origin": "http://127.0.0.1:8000"})
    response = client.post(
        "/api/v1/session",
        json={"bootstrap_token": "test-social-bootstrap-token-123456789"},
    )
    assert response.status_code == 200


def test_social_hub_routes_require_session_and_capabilities_are_truthful(
    client: TestClient,
) -> None:
    assert client.get("/api/v1/social-hub/platforms").status_code == 401
    authenticate(client)

    platforms = client.get("/api/v1/social-hub/platforms")

    assert platforms.status_code == 200
    assert platforms.json()
    assert all(
        platform["adapter_status"] == "configured_adapter"
        for platform in platforms.json()
    )


def test_social_hub_supports_local_draft_review_without_publishing(
    client: TestClient,
) -> None:
    authenticate(client)

    account_response = client.post(
        "/api/v1/social-hub/accounts",
        json={
            "platform": "linkedin",
            "account_identifier": "owner@example.test",
            "display_name": "My LinkedIn",
        },
    )
    assert account_response.status_code == 201
    assert account_response.json()["connection_status"] == "pending_configuration"

    draft_response = client.post(
        "/api/v1/social-hub/drafts",
        json={
            "platform": "linkedin",
            "title": "Draft post",
            "content": "A local draft only.",
        },
    )
    assert draft_response.status_code == 201
    draft = draft_response.json()

    review_response = client.post(
        f"/api/v1/social-hub/drafts/{draft['id']}/request-review"
    )
    assert review_response.status_code == 200
    pending = review_response.json()
    assert pending["status"] == "pending_review"

    decision_response = client.post(
        f"/api/v1/social-hub/drafts/{draft['id']}/decision",
        json={
            "approval_id": pending["approval_id"],
            "decision": "approve",
        },
    )
    assert decision_response.status_code == 200
    assert decision_response.json()["status"] == "approved"

    capabilities = client.get("/api/v1/capabilities")
    assert capabilities.json()["social_media"]["status"] == "partial"
    assert client.get("/api/v1/social-hub/audit-events").status_code == 200


def test_social_hub_rejects_unknown_fields_and_blank_names(
    client: TestClient,
) -> None:
    authenticate(client)

    response = client.post(
        "/api/v1/social-hub/accounts",
        json={
            "platform": "linkedin",
            "account_identifier": "   ",
            "display_name": "Account",
            "access_token": "must-not-be-accepted",
        },
    )

    assert response.status_code == 422
