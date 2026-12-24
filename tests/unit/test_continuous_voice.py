from __future__ import annotations

import base64
import io
import json
import struct
import wave
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from backend.application.chat import LOCAL_OWNER_ID
from backend.application.events import EventBroker
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.providers.gemini import GeminiProvider
from backend.services.personal.agent import PersonalAgentService
from backend.services.personal.gemini_agent import GEMINI_AGENT_TOOL_DECLARATIONS
from backend.services.personal.voice_media import VoiceMediaService
from backend.services.personal.windows_desktop import WindowsDesktopService


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path / "app-data",
    )


def _pcm_wav_bytes(*, amplitude: int, frames: int = 4000, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        # Alternating sign square/tone so RMS equals amplitude and peak equals amplitude
        samples = [amplitude if (i % 16) < 8 else -amplitude for i in range(frames)]
        wf.writeframes(struct.pack("<" + "h" * frames, *samples))
    return buf.getvalue()


def test_server_silence_gate_and_ephemeral_cleanup(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        bootstrap_token="continuous-voice-test-bootstrap-token-001",
        database=Database(settings),
    )
    vm: VoiceMediaService = app.state.voice_media

    # Silence gate must skip external STT and leave zero files in voice-samples dir
    called_stt = False

    def fail_if_called(_path: Any) -> dict[str, Any]:
        nonlocal called_stt
        called_stt = True
        return {"ok": True, "transcript": "should not happen"}

    monkeypatch.setattr(vm, "transcribe_wav_offline", fail_if_called)

    quiet_wav = _pcm_wav_bytes(amplitude=15, frames=4000)
    res_quiet = vm.save_and_transcribe_wav_bytes(quiet_wav, ephemeral=True)
    assert called_stt is False
    assert res_quiet["transcription"]["skipped_silence"] is True
    assert res_quiet["transcription"]["transcript"] == ""
    assert res_quiet["recorded"]["path"] == ""
    assert list(vm.voice_samples_dir().glob("marda-ephem-*.wav")) == []

    # Speech-level WAV in ephemeral mode invokes STT then unlinks temporary WAV immediately
    seen_exists_during_stt = False

    def ok_stt(wav_path: Any) -> dict[str, Any]:
        nonlocal seen_exists_during_stt
        seen_exists_during_stt = Path(wav_path).is_file()
        return {"ok": True, "transcript": "Open Chrome", "confidence": 0.92, "engine": "mock_stt"}

    monkeypatch.setattr(vm, "transcribe_wav_offline", ok_stt)
    loud_wav = _pcm_wav_bytes(amplitude=2500, frames=8000)
    res_loud = vm.save_and_transcribe_wav_bytes(loud_wav, ephemeral=True)
    assert seen_exists_during_stt is True
    assert res_loud["transcription"]["transcript"] == "Open Chrome"
    assert res_loud["recorded"]["ephemeral"] is True
    assert res_loud["recorded"]["path"] == ""
    assert list(vm.voice_samples_dir().glob("marda-ephem-*.wav")) == []


def test_continuous_transcribe_endpoint_ephemeral_and_termination_phrases(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        bootstrap_token="continuous-voice-test-bootstrap-token-002",
        database=Database(settings),
    )
    monkeypatch.setattr(app.state.voice_media, "transcribe_wav_offline", lambda _p: {"ok": True, "transcript": "", "confidence": 0.0, "engine": "mock"})

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        boot = client.post(
            "/api/v1/session",
            json={"bootstrap_token": "continuous-voice-test-bootstrap-token-002"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert boot.status_code == 200

        quiet_b64 = base64.b64encode(_pcm_wav_bytes(amplitude=10, frames=3200)).decode("ascii")
        tr = client.post(
            "/api/v1/personal/voice/transcribe",
            json={"audio_base64": quiet_b64, "execute_command": False, "ephemeral": True},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert tr.status_code == 200
        assert tr.json()["transcription"]["skipped_silence"] is True
        assert tr.json()["recorded"]["ephemeral"] is True

        for phrase in ("MARDA, stop listening", "End conversation", "Stop voice conversation"):
            res = client.post(
                "/api/v1/personal/voice/command",
                json={"transcript": phrase, "generate_audio": False},
                headers={"Origin": "http://127.0.0.1:8000"},
            )
            assert res.status_code == 200
            body = res.json()
            assert body["ui_action"] == "stop_listening"
            assert body["verified"] is True


def test_interrupted_context_and_realtime_voice_state_events(tmp_path: Path) -> None:
    captured_contents: list[list[dict[str, Any]]] = []
    step = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal step
        step += 1
        body = json.loads(request.content)
        captured_contents.append(body.get("contents") or [])
        if step == 1:
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "id": "call_1",
                                            "name": "list_tasks",
                                            "args": {"limit": 5},
                                        },
                                        "thoughtSignature": "sig-int-1",
                                    }
                                ],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 14},
                },
            )
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": "Main conclusion: you have zero pending tasks."}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 80, "candidatesTokenCount": 12},
            },
        )

    assert len(GEMINI_AGENT_TOOL_DECLARATIONS) == 88

    settings = _make_settings(tmp_path)
    provider = GeminiProvider("secret-key", sync_transport=httpx.MockTransport(handler))
    app = create_app(
        settings,
        bootstrap_token="continuous-voice-test-bootstrap-token-003",
        database=Database(settings),
        provider=provider,
    )

    events_seen: list[tuple[str, dict[str, Any]]] = []
    # Spy on EventBroker.publish inside existing app.state.gemini_agent
    orig_publish = app.state.gemini_agent._events_broker.publish

    def spy_publish(owner_id: str, task_id: str | None, event_type: str, data: dict[str, Any]) -> None:
        events_seen.append((event_type, data))
        orig_publish(owner_id, task_id, event_type, data)

    app.state.gemini_agent._events_broker.publish = spy_publish

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        client.post(
            "/api/v1/session",
            json={"bootstrap_token": "continuous-voice-test-bootstrap-token-003"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        res = client.post(
            "/api/v1/personal/voice/command",
            json={
                "transcript": "Stop. Give me only the main conclusion.",
                "conversation_id": "conv-int-1",
                "generate_audio": False,
                "interrupted_reply": "I found three relevant research papers. The first paper discusses...",
            },
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert res.status_code == 200
        assert "Main conclusion" in res.json()["reply"]

    # Confirm interrupted_reply reached Gemini prompt contents cleanly
    first_prompt = json.dumps(captured_contents[0])
    assert "Interruption context:" in first_prompt
    assert "I found three relevant research papers" in first_prompt

    # Confirm real-time voice.state events fired for THINKING & EXECUTING_TOOL
    voice_events = [d for ev, d in events_seen if ev == "voice.state"]
    states = [d["state"] for d in voice_events]
    assert "THINKING" in states
    assert "EXECUTING_TOOL" in states
    assert any(d.get("tool") == "list_tasks" for d in voice_events)
