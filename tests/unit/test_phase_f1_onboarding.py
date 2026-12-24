from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from fastapi.testclient import TestClient

from backend.application.calendar_events import CalendarEventsService
from backend.application.chat import LOCAL_OWNER_ID
from backend.application.events import EventBroker
from backend.application.gmail import GmailService
from backend.application.reminders import ReminderService
from backend.application.social_hub import SocialHubService
from backend.application.workspace_tasks import WorkspaceTasksService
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
from backend.services.social_media.telegram_personal import TelegramPersonalManager


class _MemCreds(CredentialStore):
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self.store.get(name)

    def set(self, name: str, value: str) -> None:
        self.store[name] = value

    def delete(self, name: str) -> None:
        self.store.pop(name, None)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path,
        port=8000,
        session_ttl_seconds=3600,
        ai_provider="none",
        ai_model="",
    )


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def test_gmail_complete_workflow_thread_read_status_and_verified_send(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCreds()
    events = EventBroker()
    creds.set("gmail.oauth_client", json.dumps({"client_id": "123.apps.googleusercontent.com", "client_secret": "sec"}))
    creds.set("gmail.oauth_tokens", json.dumps({"refresh_token": "rt_f1", "email": "owner@gmail.com"}))

    sent_payloads: list[dict[str, Any]] = []
    modify_calls: list[dict[str, Any]] = []
    allow_modify = {"enabled": True}

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(200, json={"access_token": "gm_tok", "expires_in": 3600})
        if url.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "owner@gmail.com", "messagesTotal": 12})
        if "/threads/thr_f1" in url:
            return httpx.Response(
                200,
                json={
                    "id": "thr_f1",
                    "messages": [
                        {
                            "id": "gm_1",
                            "threadId": "thr_f1",
                            "labelIds": ["INBOX", "UNREAD"],
                            "internalDate": "1796642000000",
                            "payload": {
                                "mimeType": "text/plain",
                                "headers": [
                                    {"name": "From", "value": "Dr. Lee <lee@lab.org>"},
                                    {"name": "To", "value": "owner@gmail.com"},
                                    {"name": "Subject", "value": "Re: Wearable sensor test"},
                                    {"name": "Message-ID", "value": "<gm_1@lab.org>"},
                                ],
                                "body": {"data": _b64("Can you share Friday's benchmark link?")},
                            },
                        }
                    ],
                },
            )
        if "/messages/gm_1/modify" in url:
            body = json.loads(req.content.decode("utf-8"))
            modify_calls.append(body)
            if not allow_modify["enabled"]:
                return httpx.Response(403, json={"error": {"message": "Insufficient Permission"}})
            return httpx.Response(200, json={"id": "gm_1", "labelIds": ["INBOX"]})
        if "/messages/gm_1" in url:
            return httpx.Response(
                200,
                json={
                    "id": "gm_1",
                    "threadId": "thr_f1",
                    "labelIds": ["INBOX", "UNREAD"],
                    "internalDate": "1796642000000",
                    "snippet": "Share Friday's benchmark",
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "From", "value": "Dr. Lee <lee@lab.org>"},
                            {"name": "To", "value": "owner@gmail.com"},
                            {"name": "Subject", "value": "Wearable sensor test"},
                            {"name": "Message-ID", "value": "<gm_1@lab.org>"},
                        ],
                        "body": {"data": _b64("Can you share Friday's benchmark link? https://lab.org/bench")},
                    },
                },
            )
        if "/messages/send" in url:
            sent_payloads.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, json={"id": "gm_sent_900", "threadId": "thr_f1", "labelIds": ["SENT"]})
        if "/messages/gm_sent_900" in url:
            return httpx.Response(200, json={"id": "gm_sent_900", "threadId": "thr_f1", "labelIds": ["SENT"]})
        if "/messages" in url:
            return httpx.Response(200, json={"messages": [{"id": "gm_1"}]})
        return httpx.Response(404)

    gm = GmailService(db, 8000, credential_store=creds, http_transport=httpx.MockTransport(handler))
    hub = SocialHubService(db, credential_store=creds, event_broker=events, gmail_service=gm)
    gm_acc = hub.connect_gmail_from_service(LOCAL_OWNER_ID)

    app = create_app(settings, bootstrap_token="f1-gmail-test-bootstrap-token-minimum-32ch", database=db, credential_store=creds)
    app.state.gmail_service = gm
    app.state.social_hub_service = hub

    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert client.post("/api/v1/session", json={"bootstrap_token": "f1-gmail-test-bootstrap-token-minimum-32ch"}).status_code == 200

        sync_res = client.post(f"/api/v1/social-hub/accounts/{gm_acc['id']}/sync")
        assert sync_res.status_code == 200
        inbox = client.get("/api/v1/social-hub/inbox?platform=gmail").json()
        assert len(inbox) == 1
        item_id = inbox[0]["id"]

        # Read thread endpoint
        th = client.get(f"/api/v1/social-hub/inbox/{item_id}/thread")
        assert th.status_code == 200
        assert th.json()["thread_id"] == "thr_f1"
        assert len(th.json()["messages"]) == 1

        # Remote read/unread sync
        patched = client.patch(f"/api/v1/social-hub/inbox/{item_id}", json={"is_read": True})
        assert patched.status_code == 200
        assert patched.json()["remote_read_sync"]["synced"] is True
        assert modify_calls[0]["removeLabelIds"] == ["UNREAD"]

        allow_modify["enabled"] = False
        patched2 = client.patch(f"/api/v1/social-hub/inbox/{item_id}", json={"is_read": False})
        assert patched2.status_code == 200
        assert patched2.json()["remote_read_sync"]["synced"] is False
        assert patched2.json()["remote_read_sync"]["reason"] == "missing_gmail_modify_scope"

        # Draft -> Edit -> Request Approval -> Approve & Send -> Verify Thread
        draft = client.post(f"/api/v1/social-hub/inbox/{item_id}/responses", json={"style": "concise"}).json()
        edited = client.patch(f"/api/v1/social-hub/responses/{draft['id']}", json={"edited_content": "Confirmed, link attached."}).json()
        assert edited["edited_content"] == "Confirmed, link attached."
        req_app = client.post(f"/api/v1/social-hub/responses/{draft['id']}/request-approval")
        assert req_app.status_code == 200

        # Cannot send before approval
        unapproved = client.post(f"/api/v1/social-hub/responses/{draft['id']}/send", json={"approve_now": False})
        assert unapproved.status_code in (409, 422)

        decided = client.post(f"/api/v1/social-hub/responses/{draft['id']}/decision", json={"decision": "approve"})
        assert decided.status_code == 200
        sent = client.post(f"/api/v1/social-hub/responses/{draft['id']}/send", json={"approve_now": False})
        assert sent.status_code == 200
        sent_json = sent.json()
        assert sent_json["external_reply_id"] == "gm_sent_900"
        assert sent_json["delivery_verification"]["verified"] is True
        assert sent_json["delivery_verification"]["thread_matched"] is True
        assert sent_payloads[0]["threadId"] == "thr_f1"


