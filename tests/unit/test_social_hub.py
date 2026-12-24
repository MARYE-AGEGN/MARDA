import pytest

from backend.application.social_hub import (
    SocialHubConflictError,
    SocialHubService,
)
from backend.core.config import Settings
from backend.database.connection import Database


@pytest.fixture
def database(tmp_path) -> Database:
    database = Database(
        Settings(
            project_root=tmp_path,
            data_dir=tmp_path / "app-data",
        )
    )
    database.initialize()
    return database


@pytest.fixture
def social_hub(database: Database) -> SocialHubService:
    return SocialHubService(database)


def test_account_references_are_not_reported_as_connected_and_are_audited(
    social_hub: SocialHubService,
) -> None:
    account = social_hub.create_account(
        "local",
        platform="telegram",
        account_identifier="@example",
        display_name="Example",
    )

    assert account["connection_status"] == "pending_configuration"
    assert "local account reference only" in account["connection_note"]

    assert social_hub.delete_account("local", str(account["id"]))
    events = social_hub.list_audit_events("local")
    assert [event["event_type"] for event in events] == [
        "social.account_reference.deleted",
        "social.account_reference.created",
    ]
    assert social_hub.list_accounts("local") == []


def test_review_approval_matches_exact_draft_and_cannot_be_reused(
    social_hub: SocialHubService,
) -> None:
    draft = social_hub.create_draft(
        "local",
        platform="linkedin",
        title="Update",
        content="A reviewed draft.",
    )
    pending = social_hub.request_review("local", str(draft["id"]))
    assert pending is not None
    approval_id = str(pending["approval_id"])

    approved = social_hub.decide_review(
        "local",
        str(draft["id"]),
        approval_id,
        decision="approve",
    )

    assert approved is not None
    assert approved["status"] == "approved"
    with pytest.raises(SocialHubConflictError, match="no longer pending"):
        social_hub.decide_review(
            "local",
            str(draft["id"]),
            approval_id,
            decision="approve",
        )


def test_expired_review_cannot_be_approved(
    social_hub: SocialHubService,
    database: Database,
) -> None:
    draft = social_hub.create_draft(
        "local",
        platform="youtube",
        title="Video",
        content="Review this description.",
    )
    pending = social_hub.request_review("local", str(draft["id"]))
    assert pending is not None
    approval_id = str(pending["approval_id"])

    with database.connect() as connection:
        connection.execute(
            "UPDATE approvals SET expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", approval_id),
        )

    with pytest.raises(SocialHubConflictError, match="expired"):
        social_hub.decide_review(
            "local",
            str(draft["id"]),
            approval_id,
            decision="approve",
        )
    with database.connect() as connection:
        approval_state = connection.execute(
            "SELECT state FROM approvals WHERE id = ?",
            (approval_id,),
        ).fetchone()["state"]
    assert approval_state == "expired"
    assert social_hub.get_draft("local", str(draft["id"]))["status"] == "draft"


def test_editing_a_reviewed_draft_invalidates_its_approval(
    social_hub: SocialHubService,
) -> None:
    draft = social_hub.create_draft(
        "local",
        platform="linkedin",
        title="Update",
        content="Original content.",
    )
    pending = social_hub.request_review("local", str(draft["id"]))
    assert pending is not None

    updated = social_hub.update_draft(
        "local",
        str(draft["id"]),
        {"content": "Changed after review."},
    )

    assert updated is not None
    assert updated["status"] == "draft"
    assert updated["approval_status"] == "invalidated"
    with pytest.raises(SocialHubConflictError, match="no longer pending"):
        social_hub.decide_review(
            "local",
            str(draft["id"]),
            str(pending["approval_id"]),
            decision="approve",
        )


def test_audit_history_is_owner_scoped_after_subject_deletion(
    social_hub: SocialHubService,
) -> None:
    draft = social_hub.create_draft(
        "local",
        platform="youtube",
        title="Video",
        content="Description.",
    )
    social_hub.delete_draft("local", str(draft["id"]))

    events = social_hub.list_audit_events("local")

    assert [event["event_type"] for event in events] == [
        "social.draft.deleted",
        "social.draft.created",
    ]
    assert social_hub.list_audit_events("another-owner") == []
