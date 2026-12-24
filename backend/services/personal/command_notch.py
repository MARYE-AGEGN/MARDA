from __future__ import annotations

import collections
import ctypes
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError

from backend.core.config import Settings
from backend.core.subprocess_utils import hidden_subprocess_kwargs
from backend.database.connection import DatabaseService
from backend.security.credential_store import CredentialStore
from backend.services.personal.settings_store import SettingsStore

logger = logging.getLogger(__name__)

MAX_SHELF_FILE_BYTES = 25 * 1024 * 1024
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_CLIPBOARD_BYTES = 64 * 1024
MAX_UNPINNED_CLIPBOARD = 100
WEATHER_CACHE_TTL_SECONDS = 600.0
LYRICS_CACHE_TTL_SECONDS = 3600.0
FOUNDER_CACHE_TTL_SECONDS = 120.0

_FRIENDLY_APP_NAMES: dict[str, str] = {
    "chrome.exe": "Google Chrome",
    "msedge.exe": "Microsoft Edge",
    "firefox.exe": "Firefox",
    "brave.exe": "Brave",
    "code.exe": "VS Code",
    "cursor.exe": "Cursor",
    "antigravity.exe": "Antigravity IDE",
    "windowsterminal.exe": "Windows Terminal",
    "powershell.exe": "PowerShell",
    "pwsh.exe": "PowerShell",
    "cmd.exe": "Command Prompt",
    "explorer.exe": "File Explorer",
    "telegram.exe": "Telegram",
    "whatsapp.exe": "WhatsApp",
    "discord.exe": "Discord",
    "slack.exe": "Slack",
    "spotify.exe": "Spotify",
    "vlc.exe": "VLC Player",
    "winword.exe": "Microsoft Word",
    "excel.exe": "Microsoft Excel",
    "powerpnt.exe": "PowerPoint",
    "onenote.exe": "OneNote",
    "notepad.exe": "Notepad",
    "acrord32.exe": "Adobe Reader",
    "acrobat.exe": "Adobe Acrobat",
    "wpspdf.exe": "WPS PDF",
    "wps.exe": "WPS Office",
    "zotero.exe": "Zotero",
    "matlab.exe": "MATLAB",
    "python.exe": "Python",
    "pythonw.exe": "Python",
    "obs64.exe": "OBS Studio",
    "notion.exe": "Notion",
    "obsidian.exe": "Obsidian",
    "figma.exe": "Figma",
}

_BLOCKED_FILE_NAMES = frozenset({".env", ".env.local", "credentials.vault", "master.key"})
_LRC_LINE_RE = re.compile(r"\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]")


def _friendly_app_name(exe_name: str) -> str:
    raw = Path(str(exe_name or "")).name
    if not raw:
        return "Unknown"
    mapped = _FRIENDLY_APP_NAMES.get(raw.lower())
    if mapped:
        return mapped
    return raw[:-4] if raw.lower().endswith(".exe") else raw


def _format_duration_hm(total_seconds: int) -> str:
    secs = max(0, int(total_seconds))
    hrs = secs // 3600
    mins = (secs % 3600) // 60
    if hrs > 0:
        return f"{hrs}h {mins}m"
    if mins > 0:
        return f"{mins}m"
    return f"{secs}s"


def _parse_lrc(raw_lrc: str) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    for raw_line in str(raw_lrc or "").splitlines():
        matches = list(_LRC_LINE_RE.finditer(raw_line))
        if not matches:
            continue
        text = raw_line[matches[-1].end():].strip()
        if not text:
            continue
        for m in matches:
            mm = int(m.group(1))
            ss = int(m.group(2))
            frac = m.group(3) or "0"
            if len(frac) == 1:
                ms = int(frac) * 100
            elif len(frac) == 2:
                ms = int(frac) * 10
            else:
                ms = int(frac[:3])
            t_sec = round(mm * 60 + ss + (ms / 1000.0), 2)
            lines.append({"time_sec": t_sec, "text": text})
    lines.sort(key=lambda x: x["time_sec"])
    return lines


def _mask_secret(value: str) -> str:
    s = str(value or "").strip()
    if len(s) <= 8:
        return "••••"
    return f"{s[:4]}…{s[-4:]}"

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_ES_DISPLAY_REQUIRED = 0x00000002
_KEYEVENTF_KEYUP = 0x0002

_MEDIA_VK_CODES: dict[str, int] = {
    "play_pause": 0xB3,
    "next": 0xB0,
    "prev": 0xB1,
    "volume_up": 0xAF,
    "volume_down": 0xAE,
    "volume_mute": 0xAD,
}

_TRACKING_QUERY_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "si",
        "ref_src",
        "ref_url",
        "spm",
    }
)

_SECRET_PATTERNS = (
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"\bsk-[0-9A-Za-z\-_]{20,}"),
    re.compile(r"\bghp_[0-9A-Za-z]{20,}"),
    re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bBearer\s+[0-9A-Za-z\-_\.]{24,}"),
)

_WMO_MAP: dict[int, tuple[str, str]] = {
    0: ("Clear", "sun"),
    1: ("Mostly clear", "partly_cloudy"),
    2: ("Partly cloudy", "partly_cloudy"),
    3: ("Overcast", "cloudy"),
    45: ("Fog", "fog"),
    48: ("Rime fog", "fog"),
    51: ("Light drizzle", "rain"),
    53: ("Drizzle", "rain"),
    55: ("Dense drizzle", "rain"),
    56: ("Freezing drizzle", "rain"),
    57: ("Heavy freezing drizzle", "rain"),
    61: ("Light rain", "rain"),
    63: ("Rain", "rain"),
    65: ("Heavy rain", "rain"),
    66: ("Freezing rain", "rain"),
    67: ("Heavy freezing rain", "rain"),
    71: ("Light snow", "snow"),
    73: ("Snow", "snow"),
    75: ("Heavy snow", "snow"),
    77: ("Snow grains", "snow"),
    80: ("Light showers", "rain"),
    81: ("Showers", "rain"),
    82: ("Heavy showers", "rain"),
    85: ("Snow showers", "snow"),
    86: ("Heavy snow showers", "snow"),
    95: ("Thunderstorm", "storm"),
    96: ("Thunderstorm + hail", "storm"),
    99: ("Severe thunderstorm", "storm"),
}

_FORMAT_SPECS: dict[str, tuple[str, str, str]] = {
    "png": ("PNG", "image/png", ".png"),
    "jpeg": ("JPEG", "image/jpeg", ".jpg"),
    "jpg": ("JPEG", "image/jpeg", ".jpg"),
    "webp": ("WEBP", "image/webp", ".webp"),
    "bmp": ("BMP", "image/bmp", ".bmp"),
    "ico": ("ICO", "image/x-icon", ".ico"),
}

_VALID_FOCUS_MODES = frozenset({"focus", "short_break", "long_break", "countdown", "stopwatch"})


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("sullAvailExtendedVirtual", ctypes.c_uint64),
    ]


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_byte),
        ("BatteryFlag", ctypes.c_byte),
        ("BatteryLifePercent", ctypes.c_byte),
        ("SystemStatusFlag", ctypes.c_byte),
        ("BatteryLifeTime", wintypes.DWORD),
        ("BatteryFullLifeTime", wintypes.DWORD),
    ]


class _MIB_IFROW(ctypes.Structure):
    _fields_ = [
        ("wszName", ctypes.c_wchar * 256),
        ("dwIndex", wintypes.DWORD),
        ("dwType", wintypes.DWORD),
        ("dwMtu", wintypes.DWORD),
        ("dwSpeed", wintypes.DWORD),
        ("dwPhysAddrLen", wintypes.DWORD),
        ("bPhysAddr", ctypes.c_ubyte * 8),
        ("dwAdminStatus", wintypes.DWORD),
        ("dwOperStatus", wintypes.DWORD),
        ("dwLastChange", wintypes.DWORD),
        ("dwInOctets", wintypes.DWORD),
        ("dwInUcastPkts", wintypes.DWORD),
        ("dwInNUcastPkts", wintypes.DWORD),
        ("dwInDiscards", wintypes.DWORD),
        ("dwInErrors", wintypes.DWORD),
        ("dwInUnknownProtos", wintypes.DWORD),
        ("dwOutOctets", wintypes.DWORD),
        ("dwOutUcastPkts", wintypes.DWORD),
        ("dwOutNUcastPkts", wintypes.DWORD),
        ("dwOutDiscards", wintypes.DWORD),
        ("dwOutErrors", wintypes.DWORD),
        ("dwOutQLen", wintypes.DWORD),
        ("dwDescrLen", wintypes.DWORD),
        ("bDescr", ctypes.c_char * 256),
    ]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _filetime_to_int(ft: _FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def _wmo_description(code: int, is_day: bool = True) -> tuple[str, str]:
    label, icon = _WMO_MAP.get(int(code), ("Cloudy", "cloudy"))
    if icon == "sun" and not is_day:
        icon = "moon"
    return label, icon


def _looks_like_secret(text: str) -> bool:
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            return True
    return False


def _sanitize_filename(name: str, fallback: str = "file") -> str:
    base = Path(str(name or fallback)).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return cleaned[:120] if cleaned else fallback


def _pct_delta(current: float, previous: float) -> float | None:
    if previous <= 0:
        return None if current <= 0 else 100.0
    return round(((current - previous) / previous) * 100.0, 1)


def _extract_date_key(raw: str | None) -> str:
    if not raw:
        return ""
    s = str(raw).strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return ""


def _extract_hour(raw: str | None) -> int | None:
    if not raw:
        return None
    s = str(raw).strip()
    if len(s) >= 13 and s[10] in {" ", "T"}:
        try:
            hour = int(s[11:13])
            if 0 <= hour <= 23:
                return hour
        except ValueError:
            return None
    return None


def _format_hour_label(iso_str: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        h = dt.hour % 12 or 12
        ampm = "AM" if dt.hour < 12 else "PM"
        return f"{h} {ampm}"
    except ValueError:
        return iso_str[-5:]


def clean_url(url: str) -> dict[str, Any]:
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("URL must not be empty.")
    parts = urlsplit(raw)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        raise ValueError("Only valid http:// or https:// URLs can be cleaned.")
    removed: list[str] = []
    kept: list[tuple[str, str]] = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        lk = k.lower()
        if lk.startswith("utm_") or lk in _TRACKING_QUERY_PARAMS:
            removed.append(k)
        else:
            kept.append((k, v))
    cleaned = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))
    return {
        "original_url": raw,
        "cleaned_url": cleaned,
        "removed_params": removed,
    }


