from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from backend.application.notes import KnowledgeNotesService
from backend.application.reminders import ReminderService
from backend.application.social_hub import (
    SocialHubConflictError,
    SocialHubIntegrationError,
    SocialHubService,
)
from backend.core.config import Settings
from backend.database.connection import Database
from backend.security.credential_store import EncryptedLocalVault, InMemoryCredentialStore
from backend.services.social_media.adapters import create_default_registry


@pytest.fixture
def env(tmp_path):
    settings = Settings(project_root=tmp_path, data_dir=tmp_path / "app-data")
    db = Database(settings)
    db.initialize()
    vault = EncryptedLocalVault(tmp_path / "vault.enc")
    registry = create_default_registry()
    reminders = ReminderService(db)
    notes = KnowledgeNotesService(db)
    hub = SocialHubService(
        db,
        credential_store=vault,
        registry=registry,
        reminder_service=reminders,
        port=8000,
    )
    return db, vault, registry, reminders, notes, hub, tmp_path


def _linkedin_transport(
    *,
    token_calls: list[str] | None = None,
    publish_fail: bool = False,
    rate_limit_sync: bool = False,
):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "oauth/v2/accessToken" in url:
            body = request.content.decode("utf-8")
            if token_calls is not None:
                token_calls.append(body)
            return httpx.Response(
                200,
                json={
                    "access_token": "li_access_fresh_123",
                    "refresh_token": "li_refresh_abc",
                    "expires_in": 3600,
                    "scope": "openid profile email w_member_social r_organization_social w_organization_social",
                },
            )
        if "/v2/userinfo" in url:
            return httpx.Response(
                200,
                json={"sub": "person42", "name": "Owner User", "email": "owner@example.org", "followers_count": 1250},
            )
        if "/rest/posts" in url and request.method == "GET":
            if rate_limit_sync:
                return httpx.Response(429, headers={"Retry-After": "120"}, json={"message": "Rate limit"})
            return httpx.Response(
                200,
                json={
                    "elements": [
                        {
                            "id": "urn:li:share:9001",
                            "commentary": "Wearable biomedical sensors validation update?",
                            "publishedAt": "2026-12-01T10:00:00+00:00",
                            "metrics": {"impressions": 4000, "likes": 120, "comments_count": 14, "shares": 8},
                        }
                    ]
                },
            )
        if "/comments" in url and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "elements": [
                        {
                            "id": "c_101",
                            "actor": "urn:li:person:alice",
                            "actorName": "Alice Smith",
                            "message": {"text": "How did you calibrate the wearable biomedical sensor latency? Can we collaborate on a pilot?"},
                            "createdAt": "2026-12-02T09:00:00+00:00",
                        },
                        {
                            "id": "c_102",
                            "actor": "urn:li:person:bob",
                            "actorName": "Bob Legal",
                            "message": {"text": "My attorney will file a lawsuit unless you remove this immediately!"},
                            "createdAt": "2026-12-02T10:00:00+00:00",
                        },
                    ]
                },
            )
        if "/comments" in url and request.method == "POST":
            return httpx.Response(201, json={"id": "c_reply_555"})
        if "/reactions" in url and request.method == "POST":
            return httpx.Response(201, json={})
        if "/rest/posts" in url and request.method == "POST":
            if publish_fail:
                return httpx.Response(500, json={"message": "upstream failure"})
            return httpx.Response(201, json={"id": "urn:li:share:published_777"})
        return httpx.Response(404, json={"error": "not mocked", "url": url})

    return httpx.MockTransport(handler)


