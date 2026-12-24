"""MARDA Security & Activity Guard: login/app/social history, suspicious-only screenshots, and self-defense."""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageGrab

from backend.core.config import Settings
from backend.core.subprocess_utils import hidden_subprocess_kwargs
from backend.database.connection import DatabaseService
from backend.security.guardrails import detect_prompt_injection, redact_secrets

logger = logging.getLogger(__name__)

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

_CORE_INTEGRITY_FILES: tuple[str, ...] = (
    "backend/main.py",
    "backend/middleware/security_headers.py",
    "backend/security/sessions.py",
    "backend/security/origin.py",
    "backend/security/credential_store.py",
    "backend/services/personal/permissions.py",
    "launch_marda.py",
)

_SOCIAL_PROCESS_MAP: dict[str, str] = {
    "whatsapp.exe": "whatsapp",
    "telegram.exe": "telegram",
    "discord.exe": "discord",
    "slack.exe": "slack",
    "messenger.exe": "facebook",
    "outlook.exe": "email",
    "olk.exe": "email",
    "teams.exe": "teams",
    "ms-teams.exe": "teams",
}

_SOCIAL_TITLE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("whatsapp", re.compile(r"\bwhatsapp\b", re.IGNORECASE)),
    ("telegram", re.compile(r"\btelegram\b", re.IGNORECASE)),
    ("gmail", re.compile(r"\bgmail\b|inbox\s*-\s*.*@", re.IGNORECASE)),
    ("linkedin", re.compile(r"\blinkedin\b", re.IGNORECASE)),
    ("facebook", re.compile(r"\bfacebook\b", re.IGNORECASE)),
    ("instagram", re.compile(r"\binstagram\b", re.IGNORECASE)),
    ("threads", re.compile(r"\bthreads\.net\b|\bthreads\s*[•·-]", re.IGNORECASE)),
    ("youtube", re.compile(r"\byoutube\b", re.IGNORECASE)),
    ("reddit", re.compile(r"\breddit\b", re.IGNORECASE)),
    ("tiktok", re.compile(r"\btiktok\b", re.IGNORECASE)),
    ("discord", re.compile(r"\bdiscord\b", re.IGNORECASE)),
    ("x", re.compile(r"\btwitter\b|\bx\.com\b|\s/\s*x\b|\bon\s+x\s*[-–|]", re.IGNORECASE)),
)

_REMOTE_ACCESS_PROCS: frozenset[str] = frozenset(
    {
        "anydesk.exe",
        "teamviewer.exe",
        "rustdesk.exe",
        "ammyy.exe",
        "screenconnect.client.exe",
        "tvnserver.exe",
        "winvnc.exe",
        "parsec.exe",
        "ngrok.exe",
        "cloudflared.exe",
    }
)

_SUSPICIOUS_PATH_MARKERS: tuple[str, ...] = (
    "\\appdata\\local\\temp\\",
    "\\users\\public\\",
    "\\downloads\\",
)

_SAFE_UPDATER_SUBSTRINGS: tuple[str, ...] = (
    "code.exe",
    "vscode",
    "chrome",
    "msedge",
    "python",
    "antigravity",
    "winget",
    "setup",
    "updater",
)

_OBFUSCATED_CMD_PATTERN = re.compile(
    r"(?i)(?:-enc(?:odedcommand)?\s+[A-Za-z0-9+/=]{16,}|frombase64string|downloadstring|iex\s*\(|invoke-expression|certutil\s+-urlcache)"
)

_MARDA_WINDOW_TITLE_MARKERS: tuple[str, ...] = ("marda", "127.0.0.1:8000", "localhost:8000")
_SAFE_EVIDENCE_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{8,120}\.jpg$")
_MAX_EVIDENCE_FILES = 50
_ALERT_COOLDOWN_SECONDS = 90.0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _parse_hhmm(value: str, fallback: tuple[int, int]) -> tuple[int, int]:
    parts = str(value or "").strip().split(":")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        hh, mm = int(parts[0]), int(parts[1])
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return (hh, mm)
    return fallback


def _in_off_hours(now_local: datetime, start_hhmm: str, end_hhmm: str) -> bool:
    sh, sm = _parse_hhmm(start_hhmm, (0, 0))
    eh, em = _parse_hhmm(end_hhmm, (6, 0))
    cur = now_local.hour * 60 + now_local.minute
    start = sh * 60 + sm
    end = eh * 60 + em
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def detect_social_platform(app_name: str, window_title: str) -> str:
    low_app = (app_name or "").strip().lower()
    if low_app in _SOCIAL_PROCESS_MAP:
        return _SOCIAL_PROCESS_MAP[low_app]
    title = (window_title or "").strip()
    if not title:
        return ""
    for platform, pattern in _SOCIAL_TITLE_PATTERNS:
        if pattern.search(title):
            return platform
    return ""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_workstation_locked() -> bool:
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
        DESKTOP_READOBJECTS = 0x0001
        hdesk = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
        if not hdesk:
            return True
        user32.CloseDesktop(hdesk)
        return False
    except Exception:  # noqa: BLE001
        return False


def _enumerate_windows_processes() -> list[dict[str, Any]]:
    """Pure Win32 process list (<10ms, zero PowerShell)."""
    if os.name != "nt":
        return []
    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (-1, 0):
        return []
    results: list[dict[str, Any]] = []
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            return []
        buf = ctypes.create_unicode_buffer(1024)
        while True:
            pid = int(pe.th32ProcessID)
            exe_name = str(pe.szExeFile or "").strip()
            full_path = ""
            if pid > 4:
                handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if handle:
                    try:
                        size = wintypes.DWORD(len(buf))
                        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                            full_path = buf.value
                    finally:
                        kernel32.CloseHandle(handle)
            results.append({"pid": pid, "name": exe_name, "path": full_path})
            if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                break
    finally:
        kernel32.CloseHandle(snap)
    return results


def _read_hkcu_run_entries() -> dict[str, str]:
    if os.name != "nt" or winreg is None:
        return {}
    entries: dict[str, str] = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
            idx = 0
            while True:
                try:
                    name, val, _ = winreg.EnumValue(key, idx)
                    entries[str(name)] = str(val)
                    idx += 1
                except OSError:
                    break
    except OSError:
        return {}
    return entries


def _default_screenshot_grabber(target_path: Path) -> bool:
    if os.name != "nt":
        return False
    img = ImageGrab.grab(all_screens=False)
    if img.width > 1600:
        ratio = 1600.0 / float(img.width)
        img = img.resize((1600, max(1, int(img.height * ratio))), Image.Resampling.LANCZOS)
    img.convert("RGB").save(target_path, format="JPEG", quality=75, optimize=True)
    return target_path.is_file()