def test_telegram_strict_separation_bot_vs_personal_tdlib_and_logout(tmp_path: Path) -> None:
    import queue

    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCreds()
    events = EventBroker()

    state: dict[str, Any] = {
        "client_seq": 0,
        "require_2fa": True,
        "logged_out": False,
        "sent_messages": [],
        "events": queue.Queue(),
    }

    class _MockTdBridge:
        def td_execute(self, req: dict[str, Any]) -> dict[str, Any]:
            if req.get("@type") == "getOption" and req.get("name") == "version":
                return {"@type": "optionValueString", "value": "1.8.71"}
            return {"@type": "ok"}

        def td_create_client_id(self) -> int:
            state["client_seq"] += 1
            return int(state["client_seq"])

        def td_receive(self, timeout: float) -> dict[str, Any] | None:
            try:
                return state["events"].get(timeout=min(timeout, 0.05))
            except queue.Empty:
                return None

        def td_send(self, client_id: int, req: dict[str, Any]) -> None:
            rtype = str(req.get("@type") or "")
            extra = req.get("@extra")

            def reply(obj: dict[str, Any]) -> None:
                out = dict(obj)
                if extra is not None:
                    out["@extra"] = extra
                out["@client_id"] = client_id
                state["events"].put(out)

            if rtype == "getAuthorizationState":
                reply({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateWaitTdlibParameters"}})
                return
            if rtype == "setTdlibParameters":
                reply({"@type": "ok"})
                reply({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateWaitPhoneNumber"}})
                return
            if rtype == "requestQrCodeAuthentication":
                reply({"@type": "ok"})
                reply({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateWaitOtherDeviceConfirmation", "link": "tg://login?token=tdlib_qr_123"}})
                if state["require_2fa"]:
                    reply({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateWaitPassword", "password_hint": "lab-hint"}})
                return
            if rtype == "checkAuthenticationPassword":
                assert req.get("password") == "secret-2fa"
                state["require_2fa"] = False
                reply({"@type": "ok"})
                reply({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateReady"}})
                return
            if rtype == "setAuthenticationPhoneNumber":
                reply({"@type": "ok"})
                reply({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateWaitCode"}})
                return
            if rtype == "checkAuthenticationCode":
                assert req.get("code") == "54321"
                reply({"@type": "ok"})
                reply({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateReady"}})
                return
            if rtype == "getMe":
                reply({"@type": "user", "id": 777001, "first_name": "Owner", "last_name": "Personal", "phone_number": "491700000", "usernames": {"active_usernames": ["marye_personal"]}})
                return
            if rtype == "loadChats":
                reply({"@type": "ok"})
                return
            if rtype == "getChats":
                reply({"@type": "chats", "chat_ids": [8801, -1004455]})
                return
            if rtype == "getChat":
                cid = int(req.get("chat_id") or 0)
                if cid == 8801:
                    reply({"@type": "chat", "id": 8801, "title": "Alice Researcher", "type": {"@type": "chatTypePrivate"}, "unread_count": 1, "last_read_inbox_message_id": 10})
                else:
                    reply({"@type": "chat", "id": -1004455, "title": "Biomed Lab Group", "type": {"@type": "chatTypeBasicGroup"}, "unread_count": 0, "last_read_inbox_message_id": 50})
                return
            if rtype == "getUser":
                uid = int(req.get("user_id") or 0)
                reply({"@type": "user", "id": uid, "first_name": "Alice" if uid == 8801 else "Prof", "last_name": "R" if uid == 8801 else "Chen", "usernames": {"active_usernames": ["alice_r" if uid == 8801 else "pchen"]}})
                return
            if rtype == "getChatHistory":
                cid = int(req.get("chat_id") or 0)
                now_ts = int(datetime.now(timezone.utc).timestamp())
                if cid == 8801:
                    reply({"@type": "messages", "messages": [{"id": 12, "chat_id": 8801, "date": now_ts, "is_outgoing": False, "sender_id": {"@type": "messageSenderUser", "user_id": 8801}, "content": {"@type": "messageText", "text": {"text": "Hi Owner, can we discuss the EMG dataset today?"}}}]})
                else:
                    reply({"@type": "messages", "messages": [{"id": 50, "chat_id": -1004455, "date": now_ts, "is_outgoing": False, "sender_id": {"@type": "messageSenderUser", "user_id": 9902}, "content": {"@type": "messageText", "text": {"text": "Weekly seminar starts at 14:00"}}}]})
                return
            if rtype == "sendMessage":
                cid = int(req.get("chat_id") or 0)
                txt = str((((req.get("input_message_content") or {}).get("text") or {}).get("text")) or "")
                rid = ((req.get("reply_to") or {}).get("message_id"))
                state["sent_messages"].append({"chat_id": cid, "text": txt, "reply_to": rid})
                reply({"@type": "message", "id": 999001, "chat_id": cid})
                reply({"@type": "updateMessageSendSucceeded", "old_message_id": 999001, "message": {"@type": "message", "id": 501, "chat_id": cid}})
                return
            if rtype == "logOut":
                state["logged_out"] = True
                reply({"@type": "ok"})
                reply({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateClosed"}})
                return
            if rtype == "close":
                reply({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateClosed"}})

    def tg_bot_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/getMe" in url:
            return httpx.Response(200, json={"ok": True, "result": {"id": 9900, "first_name": "Insight", "username": "SchoolofInsightbot", "can_join_groups": True}})
        if "/getChatMember" in url:
            return httpx.Response(200, json={"ok": True, "result": {"status": "administrator", "can_post_messages": True}})
        if "/getChat" in url:
            return httpx.Response(200, json={"ok": True, "result": {"id": -10011, "type": "channel", "title": "Insight Channel", "username": "Insight_disclosure_channel"}})
        if "/getUpdates" in url:
            return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(404)

    tg_mgr = TelegramPersonalManager(creds, data_dir=tmp_path, tdjson_bridge=_MockTdBridge())
    hub = SocialHubService(db, credential_store=creds, event_broker=events, telegram_personal=tg_mgr, data_dir=tmp_path)
    hub.registry.set_transport("telegram", httpx.MockTransport(tg_bot_handler))

    # 1. Connect Bot & confirm connection_kind separation + inspect_bot_permissions
    bot_acc = hub.connect_telegram_bot(LOCAL_OWNER_ID, bot_token="9900:bot_secret_token_123", default_chat_id="@Insight_disclosure_channel")
    assert bot_acc["connection_kind"] == "telegram_bot"
    bot_ver = hub.verify_account_connection(LOCAL_OWNER_ID, str(bot_acc["id"]))
    assert bot_ver["verified"] is True and bot_ver["connection_kind"] == "telegram_bot"
    assert bot_ver["bot_permissions"]["can_post_messages"] is True

    app = create_app(settings, bootstrap_token="f1-telegram-test-bootstrap-token-32char", database=db, credential_store=creds)
    app.state.social_hub_service = hub

    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert client.post("/api/v1/session", json={"bootstrap_token": "f1-telegram-test-bootstrap-token-32char"}).status_code == 200

        # 2. Personal TDLib config + QR login + 2FA -> distinct account!
        cfg = client.put("/api/v1/social-hub/telegram/personal/config", json={"api_id": 123456, "api_hash": "0123456789abcdef0123456789abcdef"})
        assert cfg.status_code == 200 and cfg.json()["configured"] is True and cfg.json()["tdlib_version"] == "1.8.71"

        qr_start = client.post("/api/v1/social-hub/telegram/personal/qr/start")
        assert qr_start.status_code == 200
        qr_data = qr_start.json()
        assert qr_data["qr_image_data_url"].startswith("data:image/png;base64,")

        poll1 = client.get(f"/api/v1/social-hub/telegram/personal/qr/{qr_data['login_id']}/status").json()
        assert poll1["status"] == "password_required"

        done_2fa = client.post("/api/v1/social-hub/telegram/personal/2fa", json={"login_id": qr_data["login_id"], "password": "secret-2fa"})
        assert done_2fa.status_code == 200 and done_2fa.json()["status"] == "authorized"
        pers_acc = done_2fa.json()["account"]
        assert pers_acc["connection_kind"] == "telegram_personal"
        assert pers_acc["auth_method"] == "tdlib_user"
        assert pers_acc["id"] != bot_acc["id"]

        # 3. Sync personal chats & groups + verify reply execution
        sync_p = client.post(f"/api/v1/social-hub/accounts/{pers_acc['id']}/sync")
        assert sync_p.status_code == 200 and sync_p.json()["items_new"] == 2
        msgs = client.get(f"/api/v1/social-hub/inbox?account_id={pers_acc['id']}").json()
        assert {m["item_type"] for m in msgs} == {"direct_message", "comment"}

        dm_id = next(m["id"] for m in msgs if m["item_type"] == "direct_message")
        dr = client.post(f"/api/v1/social-hub/inbox/{dm_id}/responses", json={"style": "concise", "custom_text": "Sure Alice, let's meet at 3pm."}).json()
        client.post(f"/api/v1/social-hub/responses/{dr['id']}/request-approval")
        client.post(f"/api/v1/social-hub/responses/{dr['id']}/decision", json={"decision": "approve"})
        send_res = client.post(f"/api/v1/social-hub/responses/{dr['id']}/send", json={"approve_now": False})
        assert send_res.status_code == 200
        assert send_res.json()["external_reply_id"] == "td:8801:501"
        assert state["sent_messages"][0]["chat_id"] == 8801 and state["sent_messages"][0]["reply_to"] == 12

        # 4. Explicit Logout & Revoke
        out = client.post(f"/api/v1/social-hub/accounts/{pers_acc['id']}/logout?confirmed=true")
        assert out.status_code == 200
        assert out.json()["connection_status"] == "disconnected"
        assert state["logged_out"] is True
        assert "telegram.tdlib.db_key.local" not in creds.store
        assert not (tmp_path / "telegram-tdlib" / "local").exists()

        # 5. Alternate Phone + OTP flow on fresh login
        state["require_2fa"] = False
        ph_start = client.post("/api/v1/social-hub/telegram/personal/phone/start", json={"phone_number": "+49170000000"})
        assert ph_start.status_code == 200
        ph_ver = client.post("/api/v1/social-hub/telegram/personal/phone/verify", json={"login_id": ph_start.json()["login_id"], "code": "54321"})
        assert ph_ver.status_code == 200 and ph_ver.json()["status"] == "authorized"
    tg_mgr.shutdown()


def test_youtube_linkedin_whatsapp_meta_and_gemini_unified_phrases(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCreds()
    events = EventBroker()

    creds.set("gmail.oauth_client", json.dumps({"client_id": "123.apps.googleusercontent.com", "client_secret": "sec"}))
    creds.set("gmail.oauth_tokens", json.dumps({"refresh_token": "rt_u", "email": "owner@gmail.com"}))

    wa_app_secret = "wa-meta-app-secret-123"
    wa_replies: list[dict[str, Any]] = []

    def all_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        # Gmail
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(200, json={"access_token": "goog_acc", "expires_in": 3600})
        if "gmail.googleapis.com" in url and "/profile" in url:
            return httpx.Response(200, json={"emailAddress": "owner@gmail.com"})
        if "gmail.googleapis.com" in url and "/messages/m1" in url:
            return httpx.Response(
                200,
                json={
                    "id": "m1",
                    "threadId": "thr_u1",
                    "labelIds": ["INBOX", "UNREAD"],
                    "internalDate": str(int(datetime.now(timezone.utc).timestamp() * 1000)),
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "From", "value": "Reviewer <rev@conf.org>"},
                            {"name": "Subject", "value": "Camera-ready reminder"},
                        ],
                        "body": {"data": _b64("Please upload final manuscript today.")},
                    },
                },
            )
        if "gmail.googleapis.com" in url and "/messages" in url:
            return httpx.Response(200, json={"messages": [{"id": "m1"}]})
        # YouTube
        if "youtube/v3/channels" in url:
            return httpx.Response(200, json={"items": [{"id": "UC_YT_1", "snippet": {"title": "Insight Biomotion", "customUrl": "@insightbio"}, "statistics": {"subscriberCount": "1420", "viewCount": "54000", "commentCount": "95"}}]})
        if "youtube/v3/search" in url:
            return httpx.Response(200, json={"items": [{"id": {"videoId": "vid_1"}, "snippet": {"title": "IMU Gait Overview", "description": "Short intro", "publishedAt": "2026-12-01T10:00:00Z"}}]})
        if "youtube/v3/videos" in url and req.method == "GET":
            return httpx.Response(200, json={"items": [{"id": "vid_1", "snippet": {"description": "Full IMU gait walkthrough"}, "statistics": {"viewCount": "3200", "likeCount": "185", "commentCount": "12"}, "status": {"privacyStatus": "public"}}]})
        if "youtube/v3/videos" in url and req.method == "PUT":
            return httpx.Response(200, json={"id": "vid_1"})
        if "youtube/v3/commentThreads" in url:
            return httpx.Response(200, json={"items": [{"id": "yt_t1", "snippet": {"topLevelComment": {"id": "yt_c1", "snippet": {"videoId": "vid_1", "authorDisplayName": "Viewer1", "textOriginal": "Great explanation!", "publishedAt": "2026-12-06T12:00:00Z"}}}}]})
        if "youtubeanalytics.googleapis.com/v2/reports" in url:
            return httpx.Response(200, json={"rows": [[4100, 9200, 210, 15, 42]]})
        # LinkedIn
        if "api.linkedin.com/v2/userinfo" in url:
            return httpx.Response(200, json={"sub": "li_1", "name": "Owner User", "email": "m@test.org"})
        # Telegram bot
        if "/getMe" in url:
            return httpx.Response(200, json={"ok": True, "result": {"id": 99, "first_name": "Insight", "username": "SchoolofInsightbot"}})
        if "/getUpdates" in url:
            return httpx.Response(200, json={"ok": True, "result": [{"update_id": 1, "message": {"message_id": 22, "date": int(datetime.now(timezone.utc).timestamp()), "chat": {"id": 3001, "type": "private"}, "from": {"first_name": "Sam"}, "text": "Bot ping"}}]})
        # WhatsApp + Facebook Meta
        if "graph.facebook.com" in url and "/777999" in url and req.method == "GET":
            return httpx.Response(200, json={"id": "777999", "display_phone_number": "+1 555-0144", "verified_name": "MARDA Lab WA"})
        if "graph.facebook.com" in url and "/777999/messages" in url and req.method == "POST":
            wa_replies.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, json={"messages": [{"id": "wamid.out.1"}]})
        if "graph.facebook.com" in url and "/me/permissions" in url:
            return httpx.Response(200, json={"data": [{"permission": "pages_manage_posts", "status": "granted"}, {"permission": "pages_messaging", "status": "declined"}]})
        if "graph.facebook.com" in url and "/me/accounts" in url:
            return httpx.Response(200, json={"data": [{"id": "pg_55", "name": "Lab FB Page", "username": "labfb", "access_token": "fb_pg_tok", "followers_count": 210}]})
        return httpx.Response(404)

    transport = httpx.MockTransport(all_handler)
    gm = GmailService(db, 8000, credential_store=creds, http_transport=transport)
    hub = SocialHubService(db, credential_store=creds, event_broker=events, gmail_service=gm)
    for plat in ("youtube", "linkedin", "telegram", "whatsapp", "facebook"):
        hub.registry.set_transport(plat, transport)

    hub.connect_gmail_from_service(LOCAL_OWNER_ID)
    hub.connect_telegram_bot(LOCAL_OWNER_ID, bot_token="99:bot-tok-123456")
    yt_acc = hub.connect_with_access_token(
        LOCAL_OWNER_ID,
        platform="youtube",
        access_token="yt-tok-123",
        scopes=["https://www.googleapis.com/auth/youtube.readonly", "https://www.googleapis.com/auth/youtube.force-ssl", "https://www.googleapis.com/auth/yt-analytics.readonly"],
    )
    li_acc = hub.connect_with_access_token(
        LOCAL_OWNER_ID,
        platform="linkedin",
        access_token="li-tok-123",
        scopes=["openid", "profile", "email", "w_member_social"],
    )
    wa_acc = hub.connect_whatsapp_cloud(LOCAL_OWNER_ID, access_token="wa-tok-123456", phone_number_id="777999", default_recipient="+15550101")
    fb_acc = hub.connect_with_access_token(LOCAL_OWNER_ID, platform="facebook", access_token="fb-user-tok")

    # Meta permissions inspect checked & stored truthfully (pages_messaging declined -> not granted)
    assert fb_acc["granted_scopes"] == ["pages_manage_posts"]
    assert wa_acc["connection_kind"] == "whatsapp_business_cloud"

    # YouTube sync + analytics + video update
    yt_sync = hub.sync_account(LOCAL_OWNER_ID, str(yt_acc["id"]))
    assert yt_sync["items_fetched"] == 2 and yt_sync["items_new"] == 1
    assert hub.registry.get("youtube").update_video_metadata("yt-tok-123", "vid_1", title="New Title", description="Desc")["updated"] is True

    # LinkedIn sync emits honest scope warning (posts.read separated from profile.read)
    li_caps = {c["name"]: c["status"] for c in li_acc["capabilities"]}
    assert li_caps["profile.read"] == "supported_operational"
    assert li_caps["posts.publish"] == "supported_operational"
    assert li_caps["posts.read"] != "supported_operational"
    assert li_caps["messages.read"] == "unavailable_via_api"

    # WhatsApp webhook handshake + HMAC-SHA256 inbound message + delivery receipt + approved reply
    app = create_app(settings, bootstrap_token="f1-unified-test-bootstrap-token-32char", database=db, credential_store=creds)
    app.state.gmail_service = gm
    app.state.social_hub_service = hub

    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert client.post("/api/v1/session", json={"bootstrap_token": "f1-unified-test-bootstrap-token-32char"}).status_code == 200

        cfg_res = client.put("/api/v1/social-hub/webhooks/whatsapp/config", json={"verify_token": "wa_verify_ok", "app_secret": wa_app_secret})
        assert cfg_res.status_code == 200 and cfg_res.json()["has_app_secret"] is True

        bad_get = client.get("/api/v1/social-hub/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=12345")
        assert bad_get.status_code == 403
        ok_get = client.get("/api/v1/social-hub/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=wa_verify_ok&hub.challenge=98765")
        assert ok_get.status_code == 200 and ok_get.text == "98765"

        wa_payload = json.dumps({
            "entry": [{
                "changes": [{
                    "value": {
                        "metadata": {"phone_number_id": "777999"},
                        "contacts": [{"wa_id": "15550199", "profile": {"name": "Dr. Patient"}}],
                        "messages": [{"id": "wamid.in.1", "from": "15550199", "timestamp": str(int(datetime.now(timezone.utc).timestamp())), "type": "text", "text": {"body": "Need appointment confirmation"}}],
                        "statuses": [{"id": "wamid.out.1", "status": "delivered", "recipient_id": "15550199", "timestamp": str(int(datetime.now(timezone.utc).timestamp()))}],
                    }
                }]
            }]
        }).encode("utf-8")

        # Missing/bad signature rejected (note: webhook path bypasses Origin check, verified via HMAC)
        bad_post = client.post("/api/v1/social-hub/webhooks/whatsapp", content=wa_payload, headers={"X-Hub-Signature-256": "sha256=deadbeef"})
        assert bad_post.status_code == 403

        good_sig = "sha256=" + hmac.new(wa_app_secret.encode("utf-8"), wa_payload, hashlib.sha256).hexdigest()
        good_post = client.post("/api/v1/social-hub/webhooks/whatsapp", content=wa_payload, headers={"X-Hub-Signature-256": good_sig})
        assert good_post.status_code == 200
        assert good_post.json()["ingested_messages"] == 1
        assert good_post.json()["delivery_updates"] == 1

        wa_msgs = client.get("/api/v1/social-hub/inbox?platform=whatsapp").json()
        assert len(wa_msgs) == 1 and wa_msgs[0]["sender_name"] == "Dr. Patient"
        wa_draft = client.post(f"/api/v1/social-hub/inbox/{wa_msgs[0]['id']}/responses", json={"custom_text": "Confirmed for 10am."}).json()
        client.post(f"/api/v1/social-hub/responses/{wa_draft['id']}/request-approval")
        client.post(f"/api/v1/social-hub/responses/{wa_draft['id']}/decision", json={"decision": "approve"})
        wa_sent = client.post(f"/api/v1/social-hub/responses/{wa_draft['id']}/send", json={"approve_now": False})
        assert wa_sent.status_code == 200 and wa_sent.json()["external_reply_id"] == "wamid.out.1"

        deliveries = client.get("/api/v1/social-hub/whatsapp/delivery-status").json()
        assert len(deliveries) == 1 and deliveries[0]["status"] == "delivered"

    # Gemini Agent Unified 6 Phrases
    tasks = WorkspaceTasksService(db)
    cal = CalendarEventsService(db)
    rems = ReminderService(db)
    knowledge = KnowledgeLibraryService(db)
    notifs = NotificationService(db, events)
    perms = PermissionBroker(db)
    projects = ProjectService(db, tasks, knowledge)
    settings_store = SettingsStore(db)
    planner = PlannerService(tasks, cal, rems, projects, None, perms, settings_store)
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

    # 1. "Show my unread emails."
    unread_gm = orch._execute_tool(LOCAL_OWNER_ID, "search_gmail_live", {"unread_only": True})
    assert unread_gm["success"] is True and unread_gm["evidence"]["count"] == 1
    gm_item_id = unread_gm["data"]["emails"][0]["inbox_item_id"]

    # 2. "Summarise my Telegram conversations."
    tg_sum = orch._execute_tool(LOCAL_OWNER_ID, "get_communication_digest", {"platform": "telegram", "period": "all_unread", "sync_first": True})
    assert tg_sum["success"] is True and tg_sum["data"]["by_account"][0]["total_messages"] >= 1

    # 3. "Find my recent LinkedIn messages." -> reports empty + honest platform_access_notices
    li_msgs = orch._execute_tool(LOCAL_OWNER_ID, "list_unified_messages", {"platform": "linkedin"})
    assert li_msgs["success"] is True
    assert li_msgs["data"]["messages"] == []
    assert any("messages.read" in n or "Messaging" in n for n in li_msgs["data"]["platform_access_notices"])

    # 4. "Draft a response." -> requires explicit approval (never sends)
    drafted = orch._execute_tool(LOCAL_OWNER_ID, "draft_message_reply", {"inbox_item_id": gm_item_id, "style": "concise"})
    assert drafted["approval_required"] is True and drafted["data"]["sent"] is False

    # 5. "Show my YouTube channel activity."
    yt_act = orch._execute_tool(LOCAL_OWNER_ID, "get_channel_activity", {"platform": "youtube"})
    assert yt_act["success"] is True and yt_act["data"]["channel_count"] == 1
    yt_ch = yt_act["data"]["channels"][0]
    assert yt_ch["analytics"]["watch_time_seconds"] == 9200 * 60
    assert yt_ch["recent_posts"][0]["views"] == 3200

    # 6. "Prepare a post for LinkedIn."
    li_post = orch._execute_tool(LOCAL_OWNER_ID, "create_social_draft", {"platform": "linkedin", "title": "Gait Release", "content": "New IMU benchmark live."})
    assert li_post["success"] is True and li_post["verified"] is True
