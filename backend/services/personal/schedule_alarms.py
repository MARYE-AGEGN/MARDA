from __future__ import annotations

import array
import io
import logging
import math
import os
import sqlite3
import wave
from datetime import datetime, time, timedelta, timezone
from typing import Any
from uuid import uuid4

from backend.application.events import EventBroker
from backend.application.reminders import ReminderService
from backend.database.connection import DatabaseService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.settings_store import ALARM_SOUNDS, SettingsStore
from backend.services.personal.timeutil import get_zone
from backend.services.personal.voice_media import sanitize_for_speech

logger = logging.getLogger(__name__)

FIRE_WINDOW_SECONDS = 180
_RING_PATTERNS: dict[str, list[tuple[float, float, float]]] = {
    # (frequency_hz, duration_sec, amplitude_0_to_1) ; 0.0 freq = short rest
    "chime": [
        (523.25, 0.16, 0.42),
        (659.25, 0.16, 0.45),
        (783.99, 0.24, 0.48),
        (0.0, 0.06, 0.0),
        (1046.50, 0.34, 0.44),
    ],
    "bell": [
        (880.0, 0.22, 0.50),
        (0.0, 0.06, 0.0),
        (880.0, 0.22, 0.50),
        (0.0, 0.06, 0.0),
        (1174.66, 0.38, 0.46),
    ],
    "digital": [
        (987.77, 0.11, 0.46),
        (0.0, 0.05, 0.0),
        (987.77, 0.11, 0.46),
        (0.0, 0.05, 0.0),
        (1318.51, 0.16, 0.48),
        (0.0, 0.08, 0.0),
        (987.77, 0.11, 0.46),
        (0.0, 0.05, 0.0),
        (1318.51, 0.20, 0.48),
    ],
    "gentle": [
        (392.00, 0.26, 0.34),
        (493.88, 0.28, 0.36),
        (587.33, 0.36, 0.38),
    ],
}


def generate_alarm_wav_bytes(sound: str = "chime", *, sample_rate: int = 22050) -> bytes:
    """Synthesize a clean 16-bit mono PCM WAV ringtone in pure Python."""
    key = (sound or "chime").strip().lower()
    if key == "silent":
        return b""
    pattern = _RING_PATTERNS.get(key) or _RING_PATTERNS["chime"]
    samples = array.array("h")
    fade_samples = max(1, int(sample_rate * 0.015))

    for freq, dur, amp in pattern:
        count = max(1, int(sample_rate * dur))
        if freq <= 0.0 or amp <= 0.0:
            samples.extend([0] * count)
            continue
        for idx in range(count):
            t = idx / sample_rate
            env = 1.0
            if idx < fade_samples:
                env = idx / fade_samples
            elif idx > count - fade_samples:
                env = max(0.0, (count - idx) / fade_samples)
            # Warm fundamental + subtle octave harmonic
            tone = math.sin(2.0 * math.pi * freq * t) + 0.22 * math.sin(4.0 * math.pi * freq * t)
            val = int(max(-32767, min(32767, tone * amp * env * 22000)))
            samples.append(val)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def play_desktop_ring(sound: str = "chime") -> bool:
    """Play an asynchronous Windows chime without blocking the scheduler loop."""
    if os.name != "nt" or os.getenv("PYTEST_CURRENT_TEST"):
        return False
    wav = generate_alarm_wav_bytes(sound)
    if not wav:
        return False
    try:
        import winsound

        winsound.PlaySound(wav, winsound.SND_MEMORY | winsound.SND_ASYNC)
        return True
    except Exception:  # noqa: BLE001
        logger.debug("Desktop ring playback unavailable.", exc_info=True)
        return False


def stop_desktop_ring() -> bool:
    """Stop any currently playing Windows async ringtone."""
    if os.name != "nt" or os.getenv("PYTEST_CURRENT_TEST"):
        return True
    try:
        import winsound

        winsound.PlaySound(None, 0)
        return True
    except Exception:  # noqa: BLE001
        return False


def _parse_hhmm(raw: str | None, fallback: time) -> time:
    try:
        h, m = str(raw or "").strip().split(":")
        return time(int(h), int(m))
    except (ValueError, AttributeError):
        return fallback


