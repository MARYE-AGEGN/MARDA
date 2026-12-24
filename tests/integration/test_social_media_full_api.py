from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.security.credential_store import InMemoryCredentialStore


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
        session_ttl_seconds=300,
        log_level="WARNING",
    )
    app = create_app(
        settings,
        bootstrap_token="test-social-full-bootstrap-token-123456",
        database=Database(settings),
        credential_store=InMemoryCredentialStore(),
    )

    def x_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/2/oauth2/token" in url:
            return httpx.Response(
                200,
                json={
                    "access_token": "x_tok_abc",
                    "refresh_token": "x_ref_xyz",
                    "expires_in": 7200,
                    "scope": "tweet.read tweet.write users.read offline.access",
                },
            )
        if "/2/users/me" in url:
            return httpx.Response(
                200,
                json={"data": {"id": "u_99", "name": "MARDA X", "username": "marda_x", "public_metrics": {"followers_count": 410}}},
            )
        if "/tweets" in url and request.method == "GET":
            return httpx.Response(
                200,
                json={"data": [{"id": "t_1", "text": "Testing biomedical sensor pipelines", "created_at": "2026-12-01T12:00:00Z", "public_metrics": {"impression_count": 900, "like_count": 30, "reply_count": 4, "retweet_count": 2}}]},
            )
        if "/mentions" in url:
            return httpx.Response(
                200,
                json={
                    "data": [{"id": "m_1", "text": "@marda_x Great post! Could we collaborate on a sensor demo?", "author_id": "a_1", "conversation_id": "conv_1", "created_at": "2026-12-02T12:00:00Z"}],
                    "includes": {"users": [{"id": "a_1", "name": "Dana Researcher", "username": "dana_r"}]},
                },
            )
        if "/2/tweets" in url and request.method == "POST":
            return httpx.Response(201, json={"data": {"id": "t_new_88"}})
        return httpx.Response(404)

    app.state.social_hub_service.registry.set_transport("x", httpx.MockTransport(x_handler))

    with TestClient(app) as test_client:
        yield test_client


def auth(client: TestClient) -> None:
    client.headers.update({"Origin": "http://127.0.0.1:8000"})
    resp = client.post(
        "/api/v1/session",
        json={"bootstrap_token": "test-social-full-bootstrap-token-123456"},
    )
    assert resp.status_code == 200