class CommandNotchService:
    """Backend service powering MARDA's Command Notch & Desktop Utility Suite."""

    def __init__(
        self,
        settings: Settings,
        database: DatabaseService,
        settings_store: SettingsStore,
        *,
        credential_store: CredentialStore | None = None,
        claude_projects_dir: Path | None = None,
        http_transport: httpx.BaseTransport | None = None,
        enable_os_calls: bool | None = None,
    ) -> None:
        self._settings = settings
        self._db = database
        self._settings_store = settings_store
        self._credentials = credential_store
        self._claude_projects_dir = (
            claude_projects_dir
            if claude_projects_dir is not None
            else (Path.home() / ".claude" / "projects")
        )
        self._http_transport = http_transport
        if enable_os_calls is None:
            self._enable_os_calls = os.name == "nt" and not bool(os.getenv("PYTEST_CURRENT_TEST"))
        else:
            self._enable_os_calls = bool(enable_os_calls)

        self._lock = threading.RLock()
        self._prev_cpu: tuple[int, int, int] | None = None
        self._prev_net: tuple[float, int, int] | None = None
        self._net_history: collections.deque[dict[str, Any]] = collections.deque(maxlen=24)
        self._battery_health_cache: tuple[int | None, int | None] | None = None
        self._battery_health_checked = False
        self._keep_awake_active = False
        self._weather_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._lyrics_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._claude_file_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        self._revenue_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._web_analytics_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._screen_time_stop = threading.Event()
        self._screen_time_thread: threading.Thread | None = None
        self._security_guard: Any | None = None

    def attach_security_guard(self, guard: Any | None) -> None:
        self._security_guard = guard

    @property
    def _shelf_dir(self) -> Path:
        p = self._settings.data_dir / "shelf"
        p.mkdir(parents=True, exist_ok=True)
        return p

    # ------------------------------------------------------------------
    # System Telemetry, Keep-Awake & Media Controls
    # ------------------------------------------------------------------
    def _sample_cpu_times(self) -> tuple[int, int, int]:
        idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
        ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        )
        return _filetime_to_int(idle), _filetime_to_int(kernel), _filetime_to_int(user)

    def _compute_cpu_pct(self) -> float:
        if not self._enable_os_calls:
            return 0.0
        try:
            cur = self._sample_cpu_times()
            prev = self._prev_cpu
            if prev is None:
                self._prev_cpu = cur
                time.sleep(0.06)
                cur = self._sample_cpu_times()
                prev = self._prev_cpu
            self._prev_cpu = cur
            di = cur[0] - prev[0]
            dk = cur[1] - prev[1]
            du = cur[2] - prev[2]
            total = dk + du
            if total <= 0:
                return 0.0
            busy = max(0.0, min(1.0, 1.0 - (di / total)))
            return round(busy * 100.0, 1)
        except Exception as exc:  # noqa: BLE001
            logger.debug("CPU sample failed: %s", exc)
            return 0.0

    def _sample_net_bytes(self) -> tuple[int, int]:
        iphlp = ctypes.windll.iphlpapi
        size = wintypes.DWORD(0)
        iphlp.GetIfTable(None, ctypes.byref(size), False)
        if size.value <= 0:
            return 0, 0
        buf = ctypes.create_string_buffer(size.value)
        if iphlp.GetIfTable(buf, ctypes.byref(size), False) != 0:
            return 0, 0
        num = wintypes.DWORD.from_buffer(buf, 0).value
        row_size = ctypes.sizeof(_MIB_IFROW)
        rx = tx = 0
        for i in range(num):
            offset = 4 + i * row_size
            if offset + row_size > size.value:
                break
            row = _MIB_IFROW.from_buffer(buf, offset)
            if row.dwType != 24:  # skip loopback
                rx += int(row.dwInOctets)
                tx += int(row.dwOutOctets)
        return rx, tx

    def _compute_network_rates(self) -> tuple[float, float]:
        if not self._enable_os_calls:
            return 0.0, 0.0
        try:
            now = time.monotonic()
            rx, tx = self._sample_net_bytes()
            prev = self._prev_net
            self._prev_net = (now, rx, tx)
            if prev is None:
                return 0.0, 0.0
            dt = max(0.05, now - prev[0])
            drx = (rx - prev[1]) & 0xFFFFFFFF if rx < prev[1] else (rx - prev[1])
            dtx = (tx - prev[2]) & 0xFFFFFFFF if tx < prev[2] else (tx - prev[2])
            return round((drx / dt) / 1024.0, 1), round((dtx / dt) / 1024.0, 1)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Network sample failed: %s", exc)
            return 0.0, 0.0

    def _read_battery_health_once(self) -> tuple[int | None, int | None]:
        if self._battery_health_checked:
            return self._battery_health_cache or (None, None)
        self._battery_health_checked = True
        if not self._enable_os_calls:
            self._battery_health_cache = (None, None)
            return (None, None)
        try:
            ps_script = (
                "$s=(Get-CimInstance -Namespace root/wmi -ClassName BatteryStaticData -ErrorAction SilentlyContinue | Select-Object -First 1).DesignedCapacity;"
                "$f=(Get-CimInstance -Namespace root/wmi -ClassName BatteryFullChargedCapacity -ErrorAction SilentlyContinue | Select-Object -First 1).FullChargedCapacity;"
                "$c=(Get-CimInstance -Namespace root/wmi -ClassName BatteryCycleCount -ErrorAction SilentlyContinue | Select-Object -First 1).CycleCount;"
                "Write-Output \"$s|$f|$c\""
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=3.5,
                **hidden_subprocess_kwargs(),
            )
            line = (proc.stdout or "").strip().splitlines()[-1] if (proc.stdout or "").strip() else ""
            parts = line.split("|")
            if len(parts) == 3:
                designed = int(parts[0]) if parts[0].strip().isdigit() else 0
                full = int(parts[1]) if parts[1].strip().isdigit() else 0
                cycles = int(parts[2]) if parts[2].strip().isdigit() else None
                health = min(100, round((full / designed) * 100)) if designed > 0 and full > 0 else None
                self._battery_health_cache = (health, cycles if cycles and cycles > 0 else None)
                return self._battery_health_cache
        except Exception as exc:  # noqa: BLE001
            logger.debug("Battery WMI health probe unavailable: %s", exc)
        self._battery_health_cache = (None, None)
        return (None, None)

    def get_system_metrics(self) -> dict[str, Any]:
        with self._lock:
            cpu_pct = self._compute_cpu_pct()
            rx_kbps, tx_kbps = self._compute_network_rates()
            now_label = datetime.now().strftime("%H:%M:%S")
            self._net_history.append({"ts": now_label, "rx_kbps": rx_kbps, "tx_kbps": tx_kbps})
            net_history = list(self._net_history)
            keep_awake = self._keep_awake_active

        mem_load = 0
        mem_total_gb = 0.0
        mem_avail_gb = 0.0
        mem_used_gb = 0.0
        ac_power = True
        battery_pct: int | None = None
        battery_life_min: int | None = None

        if self._enable_os_calls or os.name == "nt":
            try:
                mem = _MEMORYSTATUSEX()
                mem.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
                ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem))
                mem_load = int(mem.dwMemoryLoad)
                mem_total_gb = round(mem.ullTotalPhys / (1024**3), 1)
                mem_avail_gb = round(mem.ullAvailPhys / (1024**3), 1)
                mem_used_gb = round(max(0.0, mem_total_gb - mem_avail_gb), 1)
            except Exception:  # noqa: BLE001
                pass
            try:
                pwr = _SYSTEM_POWER_STATUS()
                ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(pwr))
                ac_power = pwr.ACLineStatus == 1
                battery_pct = None if pwr.BatteryLifePercent == 255 else int(pwr.BatteryLifePercent)
                life_s = int(pwr.BatteryLifeTime)
                battery_life_min = None if life_s in (0, 0xFFFFFFFF) else max(1, life_s // 60)
            except Exception:  # noqa: BLE001
                pass

        disk = shutil.disk_usage(self._settings.data_dir)
        disk_total_gb = round(disk.total / (1024**3), 1)
        disk_free_gb = round(disk.free / (1024**3), 1)
        disk_used_pct = round(((disk.total - disk.free) / disk.total) * 100.0, 1) if disk.total > 0 else 0.0
        disk_drive = self._settings.data_dir.drive or "/"
        health_pct, cycles = self._read_battery_health_once()

        return {
            "cpu_pct": cpu_pct,
            "logical_processors": int(os.cpu_count() or 1),
            "memory_load_pct": mem_load,
            "memory_used_gb": mem_used_gb,
            "memory_total_gb": mem_total_gb,
            "memory_avail_gb": mem_avail_gb,
            "disk_used_pct": disk_used_pct,
            "disk_free_gb": disk_free_gb,
            "disk_total_gb": disk_total_gb,
            "disk_drive": disk_drive,
            "network_rx_kbps": rx_kbps,
            "network_tx_kbps": tx_kbps,
            "network_history": net_history,
            "battery_pct": battery_pct,
            "ac_power": ac_power,
            "battery_life_minutes": battery_life_min,
            "battery_health_pct": health_pct,
            "battery_cycles": cycles,
            "keep_awake_active": keep_awake,
            "sampled_at": _utc_now_iso(),
        }

    def set_keep_awake(self, enabled: bool) -> dict[str, Any]:
        flag = bool(enabled)
        applied = False
        if self._enable_os_calls:
            try:
                state = (
                    _ES_CONTINUOUS | _ES_DISPLAY_REQUIRED | _ES_SYSTEM_REQUIRED
                    if flag
                    else _ES_CONTINUOUS
                )
                ctypes.windll.kernel32.SetThreadExecutionState(state)
                applied = True
            except Exception as exc:  # noqa: BLE001
                logger.warning("SetThreadExecutionState failed: %s", exc)
        with self._lock:
            self._keep_awake_active = flag
        return {
            "ok": True,
            "keep_awake_active": flag,
            "os_applied": applied,
        }

    def shutdown(self) -> None:
        self._screen_time_stop.set()
        if self._keep_awake_active and self._enable_os_calls:
            try:
                ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
            except Exception:  # noqa: BLE001
                pass
        with self._lock:
            self._keep_awake_active = False

    def start_background_trackers(self, owner_id: str = "local") -> None:
        if not self._enable_os_calls:
            return
        with self._lock:
            if self._screen_time_thread is not None and self._screen_time_thread.is_alive():
                return
            self._screen_time_stop.clear()
            self._screen_time_thread = threading.Thread(
                target=self._screen_time_loop,
                args=(owner_id,),
                name="marda-screen-time",
                daemon=True,
            )
            self._screen_time_thread.start()

    def _screen_time_loop(self, owner_id: str) -> None:
        interval = 5
        while not self._screen_time_stop.is_set():
            try:
                self.sample_foreground_once(owner_id, seconds=interval)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Screen time sample error: %s", exc)
            self._screen_time_stop.wait(interval)

    def control_media(self, action: str) -> dict[str, Any]:
        norm = str(action or "").strip().lower()
        vk = _MEDIA_VK_CODES.get(norm)
        if vk is None:
            raise ValueError(
                f"Unsupported media action '{action}'. Expected one of: {', '.join(_MEDIA_VK_CODES)}."
            )
        sent = False
        if self._enable_os_calls:
            try:
                ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
                ctypes.windll.user32.keybd_event(vk, 0, _KEYEVENTF_KEYUP, 0)
                sent = True
            except Exception as exc:  # noqa: BLE001
                logger.warning("Media key dispatch failed for %s: %s", norm, exc)
                return {"ok": False, "action": norm, "sent": False, "error": str(exc)}
        return {"ok": True, "action": norm, "sent": sent}

    # ------------------------------------------------------------------
    # Live Weather (Open-Meteo, zero API key required)
    # ------------------------------------------------------------------
    def get_weather(
        self,
        owner_id: str,
        *,
        city: str | None = None,
        unit: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        cfg = self._settings_store.notch_config(owner_id)
        target_city = (city if city is not None else cfg["weather_city"]).strip() or "Addis Ababa"
        target_unit = (unit if unit is not None else cfg["weather_unit"]).strip().upper()
        if target_unit not in {"C", "F"}:
            target_unit = "C"

        cache_key = (target_city.lower(), target_unit)
        now = time.monotonic()
        with self._lock:
            cached = self._weather_cache.get(cache_key)
            if not force_refresh and cached and (now - cached[0]) < WEATHER_CACHE_TTL_SECONDS:
                return dict(cached[1])

        temp_unit_param = "fahrenheit" if target_unit == "F" else "celsius"
        try:
            with httpx.Client(transport=self._http_transport, timeout=8.0) as client:
                geo_resp = client.get(
                    "https://geocoding-api.open-meteo.com/v1/search",
                    params={"name": target_city, "count": 1, "language": "en", "format": "json"},
                )
                geo_resp.raise_for_status()
                geo_data = geo_resp.json() or {}
                results = geo_data.get("results") or []
                if not results:
                    return {
                        "ok": False,
                        "city": target_city,
                        "country": "",
                        "unit": target_unit,
                        "current": None,
                        "hourly": [],
                        "daily": [],
                        "week_min": None,
                        "week_max": None,
                        "updated_at": _utc_now_iso(),
                        "error": f"City '{target_city}' was not found.",
                    }
                loc = results[0]
                lat = float(loc["latitude"])
                lon = float(loc["longitude"])
                resolved_city = str(loc.get("name") or target_city)
                country = str(loc.get("country") or "")

                fc_resp = client.get(
                    "https://api.open-meteo.com/v1/forecast",
                    params={
                        "latitude": lat,
                        "longitude": lon,
                        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m,is_day",
                        "hourly": "temperature_2m,weather_code,precipitation_probability,is_day",
                        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                        "forecast_hours": 12,
                        "forecast_days": 7,
                        "temperature_unit": temp_unit_param,
                        "wind_speed_unit": "kmh",
                        "timezone": "auto",
                    },
                )
                fc_resp.raise_for_status()
                fc = fc_resp.json() or {}
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "city": target_city,
                "country": "",
                "unit": target_unit,
                "current": None,
                "hourly": [],
                "daily": [],
                "week_min": None,
                "week_max": None,
                "updated_at": _utc_now_iso(),
                "error": f"Weather unavailable: {exc}",
            }

        cur = fc.get("current") or {}
        hourly_raw = fc.get("hourly") or {}
        daily_raw = fc.get("daily") or {}

        cur_is_day = bool(cur.get("is_day", 1))
        cur_cond, cur_icon = _wmo_description(int(cur.get("weather_code") or 0), cur_is_day)

        h_times = hourly_raw.get("time") or []
        h_temps = hourly_raw.get("temperature_2m") or []
        h_codes = hourly_raw.get("weather_code") or []
        h_probs = hourly_raw.get("precipitation_probability") or []
        h_days = hourly_raw.get("is_day") or []

        hourly: list[dict[str, Any]] = []
        for idx in range(min(12, len(h_times))):
            code = int(h_codes[idx]) if idx < len(h_codes) and h_codes[idx] is not None else 0
            is_day_h = bool(h_days[idx]) if idx < len(h_days) else cur_is_day
            _, icon_h = _wmo_description(code, is_day_h)
            hourly.append(
                {
                    "label": "Now" if idx == 0 else _format_hour_label(str(h_times[idx])),
                    "temp": round(float(h_temps[idx])) if idx < len(h_temps) and h_temps[idx] is not None else 0,
                    "icon": icon_h,
                    "rain_prob": int(h_probs[idx]) if idx < len(h_probs) and h_probs[idx] is not None else 0,
                }
            )

        d_times = daily_raw.get("time") or []
        d_codes = daily_raw.get("weather_code") or []
        d_max = daily_raw.get("temperature_2m_max") or []
        d_min = daily_raw.get("temperature_2m_min") or []
        d_probs = daily_raw.get("precipitation_probability_max") or []

        daily: list[dict[str, Any]] = []
        for idx in range(min(7, len(d_times))):
            ds = str(d_times[idx])
            try:
                day_label = "Today" if idx == 0 else datetime.fromisoformat(ds).strftime("%a")
            except ValueError:
                day_label = ds
            code = int(d_codes[idx]) if idx < len(d_codes) and d_codes[idx] is not None else 0
            _, icon_d = _wmo_description(code, True)
            daily.append(
                {
                    "label": day_label,
                    "date": ds,
                    "min": round(float(d_min[idx])) if idx < len(d_min) and d_min[idx] is not None else 0,
                    "max": round(float(d_max[idx])) if idx < len(d_max) and d_max[idx] is not None else 0,
                    "icon": icon_d,
                    "rain_prob": int(d_probs[idx]) if idx < len(d_probs) and d_probs[idx] is not None else 0,
                }
            )

        week_min = min((d["min"] for d in daily), default=None)
        week_max = max((d["max"] for d in daily), default=None)
        today_high = daily[0]["max"] if daily else round(float(cur.get("temperature_2m") or 0))
        today_low = daily[0]["min"] if daily else round(float(cur.get("temperature_2m") or 0))
        today_rain_prob = daily[0]["rain_prob"] if daily else 0

        payload: dict[str, Any] = {
            "ok": True,
            "city": resolved_city,
            "country": country,
            "unit": target_unit,
            "current": {
                "temp": round(float(cur.get("temperature_2m") or 0)),
                "feels_like": round(float(cur.get("apparent_temperature") or 0)),
                "humidity": round(float(cur.get("relative_humidity_2m") or 0)),
                "wind_kmh": round(float(cur.get("wind_speed_10m") or 0)),
                "rain_prob_today": int(today_rain_prob),
                "high": int(today_high),
                "low": int(today_low),
                "condition": cur_cond,
                "icon": cur_icon,
            },
            "hourly": hourly,
            "daily": daily,
            "week_min": week_min,
            "week_max": week_max,
            "updated_at": datetime.now().strftime("%I:%M %p").lstrip("0"),
            "error": "",
        }
        with self._lock:
            self._weather_cache[cache_key] = (now, payload)
        return dict(payload)

    def update_weather_config(self, owner_id: str, *, city: str, unit: str) -> dict[str, Any]:
        clean_city = str(city or "").strip()
        clean_unit = str(unit or "C").strip().upper()
        self._settings_store.set(owner_id, "weather_city", clean_city)
        self._settings_store.set(owner_id, "weather_unit", clean_unit)
        return self.get_weather(owner_id, city=clean_city, unit=clean_unit, force_refresh=True)

    # ------------------------------------------------------------------
    # AI & Productivity Consistency Pulse (16-week heatmap + projects)
    # ------------------------------------------------------------------
    def _safe_rows(self, connection: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> list[sqlite3.Row]:
        try:
            return connection.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []

    def _parse_claude_code_usage(self) -> dict[str, Any]:
        cdir = self._claude_projects_dir
        if cdir is None or not cdir.is_dir():
            return {
                "available": False,
                "files_scanned": 0,
                "day_tokens": {},
                "day_cached": {},
                "day_messages": {},
                "day_tools": {},
                "day_sessions": {},
                "project_tokens_today": {},
                "project_tokens_7d": {},
                "project_tokens_all": {},
                "project_last_seen": {},
            }

        today_dt = datetime.now(timezone.utc).date()
        today_str = today_dt.isoformat()
        week_start_str = (today_dt - timedelta(days=6)).isoformat()

        day_tokens: dict[str, int] = collections.defaultdict(int)
        day_cached: dict[str, int] = collections.defaultdict(int)
        day_messages: dict[str, int] = collections.defaultdict(int)
        day_tools: dict[str, int] = collections.defaultdict(int)
        day_sessions: dict[str, set[str]] = collections.defaultdict(set)
        proj_today: dict[str, int] = collections.defaultdict(int)
        proj_7d: dict[str, int] = collections.defaultdict(int)
        proj_all: dict[str, int] = collections.defaultdict(int)
        proj_last: dict[str, str] = {}

        files = list(cdir.rglob("*.jsonl"))
        for fp in files:
            try:
                st = fp.stat()
            except OSError:
                continue
            key = str(fp)
            with self._lock:
                cached = self._claude_file_cache.get(key)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                parsed = cached[2]
            else:
                f_tok: dict[str, int] = collections.defaultdict(int)
                f_cached: dict[str, int] = collections.defaultdict(int)
                f_msg: dict[str, int] = collections.defaultdict(int)
                f_tools: dict[str, int] = collections.defaultdict(int)
                f_sess: dict[str, set[str]] = collections.defaultdict(set)
                f_proj_day: list[tuple[str, str, int]] = []
                f_proj_last: dict[str, str] = {}
                fallback_proj = fp.parent.name.replace("C--Users-", "").split("-")[-1] or fp.parent.name
                try:
                    with fp.open("r", encoding="utf-8", errors="ignore") as fh:
                        for line in fh:
                            if not line.strip():
                                continue
                            try:
                                obj = json.loads(line)
                            except ValueError:
                                continue
                            if not isinstance(obj, dict):
                                continue
                            ts_raw = str(obj.get("timestamp") or "")
                            ds = _extract_date_key(ts_raw)
                            if not ds:
                                continue
                            cwd = str(obj.get("cwd") or "").strip()
                            proj_name = Path(cwd).name if cwd else fallback_proj
                            if not proj_name:
                                proj_name = fallback_proj
                            if proj_name not in f_proj_last or ts_raw > f_proj_last[proj_name]:
                                f_proj_last[proj_name] = ts_raw[:19].replace("T", " ")

                            sid = str(obj.get("sessionId") or obj.get("session_id") or fp.stem)
                            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                            otype = str(obj.get("type") or "")
                            if otype == "assistant":
                                f_msg[ds] += 1
                                f_sess[ds].add(sid)
                                content = msg.get("content")
                                if isinstance(content, list):
                                    for blk in content:
                                        if isinstance(blk, dict) and blk.get("type") == "tool_use":
                                            f_tools[ds] += 1
                            usage = msg.get("usage")
                            if isinstance(usage, dict):
                                in_t = int(usage.get("input_tokens") or 0)
                                out_t = int(usage.get("output_tokens") or 0)
                                c_read = int(usage.get("cache_read_input_tokens") or 0)
                                c_create = int(usage.get("cache_creation_input_tokens") or 0)
                                tot = in_t + out_t + c_create
                                if tot > 0 or c_read > 0:
                                    f_tok[ds] += tot
                                    f_cached[ds] += c_read
                                    f_sess[ds].add(sid)
                                    f_proj_day.append((proj_name, ds, tot))
                except OSError:
                    continue
                parsed = {
                    "tok": dict(f_tok),
                    "cached": dict(f_cached),
                    "msg": dict(f_msg),
                    "tools": dict(f_tools),
                    "sess": {d: list(s) for d, s in f_sess.items()},
                    "proj_day": f_proj_day,
                    "proj_last": f_proj_last,
                }
                with self._lock:
                    self._claude_file_cache[key] = (st.st_mtime_ns, st.st_size, parsed)

            for d, v in parsed["tok"].items():
                day_tokens[d] += v
            for d, v in parsed["cached"].items():
                day_cached[d] += v
            for d, v in parsed["msg"].items():
                day_messages[d] += v
            for d, v in parsed["tools"].items():
                day_tools[d] += v
            for d, s_list in parsed["sess"].items():
                day_sessions[d].update(s_list)
            for pname, ds, tot in parsed["proj_day"]:
                proj_all[pname] += tot
                if ds == today_str:
                    proj_today[pname] += tot
                if ds >= week_start_str:
                    proj_7d[pname] += tot
            for pname, last_ts in parsed["proj_last"].items():
                if pname not in proj_last or last_ts > proj_last[pname]:
                    proj_last[pname] = last_ts

        return {
            "available": True,
            "files_scanned": len(files),
            "day_tokens": dict(day_tokens),
            "day_cached": dict(day_cached),
            "day_messages": dict(day_messages),
            "day_tools": dict(day_tools),
            "day_sessions": {d: len(s) for d, s in day_sessions.items()},
            "project_tokens_today": dict(proj_today),
            "project_tokens_7d": dict(proj_7d),
            "project_tokens_all": dict(proj_all),
            "project_last_seen": proj_last,
        }

    def get_ai_consistency_pulse(
        self,
        owner_id: str,
        *,
        project_window: str = "today",
        source: str = "combined",
    ) -> dict[str, Any]:
        norm_source = str(source or "combined").strip().lower()
        if norm_source not in {"combined", "marda", "claude_code"}:
            norm_source = "combined"
        today_dt = datetime.now(timezone.utc).date()
        today_str = today_dt.isoformat()
        start_dt = today_dt - timedelta(days=111)
        start_str = start_dt.isoformat()
        win = "7d" if str(project_window or "").strip().lower() in {"7d", "7_days", "week"} else "today"
        win_start = (today_dt - timedelta(days=6)).isoformat() if win == "7d" else today_str

        day_tokens: dict[str, int] = collections.defaultdict(int)
        day_cached: dict[str, int] = collections.defaultdict(int)
        day_events: dict[str, int] = collections.defaultdict(int)
        day_messages: dict[str, int] = collections.defaultdict(int)
        day_tools: dict[str, int] = collections.defaultdict(int)
        day_sessions: dict[str, set[str]] = collections.defaultdict(set)
        day_focus_sec: dict[str, int] = collections.defaultdict(int)
        claude_data = self._parse_claude_code_usage()
        claude_sess_counts: dict[str, int] = collections.defaultdict(int)

        include_marda = norm_source in {"combined", "marda"}
        include_claude = norm_source in {"combined", "claude_code"}

        if include_claude and claude_data["available"]:
            for d, v in claude_data["day_tokens"].items():
                if d >= start_str:
                    day_tokens[d] += v
            for d, v in claude_data["day_cached"].items():
                if d >= start_str:
                    day_cached[d] += v
            for d, v in claude_data["day_messages"].items():
                if d >= start_str:
                    day_messages[d] += v
                    day_events[d] += v
            for d, v in claude_data["day_tools"].items():
                if d >= start_str:
                    day_tools[d] += v
                    day_events[d] += v
            for d, v in claude_data["day_sessions"].items():
                if d >= start_str:
                    claude_sess_counts[d] += v

        project_rows: list[sqlite3.Row] = []
        task_by_proj_win: dict[str, tuple[int, int]] = {}
        kl_by_proj_win: dict[str, int] = {}
        focus_by_proj_win: dict[str, int] = {}
        projects_scope = win

        with self._db.connect() as conn:
            if include_marda:
                for r in self._safe_rows(
                    conn,
                    """
                    SELECT date(created_at) AS d,
                           COALESCE(SUM(input_tokens + output_tokens), 0) AS tok,
                           COALESCE(SUM(cached_input_tokens), 0) AS ctok,
                           COUNT(*) AS cnt
                    FROM ai_usage_ledger
                    WHERE owner_id = ? AND date(created_at) >= date(?)
                    GROUP BY date(created_at)
                    """,
                    (owner_id, start_str),
                ):
                    d = str(r["d"] or "")
                    if d:
                        day_tokens[d] += int(r["tok"] or 0)
                        day_cached[d] += int(r["ctok"] or 0)
                        day_events[d] += int(r["cnt"] or 0)

                for r in self._safe_rows(
                    conn,
                    """
                    SELECT date(created_at) AS d, conversation_id, COUNT(*) AS cnt
                    FROM agent_conversation_turns
                    WHERE owner_id = ? AND date(created_at) >= date(?)
                    GROUP BY date(created_at), conversation_id
                    """,
                    (owner_id, start_str),
                ):
                    d = str(r["d"] or "")
                    if d:
                        c = int(r["cnt"] or 0)
                        day_messages[d] += c
                        day_events[d] += c
                        if r["conversation_id"]:
                            day_sessions[d].add(f"agent:{r['conversation_id']}")

                for r in self._safe_rows(
                    conn,
                    """
                    SELECT date(m.created_at) AS d, m.conversation_id, COUNT(*) AS cnt
                    FROM messages m
                    JOIN conversations c ON c.id = m.conversation_id
                    WHERE c.owner_id = ? AND date(m.created_at) >= date(?)
                    GROUP BY date(m.created_at), m.conversation_id
                    """,
                    (owner_id, start_str),
                ):
                    d = str(r["d"] or "")
                    if d:
                        c = int(r["cnt"] or 0)
                        day_messages[d] += c
                        day_events[d] += c
                        if r["conversation_id"]:
                            day_sessions[d].add(f"chat:{r['conversation_id']}")

                for r in self._safe_rows(
                    conn,
                    """
                    SELECT date(created_at) AS d, COUNT(*) AS cnt
                    FROM tool_execution_audit
                    WHERE owner_id = ? AND date(created_at) >= date(?)
                    GROUP BY date(created_at)
                    """,
                    (owner_id, start_str),
                ):
                    d = str(r["d"] or "")
                    if d:
                        c = int(r["cnt"] or 0)
                        day_tools[d] += c
                        day_events[d] += c

                for r in self._safe_rows(
                    conn,
                    """
                    SELECT date(completed_at) AS d, COALESCE(SUM(actual_seconds), 0) AS secs, COUNT(*) AS cnt
                    FROM utility_focus_sessions
                    WHERE owner_id = ? AND date(completed_at) >= date(?)
                    GROUP BY date(completed_at)
                    """,
                    (owner_id, start_str),
                ):
                    d = str(r["d"] or "")
                    if d:
                        day_focus_sec[d] += int(r["secs"] or 0)
                        day_events[d] += int(r["cnt"] or 0)

                for r in self._safe_rows(
                    conn,
                    """
                    SELECT date(completed_at) AS d, COUNT(*) AS cnt
                    FROM workspace_tasks
                    WHERE owner_id = ? AND status = 'completed' AND completed_at IS NOT NULL AND date(completed_at) >= date(?)
                    GROUP BY date(completed_at)
                    """,
                    (owner_id, start_str),
                ):
                    d = str(r["d"] or "")
                    if d:
                        day_events[d] += int(r["cnt"] or 0)

                project_rows = self._safe_rows(
                    conn,
                    """
                    SELECT id, name, updated_at
                    FROM workspace_projects
                    WHERE owner_id = ? AND status = 'active'
                    ORDER BY updated_at DESC
                    LIMIT 20
                    """,
                    (owner_id,),
                )
                task_by_proj_win = {
                    str(r["project_id"]): (int(r["total"] or 0), int(r["done"] or 0))
                    for r in self._safe_rows(
                        conn,
                        """
                        SELECT project_id,
                               COUNT(*) AS total,
                               SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS done
                        FROM workspace_tasks
                        WHERE owner_id = ? AND project_id IS NOT NULL AND project_id != ''
                          AND date(updated_at) >= date(?)
                        GROUP BY project_id
                        """,
                        (owner_id, win_start),
                    )
                }
                kl_by_proj_win = {
                    str(r["project_id"]): int(r["cnt"] or 0)
                    for r in self._safe_rows(
                        conn,
                        """
                        SELECT project_id, COUNT(*) AS cnt
                        FROM knowledge_items
                        WHERE owner_id = ? AND project_id IS NOT NULL AND project_id != ''
                          AND date(updated_at) >= date(?)
                        GROUP BY project_id
                        """,
                        (owner_id, win_start),
                    )
                }
                focus_by_proj_win = {
                    str(r["project_id"]): int(r["secs"] or 0)
                    for r in self._safe_rows(
                        conn,
                        """
                        SELECT project_id, COALESCE(SUM(actual_seconds), 0) AS secs
                        FROM utility_focus_sessions
                        WHERE owner_id = ? AND project_id != '' AND date(completed_at) >= date(?)
                        GROUP BY project_id
                        """,
                        (owner_id, win_start),
                    )
                }
                has_window_activity = bool(task_by_proj_win or kl_by_proj_win or focus_by_proj_win)
                if not has_window_activity and project_rows:
                    projects_scope = "all_time"
                    task_by_proj_win = {
                        str(r["project_id"]): (int(r["total"] or 0), int(r["done"] or 0))
                        for r in self._safe_rows(
                            conn,
                            """
                            SELECT project_id,
                                   COUNT(*) AS total,
                                   SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS done
                            FROM workspace_tasks
                            WHERE owner_id = ? AND project_id IS NOT NULL AND project_id != ''
                            GROUP BY project_id
                            """,
                            (owner_id,),
                        )
                    }
                    kl_by_proj_win = {
                        str(r["project_id"]): int(r["cnt"] or 0)
                        for r in self._safe_rows(
                            conn,
                            """
                            SELECT project_id, COUNT(*) AS cnt
                            FROM knowledge_items
                            WHERE owner_id = ? AND project_id IS NOT NULL AND project_id != ''
                            GROUP BY project_id
                            """,
                            (owner_id,),
                        )
                    }
                    focus_by_proj_win = {
                        str(r["project_id"]): int(r["secs"] or 0)
                        for r in self._safe_rows(
                            conn,
                            """
                            SELECT project_id, COALESCE(SUM(actual_seconds), 0) AS secs
                            FROM utility_focus_sessions
                            WHERE owner_id = ? AND project_id != ''
                            GROUP BY project_id
                            """,
                            (owner_id,),
                        )
                    }

        # 112-day heatmap
        scores: list[tuple[str, int, int, int]] = []
        max_score = 0
        busiest: dict[str, Any] | None = None
        best_score = 0
        active_days = 0
        for offset in range(112):
            ds = (start_dt + timedelta(days=offset)).isoformat()
            tok = day_tokens.get(ds, 0)
            ev = day_events.get(ds, 0)
            score = tok if tok > 0 else ev * 100
            if tok > 0 or ev > 0:
                active_days += 1
            if score > max_score:
                max_score = score
            if score > best_score:
                best_score = score
                busiest = {"date": ds, "tokens": tok, "events": ev}
            scores.append((ds, tok, ev, score))

        heatmap: list[dict[str, Any]] = []
        for ds, tok, ev, score in scores:
            if score <= 0 or max_score <= 0:
                level = 0
            else:
                ratio = score / max_score
                if ratio >= 0.75:
                    level = 4
                elif ratio >= 0.50:
                    level = 3
                elif ratio >= 0.25:
                    level = 2
                else:
                    level = 1
            heatmap.append({"date": ds, "tokens": tok, "events": ev, "level": level})

        streak = 0
        cursor = today_dt
        if day_events.get(cursor.isoformat(), 0) == 0 and day_tokens.get(cursor.isoformat(), 0) == 0:
            cursor = today_dt - timedelta(days=1)
        while cursor >= start_dt:
            ds = cursor.isoformat()
            if day_events.get(ds, 0) > 0 or day_tokens.get(ds, 0) > 0:
                streak += 1
                cursor -= timedelta(days=1)
            else:
                break

        project_items: list[dict[str, Any]] = []
        if include_marda:
            for pr in project_rows:
                pid = str(pr["id"])
                t_total, t_done = task_by_proj_win.get(pid, (0, 0))
                kl_cnt = kl_by_proj_win.get(pid, 0)
                f_min = round(focus_by_proj_win.get(pid, 0) / 60.0, 1)
                activity = t_total + kl_cnt + (1 if f_min > 0 else 0) + int(f_min // 15)
                project_items.append(
                    {
                        "id": pid,
                        "name": str(pr["name"]),
                        "source": "marda",
                        "tokens": 0,
                        "activity_count": activity,
                        "tasks_completed": t_done,
                        "focus_minutes": f_min,
                        "share_pct": 0.0,
                        "updated_at": str(pr["updated_at"] or ""),
                    }
                )
        if include_claude and claude_data["available"]:
            src_map = claude_data["project_tokens_7d"] if win == "7d" else claude_data["project_tokens_today"]
            if not src_map and claude_data["project_tokens_all"]:
                src_map = claude_data["project_tokens_all"]
                if norm_source == "claude_code":
                    projects_scope = "all_time"
            for pname, tok_val in src_map.items():
                project_items.append(
                    {
                        "id": f"claude:{pname}",
                        "name": pname,
                        "source": "claude_code",
                        "tokens": int(tok_val),
                        "activity_count": int(tok_val),
                        "tasks_completed": 0,
                        "focus_minutes": 0.0,
                        "share_pct": 0.0,
                        "updated_at": claude_data["project_last_seen"].get(pname, ""),
                    }
                )

        if norm_source == "claude_code":
            project_items.sort(key=lambda x: (x["tokens"], x["updated_at"]), reverse=True)
            total_tok = sum(p["tokens"] for p in project_items)
            for p in project_items:
                p["share_pct"] = round((p["tokens"] / total_tok) * 100.0, 1) if total_tok > 0 else 0.0
        else:
            project_items.sort(key=lambda x: (x["tokens"] > 0, x["activity_count"], x["updated_at"]), reverse=True)
            total_act = sum(max(1, p["activity_count"]) if p["tokens"] == 0 else p["tokens"] for p in project_items)
            # Keep clean share percentages within primary metric
            if any(p["tokens"] > 0 for p in project_items) and all(p["tokens"] > 0 for p in project_items):
                total_tok = sum(p["tokens"] for p in project_items)
                for p in project_items:
                    p["share_pct"] = round((p["tokens"] / total_tok) * 100.0, 1) if total_tok > 0 else 0.0
            else:
                total_c = sum(p["activity_count"] for p in project_items)
                for p in project_items:
                    p["share_pct"] = round((p["activity_count"] / total_c) * 100.0, 1) if total_c > 0 else 0.0

        return {
            "source": norm_source,
            "claude_code_available": bool(claude_data["available"]),
            "claude_files_scanned": int(claude_data["files_scanned"]),
            "today": {
                "tokens": day_tokens.get(today_str, 0),
                "cached_tokens": day_cached.get(today_str, 0),
                "messages": day_messages.get(today_str, 0),
                "tool_calls": day_tools.get(today_str, 0),
                "sessions": len(day_sessions.get(today_str, set())) + claude_sess_counts.get(today_str, 0),
                "focus_minutes": round(day_focus_sec.get(today_str, 0) / 60.0, 1),
                "streak_days": streak,
            },
            "heatmap": heatmap,
            "busiest_day": busiest,
            "active_days": active_days,
            "total_days": 112,
            "project_window": win,
            "projects_scope": projects_scope,
            "current_project": project_items[0] if project_items else None,
            "projects": project_items[:6],
        }

    # ------------------------------------------------------------------
    # Workspace & Social Activity Analytics (Today / 7d / 30d)
    # ------------------------------------------------------------------
    def get_workspace_analytics(self, owner_id: str, *, period: str = "today") -> dict[str, Any]:
        norm = str(period or "today").strip().lower()
        if norm in {"7d", "7_days", "week"}:
            norm, days = "7d", 7
        elif norm in {"30d", "30_days", "month"}:
            norm, days = "30d", 30
        else:
            norm, days = "today", 1

        today_dt = datetime.now(timezone.utc).date()
        cur_start = (today_dt - timedelta(days=days - 1)).isoformat()
        cur_end = today_dt.isoformat()
        prev_start = (today_dt - timedelta(days=(days * 2) - 1)).isoformat()
        prev_end = (today_dt - timedelta(days=days)).isoformat()

        def _window_stats(conn: sqlite3.Connection, d_from: str, d_to: str) -> dict[str, Any]:
            social_cnt = int(
                (self._safe_rows(conn, "SELECT COUNT(*) AS c FROM social_inbox_items WHERE owner_id = ? AND date(created_at) BETWEEN date(?) AND date(?)", (owner_id, d_from, d_to)) or [{"c": 0}])[0]["c"] or 0
            )
            msg_cnt = int(
                (self._safe_rows(conn, "SELECT COUNT(*) AS c FROM agent_conversation_turns WHERE owner_id = ? AND date(created_at) BETWEEN date(?) AND date(?)", (owner_id, d_from, d_to)) or [{"c": 0}])[0]["c"] or 0
            )
            chat_msg_cnt = int(
                (self._safe_rows(conn, "SELECT COUNT(*) AS c FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE c.owner_id = ? AND date(m.created_at) BETWEEN date(?) AND date(?)", (owner_id, d_from, d_to)) or [{"c": 0}])[0]["c"] or 0
            )
            ai_req_cnt = int(
                (self._safe_rows(conn, "SELECT COUNT(*) AS c FROM ai_usage_ledger WHERE owner_id = ? AND date(created_at) BETWEEN date(?) AND date(?)", (owner_id, d_from, d_to)) or [{"c": 0}])[0]["c"] or 0
            )
            tasks_done = int(
                (self._safe_rows(conn, "SELECT COUNT(*) AS c FROM workspace_tasks WHERE owner_id = ? AND status = 'completed' AND completed_at IS NOT NULL AND date(completed_at) BETWEEN date(?) AND date(?)", (owner_id, d_from, d_to)) or [{"c": 0}])[0]["c"] or 0
            )
            focus_sec = int(
                (self._safe_rows(conn, "SELECT COALESCE(SUM(actual_seconds), 0) AS s FROM utility_focus_sessions WHERE owner_id = ? AND date(completed_at) BETWEEN date(?) AND date(?)", (owner_id, d_from, d_to)) or [{"s": 0}])[0]["s"] or 0
            )
            kl_cnt = int(
                (self._safe_rows(conn, "SELECT COUNT(*) AS c FROM knowledge_items WHERE owner_id = ? AND date(created_at) BETWEEN date(?) AND date(?)", (owner_id, d_from, d_to)) or [{"c": 0}])[0]["c"] or 0
            )
            notes_cnt = int(
                (self._safe_rows(conn, "SELECT COUNT(*) AS c FROM knowledge_notes WHERE owner_id = ? AND date(created_at) BETWEEN date(?) AND date(?)", (owner_id, d_from, d_to)) or [{"c": 0}])[0]["c"] or 0
            )
            return {
                "interactions": social_cnt + msg_cnt + chat_msg_cnt,
                "ai_requests": ai_req_cnt,
                "tasks_completed": tasks_done,
                "focus_minutes": round(focus_sec / 60.0, 1),
                "knowledge_saved": kl_cnt + notes_cnt,
            }

        with self._db.connect() as conn:
            cur = _window_stats(conn, cur_start, cur_end)
            prev = _window_stats(conn, prev_start, prev_end)

            # Time series buckets
            if days == 1:
                buckets = [0] * 24
                for sql in (
                    "SELECT created_at AS ts FROM ai_usage_ledger WHERE owner_id = ? AND date(created_at) = date(?)",
                    "SELECT created_at AS ts FROM agent_conversation_turns WHERE owner_id = ? AND date(created_at) = date(?)",
                    "SELECT created_at AS ts FROM social_inbox_items WHERE owner_id = ? AND date(created_at) = date(?)",
                    "SELECT created_at AS ts FROM knowledge_items WHERE owner_id = ? AND date(created_at) = date(?)",
                    "SELECT updated_at AS ts FROM workspace_tasks WHERE owner_id = ? AND date(updated_at) = date(?)",
                    "SELECT completed_at AS ts FROM utility_focus_sessions WHERE owner_id = ? AND date(completed_at) = date(?)",
                ):
                    for r in self._safe_rows(conn, sql, (owner_id, cur_end)):
                        hr = _extract_hour(r["ts"])
                        if hr is not None:
                            buckets[hr] += 1
                series = [{"label": f"{h:02d}:00", "count": buckets[h]} for h in range(24)]
            else:
                day_counts: dict[str, int] = collections.defaultdict(int)
                for sql in (
                    "SELECT date(created_at) AS d, COUNT(*) AS c FROM ai_usage_ledger WHERE owner_id = ? AND date(created_at) BETWEEN date(?) AND date(?) GROUP BY date(created_at)",
                    "SELECT date(created_at) AS d, COUNT(*) AS c FROM agent_conversation_turns WHERE owner_id = ? AND date(created_at) BETWEEN date(?) AND date(?) GROUP BY date(created_at)",
                    "SELECT date(created_at) AS d, COUNT(*) AS c FROM social_inbox_items WHERE owner_id = ? AND date(created_at) BETWEEN date(?) AND date(?) GROUP BY date(created_at)",
                    "SELECT date(created_at) AS d, COUNT(*) AS c FROM knowledge_items WHERE owner_id = ? AND date(created_at) BETWEEN date(?) AND date(?) GROUP BY date(created_at)",
                    "SELECT date(updated_at) AS d, COUNT(*) AS c FROM workspace_tasks WHERE owner_id = ? AND date(updated_at) BETWEEN date(?) AND date(?) GROUP BY date(updated_at)",
                    "SELECT date(completed_at) AS d, COUNT(*) AS c FROM utility_focus_sessions WHERE owner_id = ? AND date(completed_at) BETWEEN date(?) AND date(?) GROUP BY date(completed_at)",
                ):
                    for r in self._safe_rows(conn, sql, (owner_id, cur_start, cur_end)):
                        d = _extract_date_key(r["d"])
                        if d:
                            day_counts[d] += int(r["c"] or 0)
                series = []
                for offset in range(days):
                    dt = (today_dt - timedelta(days=days - 1 - offset))
                    series.append({"label": dt.strftime("%b %d"), "count": day_counts.get(dt.isoformat(), 0)})

            # Top areas (projects)
            top_areas: list[dict[str, Any]] = []
            for r in self._safe_rows(
                conn,
                """
                SELECT p.name AS name,
                       (SELECT COUNT(*) FROM workspace_tasks t WHERE t.owner_id = p.owner_id AND t.project_id = p.id) +
                       (SELECT COUNT(*) FROM knowledge_items k WHERE k.owner_id = p.owner_id AND k.project_id = p.id) +
                       (SELECT COUNT(*) FROM utility_focus_sessions f WHERE f.owner_id = p.owner_id AND f.project_id = p.id) AS cnt
                FROM workspace_projects p
                WHERE p.owner_id = ? AND p.status = 'active'
                ORDER BY cnt DESC, p.updated_at DESC
                LIMIT 5
                """,
                (owner_id,),
            ):
                top_areas.append({"label": str(r["name"]), "count": int(r["cnt"] or 0)})

            # Sources breakdown
            source_map: dict[str, int] = collections.defaultdict(int)
            for r in self._safe_rows(
                conn,
                """
                SELECT platform, COUNT(*) AS c
                FROM social_inbox_items
                WHERE owner_id = ? AND date(created_at) BETWEEN date(?) AND date(?)
                GROUP BY platform
                """,
                (owner_id, cur_start, cur_end),
            ):
                plat = str(r["platform"] or "social").title()
                source_map[plat] += int(r["c"] or 0)
            if cur["ai_requests"] > 0:
                source_map["AI Assistant"] += cur["ai_requests"]
            if cur["tasks_completed"] > 0:
                source_map["Tasks"] += cur["tasks_completed"]
            if cur["knowledge_saved"] > 0:
                source_map["Knowledge"] += cur["knowledge_saved"]
            if cur["focus_minutes"] > 0:
                source_map["Focus Timer"] += int(max(1, round(cur["focus_minutes"])))
            voice_cnt = int(
                (self._safe_rows(conn, "SELECT COUNT(*) AS c FROM voice_command_logs WHERE owner_id = ? AND date(created_at) BETWEEN date(?) AND date(?)", (owner_id, cur_start, cur_end)) or [{"c": 0}])[0]["c"] or 0
            )
            if voice_cnt > 0:
                source_map["Voice"] += voice_cnt

            sources = [
                {"label": k, "count": v}
                for k, v in sorted(source_map.items(), key=lambda kv: kv[1], reverse=True)[:6]
            ]

        kpis = [
            {"key": "interactions", "label": "Interactions", "value": cur["interactions"], "delta_pct": _pct_delta(cur["interactions"], prev["interactions"]), "unit": ""},
            {"key": "ai_requests", "label": "AI Requests", "value": cur["ai_requests"], "delta_pct": _pct_delta(cur["ai_requests"], prev["ai_requests"]), "unit": ""},
            {"key": "tasks_completed", "label": "Tasks Done", "value": cur["tasks_completed"], "delta_pct": _pct_delta(cur["tasks_completed"], prev["tasks_completed"]), "unit": ""},
            {"key": "focus_minutes", "label": "Focus Time", "value": cur["focus_minutes"], "delta_pct": _pct_delta(cur["focus_minutes"], prev["focus_minutes"]), "unit": "m"},
            {"key": "knowledge_saved", "label": "Knowledge", "value": cur["knowledge_saved"], "delta_pct": _pct_delta(cur["knowledge_saved"], prev["knowledge_saved"]), "unit": ""},
        ]

        return {
            "period": norm,
            "date_from": cur_start,
            "date_to": cur_end,
            "kpis": kpis,
            "series": series,
            "top_areas": top_areas,
            "sources": sources,
            "updated_at": _utc_now_iso(),
        }

    # ------------------------------------------------------------------
    # Clipboard History & Clean-Link
    # ------------------------------------------------------------------
    def _upsert_clipboard(self, owner_id: str, content: str, *, source_hint: str = "clipboard") -> dict[str, Any] | None:
        raw = str(content or "")
        stripped = raw.strip()
        if not stripped:
            return None
        if len(raw.encode("utf-8", errors="ignore")) > MAX_CLIPBOARD_BYTES:
            return None
        if _looks_like_secret(stripped):
            return None
        kind = "url" if stripped.lower().startswith(("http://", "https://")) and " " not in stripped else "text"
        digest = hashlib.sha256(stripped.encode("utf-8")).hexdigest()
        item_id = str(uuid.uuid4())
        stamp = _utc_now_iso()
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO clipboard_history (id, owner_id, content, content_hash, kind, pinned, source_hint, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
                ON CONFLICT(owner_id, content_hash) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    source_hint = excluded.source_hint
                """,
                (item_id, owner_id, stripped, digest, kind, source_hint, stamp, stamp),
            )
            row = conn.execute(
                "SELECT * FROM clipboard_history WHERE owner_id = ? AND content_hash = ?",
                (owner_id, digest),
            ).fetchone()
            # Keep at most MAX_UNPINNED_CLIPBOARD unpinned entries
            conn.execute(
                """
                DELETE FROM clipboard_history
                WHERE owner_id = ? AND pinned = 0 AND id NOT IN (
                    SELECT id FROM clipboard_history
                    WHERE owner_id = ? AND pinned = 0
                    ORDER BY updated_at DESC
                    LIMIT ?
                )
                """,
                (owner_id, owner_id, MAX_UNPINNED_CLIPBOARD),
            )
        return self._serialize_clipboard(row) if row else None

    @staticmethod
    def _serialize_clipboard(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "content": str(row["content"]),
            "kind": str(row["kind"]),
            "pinned": bool(row["pinned"]),
            "source_hint": str(row["source_hint"] or ""),
            "created_at": str(row["created_at"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    def poll_windows_clipboard(self, owner_id: str) -> dict[str, Any] | None:
        if not self._enable_os_calls:
            return None
        cfg = self._settings_store.notch_config(owner_id)
        if not cfg.get("clipboard_capture_enabled", True):
            return None
        try:
            import win32clipboard

            opened = False
            try:
                win32clipboard.OpenClipboard()
                opened = True
                if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
                    data = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
                    if isinstance(data, str) and data.strip():
                        return self._upsert_clipboard(owner_id, data, source_hint="windows")
            finally:
                if opened:
                    win32clipboard.CloseClipboard()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Clipboard poll skipped: %s", exc)
        return None

    def capture_clipboard_text(self, owner_id: str, content: str, *, clean_if_url: bool = False, source_hint: str = "manual") -> dict[str, Any]:
        text = str(content or "").strip()
        if not text:
            raise ValueError("Clipboard text cannot be empty.")
        if _looks_like_secret(text):
            raise ValueError("Skipped storing content that looks like an API key or secret.")
        if clean_if_url and text.lower().startswith(("http://", "https://")) and " " not in text:
            text = clean_url(text)["cleaned_url"]
        item = self._upsert_clipboard(owner_id, text, source_hint=source_hint)
        if item is None:
            raise ValueError("Clipboard item could not be stored (too large or rejected).")
        return item

    def list_clipboard(self, owner_id: str, *, search: str = "", poll: bool = True, limit: int = 40) -> list[dict[str, Any]]:
        if poll:
            self.poll_windows_clipboard(owner_id)
        q = str(search or "").strip()
        capped = max(1, min(int(limit), 100))
        with self._db.connect() as conn:
            if q:
                rows = conn.execute(
                    """
                    SELECT * FROM clipboard_history
                    WHERE owner_id = ? AND content LIKE ?
                    ORDER BY pinned DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (owner_id, f"%{q}%", capped),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM clipboard_history
                    WHERE owner_id = ?
                    ORDER BY pinned DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (owner_id, capped),
                ).fetchall()
        return [self._serialize_clipboard(r) for r in rows]

    def copy_clipboard_item(self, owner_id: str, item_id: str) -> dict[str, Any]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM clipboard_history WHERE id = ? AND owner_id = ?",
                (item_id, owner_id),
            ).fetchone()
            if row is None:
                raise LookupError("Clipboard item not found.")
            content = str(row["content"])
            conn.execute(
                "UPDATE clipboard_history SET updated_at = ? WHERE id = ? AND owner_id = ?",
                (_utc_now_iso(), item_id, owner_id),
            )
        os_copied = False
        if self._enable_os_calls:
            try:
                import win32clipboard

                win32clipboard.OpenClipboard()
                try:
                    win32clipboard.EmptyClipboard()
                    win32clipboard.SetClipboardData(win32clipboard.CF_UNICODETEXT, content)
                    os_copied = True
                finally:
                    win32clipboard.CloseClipboard()
            except Exception as exc:  # noqa: BLE001
                logger.debug("OS clipboard copy failed: %s", exc)
        return {"ok": True, "id": item_id, "content": content, "os_copied": os_copied}

    def toggle_pin_clipboard(self, owner_id: str, item_id: str) -> dict[str, Any]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM clipboard_history WHERE id = ? AND owner_id = ?",
                (item_id, owner_id),
            ).fetchone()
            if row is None:
                raise LookupError("Clipboard item not found.")
            new_pin = 0 if int(row["pinned"]) else 1
            conn.execute(
                "UPDATE clipboard_history SET pinned = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                (new_pin, _utc_now_iso(), item_id, owner_id),
            )
            updated = conn.execute("SELECT * FROM clipboard_history WHERE id = ?", (item_id,)).fetchone()
        return self._serialize_clipboard(updated)

    def delete_clipboard_item(self, owner_id: str, item_id: str) -> dict[str, Any]:
        with self._db.connect() as conn:
            cur = conn.execute(
                "DELETE FROM clipboard_history WHERE id = ? AND owner_id = ?",
                (item_id, owner_id),
            )
        if cur.rowcount == 0:
            raise LookupError("Clipboard item not found.")
        return {"ok": True, "deleted_id": item_id}

    def clear_unpinned_clipboard(self, owner_id: str) -> dict[str, Any]:
        with self._db.connect() as conn:
            cur = conn.execute(
                "DELETE FROM clipboard_history WHERE owner_id = ? AND pinned = 0",
                (owner_id,),
            )
        return {"ok": True, "removed": int(cur.rowcount or 0)}

    # ------------------------------------------------------------------
    # Quick Scratchpad
    # ------------------------------------------------------------------
    def get_scratchpad(self, owner_id: str) -> dict[str, Any]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT id, title, content, updated_at FROM quick_scratchpad WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
        if row is None:
            return {"title": "Quick Scratchpad", "content": "", "updated_at": ""}
        return {
            "title": str(row["title"] or "Quick Scratchpad"),
            "content": str(row["content"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    def save_scratchpad(self, owner_id: str, *, title: str, content: str) -> dict[str, Any]:
        clean_title = str(title or "Quick Scratchpad").strip()[:120] or "Quick Scratchpad"
        clean_content = str(content or "")[:200_000]
        stamp = _utc_now_iso()
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO quick_scratchpad (id, owner_id, title, content, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    title = excluded.title,
                    content = excluded.content,
                    updated_at = excluded.updated_at
                """,
                (str(uuid.uuid4()), owner_id, clean_title, clean_content, stamp),
            )
        return {"title": clean_title, "content": clean_content, "updated_at": stamp}

    # ------------------------------------------------------------------
    # File & Text Drop Shelf
    # ------------------------------------------------------------------
    @staticmethod
    def _serialize_shelf(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "item_type": str(row["item_type"]),
            "label": str(row["label"]),
            "mime_type": str(row["mime_type"] or ""),
            "size_bytes": int(row["size_bytes"] or 0),
            "text_content": str(row["text_content"] or ""),
            "created_at": str(row["created_at"] or ""),
        }

    def list_shelf(self, owner_id: str) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM utility_shelf_items WHERE owner_id = ? ORDER BY created_at DESC LIMIT 60",
                (owner_id,),
            ).fetchall()
        return [self._serialize_shelf(r) for r in rows]

    def add_shelf_text(self, owner_id: str, *, label: str, text_content: str) -> dict[str, Any]:
        txt = str(text_content or "").strip()
        if not txt:
            raise ValueError("Text snippet cannot be empty.")
        lbl = str(label or txt.splitlines()[0][:60]).strip()[:120] or "Text snippet"
        item_id = str(uuid.uuid4())
        stamp = _utc_now_iso()
        size = len(txt.encode("utf-8"))
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO utility_shelf_items (id, owner_id, item_type, label, file_path, mime_type, size_bytes, text_content, created_at)
                VALUES (?, ?, 'text', ?, '', 'text/plain', ?, ?, ?)
                """,
                (item_id, owner_id, lbl, size, txt[:50_000], stamp),
            )
            row = conn.execute("SELECT * FROM utility_shelf_items WHERE id = ?", (item_id,)).fetchone()
        return self._serialize_shelf(row)

    def add_shelf_file(self, owner_id: str, *, filename: str, mime_type: str, raw_bytes: bytes) -> dict[str, Any]:
        if not raw_bytes:
            raise ValueError("Uploaded file is empty.")
        if len(raw_bytes) > MAX_SHELF_FILE_BYTES:
            raise ValueError("Shelf file exceeds the 25 MB limit.")
        safe_name = _sanitize_filename(filename, fallback="drop_file")
        item_id = str(uuid.uuid4())
        dest = self._shelf_dir / f"{item_id}_{safe_name}"
        dest.write_bytes(raw_bytes)
        stamp = _utc_now_iso()
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO utility_shelf_items (id, owner_id, item_type, label, file_path, mime_type, size_bytes, text_content, created_at)
                VALUES (?, ?, 'file', ?, ?, ?, ?, '', ?)
                """,
                (item_id, owner_id, safe_name, str(dest), mime_type or "application/octet-stream", len(raw_bytes), stamp),
            )
            row = conn.execute("SELECT * FROM utility_shelf_items WHERE id = ?", (item_id,)).fetchone()
        return self._serialize_shelf(row)

    def get_shelf_file(self, owner_id: str, item_id: str) -> tuple[Path, str, str]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM utility_shelf_items WHERE id = ? AND owner_id = ?",
                (item_id, owner_id),
            ).fetchone()
        if row is None or str(row["item_type"]) != "file":
            raise LookupError("Shelf file not found.")
        path = Path(str(row["file_path"] or ""))
        if not path.is_file():
            raise LookupError("Shelf file is missing on disk.")
        return path, str(row["label"]), str(row["mime_type"] or "application/octet-stream")

    def delete_shelf_item(self, owner_id: str, item_id: str) -> dict[str, Any]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT file_path FROM utility_shelf_items WHERE id = ? AND owner_id = ?",
                (item_id, owner_id),
            ).fetchone()
            if row is None:
                raise LookupError("Shelf item not found.")
            fp = str(row["file_path"] or "")
            conn.execute("DELETE FROM utility_shelf_items WHERE id = ? AND owner_id = ?", (item_id, owner_id))
        if fp:
            try:
                Path(fp).unlink(missing_ok=True)
            except OSError:
                pass
        return {"ok": True, "deleted_id": item_id}

    def clear_shelf(self, owner_id: str) -> dict[str, Any]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT file_path FROM utility_shelf_items WHERE owner_id = ?",
                (owner_id,),
            ).fetchall()
            cur = conn.execute("DELETE FROM utility_shelf_items WHERE owner_id = ?", (owner_id,))
        for r in rows:
            fp = str(r["file_path"] or "")
            if fp:
                try:
                    Path(fp).unlink(missing_ok=True)
                except OSError:
                    pass
        return {"ok": True, "removed": int(cur.rowcount or 0)}

    # ------------------------------------------------------------------
    # Local Image Converter (Pillow, zero uploads to external servers)
    # ------------------------------------------------------------------
    @staticmethod
    def convert_image(
        raw_bytes: bytes,
        filename: str,
        *,
        target_format: str,
        quality: int = 88,
        max_width: int | None = None,
    ) -> tuple[bytes, str, str, int, int]:
        if not raw_bytes:
            raise ValueError("No image bytes provided.")
        if len(raw_bytes) > MAX_IMAGE_BYTES:
            raise ValueError("Image exceeds the 25 MB limit.")
        fmt_key = str(target_format or "").strip().lower()
        spec = _FORMAT_SPECS.get(fmt_key)
        if spec is None:
            raise ValueError(f"Unsupported format '{target_format}'. Use PNG, JPEG, WEBP, BMP, or ICO.")
        pil_fmt, mime_type, ext = spec
        safe_q = max(10, min(100, int(quality)))
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                img = ImageOps.exif_transpose(img)
                if max_width is not None and int(max_width) > 0:
                    mw = max(16, min(4096, int(max_width)))
                    if img.width > mw:
                        new_h = max(1, round(img.height * (mw / img.width)))
                        img = img.resize((mw, new_h), Image.Resampling.LANCZOS)
                if pil_fmt in {"JPEG", "BMP"}:
                    if img.mode in {"RGBA", "LA", "P"}:
                        bg = Image.new("RGB", img.size, (255, 255, 255))
                        rgba = img.convert("RGBA")
                        bg.paste(rgba, mask=rgba.split()[-1])
                        img = bg
                    elif img.mode != "RGB":
                        img = img.convert("RGB")
                elif pil_fmt == "ICO":
                    if img.mode != "RGBA":
                        img = img.convert("RGBA")
                    if img.width > 256 or img.height > 256:
                        img.thumbnail((256, 256), Image.Resampling.LANCZOS)
                elif img.mode not in {"RGB", "RGBA"}:
                    img = img.convert("RGBA")

                out = io.BytesIO()
                save_kwargs: dict[str, Any] = {}
                if pil_fmt in {"JPEG", "WEBP"}:
                    save_kwargs["quality"] = safe_q
                img.save(out, format=pil_fmt, **save_kwargs)
                width, height = img.size
        except (UnidentifiedImageError, OSError) as exc:
            raise ValueError(f"Could not decode image: {exc}") from exc

        stem = Path(_sanitize_filename(filename, fallback="image")).stem or "image"
        out_name = f"{stem}{ext}"
        return out.getvalue(), out_name, mime_type, width, height

    # ------------------------------------------------------------------
    # Focus Timer Sessions
    # ------------------------------------------------------------------
    def record_focus_session(
        self,
        owner_id: str,
        *,
        mode: str = "focus",
        label: str = "",
        project_id: str = "",
        planned_minutes: int = 25,
        actual_seconds: int = 0,
        status: str = "completed",
    ) -> dict[str, Any]:
        norm_mode = str(mode or "focus").strip().lower()
        if norm_mode not in _VALID_FOCUS_MODES:
            norm_mode = "focus"
        norm_status = "cancelled" if str(status or "").strip().lower() == "cancelled" else "completed"
        pm = max(1, min(480, int(planned_minutes)))
        sec = max(0, min(86400, int(actual_seconds)))
        now = datetime.now(timezone.utc)
        started_at = (now - timedelta(seconds=sec)).strftime("%Y-%m-%d %H:%M:%S")
        completed_at = now.strftime("%Y-%m-%d %H:%M:%S")
        session_id = str(uuid.uuid4())
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO utility_focus_sessions
                    (id, owner_id, mode, label, project_id, planned_minutes, actual_seconds, status, started_at, completed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    owner_id,
                    norm_mode,
                    str(label or "")[:160],
                    str(project_id or ""),
                    pm,
                    sec,
                    norm_status,
                    started_at,
                    completed_at,
                ),
            )
            row = conn.execute("SELECT * FROM utility_focus_sessions WHERE id = ?", (session_id,)).fetchone()
        return {
            "id": str(row["id"]),
            "mode": str(row["mode"]),
            "label": str(row["label"] or ""),
            "project_id": str(row["project_id"] or ""),
            "planned_minutes": int(row["planned_minutes"] or 25),
            "actual_seconds": int(row["actual_seconds"] or 0),
            "status": str(row["status"]),
            "started_at": str(row["started_at"] or ""),
            "completed_at": str(row["completed_at"] or ""),
        }

    def list_focus_sessions(self, owner_id: str, *, limit: int = 30) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 100))
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM utility_focus_sessions
                WHERE owner_id = ?
                ORDER BY completed_at DESC
                LIMIT ?
                """,
                (owner_id, capped),
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "mode": str(r["mode"]),
                "label": str(r["label"] or ""),
                "project_id": str(r["project_id"] or ""),
                "planned_minutes": int(r["planned_minutes"] or 25),
                "actual_seconds": int(r["actual_seconds"] or 0),
                "status": str(r["status"]),
                "started_at": str(r["started_at"] or ""),
                "completed_at": str(r["completed_at"] or ""),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Real-Time Now Playing (Windows SMTC) & Synced Lyrics (LRCLIB)
    # ------------------------------------------------------------------
    def get_synced_lyrics(
        self,
        *,
        artist: str,
        title: str,
        duration_sec: float | None = None,
    ) -> dict[str, Any]:
        clean_title = str(title or "").strip()
        clean_artist = str(artist or "").strip()
        if not clean_title:
            return {"found": False, "synced": False, "lines": [], "plain_lyrics": "", "source": "lrclib"}

        cache_key = (clean_artist.lower(), clean_title.lower())
        now = time.monotonic()
        with self._lock:
            cached = self._lyrics_cache.get(cache_key)
            if cached and (now - cached[0]) < LYRICS_CACHE_TTL_SECONDS:
                return dict(cached[1])

        hit: dict[str, Any] | None = None
        try:
            with httpx.Client(transport=self._http_transport, timeout=6.0) as client:
                if clean_artist:
                    params: dict[str, Any] = {
                        "track_name": clean_title,
                        "artist_name": clean_artist,
                    }
                    if duration_sec and duration_sec > 0:
                        params["duration"] = int(round(duration_sec))
                    r = client.get("https://lrclib.net/api/get", params=params)
                    if r.status_code == 200:
                        data = r.json()
                        if isinstance(data, dict):
                            hit = data
                if hit is None:
                    q = f"{clean_artist} {clean_title}".strip()
                    r2 = client.get("https://lrclib.net/api/search", params={"q": q})
                    if r2.status_code == 200:
                        rows = r2.json()
                        if isinstance(rows, list) and rows:
                            hit = next(
                                (item for item in rows if isinstance(item, dict) and item.get("syncedLyrics")),
                                rows[0] if isinstance(rows[0], dict) else None,
                            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("LRCLIB lyrics lookup failed: %s", exc)
            return {"found": False, "synced": False, "lines": [], "plain_lyrics": "", "source": "lrclib", "error": str(exc)}

        if not hit:
            res = {"found": False, "synced": False, "lines": [], "plain_lyrics": "", "source": "lrclib"}
        else:
            synced_raw = str(hit.get("syncedLyrics") or "")
            plain_raw = str(hit.get("plainLyrics") or "")
            parsed_lines = _parse_lrc(synced_raw) if synced_raw else []
            res = {
                "found": bool(parsed_lines or plain_raw),
                "synced": bool(parsed_lines),
                "lines": parsed_lines,
                "plain_lyrics": plain_raw,
                "source": "lrclib",
            }
        with self._lock:
            self._lyrics_cache[cache_key] = (now, res)
        return dict(res)

    def get_now_playing(self, *, include_lyrics: bool = True) -> dict[str, Any]:
        if not self._enable_os_calls:
            return {"active": False, "status": "Idle", "title": "", "artist": "", "album": "", "app": "", "position_sec": 0.0, "duration_sec": 0.0, "lyrics": None}
        script = Path(__file__).with_name("win_smtc_probe.ps1")
        if not script.is_file():
            return {"active": False, "status": "Idle", "title": "", "artist": "", "album": "", "app": "", "position_sec": 0.0, "duration_sec": 0.0, "lyrics": None}
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=4.5,
                **hidden_subprocess_kwargs(),
            )
            raw = (proc.stdout or "").strip()
            data = json.loads(raw.splitlines()[-1]) if raw else {"active": False}
        except Exception as exc:  # noqa: BLE001
            logger.debug("SMTC probe failed: %s", exc)
            return {"active": False, "status": "Idle", "title": "", "artist": "", "album": "", "app": "", "position_sec": 0.0, "duration_sec": 0.0, "lyrics": None}

        if not data or not data.get("active"):
            return {"active": False, "status": "Idle", "title": "", "artist": "", "album": "", "app": "", "position_sec": 0.0, "duration_sec": 0.0, "lyrics": None}

        title = str(data.get("title") or "").strip()
        artist = str(data.get("artist") or "").strip()
        dur = float(data.get("duration_sec") or 0.0)
        lyrics = self.get_synced_lyrics(artist=artist, title=title, duration_sec=dur) if (include_lyrics and title) else None
        return {
            "active": True,
            "app": str(data.get("app") or ""),
            "title": title,
            "artist": artist,
            "album": str(data.get("album") or ""),
            "status": str(data.get("status") or "Unknown"),
            "position_sec": float(data.get("position_sec") or 0.0),
            "duration_sec": dur,
            "lyrics": lyrics,
        }

    # ------------------------------------------------------------------
    # Opened Windows & Recently Opened Files Tracker
    # ------------------------------------------------------------------
    def _process_name_from_pid(self, pid: int) -> str:
        if pid <= 0 or os.name != "nt":
            return ""
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return Path(str(buf.value)).name
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
        return ""

    def get_opened_and_recent_files(self, owner_id: str, *, limit: int = 25) -> dict[str, Any]:
        capped = max(1, min(int(limit), 60))
        open_windows: list[dict[str, Any]] = []
        if self._enable_os_calls:
            try:
                import win32gui
                import win32process

                fg_hwnd = win32gui.GetForegroundWindow()

                def _enum_cb(hwnd: int, _ctx: Any) -> bool:
                    if not win32gui.IsWindowVisible(hwnd):
                        return True
                    title = str(win32gui.GetWindowText(hwnd) or "").strip()
                    if not title or title in {"Program Manager", "Settings", "Windows Input Experience"}:
                        return True
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    proc_name = self._process_name_from_pid(int(pid))
                    open_windows.append(
                        {
                            "hwnd": int(hwnd),
                            "title": title[:160],
                            "process": proc_name,
                            "display_app": _friendly_app_name(proc_name),
                            "is_foreground": int(hwnd) == int(fg_hwnd),
                        }
                    )
                    return True

                win32gui.EnumWindows(_enum_cb, None)
                open_windows.sort(key=lambda w: (not w["is_foreground"], w["display_app"].lower()))
                open_windows = open_windows[:20]
            except Exception as exc:  # noqa: BLE001
                logger.debug("Open windows scan failed: %s", exc)

        seen_paths: set[str] = set()
        recent_files: list[dict[str, Any]] = []

        def _push(fp: Path, *, source: str, modified_override: str = "") -> None:
            try:
                resolved = str(fp.resolve())
            except OSError:
                resolved = str(fp)
            norm_key = resolved.lower()
            if norm_key in seen_paths:
                return
            name = fp.name
            if not name or name.lower() in {"desktop.ini", "thumbs.db"} or name.startswith("~$"):
                return
            if name.lower() in _BLOCKED_FILE_NAMES:
                return
            try:
                st = fp.stat()
                size = int(st.st_size)
                mtime = modified_override or datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            except OSError:
                if source != "marda":
                    return
                size = 0
                mtime = modified_override or _utc_now_iso()
            seen_paths.add(norm_key)
            recent_files.append(
                {
                    "path": resolved,
                    "name": name,
                    "extension": fp.suffix.lower().lstrip("."),
                    "folder": str(fp.parent),
                    "size_bytes": size,
                    "modified_at": mtime,
                    "source": source,
                }
            )

        # 1. Explicitly recorded files opened via MARDA
        with self._db.connect() as conn:
            for r in self._safe_rows(
                conn,
                "SELECT file_path, opened_at, source FROM recent_opened_files WHERE owner_id = ? ORDER BY opened_at DESC LIMIT ?",
                (owner_id, capped),
            ):
                _push(Path(str(r["file_path"])), source=str(r["source"] or "marda"), modified_override=str(r["opened_at"] or ""))

        # 2. MARDA shelf files
        try:
            for entry in sorted(self._shelf_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
                if entry.is_file():
                    _push(entry, source="shelf")
        except OSError:
            pass

        # 3. Real Windows Recent & user folders (only when OS calls enabled)
        if self._enable_os_calls:
            candidates = [
                ("windows_recent", Path(os.getenv("APPDATA", "")) / "Microsoft" / "Windows" / "Recent"),
                ("desktop", Path.home() / "Desktop"),
                ("downloads", Path.home() / "Downloads"),
                ("documents", Path.home() / "Documents"),
            ]
            for src, folder in candidates:
                if not folder.is_dir():
                    continue
                try:
                    entries = sorted(
                        [p for p in folder.iterdir() if p.is_file()],
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )[:10]
                    for entry in entries:
                        _push(entry, source=src)
                except OSError:
                    continue

        recent_files.sort(key=lambda x: x["modified_at"], reverse=True)
        return {
            "open_windows": open_windows,
            "recent_files": recent_files[:capped],
            "sampled_at": _utc_now_iso(),
        }

    def open_local_file(
        self,
        owner_id: str,
        *,
        file_path: str,
        reveal_in_explorer: bool = False,
    ) -> dict[str, Any]:
        raw = str(file_path or "").strip()
        if not raw:
            raise ValueError("file_path is required.")
        target = Path(raw).expanduser().resolve()
        if target.name.lower() in _BLOCKED_FILE_NAMES:
            raise PermissionError("Opening sensitive credential files is blocked.")
        allowed_roots = [
            Path.home().resolve(),
            self._settings.data_dir.resolve(),
            self._settings.project_root.resolve(),
        ]
        if not any(target == root or root in target.parents for root in allowed_roots):
            raise PermissionError("File path is outside permitted local user directories.")
        if not target.exists():
            raise FileNotFoundError(f"File not found: {target.name}")

        stamp = _utc_now_iso()
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO recent_opened_files (id, owner_id, file_path, file_name, source, opened_at)
                VALUES (?, ?, ?, ?, 'marda', ?)
                ON CONFLICT(owner_id, file_path) DO UPDATE SET
                    opened_at = excluded.opened_at,
                    source = 'marda'
                """,
                (str(uuid.uuid4()), owner_id, str(target), target.name, stamp),
            )

        launched = False
        if self._enable_os_calls:
            try:
                if reveal_in_explorer:
                    subprocess.Popen(["explorer", f"/select,{target}"])
                else:
                    os.startfile(str(target))  # type: ignore[attr-defined]
                launched = True
            except OSError as exc:
                return {"ok": False, "path": str(target), "name": target.name, "launched": False, "error": str(exc)}
        return {"ok": True, "path": str(target), "name": target.name, "launched": launched, "reveal": bool(reveal_in_explorer)}

    # ------------------------------------------------------------------
    # Real-Time Screen Time Tracker
    # ------------------------------------------------------------------
    def record_screen_time_sample(
        self,
        owner_id: str,
        *,
        app_name: str,
        display_name: str = "",
        window_title: str = "",
        seconds: int = 5,
        day: str | None = None,
    ) -> dict[str, Any]:
        clean_app = str(app_name or "").strip().lower()[:120]
        if not clean_app:
            raise ValueError("app_name is required.")
        disp = (display_name or _friendly_app_name(clean_app))[:120]
        day_key = day or datetime.now(timezone.utc).date().isoformat()
        secs = max(1, min(3600, int(seconds)))
        stamp = _utc_now_iso()
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO screen_time_daily (id, owner_id, day, app_name, display_name, seconds, last_title, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id, day, app_name) DO UPDATE SET
                    seconds = screen_time_daily.seconds + excluded.seconds,
                    display_name = excluded.display_name,
                    last_title = excluded.last_title,
                    updated_at = excluded.updated_at
                """,
                (str(uuid.uuid4()), owner_id, day_key, clean_app, disp, secs, str(window_title or "")[:180], stamp),
            )
        return {"ok": True, "day": day_key, "app_name": clean_app, "display_name": disp, "added_seconds": secs}

    def sample_foreground_once(self, owner_id: str = "local", seconds: int = 5) -> dict[str, Any] | None:
        if not self._enable_os_calls:
            return None
        cfg = self._settings_store.notch_config(owner_id)
        track_screen_time = bool(cfg.get("screen_time_enabled", True))
        guard = self._security_guard
        if not track_screen_time and guard is None:
            return None
        try:
            import win32gui
            import win32process

            locked = False
            try:
                DESKTOP_READOBJECTS = 0x0001
                hdesk = ctypes.windll.user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
                if not hdesk:
                    locked = True
                else:
                    ctypes.windll.user32.CloseDesktop(hdesk)
            except Exception:  # noqa: BLE001
                locked = False

            if locked:
                if guard is not None:
                    try:
                        guard.on_foreground_sample(owner_id, locked=True)
                    except Exception:  # noqa: BLE001
                        pass
                return None

            hwnd = win32gui.GetForegroundWindow()
            if not hwnd:
                return None
            title = str(win32gui.GetWindowText(hwnd) or "").strip()
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc = self._process_name_from_pid(int(pid))
            if not proc:
                return None
            display = _friendly_app_name(proc)
            if guard is not None:
                try:
                    guard.on_foreground_sample(
                        owner_id,
                        app_name=proc,
                        display_name=display,
                        window_title=title,
                        locked=False,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("SecurityGuard foreground hook warning: %s", exc)
            if not track_screen_time:
                return None
            return self.record_screen_time_sample(
                owner_id,
                app_name=proc,
                display_name=display,
                window_title=title,
                seconds=seconds,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Foreground window sample skipped: %s", exc)
            return None

    def get_screen_time(self, owner_id: str, *, period: str = "today") -> dict[str, Any]:
        norm = "7d" if str(period or "today").strip().lower() in {"7d", "7_days", "week"} else "today"
        today_dt = datetime.now(timezone.utc).date()
        today_str = today_dt.isoformat()
        start_str = (today_dt - timedelta(days=6)).isoformat() if norm == "7d" else today_str

        with self._db.connect() as conn:
            app_rows = self._safe_rows(
                conn,
                """
                SELECT app_name, display_name, SUM(seconds) AS secs, MAX(last_title) AS last_title, MAX(updated_at) AS upd
                FROM screen_time_daily
                WHERE owner_id = ? AND day >= ? AND day <= ?
                GROUP BY app_name, display_name
                ORDER BY secs DESC
                LIMIT 10
                """,
                (owner_id, start_str, today_str),
            )
            cur_rows = self._safe_rows(
                conn,
                """
                SELECT app_name, display_name, last_title, updated_at
                FROM screen_time_daily
                WHERE owner_id = ? AND day = ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (owner_id, today_str),
            )
            daily_rows = self._safe_rows(
                conn,
                """
                SELECT day, SUM(seconds) AS secs
                FROM screen_time_daily
                WHERE owner_id = ? AND day >= ? AND day <= ?
                GROUP BY day
                """,
                (owner_id, (today_dt - timedelta(days=6)).isoformat(), today_str),
            )

        total_sec = sum(int(r["secs"] or 0) for r in app_rows)
        apps = [
            {
                "app_name": str(r["app_name"]),
                "display_name": str(r["display_name"]),
                "seconds": int(r["secs"] or 0),
                "formatted": _format_duration_hm(int(r["secs"] or 0)),
                "share_pct": round((int(r["secs"] or 0) / total_sec) * 100.0, 1) if total_sec > 0 else 0.0,
                "last_title": str(r["last_title"] or ""),
            }
            for r in app_rows
        ]
        day_map = {str(r["day"]): int(r["secs"] or 0) for r in daily_rows}
        daily_totals = []
        for offset in range(7):
            dt = today_dt - timedelta(days=6 - offset)
            s_val = day_map.get(dt.isoformat(), 0)
            daily_totals.append(
                {
                    "day": dt.isoformat(),
                    "label": "Today" if offset == 6 else dt.strftime("%a"),
                    "seconds": s_val,
                    "minutes": round(s_val / 60.0, 1),
                }
            )
        current_app = (
            {
                "app_name": str(cur_rows[0]["app_name"]),
                "display_name": str(cur_rows[0]["display_name"]),
                "last_title": str(cur_rows[0]["last_title"] or ""),
                "updated_at": str(cur_rows[0]["updated_at"] or ""),
            }
            if cur_rows
            else None
        )
        return {
            "period": norm,
            "total_seconds": total_sec,
            "total_formatted": _format_duration_hm(total_sec),
            "current_app": current_app,
            "apps": apps,
            "daily_totals": daily_totals,
            "tracking_enabled": bool(self._settings_store.notch_config(owner_id).get("screen_time_enabled", True)),
        }

    # ------------------------------------------------------------------
    # Founder Style: Revenue (Stripe / Polar) & Website Analytics (Plausible / Umami)
    # ------------------------------------------------------------------
    def _rev_cred_key(self, owner_id: str) -> str:
        return f"founder.revenue.{owner_id}"

    def _web_cred_key(self, owner_id: str) -> str:
        return f"founder.analytics.{owner_id}"

    def _load_cred_json(self, key: str) -> dict[str, Any] | None:
        if self._credentials is None:
            return None
        raw = self._credentials.get(key)
        if not raw:
            return None
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None

    def save_founder_revenue_config(self, owner_id: str, *, provider: str, api_key: str) -> dict[str, Any]:
        if self._credentials is None:
            raise RuntimeError("Credential store is unavailable.")
        prov = str(provider or "").strip().lower()
        if prov not in {"stripe", "polar"}:
            raise ValueError("Revenue provider must be 'stripe' or 'polar'.")
        clean_key = str(api_key or "").strip()
        if len(clean_key) < 10:
            raise ValueError("Provide a valid read-only API key.")
        self._credentials.set(self._rev_cred_key(owner_id), json.dumps({"provider": prov, "api_key": clean_key}))
        with self._lock:
            self._revenue_cache.clear()
        return {"ok": True, "configured": True, "provider": prov, "masked_key": _mask_secret(clean_key)}

    def disconnect_founder_revenue(self, owner_id: str) -> dict[str, Any]:
        if self._credentials is not None:
            self._credentials.set(self._rev_cred_key(owner_id), "")
        with self._lock:
            self._revenue_cache.clear()
        return {"ok": True, "configured": False, "provider": None}

    def get_founder_revenue(
        self,
        owner_id: str,
        *,
        period: str = "30d",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        norm = str(period or "30d").strip().lower()
        if norm not in {"today", "7d", "30d"}:
            norm = "30d"
        cfg = self._load_cred_json(self._rev_cred_key(owner_id))
        if not cfg or not cfg.get("api_key"):
            return {
                "configured": False,
                "provider": None,
                "masked_key": "",
                "status": "not_configured",
                "period": norm,
                "currency": "USD",
                "today_amount": 0.0,
                "period_amount": 0.0,
                "sales_count": 0,
                "recent_sales": [],
                "latest_sale_id": "",
                "error": "",
            }

        prov = str(cfg.get("provider") or "").lower()
        api_key = str(cfg.get("api_key") or "")
        cache_key = f"{owner_id}:{prov}:{norm}"
        now = time.monotonic()
        with self._lock:
            cached = self._revenue_cache.get(cache_key)
            if not force_refresh and cached and (now - cached[0]) < FOUNDER_CACHE_TTL_SECONDS:
                return dict(cached[1])

        now_utc = datetime.now(timezone.utc)
        today_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        days = 1 if norm == "today" else (7 if norm == "7d" else 30)
        since_dt = today_start if days == 1 else (today_start - timedelta(days=days - 1))
        since_ts = int(since_dt.timestamp())
        today_ts = int(today_start.timestamp())

        today_amt = 0.0
        period_amt = 0.0
        currency = "USD"
        recent_sales: list[dict[str, Any]] = []
        sales_count = 0

        try:
            with httpx.Client(transport=self._http_transport, timeout=8.0) as client:
                if prov == "stripe":
                    resp = client.get(
                        "https://api.stripe.com/v1/charges",
                        headers={"Authorization": f"Bearer {api_key}"},
                        params={"limit": 100, "created[gte]": since_ts},
                    )
                    resp.raise_for_status()
                    data = resp.json() or {}
                    for ch in data.get("data") or []:
                        if not isinstance(ch, dict):
                            continue
                        if not ch.get("paid") or ch.get("refunded") or ch.get("status") != "succeeded":
                            continue
                        amt = float(ch.get("amount") or 0) / 100.0
                        cur = str(ch.get("currency") or "usd").upper()
                        currency = cur
                        created = int(ch.get("created") or 0)
                        period_amt += amt
                        if created >= today_ts:
                            today_amt += amt
                        sales_count += 1
                        if len(recent_sales) < 10:
                            bd = ch.get("billing_details") if isinstance(ch.get("billing_details"), dict) else {}
                            recent_sales.append(
                                {
                                    "id": str(ch.get("id") or ""),
                                    "amount": round(amt, 2),
                                    "currency": cur,
                                    "customer": str(bd.get("name") or bd.get("email") or "Customer"),
                                    "description": str(ch.get("description") or "Payment"),
                                    "created_at": datetime.fromtimestamp(created, tz=timezone.utc).strftime("%Y-%m-%d %H:%M") if created else "",
                                }
                            )
                elif prov == "polar":
                    resp = client.get(
                        "https://api.polar.sh/v1/orders/",
                        headers={"Authorization": f"Bearer {api_key}"},
                        params={"limit": 100},
                    )
                    resp.raise_for_status()
                    data = resp.json() or {}
                    for od in data.get("items") or []:
                        if not isinstance(od, dict):
                            continue
                        if str(od.get("status") or "").lower() not in {"paid", "succeeded", "completed"}:
                            continue
                        ts_raw = str(od.get("created_at") or "")
                        try:
                            dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                            created = int(dt.timestamp())
                        except ValueError:
                            created = 0
                        if created and created < since_ts:
                            continue
                        amt = float(od.get("net_amount") or od.get("amount") or od.get("total_amount") or 0) / 100.0
                        cur = str(od.get("currency") or "usd").upper()
                        currency = cur
                        period_amt += amt
                        if created >= today_ts:
                            today_amt += amt
                        sales_count += 1
                        if len(recent_sales) < 10:
                            cust = od.get("customer") if isinstance(od.get("customer"), dict) else {}
                            prod = od.get("product") if isinstance(od.get("product"), dict) else {}
                            recent_sales.append(
                                {
                                    "id": str(od.get("id") or ""),
                                    "amount": round(amt, 2),
                                    "currency": cur,
                                    "customer": str(cust.get("name") or cust.get("email") or "Customer"),
                                    "description": str(prod.get("name") or "Order"),
                                    "created_at": ts_raw[:16].replace("T", " "),
                                }
                            )
                else:
                    raise ValueError(f"Unsupported revenue provider '{prov}'.")
        except Exception as exc:  # noqa: BLE001
            return {
                "configured": True,
                "provider": prov,
                "masked_key": _mask_secret(api_key),
                "status": "error",
                "period": norm,
                "currency": currency,
                "today_amount": 0.0,
                "period_amount": 0.0,
                "sales_count": 0,
                "recent_sales": [],
                "latest_sale_id": "",
                "error": f"Revenue fetch failed: {exc}",
            }

        res = {
            "configured": True,
            "provider": prov,
            "masked_key": _mask_secret(api_key),
            "status": "connected",
            "period": norm,
            "currency": currency,
            "today_amount": round(today_amt, 2),
            "period_amount": round(period_amt, 2),
            "sales_count": sales_count,
            "recent_sales": recent_sales,
            "latest_sale_id": recent_sales[0]["id"] if recent_sales else "",
            "error": "",
        }
        with self._lock:
            self._revenue_cache[cache_key] = (now, res)
        return dict(res)

    def save_founder_analytics_config(
        self,
        owner_id: str,
        *,
        provider: str,
        site_id: str,
        api_key: str,
        base_url: str = "",
    ) -> dict[str, Any]:
        if self._credentials is None:
            raise RuntimeError("Credential store is unavailable.")
        prov = str(provider or "").strip().lower()
        if prov not in {"plausible", "umami"}:
            raise ValueError("Analytics provider must be 'plausible' or 'umami'.")
        clean_site = str(site_id or "").strip()
        clean_key = str(api_key or "").strip()
        clean_url = str(base_url or "").strip().rstrip("/")
        if not clean_url:
            clean_url = "https://plausible.io" if prov == "plausible" else "https://api.umami.is"
        if not clean_site or len(clean_key) < 6:
            raise ValueError("Provide a valid site_id and API key.")
        self._credentials.set(
            self._web_cred_key(owner_id),
            json.dumps({"provider": prov, "site_id": clean_site, "api_key": clean_key, "base_url": clean_url}),
        )
        with self._lock:
            self._web_analytics_cache.clear()
        return {"ok": True, "configured": True, "provider": prov, "site_id": clean_site, "base_url": clean_url, "masked_key": _mask_secret(clean_key)}

    def disconnect_founder_analytics(self, owner_id: str) -> dict[str, Any]:
        if self._credentials is not None:
            self._credentials.set(self._web_cred_key(owner_id), "")
        with self._lock:
            self._web_analytics_cache.clear()
        return {"ok": True, "configured": False, "provider": None}

    def get_founder_web_analytics(
        self,
        owner_id: str,
        *,
        period: str = "today",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        norm = str(period or "today").strip().lower()
        if norm not in {"today", "7d", "30d"}:
            norm = "today"
        cfg = self._load_cred_json(self._web_cred_key(owner_id))
        if not cfg or not cfg.get("api_key") or not cfg.get("site_id"):
            return {
                "configured": False,
                "provider": None,
                "site_id": "",
                "base_url": "",
                "masked_key": "",
                "status": "not_configured",
                "period": norm,
                "visitors": 0,
                "pageviews": 0,
                "bounce_rate": 0.0,
                "visit_duration_sec": 0,
                "series": [],
                "top_pages": [],
                "sources": [],
                "error": "",
            }

        prov = str(cfg.get("provider") or "").lower()
        site_id = str(cfg.get("site_id") or "")
        api_key = str(cfg.get("api_key") or "")
        base_url = str(cfg.get("base_url") or ("https://plausible.io" if prov == "plausible" else "https://api.umami.is")).rstrip("/")
        cache_key = f"{owner_id}:{prov}:{site_id}:{norm}"
        now = time.monotonic()
        with self._lock:
            cached = self._web_analytics_cache.get(cache_key)
            if not force_refresh and cached and (now - cached[0]) < FOUNDER_CACHE_TTL_SECONDS:
                return dict(cached[1])

        try:
            with httpx.Client(transport=self._http_transport, timeout=8.0) as client:
                headers = {"Authorization": f"Bearer {api_key}"}
                if prov == "plausible":
                    p_period = "day" if norm == "today" else norm
                    agg = client.get(
                        f"{base_url}/api/v1/stats/aggregate",
                        headers=headers,
                        params={"site_id": site_id, "period": p_period, "metrics": "visitors,pageviews,bounce_rate,visit_duration"},
                    )
                    agg.raise_for_status()
                    res_agg = (agg.json() or {}).get("results") or {}
                    visitors = int(((res_agg.get("visitors") or {}).get("value")) or 0)
                    pageviews = int(((res_agg.get("pageviews") or {}).get("value")) or 0)
                    bounce = float(((res_agg.get("bounce_rate") or {}).get("value")) or 0.0)
                    dur_s = int(((res_agg.get("visit_duration") or {}).get("value")) or 0)

                    ts_r = client.get(
                        f"{base_url}/api/v1/stats/timeseries",
                        headers=headers,
                        params={"site_id": site_id, "period": p_period, "metrics": "visitors"},
                    )
                    ts_r.raise_for_status()
                    series = [
                        {"label": str(pt.get("date") or "")[-5:], "count": int(pt.get("visitors") or 0)}
                        for pt in ((ts_r.json() or {}).get("results") or [])
                    ]

                    pg_r = client.get(
                        f"{base_url}/api/v1/stats/breakdown",
                        headers=headers,
                        params={"site_id": site_id, "period": p_period, "property": "event:page", "limit": 6},
                    )
                    pg_r.raise_for_status()
                    top_pages = [
                        {"label": str(it.get("page") or "/"), "count": int(it.get("visitors") or 0)}
                        for it in ((pg_r.json() or {}).get("results") or [])
                    ]

                    src_r = client.get(
                        f"{base_url}/api/v1/stats/breakdown",
                        headers=headers,
                        params={"site_id": site_id, "period": p_period, "property": "visit:source", "limit": 6},
                    )
                    src_r.raise_for_status()
                    sources = [
                        {"label": str(it.get("source") or "Direct"), "count": int(it.get("visitors") or 0)}
                        for it in ((src_r.json() or {}).get("results") or [])
                    ]
                elif prov == "umami":
                    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                    span_days = 1 if norm == "today" else (7 if norm == "7d" else 30)
                    start_ms = now_ms - span_days * 86400 * 1000
                    st_r = client.get(
                        f"{base_url}/api/websites/{site_id}/stats",
                        headers=headers,
                        params={"startAt": start_ms, "endAt": now_ms},
                    )
                    st_r.raise_for_status()
                    st_j = st_r.json() or {}
                    visitors = int(((st_j.get("visitors") or {}).get("value")) or 0)
                    pageviews = int(((st_j.get("pageviews") or {}).get("value")) or 0)
                    bounces = int(((st_j.get("bounces") or {}).get("value")) or 0)
                    tot_time = int(((st_j.get("totaltime") or {}).get("value")) or 0)
                    bounce = round((bounces / visitors) * 100.0, 1) if visitors > 0 else 0.0
                    dur_s = int(tot_time / visitors) if visitors > 0 else 0

                    pv_r = client.get(
                        f"{base_url}/api/websites/{site_id}/pageviews",
                        headers=headers,
                        params={"startAt": start_ms, "endAt": now_ms, "unit": "hour" if norm == "today" else "day"},
                    )
                    pv_r.raise_for_status()
                    series = [
                        {"label": str(pt.get("x") or "")[-5:], "count": int(pt.get("y") or 0)}
                        for pt in ((pv_r.json() or {}).get("sessions") or [])
                    ]

                    url_r = client.get(
                        f"{base_url}/api/websites/{site_id}/metrics",
                        headers=headers,
                        params={"startAt": start_ms, "endAt": now_ms, "type": "url", "limit": 6},
                    )
                    url_r.raise_for_status()
                    top_pages = [{"label": str(it.get("x") or "/"), "count": int(it.get("y") or 0)} for it in (url_r.json() or [])]

                    ref_r = client.get(
                        f"{base_url}/api/websites/{site_id}/metrics",
                        headers=headers,
                        params={"startAt": start_ms, "endAt": now_ms, "type": "referrer", "limit": 6},
                    )
                    ref_r.raise_for_status()
                    sources = [{"label": str(it.get("x") or "Direct"), "count": int(it.get("y") or 0)} for it in (ref_r.json() or [])]
                else:
                    raise ValueError(f"Unsupported analytics provider '{prov}'.")
        except Exception as exc:  # noqa: BLE001
            return {
                "configured": True,
                "provider": prov,
                "site_id": site_id,
                "base_url": base_url,
                "masked_key": _mask_secret(api_key),
                "status": "error",
                "period": norm,
                "visitors": 0,
                "pageviews": 0,
                "bounce_rate": 0.0,
                "visit_duration_sec": 0,
                "series": [],
                "top_pages": [],
                "sources": [],
                "error": f"Web analytics fetch failed: {exc}",
            }

        res = {
            "configured": True,
            "provider": prov,
            "site_id": site_id,
            "base_url": base_url,
            "masked_key": _mask_secret(api_key),
            "status": "connected",
            "period": norm,
            "visitors": visitors,
            "pageviews": pageviews,
            "bounce_rate": round(bounce, 1),
            "visit_duration_sec": dur_s,
            "series": series,
            "top_pages": top_pages,
            "sources": sources,
            "error": "",
        }
        with self._lock:
            self._web_analytics_cache[cache_key] = (now, res)
        return dict(res)
