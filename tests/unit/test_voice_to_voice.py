from __future__ import annotations

import base64
import ctypes
import io
import json
import struct
import subprocess
import wave
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.application.calendar_events import CalendarEventsService
from backend.application.events import EventBroker
from backend.application.reminders import ReminderService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.security.credential_store import InMemoryCredentialStore
from backend.security.permissions import PermissionBroker
from backend.services.personal.agent import VOICE_ACCEPTANCE_STEPS, PersonalAgentService
from backend.services.personal.calendar_sync import CalendarSyncService
from backend.services.personal.desktop_control import DesktopAndVoiceService
from backend.services.personal.knowledge import KnowledgeLibraryService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.planner import PlannerService
from backend.services.personal.projects import ProjectService
from backend.services.personal.research_trends import ResearchAndTrendsService
from backend.services.personal.routines import RoutineService
from backend.services.personal.settings_store import SettingsStore
from backend.services.personal.voice_media import VoiceMediaService, compute_wav_metrics
from backend.services.personal.windows_desktop import WindowsDesktopService


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path.cwd(),
        data_dir=tmp_path / "data",
        ai_provider="none",
        ai_model="",
        sqlite_busy_timeout_ms=5000,
        port=8000,
        session_ttl_seconds=1800,
        log_level="WARNING",
    )


def _pcm_wav_bytes(*, amplitude: int = 2500, frames: int = 3200, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        raw = b"".join(struct.pack("<h", amplitude if (i % 16) < 8 else -amplitude) for i in range(frames))
        wf.writeframes(raw)
    return buf.getvalue()


def _agent_env(tmp_path: Path, *, chrome_transport: httpx.BaseTransport | None = None):
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    broker = EventBroker()
    creds = InMemoryCredentialStore()
    kl = KnowledgeLibraryService(db)
    tasks = WorkspaceTasksService(db)
    events = CalendarEventsService(db)
    rems = ReminderService(db)
    projs = ProjectService(db, tasks, kl)
    cal_sync = CalendarSyncService(db, events, creds)
    notifs = NotificationService(db, broker)
    perms = PermissionBroker(db)
    cfg = SettingsStore(db)
    planner = PlannerService(tasks, events, rems, projs, cal_sync, perms, cfg)
    research = ResearchAndTrendsService(db, kl, projs, notifs)
    routines = RoutineService(db, cfg, notifs, tasks, events, projs, kl, planner, research)

    def html_transport(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=(
                b"<html><head><title>Wearable IMU Gait Sensor Review</title></head>"
                b"<body><article>"
                b"<p>The researchers found that ankle-mounted IMUs demonstrated 96.4% gait event detection accuracy.</p>"
                b"<p>Conclusion: triaxial accelerometer plus gyroscope fusion improves clinical stride velocity estimation.</p>"
                b"</article></body></html>"
            ),
        )

    desktop_ctrl = DesktopAndVoiceService(settings, db, kl, projs, notifs, perms, transport=httpx.MockTransport(html_transport))
    wd = WindowsDesktopService(settings, perms, transport=chrome_transport)
    vm = VoiceMediaService(settings, wd)
    agent = PersonalAgentService(
        knowledge=kl, projects=projs, tasks=tasks, events=events, planner=planner,
        routines=routines, research=research, notifications=notifs, broker=perms,
        desktop=desktop_ctrl, settings=cfg, windows_desktop=wd, voice_media=vm, database=db,
    )
    return settings, db, perms, wd, vm, agent


def test_wav_metrics_validation_and_unavailable_devices(tmp_path: Path) -> None:
    wav = _pcm_wav_bytes(amplitude=3000, frames=3200)
    metrics = compute_wav_metrics(wav)
    assert metrics["valid"] is True
    assert metrics["rms_level"] > 2000
    assert metrics["speech_detected"] is True

    silent = _pcm_wav_bytes(amplitude=0, frames=1600)
    s_metrics = compute_wav_metrics(silent)
    assert s_metrics["valid"] is True
    assert s_metrics["rms_level"] == 0.0
    assert s_metrics["speech_detected"] is False

    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    wd = WindowsDesktopService(settings, PermissionBroker(db))
    vm = VoiceMediaService(settings, wd)

    with pytest.raises(ValueError, match="RIFF"):
        vm.save_and_transcribe_wav_bytes(b"NOT_A_WAV_FILE_PAYLOAD_" * 4)

    saved_res = vm.save_and_transcribe_wav_bytes(wav)
    assert saved_res["recorded"]["ok"] is True
    assert saved_res["recorded"]["speech_detected"] is True
    assert Path(saved_res["recorded"]["path"]).is_file()

    # Device disconnection handling: waveIn=0 and waveOut=0 must be reported honestly
    with (
        patch.object(ctypes.windll.winmm, "waveInGetNumDevs", return_value=0),
        patch.object(ctypes.windll.winmm, "waveOutGetNumDevs", return_value=0),
    ):
        rec_fail = vm.record_microphone_wav(1.0)
        assert rec_fail["ok"] is False
        assert "No Windows microphone" in rec_fail["error"]

        spk_fail = vm.speak("Testing missing speaker", wait=True)
        assert spk_fail["spoken"] is False
        assert spk_fail["audio_output_available"] is False


def test_simulated_sapi_wav_offline_speech_recognition(tmp_path: Path) -> None:
    """Simulated audio test: synthesizes a WAV file via Windows SpeechSynthesizer and verifies offline System.Speech transcription."""
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    wd = WindowsDesktopService(settings, PermissionBroker(db))
    vm = VoiceMediaService(settings, wd)
    if not vm.installed_windows_recognizers():
        pytest.skip("No Windows System.Speech recognizer installed.")

    sim_wav = tmp_path / "simulated-open-chrome.wav"
    escaped = str(sim_wav).replace("'", "''")
    ps = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$s.Rate = -1; "
        f"$s.SetOutputToWaveFile('{escaped}'); "
        "$s.Speak('Open Chrome'); "
        "$s.SetOutputToNull(); "
        "$s.Dispose();"
    )
    proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=15.0)
    assert proc.returncode == 0, proc.stderr
    assert sim_wav.is_file()

    trans = vm.transcribe_wav_offline(sim_wav)
    assert trans["ok"] is True
    assert "chrome" in trans["transcript"].lower()