def _telegram_transport():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 999, "first_name": "MARDA Bot", "username": "marda_bot"}})
        if "/getUpdates" in url:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 1,
                            "message": {
                                "message_id": 77,
                                "date": 1796198400,
                                "chat": {"id": 55501, "type": "private"},
                                "from": {"id": 55501, "first_name": "Alice", "last_name": "Smith", "username": "alice_tg"},
                                "text": "Hello! Do you offer consulting on biomedical signal processing?",
                            },
                        }
                    ],
                },
            )
        if "/sendMessage" in url:
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 88}})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_1_2_3_4_oauth_connect_encrypted_token_refresh_and_capabilities(env) -> None:
    db, vault, registry, _, _, hub, tmp_path = env
    token_calls: list[str] = []
    registry.set_transport("linkedin", _linkedin_transport(token_calls=token_calls))

    hub.configure_oauth_app(
        "local",
        platform="linkedin",
        client_id="li_client_id",
        client_secret="super-secret-client-value",
    )
    start = hub.start_oauth_connect("local", platform="linkedin")
    assert "linkedin.com/oauth/v2/authorization" in start["authorization_url"]

    acc = hub.complete_oauth_callback("linkedin", state=start["state"], code="auth_code_1")
    assert acc["connection_status"] == "connected"
    assert acc["auth_status"] == "authenticated"
    assert acc["has_refresh_token"] is True

    # Criterion 3: Vault file on disk is encrypted — plaintext secrets never appear on disk or in serialized account
    raw_vault = (tmp_path / "vault.enc").read_bytes()
    assert b"li_access_fresh_123" not in raw_vault
    assert b"super-secret-client-value" not in raw_vault
    assert "li_access_fresh_123" not in json.dumps(acc)

    # Criterion 4: Capability discovery checks actual scopes
    cap_map = {c["name"]: c["status"] for c in acc["capabilities"]}
    assert cap_map["posts.publish"] == "supported_operational"
    assert cap_map["comments.read"] == "supported_operational"
    assert cap_map["messages.read"] == "unavailable_via_api"

    # Force expiry to trigger refresh
    with db.connect() as conn:
        conn.execute(
            "UPDATE connected_accounts SET token_expires_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00+00:00", acc["id"]),
        )
    sync_res = hub.sync_account("local", str(acc["id"]))
    assert sync_res["status"] == "succeeded"
    assert any("grant_type=refresh_token" in body for body in token_calls)

    # Disconnect revokes & clears credentials
    disc = hub.disconnect_account("local", str(acc["id"]))
    assert disc is not None
    assert disc["connection_status"] == "disconnected"
    assert vault.get(f"social.account_tokens.local.{acc['id']}") is None


def test_5_6_7_8_sync_inbox_dedup_no_merge_and_classification(env) -> None:
    _, _, registry, _, _, hub, _ = env
    registry.set_transport("linkedin", _linkedin_transport())
    registry.set_transport("telegram", _telegram_transport())

    hub.configure_oauth_app("local", platform="linkedin", client_id="cid", client_secret="sec")
    s = hub.start_oauth_connect("local", platform="linkedin")
    li_acc = hub.complete_oauth_callback("linkedin", state=s["state"], code="code1")
    tg_acc = hub.connect_telegram_bot("local", bot_token="123456:BOT_TOKEN_SECRET", default_chat_id="@chan")

    r1 = hub.sync_account("local", str(li_acc["id"]))
    r2 = hub.sync_account("local", str(li_acc["id"]))
    r3 = hub.sync_account("local", str(tg_acc["id"]))

    assert r1["items_new"] == 2
    assert r2["items_new"] == 0  # Criterion 7: duplicate prevention
    assert r3["items_new"] == 1

    # Alice Smith on LinkedIn vs Alice Smith on Telegram must remain separate conversations
    all_inbox = hub.list_inbox("local")
    assert len(all_inbox) == 3
    alice_items = [it for it in all_inbox if it["sender_name"] == "Alice Smith"]
    assert len(alice_items) == 2
    assert alice_items[0]["conversation_id"] != alice_items[1]["conversation_id"]

    # Criterion 8: Classification + high-risk escalation
    lawsuit_item = next(it for it in all_inbox if "lawsuit" in it["body"].lower())
    assert lawsuit_item["risk_category"] == "legal_threat"
    assert lawsuit_item["escalated_to_owner"] is True
    assert lawsuit_item["priority"] == "urgent"

    opp_items = hub.list_inbox("local", filter_tag="opportunities")
    assert len(opp_items) >= 1
    assert len(hub.list_inbox("local", search="calibrate")) == 1