def _parse_schedule_dt(raw: str | None, *, tz_name: str, date_only_hhmm: str = "18:00") -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            d = datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            return None
        zone = get_zone(tz_name)
        hhmm = _parse_hhmm(date_only_hhmm, time(18, 0))
        return datetime.combine(d, hhmm, tzinfo=zone).astimezone(timezone.utc)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _mins_left(delta_seconds: float) -> int:
    return max(1, math.ceil(delta_seconds / 60.0))


class ScheduleAlarmService:
    """Real-time alarm & notification ring detector for planned blocks, tasks, projects, milestones, and reminders."""

    def __init__(
        self,
        database: DatabaseService,
        notifications: NotificationService,
        settings: SettingsStore,
        event_broker: EventBroker,
        *,
        reminders: ReminderService | None = None,
        voice_media: Any | None = None,
    ) -> None:
        self._db = database
        self._notifications = notifications
        self._settings = settings
        self._events = event_broker
        self._reminders = reminders
        self._voice_media = voice_media

    def _collect_due_candidates(self, owner_id: str, moment: datetime, cfg: dict[str, Any]) -> list[dict[str, Any]]:
        lead_min = int(cfg["ending_lead_minutes"])
        lead_sec = float(lead_min * 60)
        tz_name = self._settings.get(owner_id, "timezone") or "UTC"
        work_end = self._settings.get(owner_id, "work_end") or "18:00"
        candidates: list[dict[str, Any]] = []

        with self._db.connect() as connection:
            events = connection.execute(
                """
                SELECT id, title, description, starts_at, ends_at
                FROM workspace_calendar_events
                WHERE owner_id = ?
                """,
                (owner_id,),
            ).fetchall()

            tasks = connection.execute(
                """
                SELECT id, title, description, priority, status, started_at, due_at, project_id
                FROM workspace_tasks
                WHERE owner_id = ? AND status != 'completed'
                """,
                (owner_id,),
            ).fetchall()

            projects = connection.execute(
                """
                SELECT id, name, description, priority, deadline_at, stage
                FROM workspace_projects
                WHERE owner_id = ? AND status = 'active' AND stage != 'completed' AND deadline_at IS NOT NULL
                """,
                (owner_id,),
            ).fetchall()

            milestones = connection.execute(
                """
                SELECT m.id, m.title, m.description, m.due_at, m.project_id, p.name AS project_name
                FROM project_milestones m
                JOIN workspace_projects p ON p.id = m.project_id
                WHERE m.owner_id = ? AND m.status = 'open' AND p.status = 'active' AND m.due_at IS NOT NULL
                """,
                (owner_id,),
            ).fetchall()

        # 1. Planned focus blocks & calendar events (begin + ending_soon)
        for ev in events:
            starts_dt = _parse_schedule_dt(ev["starts_at"], tz_name=tz_name, date_only_hhmm=work_end)
            ends_dt = _parse_schedule_dt(ev["ends_at"], tz_name=tz_name, date_only_hhmm=work_end)
            if starts_dt is None or ends_dt is None or ends_dt <= starts_dt:
                continue
            elapsed_start = (moment - starts_dt).total_seconds()
            if 0.0 <= elapsed_start <= FIRE_WINDOW_SECONDS:
                candidates.append(
                    {
                        "item_type": "planned_event",
                        "item_id": str(ev["id"]),
                        "item_title": str(ev["title"]),
                        "phase": "begin",
                        "section": "planner",
                        "category": "calendar_meetings",
                        "priority": "high",
                        "title": f"Starting now: {ev['title']}",
                        "body": str(ev["description"] or f"Scheduled block starts at {ev['starts_at']}."),
                        "starts_at": str(ev["starts_at"]),
                        "ends_at": str(ev["ends_at"]),
                        "due_at": None,
                        "minutes_remaining": max(1, math.ceil((ends_dt - moment).total_seconds() / 60.0)),
                        "event_key": f"alarm:event_start:{ev['id']}:{ev['starts_at']}",
                    }
                )
            remaining = (ends_dt - moment).total_seconds()
            duration_sec = (ends_dt - starts_dt).total_seconds()
            effective_lead = lead_sec if duration_sec > lead_sec else (duration_sec * 0.5 if duration_sec >= 120.0 else 0.0)
            if effective_lead > 0.0 and starts_dt < moment < ends_dt and elapsed_start >= 30.0 and 0.0 < remaining <= effective_lead:
                mins_left = _mins_left(remaining)
                candidates.append(
                    {
                        "item_type": "planned_event",
                        "item_id": str(ev["id"]),
                        "item_title": str(ev["title"]),
                        "phase": "ending_soon",
                        "section": "planner",
                        "category": "calendar_meetings",
                        "priority": "high",
                        "title": f"Ending in {mins_left}m: {ev['title']}",
                        "body": str(ev["description"] or f"Scheduled block ends at {ev['ends_at']}."),
                        "starts_at": str(ev["starts_at"]),
                        "ends_at": str(ev["ends_at"]),
                        "due_at": None,
                        "minutes_remaining": mins_left,
                        "event_key": f"alarm:event_ending_soon:{ev['id']}:{ev['ends_at']}:{lead_min}",
                    }
                )

        # 2. Workspace tasks (started_at begin + due_at ending_soon / due)
        for task in tasks:
            started_dt = _parse_schedule_dt(task["started_at"], tz_name=tz_name, date_only_hhmm=work_end)
            if started_dt is not None:
                elapsed_task = (moment - started_dt).total_seconds()
                if 0.0 <= elapsed_task <= FIRE_WINDOW_SECONDS:
                    candidates.append(
                        {
                            "item_type": "task",
                            "item_id": str(task["id"]),
                            "item_title": str(task["title"]),
                            "phase": "begin",
                            "section": "tasks",
                            "category": "reminders_tasks",
                            "priority": "high",
                            "title": f"Task starting now: {task['title']}",
                            "body": str(task["description"] or "Scheduled task start time reached."),
                            "starts_at": str(task["started_at"]),
                            "ends_at": None,
                            "due_at": task["due_at"],
                            "minutes_remaining": None,
                            "event_key": f"alarm:task_start:{task['id']}:{task['started_at']}",
                        }
                    )
            due_dt = _parse_schedule_dt(task["due_at"], tz_name=tz_name, date_only_hhmm=work_end)
            if due_dt is not None:
                remaining = (due_dt - moment).total_seconds()
                if 0.0 < remaining <= lead_sec:
                    mins_left = _mins_left(remaining)
                    candidates.append(
                        {
                            "item_type": "task",
                            "item_id": str(task["id"]),
                            "item_title": str(task["title"]),
                            "phase": "ending_soon",
                            "section": "tasks",
                            "category": "reminders_tasks",
                            "priority": "high",
                            "title": f"Task due in {mins_left}m: {task['title']}",
                            "body": str(task["description"] or f"Task deadline at {task['due_at']}."),
                            "starts_at": task["started_at"],
                            "ends_at": None,
                            "due_at": str(task["due_at"]),
                            "minutes_remaining": mins_left,
                            "event_key": f"alarm:task_ending_soon:{task['id']}:{task['due_at']}:{lead_min}",
                        }
                    )
                elif 0.0 <= -remaining <= FIRE_WINDOW_SECONDS:
                    candidates.append(
                        {
                            "item_type": "task",
                            "item_id": str(task["id"]),
                            "item_title": str(task["title"]),
                            "phase": "due",
                            "section": "tasks",
                            "category": "reminders_tasks",
                            "priority": "urgent",
                            "title": f"Task deadline reached: {task['title']}",
                            "body": str(task["description"] or f"Task due at {task['due_at']}."),
                            "starts_at": task["started_at"],
                            "ends_at": None,
                            "due_at": str(task["due_at"]),
                            "minutes_remaining": 0,
                            "event_key": f"alarm:task_due:{task['id']}:{task['due_at']}",
                        }
                    )

        # 3. Projects (deadline_at ending_soon / due)
        for proj in projects:
            deadline_dt = _parse_schedule_dt(proj["deadline_at"], tz_name=tz_name, date_only_hhmm=work_end)
            if deadline_dt is None:
                continue
            remaining = (deadline_dt - moment).total_seconds()
            if 0.0 < remaining <= lead_sec:
                mins_left = _mins_left(remaining)
                candidates.append(
                    {
                        "item_type": "project",
                        "item_id": str(proj["id"]),
                        "item_title": str(proj["name"]),
                        "phase": "ending_soon",
                        "section": "projects",
                        "category": "reminders_tasks",
                        "priority": "high",
                        "title": f"Project deadline in {mins_left}m: {proj['name']}",
                        "body": str(proj["description"] or f"Project deadline at {proj['deadline_at']}."),
                        "starts_at": None,
                        "ends_at": None,
                        "due_at": str(proj["deadline_at"]),
                        "minutes_remaining": mins_left,
                        "event_key": f"alarm:project_ending_soon:{proj['id']}:{proj['deadline_at']}:{lead_min}",
                    }
                )
            elif 0.0 <= -remaining <= FIRE_WINDOW_SECONDS:
                candidates.append(
                    {
                        "item_type": "project",
                        "item_id": str(proj["id"]),
                        "item_title": str(proj["name"]),
                        "phase": "due",
                        "section": "projects",
                        "category": "reminders_tasks",
                        "priority": "urgent",
                        "title": f"Project deadline reached: {proj['name']}",
                        "body": str(proj["description"] or f"Project deadline reached ({proj['deadline_at']})."),
                        "starts_at": None,
                        "ends_at": None,
                        "due_at": str(proj["deadline_at"]),
                        "minutes_remaining": 0,
                        "event_key": f"alarm:project_due:{proj['id']}:{proj['deadline_at']}",
                    }
                )

        # 4. Project milestones (due_at ending_soon / due)
        for ms in milestones:
            due_dt = _parse_schedule_dt(ms["due_at"], tz_name=tz_name, date_only_hhmm=work_end)
            if due_dt is None:
                continue
            remaining = (due_dt - moment).total_seconds()
            if 0.0 < remaining <= lead_sec:
                mins_left = _mins_left(remaining)
                candidates.append(
                    {
                        "item_type": "milestone",
                        "item_id": str(ms["id"]),
                        "item_title": str(ms["title"]),
                        "phase": "ending_soon",
                        "section": "projects",
                        "category": "reminders_tasks",
                        "priority": "high",
                        "title": f"Milestone due in {mins_left}m: {ms['title']}",
                        "body": str(ms["description"] or f"Project '{ms['project_name']}' milestone due at {ms['due_at']}."),
                        "starts_at": None,
                        "ends_at": None,
                        "due_at": str(ms["due_at"]),
                        "minutes_remaining": mins_left,
                        "event_key": f"alarm:milestone_ending_soon:{ms['id']}:{ms['due_at']}:{lead_min}",
                    }
                )
            elif 0.0 <= -remaining <= FIRE_WINDOW_SECONDS:
                candidates.append(
                    {
                        "item_type": "milestone",
                        "item_id": str(ms["id"]),
                        "item_title": str(ms["title"]),
                        "phase": "due",
                        "section": "projects",
                        "category": "reminders_tasks",
                        "priority": "urgent",
                        "title": f"Milestone deadline reached: {ms['title']}",
                        "body": str(ms["description"] or f"Project '{ms['project_name']}' milestone due now."),
                        "starts_at": None,
                        "ends_at": None,
                        "due_at": str(ms["due_at"]),
                        "minutes_remaining": 0,
                        "event_key": f"alarm:milestone_due:{ms['id']}:{ms['due_at']}",
                    }
                )

        return candidates

    def _emit_ring_audio_and_voice(self, cfg: dict[str, Any], summary_title: str) -> None:
        if cfg["desktop_beep"] and cfg["sound"] != "silent":
            play_desktop_ring(cfg["sound"])
        if cfg["voice_announce"] and self._voice_media is not None and not os.getenv("PYTEST_CURRENT_TEST"):
            try:
                spoken = sanitize_for_speech(summary_title, max_chars=220)
                if spoken:
                    self._voice_media.speak(spoken, wait=False)
            except Exception:  # noqa: BLE001
                logger.debug("Optional alarm voice announcement skipped.", exc_info=True)

    def check_due_alarms(self, owner_id: str, *, now: datetime | None = None) -> list[dict[str, Any]]:
        cfg = self._settings.alarm_config(owner_id)
        if not cfg["enabled"]:
            return []
        moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        candidates = self._collect_due_candidates(owner_id, moment, cfg)
        fired: list[dict[str, Any]] = []

        for item in candidates:
            notif, created = self._notifications.publish(
                owner_id,
                source="schedule_alarm",
                category=item["category"],
                priority=item["priority"],
                title=item["title"],
                body=item["body"],
                reference_type=item["item_type"],
                reference_id=item["item_id"],
                event_key=item["event_key"],
                source_app="MARDA Schedule",
            )
            if not created:
                continue
            payload = {
                "alarm_id": str(uuid4()),
                "notification_id": str(notif.get("id") or ""),
                "item_type": item["item_type"],
                "item_id": item["item_id"],
                "item_title": item["item_title"],
                "phase": item["phase"],
                "title": item["title"],
                "body": item["body"],
                "starts_at": item["starts_at"],
                "ends_at": item["ends_at"],
                "due_at": item["due_at"],
                "minutes_remaining": item["minutes_remaining"],
                "section": item["section"],
                "sound": cfg["sound"],
                "ring_repeat": cfg["ring_repeat"],
                "voice_announce": cfg["voice_announce"],
                "fired_at": moment.isoformat(),
            }
            self._events.publish_all("schedule.alarm", payload)
            fired.append(payload)

        if fired:
            self._emit_ring_audio_and_voice(cfg, fired[0]["title"])
        return fired

    def ring_for_reminder(self, owner_id: str, reminder: dict[str, Any]) -> None:
        """Play desktop ring / optional voice announcement when UnifiedScheduler fires a due reminder."""
        cfg = self._settings.alarm_config(owner_id)
        if not cfg["enabled"]:
            return
        title = f"Reminder: {reminder.get('title') or 'Scheduled reminder'}"
        self._emit_ring_audio_and_voice(cfg, title)

    def upcoming_alarms(
        self,
        owner_id: str,
        *,
        within_minutes: int = 180,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        cfg = self._settings.alarm_config(owner_id)
        moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        horizon = moment + timedelta(minutes=max(5, min(1440, int(within_minutes))))
        lead_min = int(cfg["ending_lead_minutes"])
        lead_delta = timedelta(minutes=lead_min)
        tz_name = self._settings.get(owner_id, "timezone") or "UTC"
        work_end = self._settings.get(owner_id, "work_end") or "18:00"
        out: list[dict[str, Any]] = []

        with self._db.connect() as connection:
            events = connection.execute(
                "SELECT id, title, starts_at, ends_at FROM workspace_calendar_events WHERE owner_id = ?",
                (owner_id,),
            ).fetchall()
            tasks = connection.execute(
                "SELECT id, title, started_at, due_at FROM workspace_tasks WHERE owner_id = ? AND status != 'completed'",
                (owner_id,),
            ).fetchall()
            projects = connection.execute(
                "SELECT id, name, deadline_at FROM workspace_projects WHERE owner_id = ? AND status = 'active' AND stage != 'completed' AND deadline_at IS NOT NULL",
                (owner_id,),
            ).fetchall()
            milestones = connection.execute(
                "SELECT m.id, m.title, m.due_at FROM project_milestones m JOIN workspace_projects p ON p.id = m.project_id WHERE m.owner_id = ? AND m.status = 'open' AND p.status = 'active' AND m.due_at IS NOT NULL",
                (owner_id,),
            ).fetchall()
            reminders = connection.execute(
                "SELECT id, title, scheduled_at, snoozed_until FROM workspace_reminders WHERE owner_id = ? AND status = 'scheduled'",
                (owner_id,),
            ).fetchall()

        def _push(item_type: str, item_id: str, item_title: str, phase: str, trigger_at: datetime, section: str) -> None:
            if moment < trigger_at <= horizon:
                out.append(
                    {
                        "item_type": item_type,
                        "item_id": item_id,
                        "item_title": item_title,
                        "phase": phase,
                        "trigger_at": trigger_at.isoformat(),
                        "in_minutes": _mins_left((trigger_at - moment).total_seconds()),
                        "section": section,
                    }
                )

        for ev in events:
            s = _parse_schedule_dt(ev["starts_at"], tz_name=tz_name, date_only_hhmm=work_end)
            e = _parse_schedule_dt(ev["ends_at"], tz_name=tz_name, date_only_hhmm=work_end)
            if s is None or e is None:
                continue
            _push("planned_event", str(ev["id"]), str(ev["title"]), "begin", s, "planner")
            if e - s > lead_delta:
                _push("planned_event", str(ev["id"]), str(ev["title"]), "ending_soon", e - lead_delta, "planner")

        for task in tasks:
            s = _parse_schedule_dt(task["started_at"], tz_name=tz_name, date_only_hhmm=work_end)
            d = _parse_schedule_dt(task["due_at"], tz_name=tz_name, date_only_hhmm=work_end)
            if s is not None:
                _push("task", str(task["id"]), str(task["title"]), "begin", s, "tasks")
            if d is not None:
                _push("task", str(task["id"]), str(task["title"]), "ending_soon", d - lead_delta, "tasks")
                _push("task", str(task["id"]), str(task["title"]), "due", d, "tasks")

        for proj in projects:
            d = _parse_schedule_dt(proj["deadline_at"], tz_name=tz_name, date_only_hhmm=work_end)
            if d is not None:
                _push("project", str(proj["id"]), str(proj["name"]), "ending_soon", d - lead_delta, "projects")
                _push("project", str(proj["id"]), str(proj["name"]), "due", d, "projects")

        for ms in milestones:
            d = _parse_schedule_dt(ms["due_at"], tz_name=tz_name, date_only_hhmm=work_end)
            if d is not None:
                _push("milestone", str(ms["id"]), str(ms["title"]), "ending_soon", d - lead_delta, "projects")
                _push("milestone", str(ms["id"]), str(ms["title"]), "due", d, "projects")

        for rem in reminders:
            d = _parse_schedule_dt(rem["snoozed_until"] or rem["scheduled_at"], tz_name=tz_name, date_only_hhmm=work_end)
            if d is not None:
                _push("reminder", str(rem["id"]), str(rem["title"]), "due", d, "reminders")

        out.sort(key=lambda item: (item["trigger_at"], item["item_type"], item["item_id"]))
        return out

    def trigger_test_alarm(
        self,
        owner_id: str,
        *,
        sound: str | None = None,
        phase: str = "begin",
    ) -> dict[str, Any]:
        cfg = self._settings.alarm_config(owner_id)
        chosen_sound = (sound or cfg["sound"] or "chime").strip().lower()
        if chosen_sound not in ALARM_SOUNDS:
            raise ValueError(f"Unknown alarm sound '{chosen_sound}'.")
        chosen_phase = phase if phase in {"begin", "ending_soon", "due"} else "begin"
        label = (
            "Ending in 5m: Test Focus Block"
            if chosen_phase == "ending_soon"
            else "Starting now: Test Scheduled Alarm"
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        payload = {
            "alarm_id": str(uuid4()),
            "notification_id": "",
            "item_type": "test",
            "item_id": "test",
            "item_title": "Test Scheduled Alarm",
            "phase": chosen_phase,
            "title": label,
            "body": f"Sample MARDA notification ring using '{chosen_sound}' tone.",
            "starts_at": now_iso,
            "ends_at": None,
            "due_at": None,
            "minutes_remaining": 5 if chosen_phase == "ending_soon" else None,
            "section": "settings",
            "sound": chosen_sound,
            "ring_repeat": cfg["ring_repeat"],
            "voice_announce": cfg["voice_announce"],
            "is_test": True,
            "fired_at": now_iso,
        }
        self._events.publish_all("schedule.alarm", payload)
        if cfg["desktop_beep"] and chosen_sound != "silent":
            play_desktop_ring(chosen_sound)
        return payload

    def snooze_alarm(
        self,
        owner_id: str,
        *,
        title: str,
        minutes: int = 5,
        item_type: str = "",
        item_id: str = "",
    ) -> dict[str, Any]:
        stop_desktop_ring()
        mins = max(1, min(120, int(minutes)))
        clean_title = (title or "Snoozed schedule alarm").strip()[:200] or "Snoozed schedule alarm"
        if self._reminders is None:
            raise RuntimeError("Reminder service is unavailable for snooze.")
        tz_name = self._settings.get(owner_id, "timezone") or "UTC"
        scheduled_at = datetime.now(timezone.utc) + timedelta(minutes=mins)
        task_id: str | None = None
        event_id: str | None = None
        if item_id:
            try:
                with self._db.connect() as connection:
                    if item_type == "task" and connection.execute(
                        "SELECT 1 FROM workspace_tasks WHERE id = ? AND owner_id = ?",
                        (item_id, owner_id),
                    ).fetchone():
                        task_id = item_id
                    elif item_type == "planned_event" and connection.execute(
                        "SELECT 1 FROM workspace_calendar_events WHERE id = ? AND owner_id = ?",
                        (item_id, owner_id),
                    ).fetchone():
                        event_id = item_id
            except sqlite3.Error:
                pass
        return self._reminders.create_reminder(
            owner_id,
            title=clean_title,
            description=f"Snoozed {mins}m from schedule alarm.",
            scheduled_at=scheduled_at,
            timezone_name=tz_name,
            task_id=task_id,
            event_id=event_id,
        )

    @staticmethod
    def stop_ring() -> dict[str, bool]:
        return {"stopped": stop_desktop_ring()}
