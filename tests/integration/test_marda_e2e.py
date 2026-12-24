from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.providers.base import ProviderMessage, ProviderUnavailableError
from backend.security.credential_store import InMemoryCredentialStore

ORIGIN = {"Origin": "http://127.0.0.1:8000"}


@pytest.fixture
def client(tmp_path):
    frontend = tmp_path / "frontend"
    (frontend / "assets").mkdir(parents=True)
    (frontend / "index.html").write_text("<html>MARDA</html>", encoding="utf-8")
    settings = Settings(
        project_root=tmp_path,
        data_dir=tmp_path / "app-data",
        port=8000,
        log_level="WARNING",
    )
    app = create_app(
        settings,
        bootstrap_token="e2e-bootstrap-token-value-1234567890",
        database=Database(settings),
        credential_store=InMemoryCredentialStore(),
    )
    with TestClient(app) as tc:
        yield tc


def _login(client: TestClient) -> None:
    res = client.post(
        "/api/v1/session",
        headers=ORIGIN,
        json={"bootstrap_token": "e2e-bootstrap-token-value-1234567890"},
    )
    assert res.status_code == 200


def test_personal_routes_require_session(client: TestClient) -> None:
    assert client.get("/api/v1/personal/system/status").status_code == 401
    assert client.post("/api/v1/personal/knowledge", headers=ORIGIN, json={"title": "x"}).status_code == 401


def test_journey_1_notification_to_social_reply_via_permission_broker(client: TestClient) -> None:
    """Example 1: notification -> source -> analyze -> draft -> approve -> execute -> verify."""
    _login(client)
    hub = client.app.state.social_hub_service

    def x_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/2/users/me" in url:
            return httpx.Response(200, json={"data": {"id": "x1", "name": "MARDA Owner", "username": "marda"}})
        if "/tweets" in url and req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "t1", "text": "Sensor post", "created_at": "2026-12-01T10:00:00Z"}]})
        if "/mentions" in url:
            return httpx.Response(
                200,
                json={"data": [{"id": "m1", "author_id": "u9", "text": "Can we collaborate on a biomedical pilot?", "created_at": "2026-12-02T10:00:00Z"}]},
            )
        if "/2/tweets" in url and req.method == "POST":
            return httpx.Response(201, json={"data": {"id": "reply_900"}})
        return httpx.Response(404)

    hub._registry.set_transport("x", httpx.MockTransport(x_handler))
    acc = hub.connect_with_access_token("local", platform="x", access_token="x_live_token")
    sync = hub.sync_account("local", str(acc["id"]))
    assert sync["status"] == "succeeded" and sync["items_new"] == 1

    notifs = client.get("/api/v1/personal/notifications?source=social").json()
    assert len(notifs) >= 1 and notifs[0]["platform"] == "x"

    inbox_item = hub.list_inbox("local")[0]
    draft = hub.create_response_draft("local", inbox_item["id"], style="professional")
    prop = client.post(
        "/api/v1/personal/approvals/social-reply",
        headers=ORIGIN,
        json={"response_id": draft["id"], "summary": "Send reply to X mention"},
    )
    assert prop.status_code == 201
    req_id = prop.json()["id"]

    # Execute only after explicit approval
    executed = client.post(f"/api/v1/personal/approvals/{req_id}/approve", headers=ORIGIN).json()
    assert executed["status"] == "executed"
    assert executed["result"]["external_reply_id"] == "reply_900"


def test_journey_2_research_monitor_trends_compare_project_task_and_schedule(client: TestClient) -> None:
    """Example 2: monitor source -> retrieve -> trends -> compare 3 directions -> save -> create task -> schedule reading."""
    _login(client)
    rss_xml = """<rss version="2.0"><channel>
      <item><title>AI Triage Benchmark Gap in Primary Care</title><link>https://med.example/p1</link>
        <description>Clinical AI triage reduces wait time, yet prospective validation remains an open research gap.</description>
        <category>AI Healthcare</category></item>
      <item><title>Edge ECG Biosensor Hardware Update</title><link>https://med.example/p2</link>
        <description>Medical device wearable ECG sensor startup launches FDA 510k commercial pilot opportunity.</description>
        <category>Medical Devices</category></item>
      <item><title>Federated Telemetry Noise Drift</title><link>https://med.example/p3</link>
        <description>Calibration drift problem in decentralized sensor telemetry.</description>
        <category>Telemetry</category></item>
    </channel></rss>"""

    client.app.state.research_service._transport = httpx.MockTransport(lambda req: httpx.Response(200, text=rss_xml))

    proj = client.post(
        "/api/v1/personal/projects",
        headers=ORIGIN,
        json={"name": "AI Healthcare Triage", "description": "Clinical AI validation project", "priority": "high"},
    ).json()
    src = client.post(
        "/api/v1/personal/research/sources",
        headers=ORIGIN,
        json={"kind": "rss", "label": "MedTech Feed", "target": "https://med.example/rss", "topic": "AI Healthcare"},
    ).json()

    fetched = client.post(f"/api/v1/personal/research/sources/{src['id']}/fetch", headers=ORIGIN).json()
    assert fetched["added"] == 3

    trends = client.post("/api/v1/personal/research/trends/analyze", headers=ORIGIN, json={"window_days": 30}).json()
    assert trends["facts"]["knowledge_items_analyzed"] == 3
    assert "Interpretation" in trends["interpretation"]["distinction_note"] or "interpretation" in trends

    compared = client.post("/api/v1/personal/research/compare", headers=ORIGIN, json={"project_id": proj["id"], "limit": 3}).json()
    assert len(compared["directions"]) >= 2

    # Natural-language project allocation creates approval-gated reading/work schedule without overwriting calendar
    alloc = client.post("/api/v1/personal/planner/allocate", headers=ORIGIN, json={"project_id": proj["id"], "hours": 2.0, "label": "Reading"}).json()
    assert alloc["proposal"]["status"] == "pending"
    approved = client.post(f"/api/v1/personal/approvals/{alloc['proposal']['id']}/approve", headers=ORIGIN).json()
    assert approved["status"] == "executed"
    assert len(approved["result"]["created_events"]) >= 1


