from __future__ import annotations

import base64
import io
import json
import struct
import threading
import types
import wave
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from backend.application.chat import LOCAL_OWNER_ID
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.providers.gemini import GeminiProvider
from backend.services.personal.desktop_bridge import DesktopBridgeClient, DesktopBridgeServer
from backend.services.personal.voice_media import VoiceMediaService, evaluate_transcript_quality
from backend.services.personal.windows_bluetooth import WindowsBluetoothController


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path / "app-data",
    )


def _sample_jpeg_b64() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color=(40, 140, 210)).save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _pcm_wav_bytes(*, amplitude: int, frames: int = 12000, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        samples = [amplitude if (i % 16) < 8 else -amplitude for i in range(frames)]
        wf.writeframes(struct.pack("<" + "h" * frames, *samples))
    return buf.getvalue()


def test_stt_quality_gate_confidence_fragments_and_ephemeral_cleanup(tmp_path: Path, monkeypatch) -> None:
    clear_metrics = {
        "valid": True,
        "duration_seconds": 1.1,
        "rms_level": 1800.0,
        "peak_level": 6000,
        "voiced_ratio": 0.72,
    }
    quiet_metrics = {
        "valid": True,
        "duration_seconds": 0.8,
        "rms_level": 40.0,
        "peak_level": 200,
        "voiced_ratio": 0.01,
    }

    # Explicit zero/low confidence must be rejected
    r_zero = evaluate_transcript_quality("When it bought it at home", confidence=0.0, confidence_reported=True, metrics=clear_metrics)
    assert r_zero["accepted"] is False
    assert r_zero["rejection_reason"] == "zero_confidence"
    assert r_zero["needs_clarification"] is True

    r_low = evaluate_transcript_quality("Open Chrome", confidence=0.25, confidence_reported=True, metrics=clear_metrics)
    assert r_low["accepted"] is False
    assert r_low["rejection_reason"] == "low_confidence"

    # Omitted confidence (confidence=None, confidence_reported=False) MUST be accepted for real commands
    r_omitted = evaluate_transcript_quality("Open Chrome and search for gait analysis", confidence=None, confidence_reported=False, metrics=clear_metrics)
    assert r_omitted["accepted"] is True
    assert r_omitted["clean_transcript"] == "Open Chrome and search for gait analysis"

    # Junk fragments observed in live logs must be rejected even if engine omitted confidence
    for junk in ("The", "Grill", "The low", "All of his leg and"):
        res = evaluate_transcript_quality(junk, confidence=None, confidence_reported=False, metrics=clear_metrics)
        assert res["accepted"] is False, f"Expected junk fragment {junk!r} to be rejected"

    # Explicit safe single-word commands remain accepted
    for cmd in ("Hello", "Stop", "Cancel", "Yes"):
        res = evaluate_transcript_quality(cmd, confidence=None, confidence_reported=False, metrics=clear_metrics)
        assert res["accepted"] is True, f"Expected safe single word {cmd!r} to be accepted"

    # Ambient silence suppresses clarification TTS
    r_amb = evaluate_transcript_quality("The", confidence=0.0, confidence_reported=True, metrics=quiet_metrics)
    assert r_amb["accepted"] is False
    assert r_amb["rejection_reason"] == "ambient_silence"
    assert r_amb["needs_clarification"] is False

    # Ephemeral default cleans up temporary WAV files on both success and failure
    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        bootstrap_token="stt-repair-test-bootstrap-token-001",
        database=Database(settings),
    )
    vm: VoiceMediaService = app.state.voice_media

    def boom(_wav: Any) -> dict[str, Any]:
        raise RuntimeError("simulated stt error")

    monkeypatch.setattr(vm, "transcribe_wav_offline", boom)
    loud_wav = _pcm_wav_bytes(amplitude=2500, frames=12000)
    try:
        vm.save_and_transcribe_wav_bytes(loud_wav, ephemeral=True)
    except RuntimeError:
        pass
    assert list(vm.voice_samples_dir().glob("marda-ephem-*.wav")) == []

    # Verify HTTP POST /voice/transcribe defaults to ephemeral=True when omitted
    monkeypatch.setattr(
        vm,
        "transcribe_wav_offline",
        lambda _wav: {
            "ok": True,
            "accepted": False,
            "transcript": "",
            "raw_transcript": "The",
            "confidence": 0.0,
            "confidence_reported": True,
            "engine": "windows_system_speech",
            "rejection_reason": "zero_confidence",
            "needs_clarification": True,
            "skipped_silence": False,
            "error": "",
        },
    )
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        headers = {"Origin": "http://127.0.0.1:8000"}
        assert client.post("/api/v1/session", json={"bootstrap_token": "stt-repair-test-bootstrap-token-001"}, headers=headers).status_code == 200
        resp = client.post(
            "/api/v1/personal/voice/transcribe",
            headers=headers,
            json={"audio_base64": base64.b64encode(loud_wav).decode("ascii"), "execute_command": False},
        )
        assert resp.status_code == 200
        assert resp.json()["recorded"]["ephemeral"] is True
        assert list(vm.voice_samples_dir().glob("upload-*.wav")) == []


