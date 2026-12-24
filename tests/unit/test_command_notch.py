from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.services.personal.command_notch import CommandNotchService, clean_url


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path,
        port=8000,
        session_ttl_seconds=3600,
        log_level="INFO",
        ai_provider="none",
        ai_model="",
        sqlite_busy_timeout_ms=5000,
    )


def _mock_weather_transport() -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "geocoding-api.open-meteo.com" in url:
            q = req.url.params.get("name", "")
            if q.lower() == "nowherecity":
                return httpx.Response(200, json={"results": []})
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "name": "Addis Ababa",
                            "country": "Ethiopia",
                            "latitude": 9.03,
                            "longitude": 38.74,
                        }
                    ]
                },
            )
        if "api.open-meteo.com" in url:
            is_f = req.url.params.get("temperature_unit") == "fahrenheit"
            t0 = 68.0 if is_f else 20.0
            now = datetime.now(timezone.utc)
            h_times = [(now + timedelta(hours=i)).strftime("%Y-%m-%dT%H:00") for i in range(12)]
            d_times = [(now + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]
            return httpx.Response(
                200,
                json={
                    "current": {
                        "temperature_2m": t0,
                        "relative_humidity_2m": 21,
                        "apparent_temperature": t0 - 3,
                        "precipitation": 0.0,
                        "weather_code": 3,
                        "wind_speed_10m": 5.0,
                        "is_day": 1,
                    },
                    "hourly": {
                        "time": h_times,
                        "temperature_2m": [t0 - (i * 0.5) for i in range(12)],
                        "weather_code": [3] * 12,
                        "precipitation_probability": [5] * 12,
                        "is_day": [1] * 8 + [0] * 4,
                    },
                    "daily": {
                        "time": d_times,
                        "weather_code": [3, 2, 1, 61, 0, 2, 3],
                        "temperature_2m_max": [t0 + 3 + (i % 3) for i in range(7)],
                        "temperature_2m_min": [t0 - 10 + (i % 2) for i in range(7)],
                        "precipitation_probability_max": [2, 10, 5, 60, 0, 5, 15],
                    },
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _png_bytes(w: int = 120, h: int = 80) -> bytes:
    img = Image.new("RGBA", (w, h), (100, 120, 240, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_clean_url_strips_tracking_params() -> None:
    res = clean_url(
        "https://example.org/post?utm_source=x&utm_medium=social&fbclid=abc123&ref=keep&id=42#top"
    )
    assert "utm_source" not in res["cleaned_url"]
    assert "utm_medium" not in res["cleaned_url"]
    assert "fbclid" not in res["cleaned_url"]
    assert "ref=keep" in res["cleaned_url"]
    assert "id=42" in res["cleaned_url"]
    assert res["cleaned_url"].endswith("#top")
    assert set(res["removed_params"]) == {"utm_source", "utm_medium", "fbclid"}


def test_notch_endpoints_require_session(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings, bootstrap_token="notch-auth-test-bootstrap-token-32ch")
    with TestClient(app) as client:
        assert client.get("/api/v1/notch/system").status_code == 401
        assert client.get("/api/v1/notch/weather").status_code == 401
        assert client.get("/api/v1/notch/ai-pulse").status_code == 401
        assert client.get("/api/v1/notch/analytics").status_code == 401
        assert client.get("/api/v1/notch/clipboard").status_code == 401


def test_command_notch_full_lifecycle(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    app = create_app(
        settings,
        bootstrap_token="notch-full-test-bootstrap-token-32ch",
        database=db,
    )
    # Inject mocked weather transport, isolated Claude dir & disable real OS side effects
    app.state.command_notch_service = CommandNotchService(
        settings,
        db,
        app.state.settings_store,
        claude_projects_dir=tmp_path / "empty_claude",
        http_transport=_mock_weather_transport(),
        enable_os_calls=False,
    )

    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert (
            client.post(
                "/api/v1/session",
                json={"bootstrap_token": "notch-full-test-bootstrap-token-32ch"},
            ).status_code
            == 200
        )

        # 1. System telemetry accumulates network history
        s1 = client.get("/api/v1/notch/system")
        s2 = client.get("/api/v1/notch/system")
        assert s1.status_code == 200 and s2.status_code == 200
        data_s2 = s2.json()
        assert data_s2["logical_processors"] >= 1
        assert "memory_load_pct" in data_s2
        assert "disk_free_gb" in data_s2
        assert len(data_s2["network_history"]) >= 2

        # 2. Keep-awake & media controls
        ka_on = client.post("/api/v1/notch/keep-awake", json={"enabled": True})
        assert ka_on.status_code == 200 and ka_on.json()["keep_awake_active"] is True
        ka_off = client.post("/api/v1/notch/keep-awake", json={"enabled": False})
        assert ka_off.status_code == 200 and ka_off.json()["keep_awake_active"] is False

        assert client.post("/api/v1/notch/media", json={"action": "play_pause"}).status_code == 200
        assert client.post("/api/v1/notch/media", json={"action": "invalid_cmd"}).status_code == 422

        # 3. Live weather (mocked Open-Meteo) + C/F toggle + city config
        wc = client.get("/api/v1/notch/weather")
        assert wc.status_code == 200
        wj = wc.json()
        assert wj["ok"] is True
        assert wj["city"] == "Addis Ababa"
        assert wj["unit"] == "C"
        assert wj["current"]["temp"] == 20
        assert len(wj["hourly"]) == 12
        assert len(wj["daily"]) == 7

        wf = client.put("/api/v1/notch/weather/config", json={"city": "Addis Ababa", "unit": "F"})
        assert wf.status_code == 200
        assert wf.json()["unit"] == "F"
        assert wf.json()["current"]["temp"] == 68

        # 4. Seed real SQLite activity & verify AI Pulse + Workspace Analytics
        today_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with db.connect() as conn:
            conn.execute(
                """
                INSERT INTO workspace_projects (id, owner_id, name, status, created_at, updated_at)
                VALUES ('proj-alpha', 'local', 'Biomed Sensors', 'active', ?, ?)
                """,
                (today_ts, today_ts),
            )
            conn.execute(
                """
                INSERT INTO workspace_tasks (id, owner_id, project_id, title, status, completed_at, created_at, updated_at)
                VALUES ('task-1', 'local', 'proj-alpha', 'Calibrate IMU', 'completed', ?, ?, ?)
                """,
                (today_ts, today_ts, today_ts),
            )
            conn.execute(
                """
                INSERT INTO ai_usage_ledger (
                    id, owner_id, request_id, provider, model, feature, status,
                    input_tokens, output_tokens, cached_input_tokens, token_source, created_at
                )
                VALUES ('u1', 'local', 'r1', 'gemini', 'gemini-2.5-flash', 'chat', 'completed', 1200, 300, 500, 'measured', ?)
                """,
                (today_ts,),
            )

        fs_res = client.post(
            "/api/v1/notch/focus-sessions",
            json={
                "mode": "focus",
                "label": "Paper drafting",
                "project_id": "proj-alpha",
                "planned_minutes": 25,
                "actual_seconds": 1500,
                "status": "completed",
            },
        )
        assert fs_res.status_code == 201
        assert len(client.get("/api/v1/notch/focus-sessions").json()) == 1

        pulse = client.get("/api/v1/notch/ai-pulse?project_window=today").json()
        assert len(pulse["heatmap"]) == 112
        assert pulse["today"]["tokens"] == 1500
        assert pulse["today"]["cached_tokens"] == 500
        assert pulse["today"]["focus_minutes"] == 25.0
        assert pulse["today"]["streak_days"] >= 1
        assert pulse["active_days"] >= 1
        assert pulse["current_project"]["name"] == "Biomed Sensors"

        for period in ("today", "7d", "30d"):
            an = client.get(f"/api/v1/notch/analytics?period={period}").json()
            assert an["period"] == period
            kpi_map = {k["key"]: k["value"] for k in an["kpis"]}
            assert kpi_map["ai_requests"] == 1
            assert kpi_map["tasks_completed"] == 1
            assert kpi_map["focus_minutes"] == 25.0

        # 5. Clipboard history: capture, clean URL, dedup, secret rejection, pin, delete, clear
        c1 = client.post(
            "/api/v1/notch/clipboard/capture",
            json={"content": "https://example.org/doc?utm_source=nl&x=1", "clean_if_url": True},
        )
        assert c1.status_code == 201
        assert c1.json()["content"] == "https://example.org/doc?x=1"
        assert c1.json()["kind"] == "url"

        # Secret rejection (assembled at runtime so static secret scanners do not flag the test fixture)
        fake_google_key = "".join(["AIza", "SyFakeSecretTokenKeyValue1234567890"])
        sec_res = client.post(
            "/api/v1/notch/clipboard/capture",
            json={"content": fake_google_key},
        )
        assert sec_res.status_code == 422

        c2 = client.post("/api/v1/notch/clipboard/capture", json={"content": "Keep pinned note"})
        assert c2.status_code == 201
        pinned = client.post(f"/api/v1/notch/clipboard/{c2.json()['id']}/pin").json()
        assert pinned["pinned"] is True

        # Clear unpinned removes c1 but retains pinned c2
        clr = client.post("/api/v1/notch/clipboard/clear").json()
        assert clr["removed"] == 1
        left = client.get("/api/v1/notch/clipboard?poll=false").json()
        assert len(left) == 1 and left[0]["id"] == c2.json()["id"]

        # 6. Scratchpad
        sp = client.put("/api/v1/notch/scratchpad", json={"title": "Lab", "content": "Check sensor drift"})
        assert sp.status_code == 200
        assert client.get("/api/v1/notch/scratchpad").json()["content"] == "Check sensor drift"

        # 7. Drop shelf: text + file upload/download/delete
        st = client.post("/api/v1/notch/shelf/text", json={"label": "Quote", "text_content": "Hello shelf"})
        assert st.status_code == 201
        sf = client.post(
            "/api/v1/notch/shelf/file",
            files={"file": ("notes.txt", b"local shelf payload", "text/plain")},
        )
        assert sf.status_code == 201
        fid = sf.json()["id"]
        dl = client.get(f"/api/v1/notch/shelf/{fid}/download")
        assert dl.status_code == 200 and dl.content == b"local shelf payload"
        assert client.delete(f"/api/v1/notch/shelf/{fid}").status_code == 200
        assert client.get(f"/api/v1/notch/shelf/{fid}/download").status_code == 404

        # 8. Local Image Converter (PNG -> WEBP + resize, and PNG -> JPEG)
        raw_png = _png_bytes(120, 80)
        conv_webp = client.post(
            "/api/v1/notch/image-convert",
            files={"file": ("sample.png", raw_png, "image/png")},
            data={"target_format": "webp", "quality": "80", "max_width": "60"},
        )
        assert conv_webp.status_code == 200
        assert conv_webp.headers["content-type"] == "image/webp"
        assert conv_webp.headers["x-converted-width"] == "60"
        assert conv_webp.headers["x-converted-height"] == "40"

        conv_jpg = client.post(
            "/api/v1/notch/image-convert",
            files={"file": ("sample.png", raw_png, "image/png")},
            data={"target_format": "jpeg", "quality": "85"},
        )
        assert conv_jpg.status_code == 200
        assert conv_jpg.headers["content-type"] == "image/jpeg"

        # 9. Preferences round-trip
        pref_put = client.put(
            "/api/v1/notch/preferences",
            json={
                "notch_theme": "neon",
                "water_reminder_minutes": 45,
                "clipboard_capture_enabled": False,
            },
        )
        assert pref_put.status_code == 200
        assert pref_put.json()["notch_theme"] == "neon"
        assert pref_put.json()["water_reminder_minutes"] == 45
        assert pref_put.json()["clipboard_capture_enabled"] is False


def test_command_notch_gemini_tools_execute(tmp_path: Path) -> None:
    from backend.services.personal.ai_usage import AIUsageLedger
    from backend.services.personal.gemini_agent import GeminiAgentOrchestrator
    from backend.services.personal.settings_store import SettingsStore

    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    store = SettingsStore(db)
    notch = CommandNotchService(
        settings,
        db,
        store,
        http_transport=_mock_weather_transport(),
        enable_os_calls=False,
    )
    orch = GeminiAgentOrchestrator(
        database=db,
        usage_ledger=AIUsageLedger(db),
        windows_desktop=None,
        voice_media=None,
        desktop_service=None,
        broker=None,
        planner=None,
        tasks=None,
        reminders=None,
        events=None,
        knowledge=None,
        notifications=None,
        settings=store,
        command_notch=notch,
    )

    r_sys = orch._execute_tool("local", "get_system_metrics", {})
    assert r_sys["success"] is True and r_sys["verified"] is True

    r_w = orch._execute_tool("local", "get_weather", {"city": "Addis Ababa", "unit": "C"})
    assert r_w["success"] is True and r_w["data"]["current"]["temp"] == 20

    r_m = orch._execute_tool("local", "control_media_playback", {"action": "play_pause"})
    assert r_m["success"] is True

    r_ka = orch._execute_tool("local", "set_keep_awake", {"enabled": True})
    assert r_ka["success"] is True and r_ka["data"]["keep_awake_active"] is True

    r_cl = orch._execute_tool(
        "local",
        "manage_clipboard_and_focus",
        {"action": "clean_link", "url": "https://example.org/?utm_source=test&a=1"},
    )
    assert r_cl["success"] is True and r_cl["data"]["cleaned_url"] == "https://example.org/?a=1"

    r_pulse = orch._execute_tool("local", "manage_clipboard_and_focus", {"action": "ai_pulse"})
    assert r_pulse["success"] is True and len(r_pulse["data"]["heatmap"]) == 112

    r_an = orch._execute_tool(
        "local",
        "manage_clipboard_and_focus",
        {"action": "analytics", "period": "7d"},
    )
    assert r_an["success"] is True and r_an["data"]["period"] == "7d"



def test_numa_v2_lyrics_screen_time_files_claude_code_and_founder(tmp_path: Path) -> None:
    import json
    from backend.security.credential_store import CredentialStore
    from backend.services.personal.ai_usage import AIUsageLedger
    from backend.services.personal.command_notch import _parse_lrc
    from backend.services.personal.gemini_agent import GeminiAgentOrchestrator
    from backend.services.personal.settings_store import SettingsStore

    class _MemCreds(CredentialStore):
        def __init__(self) -> None:
            self.data: dict[str, str] = {}

        def get(self, name: str) -> str | None:
            val = self.data.get(name)
            return val if val else None

        def set(self, name: str, value: str) -> None:
            self.data[name] = value

    # 1. LRC parser
    parsed = _parse_lrc("[00:10.50] First line\n[01:02.00][01:30.25] Chorus line\n")
    assert len(parsed) == 3
    assert parsed[0] == {"time_sec": 10.5, "text": "First line"}
    assert parsed[1]["time_sec"] == 62.0
    assert parsed[2]["time_sec"] == 90.25

    # 2. Seed temp Claude Code JSONL directory
    today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    claude_dir = tmp_path / "claude_projects" / "C--Users-Test-numa-app"
    claude_dir.mkdir(parents=True)
    jsonl_lines = [
        {
            "type": "assistant",
            "timestamp": today_iso,
            "sessionId": "cc-sess-1",
            "cwd": "C:\\Users\\Test\\numa-app",
            "message": {
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 250,
                    "cache_read_input_tokens": 4000,
                    "cache_creation_input_tokens": 50,
                },
                "content": [
                    {"type": "tool_use", "name": "Read"},
                    {"type": "tool_use", "name": "Edit"},
                ],
            },
        },
        {
            "type": "assistant",
            "timestamp": today_iso,
            "sessionId": "cc-sess-1",
            "cwd": "C:\\Users\\Test\\numa-app",
            "message": {
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 100,
                    "cache_read_input_tokens": 2000,
                    "cache_creation_input_tokens": 0,
                },
                "content": [{"type": "text", "text": "Done"}],
            },
        },
    ]
    (claude_dir / "session1.jsonl").write_text(
        "\n".join(json.dumps(x) for x in jsonl_lines),
        encoding="utf-8",
    )

    now_ts = int(datetime.now(timezone.utc).timestamp())

    def mock_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "lrclib.net/api/get" in url:
            return httpx.Response(
                200,
                json={
                    "syncedLyrics": "[00:05.00] Hello world\n[00:12.00] Synced lyric line",
                    "plainLyrics": "Hello world\nSynced lyric line",
                },
            )
        if "api.stripe.com/v1/charges" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "ch_1",
                            "amount": 4900,
                            "currency": "usd",
                            "paid": True,
                            "refunded": False,
                            "status": "succeeded",
                            "created": now_ts,
                            "description": "MARDA Pro",
                            "billing_details": {"name": "Alice"},
                        }
                    ]
                },
            )
        if "api.polar.sh/v1/orders" in url:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "ord_1",
                            "net_amount": 2900,
                            "currency": "usd",
                            "status": "paid",
                            "created_at": today_iso,
                            "customer": {"name": "Bob"},
                            "product": {"name": "License"},
                        }
                    ]
                },
            )
        if "plausible.io/api/v1/stats/aggregate" in url:
            return httpx.Response(
                200,
                json={
                    "results": {
                        "visitors": {"value": 1266},
                        "pageviews": {"value": 3229},
                        "bounce_rate": {"value": 38.6},
                        "visit_duration": {"value": 171},
                    }
                },
            )
        if "plausible.io/api/v1/stats/timeseries" in url:
            return httpx.Response(200, json={"results": [{"date": "2026-12-21", "visitors": 400}, {"date": "2026-12-22", "visitors": 866}]})
        if "plausible.io/api/v1/stats/breakdown" in url:
            prop = req.url.params.get("property", "")
            if prop == "event:page":
                return httpx.Response(200, json={"results": [{"page": "/", "visitors": 969}, {"page": "/pricing", "visitors": 549}]})
            return httpx.Response(200, json={"results": [{"source": "Google", "visitors": 430}, {"source": "Direct", "visitors": 279}]})
        return httpx.Response(404)

    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    creds = _MemCreds()
    app = create_app(
        settings,
        bootstrap_token="numa-v2-test-bootstrap-token-32chars!",
        database=db,
        credential_store=creds,
    )
    notch = CommandNotchService(
        settings,
        db,
        app.state.settings_store,
        credential_store=creds,
        claude_projects_dir=tmp_path / "claude_projects",
        http_transport=httpx.MockTransport(mock_handler),
        enable_os_calls=False,
    )
    app.state.command_notch_service = notch

    with TestClient(app) as client:
        client.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert (
            client.post(
                "/api/v1/session",
                json={"bootstrap_token": "numa-v2-test-bootstrap-token-32chars!"},
            ).status_code
            == 200
        )

        # 3. Synced lyrics & now-playing
        lyr = client.get("/api/v1/notch/lyrics?title=TestTrack&artist=TestArtist")
        assert lyr.status_code == 200
        assert lyr.json()["synced"] is True
        assert len(lyr.json()["lines"]) == 2
        assert client.get("/api/v1/notch/now-playing").json()["active"] is False

        # 4. Screen time recording & aggregation
        notch.record_screen_time_sample("local", app_name="code.exe", window_title="notch.js", seconds=1800)
        notch.record_screen_time_sample("local", app_name="chrome.exe", window_title="Docs", seconds=600)
        st = client.get("/api/v1/notch/screen-time?period=today").json()
        assert st["total_seconds"] == 2400
        assert st["apps"][0]["display_name"] == "VS Code"
        assert st["apps"][0]["share_pct"] == 75.0
        assert len(st["daily_totals"]) == 7

        # 5. Recent files & security check
        safe_file = tmp_path / "research_notes.txt"
        safe_file.write_text("Biomedical notes", encoding="utf-8")
        secret_file = tmp_path / ".env"
        secret_file.write_text("SECRET=123", encoding="utf-8")

        assert client.post("/api/v1/notch/files/open", json={"file_path": str(safe_file)}).status_code == 200
        assert client.post("/api/v1/notch/files/open", json={"file_path": str(secret_file)}).status_code == 403
        fl = client.get("/api/v1/notch/files").json()
        assert any(f["name"] == "research_notes.txt" for f in fl["recent_files"])

        # 6. Claude Code JSONL AI Pulse
        cc_pulse = client.get("/api/v1/notch/ai-pulse?source=claude_code&project_window=today").json()
        assert cc_pulse["claude_code_available"] is True
        assert cc_pulse["claude_files_scanned"] == 1
        assert cc_pulse["today"]["tokens"] == 1900  # 1000+250+50 + 500+100
        assert cc_pulse["today"]["cached_tokens"] == 6000
        assert cc_pulse["today"]["messages"] == 2
        assert cc_pulse["today"]["tool_calls"] == 2
        assert cc_pulse["today"]["sessions"] == 1
        assert cc_pulse["current_project"]["name"] == "numa-app"

        # 7. Founder Revenue (Stripe + Polar) — key encrypted, never leaked
        r_cfg = client.put("/api/v1/notch/founder/revenue/config", json={"provider": "stripe", "api_key": "rk_live_secret_1234567890"})
        assert r_cfg.status_code == 200
        assert "rk_live_secret_1234567890" not in r_cfg.text
        rev = client.get("/api/v1/notch/founder/revenue?period=30d").json()
        assert rev["configured"] is True and rev["period_amount"] == 49.0 and rev["sales_count"] == 1
        assert "rk_live_secret_1234567890" not in json.dumps(rev)

        client.put("/api/v1/notch/founder/revenue/config", json={"provider": "polar", "api_key": "polar_oat_secret_1234567890"})
        rev_p = client.get("/api/v1/notch/founder/revenue?period=30d").json()
        assert rev_p["provider"] == "polar" and rev_p["period_amount"] == 29.0

        assert client.delete("/api/v1/notch/founder/revenue/config").status_code == 200
        assert client.get("/api/v1/notch/founder/revenue").json()["configured"] is False

        # 8. Founder Web Analytics (Plausible)
        w_cfg = client.put(
            "/api/v1/notch/founder/web-analytics/config",
            json={"provider": "plausible", "site_id": "marda.local", "api_key": "plausible_secret_key_123"},
        )
        assert w_cfg.status_code == 200
        assert "plausible_secret_key_123" not in w_cfg.text
        web = client.get("/api/v1/notch/founder/web-analytics?period=today").json()
        assert web["configured"] is True and web["visitors"] == 1266 and web["pageviews"] == 3229
        assert web["top_pages"][0]["label"] == "/"
        assert web["sources"][0]["label"] == "Google"
        assert client.delete("/api/v1/notch/founder/web-analytics/config").status_code == 200

        # 9. New preferences (5 themes, scale, tagline, screen time toggle)
        pref = client.put(
            "/api/v1/notch/preferences",
            json={
                "notch_theme": "frosted",
                "notch_scale": "large",
                "notch_tagline": "Building MARDA",
                "screen_time_enabled": False,
            },
        )
        assert pref.status_code == 200
        pj = pref.json()
        assert pj["notch_theme"] == "frosted"
        assert pj["notch_scale"] == "large"
        assert pj["notch_tagline"] == "Building MARDA"
        assert pj["screen_time_enabled"] is False

    # 10. All 3 new Gemini tools execute cleanly
    orch = GeminiAgentOrchestrator(
        database=db,
        usage_ledger=AIUsageLedger(db),
        windows_desktop=None,
        voice_media=None,
        desktop_service=None,
        broker=None,
        planner=None,
        tasks=None,
        reminders=None,
        events=None,
        knowledge=None,
        notifications=None,
        settings=SettingsStore(db),
        command_notch=notch,
    )
    assert orch._execute_tool("local", "get_now_playing_and_lyrics", {})["success"] is True
    assert orch._execute_tool("local", "get_screen_time_and_recent_files", {"mode": "both"})["success"] is True
    f_res = orch._execute_tool("local", "get_founder_dashboard", {"period": "30d", "ai_source": "claude_code"})
    assert f_res["success"] is True and f_res["data"]["ai_pulse"]["today"]["tokens"] == 1900
