from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
import httpx

from backend.application.chat import LOCAL_OWNER_ID
from backend.application.events import EventBroker
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.security.credential_store import CredentialStore
from backend.services.personal.ai_usage import AIUsageLedger
from backend.services.personal.calendar_sync import CalendarSyncService
from backend.services.personal.company_desk import CompanyDeskService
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
from backend.application.calendar_events import CalendarEventsService
from backend.application.reminders import ReminderService
from backend.application.social_hub import SocialHubService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.providers.gemini import GeminiProvider


class _MemCreds(CredentialStore):
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self.store.get(key)

    def set(self, key: str, value: str) -> None:
        self.store[key] = value

    def delete(self, key: str) -> None:
        self.store.pop(key, None)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path,
        port=8000,
        session_ttl_seconds=3600,
        ai_provider="none",
        ai_model="",
    )


def test_company_desk_full_chatwoot_lifecycle_and_gemini_tools(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCreds()
    events = EventBroker()
    notifs = NotificationService(db, events)
    hub = SocialHubService(db, credential_store=creds, event_broker=events, data_dir=tmp_path)

    # Connect a mock Telegram bot channel to link to the company
    def tg_handler(req: httpx.Request) -> httpx.Response:
        if "/getMe" in str(req.url):
            return httpx.Response(200, json={"ok": True, "result": {"id": 44, "first_name": "BHN Bot", "username": "bhn_bot"}})
        if "/getUpdates" in str(req.url):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 1,
                            "message": {
                                "message_id": 10,
                                "date": 1766500000,
                                "chat": {"id": 500, "type": "private"},
                                "from": {"first_name": "Dr. Alice"},
                                "text": "Urgent inquiry about Biomedical Horizon Networks sensor SDK",
                            },
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"ok": True, "result": []})

    hub.registry.set_transport("telegram", httpx.MockTransport(tg_handler))
    tg_acc = hub.connect_telegram_bot(LOCAL_OWNER_ID, bot_token="44:bhn-secret-token")
    hub.sync_account(LOCAL_OWNER_ID, str(tg_acc["id"]))

    desk_svc = CompanyDeskService(db, social_hub=hub, notifications=notifs, event_broker=events, settings=settings)

    class _FakeGemini:
        def __init__(self) -> None:
            self._provider = self

        def is_configured(self) -> bool:
            return True

        def generate(self, messages: list[dict[str, str]]) -> Any:
            user_txt = messages[-1]["content"]
            if "executive customer & social intelligence report" in user_txt.lower():
                return SimpleNamespace(
                    content=json.dumps(
                        {
                            "executive_summary": "Biomedical Horizon Networks has strong positive interest with 1 urgent low-rating review requiring immediate follow-up.",
                            "recommendations": ["Follow up with the 2-star reviewer immediately.", "Respond to Dr. Alice's Telegram inquiry."],
                        }
                    )
                )
            return SimpleNamespace(content="Thank you for contacting Biomedical Horizon Networks! We are happy to assist right away.")

    app = create_app(settings, bootstrap_token="company-desk-bootstrap-token-32char", database=db, credential_store=creds)
    app.state.social_hub_service = hub
    app.state.company_desk_service = desk_svc
    app.state.gemini_agent = _FakeGemini()

    with TestClient(app) as client:
        # Public bad widget token rejected
        bad = client.post("/api/v1/company-desk/public/intake/invalid-token", json={"channel": "website_chat", "sender_name": "X", "body": "Hi"})
        assert bad.status_code == 404

        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert client.post("/api/v1/session", json={"bootstrap_token": "company-desk-bootstrap-token-32char"}).status_code == 200

        # Create company & link social channel
        comp_res = client.post(
            "/api/v1/company-desk/companies",
            json={
                "name": "Biomedical Horizon Networks",
                "website_url": "https://bhn.example.org",
                "industry": "Biomedical",
                "brand_color": "#0d9488",
                "description": "Biomedical sensor analytics and hospital integration network.",
            },
        )
        assert comp_res.status_code == 201
        comp = comp_res.json()
        token = comp["widget_token"]

        link_res = client.put(f"/api/v1/company-desk/companies/{comp['id']}/channels", json={"social_account_ids": [str(tg_acc["id"])]})
        assert link_res.status_code == 200 and link_res.json()["linked_accounts_count"] == 1

        # Widget JS endpoint works
        wjs = client.get(f"/api/v1/company-desk/widget/{token}.js")
        assert wjs.status_code == 200 and "Biomedical Horizon Networks" in wjs.text

        # Public widget intake works even without Origin/session cookies (external website!)
        pub_client = TestClient(app)
        chat_in = pub_client.post(
            f"/api/v1/company-desk/public/intake/{token}",
            json={
                "channel": "website_chat",
                "sender_name": "Dr. Sara Bekele",
                "sender_email": "sara@clinic.org",
                "body": "Hello! Do you integrate with hospital HL7 systems?",
                "page_url": "https://bhn.example.org/pricing",
            },
        )
        assert chat_in.status_code == 201
        conv_id = chat_in.json()["conversation_id"]

        rev_in = pub_client.post(
            f"/api/v1/company-desk/public/intake/{token}",
            json={
                "channel": "website_review",
                "sender_name": "Mark Lee",
                "sender_email": "mark@lab.io",
                "body": "Setup guide was confusing and slow.",
                "rating": 2,
                "page_url": "https://bhn.example.org/reviews",
            },
        )
        assert rev_in.status_code == 201
        assert rev_in.json()["sentiment"] == "negative"
        assert rev_in.json()["priority"] == "urgent"

        # Canned responses auto-seeded + create custom
        canned = client.get("/api/v1/company-desk/canned-responses").json()
        assert any(c["short_code"] == "welcome" for c in canned)
        new_c = client.post("/api/v1/company-desk/canned-responses", json={"company_id": comp["id"], "short_code": "hl7", "title": "HL7 Info", "content": "Yes, we support HL7 FHIR v4."})
        assert new_c.status_code == 201

        # Private note + AI draft + public reply + ticket status/labels/CSAT
        note_res = client.post(f"/api/v1/company-desk/conversations/{conv_id}/messages", json={"body": "Escalate to engineering team.", "is_private": True})
        assert note_res.status_code == 201
        assert any(m["is_private"] == 1 for m in note_res.json()["messages"])

        draft_res = client.post(f"/api/v1/company-desk/conversations/{conv_id}/ai-draft", json={"style": "professional"})
        assert draft_res.status_code == 200 and draft_res.json()["ai_powered"] is True

        rep_res = client.post(f"/api/v1/company-desk/conversations/{conv_id}/messages", json={"body": draft_res.json()["draft"], "is_private": False})
        assert rep_res.status_code == 201 and rep_res.json()["unread_count"] == 0

        upd = client.patch(f"/api/v1/company-desk/conversations/{conv_id}", json={"status": "resolved", "priority": "high", "labels": ["hl7", "enterprise"], "csat_score": 5})
        assert upd.status_code == 200 and upd.json()["status"] == "resolved" and upd.json()["csat_score"] == 5

        # Contacts CRM update (2 website contacts + 1 auto-synced Telegram contact "Dr. Alice")
        contacts = client.get(f"/api/v1/company-desk/contacts?company_id={comp['id']}").json()
        assert len(contacts) == 3
        assert link_res.json()["synced_imported"] == 1
        ct_upd = client.patch(f"/api/v1/company-desk/contacts/{contacts[0]['id']}", json={"notes": "VIP hospital buyer", "tags": ["vip"]})
        assert ct_upd.status_code == 200 and ct_upd.json()["notes"] == "VIP hospital buyer"

        # Website health check with mocked httpx client
        def site_handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html><head><title>Biomedical Horizon Networks</title><meta name='description' content='Connected health telemetry.'></head><body><h1>Welcome</h1></body></html>")

        with httpx.Client(transport=httpx.MockTransport(site_handler)) as mock_http:
            chk = desk_svc.check_company_website(LOCAL_OWNER_ID, comp["id"], http_client=mock_http)
        assert chk is not None and chk["http_status"] == 200 and chk["page_title"] == "Biomedical Horizon Networks" and chk["ssl_ok"] is True

        # Combined Company Intelligence report (desk + reviews + website + linked social!)
        rep = client.post(f"/api/v1/company-desk/companies/{comp['id']}/analyze")
        assert rep.status_code == 200
        rj = rep.json()
        assert rj["ai_powered"] is True
        assert rj["measured_facts"]["review_count"] == 1
        assert rj["measured_facts"]["avg_rating"] == 2.0
        assert rj["measured_facts"]["social"]["total_messages"] == 1
        assert len(rj["recommendations"]) >= 1

    # Verify all 3 Gemini agent tools
    tasks = WorkspaceTasksService(db)
    cal = CalendarEventsService(db)
    rems = ReminderService(db)
    knowledge = KnowledgeLibraryService(db)
    perms = PermissionBroker(db)
    projects = ProjectService(db, tasks, knowledge)
    sstore = SettingsStore(db)
    planner = PlannerService(tasks, cal, rems, projects, CalendarSyncService(db, creds, cal), perms, sstore)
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
        settings=sstore,
        provider=GeminiProvider("dummy", sync_transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))),
        event_broker=events,
        projects=projects,
        social_hub=hub,
        company_desk=desk_svc,
    )
    t1 = orch._execute_tool(LOCAL_OWNER_ID, "list_companies_and_desk_summary", {})
    assert t1["success"] is True and t1["evidence"]["count"] == 1
    t2 = orch._execute_tool(LOCAL_OWNER_ID, "list_company_inquiries_and_reviews", {"company_name_or_id": "Biomedical Horizon", "channel": "website_review"})
    assert t2["success"] is True and t2["evidence"]["count"] == 1
    t3 = orch._execute_tool(LOCAL_OWNER_ID, "analyze_company_customer_and_social_intelligence", {"company_name_or_id": "Biomedical Horizon"})
    assert t3["success"] is True and t3["data"]["measured_facts"]["review_count"] == 1