class SecurityGuardService:
    """Real-time laptop activity tracker, suspicious-only evidence capture, and cyber self-defense."""

    def __init__(
        self,
        settings: Settings,
        database: DatabaseService,
        notifications: Any,
        *,
        event_broker: Any | None = None,
        windows_desktop: Any | None = None,
        schedule_alarms: Any | None = None,
        enable_os_calls: bool | None = None,
        screenshot_grabber: Callable[[Path], bool] | None = None,
        process_provider: Callable[[], list[dict[str, Any]]] | None = None,
        startup_provider: Callable[[], dict[str, str]] | None = None,
        project_root: Path | None = None,
    ) -> None:
        self._settings = settings
        self._db = database
        self._notifications = notifications
        self._events = event_broker
        self._windows_desktop = windows_desktop
        self._alarms = schedule_alarms
        self._project_root = Path(project_root or settings.project_root)
        self._evidence_dir = settings.data_dir / "security_evidence"
        self._evidence_dir.mkdir(parents=True, exist_ok=True)
        self._enable_os_calls = (
            (os.name == "nt" and not bool(os.getenv("PYTEST_CURRENT_TEST")))
            if enable_os_calls is None
            else bool(enable_os_calls)
        )
        self._screenshot_grabber = screenshot_grabber or _default_screenshot_grabber
        self._process_provider = process_provider or _enumerate_windows_processes
        self._startup_provider = startup_provider or _read_hkcu_run_entries

        self._lock = threading.Lock()
        self._last_locked: bool | None = None
        self._last_fg_key: tuple[str, str, str] | None = None
        self._alert_cooldowns: dict[tuple[str, str], float] = {}
        self._last_scan_mono = 0.0
        self._last_winlog_mono = 0.0
        self._last_defender_mono = 0.0
        self._last_prune_mono = 0.0
        self._defender_cache: dict[str, Any] = {
            "available": False,
            "antivirus_enabled": None,
            "realtime_enabled": None,
            "behavior_monitor_enabled": None,
            "quick_scan_age_days": None,
            "signature_updated": "",
            "threats": [],
            "firewall": [],
            "suspicious_cmdlines": [],
            "checked_at": "",
            "error": "",
        }
        self._last_quick_scan_status: dict[str, Any] = {"running": False, "last_result": "", "started_at": ""}

    # ------------------------------------------------------------------
    # Startup / Scheduled Ticks
    # ------------------------------------------------------------------
    def initialize_on_startup(self, owner_id: str = "local") -> dict[str, Any]:
        cfg = self.get_settings(owner_id)
        if not cfg["enabled"]:
            return {"ok": True, "enabled": False}
        result: dict[str, Any] = {"ok": True}
        try:
            self._check_core_file_integrity(owner_id, initialize_if_missing=True)
            self._check_startup_persistence(owner_id, initialize_if_missing=True)
            if self._enable_os_calls:
                result["windows_events"] = self.sync_windows_session_events(owner_id, force=True)
                self._last_defender_mono = 0.0
        except Exception as exc:  # noqa: BLE001
            logger.debug("SecurityGuard startup warning: %s", exc)
            result["warning"] = str(exc)
        return result

    def scheduled_tick(self, owner_id: str = "local") -> int:
        cfg = self.get_settings(owner_id)
        if not cfg["enabled"]:
            return 0
        now_m = time.monotonic()
        actions = 0
        if (now_m - self._last_scan_mono) >= 60.0:
            self._last_scan_mono = now_m
            include_def = self._enable_os_calls and (now_m - self._last_defender_mono) >= 600.0
            res = self.run_security_scan(owner_id, include_defender=include_def)
            actions += int(res.get("alerts_raised") or 0)
        if self._enable_os_calls and (now_m - self._last_winlog_mono) >= 300.0:
            self._last_winlog_mono = now_m
            ev = self.sync_windows_session_events(owner_id, force=False)
            actions += int(ev.get("ingested") or 0)
        if (now_m - self._last_prune_mono) >= 86400.0:
            self._last_prune_mono = now_m
            self.prune_old_records(owner_id)
        return actions

    # ------------------------------------------------------------------
    # Settings & Trusted Apps
    # ------------------------------------------------------------------
    def _default_settings_row(self, owner_id: str) -> dict[str, Any]:
        return {
            "owner_id": owner_id,
            "enabled": True,
            "away_mode": False,
            "screenshot_on_suspicious": True,
            "alert_sound": True,
            "off_hours_enabled": False,
            "off_hours_start": "00:00",
            "off_hours_end": "06:00",
            "watch_social_media": True,
            "watch_remote_tools": True,
            "watch_malware_indicators": True,
            "watch_startup_persistence": True,
            "watch_file_integrity": True,
            "prompt_injection_guard": True,
            "dlp_secret_redaction": True,
            "retention_days": 14,
            "trusted_apps": [],
            "updated_at": _utc_now_iso(),
        }

    def get_settings(self, owner_id: str = "local") -> dict[str, Any]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM security_guard_settings WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
            if row is None:
                stamp = _utc_now_iso()
                conn.execute(
                    "INSERT OR IGNORE INTO security_guard_settings (owner_id, updated_at) VALUES (?, ?)",
                    (owner_id, stamp),
                )
                return self._default_settings_row(owner_id)
        trusted: list[str] = []
        try:
            parsed = json.loads(str(row["trusted_apps_json"] or "[]"))
            if isinstance(parsed, list):
                trusted = [str(x).strip().lower() for x in parsed if str(x).strip()]
        except Exception:  # noqa: BLE001
            trusted = []
        return {
            "owner_id": str(row["owner_id"]),
            "enabled": bool(row["enabled"]),
            "away_mode": bool(row["away_mode"]),
            "screenshot_on_suspicious": bool(row["screenshot_on_suspicious"]),
            "alert_sound": bool(row["alert_sound"]),
            "off_hours_enabled": bool(row["off_hours_enabled"]),
            "off_hours_start": str(row["off_hours_start"] or "00:00"),
            "off_hours_end": str(row["off_hours_end"] or "06:00"),
            "watch_social_media": bool(row["watch_social_media"]),
            "watch_remote_tools": bool(row["watch_remote_tools"]),
            "watch_malware_indicators": bool(row["watch_malware_indicators"]),
            "watch_startup_persistence": bool(row["watch_startup_persistence"]),
            "watch_file_integrity": bool(row["watch_file_integrity"]),
            "prompt_injection_guard": bool(row["prompt_injection_guard"]),
            "dlp_secret_redaction": bool(row["dlp_secret_redaction"]),
            "retention_days": max(1, min(90, int(row["retention_days"] or 14))),
            "trusted_apps": sorted(set(trusted)),
            "updated_at": str(row["updated_at"] or ""),
        }

    def update_settings(self, owner_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        cur = self.get_settings(owner_id)
        bool_keys = (
            "enabled",
            "away_mode",
            "screenshot_on_suspicious",
            "alert_sound",
            "off_hours_enabled",
            "watch_social_media",
            "watch_remote_tools",
            "watch_malware_indicators",
            "watch_startup_persistence",
            "watch_file_integrity",
            "prompt_injection_guard",
            "dlp_secret_redaction",
        )
        for key in bool_keys:
            if key in updates and updates[key] is not None:
                cur[key] = bool(updates[key])
        if "off_hours_start" in updates and updates["off_hours_start"]:
            hh, mm = _parse_hhmm(str(updates["off_hours_start"]), (0, 0))
            cur["off_hours_start"] = f"{hh:02d}:{mm:02d}"
        if "off_hours_end" in updates and updates["off_hours_end"]:
            hh, mm = _parse_hhmm(str(updates["off_hours_end"]), (6, 0))
            cur["off_hours_end"] = f"{hh:02d}:{mm:02d}"
        if "retention_days" in updates and updates["retention_days"] is not None:
            cur["retention_days"] = max(1, min(90, int(updates["retention_days"])))
        if "trusted_apps" in updates and isinstance(updates["trusted_apps"], list):
            cur["trusted_apps"] = sorted(
                {str(x).strip().lower() for x in updates["trusted_apps"] if str(x).strip()}
            )
        stamp = _utc_now_iso()
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO security_guard_settings (
                    owner_id, enabled, away_mode, screenshot_on_suspicious, alert_sound,
                    off_hours_enabled, off_hours_start, off_hours_end,
                    watch_social_media, watch_remote_tools, watch_malware_indicators,
                    watch_startup_persistence, watch_file_integrity,
                    prompt_injection_guard, dlp_secret_redaction,
                    retention_days, trusted_apps_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    away_mode = excluded.away_mode,
                    screenshot_on_suspicious = excluded.screenshot_on_suspicious,
                    alert_sound = excluded.alert_sound,
                    off_hours_enabled = excluded.off_hours_enabled,
                    off_hours_start = excluded.off_hours_start,
                    off_hours_end = excluded.off_hours_end,
                    watch_social_media = excluded.watch_social_media,
                    watch_remote_tools = excluded.watch_remote_tools,
                    watch_malware_indicators = excluded.watch_malware_indicators,
                    watch_startup_persistence = excluded.watch_startup_persistence,
                    watch_file_integrity = excluded.watch_file_integrity,
                    prompt_injection_guard = excluded.prompt_injection_guard,
                    dlp_secret_redaction = excluded.dlp_secret_redaction,
                    retention_days = excluded.retention_days,
                    trusted_apps_json = excluded.trusted_apps_json,
                    updated_at = excluded.updated_at
                """,
                (
                    owner_id,
                    int(cur["enabled"]),
                    int(cur["away_mode"]),
                    int(cur["screenshot_on_suspicious"]),
                    int(cur["alert_sound"]),
                    int(cur["off_hours_enabled"]),
                    cur["off_hours_start"],
                    cur["off_hours_end"],
                    int(cur["watch_social_media"]),
                    int(cur["watch_remote_tools"]),
                    int(cur["watch_malware_indicators"]),
                    int(cur["watch_startup_persistence"]),
                    int(cur["watch_file_integrity"]),
                    int(cur["prompt_injection_guard"]),
                    int(cur["dlp_secret_redaction"]),
                    cur["retention_days"],
                    json.dumps(cur["trusted_apps"]),
                    stamp,
                ),
            )
        cur["updated_at"] = stamp
        return cur

    def set_away_mode(self, owner_id: str, enabled: bool) -> dict[str, Any]:
        cfg = self.update_settings(owner_id, {"away_mode": bool(enabled)})
        self.record_activity(
            owner_id,
            event_type="away_mode_armed" if enabled else "away_mode_disarmed",
            category="security",
            actor="owner",
            app_name="marda",
            display_name="MARDA Security Guard",
            window_title="Away / Watch Mode ON" if enabled else "Away / Watch Mode OFF",
            suspicious=False,
        )
        return cfg

    def trust_app(self, owner_id: str, app_name: str) -> dict[str, Any]:
        clean = str(app_name or "").strip().lower()
        if not clean:
            raise ValueError("app_name is required.")
        cfg = self.get_settings(owner_id)
        trusted = set(cfg["trusted_apps"])
        trusted.add(clean)
        return self.update_settings(owner_id, {"trusted_apps": sorted(trusted)})

    # ------------------------------------------------------------------
    # Activity Logging & Suspicious Evaluation
    # ------------------------------------------------------------------
    def record_activity(
        self,
        owner_id: str,
        *,
        event_type: str,
        category: str = "app",
        actor: str = "",
        app_name: str = "",
        display_name: str = "",
        window_title: str = "",
        social_platform: str = "",
        suspicious: bool = False,
        risk_reason: str = "",
        metadata: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        safe_title = str(window_title or "")[:240]
        safe_reason = str(risk_reason or "")[:240]
        if safe_title:
            safe_title, _ = redact_secrets(safe_title)
        event_id = str(uuid.uuid4())
        stamp = created_at or _utc_now_iso()
        meta_str = json.dumps(metadata or {})
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO laptop_activity_events (
                    id, owner_id, event_type, category, actor, app_name, display_name,
                    window_title, social_platform, suspicious, risk_reason, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    owner_id,
                    str(event_type or "activity")[:64],
                    str(category or "app")[:32],
                    str(actor or "")[:80],
                    str(app_name or "").lower()[:120],
                    str(display_name or app_name or "")[:120],
                    safe_title,
                    str(social_platform or "").lower()[:40],
                    1 if suspicious else 0,
                    safe_reason,
                    meta_str,
                    stamp,
                ),
            )
        return {
            "id": event_id,
            "event_type": event_type,
            "category": category,
            "app_name": app_name,
            "display_name": display_name or app_name,
            "window_title": safe_title,
            "social_platform": social_platform,
            "suspicious": bool(suspicious),
            "risk_reason": safe_reason,
            "created_at": stamp,
        }

    def record_auth_event(
        self,
        *,
        event_type: str,
        actor: str = "local",
        detail: str = "",
        suspicious: bool = False,
        risk_reason: str = "",
        owner_id: str = "local",
    ) -> dict[str, Any]:
        ev = self.record_activity(
            owner_id,
            event_type=event_type,
            category="login" if "login" in event_type or "logout" in event_type else "security",
            actor=actor,
            app_name="marda",
            display_name="MARDA Guard",
            window_title=detail[:240],
            suspicious=suspicious,
            risk_reason=risk_reason,
        )
        if suspicious:
            self.raise_alert(
                owner_id,
                severity="high",
                rule_code=event_type,
                title=f"Security event: {event_type.replace('_', ' ').title()}",
                description=detail or risk_reason,
                app_name="marda",
                window_title=detail[:200],
                capture_screenshot=False,
            )
        return ev

    def on_foreground_sample(
        self,
        owner_id: str = "local",
        *,
        app_name: str = "",
        display_name: str = "",
        window_title: str = "",
        locked: bool | None = None,
        now_local: datetime | None = None,
    ) -> dict[str, Any] | None:
        cfg = self.get_settings(owner_id)
        if not cfg["enabled"]:
            return None

        is_locked = _is_workstation_locked() if locked is None else bool(locked)
        with self._lock:
            prev_locked = self._last_locked
            self._last_locked = is_locked

        if prev_locked is not None and is_locked != prev_locked:
            ev_type = "workstation_locked" if is_locked else "workstation_unlocked"
            susp = bool((not is_locked) and cfg["away_mode"])
            reason = "Workstation unlocked while Away / Watch Mode is ON" if susp else ""
            ev = self.record_activity(
                owner_id,
                event_type=ev_type,
                category="login",
                actor=os.environ.get("USERNAME", "Windows User"),
                app_name="winlogon.exe",
                display_name="Windows Session",
                window_title="Screen locked" if is_locked else "Screen unlocked",
                suspicious=susp,
                risk_reason=reason,
            )
            if susp:
                self.raise_alert(
                    owner_id,
                    severity="critical",
                    rule_code="away_mode_unlock",
                    title="Laptop unlocked during Away / Watch Mode",
                    description="Someone unlocked this laptop while MARDA Away / Watch Mode was armed.",
                    app_name="winlogon.exe",
                    window_title="Screen unlocked",
                )
            if is_locked:
                return ev

        if is_locked:
            return None

        clean_app = str(app_name or "").strip().lower()[:120]
        clean_title = str(window_title or "").strip()[:240]
        if not clean_app:
            return None

        social = detect_social_platform(clean_app, clean_title) if cfg["watch_social_media"] else ""
        # Deduplicate repeated polls for the exact same app + title/platform.
        key = (clean_app, social, clean_title[:80])
        with self._lock:
            if self._last_fg_key == key:
                return None
            self._last_fg_key = key

        low_title = clean_title.lower()
        is_marda_ui = any(m in low_title for m in _MARDA_WINDOW_TITLE_MARKERS)
        trusted = set(cfg["trusted_apps"])
        local_dt = now_local or datetime.now().astimezone()
        in_off_hours = bool(cfg["off_hours_enabled"]) and _in_off_hours(
            local_dt, cfg["off_hours_start"], cfg["off_hours_end"]
        )

        suspicious = False
        rule_code = ""
        risk_reason = ""
        severity = "high"

        if cfg["watch_remote_tools"] and clean_app in _REMOTE_ACCESS_PROCS and clean_app not in trusted:
            suspicious = True
            rule_code = "remote_access_tool"
            severity = "critical"
            risk_reason = f"Untrusted remote-access tool opened: {display_name or clean_app}"
        elif cfg["away_mode"] and not is_marda_ui and clean_app not in {"pythonw.exe", "lockapp.exe"}:
            suspicious = True
            rule_code = "away_mode_activity"
            severity = "critical"
            risk_reason = (
                f"Social media ({social.title()}) opened while Away Mode is ON"
                if social
                else f"App opened while Away Mode is ON: {display_name or clean_app}"
            )
        elif in_off_hours and not is_marda_ui and clean_app not in trusted:
            suspicious = True
            rule_code = "suspicious_social_activity" if social else "off_hours_activity"
            severity = "high"
            risk_reason = (
                f"Social media ({social.title()}) accessed during off-hours ({cfg['off_hours_start']}–{cfg['off_hours_end']})"
                if social
                else f"Laptop activity during off-hours ({cfg['off_hours_start']}–{cfg['off_hours_end']}): {display_name or clean_app}"
            )

        ev = self.record_activity(
            owner_id,
            event_type="social_opened" if social else "app_focused",
            category="social" if social else "app",
            actor=os.environ.get("USERNAME", ""),
            app_name=clean_app,
            display_name=display_name or clean_app,
            window_title=clean_title,
            social_platform=social,
            suspicious=suspicious,
            risk_reason=risk_reason,
        )
        if suspicious and rule_code:
            self.raise_alert(
                owner_id,
                severity=severity,
                rule_code=rule_code,
                title=risk_reason,
                description=f"Window: {clean_title or (display_name or clean_app)}",
                app_name=clean_app,
                window_title=clean_title,
                social_platform=social,
            )
        return ev

    # ------------------------------------------------------------------
    # Suspicious-Only Evidence Screenshots & Alerts
    # ------------------------------------------------------------------
    def _capture_evidence_screenshot(self, rule_code: str, owner_id: str) -> str:
        safe_rule = re.sub(r"[^a-z0-9_]", "_", rule_code.lower())[:32] or "alert"
        fname = f"{_utc_now().strftime('%Y%m%dT%H%M%SZ')}_{safe_rule}_{uuid.uuid4().hex[:8]}.jpg"
        target = self._evidence_dir / fname
        try:
            self._evidence_dir.mkdir(parents=True, exist_ok=True)
            ok = self._screenshot_grabber(target)
            if not ok or not target.is_file():
                return ""
            self._enforce_evidence_cap()
            return fname
        except Exception as exc:  # noqa: BLE001
            logger.debug("Security evidence screenshot skipped: %s", exc)
            return ""

    def _enforce_evidence_cap(self) -> None:
        try:
            files = sorted(
                self._evidence_dir.glob("*.jpg"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in files[_MAX_EVIDENCE_FILES:]:
                old.unlink(missing_ok=True)
        except OSError:
            pass

    def raise_alert(
        self,
        owner_id: str,
        *,
        severity: str,
        rule_code: str,
        title: str,
        description: str = "",
        app_name: str = "",
        window_title: str = "",
        social_platform: str = "",
        evidence: dict[str, Any] | None = None,
        capture_screenshot: bool | None = None,
        bypass_cooldown: bool = False,
    ) -> dict[str, Any] | None:
        cfg = self.get_settings(owner_id)
        cd_key = (str(rule_code).lower(), str(app_name).lower())
        now_m = time.monotonic()
        if not bypass_cooldown:
            with self._lock:
                last = self._alert_cooldowns.get(cd_key, -9999.0)
                if (now_m - last) < _ALERT_COOLDOWN_SECONDS:
                    return None
                self._alert_cooldowns[cd_key] = now_m

        should_shot = bool(cfg["screenshot_on_suspicious"]) if capture_screenshot is None else bool(capture_screenshot)
        screenshot_name = ""
        if should_shot and cfg["screenshot_on_suspicious"]:
            screenshot_name = self._capture_evidence_screenshot(rule_code, owner_id)

        alert_id = str(uuid.uuid4())
        stamp = _utc_now_iso()
        clean_desc, _ = redact_secrets(str(description or "")[:600])
        clean_title, _ = redact_secrets(str(title or rule_code)[:200])
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO security_alerts (
                    id, owner_id, severity, rule_code, title, description,
                    app_name, window_title, social_platform, screenshot_path,
                    evidence_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
                """,
                (
                    alert_id,
                    owner_id,
                    severity if severity in {"low", "medium", "high", "critical"} else "high",
                    str(rule_code)[:64],
                    clean_title,
                    clean_desc,
                    str(app_name or "").lower()[:120],
                    str(window_title or "")[:240],
                    str(social_platform or "").lower()[:40],
                    screenshot_name,
                    json.dumps(evidence or {}),
                    stamp,
                ),
            )

        payload = {
            "id": alert_id,
            "severity": severity,
            "rule_code": rule_code,
            "title": clean_title,
            "description": clean_desc,
            "app_name": app_name,
            "social_platform": social_platform,
            "screenshot_url": f"/api/v1/personal/security/evidence/{screenshot_name}" if screenshot_name else "",
            "status": "open",
            "created_at": stamp,
        }
        try:
            self._notifications.publish(
                owner_id,
                source="security_guard",
                category="security_alert",
                priority="urgent" if severity == "critical" else "high",
                title=f"🛡️ {clean_title}",
                body=clean_desc + (" (Evidence screenshot captured)" if screenshot_name else ""),
                reference_type="security_alert",
                reference_id=alert_id,
                event_key=f"sec:{rule_code}:{app_name}:{stamp[:16]}",
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Security alert notification warning: %s", exc)
        if self._events is not None:
            try:
                self._events.publish_all("security.alert", payload)
            except Exception:  # noqa: BLE001
                pass
        if cfg["alert_sound"]:
            try:
                if self._alarms is not None and hasattr(self._alarms, "play_chime_once"):
                    self._alarms.play_chime_once(owner_id)
                else:
                    from backend.services.personal.schedule_alarms import play_desktop_ring

                    play_desktop_ring("chime")
            except Exception:  # noqa: BLE001
                pass
        return payload

    def resolve_evidence_file(self, filename: str) -> Path | None:
        clean = str(filename or "").strip()
        if not _SAFE_EVIDENCE_NAME_RE.match(clean):
            return None
        candidate = (self._evidence_dir / clean).resolve()
        try:
            candidate.relative_to(self._evidence_dir.resolve())
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def delete_alert_screenshot(self, owner_id: str, alert_id: str) -> dict[str, Any]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT screenshot_path FROM security_alerts WHERE id = ? AND owner_id = ?",
                (alert_id, owner_id),
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "Alert not found."}
            fname = str(row["screenshot_path"] or "")
            if fname:
                f = self.resolve_evidence_file(fname)
                if f is not None:
                    f.unlink(missing_ok=True)
            conn.execute(
                "UPDATE security_alerts SET screenshot_path = '' WHERE id = ? AND owner_id = ?",
                (alert_id, owner_id),
            )
        return {"ok": True, "removed": bool(fname)}

    def purge_all_evidence(self, owner_id: str) -> dict[str, Any]:
        removed = 0
        for fp in list(self._evidence_dir.glob("*.jpg")):
            try:
                fp.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        with self._db.connect() as conn:
            conn.execute("UPDATE security_alerts SET screenshot_path = '' WHERE owner_id = ?", (owner_id,))
        return {"ok": True, "removed_files": removed}

    def update_alert_status(
        self,
        owner_id: str,
        alert_id: str,
        new_status: str,
        *,
        trust_app: bool = False,
    ) -> dict[str, Any]:
        norm = str(new_status or "acknowledged").strip().lower()
        if norm not in {"open", "acknowledged", "dismissed", "safe_marked"}:
            raise ValueError("Invalid alert status.")
        stamp = "" if norm == "open" else _utc_now_iso()
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT id, app_name FROM security_alerts WHERE id = ? AND owner_id = ?",
                (alert_id, owner_id),
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "Alert not found."}
            app_name = str(row["app_name"] or "")
            conn.execute(
                "UPDATE security_alerts SET status = ?, resolved_at = ? WHERE id = ? AND owner_id = ?",
                (norm, stamp, alert_id, owner_id),
            )
        if trust_app and app_name and app_name != "marda":
            self.trust_app(owner_id, app_name)
        return {"ok": True, "id": alert_id, "status": norm, "trusted_app": app_name if trust_app else ""}

    # ------------------------------------------------------------------
    # Windows Event Log Login / Wake / Sleep Sync
    # ------------------------------------------------------------------
    def sync_windows_session_events(self, owner_id: str = "local", *, force: bool = False) -> dict[str, Any]:
        if not self._enable_os_calls:
            return {"ok": True, "ingested": 0, "skipped": True}
        ps_script = (
            "$events = Get-WinEvent -FilterHashtable @{LogName='System'; Id=7001,7002,1,42,107} "
            "-MaxEvents 40 -ErrorAction SilentlyContinue | Where-Object { "
            "$_.ProviderName -in @('Microsoft-Windows-Winlogon','Microsoft-Windows-Power-Troubleshooter','Microsoft-Windows-Kernel-Power') } "
            "| Select-Object -First 25 @{N='ts';E={$_.TimeCreated.ToUniversalTime().ToString('o')}}, "
            "@{N='id';E={$_.Id}}, @{N='provider';E={$_.ProviderName}}; "
            "ConvertTo-Json -InputObject @($events) -Compress"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=8.0,
                **hidden_subprocess_kwargs(),
            )
            raw = (proc.stdout or "").strip()
            items = json.loads(raw) if raw else []
            if isinstance(items, dict):
                items = [items]
        except Exception as exc:  # noqa: BLE001
            logger.debug("Windows session event sync skipped: %s", exc)
            return {"ok": False, "ingested": 0, "error": str(exc)}

        id_map = {
            7001: ("windows_logon", "Windows user signed in"),
            7002: ("windows_logoff", "Windows user signed out"),
            1: ("system_wake", "Laptop woke from sleep"),
            42: ("system_sleep", "Laptop entered sleep"),
            107: ("system_resume", "Laptop resumed from sleep"),
        }
        ingested = 0
        with self._db.connect() as conn:
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                ev_code = int(item.get("id") or 0)
                ts = str(item.get("ts") or "")
                if ev_code not in id_map or not ts:
                    continue
                ev_type, label = id_map[ev_code]
                dedup_key = f"win:{ev_code}:{ts[:19]}"
                exists = conn.execute(
                    "SELECT 1 FROM laptop_activity_events WHERE owner_id = ? AND metadata_json LIKE ? LIMIT 1",
                    (owner_id, f'%"{dedup_key}"%'),
                ).fetchone()
                if exists:
                    continue
                conn.execute(
                    """
                    INSERT INTO laptop_activity_events (
                        id, owner_id, event_type, category, actor, app_name, display_name,
                        window_title, social_platform, suspicious, risk_reason, metadata_json, created_at
                    ) VALUES (?, ?, ?, 'login', ?, 'winlogon.exe', 'Windows Session', ?, '', 0, '', ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        owner_id,
                        ev_type,
                        os.environ.get("USERNAME", "Windows User"),
                        label,
                        json.dumps({"dedup_key": dedup_key, "event_id": ev_code, "provider": item.get("provider", "")}),
                        ts,
                    ),
                )
                ingested += 1
        return {"ok": True, "ingested": ingested}

    # ------------------------------------------------------------------
    # Cyber / Malware & Self-Defense Scanners
    # ------------------------------------------------------------------
    def _check_core_file_integrity(self, owner_id: str, *, initialize_if_missing: bool = False) -> dict[str, Any]:
        changed: list[str] = []
        checked = 0
        stamp = _utc_now_iso()
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT item_key, item_hash FROM security_integrity_baselines WHERE owner_id = ? AND kind = 'core_file'",
                (owner_id,),
            ).fetchall()
            baseline = {str(r["item_key"]): str(r["item_hash"]) for r in rows}
            for rel in _CORE_INTEGRITY_FILES:
                fp = self._project_root / rel
                if not fp.is_file():
                    continue
                checked += 1
                digest = _sha256_file(fp)
                if rel not in baseline:
                    if initialize_if_missing or not baseline:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO security_integrity_baselines (owner_id, kind, item_key, item_hash, item_value, updated_at)
                            VALUES (?, 'core_file', ?, ?, ?, ?)
                            """,
                            (owner_id, rel, digest, rel, stamp),
                        )
                        baseline[rel] = digest
                elif baseline[rel] != digest:
                    changed.append(rel)
        return {"checked": checked, "baseline_count": len(baseline), "changed_files": changed}

    def _check_startup_persistence(self, owner_id: str, *, initialize_if_missing: bool = False) -> dict[str, Any]:
        current = self._startup_provider()
        added: list[dict[str, str]] = []
        stamp = _utc_now_iso()
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT item_key, item_hash, item_value FROM security_integrity_baselines WHERE owner_id = ? AND kind = 'hkcu_run'",
                (owner_id,),
            ).fetchall()
            baseline = {str(r["item_key"]): (str(r["item_hash"]), str(r["item_value"])) for r in rows}
            if not baseline and (initialize_if_missing or current):
                for name, cmd in current.items():
                    h = hashlib.sha256(cmd.encode("utf-8")).hexdigest()
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO security_integrity_baselines (owner_id, kind, item_key, item_hash, item_value, updated_at)
                        VALUES (?, 'hkcu_run', ?, ?, ?, ?)
                        """,
                        (owner_id, name, h, cmd[:500], stamp),
                    )
                    baseline[name] = (h, cmd)
            else:
                for name, cmd in current.items():
                    h = hashlib.sha256(cmd.encode("utf-8")).hexdigest()
                    if name not in baseline or baseline[name][0] != h:
                        added.append({"name": name, "command": cmd[:260]})
        return {
            "entries": [{"name": k, "command": v[:260]} for k, v in sorted(current.items())],
            "baseline_count": len(baseline),
            "added_or_changed": added,
        }

    def accept_baselines(self, owner_id: str, kind: str = "all") -> dict[str, Any]:
        norm = str(kind or "all").strip().lower()
        stamp = _utc_now_iso()
        updated = 0
        with self._db.connect() as conn:
            if norm in {"all", "core_file"}:
                conn.execute("DELETE FROM security_integrity_baselines WHERE owner_id = ? AND kind = 'core_file'", (owner_id,))
                for rel in _CORE_INTEGRITY_FILES:
                    fp = self._project_root / rel
                    if fp.is_file():
                        conn.execute(
                            "INSERT INTO security_integrity_baselines (owner_id, kind, item_key, item_hash, item_value, updated_at) VALUES (?, 'core_file', ?, ?, ?, ?)",
                            (owner_id, rel, _sha256_file(fp), rel, stamp),
                        )
                        updated += 1
            if norm in {"all", "hkcu_run"}:
                conn.execute("DELETE FROM security_integrity_baselines WHERE owner_id = ? AND kind = 'hkcu_run'", (owner_id,))
                for name, cmd in self._startup_provider().items():
                    h = hashlib.sha256(cmd.encode("utf-8")).hexdigest()
                    conn.execute(
                        "INSERT INTO security_integrity_baselines (owner_id, kind, item_key, item_hash, item_value, updated_at) VALUES (?, 'hkcu_run', ?, ?, ?, ?)",
                        (owner_id, name, h, cmd[:500], stamp),
                    )
                    updated += 1
        return {"ok": True, "kind": norm, "updated_entries": updated}

    def get_windows_defense_status(self, *, force_refresh: bool = False) -> dict[str, Any]:
        now_m = time.monotonic()
        if not force_refresh and self._defender_cache.get("checked_at") and (now_m - self._last_defender_mono) < 600.0:
            return dict(self._defender_cache)
        if not self._enable_os_calls:
            return dict(self._defender_cache)
        ps_script = (
            "$av = Get-MpComputerStatus -ErrorAction SilentlyContinue; "
            "$threats = @(Get-MpThreatDetection -ErrorAction SilentlyContinue | Select-Object -First 5 ThreatName,InitialDetectionTime,Resources); "
            "$fw = @(Get-NetFirewallProfile -ErrorAction SilentlyContinue | Select-Object Name,Enabled); "
            "$cmds = @(Get-CimInstance Win32_Process -Filter \"Name='powershell.exe' OR Name='cmd.exe' OR Name='mshta.exe' OR Name='wscript.exe' OR Name='certutil.exe'\" "
            "-ErrorAction SilentlyContinue | Select-Object ProcessId,Name,CommandLine); "
            "@{ "
            "av_enabled = if($av){[bool]$av.AntivirusEnabled}else{$null}; "
            "rt_enabled = if($av){[bool]$av.RealTimeProtectionEnabled}else{$null}; "
            "bm_enabled = if($av){[bool]$av.BehaviorMonitorEnabled}else{$null}; "
            "scan_age = if($av){[int]$av.QuickScanAge}else{$null}; "
            "sig_updated = if($av -and $av.AntivirusSignatureLastUpdated){$av.AntivirusSignatureLastUpdated.ToUniversalTime().ToString('o')}else{''}; "
            "threats = $threats; firewall = $fw; cmds = $cmds "
            "} | ConvertTo-Json -Depth 4 -Compress"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=12.0,
                **hidden_subprocess_kwargs(),
            )
            raw = (proc.stdout or "").strip()
            data = json.loads(raw) if raw else {}
            suspicious_cmds: list[dict[str, Any]] = []
            for row in data.get("cmds") or []:
                if not isinstance(row, dict):
                    continue
                cmdline = str(row.get("CommandLine") or "")
                if cmdline and _OBFUSCATED_CMD_PATTERN.search(cmdline):
                    clean_cmd, _ = redact_secrets(cmdline[:240])
                    suspicious_cmds.append(
                        {"pid": row.get("ProcessId"), "name": row.get("Name"), "command_line": clean_cmd}
                    )
            self._defender_cache = {
                "available": data.get("av_enabled") is not None,
                "antivirus_enabled": data.get("av_enabled"),
                "realtime_enabled": data.get("rt_enabled"),
                "behavior_monitor_enabled": data.get("bm_enabled"),
                "quick_scan_age_days": data.get("scan_age"),
                "signature_updated": str(data.get("sig_updated") or ""),
                "threats": [t for t in (data.get("threats") or []) if isinstance(t, dict)],
                "firewall": [
                    {"name": str(f.get("Name") or ""), "enabled": bool(f.get("Enabled"))}
                    for f in (data.get("firewall") or [])
                    if isinstance(f, dict)
                ],
                "suspicious_cmdlines": suspicious_cmds,
                "checked_at": _utc_now_iso(),
                "error": "",
            }
            self._last_defender_mono = now_m
        except Exception as exc:  # noqa: BLE001
            self._defender_cache["error"] = str(exc)
            self._defender_cache["checked_at"] = _utc_now_iso()
            self._last_defender_mono = now_m
        return dict(self._defender_cache)

    def run_security_scan(self, owner_id: str = "local", *, include_defender: bool = True) -> dict[str, Any]:
        cfg = self.get_settings(owner_id)
        trusted = set(cfg["trusted_apps"])
        findings: list[dict[str, Any]] = []
        alerts_raised = 0

        # 1. Pure-Python Win32 process scan (remote tools & temp-dir executables).
        if cfg["watch_remote_tools"] or cfg["watch_malware_indicators"]:
            for proc in self._process_provider():
                name_low = str(proc.get("name") or "").strip().lower()
                path_low = str(proc.get("path") or "").strip().lower()
                if not name_low or name_low in trusted:
                    continue
                if cfg["watch_remote_tools"] and name_low in _REMOTE_ACCESS_PROCS:
                    findings.append({"rule_code": "remote_access_tool", "app_name": name_low, "path": path_low})
                    if self.raise_alert(
                        owner_id,
                        severity="critical",
                        rule_code="remote_access_tool",
                        title=f"Remote access tool running: {proc.get('name')}",
                        description=f"PID {proc.get('pid')} executing from {path_low or 'unknown path'}. Trust it if intentional.",
                        app_name=name_low,
                    ):
                        alerts_raised += 1
                elif cfg["watch_malware_indicators"] and path_low and any(m in path_low for m in _SUSPICIOUS_PATH_MARKERS):
                    if not any(safe in path_low for safe in _SAFE_UPDATER_SUBSTRINGS):
                        findings.append({"rule_code": "temp_dir_executable", "app_name": name_low, "path": path_low})
                        if self.raise_alert(
                            owner_id,
                            severity="high",
                            rule_code="temp_dir_executable",
                            title=f"Suspicious executable running from Temp/Downloads: {proc.get('name')}",
                            description=f"PID {proc.get('pid')} path: {path_low}",
                            app_name=name_low,
                        ):
                            alerts_raised += 1

        # 2. MARDA core file SHA-256 integrity.
        integrity = {"checked": 0, "baseline_count": 0, "changed_files": []}
        if cfg["watch_file_integrity"]:
            integrity = self._check_core_file_integrity(owner_id, initialize_if_missing=False)
            if integrity["changed_files"]:
                findings.append({"rule_code": "core_file_integrity_changed", "files": integrity["changed_files"]})
                if self.raise_alert(
                    owner_id,
                    severity="critical",
                    rule_code="core_file_integrity_changed",
                    title="MARDA core security file modified",
                    description="Modified: " + ", ".join(integrity["changed_files"]),
                    app_name="marda",
                    capture_screenshot=False,
                ):
                    alerts_raised += 1

        # 3. Startup persistence watcher (HKCU\Run).
        startup = {"entries": [], "baseline_count": 0, "added_or_changed": []}
        if cfg["watch_startup_persistence"]:
            startup = self._check_startup_persistence(owner_id, initialize_if_missing=False)
            if startup["added_or_changed"]:
                names = ", ".join(item["name"] for item in startup["added_or_changed"])
                findings.append({"rule_code": "startup_persistence_added", "entries": startup["added_or_changed"]})
                if self.raise_alert(
                    owner_id,
                    severity="high",
                    rule_code="startup_persistence_added",
                    title=f"New Windows startup entry detected: {names}",
                    description=json.dumps(startup["added_or_changed"])[:500],
                    app_name="registry_run",
                    capture_screenshot=False,
                ):
                    alerts_raised += 1

        # 4. Windows Defender, Firewall & obfuscated shell command-line scan.
        defense = self.get_windows_defense_status(force_refresh=include_defender) if include_defender else dict(self._defender_cache)
        if include_defender and defense.get("available"):
            if defense.get("realtime_enabled") is False or defense.get("antivirus_enabled") is False:
                findings.append({"rule_code": "defender_disabled"})
                if self.raise_alert(
                    owner_id,
                    severity="critical",
                    rule_code="defender_threat_or_disabled",
                    title="Windows Defender real-time protection is OFF",
                    description="Enable Microsoft Defender real-time antivirus protection immediately.",
                    app_name="windows_defender",
                    capture_screenshot=False,
                ):
                    alerts_raised += 1
            if defense.get("threats"):
                findings.append({"rule_code": "defender_threat", "count": len(defense["threats"])})
                if self.raise_alert(
                    owner_id,
                    severity="critical",
                    rule_code="defender_threat_or_disabled",
                    title=f"Windows Defender detected {len(defense['threats'])} threat(s)",
                    description=str(defense["threats"][0].get("ThreatName") or "Active malware detection"),
                    app_name="windows_defender",
                    capture_screenshot=False,
                ):
                    alerts_raised += 1
            if defense.get("suspicious_cmdlines"):
                first = defense["suspicious_cmdlines"][0]
                findings.append({"rule_code": "obfuscated_shell_cmdline", "items": defense["suspicious_cmdlines"]})
                if self.raise_alert(
                    owner_id,
                    severity="critical",
                    rule_code="obfuscated_shell_cmdline",
                    title=f"Obfuscated script / LOLBin detected ({first.get('name')})",
                    description=str(first.get("command_line") or ""),
                    app_name=str(first.get("name") or "powershell.exe"),
                ):
                    alerts_raised += 1

        return {
            "ok": True,
            "checked_at": _utc_now_iso(),
            "findings": findings,
            "alerts_raised": alerts_raised,
            "integrity": integrity,
            "startup": startup,
            "windows_defense": defense,
        }

    def run_defender_quick_scan(self, owner_id: str = "local") -> dict[str, Any]:
        if not self._enable_os_calls:
            return {"ok": False, "started": False, "message": "Defender scan unavailable in this environment."}
        if self._last_quick_scan_status.get("running"):
            return {"ok": True, "started": False, "running": True, "message": "Defender Quick Scan is already running."}

        def _worker() -> None:
            try:
                self._last_quick_scan_status = {"running": True, "last_result": "Running...", "started_at": _utc_now_iso()}
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", "Start-MpScan -ScanType QuickScan"],
                    capture_output=True,
                    text=True,
                    timeout=300.0,
                    **hidden_subprocess_kwargs(),
                )
                msg = "Completed cleanly." if proc.returncode == 0 else (proc.stderr or f"Exit {proc.returncode}").strip()[:200]
                self._last_quick_scan_status = {"running": False, "last_result": msg, "started_at": _utc_now_iso()}
                self.get_windows_defense_status(force_refresh=True)
            except Exception as exc:  # noqa: BLE001
                self._last_quick_scan_status = {"running": False, "last_result": str(exc)[:200], "started_at": _utc_now_iso()}

        threading.Thread(target=_worker, name="marda-defender-scan", daemon=True).start()
        return {"ok": True, "started": True, "running": True, "message": "Windows Defender Quick Scan started silently in background."}

    def inspect_untrusted_text(self, owner_id: str, source: str, text: str) -> dict[str, Any]:
        cfg = self.get_settings(owner_id)
        if not cfg["prompt_injection_guard"]:
            return {"flagged": False, "rules": []}
        detected, rules = detect_prompt_injection(text)
        if detected:
            self.record_activity(
                owner_id,
                event_type="prompt_injection_detected",
                category="security",
                actor=source[:80],
                app_name="marda_shield",
                display_name="Prompt-Injection Shield",
                window_title=f"Flagged input from {source}: {', '.join(rules)}",
                suspicious=True,
                risk_reason=f"Prompt-injection pattern detected ({', '.join(rules)})",
            )
            self.raise_alert(
                owner_id,
                severity="high",
                rule_code="prompt_injection_detected",
                title=f"Prompt-injection attempt blocked/flagged from {source}",
                description=f"Matched rules: {', '.join(rules)}",
                app_name="marda_shield",
                evidence={"source": source, "rules": rules},
                capture_screenshot=False,
            )
        return {"flagged": detected, "rules": rules}

    # ------------------------------------------------------------------
    # Queries & Cleanup
    # ------------------------------------------------------------------
    def list_activity(
        self,
        owner_id: str = "local",
        *,
        category: str = "all",
        suspicious_only: bool = False,
        search: str = "",
        hours: int = 24,
        limit: int = 120,
    ) -> list[dict[str, Any]]:
        cutoff = (_utc_now() - timedelta(hours=max(1, min(720, int(hours))))).isoformat()
        where = ["owner_id = ?", "created_at >= ?"]
        params: list[Any] = [owner_id, cutoff]
        norm_cat = str(category or "all").strip().lower()
        if norm_cat in {"login", "app", "social", "security"}:
            where.append("category = ?")
            params.append(norm_cat)
        if suspicious_only:
            where.append("suspicious = 1")
        if search and search.strip():
            like = f"%{search.strip()}%"
            where.append("(display_name LIKE ? OR app_name LIKE ? OR window_title LIKE ? OR social_platform LIKE ? OR risk_reason LIKE ?)")
            params.extend([like, like, like, like, like])
        params.append(max(1, min(500, int(limit))))
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM laptop_activity_events WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "event_type": str(r["event_type"]),
                "category": str(r["category"]),
                "actor": str(r["actor"] or ""),
                "app_name": str(r["app_name"] or ""),
                "display_name": str(r["display_name"] or ""),
                "window_title": str(r["window_title"] or ""),
                "social_platform": str(r["social_platform"] or ""),
                "suspicious": bool(r["suspicious"]),
                "risk_reason": str(r["risk_reason"] or ""),
                "created_at": str(r["created_at"] or ""),
            }
            for r in rows
        ]

    def list_alerts(self, owner_id: str = "local", *, status: str = "all", limit: int = 80) -> list[dict[str, Any]]:
        where = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        norm = str(status or "all").strip().lower()
        if norm in {"open", "acknowledged", "dismissed", "safe_marked"}:
            where.append("status = ?")
            params.append(norm)
        params.append(max(1, min(300, int(limit))))
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM security_alerts WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        out = []
        for r in rows:
            fname = str(r["screenshot_path"] or "")
            out.append(
                {
                    "id": str(r["id"]),
                    "severity": str(r["severity"]),
                    "rule_code": str(r["rule_code"]),
                    "title": str(r["title"]),
                    "description": str(r["description"] or ""),
                    "app_name": str(r["app_name"] or ""),
                    "window_title": str(r["window_title"] or ""),
                    "social_platform": str(r["social_platform"] or ""),
                    "screenshot_name": fname,
                    "screenshot_url": f"/api/v1/personal/security/evidence/{fname}" if fname and self.resolve_evidence_file(fname) else "",
                    "status": str(r["status"]),
                    "created_at": str(r["created_at"]),
                    "resolved_at": str(r["resolved_at"] or ""),
                }
            )
        return out

    def get_overview(self, owner_id: str = "local") -> dict[str, Any]:
        cfg = self.get_settings(owner_id)
        cutoff_24h = (_utc_now() - timedelta(hours=24)).isoformat()
        with self._db.connect() as conn:
            open_alerts = int(
                conn.execute(
                    "SELECT COUNT(*) FROM security_alerts WHERE owner_id = ? AND status = 'open'",
                    (owner_id,),
                ).fetchone()[0]
            )
            cat_rows = conn.execute(
                """
                SELECT category, COUNT(*) AS cnt, SUM(suspicious) AS susp
                FROM laptop_activity_events
                WHERE owner_id = ? AND created_at >= ?
                GROUP BY category
                """,
                (owner_id, cutoff_24h),
            ).fetchall()
            baseline_counts = {
                str(r["kind"]): int(r["cnt"])
                for r in conn.execute(
                    "SELECT kind, COUNT(*) AS cnt FROM security_integrity_baselines WHERE owner_id = ? GROUP BY kind",
                    (owner_id,),
                ).fetchall()
            }

        counts = {str(r["category"]): int(r["cnt"] or 0) for r in cat_rows}
        susp_24h = sum(int(r["susp"] or 0) for r in cat_rows)
        integrity = self._check_core_file_integrity(owner_id, initialize_if_missing=False)
        startup = self._check_startup_persistence(owner_id, initialize_if_missing=False)
        defense = dict(self._defender_cache)

        score = 100
        if open_alerts > 0:
            score -= min(40, open_alerts * 15)
        if integrity["changed_files"]:
            score -= 25
        if startup["added_or_changed"]:
            score -= 10
        if defense.get("realtime_enabled") is False:
            score -= 25
        if defense.get("threats"):
            score -= 30
        if any(not f.get("enabled") for f in defense.get("firewall") or []):
            score -= 10
        if not cfg["enabled"]:
            score = 30
        score = max(0, min(100, score))

        if open_alerts > 0:
            posture = "Alert Active"
        elif cfg["away_mode"]:
            posture = "Watch Armed"
        elif score < 80:
            posture = "Attention Needed"
        else:
            posture = "Protected"

        evidence_files = len(list(self._evidence_dir.glob("*.jpg")))
        return {
            "posture_score": score,
            "posture_label": posture,
            "open_alerts": open_alerts,
            "suspicious_24h": susp_24h,
            "logins_24h": counts.get("login", 0),
            "apps_24h": counts.get("app", 0),
            "social_24h": counts.get("social", 0),
            "security_events_24h": counts.get("security", 0),
            "evidence_screenshots": evidence_files,
            "settings": cfg,
            "integrity": integrity,
            "startup": startup,
            "baseline_counts": baseline_counts,
            "windows_defense": defense,
            "quick_scan": dict(self._last_quick_scan_status),
            "guardrails": {
                "csp_strict": True,
                "host_rebinding_guard": True,
                "rate_limiting": True,
                "secret_log_redaction": bool(cfg["dlp_secret_redaction"]),
                "prompt_injection_shield": bool(cfg["prompt_injection_guard"]),
                "permission_broker": True,
            },
        }

    def clear_activity_history(self, owner_id: str = "local", *, category: str = "all") -> dict[str, Any]:
        with self._db.connect() as conn:
            if category in {"login", "app", "social", "security"}:
                cur = conn.execute(
                    "DELETE FROM laptop_activity_events WHERE owner_id = ? AND category = ?",
                    (owner_id, category),
                )
            else:
                cur = conn.execute("DELETE FROM laptop_activity_events WHERE owner_id = ?", (owner_id,))
            deleted = int(cur.rowcount or 0)
        return {"ok": True, "deleted": deleted}

    def clear_resolved_alerts(self, owner_id: str = "local") -> dict[str, Any]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT screenshot_path FROM security_alerts WHERE owner_id = ? AND status != 'open'",
                (owner_id,),
            ).fetchall()
            for r in rows:
                fname = str(r["screenshot_path"] or "")
                if fname:
                    f = self.resolve_evidence_file(fname)
                    if f is not None:
                        f.unlink(missing_ok=True)
            cur = conn.execute("DELETE FROM security_alerts WHERE owner_id = ? AND status != 'open'", (owner_id,))
            deleted = int(cur.rowcount or 0)
        return {"ok": True, "deleted": deleted}

    def prune_old_records(self, owner_id: str = "local") -> dict[str, Any]:
        cfg = self.get_settings(owner_id)
        cutoff = (_utc_now() - timedelta(days=int(cfg["retention_days"]))).isoformat()
        with self._db.connect() as conn:
            c1 = conn.execute(
                "DELETE FROM laptop_activity_events WHERE owner_id = ? AND created_at < ?",
                (owner_id, cutoff),
            )
            c2 = conn.execute(
                "DELETE FROM security_alerts WHERE owner_id = ? AND status != 'open' AND created_at < ?",
                (owner_id, cutoff),
            )
        removed_files = 0
        cutoff_ts = time.time() - (int(cfg["retention_days"]) * 86400.0)
        for fp in list(self._evidence_dir.glob("*.jpg")):
            try:
                if fp.stat().st_mtime < cutoff_ts:
                    fp.unlink(missing_ok=True)
                    removed_files += 1
            except OSError:
                pass
        return {
            "ok": True,
            "activity_pruned": int(c1.rowcount or 0),
            "alerts_pruned": int(c2.rowcount or 0),
            "files_pruned": removed_files,
        }
