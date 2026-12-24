from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

from backend.application.calendar_events import CalendarEventsService
from backend.application.workspace_tasks import WorkspaceTasksService
from backend.providers.base import ProviderError, ProviderUnavailableError
from backend.services.personal.desktop_control import DesktopAndVoiceService
from backend.services.personal.knowledge import KnowledgeLibraryService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.permissions import PermissionBroker
from backend.services.personal.planner import PlannerService
from backend.services.personal.projects import ProjectService
from backend.services.personal.research_trends import ResearchAndTrendsService
from backend.services.personal.routines import RoutineService
from backend.services.personal.settings_store import SettingsStore
from backend.services.personal.text import tokenize
from backend.services.personal.timeutil import get_zone, parse_when
from backend.services.personal.voice_media import evaluate_transcript_quality, sanitize_for_speech

_URL_RE = re.compile(r"https?://[^\s<>'\"`]+", re.IGNORECASE)
_WAKE_PREFIX_RE = re.compile(r"^(?:(?:hey|ok|okay|hi|hello)\s+)?(?:marda|mada|martha|marta|murder|marder)\b[\s,:\-]*", re.IGNORECASE)
_WAKE_ONLY_RE = re.compile(r"^(?:(?:hey|ok|okay|hi)\s+)?(?:marda|mada|martha|marta|murder|marder)[.!?,\s]*$", re.IGNORECASE)
_POLITE_PREFIX_RE = re.compile(
    r"^(?:(?:hello|hi|hey|please|could\s+you|can\s+you|would\s+you|will\s+you|do\s+you|kindly|go\s+ahead\s+and|help\s+me|i\s+want\s+you\s+to|i\s+would\s+like\s+you\s+to|just)[,\s]+)+",
    re.IGNORECASE,
)

VOICE_ACCEPTANCE_STEPS: list[dict[str, str]] = [
    {"step_key": "test_1_can_you_hear_me", "label": "Test 1 — Initial Conversation", "prompt": "Hello MARDA, can you hear me?", "expected": "MARDA speaks aloud: 'Yes, I can hear you. I am ready. What would you like me to do?'"},
    {"step_key": "test_2_open_chrome", "label": "Test 2 — Open Chrome", "prompt": "Open Chrome.", "expected": "Chrome launches, window verified, MARDA speaks: 'Chrome is open.'"},
    {"step_key": "test_3_google_search", "label": "Test 3 — Search Google", "prompt": "Search Google for wearable sensors used in gait analysis.", "expected": "Chrome opens Google search results and MARDA speaks: 'I have opened the search results.'"},
    {"step_key": "test_4_open_and_explain", "label": "Test 4 — Open & Explain Result", "prompt": "Open the most relevant research result and explain it.", "expected": "MARDA opens the top research result, reads actual page text, and speaks a grounded explanation."},
    {"step_key": "test_5_screenshot", "label": "Test 5 — Screenshot", "prompt": "Take a screenshot of my current screen and show it to me.", "expected": "Windows screenshot captured, saved, displayed in UI, and confirmed aloud."},
    {"step_key": "test_6_notepad_type", "label": "Test 6 — Notepad Typing", "prompt": "Open Notepad and type MARDA is now working through voice control.", "expected": "Notepad opens, types exact text (verified via WM_GETTEXT), and speaks confirmation."},
    {"step_key": "test_7_what_did_i_ask", "label": "Test 7 — Follow-up Memory", "prompt": "What did I ask you to do?", "expected": "MARDA answers aloud from real conversation history in this session."},
    {"step_key": "test_8a_minimize_chrome", "label": "Test 8a — Minimise Chrome", "prompt": "Minimise Chrome.", "expected": "Chrome minimises cleanly (IsIconic verified) and MARDA speaks confirmation."},
    {"step_key": "test_8b_restore_it", "label": "Test 8b — Restore It", "prompt": "Restore it.", "expected": "MARDA resolves 'it' -> Chrome, restores the window, and speaks confirmation."},
]