def test_journey_3_voice_inspect_chrome_summarize_save_and_propose_task(client: TestClient) -> None:
    """Example 3: voice command -> inspect page -> summarize -> save knowledge -> propose task -> approve."""
    _login(client)
    html = "<html><head><title>Wearable Biosensor FDA Guidance</title></head><body><p>Guidance covers biocompatibility, bench testing, and wireless safety for clinical wearables.</p><p>Manufacturers must document calibration protocols.</p></body></html>"

    def web_handler(req: httpx.Request) -> httpx.Response:
        if "127.0.0.1:9222" in str(req.url):
            raise httpx.ConnectError("Chrome remote debugging closed", request=req)
        return httpx.Response(200, text=html, headers={"content-type": "text/html"})

    client.app.state.desktop_service._transport = httpx.MockTransport(web_handler)
    client.app.state.desktop_service._allow_browser_launch = False

    # Disconnected Chrome reports honestly, never fabricated
    chrome_st = client.get("/api/v1/personal/desktop/status").json()["chrome"]
    assert chrome_st["connected"] is False

    voice_res = client.post(
        "/api/v1/personal/voice/command",
        headers=ORIGIN,
        json={"transcript": "Inspect https://fda.example/wearable and summarise and create a follow-up task"},
    ).json()
    assert voice_res["intent"] == "inspect_url"
    assert len(voice_res["proposals"]) == 1
    assert voice_res["data"]["saved_item"]["origin"] == "browser"

    approved = client.post(
        f"/api/v1/personal/approvals/{voice_res['proposals'][0]['id']}/approve",
        headers=ORIGIN,
    ).json()
    assert approved["status"] == "executed"
    assert client.get("/api/v1/workspace-tasks").json()[0]["title"].startswith("Follow up:")


def test_journey_4_desktop_notification_classification_and_approved_reminder(client: TestClient) -> None:
    """Example 4: desktop notification -> classify importance -> recommend -> create reminder after approval."""
    _login(client)
    res = client.post(
        "/api/v1/personal/notifications/desktop",
        headers=ORIGIN,
        json={
            "app_name": "Outlook",
            "title": "URGENT: Grant submission deadline tomorrow",
            "body": "Upload signed PDF before 17:00 UTC.",
            "propose_reminder": True,
        },
    ).json()
    assert res["notification"]["priority"] == "urgent"
    assert res["proposal"] is not None

    # Dedup on identical desktop notification
    dup = client.post(
        "/api/v1/personal/notifications/desktop",
        headers=ORIGIN,
        json={
            "app_name": "Outlook",
            "title": "URGENT: Grant submission deadline tomorrow",
            "body": "Upload signed PDF before 17:00 UTC.",
            "propose_reminder": True,
        },
    ).json()
    assert dup["created"] is False

    approved = client.post(f"/api/v1/personal/approvals/{res['proposal']['id']}/approve", headers=ORIGIN).json()
    assert approved["status"] == "executed"
    rems = client.get("/api/v1/reminders").json()
    assert any("Grant submission" in r["title"] for r in rems)


def test_failure_resilience_ai_provider_error_and_backup_endpoints(client: TestClient) -> None:
    """AI provider failure fails cleanly without corrupting chat; system backup/restore & health checks hold."""
    _login(client)

    class BrokenProvider:
        name = "gemini"

        def stream(self, messages):
            raise ProviderUnavailableError("Simulated Gemini outage")

    client.app.state.chat_service._provider = BrokenProvider()
    submitted = client.post(
        "/api/v1/chat",
        headers=ORIGIN,
        json={"message": "Explain quantum tunneling briefly"},
    ).json()
    task = client.get(f"/api/v1/tasks/{submitted['task_id']}").json()
    assert task["status"] == "failed" and task["error_code"] == "provider_unavailable"

    # Backup + restore endpoints succeed
    backup = client.post("/api/v1/personal/system/backup", headers=ORIGIN, json={"label": "e2e"}).json()
    assert backup["integrity"] == "ok"
    restored = client.post("/api/v1/personal/system/restore", headers=ORIGIN, json={"backup_name": backup["name"]}).json()
    assert restored["status"] == "restored"
