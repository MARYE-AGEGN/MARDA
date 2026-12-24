from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.application.chat import LOCAL_OWNER_ID
from backend.application.events import EventBroker
from backend.application.gmail import GmailService
from backend.application.reminders import ReminderService
from backend.application.social_hub import SocialHubService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.application.calendar_events import CalendarEventsService
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.providers.gemini import GeminiProvider
from backend.security.credential_store import CredentialStore
from backend.services.personal.ai_usage import AIUsageLedger
from backend.services.personal.desktop_control import DesktopAndVoiceService
from backend.services.personal.gemini_agent import GeminiAgentOrchestrator
from backend.services.personal.knowledge import KnowledgeLibraryService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.permissions import PermissionBroker
from backend.services.personal.planner import PlannerService
from backend.services.personal.projects import ProjectService
from backend.services.personal.settings_store import SettingsStore
from backend.services.personal.voice_media import VoiceMediaService
from backend.services.personal.windows_desktop import WindowsDesktopService
from backend.services.social_media.adapters import (
    RedditAdapter,
    TelegramAdapter,
    ThreadsAdapter,
    WhatsAppAdapter,
)


class _MemCredentialStore(CredentialStore):
    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self._store.get(name)

    def set(self, name: str, value: str) -> None:
        self._store[name] = value

    def delete(self, name: str) -> None:
        self._store.pop(name, None)


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path,
        port=8000,
        session_ttl_seconds=3600,
        ai_provider="none",
        ai_model="",
    )


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def test_migration_and_11_platforms_whatsapp_threads_reddit_adapters(tmp_path: Path) -> None:
    db = Database(_make_settings(tmp_path))
    db.initialize()
    creds = _MemCredentialStore()
    hub = SocialHubService(db, credential_store=creds)

    for plat in ("whatsapp", "threads", "reddit"):
        d = hub.create_draft(
            LOCAL_OWNER_ID,
            platform=plat,
            title=f"{plat} draft title",
            content=f"Draft body for {plat}",
        )
        assert d["platform"] == plat

    # WhatsApp Cloud API adapter
    wa_sent: list[dict[str, Any]] = []

    def wa_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and "/999888777" in str(req.url):
            return httpx.Response(200, json={"id": "999888777", "display_phone_number": "+1 555-0100", "verified_name": "MARDA Lab"})
        if req.method == "POST" and "/999888777/messages" in str(req.url):
            wa_sent.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, json={"messages": [{"id": "wamid.HBgLMU"}]})
        return httpx.Response(404)

    hub.registry.set_transport("whatsapp", httpx.MockTransport(wa_handler))
    wa_acc = hub.connect_whatsapp_cloud(
        LOCAL_OWNER_ID,
        access_token="wa-cloud-token-123456",
        phone_number_id="999888777",
        default_recipient="+15550199",
    )
    assert wa_acc["connection_status"] == "connected"
    assert "MARDA Lab" in str(wa_acc["display_name"])
    wa_pub = WhatsAppAdapter(http_transport=httpx.MockTransport(wa_handler)).publish_post(
        "wa-cloud-token-123456",
        {"account_identifier": "+1 555-0100", "metadata": {"phone_number_id": "999888777", "default_recipient": "+15550199"}},
        title="Alert",
        content="Gait session starts in 15m",
    )
    assert wa_pub["external_post_id"] == "wamid.HBgLMU"
    assert wa_sent and wa_sent[0]["to"] == "+15550199"

    # Threads adapter
    def th_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.method == "GET" and url.endswith("/me?fields=id%2Cusername%2Cname%2Cthreads_profile_picture_url"):
            return httpx.Response(200, json={"id": "th_1", "username": "marda_th", "name": "MARDA Threads"})
        if req.method == "GET" and "/me/threads" in url:
            return httpx.Response(200, json={"data": [{"id": "post_1", "text": "Biomedical engineering update", "permalink": "https://threads.net/@marda_th/post/1", "timestamp": "2026-12-07T10:00:00+00:00"}]})
        if req.method == "GET" and "/post_1/replies" in url:
            return httpx.Response(200, json={"data": [{"id": "rep_1", "text": "Great study!", "username": "alice", "timestamp": "2026-12-07T10:05:00+00:00", "permalink": "https://threads.net/@alice/post/rep_1"}]})
        if req.method == "POST" and "/threads?" in url:
            return httpx.Response(200, json={"id": "cre_1"})
        if req.method == "POST" and "/threads_publish?" in url:
            return httpx.Response(200, json={"id": "pub_th_1"})
        return httpx.Response(404)

    th = ThreadsAdapter(http_transport=httpx.MockTransport(th_handler))
    assert th.fetch_profile("tok")["username"] == "@marda_th"
    th_inbox = th.sync_inbox("tok", {})
    assert len(th_inbox) == 1 and th_inbox[0]["item_type"] == "reply"
    assert th.publish_post("tok", {"metadata": {"external_id": "th_1"}}, title="", content="Hello Threads")["external_post_id"] == "pub_th_1"

    # Reddit adapter
    def rd_handler(req: httpx.Request) -> httpx.Response:
        assert "User-Agent" in req.headers
        url = str(req.url)
        if "/api/v1/me" in url:
            return httpx.Response(200, json={"id": "t2_9", "name": "marda_research"})
        if "/message/inbox" in url:
            return httpx.Response(200, json={"data": {"children": [{"kind": "t4", "data": {"name": "t4_dm1", "author": "reviewer", "subject": "Gait dataset question", "body": "Can you share the sampling rate?", "new": True, "created_utc": 1796640000}}]}})
        if "/api/comment" in url:
            return httpx.Response(200, json={"json": {"data": {"things": [{"data": {"name": "t1_rep1"}}]}}})
        if "/api/submit" in url:
            return httpx.Response(200, json={"json": {"data": {"name": "t3_sub1", "url": "https://www.reddit.com/r/biomechanics/comments/sub1"}}})
        return httpx.Response(404)

    rd = RedditAdapter(http_transport=httpx.MockTransport(rd_handler))
    assert rd.fetch_profile("tok")["display_name"] == "u/marda_research"
    rd_items = rd.sync_inbox("tok", {})
    assert len(rd_items) == 1 and rd_items[0]["item_type"] == "direct_message" and rd_items[0]["is_read"] is False
    assert rd.reply_to_item("tok", {}, inbox_item={"external_id": "t4_dm1"}, reply_text="200 Hz IMU sampling.")["external_reply_id"] == "t1_rep1"


