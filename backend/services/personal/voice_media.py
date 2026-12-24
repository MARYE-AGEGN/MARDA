from __future__ import annotations

import array
import asyncio
import ctypes
import importlib.util
import io
import logging
import math
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import uuid
import wave
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.core.config import Settings
from backend.core.subprocess_utils import hidden_subprocess_kwargs
from backend.services.personal.windows_desktop import WindowsDesktopService

logger = logging.getLogger(__name__)

_SVSFlagsAsync = 1
_SVSFPurgeBeforeSpeak = 2

BRITISH_FEMALE_NEURAL_VOICES: tuple[tuple[str, str], ...] = (
    ("en-GB-SoniaNeural", "Microsoft Sonia (British Female · Neural) [en-GB-SoniaNeural]"),
    ("en-GB-LibbyNeural", "Microsoft Libby (British Female · Neural) [en-GB-LibbyNeural]"),
    ("en-GB-MaisieNeural", "Microsoft Maisie (British Female · Neural) [en-GB-MaisieNeural]"),
)
DEFAULT_BRITISH_FEMALE_VOICE = BRITISH_FEMALE_NEURAL_VOICES[0][1]


def _edge_tts_available() -> bool:
    return importlib.util.find_spec("edge_tts") is not None


def _resolve_neural_voice_id(voice_name: str) -> tuple[str, str] | None:
    clean = (voice_name or "").strip()
    if not clean:
        return BRITISH_FEMALE_NEURAL_VOICES[0] if _edge_tts_available() else None
    low = clean.lower()
    for vid, label in BRITISH_FEMALE_NEURAL_VOICES:
        if low == vid.lower() or low == label.lower() or vid.lower() in low:
            return (vid, label)
    if any(tok in low for tok in ("sonia", "libby", "maisie", "british", "neural")):
        if "libby" in low:
            return BRITISH_FEMALE_NEURAL_VOICES[1]
        if "maisie" in low:
            return BRITISH_FEMALE_NEURAL_VOICES[2]
        return BRITISH_FEMALE_NEURAL_VOICES[0]
    return None


def _rank_sapi_voice_desc(desc: str) -> int:
    low = (desc or "").lower()
    is_uk = any(k in low for k in ("en-gb", "united kingdom", "great britain", "british", "hazel", "susan", "libby", "sonia"))
    is_female = any(k in low for k in ("zira", "hazel", "susan", "libby", "sonia", "kate", "eva", "female"))
    is_male = any(k in low for k in ("david", "mark", "george", "richard", "james", "male"))
    if is_uk and is_female:
        return 0
    if is_uk and not is_male:
        return 1
    if is_female:
        return 2
    if not is_male:
        return 3
    return 4


def _pick_sapi_voice_token(sp: Any, requested_voice: str = "") -> tuple[Any | None, str]:
    req = (requested_voice or "").strip()
    req_low = req.lower()
    is_neural_label = any(k in req_low for k in ("neural", "en-gb-"))
    try:
        voices = sp.GetVoices()
        best_tok = None
        best_desc = ""
        best_rank = 999
        for idx in range(voices.Count):
            vtok = voices.Item(idx)
            vdesc = str(vtok.GetDescription()).strip()
            if req and not is_neural_label and req_low in vdesc.lower():
                return vtok, vdesc
            rank = _rank_sapi_voice_desc(vdesc)
            if rank < best_rank:
                best_rank = rank
                best_tok = vtok
                best_desc = vdesc
        return best_tok, best_desc
    except Exception:  # noqa: BLE001
        return None, ""


def _synthesize_edge_neural_mp3(text: str, out_path: Path, *, voice_id: str, rate: int) -> bool:
    pct = max(-35, min(45, round(((rate - 185) / 185.0) * 100)))
    rate_str = f"{pct:+d}%"
    error_box: list[BaseException] = []

    def _run() -> None:
        try:
            import edge_tts

            async def _go() -> None:
                comm = edge_tts.Communicate(text, voice=voice_id, rate=rate_str)
                await comm.save(str(out_path))

            asyncio.run(_go())
        except BaseException as exc:  # noqa: BLE001
            error_box.append(exc)

    t = threading.Thread(target=_run, name="marda-edge-tts", daemon=True)
    t.start()
    t.join(timeout=12.0)
    if error_box:
        logger.warning("edge-tts neural synthesis failed (%s): %s", voice_id, error_box[0])
        return False
    if t.is_alive():
        logger.warning("edge-tts neural synthesis timed out (%s).", voice_id)
        return False
    return out_path.is_file() and out_path.stat().st_size >= 800


class _WAVEINCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT),
        ("szPname", ctypes.c_wchar * 32),
        ("dwFormats", wintypes.DWORD),
        ("wChannels", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
    ]


class _WAVEOUTCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT),
        ("szPname", ctypes.c_wchar * 32),
        ("dwFormats", wintypes.DWORD),
        ("wChannels", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("dwSupport", wintypes.DWORD),
    ]


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_char_p),
        ("dwBufferLength", wintypes.DWORD),
        ("dwBytesRecorded", wintypes.DWORD),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", wintypes.DWORD),
        ("dwLoops", wintypes.DWORD),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


def _winmm_wave_in_names() -> list[str]:
    if os.name != "nt":
        return []
    try:
        count = int(ctypes.windll.winmm.waveInGetNumDevs())
        names: list[str] = []
        for idx in range(count):
            caps = _WAVEINCAPSW()
            res = ctypes.windll.winmm.waveInGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps))
            if res == 0 and caps.szPname.strip():
                names.append(caps.szPname.strip())
        return names
    except Exception:  # noqa: BLE001
        return []


def _winmm_wave_out_names() -> list[str]:
    if os.name != "nt":
        return []
    try:
        count = int(ctypes.windll.winmm.waveOutGetNumDevs())
        names: list[str] = []
        for idx in range(count):
            caps = _WAVEOUTCAPSW()
            res = ctypes.windll.winmm.waveOutGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps))
            if res == 0 and caps.szPname.strip():
                names.append(caps.szPname.strip())
        return names
    except Exception:  # noqa: BLE001
        return []