def test_full_social_hub_api_end_to_end_with_mocked_x(client: TestClient) -> None:
    # Unauthenticated access blocked
    assert client.get("/api/v1/social-hub/dashboard").status_code == 401
    assert client.get("/api/v1/social-hub/inbox").status_code == 401

    auth(client)

    # Configure OAuth App & check secret is never returned
    cfg = client.put(
        "/api/v1/social-hub/oauth-apps/x",
        json={"client_id": "x_client_123", "client_secret": "x_secret_hidden"},
    )
    assert cfg.status_code == 200
    assert "x_secret_hidden" not in cfg.text

    # Start OAuth & handle callback
    start = client.post("/api/v1/social-hub/oauth/connect", json={"platform": "x"}).json()
    cb = client.get(
        f"/api/v1/social-hub/oauth/x/callback?state={start['state']}&code=code_999",
        follow_redirects=False,
    )
    assert cb.status_code == 303
    assert "social_oauth_result=connected" in cb.headers["location"]

    # Account listed & capabilities evaluated
    accounts = client.get("/api/v1/social-hub/accounts").json()
    assert len(accounts) == 1
    acc_id = accounts[0]["id"]
    assert accounts[0]["connection_status"] == "connected"
    assert "x_tok_abc" not in str(accounts)

    # Sync account -> pulls posts, mentions, analytics, notifications
    sync_res = client.post(f"/api/v1/social-hub/accounts/{acc_id}/sync")
    assert sync_res.status_code == 200
    assert sync_res.json()["items_new"] == 1

    # Dashboard & Activity Feed
    dash = client.get("/api/v1/social-hub/dashboard").json()
    assert dash["connected_accounts"] == 1
    assert dash["total_audience_aggregate"] == 410

    # Inbox, AI response draft, approval & reply send
    inbox = client.get("/api/v1/social-hub/inbox").json()
    assert len(inbox) == 1
    item_id = inbox[0]["id"]

    resp_draft = client.post(
        f"/api/v1/social-hub/inbox/{item_id}/responses",
        json={"style": "friendly", "reply_mode": "public"},
    ).json()
    # Unapproved send rejected
    assert client.post(f"/api/v1/social-hub/responses/{resp_draft['id']}/send").status_code == 409
    # Approve & send
    sent = client.post(
        f"/api/v1/social-hub/responses/{resp_draft['id']}/send",
        json={"approve_now": True},
    )
    assert sent.status_code == 200
    assert sent.json()["status"] == "sent"

    # Stage & approve & publish post
    staged = client.post(
        "/api/v1/social-hub/publications",
        json={
            "account_ids": [acc_id],
            "title": "Biomedical update",
            "content": "Testing real-time wearable sensor telemetry.",
        },
    )
    assert staged.status_code == 201
    pub_id = staged.json()[0]["id"]
    assert client.post(f"/api/v1/social-hub/publications/{pub_id}/publish").status_code == 409
    assert client.post(f"/api/v1/social-hub/publications/{pub_id}/decision", json={"decision": "approve"}).status_code == 200
    pub_done = client.post(f"/api/v1/social-hub/publications/{pub_id}/publish")
    assert pub_done.status_code == 200
    assert pub_done.json()["status"] == "published"

    # Reports & PDF/CSV/XLSX export
    rep = client.post("/api/v1/social-hub/reports/generate", json={"period_type": "weekly"}).json()
    assert client.get(f"/api/v1/social-hub/reports/{rep['id']}/export?format=csv").status_code == 200
    assert client.get(f"/api/v1/social-hub/reports/{rep['id']}/export?format=xlsx").status_code == 200
    assert client.get(f"/api/v1/social-hub/reports/{rep['id']}/export?format=pdf").status_code == 200

    # AI Social Manager command & Chat integration
    cmd = client.post("/api/v1/social-hub/assistant/command", json={"command": "Show all business enquiries."})
    assert cmd.status_code == 200
    assert cmd.json()["handled"] is True
    chat_cmd = client.post("/api/v1/chat", json={"message": "Summarise my social media activity today."})
    assert chat_cmd.status_code == 202

    # Disconnecting revokes tokens cleanly
    disc = client.post(f"/api/v1/social-hub/accounts/{acc_id}/disconnect?confirmed=true")
    assert disc.status_code == 200
    assert disc.json()["connection_status"] == "disconnected"