def test_gmail_search_real_timestamps_threading_and_verify_connection(tmp_path: Path) -> None:
    db = Database(_make_settings(tmp_path))
    db.initialize()
    creds = _MemCredentialStore()
    creds.set("gmail.oauth_client", json.dumps({"client_id": "123.apps.googleusercontent.com", "client_secret": "sec"}))
    creds.set("gmail.oauth_tokens", json.dumps({"refresh_token": "rt_1", "email": "owner@gmail.com"}))

    token_valid = True
    sent_bodies: list[dict[str, Any]] = []

    def gmail_handler(req: httpx.Request) -> httpx.Response:
        nonlocal token_valid
        url = str(req.url)
        if "oauth2.googleapis.com/token" in url:
            if not token_valid:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "gm_acc_1", "expires_in": 3600})
        if url.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "owner@gmail.com", "messagesTotal": 42, "threadsTotal": 20})
        if "/messages/send" in url:
            body = json.loads(req.content.decode("utf-8"))
            sent_bodies.append(body)
            return httpx.Response(200, json={"id": "gm_sent_99", "threadId": body.get("threadId", "thr_1"), "labelIds": ["SENT"]})
        if "/messages/gm_msg_1" in url:
            return httpx.Response(
                200,
                json={
                    "id": "gm_msg_1",
                    "threadId": "thr_bio_1",
                    "internalDate": "1796641200000",
                    "labelIds": ["INBOX", "UNREAD"],
                    "snippet": "Biomedical engineering gait kinetics draft",
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "From", "value": "Dr. Lin <lin@uni.edu>"},
                            {"name": "To", "value": "owner@gmail.com"},
                            {"name": "Subject", "value": "Biomedical Engineering Paper Review"},
                            {"name": "Date", "value": "Mon, 7 Dec 2026 11:00:00 +0000"},
                            {"name": "Message-ID", "value": "<msg1@uni.edu>"},
                        ],
                        "body": {"data": _b64url("Please review the wearable gait analysis section.")},
                    },
                },
            )
        if "/messages" in url:
            return httpx.Response(200, json={"messages": [{"id": "gm_msg_1"}]})
        return httpx.Response(404)

    gm = GmailService(db, 8000, credential_store=creds, http_transport=httpx.MockTransport(gmail_handler))
    hub = SocialHubService(db, credential_store=creds, gmail_service=gm)
    acc = hub.connect_gmail_from_service(LOCAL_OWNER_ID)

    # Verify live positive check
    v_ok = hub.verify_account_connection(LOCAL_OWNER_ID, str(acc["id"]))
    assert v_ok["verified"] is True
    assert v_ok["connection_status"] == "connected"
    assert v_ok["messages_total"] == 42

    # Sync Gmail -> real UNREAD status, threadId, internalDate timestamp
    sync_res = hub.sync_account(LOCAL_OWNER_ID, str(acc["id"]))
    assert sync_res["items_fetched"] == 1 and sync_res["items_new"] == 1
    inbox = hub.list_inbox(LOCAL_OWNER_ID, platform="gmail", search="biomedical engineering")
    assert len(inbox) == 1
    item = inbox[0]
    assert item["is_read"] is False
    assert item["received_at"].startswith("2026-12-07T")
    assert "mail.google.com/mail" in item["original_url"]

    # Draft -> Approve -> Send reply preserves threadId & In-Reply-To without "Re: Re:"
    resp = hub.create_response_draft(LOCAL_OWNER_ID, str(item["id"]), custom_text="Thank you, I have reviewed Section 3.")
    sent = hub.send_approved_response(LOCAL_OWNER_ID, str(resp["id"]), approve_now=True)
    assert sent is not None and sent["status"] == "sent" and sent["external_reply_id"] == "gm_sent_99"
    assert sent_bodies and sent_bodies[0].get("threadId") == "thr_bio_1"
    raw_mime = base64.urlsafe_b64decode(sent_bodies[0]["raw"] + "==").decode("utf-8")
    assert "In-Reply-To: <msg1@uni.edu>" in raw_mime
    assert "Subject: Re: Biomedical Engineering Paper Review" in raw_mime

    # Live revoked/expired credential check marks account expired truthfully
    token_valid = False
    v_exp = hub.verify_account_connection(LOCAL_OWNER_ID, str(acc["id"]))
    assert v_exp["verified"] is False
    assert v_exp["connection_status"] == "expired"