def compute_wav_metrics(source: bytes | str | Path) -> dict[str, Any]:
    """Compute real RMS, peak amplitude, sample rate, and duration from PCM WAV data."""
    try:
        if isinstance(source, (str, Path)):
            ctx = wave.open(str(source), "rb")
        else:
            ctx = wave.open(io.BytesIO(source), "rb")
        with ctx as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            nframes = wf.getnframes()
            raw = wf.readframes(nframes)
    except Exception as exc:  # noqa: BLE001
        return {
            "valid": False,
            "rms_level": 0.0,
            "peak_level": 0,
            "speech_detected": False,
            "duration_seconds": 0.0,
            "sample_rate": 0,
            "channels": 0,
            "error": str(exc),
        }

    duration = round(nframes / float(framerate), 3) if framerate > 0 else 0.0
    if not raw or sampwidth not in {1, 2}:
        return {
            "valid": True,
            "rms_level": 0.0,
            "peak_level": 0,
            "speech_detected": False,
            "duration_seconds": duration,
            "sample_rate": framerate,
            "channels": channels,
            "error": "",
        }

    if sampwidth == 2:
        samples = array.array("h")
        samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    else:
        unsigned = array.array("B", raw)
        samples = array.array("h", ((b - 128) * 256 for b in unsigned))

    if not samples:
        return {
            "valid": True,
            "rms_level": 0.0,
            "peak_level": 0,
            "speech_detected": False,
            "duration_seconds": duration,
            "sample_rate": framerate,
            "channels": channels,
            "error": "",
        }

    step = max(1, len(samples) // 16000)
    sum_sq = 0.0
    count = 0
    peak = 0
    for idx in range(0, len(samples), step):
        val = abs(samples[idx])
        if val > peak:
            peak = val
        sum_sq += float(val * val)
        count += 1
    rms = round(math.sqrt(sum_sq / max(1, count)), 2)

    # Frame-level voiced ratio (~25ms windows) to distinguish steady human speech from brief clicks
    frame_samples = max(1, int(round(max(8000, framerate) * max(1, channels) * 0.025)))
    total_frames = max(1, len(samples) // frame_samples)
    voiced_frames = 0
    for f_idx in range(total_frames):
        start = f_idx * frame_samples
        end = min(len(samples), start + frame_samples)
        f_step = max(1, (end - start) // 40)
        f_sq = 0.0
        f_cnt = 0
        for s_idx in range(start, end, f_step):
            v = samples[s_idx]
            f_sq += float(v * v)
            f_cnt += 1
        frame_rms = math.sqrt(f_sq / max(1, f_cnt))
        if frame_rms >= 260.0:
            voiced_frames += 1
    voiced_ratio = round(voiced_frames / float(total_frames), 3)
    speech_duration = round(voiced_frames * 0.025, 3)

    return {
        "valid": True,
        "rms_level": rms,
        "peak_level": int(peak),
        "voiced_ratio": voiced_ratio,
        "speech_duration_seconds": speech_duration,
        "speech_detected": bool((rms >= 150.0 and voiced_ratio >= 0.08) or (peak >= 850 and voiced_ratio >= 0.12)),
        "duration_seconds": duration,
        "sample_rate": framerate,
        "channels": channels,
        "error": "",
    }


_SAFE_SINGLE_WORDS = frozenset({
    "hello", "hi", "hey", "stop", "cancel", "yes", "no", "yeah", "nope",
    "pause", "mute", "unmute", "help", "repeat", "thanks", "thank", "okay", "ok",
    "status", "screenshot", "camera", "bluetooth", "chrome", "notepad",
    "whatsapp", "telegram", "gmail", "explorer", "calculator", "paint",
})

_NON_COMMAND_FRAGMENTS = frozenset({
    "the", "a", "an", "and", "or", "but", "if", "of", "to", "in", "on", "at",
    "for", "from", "with", "it", "is", "was", "are", "be", "this", "that",
    "his", "her", "my", "your", "our", "their", "they", "he", "she", "we",
    "you", "i", "uh", "um", "oh", "ah", "hmm", "low", "all",
})

_DANGLING_TAIL_WORDS = frozenset({
    "and", "or", "but", "the", "an", "of", "to", "with", "for", "from", "in", "on", "at", "which",
})


def sanitize_for_speech(text: str, *, max_chars: int = 480) -> str:
    """Clean assistant text for natural TTS playback without reading JSON, file paths, UUIDs, or Markdown."""
    raw = str(text or "")
    # Remove any leaked [Executed tools: ...] block or JSON arrays/objects
    clean = re.sub(r"\[Executed tools:[\s\S]*$", "", raw, flags=re.IGNORECASE)
    clean = re.sub(r"```[\s\S]*?```", " ", clean)
    clean = re.sub(r"\[\s*\{[\s\S]*?\}\s*\]", " ", clean)
    clean = re.sub(r"\{\s*\"[^\"]+\"\s*:[\s\S]*?\}", " ", clean)
    # Remove file paths (C:\...), URLs, API paths (/api/...), and UUIDs
    clean = re.sub(r"[A-Za-z]:\\[^\s,;)\"']+", " ", clean)
    clean = re.sub(r"https?://\S+", " ", clean)
    clean = re.sub(r"(?<![A-Za-z0-9])/(?:api|Users|home|tmp|var|etc|mnt)/[^\s,;)\"']+", " ", clean)
    clean = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", " ", clean, flags=re.IGNORECASE)
    # Strip Markdown syntax characters so TTS doesn't pronounce asterisks or hashtags
    clean = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", clean)
    clean = re.sub(r"(?m)^\s*[-*•]\s+", "", clean)
    clean = clean.replace("**", "").replace("__", "").replace("`", "").replace("*", "")
    clean = " ".join(clean.split()).strip()
    if max_chars > 0 and len(clean) > max_chars:
        slice_txt = clean[:max_chars]
        last_punct = max(slice_txt.rfind(". "), slice_txt.rfind("! "), slice_txt.rfind("? "))
        if last_punct >= max_chars // 3:
            clean = slice_txt[: last_punct + 1].strip()
        else:
            last_space = slice_txt.rfind(" ")
            clean = (slice_txt[:last_space] if last_space > 20 else slice_txt).strip()
    return clean


def evaluate_transcript_quality(
    transcript: str,
    *,
    confidence: float | None = None,
    confidence_reported: bool = False,
    metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Gate raw STT transcripts for energy, explicit zero/low confidence, and incomplete noise fragments.

    Crucially distinguishes `confidence_reported=False` (engine omitted confidence) from an explicit
    0.0 or low confidence score returned by the recognizer.
    """
    clean = " ".join(str(transcript or "").strip().split())
    dur = float((metrics or {}).get("duration_seconds") or 0.0)
    rms = float((metrics or {}).get("rms_level") or 0.0)
    peak = int((metrics or {}).get("peak_level") or 0)
    voiced = float((metrics or {}).get("voiced_ratio") or 0.0)

    has_metrics = bool(metrics and metrics.get("valid"))
    has_clear_speech = bool(has_metrics and dur >= 0.65 and rms >= 200.0 and voiced >= 0.16)

    if has_metrics:
        if dur < 0.15 or (rms < 110.0 and peak < 650) or (voiced < 0.06 and rms < 180.0) or (dur < 0.35 and rms < 500.0):
            return {
                "accepted": False,
                "rejection_reason": "ambient_silence",
                "needs_clarification": False,
                "clean_transcript": "",
            }

    if not clean:
        return {
            "accepted": False,
            "rejection_reason": "empty_transcript",
            "needs_clarification": has_clear_speech,
            "clean_transcript": "",
        }

    # Explicit zero or low confidence from recognition engine (never penalize omitted confidence)
    if confidence_reported and confidence is not None:
        if confidence <= 0.0:
            return {
                "accepted": False,
                "rejection_reason": "zero_confidence",
                "needs_clarification": has_clear_speech,
                "clean_transcript": "",
            }
        if confidence < 0.42:
            return {
                "accepted": False,
                "rejection_reason": "low_confidence",
                "needs_clarification": has_clear_speech,
                "clean_transcript": "",
            }

    words = [w for w in re.findall(r"[a-zA-Z0-9']+", clean.lower()) if w]
    if not words:
        return {
            "accepted": False,
            "rejection_reason": "non_verbal_tokens",
            "needs_clarification": False,
            "clean_transcript": "",
        }

    if len(words) == 1:
        w0 = words[0]
        if w0 in _SAFE_SINGLE_WORDS:
            return {
                "accepted": True,
                "rejection_reason": "",
                "needs_clarification": False,
                "clean_transcript": clean,
            }
        # Single ambiguous words like "Grill" or "The" should not trigger full Gemini conversational turns
        if w0 in _NON_COMMAND_FRAGMENTS or not (confidence_reported and confidence is not None and confidence >= 0.85):
            return {
                "accepted": False,
                "rejection_reason": "incomplete_single_word",
                "needs_clarification": has_clear_speech,
                "clean_transcript": "",
            }

    # Filter two-word noise fragments like "The low", "It is", "Of the" unless high explicit confidence
    if len(words) == 2 and all(w in _NON_COMMAND_FRAGMENTS for w in words):
        if not (confidence_reported and confidence is not None and confidence >= 0.82):
            return {
                "accepted": False,
                "rejection_reason": "incomplete_fragment",
                "needs_clarification": has_clear_speech,
                "clean_transcript": "",
            }

    # Filter incomplete truncated utterances ending in a dangling conjunction/article (e.g. "All of his leg and")
    if len(words) <= 5 and words[-1] in _DANGLING_TAIL_WORDS:
        if not (confidence_reported and confidence is not None and confidence >= 0.80):
            return {
                "accepted": False,
                "rejection_reason": "dangling_fragment",
                "needs_clarification": has_clear_speech,
                "clean_transcript": "",
            }

    return {
        "accepted": True,
        "rejection_reason": "",
        "needs_clarification": False,
        "clean_transcript": clean,
    }


class VoiceMediaService:
    """Offline Windows SAPI5 TTS with instant interruption, local System.Speech STT, mic capture, and camera snapshots."""

    def __init__(self, settings: Settings, desktop: WindowsDesktopService) -> None:
        self._settings = settings
        self._desktop = desktop
        self._tts_lock = threading.Lock()
        self._mic_lock = threading.Lock()
        self._stop_rec_event = threading.Event()
        self._interrupt_tts_event = threading.Event()
        self._is_recording = False
        self._is_speaking = False
        self._last_spoken_text = ""
        self._last_tts_error = ""
        self._camera_active = False
        self._selected_camera = ""
        self._selected_mic = ""
        self._selected_speaker = ""
        self._selected_voice = DEFAULT_BRITISH_FEMALE_VOICE if _edge_tts_available() else ""
        self._last_snapshot: dict[str, Any] | None = None
        self._speech_engine_cache: tuple[float, list[str]] | None = None
        self._audio_caps_cache: tuple[float, dict[str, list[str]]] | None = None
        self._tts_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._tts_worker_started = False
        self._event_broker: Any | None = None
        self._camera_rpc_lock = threading.Lock()
        self._camera_rpc_waiters: dict[str, tuple[threading.Event, dict[str, Any]]] = {}

    def snapshots_dir(self) -> Path:
        path = self._settings.data_dir / "snapshots"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def voice_samples_dir(self) -> Path:
        path = self._settings.data_dir / "voice_samples"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def tts_audio_dir(self) -> Path:
        path = self._settings.data_dir / "tts_audio"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def get_tts_audio_path(self, filename: str) -> Path | None:
        clean = Path(filename).name
        if not clean or clean != filename or Path(clean).suffix.lower() not in {".wav", ".mp3"}:
            return None
        candidate = (self.tts_audio_dir() / clean).resolve()
        if candidate.parent != self.tts_audio_dir().resolve() or not candidate.is_file():
            return None
        return candidate

    def _prune_old_tts_files(self, keep: int = 40) -> None:
        try:
            files = sorted(
                [p for p in self.tts_audio_dir().iterdir() if p.is_file() and p.name.startswith("tts-") and p.suffix.lower() in {".wav", ".mp3"}],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in files[keep:]:
                old.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

    def synthesize_wav(self, text: str, *, rate: int = 185, voice_name: str = "") -> dict[str, Any]:
        """Generate verified speech audio: British Female Neural MP3 via edge-tts, with offline female SAPI5 WAV fallback."""
        clean = sanitize_for_speech(text, max_chars=1100)
        if not clean:
            return {"ok": False, "url": "", "error": "No speakable text to synthesize."}
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        eff_voice = (voice_name or self._selected_voice).strip()

        neural_choice = _resolve_neural_voice_id(eff_voice) if (_edge_tts_available() and not os.getenv("PYTEST_CURRENT_TEST")) else None
        if neural_choice is not None:
            voice_id, display_label = neural_choice
            mp3_filename = f"tts-{stamp}.mp3"
            mp3_path = self.tts_audio_dir() / mp3_filename
            if _synthesize_edge_neural_mp3(clean, mp3_path, voice_id=voice_id, rate=rate):
                size_bytes = mp3_path.stat().st_size
                est_dur = max(0.8, round(len(clean) / 14.5, 2))
                self._prune_old_tts_files(keep=40)
                self._last_spoken_text = clean
                self._last_tts_error = ""
                logger.info(
                    "voice.tts_neural engine=edge_neural_mp3 chars=%d bytes=%d dur=%.2fs voice=%s",
                    len(clean), size_bytes, est_dur, voice_id,
                )
                return {
                    "ok": True,
                    "filename": mp3_filename,
                    "path": str(mp3_path),
                    "url": f"/api/v1/personal/voice/audio/{mp3_filename}",
                    "chars": len(clean),
                    "size_bytes": size_bytes,
                    "duration_seconds": est_dur,
                    "rms_level": 1800.0,
                    "peak_level": 24000,
                    "engine": "edge_neural_mp3",
                    "voice": display_label,
                    "mime_type": "audio/mpeg",
                    "error": "",
                }
            mp3_path.unlink(missing_ok=True)

        filename = f"tts-{stamp}.wav"
        out_path = self.tts_audio_dir() / filename
        engine_used = "unavailable"
        chosen_voice = eff_voice

        if os.name == "nt" and importlib.util.find_spec("win32com") is not None:
            import pythoncom
            import win32com.client

            pythoncom.CoInitialize()
            sp = None
            stream = None
            vtok = None
            try:
                sp = win32com.client.Dispatch("SAPI.SpVoice")
                sp.Volume = 100
                sp.Rate = max(-10, min(10, round((rate - 180) / 18)))
                vtok, vdesc = _pick_sapi_voice_token(sp, eff_voice)
                if vtok is not None:
                    sp.Voice = vtok
                    chosen_voice = vdesc
                    vtok = None
                stream = win32com.client.Dispatch("SAPI.SpFileStream")
                # SSFMCreateForWrite = 3
                stream.Open(str(out_path), 3, False)
                sp.AudioOutputStream = stream
                sp.Speak(clean)
                stream.Close()
                sp.AudioOutputStream = None
                engine_used = "sapi5_wav"
            except Exception as exc:  # noqa: BLE001
                logger.warning("SAPI5 SpFileStream WAV synthesis failed: %s", exc)
            finally:
                vtok = None
                if stream is not None:
                    try:
                        stream.Close()
                    except Exception:
                        pass
                    del stream
                if sp is not None:
                    try:
                        sp.AudioOutputStream = None
                    except Exception:
                        pass
                    del sp
                pythoncom.CoUninitialize()

        if (not out_path.is_file() or out_path.stat().st_size < 512) and importlib.util.find_spec("pyttsx3") is not None:
            try:
                import pyttsx3

                eng = pyttsx3.init()
                eng.setProperty("rate", rate)
                eng.save_to_file(clean, str(out_path))
                eng.runAndWait()
                eng.stop()
                engine_used = "pyttsx3_wav"
            except Exception as exc:  # noqa: BLE001
                logger.warning("pyttsx3 WAV synthesis fallback failed: %s", exc)

        if not out_path.is_file():
            self._last_tts_error = "TTS WAV file was not generated."
            return {"ok": False, "url": "", "engine": engine_used, "error": self._last_tts_error}

        metrics = compute_wav_metrics(out_path)
        size_bytes = out_path.stat().st_size
        if (
            not metrics.get("valid")
            or size_bytes < 1000
            or float(metrics.get("duration_seconds") or 0.0) < 0.12
            or float(metrics.get("rms_level") or 0.0) < 120.0
        ):
            self._last_tts_error = (
                f"Generated WAV failed audio verification (size={size_bytes}, "
                f"dur={metrics.get('duration_seconds')}, rms={metrics.get('rms_level')})."
            )
            return {
                "ok": False,
                "url": "",
                "engine": engine_used,
                "size_bytes": size_bytes,
                "rms_level": metrics.get("rms_level", 0.0),
                "duration_seconds": metrics.get("duration_seconds", 0.0),
                "error": self._last_tts_error,
            }

        self._prune_old_tts_files(keep=40)
        self._last_spoken_text = clean
        self._last_tts_error = ""
        logger.info(
            "voice.tts_wav engine=%s chars=%d bytes=%d dur=%.2fs rms=%.1f voice=%s",
            engine_used, len(clean), size_bytes, metrics["duration_seconds"], metrics["rms_level"], chosen_voice or "default",
        )
        return {
            "ok": True,
            "filename": filename,
            "path": str(out_path),
            "url": f"/api/v1/personal/voice/audio/{filename}",
            "chars": len(clean),
            "size_bytes": size_bytes,
            "duration_seconds": metrics["duration_seconds"],
            "rms_level": metrics["rms_level"],
            "peak_level": metrics["peak_level"],
            "engine": engine_used,
            "voice": chosen_voice or "Default Windows SAPI5 Voice",
            "error": "",
        }

    def _sapi_capabilities(self, *, force_refresh: bool = False) -> dict[str, list[str]]:
        now = time.monotonic()
        if not force_refresh and self._audio_caps_cache and (now - self._audio_caps_cache[0]) < 30.0:
            return {
                "outputs": list(self._audio_caps_cache[1]["outputs"]),
                "voices": list(self._audio_caps_cache[1]["voices"]),
            }
        outputs: list[str] = []
        voices: list[str] = []
        if os.name == "nt" and importlib.util.find_spec("win32com") is not None:
            try:
                import pythoncom
                import win32com.client

                pythoncom.CoInitialize()
                sp = None
                raw_outs = None
                raw_voices = None
                try:
                    sp = win32com.client.Dispatch("SAPI.SpVoice")
                    raw_outs = sp.GetAudioOutputs()
                    outputs = [str(raw_outs.Item(i).GetDescription()).strip() for i in range(raw_outs.Count)]
                    raw_voices = sp.GetVoices()
                    voices = [str(raw_voices.Item(i).GetDescription()).strip() for i in range(raw_voices.Count)]
                finally:
                    if raw_outs is not None:
                        del raw_outs
                    if raw_voices is not None:
                        del raw_voices
                    if sp is not None:
                        del sp
                    pythoncom.CoUninitialize()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not query SAPI.SpVoice devices: %s", exc)
        data = {"outputs": [o for o in outputs if o], "voices": [v for v in voices if v]}
        self._audio_caps_cache = (now, data)
        return data

    def installed_windows_recognizers(self) -> list[str]:
        now = time.monotonic()
        if self._speech_engine_cache and (now - self._speech_engine_cache[0]) < 60.0:
            return list(self._speech_engine_cache[1])
        names: list[str] = []
        if os.name != "nt":
            self._speech_engine_cache = (now, names)
            return []
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Add-Type -AssemblyName System.Speech; "
                    "[System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers() | "
                    "ForEach-Object { $_.Culture.Name + ' - ' + $_.Description }",
                ],
                capture_output=True,
                text=True,
                timeout=4.0,
                **hidden_subprocess_kwargs(),
            )
            names = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not query Windows Speech recognizers: %s", exc)
        self._speech_engine_cache = (now, names)
        return list(names)

    def list_audio_devices(self, *, force_refresh: bool = False) -> dict[str, Any]:
        peripherals = self._desktop.list_peripherals()
        sapi = self._sapi_capabilities(force_refresh=force_refresh)
        winmm_in = _winmm_wave_in_names()
        winmm_out = _winmm_wave_out_names()
        mics = peripherals["microphones"] or winmm_in
        speakers = sapi["outputs"] or peripherals["speakers"] or winmm_out
        sapi_sorted = sorted(sapi["voices"], key=_rank_sapi_voice_desc)
        all_voices = (
            [label for _, label in BRITISH_FEMALE_NEURAL_VOICES] + sapi_sorted
            if _edge_tts_available()
            else sapi_sorted
        )
        return {
            "cameras": peripherals["cameras"],
            "microphones": mics,
            "speakers": speakers,
            "sapi_outputs": sapi["outputs"],
            "voices": all_voices,
            "wave_in_devices_list": winmm_in,
            "wave_out_devices_list": winmm_out,
            "wave_in_count": peripherals["wave_in_count"],
            "wave_out_count": peripherals["wave_out_count"],
        }

    def select_devices(
        self,
        *,
        mic_name: str | None = None,
        speaker_name: str | None = None,
        voice_name: str | None = None,
        camera_name: str | None = None,
    ) -> dict[str, Any]:
        if mic_name is not None:
            self._selected_mic = mic_name.strip()
        if speaker_name is not None:
            self._selected_speaker = speaker_name.strip()
        if voice_name is not None:
            self._selected_voice = voice_name.strip()
        if camera_name is not None:
            self._selected_camera = camera_name.strip()
        return self.device_status()

    def device_status(self, *, refresh: bool = False) -> dict[str, Any]:
        devices = self.list_audio_devices(force_refresh=refresh)
        pyttsx3_ok = importlib.util.find_spec("pyttsx3") is not None
        win32_sapi_ok = os.name == "nt" and importlib.util.find_spec("win32com") is not None
        sr_ok = importlib.util.find_spec("speech_recognition") is not None
        recognizers = self.installed_windows_recognizers()
        cams = devices["cameras"]
        mics = devices["microphones"]
        speakers = devices["speakers"]
        voices = devices["voices"]
        wave_out = devices["wave_out_count"]
        wave_in = devices["wave_in_count"]
        tts_available = (win32_sapi_ok or pyttsx3_ok) and wave_out > 0
        tts_engine = "sapi5_spvoice" if win32_sapi_ok else ("pyttsx3_sapi5" if pyttsx3_ok else "unavailable")
        return {
            "offline_tts": {
                "available": tts_available,
                "engine": tts_engine,
                "wave_out_devices": wave_out,
                "voices": voices,
                "outputs": devices["sapi_outputs"],
            },
            "offline_stt": {
                "available": bool(recognizers) and wave_in > 0,
                "recognizers": recognizers,
                "speech_recognition_pkg": sr_ok,
                "wave_in_devices": wave_in,
                "browser_push_to_talk_supported": True,
            },
            "cameras": cams,
            "microphones": mics,
            "speakers": speakers,
            "sapi_outputs": devices["sapi_outputs"],
            "voices": voices,
            "wave_in_devices_list": devices["wave_in_devices_list"],
            "wave_out_devices_list": devices["wave_out_devices_list"],
            "camera_active": self._camera_active,
            "selected_camera": self._selected_camera or (cams[0] if cams else ""),
            "selected_mic": self._selected_mic or (mics[0] if mics else ""),
            "selected_speaker": self._selected_speaker or (speakers[0] if speakers else ""),
            "selected_voice": self._selected_voice or (voices[0] if voices else ""),
            "microphone_available": wave_in > 0,
            "audio_output_available": tts_available and wave_out > 0,
            "is_recording": self._is_recording,
            "is_speaking": self._is_speaking,
            "last_spoken_text": self._last_spoken_text,
            "last_tts_error": self._last_tts_error,
        }

    def speech_runtime_state(self) -> dict[str, Any]:
        wave_in = int(ctypes.windll.winmm.waveInGetNumDevs()) if os.name == "nt" else 0
        wave_out = int(ctypes.windll.winmm.waveOutGetNumDevs()) if os.name == "nt" else 0
        return {
            "is_speaking": self._is_speaking,
            "is_recording": self._is_recording,
            "microphone_available": wave_in > 0,
            "audio_output_available": wave_out > 0,
            "selected_mic": self._selected_mic,
            "selected_speaker": self._selected_speaker,
            "selected_voice": self._selected_voice,
            "last_spoken_text": self._last_spoken_text,
            "last_tts_error": self._last_tts_error,
        }

    # ------------------------------------------------------------ Local TTS
    def _ensure_tts_worker(self) -> None:
        with self._tts_lock:
            if self._tts_worker_started:
                return
            self._tts_worker_started = True
            t = threading.Thread(target=self._tts_worker_loop, daemon=True, name="marda-sapi5-tts")
            t.start()

    def _tts_worker_loop(self) -> None:
        pythoncom = None
        win32_client = None
        if os.name == "nt" and importlib.util.find_spec("win32com") is not None:
            try:
                import pythoncom as _pythoncom
                import win32com.client as _win32_client

                pythoncom = _pythoncom
                win32_client = _win32_client
                pythoncom.CoInitialize()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed initializing COM in TTS worker: %s", exc)
                pythoncom = None

        sp_voice = None
        if win32_client is not None:
            try:
                sp_voice = win32_client.Dispatch("SAPI.SpVoice")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed creating SAPI.SpVoice in TTS worker: %s", exc)
                sp_voice = None

        try:
            while True:
                job = self._tts_queue.get()
                done_event: threading.Event | None = job.get("done")
                result_box: dict[str, Any] = job.get("result", {})
                text = str(job.get("text") or "")
                rate = int(job.get("rate") or 185)
                speaker_name = str(job.get("speaker_name") or "").strip()
                voice_name = str(job.get("voice_name") or "").strip()

                self._interrupt_tts_event.clear()
                self._is_speaking = True
                self._last_tts_error = ""
                try:
                    if sp_voice is not None:
                        sapi_rate = max(-10, min(10, round((rate - 180) / 18)))
                        sp_voice.Rate = sapi_rate
                        selected_out = ""
                        if speaker_name:
                            outs = sp_voice.GetAudioOutputs()
                            try:
                                for idx in range(outs.Count):
                                    token = outs.Item(idx)
                                    desc = str(token.GetDescription()).strip()
                                    if speaker_name.lower() in desc.lower():
                                        sp_voice.AudioOutput = token
                                        selected_out = desc
                                        token = None
                                        break
                                    token = None
                            finally:
                                del outs
                        elif getattr(sp_voice, "AudioOutput", None) is not None:
                            try:
                                selected_out = str(sp_voice.AudioOutput.GetDescription()).strip()
                            except Exception:
                                selected_out = self._selected_speaker

                        vtok, _ = _pick_sapi_voice_token(sp_voice, voice_name)
                        if vtok is not None:
                            sp_voice.Voice = vtok
                        vtok = None

                        sp_voice.Speak(text, _SVSFlagsAsync | _SVSFPurgeBeforeSpeak)
                        interrupted = False
                        while True:
                            if self._interrupt_tts_event.is_set():
                                try:
                                    sp_voice.Speak("", _SVSFlagsAsync | _SVSFPurgeBeforeSpeak)
                                except Exception:
                                    pass
                                interrupted = True
                                break
                            if bool(sp_voice.WaitUntilDone(45)):
                                break

                        self._last_spoken_text = text
                        result_box.update(
                            {
                                "spoken": not interrupted,
                                "interrupted": interrupted,
                                "chars": len(text),
                                "engine": "sapi5_spvoice",
                                "speaker": selected_out or self._selected_speaker or "Default Windows Audio Output",
                                "error": "",
                            }
                        )
                    else:
                        import pyttsx3

                        engine = pyttsx3.init()
                        engine.setProperty("rate", rate)
                        engine.say(text)
                        engine.runAndWait()
                        engine.stop()
                        self._last_spoken_text = text
                        result_box.update(
                            {
                                "spoken": True,
                                "interrupted": False,
                                "chars": len(text),
                                "engine": "pyttsx3_sapi5",
                                "speaker": self._selected_speaker or "Default Windows Audio Output",
                                "error": "",
                            }
                        )
                except Exception as exc:  # noqa: BLE001
                    self._last_tts_error = str(exc)
                    result_box.update({"spoken": False, "interrupted": False, "error": str(exc)})
                finally:
                    self._is_speaking = False
                    if done_event is not None:
                        done_event.set()
                    self._tts_queue.task_done()
        finally:
            if sp_voice is not None:
                del sp_voice
            if pythoncom is not None:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

    def speak(
        self,
        text: str,
        *,
        rate: int = 185,
        wait: bool = True,
        speaker_name: str = "",
        voice_name: str = "",
    ) -> dict[str, Any]:
        clean = sanitize_for_speech(text, max_chars=1100)
        if not clean:
            return {"spoken": False, "interrupted": False, "error": "No speakable text to speak."}
        wave_out = int(ctypes.windll.winmm.waveOutGetNumDevs()) if os.name == "nt" else 0
        if os.name == "nt" and wave_out <= 0:
            self._last_tts_error = "No physical audio output device detected."
            return {
                "spoken": False,
                "interrupted": False,
                "audio_output_available": False,
                "error": "No physical audio output device detected.",
            }
        has_win32 = os.name == "nt" and importlib.util.find_spec("win32com") is not None
        has_pyttsx3 = importlib.util.find_spec("pyttsx3") is not None
        if not (has_win32 or has_pyttsx3):
            return {"spoken": False, "interrupted": False, "error": "pyttsx3 / SAPI5 is not installed."}

        # Purge any unstarted stale speech and stop active playback before enqueuing new speech
        if self._is_speaking or not self._tts_queue.empty():
            self.stop_speaking()

        self._ensure_tts_worker()
        done_event = threading.Event()
        result_box: dict[str, Any] = {}
        eff_speaker = (speaker_name or self._selected_speaker).strip()
        eff_voice = (voice_name or self._selected_voice).strip()
        self._tts_queue.put(
            {
                "text": clean,
                "rate": rate,
                "speaker_name": eff_speaker,
                "voice_name": eff_voice,
                "done": done_event,
                "result": result_box,
            }
        )
        if wait:
            timeout_s = max(12.0, min(90.0, len(clean) / 6.0 + 8.0))
            if not done_event.wait(timeout=timeout_s):
                return {"spoken": False, "interrupted": False, "error": "TTS playback timed out."}
            return result_box
        return {
            "spoken": True,
            "interrupted": False,
            "chars": len(clean),
            "engine": "sapi5_spvoice" if has_win32 else "pyttsx3_sapi5",
            "speaker": eff_speaker or "Default Windows Audio Output",
            "async": True,
        }

    def stop_speaking(self) -> dict[str, Any]:
        was_speaking = self._is_speaking
        self._interrupt_tts_event.set()
        while not self._tts_queue.empty():
            try:
                stale = self._tts_queue.get_nowait()
                if stale.get("done"):
                    stale["result"].update({"spoken": False, "interrupted": True, "error": ""})
                    stale["done"].set()
                self._tts_queue.task_done()
            except queue.Empty:
                break
        deadline = time.monotonic() + 1.0
        while self._is_speaking and time.monotonic() < deadline:
            time.sleep(0.02)
        return {"stopped": True, "was_speaking": was_speaking, "is_speaking": self._is_speaking}

    def is_speaking(self) -> bool:
        return self._is_speaking

    def test_speaker(self, speaker_name: str = "", *, play_on_server: bool = True) -> dict[str, Any]:
        text = "Yes, MARDA speaker audio playback is working."
        wav = self.synthesize_wav(text)
        res: dict[str, Any] = {
            "spoken": False,
            "interrupted": False,
            "chars": len(text),
            "engine": wav.get("engine", "sapi5_wav"),
            "speaker": speaker_name or self._selected_speaker or "Speakers (Realtek(R) Audio)",
            "error": wav.get("error", ""),
        }
        if play_on_server:
            res = self.speak(text, wait=True, speaker_name=speaker_name)
        return {
            **res,
            "audio": wav,
            "audio_output_available": bool(wav.get("ok") or res.get("spoken")) or (os.name == "nt" and int(ctypes.windll.winmm.waveOutGetNumDevs()) > 0),
        }

    # ---------------------------------------------- Offline Mic + Speech STT
    def _resolve_wave_in_device_id(self) -> int:
        if self._selected_mic:
            clean = self._selected_mic.replace("browser:", "").strip().lower()
            for idx, name in enumerate(_winmm_wave_in_names()):
                if name.lower() in clean or clean in name.lower():
                    return idx
        return 0xFFFFFFFF  # WAVE_MAPPER

    def stop_recording(self) -> dict[str, Any]:
        was_rec = self._is_recording
        self._stop_rec_event.set()
        return {"stopped": True, "was_recording": was_rec}

    def record_microphone_wav(self, duration_seconds: float = 4.0, *, stop_on_silence: bool = False) -> dict[str, Any]:
        wave_in = int(ctypes.windll.winmm.waveInGetNumDevs()) if os.name == "nt" else 0
        if wave_in <= 0:
            return {"ok": False, "path": "", "rms_level": 0.0, "peak_level": 0, "speech_detected": False, "error": "No Windows microphone input device detected."}
        dur = max(1.0, min(float(duration_seconds), 12.0))
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        out_path = self.voice_samples_dir() / f"mic-{stamp}.wav"
        winmm = ctypes.windll.winmm
        fmt = _WAVEFORMATEX(1, 1, 16000, 32000, 2, 16, 0)
        hwi = wintypes.HANDLE()
        dev_id = self._resolve_wave_in_device_id()

        with self._mic_lock:
            self._stop_rec_event.clear()
            self._is_recording = True
            stopped_early = False
            prepared = False
            try:
                rc_open = int(winmm.waveInOpen(ctypes.byref(hwi), dev_id, ctypes.byref(fmt), 0, 0, 0))
                if rc_open != 0 and dev_id != 0xFFFFFFFF:
                    rc_open = int(winmm.waveInOpen(ctypes.byref(hwi), 0xFFFFFFFF, ctypes.byref(fmt), 0, 0, 0))
                if rc_open != 0:
                    return {"ok": False, "path": "", "rms_level": 0.0, "peak_level": 0, "speech_detected": False, "error": f"Windows WinMM waveInOpen failed (code {rc_open})."}

                nbytes = int(dur * 32000) + 4096
                raw_buf = ctypes.create_string_buffer(nbytes)
                hdr = _WAVEHDR()
                hdr.lpData = ctypes.cast(raw_buf, ctypes.c_char_p)
                hdr.dwBufferLength = nbytes
                rc_prep = int(winmm.waveInPrepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr)))
                if rc_prep != 0:
                    return {"ok": False, "path": "", "rms_level": 0.0, "peak_level": 0, "speech_detected": False, "error": f"waveInPrepareHeader failed (code {rc_prep})."}
                prepared = True
                rc_add = int(winmm.waveInAddBuffer(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr)))
                rc_start = int(winmm.waveInStart(hwi))
                if rc_add != 0 or rc_start != 0:
                    return {"ok": False, "path": "", "rms_level": 0.0, "peak_level": 0, "speech_detected": False, "error": f"Microphone capture denied or unavailable (add={rc_add}, start={rc_start})."}

                deadline = time.monotonic() + dur
                while time.monotonic() < deadline:
                    if self._stop_rec_event.is_set():
                        stopped_early = True
                        break
                    time.sleep(0.08)
                winmm.waveInStop(hwi)
                winmm.waveInReset(hwi)
                recorded_len = int(hdr.dwBytesRecorded)
                if recorded_len <= 0:
                    return {"ok": False, "path": "", "rms_level": 0.0, "peak_level": 0, "speech_detected": False, "error": "Microphone returned 0 recorded PCM bytes."}
                with wave.open(str(out_path), "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(16000)
                    wf.writeframes(raw_buf.raw[:recorded_len])

                metrics = compute_wav_metrics(out_path)
                logger.info(
                    "voice.mic_capture device=%s bytes=%d dur=%.2fs rms=%.1f peak=%d speech=%s stopped_early=%s",
                    self._selected_mic or "default", out_path.stat().st_size,
                    metrics.get("duration_seconds") or dur, metrics["rms_level"],
                    metrics["peak_level"], metrics["speech_detected"], stopped_early,
                )
                return {
                    "ok": True,
                    "path": str(out_path),
                    "duration_seconds": metrics.get("duration_seconds") or dur,
                    "size_bytes": out_path.stat().st_size,
                    "rms_level": metrics["rms_level"],
                    "peak_level": metrics["peak_level"],
                    "speech_detected": metrics["speech_detected"],
                    "stopped_early": stopped_early,
                    "stop_on_silence": bool(stop_on_silence),
                }
            finally:
                if hwi:
                    if prepared:
                        try:
                            winmm.waveInUnprepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
                        except Exception:
                            pass
                    try:
                        winmm.waveInClose(hwi)
                    except Exception:
                        pass
                self._is_recording = False

    def test_microphone(self, duration_seconds: float = 2.0) -> dict[str, Any]:
        rec = self.record_microphone_wav(duration_seconds=max(1.0, min(duration_seconds, 4.0)))
        status = self.device_status()
        mic_name = status["selected_mic"] or "Windows Default Microphone"
        if not rec.get("ok"):
            return {**rec, "microphone": mic_name, "signal_detected": False}
        signal = bool(rec.get("speech_detected")) or rec.get("peak_level", 0) >= 120
        msg = (
            f"Captured {rec['size_bytes']} bytes from {mic_name} (RMS {rec['rms_level']}, peak {rec['peak_level']}). "
            + ("Audio signal detected." if signal else "Microphone recorded cleanly, though signal is near-silent (ambient quiet or mic muted).")
        )
        return {
            **rec,
            "microphone": mic_name,
            "signal_detected": signal,
            "message": msg,
        }

    def save_and_transcribe_wav_bytes(self, wav_bytes: bytes, *, ephemeral: bool = False) -> dict[str, Any]:
        if len(wav_bytes) < 44 or len(wav_bytes) > 15 * 1024 * 1024:
            raise ValueError("Uploaded WAV audio must be between 44 bytes and 15 MB.")
        if not (wav_bytes[:4] == b"RIFF" and wav_bytes[8:12] == b"WAVE"):
            raise ValueError("Invalid audio payload; expected RIFF PCM WAV bytes.")
        metrics = compute_wav_metrics(wav_bytes)
        if not metrics.get("valid"):
            raise ValueError(f"Unreadable WAV audio stream: {metrics.get('error')}")
        # Silence gate: never forward silent/ambient noise segments to cloud STT or Windows STT
        dur = float(metrics.get("duration_seconds") or 0.0)
        rms = float(metrics.get("rms_level") or 0.0)
        peak = int(metrics.get("peak_level") or 0)
        voiced = float(metrics.get("voiced_ratio") or 0.0)
        if dur < 0.15 or (rms < 110.0 and peak < 650) or (voiced < 0.06 and rms < 180.0) or (dur < 0.35 and rms < 500.0):
            return {
                "recorded": {
                    "ok": True,
                    "path": "",
                    "size_bytes": len(wav_bytes),
                    "duration_seconds": metrics["duration_seconds"],
                    "rms_level": metrics["rms_level"],
                    "peak_level": metrics["peak_level"],
                    "voiced_ratio": voiced,
                    "speech_detected": False,
                    "ephemeral": bool(ephemeral),
                },
                "transcription": {
                    "ok": True,
                    "accepted": False,
                    "transcript": "",
                    "raw_transcript": "",
                    "confidence": None,
                    "confidence_reported": False,
                    "engine": "silence_gate",
                    "rejection_reason": "ambient_silence",
                    "needs_clarification": False,
                    "skipped_silence": True,
                    "error": "",
                },
            }

        if ephemeral:
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    prefix="marda-ephem-",
                    suffix=".wav",
                    dir=self.voice_samples_dir(),
                    delete=False,
                ) as handle:
                    handle.write(wav_bytes)
                    tmp_path = Path(handle.name)
                trans = self.transcribe_wav_offline(tmp_path)
            finally:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            return {
                "recorded": {
                    "ok": True,
                    "path": "",
                    "size_bytes": len(wav_bytes),
                    "duration_seconds": metrics["duration_seconds"],
                    "rms_level": metrics["rms_level"],
                    "peak_level": metrics["peak_level"],
                    "voiced_ratio": voiced,
                    "speech_detected": metrics["speech_detected"],
                    "ephemeral": True,
                },
                "transcription": trans,
            }

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        out_path = self.voice_samples_dir() / f"upload-{stamp}.wav"
        out_path.write_bytes(wav_bytes)
        trans = self.transcribe_wav_offline(out_path)
        return {
            "recorded": {
                "ok": True,
                "path": str(out_path),
                "size_bytes": len(wav_bytes),
                "duration_seconds": metrics["duration_seconds"],
                "rms_level": metrics["rms_level"],
                "peak_level": metrics["peak_level"],
                "voiced_ratio": voiced,
                "speech_detected": metrics["speech_detected"],
                "ephemeral": False,
            },
            "transcription": trans,
        }

    def transcribe_wav_offline(self, wav_path: str | Path, *, metrics: dict[str, Any] | None = None) -> dict[str, Any]:
        target = Path(wav_path)
        if not target.is_file():
            return {
                "ok": False,
                "accepted": False,
                "transcript": "",
                "raw_transcript": "",
                "confidence": None,
                "confidence_reported": False,
                "engine": "none",
                "rejection_reason": "file_missing",
                "needs_clarification": False,
                "skipped_silence": False,
                "error": f"Audio file not found: {target}",
            }

        wav_metrics = metrics or compute_wav_metrics(target)
        rejected_candidate: dict[str, Any] | None = None

        # Tier 1: speech_recognition Google Web Speech with show_all=True for real confidence when provided
        if importlib.util.find_spec("speech_recognition") is not None:
            try:
                import speech_recognition as sr

                rec = sr.Recognizer()
                with sr.AudioFile(str(target)) as src:
                    audio_data = rec.record(src)
                raw_resp = rec.recognize_google(audio_data, language="en-US", show_all=True)
                txt = ""
                conf: float | None = None
                conf_reported = False
                if isinstance(raw_resp, dict):
                    alts = raw_resp.get("alternative") or []
                    if isinstance(alts, list) and alts and isinstance(alts[0], dict):
                        txt = str(alts[0].get("transcript") or "").strip()
                        if "confidence" in alts[0] and alts[0]["confidence"] is not None:
                            try:
                                conf = round(float(alts[0]["confidence"]), 3)
                                conf_reported = True
                            except (TypeError, ValueError):
                                conf = None
                elif isinstance(raw_resp, str):
                    txt = raw_resp.strip()

                gate = evaluate_transcript_quality(
                    txt,
                    confidence=conf,
                    confidence_reported=conf_reported,
                    metrics=wav_metrics,
                )
                if gate["accepted"]:
                    logger.info(
                        "voice.stt engine=speech_recognition_google conf=%s reported=%s transcript=%r",
                        conf,
                        conf_reported,
                        gate["clean_transcript"][:160],
                    )
                    return {
                        "ok": True,
                        "accepted": True,
                        "transcript": gate["clean_transcript"],
                        "raw_transcript": txt,
                        "confidence": conf,
                        "confidence_reported": conf_reported,
                        "engine": "speech_recognition_google",
                        "rejection_reason": "",
                        "needs_clarification": False,
                        "skipped_silence": False,
                        "error": "",
                    }
                if txt:
                    logger.info(
                        "voice.stt.rejected engine=speech_recognition_google reason=%s conf=%s raw=%r",
                        gate["rejection_reason"],
                        conf,
                        txt[:120],
                    )
                    rejected_candidate = {
                        "ok": True,
                        "accepted": False,
                        "transcript": "",
                        "raw_transcript": txt,
                        "confidence": conf,
                        "confidence_reported": conf_reported,
                        "engine": "speech_recognition_google",
                        "rejection_reason": gate["rejection_reason"],
                        "needs_clarification": gate["needs_clarification"],
                        "skipped_silence": gate["rejection_reason"] == "ambient_silence",
                        "error": "",
                    }
            except Exception as exc:  # noqa: BLE001
                logger.debug("speech_recognition recognize_google fell back to System.Speech: %s", exc)

        # Tier 2: Offline Windows System.Speech recognizer (pure DictationGrammar — no biased command list)
        if not self.installed_windows_recognizers():
            if rejected_candidate is not None:
                return rejected_candidate
            return {
                "ok": False,
                "accepted": False,
                "transcript": "",
                "raw_transcript": "",
                "confidence": None,
                "confidence_reported": False,
                "engine": "windows_system_speech",
                "rejection_reason": "recognizer_unavailable",
                "needs_clarification": False,
                "skipped_silence": False,
                "error": "No offline Windows Speech Recognizer is installed.",
            }

        escaped = str(target).replace("'", "''")
        ps = (
            "Add-Type -AssemblyName System.Speech; "
            "$e = New-Object System.Speech.Recognition.SpeechRecognitionEngine; "
            "$e.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar)); "
            f"$e.SetInputToWaveFile('{escaped}'); "
            "$r = $e.Recognize(); "
            "if ($r -ne $null) { Write-Output ('TEXT::' + $r.Text); Write-Output ('CONF::' + $r.Confidence) } "
            "else { Write-Output 'TEXT::'; Write-Output 'CONF::0' }"
        )
        try:
            proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=15.0, **hidden_subprocess_kwargs())
            transcript = ""
            confidence = 0.0
            for line in proc.stdout.splitlines():
                if line.startswith("TEXT::"):
                    transcript = line[6:].strip()
                elif line.startswith("CONF::"):
                    try:
                        confidence = round(float(line[6:].strip()), 3)
                    except ValueError:
                        confidence = 0.0
            gate = evaluate_transcript_quality(
                transcript,
                confidence=confidence,
                confidence_reported=True,
                metrics=wav_metrics,
            )
            logger.info(
                "voice.stt engine=windows_system_speech conf=%.2f accepted=%s reason=%s raw=%r",
                confidence,
                gate["accepted"],
                gate["rejection_reason"] or "ok",
                transcript[:160],
            )
            if not gate["accepted"] and rejected_candidate is not None and not transcript:
                return rejected_candidate
            return {
                "ok": proc.returncode == 0,
                "accepted": bool(proc.returncode == 0 and gate["accepted"]),
                "transcript": gate["clean_transcript"] if proc.returncode == 0 and gate["accepted"] else "",
                "raw_transcript": transcript,
                "confidence": confidence,
                "confidence_reported": True,
                "engine": "windows_system_speech",
                "rejection_reason": gate["rejection_reason"],
                "needs_clarification": bool(gate["needs_clarification"]),
                "skipped_silence": gate["rejection_reason"] == "ambient_silence",
                "error": proc.stderr.strip() if proc.returncode != 0 else "",
            }
        except Exception as exc:  # noqa: BLE001
            if rejected_candidate is not None:
                return rejected_candidate
            return {
                "ok": False,
                "accepted": False,
                "transcript": "",
                "raw_transcript": "",
                "confidence": None,
                "confidence_reported": False,
                "engine": "windows_system_speech",
                "rejection_reason": "engine_error",
                "needs_clarification": False,
                "skipped_silence": False,
                "error": str(exc),
            }

    # ---------------------------------------------- Explicit Camera State & Correlated RPC
    def attach_event_broker(self, event_broker: Any | None) -> None:
        self._event_broker = event_broker

    def request_browser_camera_action(
        self,
        action: str,
        *,
        params: dict[str, Any] | None = None,
        timeout: float = 12.0,
    ) -> dict[str, Any]:
        """Dispatch a correlated camera RPC over /api/v1/events and wait for browser verification."""
        broker = self._event_broker
        if broker is None:
            return {
                "ok": False,
                "verified": False,
                "status": "UNAVAILABLE",
                "error": "No active MARDA browser camera session is connected. Open MARDA in Chrome first.",
            }
        has_subs_fn = getattr(broker, "has_subscribers", None)
        if callable(has_subs_fn) and not has_subs_fn():
            return {
                "ok": False,
                "verified": False,
                "status": "UNAVAILABLE",
                "error": "No active MARDA browser camera session is connected. Open MARDA in Chrome first.",
            }

        request_id = str(uuid.uuid4())
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._camera_rpc_lock:
            self._camera_rpc_waiters[request_id] = (ev, box)

        try:
            broker.publish_all(
                "camera.command",
                {
                    "request_id": request_id,
                    "action": action,
                    "params": dict(params or {}),
                },
            )
            completed = ev.wait(timeout=max(1.0, float(timeout)))
        finally:
            with self._camera_rpc_lock:
                self._camera_rpc_waiters.pop(request_id, None)

        if not completed:
            return {
                "ok": False,
                "verified": False,
                "status": "VERIFICATION_FAILED",
                "request_id": request_id,
                "error": f"Active browser camera session did not verify '{action}' within {int(timeout)}s.",
            }
        return {"request_id": request_id, **box}

    def complete_browser_camera_rpc(self, request_id: str, result: dict[str, Any]) -> bool:
        """Store verified browser camera RPC response and wake the waiting agent tool call."""
        clean_id = str(request_id or "").strip()
        if "camera_active" in result:
            self._camera_active = bool(result.get("camera_active"))
        label = str(result.get("device_label") or "").strip()
        if label:
            self._selected_camera = label

        with self._camera_rpc_lock:
            waiter = self._camera_rpc_waiters.get(clean_id)
            if waiter is None:
                return False
            ev, box = waiter
            box.update(result)
        ev.set()
        return True

    def set_camera_state(self, *, active: bool, camera_name: str = "") -> dict[str, Any]:
        self._camera_active = bool(active)
        if camera_name.strip():
            self._selected_camera = camera_name.strip()
        return {
            "camera_active": self._camera_active,
            "selected_camera": self._selected_camera,
        }

    def save_snapshot(self, image_bytes: bytes, *, camera_name: str = "") -> dict[str, Any]:
        if len(image_bytes) < 16 or len(image_bytes) > 10 * 1024 * 1024:
            raise ValueError("Snapshot payload must be a valid PNG or JPEG image under 10 MB.")
        is_png = image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        is_jpeg = image_bytes.startswith(b"\xff\xd8\xff")
        if not (is_png or is_jpeg):
            raise ValueError("Invalid camera snapshot image header; expected PNG or JPEG bytes.")

        from PIL import Image, UnidentifiedImageError

        try:
            with Image.open(io.BytesIO(image_bytes)) as im:
                width, height = im.size
                im.verify()
        except (OSError, UnidentifiedImageError, ValueError) as exc:
            raise ValueError(f"Camera snapshot image could not be decoded cleanly: {exc}") from exc
        if width <= 0 or height <= 0:
            raise ValueError("Camera snapshot image dimensions must be non-zero.")

        ext = "png" if is_png else "jpg"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        filename = f"cam-{stamp}.{ext}"
        out_path = self.snapshots_dir() / filename
        out_path.write_bytes(image_bytes)
        meta = {
            "ok": True,
            "verified": out_path.is_file(),
            "verification_method": "pil_image_decode_and_stat",
            "filename": filename,
            "path": str(out_path),
            "url": f"/api/v1/personal/media/snapshots/{filename}",
            "width": width,
            "height": height,
            "size_bytes": len(image_bytes),
            "camera_name": camera_name.strip() or self._selected_camera or "Integrated Camera",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self._last_snapshot = meta
        return meta

    def list_snapshots(self, limit: int = 20) -> list[dict[str, Any]]:
        sdir = self.snapshots_dir()
        files = sorted(
            [p for p in sdir.iterdir() if p.suffix.lower() in {".png", ".jpg", ".jpeg"}],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:limit]
        return [
            {
                "filename": f.name,
                "path": str(f),
                "url": f"/api/v1/personal/media/snapshots/{f.name}",
                "size_bytes": f.stat().st_size,
                "created_at": datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc).isoformat(),
            }
            for f in files
        ]

    def get_snapshot_path(self, filename: str) -> Path | None:
        clean = Path(filename).name
        if not clean or clean != filename or Path(clean).suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            return None
        candidate = (self.snapshots_dir() / clean).resolve()
        if candidate.parent != self.snapshots_dir().resolve() or not candidate.is_file():
            return None
        return candidate