def test_company_desk_gemini_provider_path_ai_features_and_channel_sync(tmp_path: Path) -> None:
    """Verify real GeminiProvider.generate_with_tools path (no .generate()) powers every Company Desk AI option."""
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCreds()
    events = EventBroker()
    notifs = NotificationService(db, events)
    hub = SocialHubService(db, credential_store=creds, event_broker=events, data_dir=tmp_path)

    # Connect a mock Telegram bot and insert a linked Gmail account + inbox item to test email/social sync
    def tg_handler(req: httpx.Request) -> httpx.Response:
        if "/getMe" in str(req.url):
            return httpx.Response(200, json={"ok": True, "result": {"id": 88, "first_name": "BHN Social", "username": "bhn_social_bot"}})
        if "/getUpdates" in str(req.url):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 7,
                            "message": {
                                "message_id": 70,
                                "date": 1766500100,
                                "chat": {"id": 900, "type": "private"},
                                "from": {"first_name": "Clinic Director"},
                                "text": "Can we book a Biomedical Horizon Networks demo?",
                            },
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"ok": True, "result": []})

    hub.registry.set_transport("telegram", httpx.MockTransport(tg_handler))
    tg_acc = hub.connect_telegram_bot(LOCAL_OWNER_ID, bot_token="88:bhn-social-token")
    hub.sync_account(LOCAL_OWNER_ID, str(tg_acc["id"]))

    # Seed a Gmail account & email item directly in Social Hub tables
    gmail_acc_id = "gmail-test-acct-1"
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO connected_accounts (id, owner_id, platform, display_name, username, account_identifier, granted_scopes, auth_method, connection_status, auth_status)
            VALUES (?, ?, 'gmail', 'Work Gmail', 'info@bhn.example.org', 'info@bhn.example.org', '[]', 'oauth2', 'connected', 'authenticated')
            """,
            (gmail_acc_id, LOCAL_OWNER_ID),
        )
        conn.execute(
            """
            INSERT INTO social_inbox_items (
                id, owner_id, account_id, platform, item_type, external_id, related_post_excerpt,
                sender_name, sender_handle, body, received_at, is_read, priority, sentiment
            ) VALUES (?, ?, ?, 'gmail', 'email', 'gm-msg-1', 'Partnership RFP', 'Dr. Hana <hana@hospital.org>', 'hana@hospital.org',
                      'We would like to request HL7 pricing details urgently.', '2026-12-23T12:00:00+00:00', 0, 'high', 'positive')
            """,
            ("inbox-gm-1", LOCAL_OWNER_ID, gmail_acc_id),
        )
        conn.commit()

    # Provider stub that intentionally implements ONLY generate_with_tools (matching real GeminiProvider)
    class _ToolsOnlyGeminiProvider:
        model = "gemini-test-stub"

        def generate_with_tools(
            self,
            contents: list[dict[str, Any]],
            *,
            tools: list[dict[str, Any]],
            system_instruction: str = "",
            temperature: float = 0.2,
            max_output_tokens: int = 1024,
            response_mime_type: str | None = None,
        ) -> dict[str, Any]:
            assert tools == []
            prompt = str(contents[0]["parts"][0]["text"])
            low = prompt.lower()
            if "triage this customer conversation" in low:
                text = json.dumps(
                    {
                        "sentiment": "positive",
                        "priority": "urgent",
                        "labels": ["partnership", "hl7", "pricing"],
                        "summary": "Hospital director requesting urgent HL7 pricing.",
                        "next_action": "Send HL7 pricing deck and offer demo.",
                    }
                )
            elif "executive customer & social intelligence report" in low:
                text = json.dumps(
                    {
                        "executive_summary": "Strong inbound interest across email and Telegram for HL7 demos.",
                        "key_themes": ["hl7-integration", "demo-requests", "pricing"],
                        "recommendations": ["Prioritize hospital RFP email.", "Schedule demo from Telegram inquiry."],
                    }
                )
            elif "crm profile & follow-up summary" in low:
                text = "High-intent hospital partner asking about HL7 pricing and partnership details."
            elif "company profile" in low or "cd-add-company-form" in low:
                text = json.dumps(
                    {
                        "fields": {
                            "name": "Biomedical Horizon Networks",
                            "website_url": "https://bhn.example.org",
                            "industry": "Biomedical Technology",
                            "brand_color": "#0d9488",
                            "description": "Connected biomedical telemetry and HL7 integration solutions for clinics.",
                        },
                        "summary": "Drafted company profile fields.",
                    }
                )
            elif "canned support reply template" in low or "cd-canned-form" in low:
                text = json.dumps(
                    {
                        "fields": {
                            "short_code": "hl7_pricing",
                            "title": "HL7 Pricing Reply",
                            "content": "Thank you for asking about HL7 pricing. Let us schedule a quick call to tailor a quote.",
                        },
                        "summary": "Drafted canned reply template.",
                    }
                )
            else:
                text = "Thank you for reaching out to Biomedical Horizon Networks! We will share HL7 pricing shortly."
            return {"text": text, "model": self.model, "usage": None, "latency_ms": 5}

    tasks = WorkspaceTasksService(db)
    cal = CalendarEventsService(db)
    rems = ReminderService(db)
    knowledge = KnowledgeLibraryService(db)
    perms = PermissionBroker(db)
    projects = ProjectService(db, tasks, knowledge)
    sstore = SettingsStore(db)
    planner = PlannerService(tasks, cal, rems, projects, CalendarSyncService(db, creds, cal), perms, sstore)
    win = WindowsDesktopService(settings, perms, enforce_interactive_session=False)
    voice = VoiceMediaService(settings, win)
    desk = DesktopAndVoiceService(settings, db, knowledge, projects, notifs, perms)
    desk_svc = CompanyDeskService(db, social_hub=hub, notifications=notifs, event_broker=events, settings=settings)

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
        settings=sstore,
        provider=_ToolsOnlyGeminiProvider(),
        event_broker=events,
        projects=projects,
        social_hub=hub,
        company_desk=desk_svc,
    )
    assert not hasattr(orch._provider, "generate")

    app = create_app(settings, bootstrap_token="company-desk-ai-sync-token-32char", database=db, credential_store=creds)
    app.state.social_hub_service = hub
    app.state.company_desk_service = desk_svc
    app.state.gemini_agent = orch

    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert client.post("/api/v1/session", json={"bootstrap_token": "company-desk-ai-sync-token-32char"}).status_code == 200

        # 1. AI Write for Company & Canned forms
        aw_comp = client.post(
            "/api/v1/personal/ai/assist-write",
            json={"section": "social", "target_form": "cd-add-company-form", "instruction": "Biomedical Horizon Networks"},
        )
        assert aw_comp.status_code == 200 and aw_comp.json()["fields"]["brand_color"] == "#0d9488"

        aw_can = client.post(
            "/api/v1/personal/ai/assist-write",
            json={"section": "social", "target_form": "cd-canned-form", "instruction": "HL7 pricing reply"},
        )
        assert aw_can.status_code == 200 and aw_can.json()["fields"]["short_code"] == "hl7_pricing"

        # 2. Create company, link BOTH Gmail & Telegram → auto-syncs into Email & Social Desk!
        comp = client.post("/api/v1/company-desk/companies", json={"name": "Biomedical Horizon Networks"}).json()
        link_res = client.put(
            f"/api/v1/company-desk/companies/{comp['id']}/channels",
            json={"social_account_ids": [gmail_acc_id, str(tg_acc["id"])]},
        )
        assert link_res.status_code == 200
        assert link_res.json()["synced_imported"] == 2

        # Re-sync must be idempotent (0 new duplicates)
        resync = client.post(f"/api/v1/company-desk/companies/{comp['id']}/sync-channels")
        assert resync.status_code == 200
        assert resync.json()["imported"] == 0 and resync.json()["skipped"] == 2

        # Channel filters now return REAL Email & Social tickets!
        emails = client.get(f"/api/v1/company-desk/conversations?company_id={comp['id']}&channel=email").json()
        socials = client.get(f"/api/v1/company-desk/conversations?company_id={comp['id']}&channel=social").json()
        assert len(emails) == 1 and "Partnership RFP" in emails[0]["subject"]
        assert len(socials) == 1

        conv_id = emails[0]["id"]

        # 3. Real generate_with_tools path returns ai_powered=True on ALL 4 AI features
        triage = client.post(f"/api/v1/company-desk/conversations/{conv_id}/ai-triage", json={"apply_changes": True})
        assert triage.status_code == 200
        tj = triage.json()
        assert tj["ai_powered"] is True and tj["priority"] == "urgent" and "partnership" in tj["labels"]

        draft = client.post(f"/api/v1/company-desk/conversations/{conv_id}/ai-draft", json={"style": "diplomatic"})
        assert draft.status_code == 200 and draft.json()["ai_powered"] is True

        contacts = client.get(f"/api/v1/company-desk/contacts?company_id={comp['id']}").json()
        csum = client.post(f"/api/v1/company-desk/contacts/{contacts[0]['id']}/ai-summary", json={"save_to_notes": True})
        assert csum.status_code == 200 and csum.json()["ai_powered"] is True and "HL7 pricing" in csum.json()["contact"]["notes"]

        report = client.post(f"/api/v1/company-desk/companies/{comp['id']}/analyze")
        assert report.status_code == 200
        rj = report.json()
        assert rj["ai_powered"] is True and "hl7-integration" in rj["key_themes"]


def test_clear_history_controls_and_company_website_connect_disconnect(tmp_path: Path) -> None:
    """Verify clear/delete history endpoints across services and 1-click website connect/disconnect/rotate."""
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCreds()
    events = EventBroker()
    notifs = NotificationService(db, events)
    perms = PermissionBroker(db)
    usage = AIUsageLedger(db)
    tasks = WorkspaceTasksService(db)
    hub = SocialHubService(db, credential_store=creds, event_broker=events, data_dir=tmp_path)
    desk_svc = CompanyDeskService(db, social_hub=hub, notifications=notifs, event_broker=events, settings=settings)

    # Seed notifications (1 read, 1 unread), approvals (1 pending, 1 denied), AI usage, completed/open tasks
    n1, _ = notifs.publish(LOCAL_OWNER_ID, source="system", category="general", title="Read Note", body="x", event_key="ev-1")
    notifs.publish(LOCAL_OWNER_ID, source="system", category="general", title="Unread Note", body="y", event_key="ev-2")
    notifs.mark_read(LOCAL_OWNER_ID, n1["id"])

    perms.register("task.create", lambda _o, _p: {"ok": True})
    p_pend = perms.request(LOCAL_OWNER_ID, action_type="task.create", summary="Keep pending", payload={"title": "Keep"})
    p_done = perms.request(LOCAL_OWNER_ID, action_type="task.create", summary="Clear denied", payload={"title": "Drop"})
    perms.deny(LOCAL_OWNER_ID, p_done["id"])

    usage.record(owner_id=LOCAL_OWNER_ID, provider="gemini", model="m1", feature="chat", input_tokens=10, output_tokens=5, latency_ms=20)
    t_open = tasks.create_task(LOCAL_OWNER_ID, title="Open Task")
    t_done = tasks.create_task(LOCAL_OWNER_ID, title="Done Task")
    tasks.update_task(LOCAL_OWNER_ID, t_done["id"], status="completed")

    # Seed Social Hub report, read/unread inbox items, scheduled/published posts, audit event
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO connected_accounts (id, owner_id, platform, display_name, username, account_identifier, granted_scopes, auth_method, connection_status, auth_status)
            VALUES (?, ?, 'linkedin', 'LI', 'li', 'li', '[]', 'oauth2', 'connected', 'authenticated')
            """,
            ("acc-clr-1", LOCAL_OWNER_ID),
        )
        conn.execute(
            """
            INSERT INTO social_inbox_items (id, owner_id, account_id, platform, item_type, external_id, sender_name, body, received_at, is_read)
            VALUES ('ib-r', ?, 'acc-clr-1', 'linkedin', 'comment', 'e1', 'A', 'Read', '2026-12-23T12:00:00+00:00', 1),
                   ('ib-u', ?, 'acc-clr-1', 'linkedin', 'comment', 'e2', 'B', 'Unread', '2026-12-23T12:05:00+00:00', 0)
            """,
            (LOCAL_OWNER_ID, LOCAL_OWNER_ID),
        )
        conn.execute(
            """
            INSERT INTO social_reports (id, owner_id, period_type, date_from, date_to, report_json)
            VALUES ('rep-1', ?, 'daily', '2026-12-23', '2026-12-23', '{}')
            """,
            (LOCAL_OWNER_ID,),
        )
        conn.execute(
            """
            INSERT INTO audit_events (owner_id, event_type, subject, outcome, details)
            VALUES (?, 'social.test', 'sub', 'ok', '{}')
            """,
            (LOCAL_OWNER_ID,),
        )
        conn.execute(
            """
            INSERT INTO social_scheduled_posts (id, owner_id, account_id, platform, adapted_title, adapted_content, status, idempotency_key)
            VALUES ('sp-pub', ?, 'acc-clr-1', 'linkedin', 'T1', 'C1', 'published', 'k1'),
                   ('sp-sch', ?, 'acc-clr-1', 'linkedin', 'T2', 'C2', 'scheduled', 'k2')
            """,
            (LOCAL_OWNER_ID, LOCAL_OWNER_ID),
        )
        conn.commit()

    app = create_app(settings, bootstrap_token="clear-connect-test-token-32char11", database=db, credential_store=creds)
    app.state.social_hub_service = hub
    app.state.company_desk_service = desk_svc
    app.state.notification_service = notifs
    app.state.permission_broker = perms
    app.state.ai_usage_ledger = usage
    app.state.workspace_tasks_service = tasks

    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert client.post("/api/v1/session", json={"bootstrap_token": "clear-connect-test-token-32char11"}).status_code == 200

        # Notifications clear read -> keeps unread -> clear all
        assert client.post("/api/v1/personal/notifications/clear?read_only=true").json()["cleared"] == 1
        assert client.post("/api/v1/personal/notifications/clear?read_only=false").json()["cleared"] == 1

        # Approvals clear history -> preserves pending!
        clr_ap = client.post("/api/v1/personal/approvals/clear-history?include_audit=true").json()
        assert clr_ap["cleared_requests"] == 1
        remaining_ap = client.get("/api/v1/personal/approvals").json()
        assert len(remaining_ap) == 1 and remaining_ap[0]["id"] == p_pend["id"]

        # AI usage & completed tasks clear
        assert client.post("/api/v1/personal/ai-usage/clear").json()["cleared"] == 1
        assert client.post("/api/v1/workspace-tasks/clear-completed").json()["cleared"] == 1
        assert [t["id"] for t in client.get("/api/v1/workspace-tasks").json()] == [t_open["id"]]

        # Social Hub clears
        assert client.post("/api/v1/social-hub/inbox/clear?scope=read_or_archived").json()["cleared"] == 1
        assert client.post("/api/v1/social-hub/inbox/clear?scope=all").json()["cleared"] == 1
        assert client.post("/api/v1/social-hub/publications/clear-history").json()["cleared"] == 1
        assert client.post("/api/v1/social-hub/reports/clear").json()["cleared"] == 1
        assert client.post("/api/v1/social-hub/audit-log/clear").json()["cleared"] == 1

        # Company Desk website connect / disconnect / rotate + ticket/contact/check delete
        comp = client.post("/api/v1/company-desk/companies", json={"name": "BHN Test", "website_url": "https://bhn.test"}).json()
        tok1 = comp["widget_token"]
        pub = TestClient(app)
        t1 = pub.post(f"/api/v1/company-desk/public/intake/{tok1}", json={"channel": "website_chat", "sender_name": "Kim", "body": "Hi!"})
        assert t1.status_code == 201
        conv_id = t1.json()["conversation_id"]

        # Pause/disconnect immediately blocks public intake
        disc = client.post(f"/api/v1/company-desk/companies/{comp['id']}/website-connection", json={"action": "disconnect", "clear_url": False})
        assert disc.status_code == 200 and disc.json()["status"] == "paused"
        assert pub.post(f"/api/v1/company-desk/public/intake/{tok1}", json={"channel": "website_chat", "sender_name": "Kim", "body": "Blocked"}).status_code == 404

        # Reconnect + rotate token disables old token & enables new token
        rec = client.post(f"/api/v1/company-desk/companies/{comp['id']}/website-connection", json={"action": "connect", "rotate_token": True})
        assert rec.status_code == 200 and rec.json()["status"] == "active"
        tok2 = rec.json()["widget_token"]
        assert tok2 != tok1
        assert pub.post(f"/api/v1/company-desk/public/intake/{tok1}", json={"channel": "website_chat", "sender_name": "Kim", "body": "Old"}).status_code == 404
        assert pub.post(f"/api/v1/company-desk/public/intake/{tok2}", json={"channel": "website_chat", "sender_name": "Kim", "body": "New"}).status_code == 201

        # Ticket delete + clear resolved/all + website check clear + contact delete
        assert client.delete(f"/api/v1/company-desk/conversations/{conv_id}").status_code == 200
        assert client.post(f"/api/v1/company-desk/conversations/clear?company_id={comp['id']}&resolved_only=false").json()["cleared"] == 1
        assert client.delete(f"/api/v1/company-desk/companies/{comp['id']}/website-checks").status_code == 200
        cts = client.get(f"/api/v1/company-desk/contacts?company_id={comp['id']}").json()
        assert len(cts) == 2
        assert client.delete(f"/api/v1/company-desk/contacts/{cts[0]['id']}").status_code == 200