def test_telegram_group_channel_sync_and_verified_publish_url() -> None:
    def tg_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/getUpdates" in url:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 10,
                            "message": {
                                "message_id": 51,
                                "date": 1796640000,
                                "chat": {"id": -10077, "type": "supergroup", "title": "Research Lab", "username": "research_lab"},
                                "from": {"id": 901, "first_name": "Sara"},
                                "text": "Need gait baseline chart before seminar.",
                            },
                        },
                        {
                            "update_id": 11,
                            "channel_post": {
                                "message_id": 88,
                                "date": 1796640500,
                                "chat": {"id": -10099, "type": "channel", "title": "Insight Channel", "username": "Insight_disclosure_channel"},
                                "text": "Weekly digest posted.",
                            },
                        },
                    ],
                },
            )
        if "/sendMessage" in url:
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 102}})
        return httpx.Response(404)

    tg = TelegramAdapter(http_transport=httpx.MockTransport(tg_handler))
    synced = tg.sync_inbox("bot:tok", {})
    assert len(synced) == 2
    assert synced[0]["conversation_type"] == "group_discussion"
    assert synced[0]["original_url"] == "https://t.me/research_lab/51"
    assert synced[1]["conversation_type"] == "channel_post"
    pub = tg.publish_post("bot:tok", {"account_identifier": "@Insight_disclosure_channel", "metadata": {"default_chat_id": "@Insight_disclosure_channel"}}, title="Update", content="Live announcement")
    assert pub["external_post_id"] == "@Insight_disclosure_channel:102"
    assert pub["external_url"] == "https://t.me/Insight_disclosure_channel/102"