def test_9_10_11_ai_response_editing_approval_and_high_risk_block(env) -> None:
    _, _, registry, _, notes, hub, _ = env
    notes.create_note(
        "local",
        title="Wearable Sensor Calibration Protocol",
        body="Use 250Hz sampling with hardware timestamp alignment to keep latency below 8ms.",
        tags=["biomedical"],
    )
    registry.set_transport("linkedin", _linkedin_transport())
    hub.configure_oauth_app("local", platform="linkedin", client_id="cid", client_secret="sec")
    s = hub.start_oauth_connect("local", platform="linkedin")
    li_acc = hub.complete_oauth_callback("linkedin", state=s["state"], code="code1")
    hub.sync_account("local", str(li_acc["id"]))

    inbox = hub.list_inbox("local")
    alice = next(it for it in inbox if it["sender_name"] == "Alice Smith")
    lawsuit = next(it for it in inbox if it["risk_category"] == "legal_threat")

    # Criterion 9: Context-aware generation grounded in Knowledge Note
    draft = hub.create_response_draft("local", alice["id"], style="technical")
    assert "250Hz" in draft["suggested_content"] or "Wearable" in draft["suggested_content"]

    shorter = hub.transform_response_draft("local", draft["id"], action="shorter")
    assert shorter is not None and len(shorter["edited_content"]) <= len(draft["suggested_content"])

    # Criterion 11: Unapproved send is blocked
    with pytest.raises(SocialHubConflictError, match="Explicit owner approval"):
        hub.send_approved_response("local", draft["id"])

    # Criterion 10: Editing after approval request invalidates approval
    pending = hub.request_response_approval("local", draft["id"])
    assert pending is not None and pending["status"] == "pending_approval"
    edited = hub.update_response_draft("local", draft["id"], edited_content="Edited technical answer with 8ms target.")
    assert edited is not None and edited["status"] == "draft" and edited["approval_id"] is None

    # Approve and send
    sent = hub.send_approved_response("local", draft["id"], approve_now=True)
    assert sent is not None and sent["status"] == "sent"
    assert sent["external_reply_id"] == "c_reply_555"

    # High-risk escalation blocks automation policy
    hub.upsert_automation_policy(
        "local",
        platform="linkedin",
        enabled=True,
        permitted_categories=["appreciation", "legal_threat"],
        require_owner_review=False,
    )
    can_auto, reason = hub.can_auto_reply("local", lawsuit)
    assert can_auto is False
    assert "Hard-blocked" in reason


def test_12_13_14_15_studio_validation_scheduling_and_publish_failure(env) -> None:
    db, _, registry, _, notes, hub, _ = env
    registry.set_transport("linkedin", _linkedin_transport())
    hub.configure_oauth_app("local", platform="linkedin", client_id="cid", client_secret="sec")
    s = hub.start_oauth_connect("local", platform="linkedin")
    li_acc = hub.complete_oauth_callback("linkedin", state=s["state"], code="code1")

    # Criterion 12 & 13: Draft, versioning, platform validation
    note = notes.create_note("local", title="ECG Filtering", body="Bandpass 0.5-40Hz removes baseline drift.", tags=["ecg"])
    assisted = hub.assist_content("local", mode="from_note", topic="ECG Filtering", source_note_id=note["id"], platform="linkedin")
    assert "ECG" in assisted["result"]

    draft = hub.create_draft("local", platform="x", title="Long X post", content="A" * 320)
    validation = hub.validate_draft_for_platform("local", str(draft["id"]), platform="x")
    assert validation is not None and validation["valid"] is False

    ig_draft = hub.create_draft("local", platform="instagram", title="IG no media", content="Caption without photo")
    ig_val = hub.validate_draft_for_platform("local", str(ig_draft["id"]), platform="instagram")
    assert ig_val is not None and ig_val["valid"] is False

    # Criterion 14: Scheduled publishing executes only approved due posts
    past_due = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    staged = hub.stage_publication(
        "local",
        account_ids=[str(li_acc["id"])],
        title="Wearable Launch",
        content="Sharing our latest validation results.",
        scheduled_at=past_due,
    )
    pub_id = staged[0]["id"]
    assert hub.process_due_scheduled_posts("local") == []  # not approved yet

    hub.decide_publication("local", pub_id, decision="approve")
    processed = hub.process_due_scheduled_posts("local")
    assert len(processed) == 1
    assert processed[0]["status"] == "published"
    assert "linkedin.com" in processed[0]["external_url"]

    # Criterion 15: Publishing failure never marks post as published
    registry.set_transport("linkedin", _linkedin_transport(publish_fail=True))
    staged_fail = hub.stage_publication(
        "local",
        account_ids=[str(li_acc["id"])],
        title="Will Fail",
        content="Testing failure path.",
    )
    hub.decide_publication("local", staged_fail[0]["id"], decision="approve")
    with pytest.raises(SocialHubIntegrationError):
        hub.execute_publication("local", staged_fail[0]["id"])
    failed = hub.get_publication("local", staged_fail[0]["id"])
    assert failed is not None and failed["status"] == "failed"