class PersonalAgentService:
    """Central command & planning orchestrator connecting Knowledge, Projects, Planner, Research, Desktop & Social."""

    def __init__(
        self,
        *,
        knowledge: KnowledgeLibraryService,
        projects: ProjectService,
        tasks: WorkspaceTasksService,
        events: CalendarEventsService,
        planner: PlannerService,
        routines: RoutineService,
        research: ResearchAndTrendsService,
        notifications: NotificationService,
        broker: PermissionBroker,
        desktop: DesktopAndVoiceService,
        settings: SettingsStore,
        social_hub: Any | None = None,
        windows_desktop: Any | None = None,
        voice_media: Any | None = None,
        database: Any | None = None,
        gemini_agent: Any | None = None,
    ) -> None:
        self._knowledge = knowledge
        self._projects = projects
        self._tasks = tasks
        self._events = events
        self._planner = planner
        self._routines = routines
        self._research = research
        self._notifications = notifications
        self._broker = broker
        self._desktop = desktop
        self._settings = settings
        self._social_hub = social_hub
        self._windows_desktop = windows_desktop
        self._voice_media = voice_media
        self._db = database
        self._gemini_agent = gemini_agent
        self._last_reply = ""
        self._last_notification_id = ""
        self._pending_offer = ""
        self._last_window_target = ""
        self._voice_history: list[dict[str, Any]] = []
        if social_hub is not None:
            broker.register("social.response.send", self._exec_social_reply)

    def has_live_gemini_agent(self) -> bool:
        if self._gemini_agent is None:
            return False
        if hasattr(self._gemini_agent, "is_configured"):
            return bool(self._gemini_agent.is_configured())
        return True

    @staticmethod
    def _strip_wake_prefix(message: str) -> str:
        raw = (message or "").strip()
        if not raw:
            return ""
        # Keep full phrase if user specifically asks "Hello MARDA, can you hear me?"
        low = raw.lower()
        if any(k in low for k in ("can you hear me", "are you there", "are you listening")):
            return raw
        if _WAKE_ONLY_RE.match(raw):
            return "__WAKE_ONLY__"
        stripped = _WAKE_PREFIX_RE.sub("", raw, count=1).strip()
        return stripped or raw

    @staticmethod
    def _normalize_spoken_command(message: str) -> str:
        stripped = PersonalAgentService._strip_wake_prefix(message)
        if stripped in {"", "__WAKE_ONLY__"}:
            return stripped
        # Preserve standalone greetings ("Hello", "Hello MARDA, can you hear me?") untouched
        low_s = stripped.lower().strip(".!?, ")
        if low_s in {"hello", "hi", "hey", "hello marda", "hi marda", "hey marda"} or "can you hear me" in low_s:
            return stripped
        norm = _POLITE_PREFIX_RE.sub("", stripped).strip()
        # Normalize common STT aliases cleanly without rewriting "current browser page"
        norm = re.sub(
            r"\b(open|launch|close|switch\s+to|focus|minimi[sz]e|maximi[sz]e|restore)\s+(?:the\s+)?(?:web\s+)?browser\b",
            r"\1 chrome",
            norm,
            flags=re.I,
        )
        norm = re.sub(r"\b(?:the\s+)?(?:north\s*part|note\s+pad)\b", "notepad", norm, flags=re.I)
        norm = re.sub(r"\b(open|launch|close|switch\s+to|focus|minimi[sz]e|maximi[sz]e|restore)\s+the\s+(chrome|notepad)\b", r"\1 \2", norm, flags=re.I)
        return norm or stripped

    @staticmethod
    def is_personal_command(message: str) -> bool:
        text = PersonalAgentService._normalize_spoken_command(message)
        if text == "__WAKE_ONLY__":
            return True
        lowered = text.lower().rstrip(".!? ")
        if not text:
            return False
        if _URL_RE.search(text) and any(k in lowered for k in ("inspect", "summari", "open", "save", "read", "check page")):
            return True
        if any(
            k in lowered
            for k in (
                "can you hear me", "what did i ask", "what did you just do",
                "take a screenshot", "capture screenshot", "show me the screenshot", "open the screenshot",
                "repeat the last screenshot", "last screenshot", "screenshot again",
                "search google for", "google search for", "most relevant research result", "most relevant result",
                "what applications are currently running", "what apps are running",
                "read the current browser page", "read current page", "read this page", "main findings",
                "open my camera", "take a picture", "close the camera", "check my microphone",
                "read your response aloud", "speak your response",
                "stop listening", "pause listening",
                "notification", "require a response", "task from this notification", "follow up on this message",
            )
        ):
            return True
        if re.match(
            r"^(?:open|launch|close|switch\s+to|focus|minimi[sz]e|restore|maximi[sz]e)\s+(?:(?:google\s+)?chrome|notepad|edge|calculator|calc|paint|mspaint|explorer|youtube|linkedin|it|that)\b",
            lowered,
        ):
            return True
        if re.match(r"^(?:find|open|search)\s+(?:my\s+)?[a-z0-9_\-\s]{2,40}\s+folder$", lowered):
            return True
        if "overdue" in lowered or "weekly review" in lowered or "morning briefing" in lowered or "daily review" in lowered:
            return True
        if "plan" in lowered and ("tomorrow" in lowered or "today" in lowered or "my work" in lowered):
            return True
        if ("allocate" in lowered and ("project" in lowered or "time" in lowered)) or "move" in lowered or "reschedule" in lowered:
            return True
        if lowered.startswith("remind me") or "remind me to" in lowered or "opportunit" in lowered:
            return True
        if ("direction" in lowered and "compare" in lowered) or "three promising research" in lowered:
            return True
        if "research" in lowered and any(w in lowered for w in ("analy", "relevant", "project", "development")):
            return True
        if any(k in lowered for k in ("project plan", "milestone plan", "convert these notes", "action plan", "coming month", "current commitments", "suggest priorities")):
            return True
        return False

    def _exec_social_reply(self, owner_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._social_hub is None:
            raise RuntimeError("Social Hub is unavailable.")
        sent = self._social_hub.send_approved_response(owner_id, str(payload["response_id"]), approve_now=True)
        if sent is None:
            raise ValueError("Response draft not found.")
        return {"response_id": sent["id"], "status": sent["status"], "external_reply_id": sent.get("external_reply_id", "")}

    def _record_voice_turn(
        self,
        owner_id: str,
        *,
        session_id: str,
        transcript: str,
        input_mode: str,
        result: dict[str, Any],
        spoken_text: str,
        error: str = "",
    ) -> dict[str, Any]:
        entry = {
            "id": str(uuid.uuid4()),
            "session_id": session_id,
            "transcript": transcript,
            "intent": str(result.get("intent") or ""),
            "tool": str(result.get("tool") or ""),
            "parameters": result.get("parameters") or {},
            "verified": bool(result.get("verified", True)),
            "reply": str(result.get("reply") or ""),
            "spoken_response": spoken_text,
            "error": error,
            "input_mode": input_mode,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self._voice_history.append(entry)
        if len(self._voice_history) > 50:
            self._voice_history = self._voice_history[-50:]

        if self._db is not None:
            try:
                exec_snapshot = {
                    k: v for k, v in (result.get("data") or {}).items()
                    if k in {"app", "pid", "hwnd", "title", "url", "filename", "path", "method", "result_count", "captcha_detected", "minimized", "typed_chars", "camera_active"}
                }
                with self._db.connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO voice_command_logs (
                            id, owner_id, session_id, transcript, intent, tool,
                            parameters_json, execution_result_json, verified,
                            spoken_response, error, input_mode
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            entry["id"],
                            owner_id,
                            session_id,
                            transcript[:2000],
                            entry["intent"][:120],
                            entry["tool"][:120],
                            json.dumps(entry["parameters"], default=str)[:4000],
                            json.dumps(exec_snapshot, default=str)[:4000],
                            1 if entry["verified"] else 0,
                            spoken_text[:1200],
                            error[:1000],
                            input_mode[:40],
                        ),
                    )
                    conn.commit()
            except Exception:  # noqa: BLE001
                pass
        return entry

    def list_voice_history(self, owner_id: str, limit: int = 30) -> list[dict[str, Any]]:
        if self._db is not None:
            try:
                with self._db.connect() as conn:
                    rows = conn.execute(
                        """
                        SELECT id, session_id, transcript, intent, tool, parameters_json,
                               execution_result_json, verified, spoken_response, error,
                               input_mode, created_at
                        FROM voice_command_logs
                        WHERE owner_id = ?
                        ORDER BY created_at DESC, rowid DESC
                        LIMIT ?
                        """,
                        (owner_id, max(1, min(limit, 100))),
                    ).fetchall()
                out: list[dict[str, Any]] = []
                for row in rows:
                    r = dict(row)
                    r["verified"] = bool(r["verified"])
                    try:
                        r["parameters"] = json.loads(r.pop("parameters_json") or "{}")
                    except ValueError:
                        r["parameters"] = {}
                    try:
                        r["execution_result"] = json.loads(r.pop("execution_result_json") or "{}")
                    except ValueError:
                        r["execution_result"] = {}
                    out.append(r)
                if out:
                    return out
            except Exception:  # noqa: BLE001
                pass
        return list(reversed(self._voice_history[-limit:]))

    def get_acceptance_checklist(self, owner_id: str) -> list[dict[str, Any]]:
        saved: dict[str, dict[str, Any]] = {}
        if self._db is not None:
            try:
                with self._db.connect() as conn:
                    rows = conn.execute(
                        """
                        SELECT step_key, status, transcript, tool, verified, spoken_response,
                               notes, evidence_url, updated_at
                        FROM voice_acceptance_runs
                        WHERE owner_id = ?
                        """,
                        (owner_id,),
                    ).fetchall()
                saved = {str(r["step_key"]): {**dict(r), "verified": bool(r["verified"])} for r in rows}
            except Exception:  # noqa: BLE001
                pass
        merged: list[dict[str, Any]] = []
        for idx, step in enumerate(VOICE_ACCEPTANCE_STEPS, 1):
            rec = saved.get(step["step_key"], {})
            merged.append(
                {
                    "index": idx,
                    "step_key": step["step_key"],
                    "label": step["label"],
                    "prompt": step["prompt"],
                    "expected": step["expected"],
                    "status": rec.get("status", "pending"),
                    "transcript": rec.get("transcript", ""),
                    "tool": rec.get("tool", ""),
                    "verified": rec.get("verified", False),
                    "spoken_response": rec.get("spoken_response", ""),
                    "notes": rec.get("notes", ""),
                    "evidence_url": rec.get("evidence_url", ""),
                    "updated_at": rec.get("updated_at", ""),
                }
            )
        return merged

    def record_acceptance_step(
        self,
        owner_id: str,
        step_key: str,
        *,
        status: str,
        transcript: str = "",
        tool: str = "",
        verified: bool = False,
        spoken_response: str = "",
        notes: str = "",
        evidence_url: str = "",
    ) -> dict[str, Any]:
        valid_keys = {s["step_key"] for s in VOICE_ACCEPTANCE_STEPS}
        if step_key not in valid_keys:
            raise ValueError(f"Unknown acceptance step key '{step_key}'.")
        if self._db is not None:
            with self._db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO voice_acceptance_runs (
                        id, owner_id, step_key, status, transcript, tool,
                        verified, spoken_response, notes, evidence_url, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(owner_id, step_key) DO UPDATE SET
                        status = excluded.status,
                        transcript = excluded.transcript,
                        tool = excluded.tool,
                        verified = excluded.verified,
                        spoken_response = excluded.spoken_response,
                        notes = excluded.notes,
                        evidence_url = excluded.evidence_url,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        str(uuid.uuid4()),
                        owner_id,
                        step_key,
                        status,
                        transcript[:2000],
                        tool[:120],
                        1 if verified else 0,
                        spoken_response[:1200],
                        notes[:2000],
                        evidence_url[:500],
                    ),
                )
                conn.commit()
        return next(s for s in self.get_acceptance_checklist(owner_id) if s["step_key"] == step_key)

    def record_playback_event(
        self,
        owner_id: str,
        log_id: str,
        *,
        playback_status: str,
        playback_engine: str,
        speaker_device: str = "",
        error: str = "",
    ) -> dict[str, Any]:
        logger.info(
            "voice.playback status=%s engine=%s speaker=%s log_id=%s error=%s",
            playback_status, playback_engine, speaker_device or "default", log_id, error[:160],
        )
        if self._db is not None and log_id:
            try:
                with self._db.connect() as conn:
                    if playback_status == "error" and error:
                        conn.execute(
                            "UPDATE voice_command_logs SET error = TRIM(error || ' [playback:' || ? || ']') WHERE id = ? AND owner_id = ?",
                            (error[:300], log_id, owner_id),
                        )
                    conn.commit()
            except Exception:  # noqa: BLE001
                pass
        return {
            "ok": playback_status != "error",
            "log_id": log_id,
            "playback_status": playback_status,
            "playback_engine": playback_engine,
            "speaker_device": speaker_device,
            "error": error,
        }

    def handle_voice_command(
        self,
        owner_id: str,
        transcript: str,
        *,
        speak_reply: bool = False,
        generate_audio: bool = True,
        server_playback: bool = False,
        wait_for_speech: bool = False,
        speaker_name: str = "",
        voice_name: str = "",
        mic_device: str = "",
        audio_duration: float = 0.0,
        input_mode: str = "voice",
        session_id: str = "default",
        conversation_id: str = "voice-default",
        defer_ui_speech: bool = False,
        interrupted_reply: str = "",
        camera_frame_base64: str = "",
        camera_mime_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        voice = self._desktop.voice_status()
        clean_raw = (transcript or "").strip()
        stripped = self._strip_wake_prefix(clean_raw)
        norm_stop = re.sub(r"[^a-z\s]", "", (stripped if stripped != "__WAKE_ONLY__" else clean_raw).lower()).strip()
        norm_stop = re.sub(r"^(?:please\s+)+|(?:\s+please)+$", "", norm_stop).strip()
        stop_phrases = {
            "stop",
            "stopped",
            "stop it",
            "stop talking",
            "stop speaking",
            "stop reading",
            "be quiet",
            "quiet",
            "silence",
            "shut up",
            "cancel",
            "enough",
        }
        raw_words = re.findall(r"[a-zA-Z0-9']+", clean_raw)
        is_single_word_junk = (
            input_mode in {"voice", "continuous_voice", "offline_stt", "offline_stt_wav"}
            and len(raw_words) == 1
            and not evaluate_transcript_quality(clean_raw, confidence=None, confidence_reported=False).get("accepted")
        )
        suppress_tts = False
        if norm_stop in stop_phrases:
            if self._voice_media is not None:
                self._voice_media.stop_speaking()
            res = self._finish_desktop_result(
                intent="stop_speaking",
                tool="voice.stop_speaking",
                parameters={"raw": clean_raw},
                verified=True,
                ui_action="stop_speaking",
                reply="Stopped speaking.",
            )
            suppress_tts = True
        elif not clean_raw or len(clean_raw.strip(".!?, ")) < 2 or is_single_word_junk:
            res = self._finish_desktop_result(
                intent="clarification_needed",
                tool="voice.clarify",
                parameters={"raw": clean_raw},
                verified=False,
                reply="Sorry, I didn't catch that clearly. Could you please repeat?",
            )
        elif stripped == "__WAKE_ONLY__" and self._gemini_agent is None:
            res = self._finish_desktop_result(
                intent="wake_ack",
                tool="voice.wake",
                parameters={},
                verified=True,
                reply="Yes, I can hear you. I am ready. What would you like me to do?",
            )
        else:
            conv_id = (conversation_id or session_id or "voice-default").strip()
            res = self.handle_command(
                owner_id,
                clean_raw,
                source="voice",
                conversation_id=conv_id,
                interrupted_reply=interrupted_reply,
                camera_frame_base64=camera_frame_base64,
                camera_mime_type=camera_mime_type,
            )
            if not res.get("handled"):
                reply = (
                    f"I heard '{clean_raw}', but I'm not sure which action to run. "
                    "You can ask me to open Chrome, search Google, open the top result and explain it, take a screenshot, "
                    "open Notepad, control Chrome windows, or manage your camera."
                )
                self._last_reply = reply
                res = {
                    **res,
                    "tool": res.get("tool") or "voice.clarify",
                    "verified": False,
                    "reply": reply,
                }

        ui_action = str(res.get("ui_action") or "")
        defer_speech = bool(defer_ui_speech and ui_action in {"camera_open", "camera_snapshot", "camera_close", "camera_analyze"})
        audio_info: dict[str, Any] = {"ok": False, "url": "", "deferred": defer_speech}
        spoken: dict[str, Any] = {"spoken": False, "deferred": defer_speech}
        spoken_text = ""

        if (
            (speak_reply or generate_audio)
            and not defer_speech
            and not suppress_tts
            and self._voice_media is not None
            and res.get("reply")
            and res.get("tool") != "voice.speak"
        ):
            spoken_text = sanitize_for_speech(str(res["reply"]), max_chars=420)
            if spoken_text:
                audio_info = self._voice_media.synthesize_wav(spoken_text, voice_name=voice_name)
                if speak_reply and server_playback:
                    spoken = self._voice_media.speak(
                        spoken_text,
                        wait=wait_for_speech,
                        speaker_name=speaker_name,
                        voice_name=voice_name,
                    )

        err_msg = "" if res.get("verified", True) else str(res.get("reply") or "")
        if spoken.get("error"):
            err_msg = (err_msg + " " + str(spoken["error"])).strip()
        recorded_spoken = spoken_text if (spoken.get("spoken") or audio_info.get("ok")) else ""
        log_entry = self._record_voice_turn(
            owner_id,
            session_id=session_id,
            transcript=clean_raw,
            input_mode=input_mode,
            result=res,
            spoken_text=recorded_spoken,
            error=err_msg,
        )
        logger.info(
            "voice.turn mode=%s mic=%s dur=%.2fs transcript=%r intent=%s tool=%s verified=%s tts_wav=%s tts_dur=%.2fs",
            input_mode, mic_device or "default", audio_duration, clean_raw[:160],
            res.get("intent"), res.get("tool"), res.get("verified"),
            audio_info.get("ok"), float(audio_info.get("duration_seconds") or 0.0),
        )
        return {
            **res,
            "heard": clean_raw,
            "transcript": clean_raw,
            "voice_status": voice["status"],
            "audio": audio_info,
            "spoken": spoken,
            "defer_speech": defer_speech,
            "log_id": log_entry["id"],
            "timestamp": log_entry["created_at"],
        }

    def _finish_desktop_result(
        self,
        *,
        intent: str,
        tool: str,
        parameters: dict[str, Any],
        reply: str,
        verified: bool = True,
        data: dict[str, Any] | None = None,
        proposals: list[dict[str, Any]] | None = None,
        media_url: str = "",
        ui_action: str = "",
    ) -> dict[str, Any]:
        self._last_reply = reply
        return {
            "handled": True,
            "intent": intent,
            "tool": tool,
            "parameters": parameters,
            "verified": verified,
            "reply": reply,
            "data": data or {},
            "proposals": proposals or [],
            "media_url": media_url,
            "ui_action": ui_action,
        }

    def _try_desktop_or_voice_command(self, owner_id: str, text: str) -> dict[str, Any] | None:
        wd = self._windows_desktop
        vm = self._voice_media
        clean = self._normalize_spoken_command(text).rstrip(".!? ")
        lowered = clean.lower()
        norm_phrase = re.sub(r"[^a-z0-9\s]", "", lowered).strip()

        if (
            norm_phrase in {"hello", "hi", "hey", "hello marda", "hi marda", "hey marda", "good morning", "good afternoon", "good evening"}
            or any(k in lowered for k in ("can you hear me", "are you there", "are you listening", "hello marda", "hello murder"))
        ):
            return self._finish_desktop_result(
                intent="greeting", tool="voice.greeting", parameters={},
                verified=True,
                reply="Yes, I can hear you. I am ready. What would you like me to do?",
            )

        if norm_phrase in {"thank you", "thanks", "thanks marda", "thank you marda"}:
            return self._finish_desktop_result(
                intent="greeting", tool="voice.greeting", parameters={},
                verified=True, reply="You're welcome. What would you like me to do next?",
            )

        if any(k in lowered for k in ("stop listening", "pause listening", "stop microphone listening")):
            return self._finish_desktop_result(
                intent="stop_listening", tool="voice.stop_listening", parameters={},
                verified=True, ui_action="stop_listening",
                reply="Stopped listening.",
            )

        if any(
            k in lowered
            for k in ("what did you just do", "what have you done", "what did you do", "what did i ask", "what did i just ask")
        ):
            history = [
                h for h in self.list_voice_history(owner_id, limit=12)
                if h.get("intent") not in {"voice_history", "clarification_needed"}
            ][:5]
            if not history:
                return self._finish_desktop_result(
                    intent="voice_history", tool="voice.history", parameters={},
                    verified=True, data={"items": []},
                    reply="You haven't executed any voice commands yet in this session.",
                )
            lines = []
            for h in history:
                status_txt = "verified" if h.get("verified") else "failed"
                lines.append(f"{h.get('tool') or h.get('intent')} ({status_txt}): {h.get('transcript')}")
            recap = "You asked me to run: " + "; ".join(lines) + "."
            return self._finish_desktop_result(
                intent="voice_history", tool="voice.history", parameters={"count": len(history)},
                verified=True, data={"items": history}, reply=recap,
            )

        # Audio / Camera explicit commands
        if "read your response aloud" in lowered or "speak your response" in lowered:
            if vm is None:
                return self._finish_desktop_result(
                    intent="speak_reply", tool="voice.speak", parameters={}, verified=False,
                    reply="Offline TTS service is unavailable.",
                )
            to_say = self._last_reply or "Hello, MARDA offline speech output is working."
            spoken = vm.speak(to_say, wait=False)
            return self._finish_desktop_result(
                intent="speak_reply", tool="voice.speak", parameters={"chars": len(to_say)},
                verified=bool(spoken.get("spoken")), data=spoken,
                reply=f"Speaking response aloud ({spoken.get('engine', 'tts')})." if spoken.get("spoken") else f"TTS failed: {spoken.get('error')}",
            )

        if "check my microphone" in lowered or "test microphone" in lowered or "test my microphone" in lowered:
            if vm is None:
                return None
            dev = vm.device_status()
            mics = dev["microphones"]
            stt_ok = dev["offline_stt"]["available"]
            return self._finish_desktop_result(
                intent="check_microphone", tool="voice.device_status", parameters={},
                verified=dev["offline_stt"]["wave_in_devices"] > 0, data=dev,
                reply=f"Microphone input: {', '.join(mics) or 'none detected'} (waveIn={dev['offline_stt']['wave_in_devices']}). Offline recognizer ready: {stt_ok}.",
            )

        if "open my camera" in lowered or "start camera" in lowered or "start the camera" in lowered or "camera preview" in lowered:
            state = vm.set_camera_state(active=True) if vm else {"camera_active": True}
            return self._finish_desktop_result(
                intent="camera_open", tool="camera.open", parameters={"active": True},
                verified=True, data=state, ui_action="camera_open",
                reply="Camera preview is open.",
            )

        if "take a picture" in lowered or "take a photo" in lowered or "capture snapshot" in lowered:
            return self._finish_desktop_result(
                intent="camera_snapshot", tool="camera.snapshot", parameters={},
                verified=True, ui_action="camera_snapshot",
                reply="Picture captured and saved.",
            )

        if "close the camera" in lowered or "stop the camera" in lowered or "stop camera" in lowered:
            state = vm.set_camera_state(active=False) if vm else {"camera_active": False}
            return self._finish_desktop_result(
                intent="camera_close", tool="camera.close", parameters={"active": False},
                verified=True, data=state, ui_action="camera_close",
                reply="Camera is closed and released.",
            )

        if wd is None:
            return None

        # Running applications
        if any(k in lowered for k in ("what applications are currently running", "what apps are running", "list running applications", "what apps are open")):
            wins = wd.list_running_applications()
            sample = ", ".join(f"{w['process']} ({w['title'][:40]})" for w in wins[:8])
            return self._finish_desktop_result(
                intent="list_applications", tool="desktop.list_windows", parameters={},
                verified=True, data={"windows": wins, "count": len(wins)},
                reply=f"Found {len(wins)} visible window(s): {sample}" if wins else "No visible top-level desktop windows were detected in the current session.",
            )

        # Show / repeat last screenshot
        if any(
            k in lowered
            for k in (
                "show me the screenshot", "open the screenshot", "repeat the last screenshot",
                "show the last screenshot", "show last screenshot", "show screenshot again",
            )
        ):
            shot = wd.last_screenshot()
            if shot is None:
                return self._finish_desktop_result(
                    intent="show_screenshot", tool="desktop.show_screenshot", parameters={},
                    verified=False, reply="No captured screenshot exists yet. Ask me to 'Take a screenshot' first.",
                )
            return self._finish_desktop_result(
                intent="show_screenshot", tool="desktop.show_screenshot", parameters={"filename": shot["filename"]},
                verified=True, data=shot, media_url=shot["url"], ui_action="show_screenshot",
                reply=f"Displaying latest screenshot {shot['filename']} saved at {shot['path']}.",
            )

        # Screenshot of window or screen
        shot_win_m = re.match(
            r"^(?:take|capture)\s+(?:a\s+)?screenshot(?:\s+of\s+(?:the\s+|my\s+)?(.+?))?(?:\s+and\s+(?:show|display)\s+it(?:\s+to\s+me)?)?$",
            lowered,
        )
        if shot_win_m:
            raw_target = (shot_win_m.group(1) or "").strip()
            screen_aliases = {
                "", "current screen", "my current screen", "my screen", "the screen",
                "screen", "full screen", "desktop", "current window",
            }
            target_win = None if raw_target in screen_aliases else raw_target
            try:
                shot = wd.capture_screenshot(window_target=target_win)
                return self._finish_desktop_result(
                    intent="take_screenshot", tool="desktop.screenshot",
                    parameters={"window_target": target_win or ""},
                    verified=True, data=shot, media_url=shot["url"], ui_action="show_screenshot",
                    reply=f"Screenshot saved to {shot['path']} ({shot['width']}x{shot['height']} pixels).",
                )
            except Exception as exc:  # noqa: BLE001
                return self._finish_desktop_result(
                    intent="take_screenshot", tool="desktop.screenshot",
                    parameters={"window_target": target_win or ""}, verified=False,
                    reply=f"Screenshot capture failed: {exc}",
                )

        # Save last read page to Knowledge Library
        if lowered in {"save that", "save this", "save this page", "save the page"}:
            last_page = wd.last_page_content()
            if not last_page or not last_page.get("url"):
                return self._finish_desktop_result(
                    intent="save_page", tool="knowledge.create_item", parameters={},
                    verified=False, reply="There is no recently read web page to save yet.",
                )
            saved = self._knowledge.create_item(
                owner_id,
                title=str(last_page.get("title") or last_page["url"])[:300],
                kind="article",
                content=str(last_page.get("content") or last_page.get("excerpt") or last_page.get("summary") or ""),
                summary=str(last_page.get("summary") or ""),
                url=str(last_page["url"]),
                origin="browser",
                on_duplicate="merge",
            )
            return self._finish_desktop_result(
                intent="save_page", tool="knowledge.create_item", parameters={"item_id": saved["id"]},
                verified=True, data=saved,
                reply=f"Saved '{saved['title']}' to your Knowledge Library.",
            )

        # Open relevant search result (or open + explain combined!)
        num_m = re.match(r"^(?:yes\s+)?open\s+(?:the\s+)?(?:result\s+)?(\d+)$", norm_phrase)
        wants_explain_too = any(k in lowered for k in ("explain", "read it", "summari", "summarize"))
        wants_search_result = bool(num_m) or any(
            k in lowered
            for k in (
                "most relevant research result", "most relevant result", "relevant research result",
                "first result", "top result", "open the research result", "relevant result",
            )
        ) or (self._pending_offer == "open_search_result" and norm_phrase in {"yes", "yes please", "open it", "open one", "yes open it", "sure"})
        if wants_search_result:
            idx = int(num_m.group(1)) if num_m else None
            res = wd.chrome_open_search_result(
                prefer_research=("research" in lowered or "relevant" in lowered),
                index=idx,
            )
            if not res.get("ok"):
                return self._finish_desktop_result(
                    intent="open_search_result", tool="chrome.open_search_result",
                    parameters={"index": idx}, verified=False, data=res,
                    reply=str(res.get("error") or "Could not open a search result."),
                )
            self._last_window_target = "chrome"
            if wants_explain_too:
                time.sleep(0.8)
                page = wd.chrome_read_current_page(self._desktop)
                findings = page.get("findings") or []
                body_desc = " ".join(findings[:3]) if findings else (page.get("summary") or "Opened the page, though full body text could not be extracted.")
                self._pending_offer = "save_page"
                return self._finish_desktop_result(
                    intent="open_and_explain_result", tool="chrome.open_and_explain",
                    parameters={"url": res["url"], "title": res["title"]},
                    verified=bool(res.get("verified")), data={"opened": res, "page": page},
                    reply=f"I opened '{res['title']}' and read it. {body_desc}",
                )
            self._pending_offer = "read_page"
            return self._finish_desktop_result(
                intent="open_search_result", tool="chrome.open_search_result",
                parameters={"url": res["url"], "title": res["title"]},
                verified=bool(res.get("verified")), data=res,
                reply=f"I've opened '{res['title']}' ({res['domain']}). Would you like me to read and summarise it?",
            )

        # Read and explain current browser page
        wants_read_page = any(
            k in lowered
            for k in (
                "read the current browser page", "read current page", "read this browser page",
                "read this page", "explain its main findings", "main findings", "summarise this page", "summarize this page",
                "read it", "explain it", "summarise it", "summarize it",
            )
        ) or (
            self._pending_offer == "read_page"
            and norm_phrase in {"yes", "yes please", "sure"}
        )
        if wants_read_page:
            page = wd.chrome_read_current_page(self._desktop)
            if not page.get("connected"):
                return self._finish_desktop_result(
                    intent="read_browser_page", tool="chrome.read_current_page", parameters={},
                    verified=False, data=page, reply=page.get("error", "Chrome DevTools is disconnected."),
                )
            findings = page.get("findings") or []
            body_desc = " ".join(findings[:3]) if findings else (page.get("summary") or "No readable text found.")
            self._pending_offer = "save_page"
            return self._finish_desktop_result(
                intent="read_browser_page", tool="chrome.read_current_page", parameters={"url": page.get("url", "")},
                verified=True, data=page,
                reply=f"From '{page.get('title')}' ({page.get('url')}): {body_desc}",
            )

        # Search Google (including "search about X on Chrome" natural speech)
        g_m = re.match(
            r"^(?:search\s+google\s+for|google\s+search\s+for|search\s+about|search\s+for|google)\s+(.+?)(?:\s+(?:on|in)\s+(?:google\s+)?chrome)?$",
            clean,
            flags=re.I,
        )
        if g_m and not lowered.endswith("folder"):
            query = g_m.group(1).strip()
            res = wd.chrome_google_search(query)
            self._last_window_target = "chrome"
            if res.get("captcha_detected"):
                self._pending_offer = ""
                return self._finish_desktop_result(
                    intent="google_search", tool="chrome.google_search", parameters={"query": query},
                    verified=False, data=res,
                    reply=f"I navigated Chrome to Google for '{query}', but Google is showing a verification check. Please complete it in Chrome.",
                )
            self._pending_offer = "open_search_result"
            cnt = int(res.get("result_count") or 0)
            msg = (
                f"I have opened the search results for '{query}' and found {cnt} results. Would you like me to open the most relevant one?"
                if cnt > 0
                else f"I have opened the search results in Chrome for '{query}'."
            )
            return self._finish_desktop_result(
                intent="google_search", tool="chrome.google_search", parameters={"query": query},
                verified=bool(res.get("ok")), data=res, reply=msg,
            )

        # Open YouTube / Open LinkedIn (navigation only; never posts)
        if re.match(r"^(?:open|launch)\s+youtube$", lowered):
            res = wd.chrome_open_url("https://www.youtube.com")
            return self._finish_desktop_result(
                intent="open_youtube", tool="chrome.open_url", parameters={"url": "https://www.youtube.com"},
                verified=bool(res.get("ok")), data=res, reply="Opened YouTube in Chrome.",
            )
        if re.match(r"^(?:open|launch)\s+linkedin$", lowered):
            res = wd.chrome_open_url("https://www.linkedin.com")
            return self._finish_desktop_result(
                intent="open_linkedin", tool="chrome.open_url", parameters={"url": "https://www.linkedin.com"},
                verified=bool(res.get("ok")), data=res, reply="Opened LinkedIn in Chrome (read-only navigation; nothing sent).",
            )

        # Open Notepad and type text
        notepad_type_m = re.match(
            r"^(?:open|launch)\s+notepad\s+and\s+(?:type|write)\s*[:\-]?\s*(.+)$",
            clean,
            flags=re.I,
        )
        if notepad_type_m:
            typed_text = notepad_type_m.group(1).strip()
            try:
                res = wd.open_notepad_and_type(typed_text)
                if res.get("verified"):
                    self._last_window_target = "notepad"
                reply_msg = (
                    f"Opened Notepad and typed: {res['text']}."
                    if res.get("verified")
                    else str(res.get("error") or "Notepad opened, but typing could not be verified.")
                )
                return self._finish_desktop_result(
                    intent="notepad_type", tool="desktop.notepad_type", parameters={"text": typed_text},
                    verified=bool(res.get("verified")), data=res, reply=reply_msg,
                )
            except Exception as exc:  # noqa: BLE001
                return self._finish_desktop_result(
                    intent="notepad_type", tool="desktop.notepad_type", parameters={"text": typed_text},
                    verified=False, reply=f"Notepad typing failed: {exc}",
                )

        # Find / Open folder
        find_m = re.match(r"^(?:find|search\s+for)\s+(?:my\s+)?(.+?)\s+folder$", clean, flags=re.I)
        if find_m:
            q = find_m.group(1).strip()
            hits = wd.search_files(q, folders_only=True, limit=10)
            return self._finish_desktop_result(
                intent="find_folder", tool="desktop.search_files", parameters={"query": q, "folders_only": True},
                verified=bool(hits), data={"matches": hits},
                reply=(
                    f"Found {len(hits)} matching folder(s): " + "; ".join(h["path"] for h in hits[:4])
                    if hits
                    else f"No folder matching '{q}' found inside permitted Desktop/Documents/Downloads/workspace folders."
                ),
            )

        open_dir_m = re.match(r"^open\s+(?:my\s+)?(.+?)\s+folder$", clean, flags=re.I)
        if open_dir_m:
            q = open_dir_m.group(1).strip()
            try:
                opened = wd.open_folder_or_file(q)
                return self._finish_desktop_result(
                    intent="open_folder", tool="desktop.open_folder", parameters={"query": q},
                    verified=True, data=opened, reply=f"Opened folder in Explorer: {opened['path']}",
                )
            except Exception as exc:  # noqa: BLE001
                return self._finish_desktop_result(
                    intent="open_folder", tool="desktop.open_folder", parameters={"query": q},
                    verified=False, reply=f"Could not open folder '{q}': {exc}",
                )

        # App launch & window controls
        open_app_m = re.match(r"^(?:open|launch)\s+(.+)$", clean, flags=re.I)
        if open_app_m and open_app_m.group(1).strip().lower() in {"chrome", "google chrome", "notepad", "edge", "microsoft edge", "calculator", "calc", "paint", "mspaint", "explorer", "file explorer"}:
            target = open_app_m.group(1).strip()
            res = wd.open_application(target)
            self._last_window_target = res["app"]
            if res["app"] == "chrome" and res.get("verified"):
                reply = "Chrome is open."
            elif res.get("verified"):
                reply = f"{res['app'].capitalize()} is open."
            else:
                reply = f"Launched {res['app']}, though its visible window handle could not yet be verified."
            return self._finish_desktop_result(
                intent="open_app", tool="desktop.open_app", parameters={"app": target},
                verified=bool(res.get("verified")), data=res, reply=reply,
            )

        close_app_m = re.match(r"^close\s+(.+)$", clean, flags=re.I)
        if close_app_m and not any(k in lowered for k in ("camera", "tab")):
            target = close_app_m.group(1).strip()
            if target.lower() in {"it", "that", "that window", "the window", "that app"} and self._last_window_target:
                target = self._last_window_target
            prop = wd.request_close_application(owner_id, target)
            return self._finish_desktop_result(
                intent="close_app_proposal", tool="desktop.app.close", parameters={"target": target},
                verified=True, proposals=[prop],
                reply=f"Prepared approval request to close '{target}'. Approve to execute.",
            )

        win_ctrl_m = re.match(r"^(switch\s+to|focus|minimi[sz]e|maximi[sz]e|restore)\s+(.+)$", clean, flags=re.I)
        if win_ctrl_m:
            verb = win_ctrl_m.group(1).strip().lower()
            raw_target = win_ctrl_m.group(2).strip()
            target = raw_target
            if raw_target.lower() in {"it", "that", "that window", "the window", "that app", "it again"}:
                if not self._last_window_target:
                    return self._finish_desktop_result(
                        intent="window_control", tool="desktop.window", parameters={"verb": verb, "target": raw_target},
                        verified=False, reply="Which window would you like me to control?",
                    )
                target = self._last_window_target
            try:
                if verb.startswith("min"):
                    res = wd.minimize_window(target)
                    action_word = "minimised"
                elif verb.startswith("max"):
                    res = wd.maximize_window(target)
                    action_word = "maximised"
                elif verb.startswith("rest"):
                    res = wd.restore_window(target)
                    action_word = "restored"
                else:
                    res = wd.focus_window(target)
                    action_word = "focused"
                self._last_window_target = target
                label = "Chrome" if "chrome" in target.lower() else res["title"]
                return self._finish_desktop_result(
                    intent="window_control", tool=f"desktop.window.{res['action']}", parameters={"target": target},
                    verified=bool(res.get("ok")), data=res,
                    reply=f"{label} has been {action_word}." if res.get("ok") else f"Window '{res['title']}' {res['action']} could not be verified.",
                )
            except Exception as exc:  # noqa: BLE001
                return self._finish_desktop_result(
                    intent="window_control", tool="desktop.window", parameters={"verb": verb, "target": target},
                    verified=False, reply=str(exc),
                )

        return None

    def _try_notification_command(self, owner_id: str, text: str) -> dict[str, Any] | None:
        clean = (text or "").strip().rstrip(".!? ")
        lowered = clean.lower()
        if not (
            "notification" in lowered
            or "require a response" in lowered
            or "follow up on this message" in lowered
        ):
            return None

        # 1. Create a task from active/latest notification
        if "create a task from this notification" in lowered or "task from notification" in lowered:
            target_id = self._last_notification_id
            if not target_id:
                latest = self._notifications.list(owner_id, limit=1)
                target_id = str(latest[0]["id"]) if latest else ""
            if not target_id:
                return self._finish_desktop_result(
                    intent="notification_to_task", tool="notifications.create_task", parameters={},
                    verified=False, reply="No notification is available yet to turn into a task.",
                )
            res = self._notifications.create_task_from_notification(owner_id, target_id, self._tasks)
            return self._finish_desktop_result(
                intent="notification_to_task", tool="notifications.create_task",
                parameters={"notification_id": target_id}, verified=True, data=res,
                reply=f"Created task '{res['task']['title']}' from [{res['notification'].get('source_app') or res['notification']['source']}]. Note: Windows notifications are alerts only; reply inside the originating app or Social Hub.",
            )

        # 2. Remind me to follow up on this message / notification
        if "remind me to follow up" in lowered:
            target_id = self._last_notification_id
            if not target_id:
                latest = self._notifications.list(owner_id, limit=1)
                target_id = str(latest[0]["id"]) if latest else ""
            if not target_id:
                return self._finish_desktop_result(
                    intent="notification_followup_reminder", tool="notifications.propose_reminder", parameters={},
                    verified=False, reply="No notification is selected or available yet.",
                )
            res = self._notifications.propose_reminder_from_notification(owner_id, target_id, self._planner)
            return self._finish_desktop_result(
                intent="notification_followup_reminder", tool="notifications.propose_reminder",
                parameters={"notification_id": target_id}, verified=True,
                data=res, proposals=[res["proposal"]],
                reply=f"Prepared follow-up reminder proposal: {res['proposal']['summary']}. Approve in Automation to activate.",
            )

        # 3. Summarize unread notifications
        if "unread" in lowered and ("summari" in lowered or "summary" in lowered):
            summary = self._notifications.summarize(owner_id, unread_only=True)
            if summary["highlights"]:
                self._last_notification_id = str(summary["highlights"][0]["id"])
            return self._finish_desktop_result(
                intent="notifications_summary", tool="notifications.summarize",
                parameters={"unread_only": True}, verified=True, data=summary,
                reply=summary["summary_text"],
            )

        # 4. Important notifications today
        if "important" in lowered and "today" in lowered:
            summary = self._notifications.summarize(owner_id, today_only=True)
            important = [
                n for n in self._notifications.list(owner_id, limit=100)
                if n.get("severity") in {"critical", "high"} or n.get("priority") in {"urgent", "high"}
            ][:8]
            if important:
                self._last_notification_id = str(important[0]["id"])
            lines = [f"- [{n.get('source_app') or n['source']}] {n['title']} ({n.get('severity') or n['priority']})" for n in important]
            return self._finish_desktop_result(
                intent="notifications_important_today", tool="notifications.list",
                parameters={"today_only": True, "important": True}, verified=True,
                data={"items": important, "summary": summary},
                reply=(f"Important notifications ({len(important)}):\n" + "\n".join(lines)) if lines else "No critical or high-priority notifications recorded today.",
            )

        # 5. Notifications requiring response
        if "require a response" in lowered or "need a response" in lowered:
            items = self._notifications.list(owner_id, requires_response=True, limit=15)
            if items:
                self._last_notification_id = str(items[0]["id"])
            lines = [f"- [{n.get('source_app') or n['source']}] {n['title']}: {n.get('ai_summary') or n['body'][:120]}" for n in items[:8]]
            return self._finish_desktop_result(
                intent="notifications_requires_response", tool="notifications.list",
                parameters={"requires_response": True}, verified=True, data={"items": items},
                reply=(
                    f"Found {len(items)} notification(s) that appear to need a response:\n" + "\n".join(lines)
                    + "\nNote: Windows notifications do not carry full conversation history or permit direct sending without supported connector + PermissionBroker approval."
                ) if lines else "No notifications currently flagged as requiring a response.",
            )

        # 6. Academic and research notifications
        if "academic" in lowered or "research" in lowered:
            work = self._notifications.list(owner_id, category="work_academic", limit=15)
            res_items = self._notifications.list(owner_id, category="research_publications", limit=15)
            merged = sorted([*work, *res_items], key=lambda i: str(i.get("received_at") or i["created_at"]), reverse=True)[:15]
            if merged:
                self._last_notification_id = str(merged[0]["id"])
            lines = [f"- [{n.get('source_app') or n['source']}] {n['title']}" for n in merged[:8]]
            return self._finish_desktop_result(
                intent="notifications_academic_research", tool="notifications.list",
                parameters={"categories": ["work_academic", "research_publications"]}, verified=True,
                data={"items": merged},
                reply=(f"Academic & research notifications ({len(merged)}):\n" + "\n".join(lines)) if lines else "No academic or research notifications found.",
            )

        # 7. Notifications from specific app ("Show notifications from Telegram")
        app_m = re.search(r"notifications?\s+from\s+([a-zA-Z0-9 ._\-]+)$", clean, flags=re.I)
        if app_m:
            app_query = app_m.group(1).strip()
            items = self._notifications.list(owner_id, source_app=app_query, limit=15)
            if items:
                self._last_notification_id = str(items[0]["id"])
            lines = [f"- {n['title']} ({n.get('severity') or n['priority']}): {str(n['body'])[:120]}" for n in items[:8]]
            return self._finish_desktop_result(
                intent="notifications_by_app", tool="notifications.list",
                parameters={"source_app": app_query}, verified=True, data={"items": items},
                reply=(f"Notifications from {app_query} ({len(items)}):\n" + "\n".join(lines)) if lines else f"No notifications recorded from '{app_query}'.",
            )

        # 8. Show latest notifications
        if "latest notifications" in lowered or "show my notifications" in lowered or "recent notifications" in lowered:
            items = self._notifications.list(owner_id, limit=10)
            if items:
                self._last_notification_id = str(items[0]["id"])
            lines = [f"- [{n.get('source_app') or n['source']}] {n['title']} ({n.get('severity') or n['priority']})" for n in items[:8]]
            return self._finish_desktop_result(
                intent="notifications_latest", tool="notifications.list",
                parameters={"limit": 10}, verified=True, data={"items": items},
                reply=(f"Latest notifications ({len(items)}):\n" + "\n".join(lines)) if lines else "No notifications found yet.",
            )

        return None

    def handle_command(
        self,
        owner_id: str,
        message: str,
        *,
        source: str = "assistant",
        conversation_id: str = "default",
        interrupted_reply: str = "",
        active_section: str = "",
        page_context: dict[str, Any] | None = None,
        camera_frame_base64: str = "",
        camera_mime_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        clean_msg = (message or "").strip()
        if not clean_msg:
            return {"handled": False, "intent": "empty", "reply": "Enter a command or question.", "data": {}, "proposals": []}
        text = self._strip_wake_prefix(clean_msg)
        lowered = text.lower()
        tz = self._settings.get(owner_id, "timezone")
        now = datetime.now(get_zone(tz))

        # Explicit mic-stop control should halt browser listening immediately.
        norm_stop = re.sub(r"[^a-z\s]", "", lowered).strip()
        if any(
            p in norm_stop
            for p in (
                "stop listening",
                "pause listening",
                "end conversation",
                "end voice conversation",
                "stop voice conversation",
                "stop conversation",
                "turn off microphone",
                "go to sleep",
            )
        ):
            return self._finish_desktop_result(
                intent="stop_listening",
                tool="voice.stop_listening",
                parameters={},
                verified=True,
                reply="Ending the voice conversation and turning off the microphone now.",
                ui_action="stop_listening",
            )

        # When Gemini central orchestrator is active, route ALL commands/conversations dynamically to Gemini.
        if self._gemini_agent is not None:
            try:
                res = self._gemini_agent.run(
                    owner_id,
                    clean_msg,
                    conversation_id=(conversation_id or "default").strip(),
                    channel=source or "assistant",
                    interrupted_reply=interrupted_reply,
                    active_section=active_section,
                    page_context=page_context,
                    camera_frame_base64=camera_frame_base64,
                    camera_mime_type=camera_mime_type,
                )
                self._last_reply = str(res.get("reply") or "")
                return res
            except (ProviderError, ProviderUnavailableError) as exc:
                err_reply = f"Gemini central agent could not complete your request: {exc}"
                self._last_reply = err_reply
                return {
                    "handled": True,
                    "intent": "gemini_error",
                    "tool": "gemini.agent",
                    "parameters": {},
                    "verified": False,
                    "reply": err_reply,
                    "data": {"orchestrator": "gemini", "error": str(exc)},
                    "proposals": [],
                    "media_url": "",
                    "ui_action": "",
                }

        if text == "__WAKE_ONLY__":
            return self._finish_desktop_result(
                intent="wake_ack", tool="voice.wake", parameters={}, verified=True,
                reply="Yes, I'm listening. What would you like me to do?",
            )

        notif_res = self._try_notification_command(owner_id, text)
        if notif_res is not None:
            return notif_res

        desktop_res = self._try_desktop_or_voice_command(owner_id, text)
        if desktop_res is not None:
            return desktop_res

        # 1. Chrome / URL inspection + knowledge save + follow-up task
        url_match = _URL_RE.search(text)
        if url_match and any(k in lowered for k in ("inspect", "summari", "open", "save", "read", "check page")):
            url = url_match.group(0).rstrip(".,)")
            try:
                inspected = self._desktop.inspect_url(
                    owner_id, url, save_to_knowledge=True, propose_followup=("follow" in lowered or "task" in lowered or source == "voice"),
                )
            except Exception as exc:  # noqa: BLE001
                return {"handled": True, "intent": "inspect_url", "reply": f"Could not inspect {url}: {exc}", "data": {"error": str(exc)}, "proposals": []}
            proposals = [inspected["proposal"]] if inspected.get("proposal") else []
            reply = f"Summarized '{inspected['title']}' and saved it to your Knowledge Library ({inspected['url']}).\nSummary: {inspected['summary']}"
            if inspected.get("project_suggestions"):
                reply += f"\nSuggested {len(inspected['project_suggestions'])} project link(s) for review."
            if proposals:
                reply += "\nPrepared a follow-up task proposal awaiting your approval."
            return {"handled": True, "intent": "inspect_url", "reply": reply, "data": inspected, "proposals": proposals}

        # 2. Overdue tasks
        if "overdue" in lowered:
            this_week = "week" in lowered
            items = self._planner.overdue(owner_id, this_week_only=this_week)
            reply = (
                f"Found {len(items)} overdue task(s)" + (" this week:\n" if this_week else ":\n")
                + "\n".join(f"- {t['title']} ({t['priority']}, {t['days_overdue']}d overdue)" for t in items[:10])
                if items else "You have no overdue tasks" + (" this week." if this_week else ".")
            )
            return {"handled": True, "intent": "overdue_tasks", "reply": reply, "data": {"tasks": items}, "proposals": []}

        # 3. Morning briefing / daily review / weekly review
        if any(k in lowered for k in ("weekly review", "morning briefing", "daily review")):
            kind = "weekly_review" if "weekly review" in lowered else ("morning_briefing" if "morning briefing" in lowered else "daily_review")
            run = self._routines.run_by_kind(owner_id, kind)
            return {
                "handled": True, "intent": kind,
                "reply": f"{run['name']} prepared using live tasks, calendar, projects, messages and saved knowledge.",
                "data": run["output"], "proposals": [],
            }

        # 4. Plan my work for today/tomorrow
        if "plan" in lowered and ("tomorrow" in lowered or "today" in lowered or "my work" in lowered):
            target = (now.date() + timedelta(days=1)) if "tomorrow" in lowered else now.date()
            plan = self._planner.plan_day(owner_id, target)
            proposals = [plan["proposal"]] if plan.get("proposal") else []
            return {"handled": True, "intent": "plan_day", "reply": plan["rationale"], "data": plan, "proposals": proposals}

        # 5. Allocate time to a project
        if "allocate" in lowered and ("project" in lowered or "time" in lowered):
            projects = self._tasks.list_projects(owner_id)
            if not projects:
                return {"handled": True, "intent": "allocate_time", "reply": "You have no active projects yet. Create one in Projects first.", "data": {}, "proposals": []}
            hours_m = re.search(r"(\d+(?:\.\d+)?)\s*h", lowered)
            hours = float(hours_m.group(1)) if hours_m else 3.0
            chosen = next((p for p in projects if str(p["name"]).lower() in lowered), None)
            if chosen is None:
                tokens = set(tokenize(text))
                chosen = max(projects, key=lambda p: len(tokens & set(tokenize(f"{p['name']} {p['description']}"))), default=projects[0])
            alloc = self._planner.allocate_time(owner_id, str(chosen["id"]), hours=hours)
            proposals = [alloc["proposal"]] if alloc.get("proposal") else []
            return {"handled": True, "intent": "allocate_time", "reply": alloc["rationale"], "data": alloc, "proposals": proposals}

        # 6. Move / reschedule a task
        if ("move" in lowered or "reschedule" in lowered) and ("task" in lowered or parse_when(text, now, tz)):
            when = parse_when(text, now, tz)
            if when is None:
                return {"handled": True, "intent": "reschedule_task", "reply": "Specify when to move the task (e.g. 'tomorrow', 'Friday', or '2026-12-10').", "data": {}, "proposals": []}
            tasks = [t for t in self._tasks.list_tasks(owner_id, limit=200) if t["status"] != "completed"]
            match = next((t for t in tasks if str(t["title"]).lower() in lowered), None)
            if match is None:
                tokens = set(tokenize(text)) - {"move", "task", "reschedule"}
                scored = sorted(((len(tokens & set(tokenize(t["title"]))), t) for t in tasks), key=lambda x: x[0], reverse=True)
                match = scored[0][1] if scored and scored[0][0] > 0 else (tasks[0] if len(tasks) == 1 else None)
            if match is None:
                return {"handled": True, "intent": "reschedule_task", "reply": "Could not tell which open task to move. Name part of its title.", "data": {}, "proposals": []}
            prop = self._planner.propose_reschedule(owner_id, str(match["id"]), when)
            return {"handled": True, "intent": "reschedule_task", "reply": f"Prepared a schedule change proposal: {prop['summary']}. Approve to apply.", "data": {"task": match}, "proposals": [prop]}

        # 7. Remind me to ...
        if lowered.startswith("remind me") or "remind me to" in lowered:
            when = parse_when(text, now, tz) or (now + timedelta(hours=2))
            body = re.sub(r"^.*?remind me\s+(to\s+)?", "", text, flags=re.I)
            body = re.sub(r"\b(today|tomorrow|next week|monday|tuesday|wednesday|thursday|friday|saturday|sunday|in \d+ \w+|at \d+(?::\d+)?\s*(?:am|pm)?)\b", "", body, flags=re.I).strip(" ,.") or text
            prop = self._planner.propose_reminder(owner_id, title=body[:180], when=when, requested_by=source)
            return {"handled": True, "intent": "create_reminder", "reply": f"Reminder proposal ready: {prop['summary']}. Approve to activate.", "data": {}, "proposals": [prop]}

        # 8. Research directions comparison (3 directions)
        if ("direction" in lowered and "compare" in lowered) or "three promising research" in lowered:
            proj = self._match_project(owner_id, text)
            res = self._research.compare_directions(owner_id, project_id=str(proj["id"]) if proj else None, topic=text if not proj else "")
            lines = [res["interpretation"]]
            for idx, d in enumerate(res["directions"], 1):
                lines.append(f"{idx}. {d['direction']} ({d['facts']['evidence_count']} item(s), {d['interpretation']['strength']}): {d['interpretation']['comparison_note']}")
            return {"handled": True, "intent": "compare_directions", "reply": "\n".join(lines), "data": res, "proposals": []}

        # 9. Analyse new research developments relevant to project
        if "research" in lowered and any(w in lowered for w in ("analy", "relevant", "project", "development")):
            proj = self._match_project(owner_id, text)
            items = self._knowledge.list_items(owner_id, kind="paper", limit=20) or self._knowledge.list_items(owner_id, limit=20)
            trends = self._research.analyze_trends(owner_id, window_days=30)
            suggested = self._projects.list_suggested_links(owner_id)
            if proj and items:
                for it in items[:10]:
                    self._projects.suggest_links_for_item(owner_id, it["id"])
                suggested = self._projects.list_suggested_links(owner_id)
            reply = (
                f"Analyzed {trends['facts']['total_sources_analyzed']} recent item(s) against your project"
                + (f" '{proj['name']}'" if proj else "s")
                + f". {trends['interpretation']['overview']} {len(suggested)} explained relevance suggestion(s) are ready for review."
            )
            return {"handled": True, "intent": "analyze_research", "reply": reply, "data": {"trends": trends, "suggestions": suggested}, "proposals": []}

        # 10. Opportunities in communities
        if "opportunit" in lowered:
            trends = self._research.analyze_trends(owner_id, window_days=30)
            opp_signals = [s for s in trends["signals"] if "opportunit" in s["category"] or "problem" in s["category"]]
            opp_items = self._knowledge.list_items(owner_id, kind="opportunity", limit=20)
            reply = f"Found {len(opp_items)} saved opportunity item(s) and {len(opp_signals)} community/industry opportunity cluster(s)."
            return {"handled": True, "intent": "find_opportunities", "reply": reply, "data": {"signals": opp_signals, "items": opp_items}, "proposals": []}

        # 11. Convert notes or idea into a project / milestone plan
        if ("project plan" in lowered or "milestone plan" in lowered or "convert these notes" in lowered):
            notes = self._knowledge.list_items(owner_id, limit=10)
            idea_match = re.search(r"idea[:\-]\s*(.+)$", text, re.I)
            plan_title = (idea_match.group(1).strip()[:120] if idea_match else (notes[0]["title"][:120] if notes else "New Action Plan"))
            milestones = [
                {"title": "1. Research & Feasibility Verification"},
                {"title": "2. Prototype / Core Deliverable"},
                {"title": "3. Validation & Review"},
            ]
            tasks = [
                {"title": f"Review baseline notes for {plan_title[:60]}", "milestone": milestones[0]["title"], "priority": "high"},
                {"title": f"Draft architecture/design for {plan_title[:60]}", "milestone": milestones[1]["title"], "priority": "normal"},
                {"title": f"Verify criteria and risks for {plan_title[:60]}", "milestone": milestones[2]["title"], "priority": "normal"},
            ]
            prop = self._broker.request(
                owner_id,
                action_type="project.create",
                summary=f"Create project '{plan_title}' with 3 milestones and 3 tasks",
                payload={"name": plan_title, "description": f"Generated from: {text[:300]}", "goals": ["Verify feasibility", "Deliver validated milestone"], "milestones": milestones, "tasks": tasks},
                risk="medium",
                requested_by=source,
            )
            return {
                "handled": True, "intent": "plan_to_project",
                "reply": f"Prepared a milestone project plan proposal for '{plan_title}' grounded in {len(notes)} saved knowledge item(s). Review and approve to create it.",
                "data": {"milestones": milestones, "tasks": tasks, "notes_referenced": len(notes)},
                "proposals": [prop],
            }

        # 12. Action plan for coming month / review current commitments and priorities
        if any(k in lowered for k in ("action plan", "coming month", "current commitments", "suggest priorities")):
            projects = self._projects.list_projects(owner_id)
            overdue = self._planner.overdue(owner_id)
            open_tasks = [t for t in self._tasks.list_tasks(owner_id, limit=200) if t["status"] != "completed"]
            month_cal = self._planner.month_calendar(owner_id, now.year, now.month)
            prioritized = sorted(open_tasks, key=lambda t: (0 if t["priority"] == "high" else 1, t["due_at"] or "9999"))[:8]
            reply = (
                f"Commitment review: {len(projects)} active project(s), {len(open_tasks)} open task(s) ({len(overdue)} overdue), "
                f"and {len(month_cal['events'])} calendar commitment(s) this month. "
                + ("Top priority: " + prioritized[0]["title"] if prioritized else "No open tasks queued.")
            )
            return {
                "handled": True, "intent": "commitments_review", "reply": reply,
                "data": {"projects": len(projects), "overdue": overdue, "prioritized_tasks": prioritized, "calendar_events": len(month_cal["events"])},
                "proposals": [],
            }

        return {"handled": False, "intent": "general_chat", "reply": "", "data": {}, "proposals": []}

    def _match_project(self, owner_id: str, text: str) -> dict[str, Any] | None:
        projects = self._tasks.list_projects(owner_id)
        if not projects:
            return None
        lowered = text.lower()
        for p in projects:
            if str(p["name"]).lower() in lowered:
                return p
        tokens = set(tokenize(text))
        best = max(projects, key=lambda p: len(tokens & set(tokenize(f"{p['name']} {p['description']}"))))
        return best if (tokens & set(tokenize(f"{best['name']} {best['description']}"))) else projects[0]