def test_company_desk_send_live_reply_requires_approval_and_delivers(tmp_path: Path) -> None:
    """Verify send-live enforces explicit approval and delivers via linked Social Hub adapter API."""
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCreds()
    events = EventBroker()
    notifs = NotificationService(db, events)
    hub = SocialHubService(db, credential_store=creds, event_broker=events, data_dir=tmp_path)
    sent_payloads: list[dict[str, Any]] = []

    def tg_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/getMe" in url:
            return httpx.Response(200, json={"ok": True, "result": {"id": 91, "first_name": "BHN Live Bot", "username": "bhn_live_bot"}})
        if "/getUpdates" in url:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 11,
                            "message": {
                                "message_id": 201,
                                "date": 1766500200,
                                "chat": {"id": 777, "type": "private"},
                                "from": {"first_name": "Dr. Mina"},
                                "text": "Can I get onboarding docs for Biomedical Horizon Networks?",
                            },
                        }
                    ],
                },
            )
        if "/sendMessage" in url:
            body = json.loads(req.content.decode("utf-8"))
            sent_payloads.append(body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 555, "chat": {"id": body.get("chat_id")}}})
        return httpx.Response(200, json={"ok": True, "result": []})

    hub.registry.set_transport("telegram", httpx.MockTransport(tg_handler))
    tg_acc = hub.connect_telegram_bot(LOCAL_OWNER_ID, bot_token="91:bhn-live-token")
    hub.sync_account(LOCAL_OWNER_ID, str(tg_acc["id"]))

    desk_svc = CompanyDeskService(db, social_hub=hub, notifications=notifs, event_broker=events, settings=settings)
    app = create_app(settings, bootstrap_token="company-desk-send-live-token-32ch", database=db, credential_store=creds)
    app.state.social_hub_service = hub
    app.state.company_desk_service = desk_svc

    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert client.post("/api/v1/session", json={"bootstrap_token": "company-desk-send-live-token-32ch"}).status_code == 200

        comp = client.post("/api/v1/company-desk/companies", json={"name": "Biomedical Horizon Networks"}).json()
        link = client.put(f"/api/v1/company-desk/companies/{comp['id']}/channels", json={"social_account_ids": [str(tg_acc["id"])]})
        assert link.status_code == 200 and link.json()["synced_imported"] == 1

        convs = client.get(f"/api/v1/company-desk/conversations?company_id={comp['id']}&channel=social").json()
        assert len(convs) == 1
        conv_id = convs[0]["id"]

        detail = client.get(f"/api/v1/company-desk/conversations/{conv_id}").json()
        assert detail["linked_social_item_id"] is not None
        assert detail["linked_social_platform"] == "telegram"

        # Without explicit approval -> rejected cleanly (422) and nothing sent
        denied = client.post(
            f"/api/v1/company-desk/conversations/{conv_id}/send-live",
            json={"body": "Should not send", "approved": False},
        )
        assert denied.status_code == 422
        assert sent_payloads == []

        # With explicit approval -> delivers live via Telegram sendMessage and records in Desk
        sent = client.post(
            f"/api/v1/company-desk/conversations/{conv_id}/send-live",
            json={"body": "Hi Dr. Mina! Sending the onboarding guide now.", "approved": True},
        )
        assert sent.status_code == 200
        sj = sent.json()
        assert sj["delivered"] is True and sj["platform"] == "telegram"
        assert len(sent_payloads) == 1 and "onboarding guide" in sent_payloads[0]["text"]
        assert any(m["sender_type"] == "agent" and "onboarding guide" in m["body"] for m in sj["conversation"]["messages"])