def test_gemini_communication_tools_and_approval_safety(tmp_path: Path) -> None:
    db = Database(_make_settings(tmp_path))
    db.initialize()
    creds = _MemCredentialStore()
    creds.set("gmail.oauth_client", json.dumps({"client_id": "123.apps.googleusercontent.com", "client_secret": "sec"}))
    creds.set("gmail.oauth_tokens", json.dumps({"refresh_token": "rt_1", "email": "owner@gmail.com"}))
    events = EventBroker()

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(200, json={"access_token": "gm_acc", "expires_in": 3600})
        if url.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "owner@gmail.com"})
        if "/messages/send" in url:
            return httpx.Response(200, json={"id": "gm_sent_200", "threadId": "thr_2", "labelIds": ["SENT"]})
        if "/messages/m2" in url:
            return httpx.Response(
                200,
                json={
                    "id": "m2",
                    "threadId": "thr_2",
                    "internalDate": "1796642000000",
                    "labelIds": ["INBOX", "UNREAD"],
                    "snippet": "Meeting tomorrow",
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "From", "value": "alex@lab.org"},
                            {"name": "Subject", "value": "Biomedical sensor calibration"},
                            {"name": "Date", "value": "Mon, 7 Dec 2026 11:20:00 +0000"},
                            {"name": "Message-ID", "value": "<m2@lab.org>"},
                        ],
                        "body": {"data": _b64url("Could you confirm tomorrow's 10am calibration?")},
                    },
                },
            )
        if "/messages" in url:
            return httpx.Response(200, json={"messages": [{"id": "m2"}]})
        if "api.linkedin.com/v2/userinfo" in url:
            return httpx.Response(200, json={"sub": "li_1", "name": "Owner", "email": "m@test.org"})
        if "api.linkedin.com/rest/posts" in url and req.method == "GET":
            return httpx.Response(403, json={"message": "Not enough permissions"})
        if "api.linkedin.com/rest/posts" in url and req.method == "POST":
            return httpx.Response(201, json={"id": "urn:li:share:777"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    gm = GmailService(db, 8000, credential_store=creds, http_transport=transport)
    hub = SocialHubService(db, credential_store=creds, event_broker=events, gmail_service=gm)
    hub.registry.set_transport("linkedin", transport)

    gm_acc = hub.connect_gmail_from_service(LOCAL_OWNER_ID)
    li_acc = hub.connect_with_access_token(
        LOCAL_OWNER_ID,
        platform="linkedin",
        access_token="li-token-123456",
        scopes=["openid", "profile", "email", "w_member_social"],
    )

    settings_store = SettingsStore(db)
    tasks = WorkspaceTasksService(db)
    cal = CalendarEventsService(db)
    rems = ReminderService(db)
    knowledge = KnowledgeLibraryService(db)
    notifs = NotificationService(db, events)
    perms = PermissionBroker(db)
    projects = ProjectService(db, tasks, knowledge)
    planner = PlannerService(tasks, cal, rems, projects, None, perms, settings_store)
    win = WindowsDesktopService(_make_settings(tmp_path), perms, enforce_interactive_session=False)
    voice = VoiceMediaService(_make_settings(tmp_path), win)
    desk = DesktopAndVoiceService(_make_settings(tmp_path), db, knowledge, projects, notifs, perms)

    orch = GeminiAgentOrchestrator(
        database=db,
        usage_ledger=AIUsageLedger(db),
        windows_desktop=win,
        voice_media=voice,
        desktop_service=desk,
        broker=perms,
        planner=planner,
        tasks=tasks,
        reminders=rems,
        events=cal,
        knowledge=knowledge,
        notifications=notifs,
        settings=settings_store,
        provider=GeminiProvider("dummy", sync_transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))),
        event_broker=events,
        projects=projects,
        social_hub=hub,
        gmail_service=gm,
    )

    # 1. List accounts with live verification
    accts_res = orch._execute_tool(LOCAL_OWNER_ID, "list_communication_accounts", {"verify_live": True})
    assert accts_res["success"] is True
    assert accts_res["evidence"]["connected_accounts"] == 2

    # 2. Sync LinkedIn -> succeeds profile, surfaces permission boundary warning on posts/comments
    li_sync = orch._execute_tool(LOCAL_OWNER_ID, "sync_communication_inbox", {"platform": "linkedin"})
    assert li_sync["success"] is True
    assert len(li_sync["data"]["warnings"]) >= 1

    # 3. Live Gmail search + Unified Inbox read detail
    gm_search = orch._execute_tool(LOCAL_OWNER_ID, "search_gmail_live", {"query": "calibration", "unread_only": True})
    assert gm_search["success"] is True and gm_search["evidence"]["count"] == 1
    inbox_id = gm_search["data"]["emails"][0]["inbox_item_id"]

    msg_list = orch._execute_tool(LOCAL_OWNER_ID, "list_unified_messages", {"search": "biomedical", "unread_only": True})
    assert msg_list["success"] is True and len(msg_list["data"]["messages"]) == 1

    detail = orch._execute_tool(LOCAL_OWNER_ID, "read_message_detail", {"inbox_item_id": inbox_id})
    assert detail["success"] is True and "10am calibration" in detail["data"]["message"]["body"]

    # 4. Draft -> Regenerate -> Safety refusal when user_confirmed=False -> Approved Send
    drafted = orch._execute_tool(LOCAL_OWNER_ID, "draft_message_reply", {"inbox_item_id": inbox_id, "style": "concise"})
    assert drafted["approval_required"] is True and drafted["data"]["sent"] is False
    resp_id = drafted["evidence"]["response_id"]

    regen = orch._execute_tool(LOCAL_OWNER_ID, "update_or_regenerate_reply_draft", {"response_id": resp_id, "action": "warmer"})
    assert regen["success"] is True

    refused = orch._execute_tool(LOCAL_OWNER_ID, "send_approved_reply", {"response_id": resp_id, "user_confirmed": False})
    assert refused["success"] is False and refused["verified"] is False

    sent = orch._execute_tool(LOCAL_OWNER_ID, "send_approved_reply", {"response_id": resp_id, "user_confirmed": True})
    assert sent["success"] is True and sent["verified"] is True
    assert sent["evidence"]["external_reply_id"] == "gm_sent_200"

    # 5. Social draft -> stage -> preview -> refuse publish unconfirmed -> approved LinkedIn publish
    d_res = orch._execute_tool(LOCAL_OWNER_ID, "create_social_draft", {"platform": "linkedin", "title": "Lab Update", "content": "Published wearable gait benchmark."})
    draft_id = d_res["evidence"]["draft_id"]
    prev = orch._execute_tool(LOCAL_OWNER_ID, "manage_social_content", {"action": "preview_draft", "draft_id": draft_id, "target_platforms": "linkedin,threads"})
    assert prev["success"] is True and "threads" in prev["data"]["preview"]["previews"]

    stage = orch._execute_tool(LOCAL_OWNER_ID, "stage_social_publication", {"draft_id_or_title": draft_id})
    assert stage["approval_required"] is True
    pub_id = stage["evidence"]["publication_id"]

    pub_refused = orch._execute_tool(LOCAL_OWNER_ID, "manage_social_content", {"action": "approve_and_publish", "publication_id": pub_id, "user_confirmed": False})
    assert pub_refused["success"] is False

    pub_ok = orch._execute_tool(LOCAL_OWNER_ID, "manage_social_content", {"action": "approve_and_publish", "publication_id": pub_id, "user_confirmed": True})
    assert pub_ok["success"] is True and pub_ok["verified"] is True
    assert pub_ok["evidence"]["external_post_id"] == "urn:li:share:777"
    assert gm_acc["id"] and li_acc["id"]