def test_wake_prefix_and_conversational_desktop_acceptance_sequence(tmp_path: Path) -> None:
    opened_urls: list[str] = []

    def chrome_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/json/list":
            return httpx.Response(
                200,
                json=[
                    {"id": "tab-gait", "type": "page", "title": "Wearable IMU Gait Sensor Review", "url": "https://pubmed.ncbi.nlm.nih.gov/123456/"},
                    {"id": "tab-search", "type": "page", "title": "wearable sensors used in gait analysis - Google Search", "url": "https://www.google.com/search?q=wearable+sensors"},
                ],
            )
        if path.startswith("/json/new"):
            opened_urls.append(str(req.url))
            return httpx.Response(200, json={"id": "tab-new", "url": str(req.url)})
        if path.startswith("/json/activate/"):
            return httpx.Response(200, text="activated")
        return httpx.Response(404)

    _, db, perms, wd, vm, agent = _agent_env(tmp_path, chrome_transport=httpx.MockTransport(chrome_handler))

    # Test 1: Initial conversation + polite / STT alias phrases observed in live testing
    r_hello = agent.handle_voice_command("local", "Hello MARDA, can you hear me?")
    assert r_hello["tool"] == "voice.greeting"
    assert r_hello["verified"] is True
    assert "yes, i can hear you" in r_hello["reply"].lower()
    assert agent.handle_voice_command("local", "Hello")["tool"] == "voice.greeting"

    with patch.object(wd, "open_application", return_value={"ok": True, "app": "chrome", "pid": 4242, "hwnd": 1001, "title": "Google Chrome", "verified": True}):
        r1 = agent.handle_voice_command("local", "MARDA, open Chrome.")
        assert r1["tool"] == "desktop.open_app"
        assert r1["verified"] is True
        assert "chrome is open" in r1["reply"].lower()
        assert agent.handle_voice_command("local", "Could you open the browser")["tool"] == "desktop.open_app"
        assert agent.handle_voice_command("local", "Do you open the Chrome")["tool"] == "desktop.open_app"

    with patch.object(wd, "open_application", return_value={"ok": True, "app": "notepad", "pid": 5100, "hwnd": 2002, "title": "Untitled - Notepad", "verified": True}):
        assert agent.handle_voice_command("local", "Could you open the North part")["tool"] == "desktop.open_app"

    # Test 2 & 3: Google search -> extracted research result -> combined open & explain + conversational open it
    wd._last_search_results = [
        {"index": 1, "title": "IMU Gait Sensor Review", "url": "https://pubmed.ncbi.nlm.nih.gov/123456/", "domain": "pubmed.ncbi.nlm.nih.gov", "is_research": True, "score": 8.0},
    ]
    with patch.object(wd, "_inspect_google_tab", return_value={"verified_loaded": True, "captcha_detected": False, "results": wd._last_search_results}):
        r2 = agent.handle_voice_command("local", "Search Google for wearable sensors used in gait analysis.")
        assert r2["tool"] == "chrome.google_search"
        assert r2["verified"] is True
        assert any("wearable" in u for u in opened_urls)

    wd._last_search_results = [
        {"index": 1, "title": "IMU Gait Sensor Review", "url": "https://pubmed.ncbi.nlm.nih.gov/123456/", "domain": "pubmed.ncbi.nlm.nih.gov", "is_research": True, "score": 8.0},
    ]
    r_combo = agent.handle_voice_command("local", "Open the most relevant research result and explain it.")
    assert r_combo["tool"] == "chrome.open_and_explain"
    assert r_combo["verified"] is True
    assert "96.4%" in r_combo["reply"]

    wd._last_search_results = [
        {"index": 1, "title": "IMU Gait Sensor Review", "url": "https://pubmed.ncbi.nlm.nih.gov/123456/", "domain": "pubmed.ncbi.nlm.nih.gov", "is_research": True, "score": 8.0},
    ]
    r3 = agent.handle_voice_command("local", "Yes, open the most relevant result.")
    assert r3["tool"] == "chrome.open_search_result"
    assert r3["verified"] is True
    assert "pubmed" in r3["reply"].lower()

    # Test 4: Read & explain grounded findings + Save that follow-up
    r4 = agent.handle_voice_command("local", "Yes, read it.")
    assert r4["tool"] == "chrome.read_current_page"
    assert r4["verified"] is True
    assert "96.4%" in r4["reply"]

    r_save = agent.handle_voice_command("local", "Save that.")
    assert r_save["tool"] == "knowledge.create_item"
    assert r_save["verified"] is True

    # Test 5: Screenshot of current screen & repeat last screenshot
    from PIL import Image

    fake_img = Image.new("RGB", (64, 48), color=(30, 90, 140))
    with patch("backend.services.personal.windows_desktop.ImageGrab.grab", return_value=fake_img):
        r5 = agent.handle_voice_command("local", "Take a screenshot of my current screen and show it to me.")
        assert r5["tool"] == "desktop.screenshot"
        assert r5["parameters"]["window_target"] == ""
        assert r5["verified"] is True
        assert r5["media_url"].startswith("/api/v1/personal/desktop/screenshots/")

    r9b = agent.handle_voice_command("local", "Can you repeat the last screenshot?")
    assert r9b["tool"] == "desktop.show_screenshot"
    assert r9b["media_url"] == r5["media_url"]

    # Test 6 & 8: Minimise Chrome & Restore it (pronoun resolution!)
    with (
        patch.object(wd, "minimize_window", return_value={"ok": True, "action": "minimize", "hwnd": 1001, "title": "Google Chrome", "minimized": True}) as min_mock,
        patch.object(wd, "restore_window", return_value={"ok": True, "action": "restore", "hwnd": 1001, "title": "Google Chrome", "minimized": False}) as rest_mock,
    ):
        r6a = agent.handle_voice_command("local", "Minimise Chrome.")
        assert r6a["tool"] == "desktop.window.minimize" and r6a["verified"] is True
        r6b = agent.handle_voice_command("local", "Restore it.")
        assert r6b["tool"] == "desktop.window.restore" and r6b["verified"] is True
        assert min_mock.call_args[0][0].lower() == "chrome"
        assert rest_mock.call_args[0][0].lower() == "chrome"

    # Test 7: Open Notepad and type
    with patch.object(wd, "open_notepad_and_type", return_value={"ok": True, "app": "notepad", "pid": 5150, "hwnd": 2002, "title": "Untitled - Notepad", "text": "MARDA voice control is working", "typed_chars": 30, "verified": True}):
        r7 = agent.handle_voice_command("local", "Open Notepad and type: MARDA voice control is working.")
        assert r7["tool"] == "desktop.notepad_type"
        assert r7["verified"] is True
        assert "MARDA voice control is working" in r7["reply"]

    # Test 8: Camera deferred speech behavior for UI turn-taking
    r8 = agent.handle_voice_command("local", "Open my camera preview.", speak_reply=True, defer_ui_speech=True)
    assert r8["ui_action"] == "camera_open"
    assert r8["defer_speech"] is True
    assert r8["spoken"]["spoken"] is False

    # Test 9 / 7: What did I ask you to do?
    r9a = agent.handle_voice_command("local", "What did I ask you to do?")
    assert r9a["tool"] == "voice.history"
    assert r9a["verified"] is True
    assert "desktop.notepad_type" in r9a["reply"]

    # Test 10: Clarification, Stop Listening, CAPTCHA honesty, and PermissionBroker enforcement
    r_unclear = agent.handle_voice_command("local", "?")
    assert r_unclear["tool"] == "voice.clarify"
    assert r_unclear["verified"] is False

    r_stop = agent.handle_voice_command("local", "Stop listening.")
    assert r_stop["ui_action"] == "stop_listening"
    assert r_stop["verified"] is True

    r_close = agent.handle_voice_command("local", "Close Notepad.")
    assert r_close["tool"] == "desktop.app.close"
    assert len(r_close["proposals"]) == 1
    assert r_close["proposals"][0]["status"] == "pending"

    wd._last_search_captcha = True
    r_cap = agent.handle_voice_command("local", "Open the most relevant result.")
    assert r_cap["verified"] is False
    assert "captcha" in r_cap["reply"].lower()