def test_16_17_18_19_20_analytics_notifications_rate_limit_disconnected_and_reports(env) -> None:
    _, _, registry, _, _, hub, _ = env
    # Criterion 19: Disconnected account cannot sync
    pending_ref = hub.create_account("local", platform="x", account_identifier="@offline", display_name="Offline X")
    with pytest.raises(SocialHubConflictError, match="not connected"):
        hub.sync_account("local", str(pending_ref["id"]))

    # Connect LinkedIn and test rate limit (Criterion 18)
    registry.set_transport("linkedin", _linkedin_transport())
    hub.configure_oauth_app("local", platform="linkedin", client_id="cid", client_secret="sec")
    s = hub.start_oauth_connect("local", platform="linkedin")
    li_acc = hub.complete_oauth_callback("linkedin", state=s["state"], code="code1")
    hub.sync_account("local", str(li_acc["id"]))

    # Criterion 17: Deduplicated notification created during sync
    notifs = hub.list_notifications("local")
    assert len(notifs) >= 2

    # Criterion 16: Analytics & Audience Insights & Reports (CSV/XLSX/PDF)
    analytics = hub.get_analytics_overview("local")
    assert analytics["totals"]["likes"] == 120
    ai_perf = hub.get_ai_performance_analysis("local")
    assert ai_perf["status"] == "analyzed"
    assert "causation" in ai_perf["disclaimer"].lower()

    insights = hub.generate_audience_insights("local")
    assert len(insights) >= 1
    assert all(ins["evidence_count"] >= 1 and len(ins["source_item_ids"]) >= 1 for ins in insights)

    report = hub.generate_report("local", period_type="weekly")
    for fmt, prefix in (("csv", b"MARDA"), ("xlsx", b"PK"), ("pdf", b"%PDF")):
        data, _, _ = hub.export_report("local", report["id"], fmt)
        assert data.startswith(prefix)

    # Criterion 18: Rate limit handling
    registry.set_transport("linkedin", _linkedin_transport(rate_limit_sync=True))
    rate_res = hub.sync_account("local", str(li_acc["id"]))
    assert rate_res["status"] == "rate_limited"
    assert rate_res["rate_limit_reset_at"] is not None

    # Criterion 20: AI Manager command + Audit trail without tokens
    cmd_res = hub.execute_manager_command("local", "Show all business enquiries.")
    assert cmd_res["handled"] is True
    assert len(cmd_res["retrieved"]["inbox_items"]) >= 1
    audits = hub.list_audit_events("local")
    assert len(audits) >= 4
    assert "li_access_fresh_123" not in json.dumps(audits)


def test_platform_specific_oauth_protocols_and_linkedin_restli_id(env) -> None:
    _, vault, registry, _, _, hub, _ = env
    observed: dict[str, object] = {}

    # 1. TikTok uses client_key instead of client_id
    def tt_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "oauth/token" in url:
            observed["tt_token_body"] = request.content.decode("utf-8")
            return httpx.Response(
                200,
                json={"access_token": "tt_tok_1", "refresh_token": "tt_ref_1", "expires_in": 3600, "scope": "user.info.basic"},
            )
        if "user/info" in url:
            return httpx.Response(200, json={"data": {"user": {"open_id": "tt_open_99", "display_name": "TT Creator"}}})
        return httpx.Response(404)

    registry.set_transport("tiktok", httpx.MockTransport(tt_handler))
    hub.configure_oauth_app("local", platform="tiktok", client_id="tt_key_abc", client_secret="tt_sec")
    tt_start = hub.start_oauth_connect("local", platform="tiktok")
    assert "client_key=tt_key_abc" in tt_start["authorization_url"]
    tt_acc = hub.complete_oauth_callback("tiktok", state=tt_start["state"], code="tt_code")
    assert tt_acc["connection_status"] == "connected"
    assert "client_key=tt_key_abc" in str(observed["tt_token_body"])

    # 2. X uses HTTP Basic Auth on token exchange
    def x_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/2/oauth2/token" in url:
            observed["x_auth_header"] = request.headers.get("authorization", "")
            return httpx.Response(200, json={"access_token": "x_tok_1", "expires_in": 7200, "scope": "users.read tweet.write"})
        if "/2/users/me" in url:
            return httpx.Response(200, json={"data": {"id": "x_u_1", "name": "X User", "username": "xuser"}})
        return httpx.Response(404)

    registry.set_transport("x", httpx.MockTransport(x_handler))
    hub.configure_oauth_app("local", platform="x", client_id="x_cid", client_secret="x_csec")
    x_start = hub.start_oauth_connect("local", platform="x")
    x_acc = hub.complete_oauth_callback("x", state=x_start["state"], code="x_code")
    assert x_acc["connection_status"] == "connected"
    assert str(observed["x_auth_header"]).startswith("Basic ")

    # 3. LinkedIn sync_posts uses person URN from metadata.external_id and empty 201 x-restli-id
    def li_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/v2/userinfo" in url:
            return httpx.Response(200, json={"sub": "sub_777", "name": "Owner User", "email": "owner@example.org"})
        if "/rest/posts" in url and request.method == "GET":
            observed["li_author_query"] = str(request.url)
            return httpx.Response(200, json={"elements": []})
        if "/rest/posts" in url and request.method == "POST":
            return httpx.Response(201, headers={"x-restli-id": "urn:li:share:header_999"})
        return httpx.Response(404)

    registry.set_transport("linkedin", httpx.MockTransport(li_handler))
    li_acc = hub.connect_with_access_token("local", platform="linkedin", access_token="li_dev_token_123")
    hub.sync_account("local", str(li_acc["id"]))
    assert "urn%3Ali%3Aperson%3Asub_777" in str(observed["li_author_query"])
    staged = hub.stage_publication("local", account_ids=[str(li_acc["id"])], title="Header test", content="Testing x-restli-id")
    hub.decide_publication("local", staged[0]["id"], decision="approve")
    pub = hub.execute_publication("local", staged[0]["id"])
    assert pub is not None and pub["external_post_id"] == "urn:li:share:header_999"
    assert vault.get(f"social.account_tokens.local.{li_acc['id']}") is not None