def test_correlated_browser_camera_rpc_open_vision_snapshot_close(tmp_path: Path) -> None:
    def vision_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": "I see a person raising 2 fingers."}]}}],
                "usageMetadata": {"promptTokenCount": 80, "candidatesTokenCount": 9},
            },
        )

    settings = _make_settings(tmp_path)
    headers = {"Origin": "http://127.0.0.1:8000"}
    app = create_app(
        settings,
        bootstrap_token="camera-rpc-test-bootstrap-token-001",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(vision_handler)),
    )
    jpeg_b64 = _sample_jpeg_b64()

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/api/v1/session", json={"bootstrap_token": "camera-rpc-test-bootstrap-token-001"}, headers=headers).status_code == 200
        ga = app.state.gemini_agent
        broker = app.state.event_broker

        # 1. Without active browser WS subscriber, camera tools report UNAVAILABLE honestly
        env_unavail = ga._execute_tool(LOCAL_OWNER_ID, "control_camera", {"action": "open"})  # noqa: SLF001
        assert env_unavail["status"] == "UNAVAILABLE"
        assert env_unavail["verified"] is False
        assert "ui_action" not in (env_unavail.get("data") or {})

        # 2. Simulate active browser WS subscriber answering camera.command events via /media/camera/rpc-result
        sub_q = broker.subscribe(LOCAL_OWNER_ID)
        stop_flag = threading.Event()

        def browser_rpc_Responder() -> None:
            while not stop_flag.is_set():
                try:
                    ev = sub_q.get_nowait()
                except Exception:
                    stop_flag.wait(0.02)
                    continue
                if ev.get("type") != "camera.command":
                    continue
                d = ev["data"]
                act = d["action"]
                req_id = d["request_id"]
                if act == "open":
                    client.post(
                        "/api/v1/personal/media/camera/rpc-result",
                        headers=headers,
                        json={
                            "request_id": req_id,
                            "action": "open",
                            "ok": True,
                            "verified": True,
                            "camera_active": True,
                            "device_label": "HD Webcam",
                            "video_width": 640,
                            "video_height": 480,
                            "active_tracks": 1,
                            "message": "Camera preview active (640x480).",
                        },
                    )
                elif act == "frame":
                    client.post(
                        "/api/v1/personal/media/camera/rpc-result",
                        headers=headers,
                        json={
                            "request_id": req_id,
                            "action": "frame",
                            "ok": True,
                            "verified": True,
                            "camera_active": True,
                            "device_label": "HD Webcam",
                            "video_width": 640,
                            "video_height": 480,
                            "active_tracks": 1,
                            "image_base64": jpeg_b64,
                            "mime_type": "image/jpeg",
                        },
                    )
                elif act == "snapshot":
                    client.post(
                        "/api/v1/personal/media/camera/rpc-result",
                        headers=headers,
                        json={
                            "request_id": req_id,
                            "action": "snapshot",
                            "ok": True,
                            "verified": True,
                            "camera_active": True,
                            "device_label": "HD Webcam",
                            "video_width": 640,
                            "video_height": 480,
                            "active_tracks": 1,
                            "image_base64": jpeg_b64,
                            "mime_type": "image/jpeg",
                            "save_permanently": False,
                        },
                    )
                elif act == "close":
                    client.post(
                        "/api/v1/personal/media/camera/rpc-result",
                        headers=headers,
                        json={
                            "request_id": req_id,
                            "action": "close",
                            "ok": True,
                            "verified": True,
                            "camera_active": False,
                            "active_tracks": 0,
                            "message": "Camera closed and tracks released.",
                        },
                    )

        worker = threading.Thread(target=browser_rpc_Responder, daemon=True)
        worker.start()
        try:
            open_env = ga._execute_tool(LOCAL_OWNER_ID, "control_camera", {"action": "open"})  # noqa: SLF001
            assert open_env["status"] == "SUCCESS_VERIFIED"
            assert open_env["verified"] is True
            assert open_env["evidence"]["video_width"] == 640
            assert "ui_action" not in (open_env.get("data") or {})

            vision_env = ga._execute_tool(LOCAL_OWNER_ID, "inspect_camera_view", {"question": "How many fingers?"})  # noqa: SLF001
            assert vision_env["status"] == "SUCCESS_VERIFIED"
            assert vision_env["verified"] is True
            assert "2 fingers" in vision_env["message"]
            assert vision_env["evidence"]["saved_to_disk"] is False
            assert list((settings.data_dir / "snapshots").glob("*")) == []

            snap_env = ga._execute_tool(LOCAL_OWNER_ID, "control_camera", {"action": "snapshot"})  # noqa: SLF001
            assert snap_env["status"] == "SUCCESS_VERIFIED"
            assert snap_env["verified"] is True
            assert snap_env["evidence"]["url"].startswith("/api/v1/personal/media/")
            assert snap_env["evidence"]["category"] == "temporary_capture"

            close_env = ga._execute_tool(LOCAL_OWNER_ID, "control_camera", {"action": "close"})  # noqa: SLF001
            assert close_env["status"] == "SUCCESS_VERIFIED"
            assert close_env["verified"] is True
            assert close_env["evidence"]["active_tracks"] == 0
        finally:
            stop_flag.set()
            worker.join(timeout=2.0)
            broker.unsubscribe(LOCAL_OWNER_ID, sub_q)