def test_gmail_rich_html_sanitization_links_and_active_rendering(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCredentialStore()
    events = EventBroker()

    raw_html = (
        '<div><p>Explore top German universities.</p>'
        '<a href="https://mail.fintiba.com/e3t/Ctc/ZX+113/abc" onclick="alert(1)" style="color:red">FIND YOUR UNIVERSITY</a>'
        '<a href="javascript:alert(2)">Bad JS</a>'
        '<script>window.pwn=1</script>'
        '<img src="https://tracker.example.com/pixel.gif" />'
        '<p>Or read <a href="https://www.daad.de/en/">DAAD Portal</a></p></div>'
    )

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(200, json={"access_token": "tok-primary", "expires_in": 3600})
        if "/profile" in url:
            return httpx.Response(200, json={"emailAddress": "owner.primary@gmail.com"})
        if "/messages/m_rich" in url:
            return httpx.Response(
                200,
                json={
                    "id": "m_rich",
                    "threadId": "thr_rich",
                    "internalDate": str(int(datetime.now(timezone.utc).timestamp() * 1000)),
                    "labelIds": ["INBOX", "UNREAD"],
                    "snippet": "Explore top German universities",
                    "payload": {
                        "mimeType": "multipart/alternative",
                        "headers": [
                            {"name": "From", "value": "Fintiba <info@fintiba.com>"},
                            {"name": "Subject", "value": "Urgent: University Deadlines"},
                            {"name": "Date", "value": "Mon, 7 Dec 2026 08:15:00 +0000"},
                            {"name": "Message-ID", "value": "<m_rich@fintiba.com>"},
                        ],
                        "parts": [
                            {
                                "mimeType": "text/plain",
                                "body": {"data": _b64url("FIND YOUR UNIVERSITY\n(https://mail.fintiba.com/e3t/Ctc/ZX+113/abc)")},
                            },
                            {
                                "mimeType": "text/html",
                                "body": {"data": _b64url(raw_html)},
                            },
                        ],
                    },
                },
            )
        if "/messages" in url:
            return httpx.Response(200, json={"messages": [{"id": "m_rich"}]})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    gm = GmailService(db, 8000, credential_store=creds, http_transport=transport)
    creds.set("gmail.oauth_client", json.dumps({"client_id": "123.apps.googleusercontent.com", "client_secret": "sec"}))
    creds.set("gmail.oauth_tokens", json.dumps({"refresh_token": "ref-primary", "email": "owner.primary@gmail.com"}))
    hub = SocialHubService(db, credential_store=creds, event_broker=events, gmail_service=gm)
    gm_acc = hub.connect_gmail_from_service(LOCAL_OWNER_ID)

    app = create_app(settings, bootstrap_token="test-token-rich-html-001-32-chars-minimum", database=db, credential_store=creds)
    app.state.gmail_service = gm
    app.state.social_hub_service = hub

    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        sess_res = client.post("/api/v1/session", json={"bootstrap_token": "test-token-rich-html-001-32-chars-minimum"})
        assert sess_res.status_code == 200
        sync_res = client.post(f"/api/v1/social-hub/accounts/{gm_acc['id']}/sync")
        assert sync_res.status_code == 200

        feed_res = client.get("/api/v1/social-hub/activity?limit=10")
        assert feed_res.status_code == 200
        items = feed_res.json()
        assert len(items) >= 1
        feed_item = items[0]
        assert feed_item["original_url"].startswith("https://mail.google.com/")
        assert any(lnk["url"] == "https://mail.fintiba.com/e3t/Ctc/ZX+113/abc" for lnk in feed_item["links"])

        inbox_res = client.get("/api/v1/social-hub/inbox")
        assert inbox_res.status_code == 200
        item_id = inbox_res.json()[0]["id"]

        detail_res = client.get(f"/api/v1/social-hub/inbox/{item_id}")
        assert detail_res.status_code == 200
        item = detail_res.json()
        html_body = item["html_body"]
        assert "<script" not in html_body.lower()
        assert "onclick" not in html_body.lower()
        assert "javascript:" not in html_body.lower()
        assert "<img" not in html_body.lower()
        assert 'href="https://mail.fintiba.com/e3t/Ctc/ZX+113/abc"' in html_body
        assert 'target="_blank"' in html_body
        assert any(lnk["label"] == "FIND YOUR UNIVERSITY" for lnk in item["links"])
        assert any(lnk["url"] == "https://www.daad.de/en/" for lnk in item["links"])

    # Frontend CSP-safe active linkification & sanitized HTML rendering markers
    root = Path(__file__).resolve().parents[2]
    sh_js = (root / "frontend" / "assets" / "js" / "social_hub.js").read_text(encoding="utf-8")
    p_js = (root / "frontend" / "assets" / "js" / "personal.js").read_text(encoding="utf-8")
    for marker in ("renderSanitizedEmailHtml", "renderLinkifiedText", "sh-msg-cta-link", "sh-digest-accounts", "sh-ai-assess-box"):
        assert marker in sh_js
    assert "safeExternalHref" in p_js or "sh-msg-link" in p_js


def test_multi_account_gmail_telegram_whatsapp_digest_and_urgent_triage(tmp_path: Path) -> None:
    from backend.services.personal.research_trends import ResearchAndTrendsService
    from backend.services.personal.routines import RoutineService

    settings = _make_settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCredentialStore()
    events = EventBroker()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    def multi_gmail_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        auth = req.headers.get("Authorization", "")
        if "/profile" in url:
            if "tok-g1" in auth:
                return httpx.Response(200, json={"emailAddress": "work.one@gmail.com"})
            if "tok-g2" in auth:
                return httpx.Response(200, json={"emailAddress": "research.two@gmail.com"})
            return httpx.Response(200, json={"emailAddress": "personal.three@gmail.com"})
        if "/messages/msg_1" in url:
            return httpx.Response(
                200,
                json={
                    "id": "msg_1",
                    "threadId": "thr_1",
                    "internalDate": str(now_ms - 1800_000),
                    "labelIds": ["INBOX", "UNREAD"],
                    "snippet": "Urgent deadline today",
                    "payload": {
                        "mimeType": "text/html",
                        "headers": [
                            {"name": "From", "value": "Admissions <admit@uni.de>"},
                            {"name": "Subject", "value": "URGENT: Visa invoice deadline today"},
                            {"name": "Date", "value": "Mon, 7 Dec 2026 07:00:00 +0000"},
                        ],
                        "body": {"data": _b64url('<p>Please pay invoice today: <a href="https://uni.de/pay">Pay Now</a></p>')},
                    },
                },
            )
        if "/messages/msg_2" in url:
            return httpx.Response(
                200,
                json={
                    "id": "msg_2",
                    "threadId": "thr_2",
                    "internalDate": str(now_ms - 3600_000),
                    "labelIds": ["INBOX"],
                    "snippet": "Lab meeting notes",
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "From", "value": "Lab <lab@uni.de>"},
                            {"name": "Subject", "value": "Weekly gait lab notes"},
                            {"name": "Date", "value": "Mon, 7 Dec 2026 08:30:00 +0000"},
                        ],
                        "body": {"data": _b64url("Notes attached.")},
                    },
                },
            )
        if "/messages/msg_3" in url:
            return httpx.Response(
                200,
                json={
                    "id": "msg_3",
                    "threadId": "thr_3",
                    "internalDate": str(now_ms - 900_000),
                    "labelIds": ["INBOX", "UNREAD"],
                    "snippet": "Action required ASAP",
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "From", "value": "Bank <alerts@bank.example>"},
                            {"name": "Subject", "value": "Action required: verify transfer ASAP"},
                            {"name": "Date", "value": "Mon, 7 Dec 2026 09:30:00 +0000"},
                        ],
                        "body": {"data": _b64url("Verify here: https://bank.example/verify")},
                    },
                },
            )
        if "/messages" in url:
            if "tok-g1" in auth:
                return httpx.Response(200, json={"messages": [{"id": "msg_1"}]})
            if "tok-g2" in auth:
                return httpx.Response(200, json={"messages": [{"id": "msg_2"}]})
            return httpx.Response(200, json={"messages": [{"id": "msg_3"}]})
        return httpx.Response(404)

    def tg_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "bot-a" in url:
            if "getMe" in url:
                return httpx.Response(200, json={"ok": True, "result": {"id": 101, "username": "work_bot", "first_name": "Work TG"}})
            if "getUpdates" in url:
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 1,
                                "message": {
                                    "message_id": 11,
                                    "date": int(datetime.now(timezone.utc).timestamp()),
                                    "chat": {"id": 5001, "type": "private", "title": "Supervisor"},
                                    "from": {"first_name": "Dr. Kim"},
                                    "text": "Urgent: please confirm today's demo link!",
                                },
                            }
                        ],
                    },
                )
        if "bot-b" in url:
            if "getMe" in url:
                return httpx.Response(200, json={"ok": True, "result": {"id": 202, "username": "study_bot", "first_name": "Study TG"}})
            if "getUpdates" in url:
                return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(404)

    def wa_handler(req: httpx.Request) -> httpx.Response:
        if "/555123" in str(req.url):
            return httpx.Response(200, json={"id": "555123", "display_phone_number": "+1 555-0199", "verified_name": "Owner WA"})
        return httpx.Response(404)

    gm = GmailService(db, 8000, credential_store=creds, http_transport=httpx.MockTransport(multi_gmail_handler))
    hub = SocialHubService(db, credential_store=creds, event_broker=events, gmail_service=gm)
    hub.registry.set_transport("gmail", httpx.MockTransport(multi_gmail_handler))
    hub.registry.set_transport("telegram", httpx.MockTransport(tg_handler))
    hub.registry.set_transport("whatsapp", httpx.MockTransport(wa_handler))

    g1 = hub.connect_gmail_account_with_tokens(LOCAL_OWNER_ID, email="work.one@gmail.com", token_bundle={"access_token": "tok-g1", "expires_in": 3600})
    g2 = hub.connect_gmail_account_with_tokens(LOCAL_OWNER_ID, email="research.two@gmail.com", token_bundle={"access_token": "tok-g2", "expires_in": 3600})
    g3 = hub.connect_gmail_account_with_tokens(LOCAL_OWNER_ID, email="personal.three@gmail.com", token_bundle={"access_token": "tok-g3", "expires_in": 3600})
    tg1 = hub.connect_telegram_bot(LOCAL_OWNER_ID, bot_token="bot-a:secret-token-123456")
    tg2 = hub.connect_telegram_bot(LOCAL_OWNER_ID, bot_token="bot-b:secret-token-123456")
    wa1 = hub.connect_whatsapp_cloud(LOCAL_OWNER_ID, phone_number_id="555123", access_token="wa-tok-123456")

    assert len({g1["id"], g2["id"], g3["id"]}) == 3
    assert tg1["id"] != tg2["id"]
    assert wa1["platform"] == "whatsapp"

    for acct in (g1, g2, g3, tg1, tg2):
        hub.sync_account(LOCAL_OWNER_ID, acct["id"])

    morning_digest = hub.get_communication_digest(LOCAL_OWNER_ID, period="morning")
    assert morning_digest["accounts_total"] == 6
    assert morning_digest["total_messages"] >= 4
    assert morning_digest["total_urgent"] >= 2
    assert len(morning_digest["by_account"]) == 6
    account_names = {entry["display_name"] for entry in morning_digest["by_account"]}
    assert {"work.one@gmail.com", "research.two@gmail.com", "personal.three@gmail.com", "Work TG", "Study TG"}.issubset(account_names)

    day_digest = hub.get_communication_digest(LOCAL_OWNER_ID, period="day_long")
    assert day_digest["period"] == "day_long"
    assert day_digest["total_urgent"] >= 2

    urgent_item_id = morning_digest["urgent_items"][0]["id"]
    assess = hub.ai_assess_inbox_item(LOCAL_OWNER_ID, urgent_item_id, style="concise")
    assert assess["assessment"]["urgency_level"] == "urgent"
    assert assess["response_draft"]["id"]
    assert assess["response_draft"]["status"] == "draft"

    # Routines integration
    tasks = WorkspaceTasksService(db)
    cal = CalendarEventsService(db)
    rems = ReminderService(db)
    knowledge = KnowledgeLibraryService(db)
    notifs = NotificationService(db, events)
    perms = PermissionBroker(db)
    projects = ProjectService(db, tasks, knowledge)
    settings_store = SettingsStore(db)
    planner = PlannerService(tasks, cal, rems, projects, None, perms, settings_store)
    routines = RoutineService(
        database=db,
        settings=settings_store,
        notifications=notifs,
        tasks=tasks,
        events=cal,
        projects=projects,
        knowledge=knowledge,
        planner=planner,
        research=ResearchAndTrendsService(db, knowledge, projects, notifs),
        social_hub=hub,
    )
    brief = routines._morning_briefing(LOCAL_OWNER_ID, "UTC")
    review = routines._daily_review(LOCAL_OWNER_ID, "UTC")
    assert brief["social_communication_digest"]["accounts_total"] == 6
    assert review["social_communication_digest"]["period"] == "day_long"

    # Gemini orchestrator tool + API endpoint
    win = WindowsDesktopService(settings, perms, enforce_interactive_session=False)
    voice = VoiceMediaService(settings, win)
    desk = DesktopAndVoiceService(settings, db, knowledge, projects, notifs, perms)
    orch = GeminiAgentOrchestrator(
        database=db,
        usage_ledger=AIUsageLedger(db),
        windows_desktop=win,
        voice_media=voice,
        desktop_service=desk,
        broker=perms,
        planner=planner,
        tasks=tasks,
        reminders=rems,
        events=cal,
        knowledge=knowledge,
        notifications=notifs,
        settings=settings_store,
        provider=GeminiProvider("dummy", sync_transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))),
        event_broker=events,
        projects=projects,
        social_hub=hub,
        gmail_service=gm,
    )
    tool_res = orch._execute_tool(LOCAL_OWNER_ID, "get_communication_digest", {"period": "morning"})
    assert tool_res["success"] is True and tool_res["verified"] is True
    assert tool_res["evidence"]["accounts_total"] == 6

    app = create_app(settings, bootstrap_token="test-token-digest-002-32-chars-minimum", database=db, credential_store=creds)
    app.state.gmail_service = gm
    app.state.social_hub_service = hub
    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        sess_res = client.post("/api/v1/session", json={"bootstrap_token": "test-token-digest-002-32-chars-minimum"})
        assert sess_res.status_code == 200
        d_api = client.get("/api/v1/social-hub/digest?period=morning")
        assert d_api.status_code == 200 and d_api.json()["accounts_total"] == 6
        a_api = client.post(f"/api/v1/social-hub/inbox/{urgent_item_id}/ai-assess", json={"style": "professional"})
        assert a_api.status_code == 200 and a_api.json()["assessment"]["urgency_level"] == "urgent"


