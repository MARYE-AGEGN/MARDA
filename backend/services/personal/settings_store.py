from __future__ import annotations

from typing import Any

from backend.database.connection import DatabaseService

DEFAULTS: dict[str, str] = {
    "timezone": "UTC",
    "work_start": "09:00",
    "work_end": "18:00",
    "default_task_minutes": "60",
    "knowledge_retention_days": "",
    "notification_min_priority": "low",
    "temp_capture_retention_hours": "24",
    "temp_voice_retention_hours": "2",
    "alarm_enabled": "true",
    "alarm_sound": "chime",
    "alarm_ending_lead_minutes": "5",
    "alarm_ring_repeat": "true",
    "alarm_desktop_beep": "true",
    "alarm_voice_announce": "false",
    "weather_city": "Addis Ababa",
    "weather_unit": "C",
    "notch_theme": "minimal",
    "notch_scale": "default",
    "notch_tagline": "",
    "notch_enabled": "true",
    "clipboard_capture_enabled": "true",
    "screen_time_enabled": "true",
    "water_reminder_minutes": "0",
}

ALARM_SOUNDS = ("chime", "bell", "digital", "gentle", "silent")
NOTCH_THEMES = ("minimal", "playful", "neon", "warm", "frosted")
NOTCH_SCALES = ("compact", "default", "large")
_BOOL_KEYS = frozenset(
    {
        "alarm_enabled",
        "alarm_ring_repeat",
        "alarm_desktop_beep",
        "alarm_voice_announce",
        "notch_enabled",
        "clipboard_capture_enabled",
        "screen_time_enabled",
    }
)