def test_desktop_bridge_disconnect_resilience_and_idempotency(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    dispatch_count = 0

    class FakeDesktop:
        def bluetooth_connect(self, device: str) -> dict[str, Any]:
            nonlocal dispatch_count
            dispatch_count += 1
            return {"ok": True, "verified": True, "device": {"name": device}}

        def list_running_applications(self) -> list[dict[str, Any]]:
            return []

    server = DesktopBridgeServer(
        settings,
        port=0,
        token="bridge-repair-secret",
        desktop_executor=FakeDesktop(),
    )
    server.start_background()
    try:
        client = DesktopBridgeClient(settings.data_dir)
        state = json.loads((settings.data_dir / "desktop_bridge.json").read_text(encoding="utf-8"))
        port = state["port"]

        # Direct retry with identical X-MARDA-Request-Id executes _dispatch exactly once
        req_headers = {"X-MARDA-Bridge-Token": "bridge-repair-secret", "X-MARDA-Request-Id": "idemp-123"}
        r1 = httpx.post(f"http://127.0.0.1:{port}/execute", headers=req_headers, json={"action": "bluetooth_connect", "params": {"device": "X15"}})
        r2 = httpx.post(f"http://127.0.0.1:{port}/execute", headers=req_headers, json={"action": "bluetooth_connect", "params": {"device": "X15"}})
        assert r1.status_code == 200 and r2.status_code == 200
        assert dispatch_count == 1
        assert r1.json() == r2.json()

        # Simulated WinError 10053 during _send_json must be swallowed cleanly without second response
        handler_cls = server._httpd.RequestHandlerClass  # noqa: SLF001

        class DummyHandler(handler_cls):
            def __init__(self) -> None:
                self._response_started = False
                self.headers_sent = 0
                self.wfile = types.SimpleNamespace(
                    write=self._boom_write,
                    flush=lambda: None,
                )

            def _boom_write(self, _raw: bytes) -> None:
                raise ConnectionAbortedError(10053, "Software caused connection abort")

            def send_response(self, _code: int, _msg: str | None = None) -> None:
                self.headers_sent += 1

            def send_header(self, _k: str, _v: str) -> None:
                pass

            def end_headers(self) -> None:
                pass

        dh = DummyHandler()
        assert dh._send_json(200, {"ok": True}) is False  # noqa: SLF001
        assert dh._send_json(500, {"error": "should never send twice"}) is False  # noqa: SLF001
        assert dh.headers_sent == 1

        # Action-aware timeout selection
        assert "bluetooth_connect" in client._LONG_ACTIONS  # noqa: SLF001
        assert "open_application" in client._LONG_ACTIONS  # noqa: SLF001
    finally:
        server.stop()


def test_bluetooth_connect_radio_off_and_unreachable_device(monkeypatch) -> None:
    monkeypatch.setattr("backend.services.personal.windows_bluetooth.os.name", "nt")
    monkeypatch.setattr("backend.services.personal.windows_bluetooth.time.sleep", lambda _s: None)
    monkeypatch.setattr("backend.services.personal.windows_bluetooth._win32_list_classic_devices", lambda: [
        {
            "name": "X15",
            "address": "11:22:33:44:55:66",
            "address_int": int("80F6D9EB272A", 16),
            "connected": False,
            "remembered": True,
            "paired": True,
            "can_pair": False,
            "protocol": "classic",
            "id": "",
        }
    ])
    monkeypatch.setattr("backend.services.personal.windows_bluetooth._win32_set_classic_services", lambda _a, enable=True: {"attempted": 5, "succeeded": 0})

    # 1. Radio off -> immediate non-exception failure
    monkeypatch.setattr(
        "backend.services.personal.windows_bluetooth._run_powershell_json",
        lambda script, timeout=20.0: {"available": True, "state": "off", "state_code": 2, "radio_name": "Bluetooth"},
    )
    ctrl = WindowsBluetoothController()
    off_res = ctrl.connect_device("X15")
    assert off_res["ok"] is False and off_res["verified"] is False
    assert "Bluetooth radio" in off_res["error"]

    # 2. Radio on, device unreachable -> fast Win32 poll without spawning PowerShell in while loop
    ps_calls: list[str] = []

    def fake_ps(script: str, timeout: float = 20.0) -> Any:
        ps_calls.append(script[:60])
        if "GetRadiosAsync" in script:
            return {"available": True, "state": "on", "state_code": 1, "radio_name": "Bluetooth"}
        if "GetDeviceSelectorFromPairingState" in script:
            return [{"name": "X15", "id": "Bluetooth#X15-11:22:33:44:55:66", "protocol": "classic", "connected": False, "paired": True, "can_pair": False}]
        return {"status": "Disconnected"}

    monkeypatch.setattr("backend.services.personal.windows_bluetooth._run_powershell_json", fake_ps)
    ps_calls.clear()
    unreach = ctrl.connect_device("X15")
    assert unreach["ok"] is False and unreach["verified"] is False
    assert "Disconnected" in unreach["error"]
    # Expect only: GetRadiosAsync (1) + find_device WinRT list (1) + single WinRT Uncached probe (1) = <=3 PS calls
    assert len(ps_calls) <= 3


def test_voice_speak_stops_active_playback_first(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        bootstrap_token="voice-interrupt-test-token-0001",
        database=Database(settings),
    )
    vm: VoiceMediaService = app.state.voice_media
    stop_calls = 0

    def fake_stop() -> dict[str, Any]:
        nonlocal stop_calls
        stop_calls += 1
        vm._is_speaking = False
        return {"stopped": True, "was_speaking": True, "is_speaking": False}

    monkeypatch.setattr("backend.services.personal.voice_media.os.name", "nt")
    monkeypatch.setattr("backend.services.personal.voice_media.ctypes.windll", types.SimpleNamespace(winmm=types.SimpleNamespace(waveOutGetNumDevs=lambda: 1)), raising=False)
    monkeypatch.setattr(vm, "stop_speaking", fake_stop)
    monkeypatch.setattr(vm, "_ensure_tts_worker", lambda: None)
    vm._is_speaking = True
    res = vm.speak("Second response", wait=False)
    assert stop_calls == 1
    assert res["spoken"] is True


def test_assist_write_json_mode_retry_coercion_and_validation(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    mode = {"case": "list_coercion"}

    def gemini_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls.append(body)
        if mode["case"] == "list_coercion":
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "fields": {
                                                    "name": "Gait Analysis Thesis",
                                                    "description": "Compare IMU sensor placements.",
                                                    "goals": ["Collect walking data", "Validate step detection"],
                                                    "priority": "high",
                                                    "stage": "planning",
                                                },
                                                "summary": "Drafted project with 2 measurable goals.",
                                            }
                                        )
                                    }
                                ],
                            }
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 35},
                },
            )
        # Always non-JSON to verify 502 mapping after retry
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": "Sorry, here is plain text."}]}}],
                "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 8},
            },
        )

    settings = _make_settings(tmp_path)
    headers = {"Origin": "http://127.0.0.1:8000"}
    app = create_app(
        settings,
        bootstrap_token="assist-write-repair-bootstrap-token-0001",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(gemini_handler)),
    )

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/api/v1/session", json={"bootstrap_token": "assist-write-repair-bootstrap-token-0001"}, headers=headers).status_code == 200

        # 1. Valid request succeeds, sets responseMimeType=application/json, and normalizes list -> semicolon string
        r_ok = client.post(
            "/api/v1/personal/ai/assist-write",
            headers=headers,
            json={
                "section": "projects",
                "target_form": "pi-project-form",
                "instruction": "Draft thesis gait project",
                "current_fields": {"name": "Gait"},
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["fields"]["goals"] == "Collect walking data; Validate step detection"
        assert calls[-1]["generationConfig"]["responseMimeType"] == "application/json"

        # 2. Unknown target_form still returns 422
        r_bad_form = client.post(
            "/api/v1/personal/ai/assist-write",
            headers=headers,
            json={"section": "projects", "target_form": "nonexistent-form"},
        )
        assert r_bad_form.status_code == 422

        # 3. Malformed upstream JSON retries once and returns 502 (not 422)
        mode["case"] = "bad_json"
        calls.clear()
        r_502 = client.post(
            "/api/v1/personal/ai/assist-write",
            headers=headers,
            json={"section": "projects", "target_form": "pi-project-form", "instruction": "Try again"},
        )
        assert r_502.status_code == 502
        assert len(calls) == 2
