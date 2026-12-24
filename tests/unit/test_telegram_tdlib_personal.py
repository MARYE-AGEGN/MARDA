from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import queue
from typing import Any

import httpx
from fastapi.testclient import TestClient

from backend.application.calendar_events import CalendarEventsService
from backend.application.chat import LOCAL_OWNER_ID
from backend.application.events import EventBroker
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


class _StatefulTdJsonBridge:
    """Deterministic in-memory TDLib simulator supporting login, restart recovery, history, search, send, edit, delete & logout."""

    def __init__(self) -> None:
        self.client_seq = 0
        self.events: queue.Queue[dict[str, Any]] = queue.Queue()
        self.authenticated_on_disk = False
        self.last_db_key = ""
        self.require_2fa = True
        self.sent_requests: list[dict[str, Any]] = []
        self.edited_requests: list[dict[str, Any]] = []
        self.deleted_requests: list[dict[str, Any]] = []
        self.msg_seq = 60000
        self.now_ts = int(datetime.now(timezone.utc).timestamp())

        self.chats: dict[int, dict[str, Any]] = {
            1001: {
                "@type": "chat",
                "id": 1001,
                "title": "Dr. Elena Vance",
                "type": {"@type": "chatTypePrivate", "user_id": 1001},
                "unread_count": 1,
                "unread_mention_count": 0,
                "is_marked_as_unread": False,
                "last_read_inbox_message_id": 101,
                "last_message": {"id": 102, "date": self.now_ts, "content": {"@type": "messageText", "text": {"text": "Did you check the biomedical engineering gait plot?"}}},
            },
            -1002002: {
                "@type": "chat",
                "id": -1002002,
                "title": "Biomedical Research Group",
                "type": {"@type": "chatTypeSupergroup", "supergroup_id": 2002, "is_channel": False},
                "unread_count": 2,
                "unread_mention_count": 1,
                "is_marked_as_unread": False,
                "last_read_inbox_message_id": 200,
                "last_message": {"id": 202, "date": self.now_ts, "content": {"@type": "messageText", "text": {"text": "Today's biomedical engineering discussion starts at 3pm."}}},
            },
            -1003003: {
                "@type": "chat",
                "id": -1003003,
                "title": "Wearable Sensors Lab Channel",
                "type": {"@type": "chatTypeSupergroup", "supergroup_id": 3003, "is_channel": True},
                "unread_count": 0,
                "unread_mention_count": 0,
                "is_marked_as_unread": False,
                "last_read_inbox_message_id": 301,
                "last_message": {"id": 301, "date": self.now_ts, "content": {"@type": "messageText", "text": {"text": "Channel v2 dataset uploaded."}}},
            },
        }
        self.messages_by_chat: dict[int, list[dict[str, Any]]] = {
            1001: [
                {
                    "id": 102,
                    "chat_id": 1001,
                    "date": self.now_ts,
                    "is_outgoing": False,
                    "sender_id": {"@type": "messageSenderUser", "user_id": 1001},
                    "content": {"@type": "messageText", "text": {"text": "Did you check the biomedical engineering gait plot?"}},
                },
                {
                    "id": 101,
                    "chat_id": 1001,
                    "date": self.now_ts - 120,
                    "is_outgoing": True,
                    "sender_id": {"@type": "messageSenderUser", "user_id": 555000},
                    "content": {"@type": "messageDocument", "document": {"file_name": "gait_report.pdf", "mime_type": "application/pdf", "document": {"size": 204800}}, "caption": {"text": "Sending initial PDF"}},
                },
            ],
            -1002002: [
                {
                    "id": 202,
                    "chat_id": -1002002,
                    "date": self.now_ts,
                    "is_outgoing": False,
                    "sender_id": {"@type": "messageSenderUser", "user_id": 1002},
                    "reply_to": {"@type": "messageReplyToMessage", "chat_id": -1002002, "message_id": 201},
                    "content": {"@type": "messageText", "text": {"text": "Today's biomedical engineering discussion starts at 3pm."}},
                },
                {
                    "id": 201,
                    "chat_id": -1002002,
                    "date": self.now_ts - 300,
                    "is_outgoing": False,
                    "sender_id": {"@type": "messageSenderUser", "user_id": 1001},
                    "content": {"@type": "messageText", "text": {"text": "Please bring IMU validation metrics."}},
                },
            ],
            -1003003: [
                {
                    "id": 301,
                    "chat_id": -1003003,
                    "date": self.now_ts - 600,
                    "is_outgoing": False,
                    "sender_id": {"@type": "messageSenderChat", "chat_id": -1003003},
                    "content": {"@type": "messageText", "text": {"text": "Channel v2 dataset uploaded."}},
                }
            ],
        }

    def td_execute(self, req: dict[str, Any]) -> dict[str, Any]:
        if req.get("@type") == "getOption" and req.get("name") == "version":
            return {"@type": "optionValueString", "value": "1.8.71"}
        return {"@type": "ok"}

    def td_create_client_id(self) -> int:
        self.client_seq += 1
        return self.client_seq

    def td_receive(self, timeout: float) -> dict[str, Any] | None:
        try:
            return self.events.get(timeout=min(timeout, 0.05))
        except queue.Empty:
            return None

    def td_send(self, client_id: int, req: dict[str, Any]) -> None:
        rtype = str(req.get("@type") or "")
        extra = req.get("@extra")

        def emit(obj: dict[str, Any]) -> None:
            out = dict(obj)
            if extra is not None:
                out["@extra"] = extra
            out["@client_id"] = client_id
            self.events.put(out)

        if rtype == "getAuthorizationState":
            emit({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateWaitTdlibParameters"}})
        elif rtype == "setTdlibParameters":
            db_dir = Path(str(req["database_directory"]))
            db_dir.mkdir(parents=True, exist_ok=True)
            (db_dir / "td.binlog").write_text("encrypted-binlog", encoding="utf-8")
            self.last_db_key = str(req["database_encryption_key"])
            emit({"@type": "ok"})
            next_state = "authorizationStateReady" if self.authenticated_on_disk else "authorizationStateWaitPhoneNumber"
            emit({"@type": "updateAuthorizationState", "authorization_state": {"@type": next_state}})
        elif rtype == "setAuthenticationPhoneNumber":
            emit({"@type": "ok"})
            emit({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateWaitCode"}})
        elif rtype == "checkAuthenticationCode":
            if req.get("code") != "47291":
                emit({"@type": "error", "code": 400, "message": "PHONE_CODE_INVALID"})
                return
            emit({"@type": "ok"})
            if self.require_2fa:
                emit({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateWaitPassword", "password_hint": "research-pin"}})
            else:
                self.authenticated_on_disk = True
                emit({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateReady"}})
        elif rtype == "checkAuthenticationPassword":
            if req.get("password") != "my-tdlib-2fa-secret":
                emit({"@type": "error", "code": 400, "message": "PASSWORD_HASH_INVALID"})
                return
            self.authenticated_on_disk = True
            emit({"@type": "ok"})
            emit({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateReady"}})
        elif rtype == "getMe":
            emit({"@type": "user", "id": 555000, "first_name": "Owner", "last_name": "User", "phone_number": "491700001", "usernames": {"active_usernames": ["owner_user"]}})
        elif rtype == "loadChats":
            emit({"@type": "ok"})
        elif rtype == "getChats":
            emit({"@type": "chats", "chat_ids": list(self.chats.keys())})
        elif rtype == "searchChats":
            q = str(req.get("query") or "").lower()
            matched = [cid for cid, c in self.chats.items() if q in c["title"].lower()]
            emit({"@type": "chats", "chat_ids": matched})
        elif rtype == "getChat":
            cid = int(req["chat_id"])
            emit(self.chats[cid])
        elif rtype == "getSupergroup":
            sg = int(req["supergroup_id"])
            if sg == 2002:
                emit({"@type": "supergroup", "id": 2002, "is_channel": False, "usernames": {"active_usernames": ["biomed_research_grp"]}})
            else:
                emit({"@type": "supergroup", "id": 3003, "is_channel": True, "usernames": {"active_usernames": ["wearable_lab_ch"]}})
        elif rtype == "getUser":
            uid = int(req["user_id"])
            if uid == 1001:
                emit({"@type": "user", "id": 1001, "first_name": "Dr. Elena", "last_name": "Vance", "usernames": {"active_usernames": ["elena_v"]}})
            elif uid == 1002:
                emit({"@type": "user", "id": 1002, "first_name": "Jonas", "last_name": "K.", "usernames": {"active_usernames": ["jonas_k"]}})
            else:
                emit({"@type": "user", "id": 555000, "first_name": "Owner", "last_name": "User", "usernames": {"active_usernames": ["owner_user"]}})
        elif rtype == "getMessage":
            cid = int(req["chat_id"])
            mid = int(req["message_id"])
            found = next((m for m in self.messages_by_chat.get(cid, []) if m["id"] == mid), None)
            emit(found or {"@type": "error", "code": 404, "message": "Message not found"})
        elif rtype == "getChatHistory":
            cid = int(req["chat_id"])
            emit({"@type": "messages", "messages": list(self.messages_by_chat.get(cid, []))})
        elif rtype in {"searchMessages", "searchChatMessages"}:
            q = str(req.get("query") or "").lower()
            pool = self.messages_by_chat.get(int(req["chat_id"]), []) if rtype == "searchChatMessages" else [m for ms in self.messages_by_chat.values() for m in ms]
            hits = [m for m in pool if q in json.dumps(m).lower()]
            emit({"@type": "messages", "messages": hits})
        elif rtype == "sendMessage":
            cid = int(req["chat_id"])
            txt = str((((req.get("input_message_content") or {}).get("text") or {}).get("text")) or "")
            rid = ((req.get("reply_to") or {}).get("message_id"))
            temp_id = 900001
            self.msg_seq += 1
            real_id = self.msg_seq
            new_msg = {
                "@type": "message",
                "id": real_id,
                "chat_id": cid,
                "date": self.now_ts + 5,
                "is_outgoing": True,
                "sender_id": {"@type": "messageSenderUser", "user_id": 555000},
                "content": {"@type": "messageText", "text": {"text": txt}},
            }
            if rid:
                new_msg["reply_to"] = {"@type": "messageReplyToMessage", "chat_id": cid, "message_id": rid}
            self.messages_by_chat.setdefault(cid, []).insert(0, new_msg)
            self.sent_requests.append({"chat_id": cid, "text": txt, "reply_to": rid, "message_id": real_id})
            emit({"@type": "message", "id": temp_id, "chat_id": cid})
            emit({"@type": "updateMessageSendSucceeded", "old_message_id": temp_id, "message": new_msg})
        elif rtype == "editMessageText":
            cid = int(req["chat_id"])
            mid = int(req["message_id"])
            new_txt = str((((req.get("input_message_content") or {}).get("text") or {}).get("text")) or "")
            for m in self.messages_by_chat.get(cid, []):
                if m["id"] == mid:
                    m["content"]["text"]["text"] = new_txt
            self.edited_requests.append({"chat_id": cid, "message_id": mid, "text": new_txt})
            emit({"@type": "message", "id": mid, "chat_id": cid})
        elif rtype == "deleteMessages":
            cid = int(req["chat_id"])
            mids = set(int(x) for x in req.get("message_ids") or [])
            self.messages_by_chat[cid] = [m for m in self.messages_by_chat.get(cid, []) if m["id"] not in mids]
            self.deleted_requests.append({"chat_id": cid, "message_ids": list(mids), "revoke": req.get("revoke")})
            emit({"@type": "ok"})
        elif rtype == "logOut":
            self.authenticated_on_disk = False
            emit({"@type": "ok"})
            emit({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateClosed"}})
        elif rtype == "close":
            emit({"@type": "updateAuthorizationState", "authorization_state": {"@type": "authorizationStateClosed"}})


def test_tdlib_personal_account_14_step_acceptance_lifecycle_and_gemini(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCreds()
    events = EventBroker()
    bridge = _StatefulTdJsonBridge()

    def bot_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/getMe" in url:
            return httpx.Response(200, json={"ok": True, "result": {"id": 9900, "first_name": "Insight Bot", "username": "SchoolofInsightbot"}})
        if "/getUpdates" in url:
            return httpx.Response(200, json={"ok": True, "result": [{"update_id": 1, "message": {"message_id": 77, "date": bridge.now_ts, "chat": {"id": 4000, "type": "private"}, "from": {"first_name": "BotTester"}, "text": "Bot-only test ping"}}]})
        return httpx.Response(404)

    tg_mgr = TelegramPersonalManager(creds, data_dir=tmp_path, tdjson_bridge=bridge)
    hub = SocialHubService(db, credential_store=creds, event_broker=events, telegram_personal=tg_mgr, data_dir=tmp_path)
    hub.registry.set_transport("telegram", httpx.MockTransport(bot_handler))

    # Keep separate @example_bot connection intact
    bot_acc = hub.connect_telegram_bot(LOCAL_OWNER_ID, bot_token="9900:bot_secret_123456")
    hub.sync_account(LOCAL_OWNER_ID, str(bot_acc["id"]))

    app = create_app(settings, bootstrap_token="tdlib-acceptance-bootstrap-token-32char", database=db, credential_store=creds)
    app.state.social_hub_service = hub

    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert client.post("/api/v1/session", json={"bootstrap_token": "tdlib-acceptance-bootstrap-token-32char"}).status_code == 200

        # Steps 1-2: Configure api_id / api_hash (never exposed), Phone + OTP + 2FA -> verify identity
        cfg = client.put("/api/v1/social-hub/telegram/personal/config", json={"api_id": 22334455, "api_hash": "fedcba9876543210fedcba9876543210"})
        assert cfg.status_code == 200
        assert "fedcba9876543210" not in cfg.text
        assert cfg.json()["tdlib_version"] == "1.8.71"

        ph = client.post("/api/v1/social-hub/telegram/personal/phone/start", json={"phone_number": "+491700001"})
        assert ph.status_code == 200 and ph.json()["status"] == "code_sent"

        wrong_code_res = client.post("/api/v1/social-hub/telegram/personal/phone/verify", json={"code": "00000"})
        assert wrong_code_res.status_code == 400
        assert "PHONE_CODE_INVALID" in wrong_code_res.json()["detail"]

        code_res = client.post("/api/v1/social-hub/telegram/personal/phone/verify", json={"code": "47291"})
        assert code_res.status_code == 200 and code_res.json()["status"] == "password_required"
        assert code_res.json()["password_hint"] == "research-pin"

        wrong_2fa_res = client.post("/api/v1/social-hub/telegram/personal/2fa", json={"password": "wrong-password"})
        assert wrong_2fa_res.status_code == 400
        assert "PASSWORD_HASH_INVALID" in wrong_2fa_res.json()["detail"]
        state_after_bad_2fa = client.get("/api/v1/social-hub/telegram/personal/state")
        assert state_after_bad_2fa.status_code == 200
        assert state_after_bad_2fa.json()["auth_state"] == "authorizationStateWaitPassword"

        twofa_res = client.post("/api/v1/social-hub/telegram/personal/2fa", json={"password": "my-tdlib-2fa-secret"})
        assert twofa_res.status_code == 200 and twofa_res.json()["status"] == "authorized"
        pers_acc = twofa_res.json()["account"]
        assert pers_acc["display_name"] == "Owner User"
        assert pers_acc["username"] == "@owner_user"
        assert pers_acc["connection_kind"] == "telegram_personal"
        assert "my-tdlib-2fa-secret" not in json.dumps(creds.store)
        assert "47291" not in json.dumps(creds.store)
        assert bridge.last_db_key and creds.get("telegram.tdlib.db_key.local") == bridge.last_db_key

        # Steps 3-7: Chats, Private conversation, Outgoing + Incoming + Media metadata, Group conversation, Search keyword
        chats = client.get("/api/v1/social-hub/telegram/personal/chats").json()
        assert {c["chat_type"] for c in chats} == {"private", "supergroup", "channel"}

        priv_hist = client.get("/api/v1/social-hub/telegram/personal/chats/1001/messages").json()
        assert len(priv_hist["messages"]) == 2
        assert any(m["is_outgoing"] is False for m in priv_hist["messages"])
        assert any(m["is_outgoing"] is True and m["media_metadata"]["file_name"] == "gait_report.pdf" for m in priv_hist["messages"])

        grp_hist = client.get("/api/v1/social-hub/telegram/personal/chats/-1002002/messages").json()
        assert any("Reply to: Please bring IMU validation" in m["related_post_excerpt"] for m in grp_hist["messages"])

        search_hits = client.get("/api/v1/social-hub/telegram/personal/search?query=biomedical+engineering").json()
        assert len(search_hits) >= 2

        # Steps 8-12: Sync -> Draft reply -> Edit draft -> Approval gate -> Send -> Verify in conversation history!
        client.post(f"/api/v1/social-hub/accounts/{pers_acc['id']}/sync")
        inbox_items = client.get(f"/api/v1/social-hub/inbox?account_id={pers_acc['id']}").json()
        elena_item = next(i for i in inbox_items if "gait plot" in i["body"])

        draft = client.post(f"/api/v1/social-hub/inbox/{elena_item['id']}/responses", json={"style": "concise"}).json()
        edited = client.patch(f"/api/v1/social-hub/responses/{draft['id']}", json={"edited_content": "Yes Elena, reviewed the biomedical plot!"}).json()
        assert edited["edited_content"] == "Yes Elena, reviewed the biomedical plot!"

        client.post(f"/api/v1/social-hub/responses/{draft['id']}/request-approval")
        assert client.post(f"/api/v1/social-hub/responses/{draft['id']}/send", json={"approve_now": False}).status_code == 409

        client.post(f"/api/v1/social-hub/responses/{draft['id']}/decision", json={"decision": "approve"})
        sent = client.post(f"/api/v1/social-hub/responses/{draft['id']}/send", json={"approve_now": False})
        assert sent.status_code == 200
        sent_data = sent.json()
        assert sent_data["delivery_verification"]["verified"] is True
        verified_mid = sent_data["delivery_verification"]["message_id"]

        hist_after = client.get("/api/v1/social-hub/telegram/personal/chats/1001/messages").json()
        assert any(m["message_id"] == verified_mid and "reviewed the biomedical plot" in m["body"] for m in hist_after["messages"])

        # Gemini agent unified queries + bot isolation + edit/delete gating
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
        )

        # Personal filtered unified messages MUST NEVER include @example_bot messages
        pers_only = orch._execute_tool(LOCAL_OWNER_ID, "list_unified_messages", {"platform": "telegram", "connection_kind": "telegram_personal"})
        assert pers_only["success"] is True
        assert all("Bot-only test ping" not in m["body_preview"] for m in pers_only["data"]["messages"])

        g_chats = orch._execute_tool(LOCAL_OWNER_ID, "telegram_personal_chats", {"unread_only": True})
        assert g_chats["success"] is True and g_chats["evidence"]["count"] == 2

        g_hist = orch._execute_tool(LOCAL_OWNER_ID, "telegram_personal_history", {"chat_id_or_title": "Biomedical Research Group"})
        assert g_hist["success"] is True and g_hist["evidence"]["count"] >= 2

        g_search = orch._execute_tool(LOCAL_OWNER_ID, "telegram_personal_search", {"query": "biomedical engineering", "contact_or_chat": "Elena"})
        assert g_search["success"] is True and g_search["evidence"]["count"] == 1

        refused_edit = orch._execute_tool(LOCAL_OWNER_ID, "telegram_personal_manage_message", {"action": "edit", "chat_id": "1001", "message_id": verified_mid, "new_text": "Edited", "user_confirmed": False})
        assert refused_edit["success"] is False and refused_edit["approval_required"] is True

        ok_edit = orch._execute_tool(LOCAL_OWNER_ID, "telegram_personal_manage_message", {"action": "edit", "chat_id": "1001", "message_id": verified_mid, "new_text": "Edited confirmed!", "user_confirmed": True})
        assert ok_edit["success"] is True and bridge.edited_requests[0]["text"] == "Edited confirmed!"

        ok_del = orch._execute_tool(LOCAL_OWNER_ID, "telegram_personal_manage_message", {"action": "delete", "chat_id": "1001", "message_id": verified_mid, "user_confirmed": True})
        assert ok_del["success"] is True and len(bridge.deleted_requests) == 1

    tg_mgr.shutdown()

    # Step 13: Simulated MARDA Restart -> recover_telegram_personal_on_startup recovers authenticated TDLib session!
    tg_mgr_restarted = TelegramPersonalManager(creds, data_dir=tmp_path, tdjson_bridge=bridge)
    hub_restarted = SocialHubService(db, credential_store=creds, event_broker=events, telegram_personal=tg_mgr_restarted, data_dir=tmp_path)
    hub_restarted.registry.set_transport("telegram", httpx.MockTransport(bot_handler))
    recovered = hub_restarted.recover_telegram_personal_on_startup(LOCAL_OWNER_ID)
    assert recovered is not None and recovered["connection_status"] == "connected"
    assert hub_restarted.get_telegram_personal_state(LOCAL_OWNER_ID)["authorized"] is True
    assert len(hub_restarted.list_telegram_personal_chats(LOCAL_OWNER_ID)) == 3

    # Step 14: Disconnect / Logout -> logOut invoked, TDLib DB key & files wiped, session unusable
    hub_restarted.disconnect_account(LOCAL_OWNER_ID, str(recovered["id"]))
    assert bridge.authenticated_on_disk is False
    assert creds.get("telegram.tdlib.db_key.local") is None
    assert not (tmp_path / "telegram-tdlib" / "local").exists()
    assert hub_restarted.get_telegram_personal_state(LOCAL_OWNER_ID)["authorized"] is False
    tg_mgr_restarted.shutdown()


def test_telegram_qr_refresh_and_whatsapp_qr_endpoint(tmp_path: Path) -> None:
    import threading

    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCreds()
    events = EventBroker()
    bridge = _StatefulTdJsonBridge()
    tg_mgr = TelegramPersonalManager(creds, data_dir=tmp_path, tdjson_bridge=bridge)
    tg_mgr.save_app_config(LOCAL_OWNER_ID, api_id=123456, api_hash="abcdef1234567890abcdef1234567890")
    tg_mgr._clients[LOCAL_OWNER_ID] = {  # noqa: SLF001
        "client_id": 1,
        "auth_state": "authorizationStateWaitOtherDeviceConfirmation",
        "qr_url": "tg://login?token=rotated-token-1",
        "qr_image_data_url": "data:image/png;base64,ROTATED1",
        "password_hint": "",
        "user": None,
        "lock": threading.Lock(),
    }
    poll = tg_mgr.poll_qr_login(LOCAL_OWNER_ID, "tdlib-local")
    assert poll["status"] == "waiting_scan"
    assert poll["qr_url"] == "tg://login?token=rotated-token-1"
    assert poll["qr_image_data_url"] == "data:image/png;base64,ROTATED1"
    tg_mgr._clients.clear()  # noqa: SLF001

    hub = SocialHubService(db, credential_store=creds, event_broker=events, telegram_personal=tg_mgr, data_dir=tmp_path)
    app = create_app(settings, bootstrap_token="qr-endpoint-bootstrap-token-32char", database=db, credential_store=creds)
    app.state.social_hub_service = hub

    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert client.post("/api/v1/session", json={"bootstrap_token": "qr-endpoint-bootstrap-token-32char"}).status_code == 200

        chat_qr = client.post(
            "/api/v1/social-hub/whatsapp/qr",
            json={"mode": "chat", "phone_e164": "+251 911 223 344", "prefill_text": "Hello from MARDA"},
        )
        assert chat_qr.status_code == 200
        chat_data = chat_qr.json()
        assert chat_data["ok"] is True
        assert chat_data["mode"] == "chat"
        assert chat_data["target_url"] == "https://wa.me/251911223344?text=Hello%20from%20MARDA"
        assert chat_data["qr_image_data_url"].startswith("data:image/png;base64,")
        assert chat_data["official_api_qr_supported"] is False

        web_qr = client.post("/api/v1/social-hub/whatsapp/qr", json={"mode": "web_companion"})
        assert web_qr.status_code == 200
        web_data = web_qr.json()
        assert web_data["target_url"] == "https://web.whatsapp.com"
        assert web_data["qr_image_data_url"].startswith("data:image/png;base64,")
        assert "Meta does not offer" in web_data["instructions"]

        bad_qr = client.post("/api/v1/social-hub/whatsapp/qr", json={"mode": "chat", "phone_e164": "123"})
        assert bad_qr.status_code == 422