def test_ai_auto_post_and_approve_and_publish_lifecycle(tmp_path: Path) -> None:
    from datetime import timedelta
    from types import SimpleNamespace

    settings = _make_settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCredentialStore()
    events = EventBroker()
    hub = SocialHubService(db, credential_store=creds, event_broker=events, data_dir=tmp_path)

    published_calls: list[dict[str, Any]] = []

    def tg_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/getMe" in url:
            return httpx.Response(200, json={"ok": True, "result": {"id": 88, "first_name": "AutoBot", "username": "autobot_marda"}})
        if "/sendMessage" in url:
            body = json.loads(req.content.decode("utf-8"))
            published_calls.append({"platform": "telegram", "body": body})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 501, "chat": {"id": -1001, "username": "marda_chan"}}})
        return httpx.Response(200, json={"ok": True, "result": []})

    def li_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/v2/userinfo" in url:
            return httpx.Response(200, json={"sub": "li-user-1", "name": "Owner Dev"})
        if "/rest/posts" in url and req.method == "POST":
            body = json.loads(req.content.decode("utf-8"))
            published_calls.append({"platform": "linkedin", "body": body})
            return httpx.Response(201, headers={"x-restli-id": "urn:li:share:999888"}, json={})
        return httpx.Response(200, json={})

    hub.registry.set_transport("telegram", httpx.MockTransport(tg_handler))
    hub.registry.set_transport("linkedin", httpx.MockTransport(li_handler))

    tg_acc = hub.connect_telegram_bot(LOCAL_OWNER_ID, bot_token="88:tg-secret-token", default_chat_id="@marda_chan")
    li_acc = hub.connect_with_access_token(
        LOCAL_OWNER_ID,
        platform="linkedin",
        access_token="li-oauth-token-123",
        scopes=["openid", "profile", "w_member_social"],
    )

    class _FakeGeminiAgent:
        def __init__(self) -> None:
            self._provider = self

        def is_configured(self) -> bool:
            return True

        def generate(self, _messages: list[dict[str, str]]) -> Any:
            return SimpleNamespace(
                content=json.dumps({
                    "title": "Building Local-First Biomedical AI",
                    "content": "Keeping health research workflows local gives privacy and speed without sacrificing accuracy.",
                    "hashtags": ["#BiomedicalAI", "#LocalFirst", "#Engineering"],
                })
            )

    app = create_app(settings, bootstrap_token="test-token-autopost-32-chars-minimum", database=db, credential_store=creds)
    app.state.social_hub_service = hub
    app.state.gemini_agent = _FakeGeminiAgent()

    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert client.post("/api/v1/session", json={"bootstrap_token": "test-token-autopost-32-chars-minimum"}).status_code == 200

        # 1. Immediate AI Auto-Post (LinkedIn + Telegram) -> Approve & Publish Now
        res_now = client.post(
            "/api/v1/social-hub/studio/ai-auto-post",
            json={
                "topic": "Local-first biomedical AI workflows",
                "tone": "professional",
                "account_ids": [str(li_acc["id"]), str(tg_acc["id"])],
                "adapt_per_platform": True,
            },
        )
        assert res_now.status_code == 201
        data_now = res_now.json()
        assert data_now["ai_powered"] is True
        assert data_now["generated"]["title"] == "Building Local-First Biomedical AI"
        assert len(data_now["publications"]) == 2
        assert all(p["status"] == "awaiting_approval" for p in data_now["publications"])

        tg_pub = next(p for p in data_now["publications"] if p["platform"] == "telegram")
        pub_now_res = client.post(f"/api/v1/social-hub/publications/{tg_pub['id']}/approve-and-publish")
        assert pub_now_res.status_code == 200
        pub_now = pub_now_res.json()
        assert pub_now["status"] == "published"
        assert pub_now["auto_publish_scheduled"] is False
        assert any(c["platform"] == "telegram" for c in published_calls)

        # 2. Future Scheduled AI Auto-Post -> Approve & Auto-Publish -> Background Scheduler fires at due time
        future_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        res_fut = client.post(
            "/api/v1/social-hub/studio/ai-auto-post",
            json={
                "topic": "Wearable sensor validation notes",
                "tone": "concise",
                "account_ids": [str(li_acc["id"])],
                "scheduled_at": future_iso,
                "adapt_per_platform": True,
            },
        )
        assert res_fut.status_code == 201
        li_fut_pub = res_fut.json()["publications"][0]

        app_fut = client.post(f"/api/v1/social-hub/publications/{li_fut_pub['id']}/approve-and-publish")
        assert app_fut.status_code == 200
        assert app_fut.json()["status"] == "scheduled"
        assert app_fut.json()["auto_publish_scheduled"] is True

        # Advance clock past scheduled_at -> process_due_scheduled_posts publishes automatically!
        due = hub.process_due_scheduled_posts(LOCAL_OWNER_ID, now=datetime.now(timezone.utc) + timedelta(hours=3))
        assert len(due) == 1
        assert due[0]["status"] == "published"
        assert any(c["platform"] == "linkedin" for c in published_calls)