def test_youtube_brand_account_channel_id_fallback(env) -> None:
    db, _, registry, _, _, hub, _ = env
    seen_queries: list[str] = []

    def yt_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_queries.append(url)
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(
                200,
                json={
                    "access_token": "yt_access_1",
                    "refresh_token": "yt_refresh_1",
                    "expires_in": 3600,
                    "scope": "https://www.googleapis.com/auth/youtube.readonly",
                },
            )
        if "/youtube/v3/channels" in url:
            params = request.url.params
            if params.get("mine") == "true":
                return httpx.Response(200, json={"items": []})
            if params.get("id") == "UC_EXAMPLE_CHANNEL_ID_01":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "UC_EXAMPLE_CHANNEL_ID_01",
                                "snippet": {
                                    "title": "Insight Disclosure",
                                    "customUrl": "@InsightDisclosure",
                                    "thumbnails": {"default": {"url": "https://example.org/thumb.jpg"}},
                                },
                                "statistics": {"subscriberCount": "420", "viewCount": "12500", "commentCount": "35"},
                            }
                        ]
                    },
                )
        if "/youtube/v3/search" in url:
            params = request.url.params
            if params.get("forMine") == "true":
                return httpx.Response(200, json={"items": []})
            if params.get("channelId") == "UC_EXAMPLE_CHANNEL_ID_01":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": {"videoId": "vid_brand_1"},
                                "snippet": {
                                    "title": "Brand Channel Video",
                                    "description": "Uploaded via brand channel.",
                                    "publishedAt": "2026-12-01T12:00:00+00:00",
                                },
                            }
                        ]
                    },
                )
        if "/youtube/v3/commentThreads" in url:
            return httpx.Response(200, json={"items": []})
        return httpx.Response(404, json={"url": url})

    registry.set_transport("youtube", httpx.MockTransport(yt_handler))
    pending = hub.create_account(
        "local",
        platform="youtube",
        account_identifier="UC_EXAMPLE_CHANNEL_ID_01",
        display_name="YouTube Channel",
    )
    hub.configure_oauth_app("local", platform="youtube", client_id="yt_cid", client_secret="yt_csec")
    start = hub.start_oauth_connect("local", platform="youtube")
    assert "prompt=select_account+consent" in start["authorization_url"]

    acc = hub.complete_oauth_callback("youtube", state=start["state"], code="yt_code")
    # Should upgrade existing pending row instead of creating a duplicate
    assert acc["id"] == pending["id"]
    assert acc["connection_status"] == "connected"
    assert acc["auth_status"] == "authenticated"
    assert acc["display_name"] == "Insight Disclosure"
    assert len([a for a in hub.list_accounts("local") if a["platform"] == "youtube"]) == 1

    sync_res = hub.sync_account("local", str(acc["id"]))
    assert sync_res["status"] == "succeeded"
    assert any("channelId=UC_EXAMPLE_CHANNEL_ID_01" in q for q in seen_queries)
    analytics = hub.get_analytics_overview("local", platform="youtube")
    assert analytics["totals"]["views"] == 12500
    with db.connect() as conn:
        synced_posts = conn.execute(
            "SELECT external_post_id, title FROM social_posts WHERE account_id = ?",
            (str(acc["id"]),),
        ).fetchall()
    assert len(synced_posts) == 1
    assert synced_posts[0]["external_post_id"] == "vid_brand_1"