def test_gmail_wiring_oauth_callback_denial_and_all_8_platforms_validation(client: TestClient) -> None:
    auth(client)

    # 1. Verify all 11 platforms registered with honest capability matrices
    platforms = client.get("/api/v1/social-hub/platforms").json()
    by_name = {p["platform"]: p for p in platforms}
    assert set(by_name.keys()) == {
        "linkedin", "facebook", "instagram", "youtube",
        "tiktok", "x", "telegram", "gmail",
        "whatsapp", "threads", "reddit",
    }
    assert by_name["telegram"]["auth_method"] == "bot_token"
    assert by_name["gmail"]["auth_method"] == "gmail_bridge"
    # TikTok video required & YouTube title required validation
    tt_draft = client.post(
        "/api/v1/social-hub/drafts",
        json={"platform": "tiktok", "title": "Clip", "content": "No video attached"},
    ).json()
    tt_val = client.post(f"/api/v1/social-hub/drafts/{tt_draft['id']}/validate").json()
    assert tt_val["valid"] is False
    assert tt_val["manual_workflow_required"] is True

    yt_draft = client.post(
        "/api/v1/social-hub/drafts",
        json={"platform": "youtube", "title": "Sensor Video", "content": "Details", "content_type": "video"},
    ).json()
    yt_val = client.post(f"/api/v1/social-hub/drafts/{yt_draft['id']}/validate").json()
    assert yt_val["manual_workflow_required"] is True

    # 2. OAuth callback denial & invalid state handling
    client.put(
        "/api/v1/social-hub/oauth-apps/facebook",
        json={"client_id": "fb_app_1", "client_secret": "fb_secret_1"},
    )
    fb_start = client.post("/api/v1/social-hub/oauth/connect", json={"platform": "facebook"}).json()
    denied = client.get(
        f"/api/v1/social-hub/oauth/facebook/callback?state={fb_start['state']}&error=access_denied",
        follow_redirects=False,
    )
    assert denied.status_code == 303
    assert "social_oauth_result=denied" in denied.headers["location"]

    invalid = client.get(
        "/api/v1/social-hub/oauth/facebook/callback?state=bad_state&code=123",
        follow_redirects=False,
    )
    assert invalid.status_code == 303
    assert "social_oauth_result=failed" in invalid.headers["location"]

    # 3. Wired Gmail routes + linking + syncing into Unified Inbox
    def gmail_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(
                200,
                json={
                    "access_token": "gm_access_1",
                    "refresh_token": "gm_refresh_1",
                    "expires_in": 3600,
                    "scope": "https://www.googleapis.com/auth/gmail.readonly https://www.googleapis.com/auth/gmail.send",
                },
            )
        if "/profile" in url:
            return httpx.Response(200, json={"emailAddress": "owner@example.org"})
        if url.endswith("/messages") or "/messages?" in url:
            return httpx.Response(200, json={"messages": [{"id": "gm_msg_1"}]})
        if "/messages/gm_msg_1" in url:
            return httpx.Response(
                200,
                json={
                    "id": "gm_msg_1",
                    "snippet": "Partnership enquiry",
                    "payload": {
                        "headers": [
                            {"name": "From", "value": "Partner <partner@example.org>"},
                            {"name": "Subject", "value": "Collaboration Proposal"},
                            {"name": "Date", "value": "Thu, 03 Dec 2026 10:00:00 +0000"},
                        ],
                        "mimeType": "text/plain",
                        "body": {"data": "V2UgY291bGQgbG92ZSB0byBjb2xsYWJvcmF0ZSBvbiBiaW9tZWRpY2FsIHNlbnNvcnMh"},
                    },
                },
            )
        return httpx.Response(404)

    client.app.state.gmail_service._http_transport = httpx.MockTransport(gmail_handler)
    gm_cfg = client.put(
        "/api/v1/social-hub/gmail/oauth-client",
        json={"client_id": "12345.apps.googleusercontent.com", "client_secret": "gm_sec"},
    )
    assert gm_cfg.status_code == 200
    gm_start = client.post("/api/v1/social-hub/gmail/connect").json()
    state = gm_start["authorization_url"].split("state=")[1].split("&")[0]
    gm_cb = client.get(
        f"/api/v1/social-hub/gmail/oauth/callback?state={state}&code=gm_code_1",
        follow_redirects=False,
    )
    assert gm_cb.status_code == 303
    assert "gmail_result=connected" in gm_cb.headers["location"]

    accounts = client.get("/api/v1/social-hub/accounts").json()
    gm_acc = next(a for a in accounts if a["platform"] == "gmail")
    gm_sync = client.post(f"/api/v1/social-hub/accounts/{gm_acc['id']}/sync")
    assert gm_sync.status_code == 200
    assert gm_sync.json()["items_new"] == 1

    gm_inbox = client.get("/api/v1/social-hub/inbox?platform=gmail").json()
    assert len(gm_inbox) == 1
    assert gm_inbox[0]["item_type"] == "email"
    assert gm_inbox[0]["is_opportunity"] is True

    # 4. Platform default_redirect_uri & connect-token endpoint
    platforms = {p["platform"]: p for p in client.get("/api/v1/social-hub/platforms").json()}
    assert platforms["gmail"]["default_redirect_uri"].endswith("/api/v1/social-hub/gmail/oauth/callback")
    assert platforms["linkedin"]["default_redirect_uri"].endswith("/api/v1/social-hub/oauth/linkedin/callback")

    def fb_handler(request: httpx.Request) -> httpx.Response:
        if "/me/accounts" in str(request.url):
            return httpx.Response(
                200,
                json={"data": [{"id": "pg_100", "name": "MARDA Research Page", "username": "mardapage", "access_token": "fb_page_tok_999", "followers_count": 320}]},
            )
        return httpx.Response(404)

    client.app.state.social_hub_service.registry.set_transport("facebook", httpx.MockTransport(fb_handler))
    tok_resp = client.post(
        "/api/v1/social-hub/accounts/facebook/connect-token",
        json={"access_token": "fb_user_tok_123", "scopes": ["pages_show_list", "pages_manage_posts"]},
    )
    assert tok_resp.status_code == 201
    fb_acc = tok_resp.json()
    assert fb_acc["connection_status"] == "connected"
    assert fb_acc["display_name"] == "MARDA Research Page"
    assert "fb_user_tok_123" not in tok_resp.text
    assert "fb_page_tok_999" not in tok_resp.text