def test_ai_auto_post_clamps_gmail_hashtags_and_accepts_forwarded_long_topic(tmp_path: Path) -> None:
    """Prevent 'Too many hashtags for Gmail (5/0)' and allow >1000-char forwarded AI summaries."""
    from backend.api.schemas.social_hub import AiAutoPostRequest

    long_topic = "Sleep apnea overview: " + ("Obstructive and central sleep apnea management. " * 35)
    assert len(long_topic) > 1500
    parsed = AiAutoPostRequest(topic=long_topic, account_ids=["acc-1"])
    assert len(parsed.topic) == len(long_topic)

    db = Database(_make_settings(tmp_path))
    db.initialize()
    creds = _MemCredentialStore()
    events = EventBroker()
    hub = SocialHubService(db, credential_store=creds, event_broker=events)
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO connected_accounts (id, owner_id, platform, display_name, username, account_identifier, granted_scopes, auth_method, connection_status, auth_status)
            VALUES (?, ?, 'gmail', 'Owner Gmail', 'owner@gmail.com', 'owner@gmail.com', '[]', 'oauth2', 'connected', 'authenticated')
            """,
            ("gmail-clamp-1", LOCAL_OWNER_ID),
        )
        conn.commit()

    staged = hub.stage_publication(
        LOCAL_OWNER_ID,
        account_ids=["gmail-clamp-1"],
        title="Sleep apnea guide",
        content="Practical tips on diagnosis and CPAP treatment.",
        hashtags=["#sleep", "#apnea", "#health", "#cpap", "#wellness"],
        adapt_per_platform=True,
    )
    assert len(staged) == 1
    assert staged[0]["hashtags"] == []