def test_voice_api_endpoints_hardware_controls_and_acceptance_persistence(tmp_path: Path) -> None:
    frontend = tmp_path / "frontend"
    (frontend / "assets").mkdir(parents=True)
    (frontend / "index.html").write_text("<html>MARDA</html>", encoding="utf-8")
    settings = Settings(project_root=Path.cwd(), data_dir=tmp_path / "data")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(settings, bootstrap_token="voice-api-test-bootstrap-token-1234567", database=Database(settings))

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        login = client.post(
            "/api/v1/session",
            json={"bootstrap_token": "voice-api-test-bootstrap-token-1234567"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert login.status_code == 200

        st = client.get("/api/v1/personal/voice/status")
        assert st.status_code == 200
        assert "is_speaking" in st.json()

        sel = client.post(
            "/api/v1/personal/voice/devices/select",
            json={"mic_name": "Microphone Array (Realtek(R) Audio)", "speaker_name": "Speakers (Realtek(R) Audio)"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert sel.status_code == 200
        assert sel.json()["selected_speaker"] == "Speakers (Realtek(R) Audio)"

        stop_spk = client.post("/api/v1/personal/voice/stop-speaking", headers={"Origin": "http://127.0.0.1:8000"})
        assert stop_spk.status_code == 200 and stop_spk.json()["stopped"] is True

        stop_rec = client.post("/api/v1/personal/voice/stop-recording", headers={"Origin": "http://127.0.0.1:8000"})
        assert stop_rec.status_code == 200 and stop_rec.json()["stopped"] is True

        # WAV upload transcribe & execute
        b64_wav = base64.b64encode(_pcm_wav_bytes(amplitude=1500, frames=1600)).decode("ascii")
        tr = client.post(
            "/api/v1/personal/voice/transcribe",
            json={"audio_base64": "data:audio/wav;base64," + b64_wav, "execute_command": False},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert tr.status_code == 200
        assert tr.json()["recorded"]["ok"] is True

        # Voice command logging & history
        cmd = client.post(
            "/api/v1/personal/voice/command",
            json={"transcript": "What applications are currently running?", "speak_reply": False, "input_mode": "guided_voice"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert cmd.status_code == 200
        hist = client.get("/api/v1/personal/voice/history")
        assert hist.status_code == 200
        assert any(h["transcript"] == "What applications are currently running?" for h in hist.json())

        # Synthesize WAV TTS audio + serve over HTTP + log playback telemetry
        synth = client.post(
            "/api/v1/personal/voice/synthesize",
            json={"text": "Yes, I can hear you. I am ready."},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert synth.status_code == 200
        sjson = synth.json()
        assert sjson["ok"] is True and sjson["rms_level"] >= 120.0
        wav_resp = client.get(sjson["url"])
        assert wav_resp.status_code == 200
        assert wav_resp.content[:4] == b"RIFF"

        pb = client.post(
            "/api/v1/personal/voice/playback-event",
            json={"log_id": cmd.json()["log_id"], "playback_status": "ended", "playback_engine": "browser_audio_wav", "speaker_device": "Speakers"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert pb.status_code == 200 and pb.json()["ok"] is True

        # Guided acceptance checklist retrieval and recording
        chk = client.get("/api/v1/personal/voice/acceptance")
        assert chk.status_code == 200
        assert len(chk.json()) == len(VOICE_ACCEPTANCE_STEPS)

        rec = client.post(
            "/api/v1/personal/voice/acceptance/record",
            json={"step_key": "test_1_can_you_hear_me", "status": "passed", "transcript": "Hello MARDA, can you hear me?", "tool": "voice.greeting", "verified": True},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert rec.status_code == 200
        assert rec.json()["status"] == "passed"


def test_sapi5_tts_speak_and_interrupt(tmp_path: Path) -> None:
    """Tests SAPI5 TTS worker queueing, speaker selection, and mid-speech interruption cleanly."""
    if int(ctypes.windll.winmm.waveOutGetNumDevs()) <= 0:
        pytest.skip("No Windows audio output device available.")
    settings = _settings(tmp_path)
    db = Database(settings)
    db.initialize()
    wd = WindowsDesktopService(settings, PermissionBroker(db))
    vm = VoiceMediaService(settings, wd)

    dev = vm.device_status(refresh=True)
    assert dev["offline_tts"]["available"] is True
    assert len(dev["speakers"]) >= 1

    # Start async long utterance and immediately interrupt it cleanly
    async_res = vm.speak(
        "This is a deliberately longer voice response test sentence to verify immediate interruption stops speech playback promptly.",
        wait=False,
    )
    assert async_res["spoken"] is True
    stop_res = vm.stop_speaking()
    assert stop_res["stopped"] is True
    assert stop_res["is_speaking"] is False