class SettingsStore:
    """Per-owner key/value settings shared by planner, routines and retention."""

    def __init__(self, database: DatabaseService, default_timezone: str = "UTC") -> None:
        self._db = database
        self._defaults = {**DEFAULTS, "timezone": default_timezone}

    def all(self, owner_id: str) -> dict[str, str]:
        with self._db.connect() as connection:
            rows = connection.execute("SELECT key, value FROM system_settings WHERE owner_id = ?", (owner_id,)).fetchall()
        return {**self._defaults, **{r["key"]: r["value"] for r in rows}}

    def get(self, owner_id: str, key: str) -> str:
        return self.all(owner_id).get(key, "")

    def set(self, owner_id: str, key: str, value: str) -> dict[str, str]:
        if key not in self._defaults:
            raise ValueError(f"Unknown setting '{key}'.")
        normalized = str(value)
        if key == "timezone":
            from backend.services.personal.timeutil import get_zone
            from datetime import timezone

            if get_zone(normalized) is timezone.utc and normalized.upper() != "UTC":
                raise ValueError("Unknown time zone name.")
        elif key in _BOOL_KEYS:
            lower = normalized.strip().lower()
            if lower not in {"true", "false"}:
                raise ValueError(f"Setting '{key}' must be 'true' or 'false'.")
            normalized = lower
        elif key == "alarm_sound":
            lower = normalized.strip().lower()
            if lower not in ALARM_SOUNDS:
                raise ValueError(f"Unknown alarm sound '{value}'. Expected one of: {', '.join(ALARM_SOUNDS)}.")
            normalized = lower
        elif key == "alarm_ending_lead_minutes":
            try:
                mins = int(normalized.strip())
            except ValueError as exc:
                raise ValueError("alarm_ending_lead_minutes must be an integer between 1 and 120.") from exc
            if mins < 1 or mins > 120:
                raise ValueError("alarm_ending_lead_minutes must be between 1 and 120.")
            normalized = str(mins)
        elif key == "weather_unit":
            upper = normalized.strip().upper()
            if upper not in {"C", "F"}:
                raise ValueError("weather_unit must be 'C' or 'F'.")
            normalized = upper
        elif key == "notch_theme":
            lower = normalized.strip().lower()
            if lower not in NOTCH_THEMES:
                raise ValueError(f"Unknown notch_theme '{value}'. Expected one of: {', '.join(NOTCH_THEMES)}.")
            normalized = lower
        elif key == "notch_scale":
            lower = normalized.strip().lower()
            if lower not in NOTCH_SCALES:
                raise ValueError(f"Unknown notch_scale '{value}'. Expected one of: {', '.join(NOTCH_SCALES)}.")
            normalized = lower
        elif key == "notch_tagline":
            normalized = normalized.strip()[:48]
        elif key == "weather_city":
            city = normalized.strip()
            if not city or len(city) > 100:
                raise ValueError("weather_city must be between 1 and 100 characters.")
            normalized = city
        elif key == "water_reminder_minutes":
            try:
                mins = int(normalized.strip())
            except ValueError as exc:
                raise ValueError("water_reminder_minutes must be an integer between 0 and 240.") from exc
            if mins < 0 or mins > 240:
                raise ValueError("water_reminder_minutes must be between 0 and 240.")
            normalized = str(mins)
        with self._db.connect() as connection:
            connection.execute(
                """
                INSERT INTO system_settings (owner_id, key, value) VALUES (?, ?, ?)
                ON CONFLICT(owner_id, key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                """,
                (owner_id, key, normalized),
            )
        return self.all(owner_id)

    def retention_days(self, owner_id: str) -> int | None:
        raw = self.get(owner_id, "knowledge_retention_days").strip()
        return int(raw) if raw.isdigit() and int(raw) > 0 else None

    def temp_capture_retention_hours(self, owner_id: str) -> int:
        raw = self.get(owner_id, "temp_capture_retention_hours").strip()
        return max(1, int(raw)) if raw.isdigit() and int(raw) > 0 else 24

    def temp_voice_retention_hours(self, owner_id: str) -> int:
        raw = self.get(owner_id, "temp_voice_retention_hours").strip()
        return max(1, int(raw)) if raw.isdigit() and int(raw) > 0 else 2

    def alarm_config(self, owner_id: str) -> dict[str, Any]:
        cfg = self.all(owner_id)
        sound = str(cfg.get("alarm_sound") or "chime").strip().lower()
        if sound not in ALARM_SOUNDS:
            sound = "chime"
        try:
            lead = int(str(cfg.get("alarm_ending_lead_minutes") or "5").strip())
        except ValueError:
            lead = 5
        lead = max(1, min(120, lead))
        return {
            "enabled": str(cfg.get("alarm_enabled") or "true").strip().lower() == "true",
            "sound": sound,
            "ending_lead_minutes": lead,
            "ring_repeat": str(cfg.get("alarm_ring_repeat") or "true").strip().lower() == "true",
            "desktop_beep": str(cfg.get("alarm_desktop_beep") or "true").strip().lower() == "true",
            "voice_announce": str(cfg.get("alarm_voice_announce") or "false").strip().lower() == "true",
        }

    def notch_config(self, owner_id: str) -> dict[str, Any]:
        cfg = self.all(owner_id)
        unit = str(cfg.get("weather_unit") or "C").strip().upper()
        if unit not in {"C", "F"}:
            unit = "C"
        theme = str(cfg.get("notch_theme") or "minimal").strip().lower()
        if theme not in NOTCH_THEMES:
            theme = "minimal"
        scale = str(cfg.get("notch_scale") or "default").strip().lower()
        if scale not in NOTCH_SCALES:
            scale = "default"
        tagline = str(cfg.get("notch_tagline") or "").strip()[:48]
        try:
            water_mins = int(str(cfg.get("water_reminder_minutes") or "0").strip())
        except ValueError:
            water_mins = 0
        water_mins = max(0, min(240, water_mins))
        city = str(cfg.get("weather_city") or "Addis Ababa").strip() or "Addis Ababa"
        return {
            "weather_city": city,
            "weather_unit": unit,
            "notch_theme": theme,
            "notch_scale": scale,
            "notch_tagline": tagline,
            "notch_enabled": str(cfg.get("notch_enabled") or "true").strip().lower() == "true",
            "clipboard_capture_enabled": str(cfg.get("clipboard_capture_enabled") or "true").strip().lower() == "true",
            "screen_time_enabled": str(cfg.get("screen_time_enabled") or "true").strip().lower() == "true",
            "water_reminder_minutes": water_mins,
        }
