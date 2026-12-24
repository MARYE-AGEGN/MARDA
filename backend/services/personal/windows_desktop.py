from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import time
try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlsplit

import httpx
from PIL import Image, ImageGrab, UnidentifiedImageError

from backend.core.config import Settings
from backend.core.subprocess_utils import hidden_subprocess_kwargs
from backend.services.personal.desktop_bridge import (
    DesktopBridgeClient,
    inspect_current_process_session,
    inspect_key_processes,
    running_pids_for_process_names,
)
from backend.services.personal.permissions import PermissionBroker
from backend.services.personal.text import extractive_summary, tokenize
from backend.services.personal.windows_bluetooth import WindowsBluetoothController

logger = logging.getLogger(__name__)

DESKTOP_CONTROLLER_DISCONNECTED_MSG = (
    "My Windows desktop controller is not connected to your active desktop session."
)


class DesktopSessionUnavailableError(RuntimeError):
    """Raised when MARDA lacks access to the active interactive Windows desktop session."""

_SKIP_DIR_NAMES = {".git", "__pycache__", "node_modules", ".venv", "venv", "$recycle.bin", "system volume information"}
_BLOCKED_FILE_NAMES = {".env", ".env.local", "credentials.vault", "master.key"}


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


def _win32_modules():
    import win32con
    import win32gui
    import win32process
    import win32ui

    return win32gui, win32con, win32process, win32ui


def _process_path_for_pid(pid: int) -> str:
    if pid <= 0:
        return ""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return str(buf.value)
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)
    return ""


def _process_name_for_pid(pid: int) -> str:
    path = _process_path_for_pid(pid)
    return Path(path).name if path else ""


def _is_marda_window(title: str, process: str = "") -> bool:
    t = (title or "").strip().lower()
    if not t:
        return False
    if "127.0.0.1:8000" in t or "localhost:8000" in t:
        return True
    p = (process or "").strip().lower()
    browser_hosts = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "electron.exe", "msedgewebview2.exe"}
    if p and p not in browser_hosts:
        return False
    return t.startswith("marda") or "marda —" in t or "marda -" in t or "personal workspace" in t


class WindowsDesktopService:
    """Safe Windows desktop, installed-app discovery, window, screenshot, file, and Chrome DevTools automation."""

    ALLOWED_APPS = ("chrome", "edge", "notepad", "explorer", "calculator", "paint", "whatsapp", "telegram", "gmail", "bluetooth")
    _CORE_APPS = ("chrome", "edge", "notepad", "explorer", "calculator", "paint")
    _BLOCKED_BINARIES = frozenset({
        "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
        "bash", "bash.exe", "sh", "zsh", "wscript", "wscript.exe", "cscript", "cscript.exe",
        "mshta", "mshta.exe", "regedit", "regedit.exe", "reg", "reg.exe",
        "format", "diskpart", "bcdedit", "net", "net1", "sc", "schtasks",
        "wmic", "rundll32", "msiexec", "taskkill", "shutdown", "cipher",
    })

    def __init__(
        self,
        settings: Settings,
        broker: PermissionBroker,
        *,
        transport: httpx.BaseTransport | None = None,
        enforce_interactive_session: bool = False,
        use_bridge: bool = True,
    ) -> None:
        self._settings = settings
        self._broker = broker
        self._transport = transport
        self._enforce_interactive_session = bool(enforce_interactive_session)
        self._bridge: DesktopBridgeClient | None = (
            DesktopBridgeClient(settings.data_dir) if use_bridge else None
        )
        self._active_chrome_debug_port: int = 9222
        self._managed_chrome_hwnd: int | None = None
        self._last_app_hwnds: dict[str, int] = {}
        self._installed_apps_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._last_screenshot: dict[str, Any] | None = None
        self._last_folder_results: list[dict[str, Any]] = []
        self._last_search_query: str = ""
        self._last_search_results: list[dict[str, Any]] = []
        self._last_search_captcha: bool = False
        self._last_page_content: dict[str, Any] | None = None
        self._bluetooth = WindowsBluetoothController()
        broker.register("desktop.app.close", self._exec_close_application)

    def session_diagnostics(self) -> dict[str, Any]:
        """Inspect Win32 session & desktop ownership for MARDA backend, optional bridge, and running apps."""
        backend_sess = inspect_current_process_session()
        bridge_st = (
            self._bridge.status()
            if self._bridge is not None
            else {
                "connected": False,
                "on_active_interactive_desktop": False,
                "bridge_pid": None,
                "bridge_session_id": None,
                "bridge_desktop": "",
                "active_input_desktop": "",
                "port": None,
                "error": "Bridge client disabled in this instance.",
            }
        )
        if bridge_st.get("connected") and bridge_st.get("on_active_interactive_desktop"):
            mode = "interactive_bridge"
            connected = True
        elif backend_sess.get("on_active_interactive_desktop"):
            mode = "direct_interactive"
            connected = True
        else:
            mode = "isolated_disconnected"
            connected = False
        return {
            "controller_connected": connected,
            "effective_mode": mode,
            "enforce_interactive_session": self._enforce_interactive_session,
            "message": "" if connected else DESKTOP_CONTROLLER_DISCONNECTED_MSG,
            "backend": backend_sess,
            "bridge": bridge_st,
            "processes": inspect_key_processes(),
        }

    def _dispatch_interactive(self, action: str, params: dict[str, Any] | None = None) -> tuple[bool, Any]:
        """Route desktop operations through the user-session bridge when available, or verify local session access."""
        if self._bridge is not None:
            st = self._bridge.status()
            if st.get("connected") and st.get("on_active_interactive_desktop"):
                return True, self._bridge.call(action, params)
        if self._enforce_interactive_session:
            backend_sess = inspect_current_process_session()
            if not backend_sess.get("on_active_interactive_desktop"):
                raise DesktopSessionUnavailableError(DESKTOP_CONTROLLER_DISCONNECTED_MSG)
        return False, None

    def active_chrome_debug_port(self) -> int:
        return int(self._active_chrome_debug_port)

    @staticmethod
    def _is_tcp_port_free(port: int) -> bool:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", int(port)))
                return True
        except OSError:
            return False

    def _pick_chrome_debug_port(self, preferred: int | None = None) -> int:
        if self._transport is not None:
            return int(preferred or self._active_chrome_debug_port or 9222)
        candidates: list[int] = []
        for c in (preferred, self._active_chrome_debug_port, 9222):
            if c is not None and int(c) not in candidates:
                candidates.append(int(c))
        dev_file = self.chrome_profile_dir() / "DevToolsActivePort"
        if dev_file.is_file():
            try:
                first_line = dev_file.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
                if first_line.isdigit() and int(first_line) not in candidates:
                    candidates.append(int(first_line))
            except Exception:  # noqa: BLE001
                pass
        for port in candidates:
            if self._chrome_raw_tabs(debug_port=port).get("connected"):
                self._active_chrome_debug_port = port
                return port
            if self._is_tcp_port_free(port):
                self._active_chrome_debug_port = port
                return port
        for port in range(9224, 9320):
            if self._is_tcp_port_free(port):
                self._active_chrome_debug_port = port
                return port
        return int(preferred or 9222)

    def screenshots_dir(self) -> Path:
        path = self._settings.data_dir / "screenshots"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def chrome_profile_dir(self) -> Path:
        path = self._settings.data_dir / "chrome-profile"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def _known_user_folders() -> dict[str, Path]:
        home = Path.home()
        defaults = {
            "desktop": home / "Desktop",
            "documents": home / "Documents",
            "downloads": home / "Downloads",
            "pictures": home / "Pictures",
        }
        reg_keys = {
            "Personal": "documents",
            "Desktop": "desktop",
            "My Pictures": "pictures",
            "{374DE290-123F-4565-9164-39C4925E467B}": "downloads",
        }
        if winreg is not None:
            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
                ) as key:
                    for reg_name, folder_key in reg_keys.items():
                        try:
                            val, _ = winreg.QueryValueEx(key, reg_name)
                            cand = Path(os.path.expandvars(str(val or "").strip()))
                            if cand.is_dir():
                                defaults[folder_key] = cand
                        except OSError:
                            continue
            except OSError:
                pass
        return defaults

    def permitted_roots(self) -> list[Path]:
        known = self._known_user_folders()
        candidates = [
            known["desktop"],
            known["documents"],
            known["downloads"],
            known["pictures"],
            self._settings.project_root,
            self._settings.data_dir,
        ]
        unique: list[Path] = []
        seen: set[str] = set()
        for p in candidates:
            try:
                resolved = p.resolve()
            except OSError:
                continue
            key = str(resolved).lower()
            if resolved.is_dir() and key not in seen:
                seen.add(key)
                unique.append(resolved)
        return unique

    def _is_permitted_path(self, target: Path) -> bool:
        try:
            resolved = target.resolve()
        except OSError:
            return False
        if resolved.name.lower() in _BLOCKED_FILE_NAMES:
            return False
        for root in self.permitted_roots():
            if resolved == root or root in resolved.parents:
                return True
        return False

    # -------------------------------------------------------- App Launching
    @staticmethod
    def _canonical_app_name(app_key: str) -> str | None:
        norm = (app_key or "").strip().lower()
        if not norm:
            return None
        aliases = {
            "google chrome": "chrome",
            "chrome": "chrome",
            "chrome.exe": "chrome",
            "microsoft edge": "edge",
            "edge": "edge",
            "msedge": "edge",
            "msedge.exe": "edge",
            "notepad": "notepad",
            "notepad.exe": "notepad",
            "explorer": "explorer",
            "explorer.exe": "explorer",
            "file explorer": "explorer",
            "windows explorer": "explorer",
            "calc": "calculator",
            "calc.exe": "calculator",
            "calculator": "calculator",
            "mspaint": "paint",
            "mspaint.exe": "paint",
            "paint": "paint",
            "whatsapp": "whatsapp",
            "whatsapp desktop": "whatsapp",
            "whatsapp.exe": "whatsapp",
            "whatsapp.root": "whatsapp",
            "telegram": "telegram",
            "telegram desktop": "telegram",
            "telegram.exe": "telegram",
            "gmail": "gmail",
            "google mail": "gmail",
        }
        if norm in aliases:
            return aliases[norm]
        cleaned = re.sub(r"\.exe$", "", norm).strip()
        if cleaned in aliases:
            return aliases[cleaned]
        return cleaned or None

    def discover_installed_applications(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        """Discover actual installed Windows apps via StartApps, Start Menu .lnk, App Paths registry, and user install dirs."""
        now_mono = time.monotonic()
        if not refresh and self._installed_apps_cache and (now_mono - self._installed_apps_cache[0]) < 60.0:
            return list(self._installed_apps_cache[1])

        discovered: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()

        def _add(entry: dict[str, Any]) -> None:
            key = (str(entry.get("kind") or ""), str(entry.get("app_id") or entry.get("executable") or entry.get("path") or "").lower())
            if not key[1] or key in seen_keys:
                return
            seen_keys.add(key)
            discovered.append(entry)

        # 1. Verified native desktop installations (Telegram Desktop, WhatsApp legacy, Chrome, Edge)
        known_disk_bins = (
            ("telegram", "Telegram Desktop", Path(os.environ.get("APPDATA", "")) / "Telegram Desktop/Telegram.exe"),
            ("telegram", "Telegram Desktop", Path(os.environ.get("LOCALAPPDATA", "")) / "Telegram Desktop/Telegram.exe"),
            ("whatsapp", "WhatsApp", Path(os.environ.get("LOCALAPPDATA", "")) / "WhatsApp/WhatsApp.exe"),
            ("chrome", "Google Chrome", Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe"),
            ("chrome", "Google Chrome", Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe"),
            ("edge", "Microsoft Edge", Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe"),
        )
        for canonical, label, cand in known_disk_bins:
            try:
                if cand.is_file():
                    _add({"canonical": canonical, "name": label, "kind": "exe", "executable": str(cand), "app_id": "", "source": "disk_path"})
            except OSError:
                continue

        # 2. Windows Store / MSIX / StartApps via PowerShell Get-StartApps
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"],
                capture_output=True,
                text=True,
                timeout=6.0,
                **hidden_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw_apps = json.loads(proc.stdout.strip())
                if isinstance(raw_apps, dict):
                    raw_apps = [raw_apps]
                for item in raw_apps or []:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("Name") or "").strip()
                    appid = str(item.get("AppID") or "").strip()
                    if not name or not appid:
                        continue
                    low_name = name.lower()
                    if any(b in appid.lower() for b in ("cmd.exe", "powershell", "windowsterminal")):
                        continue
                    canon = self._canonical_app_name(low_name) or low_name
                    is_uwp = "!" in appid or "\\" not in appid and not appid.lower().endswith(".exe")
                    if not is_uwp and Path(appid).is_file():
                        _add({"canonical": canon, "name": name, "kind": "exe", "executable": appid, "app_id": appid, "source": "start_apps"})
                    elif is_uwp:
                        _add({"canonical": canon, "name": name, "kind": "uwp", "executable": "", "app_id": appid, "source": "start_apps"})
        except Exception as exc:  # noqa: BLE001
            logger.debug("Get-StartApps discovery failed: %s", exc)

        # 3. Registry App Paths
        if winreg is not None:
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths") as base_key:
                        idx = 0
                        while idx < 150:
                            try:
                                sub_name = winreg.EnumKey(base_key, idx)
                                idx += 1
                            except OSError:
                                break
                            stem = re.sub(r"\.exe$", "", sub_name.strip().lower())
                            if sub_name.strip().lower() in self._BLOCKED_BINARIES or stem in self._BLOCKED_BINARIES:
                                continue
                            try:
                                with winreg.OpenKey(base_key, sub_name) as sub_key:
                                    val, _ = winreg.QueryValueEx(sub_key, "")
                                    exe_str = os.path.expandvars(str(val or "").strip().strip('"'))
                                    if exe_str and Path(exe_str).is_file():
                                        _add({"canonical": self._canonical_app_name(stem) or stem, "name": Path(exe_str).stem, "kind": "exe", "executable": exe_str, "app_id": "", "source": "registry_app_paths"})
                            except OSError:
                                continue
                except OSError:
                    continue

        # 4. Start Menu shortcuts (.lnk)
        for root_str in (
            os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs"),
            os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), r"Microsoft\Windows\Start Menu\Programs"),
        ):
            root_path = Path(root_str)
            if not root_path.is_dir():
                continue
            try:
                for lnk in root_path.rglob("*.lnk"):
                    stem = lnk.stem.strip()
                    low_stem = stem.lower()
                    if any(skip in low_stem for skip in ("uninstall", "updater", "help", "readme")):
                        continue
                    _add({"canonical": self._canonical_app_name(low_stem) or low_stem, "name": stem, "kind": "lnk", "executable": str(lnk), "app_id": "", "source": "start_menu_lnk"})
            except OSError:
                continue

        self._installed_apps_cache = (now_mono, discovered)
        return list(discovered)

    def resolve_application(self, app_query: str) -> dict[str, Any]:
        """Resolve a requested application dynamically against actual Windows installations."""
        raw = (app_query or "").strip()
        low = raw.lower()
        canonical = self._canonical_app_name(raw) or low
        if not raw or low in self._BLOCKED_BINARIES or canonical in self._BLOCKED_BINARIES or f"{canonical}.exe" in self._BLOCKED_BINARIES:
            raise ValueError(
                f"Application '{app_query}' is blocked for safety and is not in MARDA's allowlist."
            )

        if canonical in self._CORE_APPS:
            try:
                exe = self._resolve_app_executable(canonical)
                return {
                    "app": canonical,
                    "name": canonical.capitalize(),
                    "kind": "exe",
                    "executable": exe,
                    "app_id": "",
                    "url": "",
                    "native_installed": True,
                }
            except FileNotFoundError:
                pass

        installed = self.discover_installed_applications()
        if canonical == "gmail":
            pwa = next(
                (a for a in installed if "gmail" in a["canonical"].lower() or "gmail" in a["name"].lower()),
                None,
            )
            if pwa is not None:
                return {
                    "app": "gmail",
                    "name": pwa["name"],
                    "kind": pwa["kind"],
                    "executable": pwa.get("executable", ""),
                    "app_id": pwa.get("app_id", ""),
                    "url": "https://mail.google.com/",
                    "native_installed": True,
                }
            return {
                "app": "gmail",
                "name": "Gmail",
                "kind": "web_service_fallback",
                "executable": "",
                "app_id": "",
                "url": "https://mail.google.com/",
                "native_installed": False,
            }

        kind_rank = {"exe": 0, "uwp": 1, "lnk": 2}
        matches: list[dict[str, Any]] = []
        for entry in installed:
            e_canon = str(entry.get("canonical") or "").lower()
            e_name = str(entry.get("name") or "").lower()
            e_exe = Path(str(entry.get("executable") or "")).stem.lower() if entry.get("executable") else ""
            if canonical in {e_canon, e_name, e_exe} or low in {e_canon, e_name, e_exe}:
                matches.append(entry)
        if not matches and len(canonical) >= 4:
            for entry in installed:
                e_name = str(entry.get("name") or "").lower()
                e_id = str(entry.get("app_id") or "").lower()
                if canonical in e_name or canonical in e_id:
                    matches.append(entry)

        if matches:
            matches.sort(key=lambda m: kind_rank.get(str(m.get("kind")), 9))
            best = matches[0]
            return {
                "app": canonical,
                "name": best["name"],
                "kind": best["kind"],
                "executable": best.get("executable", ""),
                "app_id": best.get("app_id", ""),
                "url": "",
                "native_installed": True,
            }

        raise ValueError(
            f"Application '{app_query}' was not found among installed Windows applications and is not in MARDA's allowlist."
        )

    def _resolve_app_executable(self, app_key: str) -> str:
        canonical = self._canonical_app_name(app_key)
        if canonical not in self._CORE_APPS:
            resolved = self.resolve_application(app_key)
            if resolved.get("executable"):
                return str(resolved["executable"])
            raise ValueError(
                f"Application '{app_key}' is not in MARDA's allowlist ({', '.join(self.ALLOWED_APPS)})."
            )

        if canonical == "chrome":
            for path in (
                Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
            ):
                if path.is_file():
                    return str(path)
            found = shutil.which("chrome")
            if found:
                return found
            raise FileNotFoundError("Google Chrome executable was not found on this machine.")

        if canonical == "edge":
            for path in (
                Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
                Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
            ):
                if path.is_file():
                    return str(path)
            found = shutil.which("msedge")
            if found:
                return found
            raise FileNotFoundError("Microsoft Edge executable was not found on this machine.")

        exe_map = {
            "notepad": "notepad.exe",
            "explorer": "explorer.exe",
            "calculator": "calc.exe",
            "paint": "mspaint.exe",
        }
        resolved_bin = shutil.which(exe_map[canonical])
        if resolved_bin:
            return resolved_bin
        raise FileNotFoundError(f"Executable for '{canonical}' was not found on PATH.")

    @staticmethod
    def _match_app_windows(
        canonical: str,
        windows: list[dict[str, Any]],
        *,
        include_marda: bool = False,
    ) -> list[dict[str, Any]]:
        matched: list[dict[str, Any]] = []
        canon_low = (canonical or "").strip().lower()
        for w in windows:
            if not include_marda and w.get("is_marda"):
                continue
            proc = str(w.get("process") or "").lower()
            title = str(w.get("title") or "").lower()
            wclass = str(w.get("window_class") or "").lower()
            exe = str(w.get("executable") or "").lower()
            if canon_low == "explorer":
                if wclass in {"cabinetwclass", "explorewclass"}:
                    matched.append(w)
            elif canon_low == "chrome":
                if "chrome" in proc:
                    matched.append(w)
            elif canon_low == "edge":
                if "msedge" in proc or "edge" in proc:
                    matched.append(w)
            elif canon_low == "notepad":
                if "notepad" in proc or title.endswith("- notepad") or title == "notepad":
                    matched.append(w)
            elif canon_low == "calculator":
                if "calc" in proc or "calculator" in title:
                    matched.append(w)
            elif canon_low == "paint":
                if "mspaint" in proc or "paint" in title:
                    matched.append(w)
            elif canon_low == "whatsapp":
                if "whatsapp" in proc or "whatsapp" in exe or "whatsapp" in title:
                    matched.append(w)
            elif canon_low == "telegram":
                if "telegram" in proc or "telegram" in exe or "telegram" in title:
                    matched.append(w)
            elif canon_low:
                if canon_low in proc or canon_low in title or canon_low in exe:
                    matched.append(w)
        return matched

    def open_application(
        self,
        app_name: str,
        *,
        url: str | None = None,
        debug_port: int | None = None,
        wait_seconds: float = 5.0,
        new_window: bool = False,
    ) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive(
            "open_application",
            {
                "app_name": app_name,
                "url": url,
                "debug_port": debug_port,
                "wait_seconds": wait_seconds,
                "new_window": new_window,
            },
        )
        if bridged:
            return dict(bridged_out)

        norm_app = re.sub(r"[^a-z0-9]+", " ", (app_name or "").strip().lower()).strip()
        if norm_app in {"bluetooth", "bluetooth settings", "ms settings bluetooth"}:
            return self.open_bluetooth_settings(wait_seconds=wait_seconds)

        resolved = self.resolve_application(app_name)
        canonical = str(resolved["app"])
        kind = str(resolved["kind"])
        exe = str(resolved.get("executable") or "")
        app_id = str(resolved.get("app_id") or "")

        proc_names_for_canon = {
            "telegram": {"telegram.exe"},
            "whatsapp": {"whatsapp.exe", "whatsapp.root.exe"},
            "chrome": {"chrome.exe"},
            "edge": {"msedge.exe"},
            "notepad": {"notepad.exe"},
            "explorer": {"explorer.exe"},
            "calculator": {"calculatorapp.exe", "calc.exe"},
            "paint": {"mspaint.exe"},
        }
        watched_procs = proc_names_for_canon.get(canonical, {Path(exe).name.lower()} if exe else set())
        pre_proc_pids = (
            running_pids_for_process_names(watched_procs)
            if resolved.get("native_installed") and os.name == "nt" and self._transport is None
            else []
        )

        if kind == "web_service_fallback":
            target_url = (url or resolved.get("url") or "").strip()
            opened = self.chrome_open_url(target_url, debug_port=debug_port, new_tab=True)
            opened_url = str(opened.get("url") or target_url)
            domain_ok = "google.com" in opened_url.lower() if canonical == "gmail" else bool(opened_url)
            ok_web = bool(opened.get("verified") and domain_ok)
            return {
                **opened,
                "ok": ok_web,
                "verified": ok_web,
                "app": canonical,
                "native_installed": False,
                "launch_mode": "external_browser_web_service",
                "launch_state": "opened_web_service_in_chrome" if ok_web else "not_verified",
                "is_external": True,
                "activation_stages": {
                    "app_installed": False,
                    "process_running": bool(opened.get("pid")),
                    "launch_requested": True,
                    "existing_instance_activated": False,
                    "visible_window_identified": bool(opened.get("hwnd")),
                    "window_focused": bool(ok_web),
                },
                "verification_method": "external_chrome_web_service_verify",
                "error": "" if ok_web else (opened.get("error") or f"Failed to verify '{canonical}' web service in external Chrome."),
            }

        port = self._pick_chrome_debug_port(debug_port) if canonical in {"chrome", "edge"} else int(debug_port or self._active_chrome_debug_port or 9222)
        profile_note = (
            "Chrome 136+ disables remote debugging on the default user profile; MARDA uses an independent visible browser profile so your normal Chrome profile is never replaced."
            if canonical in {"chrome", "edge"}
            else ""
        )
        clean_url: str | None = None
        if url:
            parts = urlsplit(url.strip())
            if parts.scheme not in {"http", "https"} or not parts.netloc:
                raise ValueError("URL must be a valid http:// or https:// address.")
            clean_url = url.strip()

        current_windows = self.list_running_applications()
        existing = self._match_app_windows(canonical, current_windows, include_marda=False)

        if not new_window:
            if canonical in {"chrome", "edge"}:
                cdp_now = self._chrome_raw_tabs(debug_port=port)
                if cdp_now["connected"] and existing:
                    target_win = existing[0]
                    if self._managed_chrome_hwnd:
                        managed = next((w for w in existing if int(w["hwnd"]) == int(self._managed_chrome_hwnd)), None)
                        if managed is not None:
                            target_win = managed
                    focused_ok = self._try_focus_hwnd(int(target_win["hwnd"]))
                    self._managed_chrome_hwnd = int(target_win["hwnd"])
                    self._last_app_hwnds[canonical] = int(target_win["hwnd"])
                    return {
                        "ok": True,
                        "app": canonical,
                        "pid": target_win["pid"],
                        "hwnd": target_win["hwnd"],
                        "executable": target_win.get("executable") or exe,
                        "process": target_win.get("process") or Path(exe).name,
                        "title": target_win["title"] or canonical,
                        "window_class": target_win.get("window_class", ""),
                        "launch_state": "already_running_focused",
                        "launch_mode": "native_desktop",
                        "native_installed": True,
                        "cdp_connected": True,
                        "debug_port": port,
                        "profile_mode": "dedicated_marda_profile",
                        "profile_dir": str(self.chrome_profile_dir()),
                        "profile_note": profile_note,
                        "is_external": True,
                        "activation_stages": {
                            "app_installed": True,
                            "process_running": True,
                            "launch_requested": False,
                            "existing_instance_activated": True,
                            "visible_window_identified": True,
                            "window_focused": bool(focused_ok),
                        },
                        "verified": True,
                        "verification_method": "win32_window_and_cdp_recheck",
                        "error": "",
                    }
            elif existing:
                target_win = existing[0]
                focused_ok = self._try_focus_hwnd(int(target_win["hwnd"]))
                self._last_app_hwnds[canonical] = int(target_win["hwnd"])
                return {
                    "ok": True,
                    "app": canonical,
                    "pid": target_win["pid"],
                    "hwnd": target_win["hwnd"],
                    "executable": target_win.get("executable") or exe,
                    "process": target_win.get("process") or (Path(exe).name if exe else ""),
                    "title": target_win["title"] or resolved["name"],
                    "window_class": target_win.get("window_class", ""),
                    "launch_state": "already_running_focused",
                    "launch_mode": "microsoft_store_uwp" if kind == "uwp" else "native_desktop",
                    "native_installed": True,
                    "cdp_connected": None,
                    "is_external": True,
                    "activation_stages": {
                        "app_installed": True,
                        "process_running": True,
                        "launch_requested": False,
                        "existing_instance_activated": True,
                        "visible_window_identified": True,
                        "window_focused": bool(focused_ok),
                    },
                    "verified": True,
                    "verification_method": "win32_window_and_pid_poll",
                    "error": "",
                }

        pre_hwnds = {int(w["hwnd"]) for w in current_windows}
        proc_pid: int | None = None
        try:
            if kind == "uwp":
                proc = subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"])
                proc_pid = proc.pid
            elif kind == "lnk":
                os.startfile(exe)
            else:
                args = [exe]
                if canonical in {"chrome", "edge"}:
                    args.extend(
                        [
                            f"--remote-debugging-port={port}",
                            f"--user-data-dir={self.chrome_profile_dir()}",
                            "--new-window",
                            "--no-first-run",
                            "--no-default-browser-check",
                        ]
                    )
                    if clean_url:
                        args.append(clean_url)
                elif canonical == "explorer":
                    args.append("shell:MyComputerFolder")
                proc = subprocess.Popen(args)
                proc_pid = proc.pid
        except OSError as exc:
            return {
                "ok": False,
                "app": canonical,
                "pid": None,
                "hwnd": None,
                "executable": exe,
                "process": Path(exe).name if exe else "",
                "title": resolved["name"],
                "window_class": "",
                "launch_state": "spawn_failed",
                "launch_mode": "microsoft_store_uwp" if kind == "uwp" else "native_desktop",
                "native_installed": True,
                "is_external": True,
                "activation_stages": {
                    "app_installed": True,
                    "process_running": bool(pre_proc_pids),
                    "launch_requested": False,
                    "existing_instance_activated": False,
                    "visible_window_identified": False,
                    "window_focused": False,
                },
                "verified": False,
                "verification_method": "win32_window_and_pid_poll",
                "error": f"Failed to launch '{canonical}': {exc}",
            }

        poll_timeout = max(wait_seconds, 6.5 if kind in {"uwp", "lnk"} or canonical in {"whatsapp", "telegram"} else 5.0)
        deadline = time.monotonic() + poll_timeout
        matched_win: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            candidates = self._match_app_windows(canonical, self.list_running_applications(), include_marda=False)
            for w in candidates:
                if int(w["hwnd"]) not in pre_hwnds or (proc_pid is not None and int(w["pid"]) == int(proc_pid)) or bool(pre_proc_pids):
                    matched_win = w
                    break
            if matched_win is not None:
                break
            time.sleep(0.18)

        if matched_win is not None:
            focused_ok = self._try_focus_hwnd(int(matched_win["hwnd"]))
            self._last_app_hwnds[canonical] = int(matched_win["hwnd"])
            cdp_connected: bool | None = None
            if canonical in {"chrome", "edge"}:
                self._managed_chrome_hwnd = int(matched_win["hwnd"])
                cdp_deadline = time.monotonic() + 4.0
                cdp_connected = False
                while time.monotonic() < cdp_deadline:
                    if self._chrome_raw_tabs(debug_port=port).get("connected"):
                        cdp_connected = True
                        break
                    time.sleep(0.2)
            was_existing_single_instance = bool(pre_proc_pids and canonical in {"telegram", "whatsapp"})
            return {
                "ok": True,
                "app": canonical,
                "pid": matched_win["pid"] or proc_pid,
                "hwnd": matched_win["hwnd"],
                "executable": matched_win.get("executable") or exe,
                "process": matched_win.get("process") or (Path(exe).name if exe else ""),
                "title": matched_win["title"] or resolved["name"],
                "window_class": matched_win.get("window_class", ""),
                "launch_state": "existing_instance_activated" if was_existing_single_instance else "newly_launched",
                "launch_mode": "microsoft_store_uwp" if kind == "uwp" else "native_desktop",
                "native_installed": True,
                "cdp_connected": cdp_connected,
                "debug_port": port if canonical in {"chrome", "edge"} else None,
                "profile_mode": "dedicated_marda_profile" if canonical in {"chrome", "edge"} else "native",
                "profile_dir": str(self.chrome_profile_dir()) if canonical in {"chrome", "edge"} else "",
                "profile_note": profile_note,
                "is_external": True,
                "activation_stages": {
                    "app_installed": True,
                    "process_running": True,
                    "launch_requested": True,
                    "existing_instance_activated": was_existing_single_instance,
                    "visible_window_identified": True,
                    "window_focused": bool(focused_ok),
                },
                "verified": True,
                "verification_method": "win32_window_and_pid_poll",
                "error": "",
            }

        post_proc_pids = (
            running_pids_for_process_names(watched_procs)
            if resolved.get("native_installed") and os.name == "nt" and self._transport is None
            else []
        )
        return {
            "ok": False,
            "app": canonical,
            "pid": proc_pid,
            "hwnd": None,
            "executable": exe or app_id,
            "process": Path(exe).name if exe else "",
            "title": resolved["name"],
            "window_class": "",
            "launch_state": "not_verified",
            "launch_mode": "microsoft_store_uwp" if kind == "uwp" else "native_desktop",
            "native_installed": True,
            "cdp_connected": False if canonical in {"chrome", "edge"} else None,
            "debug_port": port if canonical in {"chrome", "edge"} else None,
            "profile_mode": "dedicated_marda_profile" if canonical in {"chrome", "edge"} else "native",
            "profile_dir": str(self.chrome_profile_dir()) if canonical in {"chrome", "edge"} else "",
            "profile_note": profile_note,
            "is_external": True,
            "activation_stages": {
                "app_installed": True,
                "process_running": bool(pre_proc_pids or post_proc_pids or proc_pid),
                "launch_requested": True,
                "existing_instance_activated": bool(pre_proc_pids and canonical in {"telegram", "whatsapp"}),
                "visible_window_identified": False,
                "window_focused": False,
            },
            "verified": False,
            "verification_method": "win32_window_and_pid_poll",
            "error": (
                f"Initiated launch of '{resolved['name']}' ({'AppID ' + app_id if app_id else exe}), "
                "but no visible top-level external window was detected in the current Windows session."
            ),
        }

    def request_close_application(self, owner_id: str, target: str) -> dict[str, Any]:
        win = self.find_window(target)
        return self._broker.request(
            owner_id,
            action_type="desktop.app.close",
            summary=f"Close desktop application matching '{target}'",
            payload={"target": target, "matched_title": win["title"] if win else target},
            risk="medium",
            requested_by="desktop_control",
        )

    def _exec_close_application(self, _owner_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        target = str(payload.get("target") or "").strip()
        if not target:
            raise ValueError("No target application specified.")
        bridged, bridged_out = self._dispatch_interactive("close_window_approved", {"target": target})
        if bridged:
            return dict(bridged_out)
        win32gui, win32con, _, _ = _win32_modules()
        allow_marda = "marda" in target.lower()
        canonical = self._canonical_app_name(target)
        windows = self.list_running_applications()
        if canonical and not allow_marda:
            matches = self._match_app_windows(canonical, windows, include_marda=False)
        else:
            matches = [
                w
                for w in windows
                if (allow_marda or not w.get("is_marda"))
                and (target.lower() in w["title"].lower() or target.lower() in w["process"].lower())
            ]
        closed = 0
        for w in matches:
            try:
                win32gui.PostMessage(int(w["hwnd"]), win32con.WM_CLOSE, 0, 0)
                closed += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("WM_CLOSE failed for hwnd %s: %s", w["hwnd"], exc)
        return {"target": target, "closed_windows": closed}

    def _safe_terminable_pid(self, pid: int, *, process_name: str = "") -> bool:
        if pid <= 0 or pid == os.getpid():
            return False
        low = (process_name or "").strip().lower()
        protected = {
            "explorer.exe", "python.exe", "pythonw.exe", "conhost.exe",
            "cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe",
            "dwm.exe", "csrss.exe", "winlogon.exe", "services.exe",
        }
        return low not in protected

    @staticmethod
    def _terminate_pid_cleanly(pid: int) -> bool:
        if os.name != "nt" or pid <= 0 or pid == os.getpid():
            return False
        PROCESS_TERMINATE = 0x0001
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, ctypes.c_uint]
        kernel32.TerminateProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, wintypes.DWORD(int(pid)))
        if not handle:
            return False
        try:
            return bool(kernel32.TerminateProcess(handle, 0))
        finally:
            kernel32.CloseHandle(handle)

    def close_application(
        self,
        target: str,
        *,
        force_if_stuck: bool = True,
        wait_seconds: float = 1.8,
    ) -> dict[str, Any]:
        """Close an open external Windows app (or 'all') and verify windows actually closed."""
        clean_target = (target or "").strip()
        if not clean_target:
            raise ValueError("No target application specified.")
        if clean_target.lower() in {"all", "all apps", "all applications", "all windows", "everything"}:
            return self.close_all_applications(force_if_stuck=force_if_stuck, wait_seconds=max(2.0, wait_seconds))

        bridged, bridged_out = self._dispatch_interactive(
            "close_application",
            {"target": clean_target, "force_if_stuck": force_if_stuck, "wait_seconds": wait_seconds},
        )
        if bridged:
            return dict(bridged_out)

        win32gui, win32con, _, _ = _win32_modules()
        allow_marda = "marda" in clean_target.lower()
        canonical = self._canonical_app_name(clean_target)
        windows = self.list_running_applications()
        if canonical and not allow_marda:
            matches = self._match_app_windows(canonical, windows, include_marda=False)
        else:
            q = clean_target.lower()
            matches = [
                w for w in windows
                if (allow_marda or not w.get("is_marda"))
                and str(w.get("window_class") or "") not in {"Progman", "WorkerW", "Shell_TrayWnd"}
                and (q in str(w.get("title") or "").lower() or q in str(w.get("process") or "").lower())
            ]

        if not matches:
            return {
                "ok": False,
                "verified": False,
                "target": clean_target,
                "closed_windows": 0,
                "closed_pids": [],
                "remaining_windows": 0,
                "verification_method": "win32_post_close_window_verify",
                "error": f"No open external window matching '{clean_target}' was found.",
            }

        target_hwnds = {int(w["hwnd"]) for w in matches if w.get("hwnd")}
        for w in matches:
            try:
                win32gui.PostMessage(int(w["hwnd"]), win32con.WM_CLOSE, 0, 0)
            except Exception as exc:  # noqa: BLE001
                logger.warning("WM_CLOSE failed for hwnd %s: %s", w.get("hwnd"), exc)

        deadline = time.monotonic() + max(0.4, float(wait_seconds))
        remaining: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            cur = self.list_running_applications()
            remaining = [w for w in cur if int(w.get("hwnd") or 0) in target_hwnds]
            if not remaining:
                break
            time.sleep(0.2)

        closed_pids: list[int] = []
        if remaining and force_if_stuck:
            for w in remaining:
                pid = int(w.get("pid") or 0)
                proc_name = str(w.get("process") or "")
                if self._safe_terminable_pid(pid, process_name=proc_name) and pid not in closed_pids:
                    if self._terminate_pid_cleanly(pid):
                        closed_pids.append(pid)
            if closed_pids:
                time.sleep(0.35)
                cur = self.list_running_applications()
                remaining = [w for w in cur if int(w.get("hwnd") or 0) in target_hwnds]

        closed_count = max(0, len(target_hwnds) - len(remaining))
        verified = len(remaining) == 0 and closed_count > 0
        return {
            "ok": verified,
            "verified": verified,
            "target": clean_target,
            "closed_windows": closed_count,
            "closed_pids": closed_pids,
            "remaining_windows": len(remaining),
            "verification_method": "win32_post_close_window_verify",
            "error": "" if verified else f"Some '{clean_target}' windows remained open ({len(remaining)} remaining).",
        }

    def close_all_applications(
        self,
        *,
        force_if_stuck: bool = True,
        wait_seconds: float = 2.0,
    ) -> dict[str, Any]:
        """Close all open external desktop applications cleanly without closing MARDA or Windows shell."""
        bridged, bridged_out = self._dispatch_interactive(
            "close_all_applications",
            {"force_if_stuck": force_if_stuck, "wait_seconds": wait_seconds},
        )
        if bridged:
            return dict(bridged_out)

        win32gui, win32con, _, _ = _win32_modules()
        skip_classes = {"progman", "workerw", "shell_traywnd", "shell_secondarytraywnd", "notifyiconoverflowwindow"}
        skip_procs = {"python.exe", "pythonw.exe", "conhost.exe", "cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe"}
        windows = self.list_running_applications()
        targets = [
            w for w in windows
            if not w.get("is_marda")
            and int(w.get("pid") or 0) != os.getpid()
            and str(w.get("window_class") or "").lower() not in skip_classes
            and str(w.get("process") or "").lower() not in skip_procs
            and str(w.get("title") or "").strip() != ""
        ]
        if not targets:
            return {
                "ok": True,
                "verified": True,
                "target": "all",
                "closed_windows": 0,
                "closed_apps": [],
                "remaining_windows": 0,
                "verification_method": "win32_post_close_all_verify",
                "error": "",
            }

        target_hwnds = {int(w["hwnd"]) for w in targets if w.get("hwnd")}
        closed_apps = sorted({str(w.get("process") or w.get("title") or "app") for w in targets})
        for w in targets:
            try:
                win32gui.PostMessage(int(w["hwnd"]), win32con.WM_CLOSE, 0, 0)
            except Exception as exc:  # noqa: BLE001
                logger.warning("WM_CLOSE failed for hwnd %s: %s", w.get("hwnd"), exc)

        deadline = time.monotonic() + max(0.5, float(wait_seconds))
        remaining: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            cur = self.list_running_applications()
            remaining = [w for w in cur if int(w.get("hwnd") or 0) in target_hwnds]
            if not remaining:
                break
            time.sleep(0.2)

        closed_pids: list[int] = []
        if remaining and force_if_stuck:
            for w in remaining:
                pid = int(w.get("pid") or 0)
                if self._safe_terminable_pid(pid, process_name=str(w.get("process") or "")) and pid not in closed_pids:
                    if self._terminate_pid_cleanly(pid):
                        closed_pids.append(pid)
            if closed_pids:
                time.sleep(0.35)
                cur = self.list_running_applications()
                remaining = [w for w in cur if int(w.get("hwnd") or 0) in target_hwnds]

        closed_count = max(0, len(target_hwnds) - len(remaining))
        verified = len(remaining) == 0 and closed_count > 0
        return {
            "ok": verified,
            "verified": verified,
            "target": "all",
            "closed_windows": closed_count,
            "closed_apps": closed_apps,
            "closed_pids": closed_pids,
            "remaining_windows": len(remaining),
            "verification_method": "win32_post_close_all_verify",
            "error": "" if verified else f"{len(remaining)} external window(s) remained open.",
        }

    # ------------------------------------------------------- Window Control
    def list_running_applications(self) -> list[dict[str, Any]]:
        bridged, bridged_out = self._dispatch_interactive("list_windows", {})
        if bridged:
            return list(bridged_out or [])
        win32gui, _, win32process, _ = _win32_modules()
        fg = win32gui.GetForegroundWindow()
        items: list[dict[str, Any]] = []

        def _enum_cb(hwnd: int, _extra: Any) -> bool:
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                title = (win32gui.GetWindowText(hwnd) or "").strip()
                if not title:
                    return True
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                rect = win32gui.GetWindowRect(hwnd)
                cls_name = win32gui.GetClassName(hwnd) or ""
                exe_path = _process_path_for_pid(int(pid))
                proc_name = Path(exe_path).name if exe_path else ""
                items.append(
                    {
                        "hwnd": int(hwnd),
                        "pid": int(pid),
                        "process": proc_name,
                        "executable": exe_path,
                        "window_class": cls_name,
                        "title": title,
                        "is_marda": _is_marda_window(title, proc_name),
                        "minimized": bool(win32gui.IsIconic(hwnd)),
                        "maximized": bool(ctypes.windll.user32.IsZoomed(hwnd)),
                        "foreground": int(hwnd) == int(fg),
                        "rect": list(rect),
                    }
                )
            except Exception:  # noqa: BLE001
                return True
            return True

        win32gui.EnumWindows(_enum_cb, None)
        return items

    def _select_preferred_window(
        self,
        candidates: list[dict[str, Any]],
        *,
        canonical: str | None = None,
        prefer_minimized: bool | None = None,
    ) -> dict[str, Any] | None:
        if not candidates:
            return None
        pool = list(candidates)
        if prefer_minimized is not None:
            filtered = [w for w in pool if bool(w.get("minimized")) is bool(prefer_minimized)]
            if filtered:
                pool = filtered
        preferred_hwnd = (
            self._managed_chrome_hwnd
            if canonical == "chrome" and self._managed_chrome_hwnd
            else (self._last_app_hwnds.get(canonical) if canonical else None)
        )
        if preferred_hwnd:
            hit = next((w for w in pool if int(w["hwnd"]) == int(preferred_hwnd)), None)
            if hit is not None:
                return hit
        return pool[0]

    def find_window(self, query: str, *, prefer_minimized: bool | None = None) -> dict[str, Any] | None:
        clean = (query or "").strip().lower()
        if not clean:
            return None
        all_windows = self.list_running_applications()
        if "marda" in clean:
            marda_wins = [w for w in all_windows if w.get("is_marda")]
            return self._select_preferred_window(marda_wins, prefer_minimized=prefer_minimized)

        # External target lookup MUST NEVER fall back to MARDA's own dashboard window
        windows = [w for w in all_windows if not w.get("is_marda")]
        canonical = self._canonical_app_name(clean)
        if canonical:
            matched = self._match_app_windows(canonical, windows, include_marda=False)
            return self._select_preferred_window(matched, canonical=canonical, prefer_minimized=prefer_minimized)

        exact = [w for w in windows if clean == w["process"].lower() or clean == w["title"].lower()]
        if exact:
            return self._select_preferred_window(exact, prefer_minimized=prefer_minimized)
        substr = [w for w in windows if clean in w["process"].lower() or clean in w["title"].lower()]
        return self._select_preferred_window(substr, prefer_minimized=prefer_minimized)

    @staticmethod
    def _try_focus_hwnd(hwnd: int) -> bool:
        win32gui, win32con, win32process, _ = _win32_modules()
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            else:
                win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
            fg = win32gui.GetForegroundWindow()
            cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
            fg_tid = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0
            attached = False
            if fg_tid and fg_tid != cur_tid:
                attached = bool(ctypes.windll.user32.AttachThreadInput(cur_tid, fg_tid, True))
            try:
                win32gui.BringWindowToTop(hwnd)
                win32gui.SetForegroundWindow(hwnd)
            finally:
                if attached:
                    ctypes.windll.user32.AttachThreadInput(cur_tid, fg_tid, False)
        except Exception:  # noqa: BLE001
            pass
        return bool(
            win32gui.GetForegroundWindow() == hwnd
            or (win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd))
        )

    def focus_window(self, query: str) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive("focus_window", {"query": query})
        if bridged:
            return dict(bridged_out)
        win = self.find_window(query)
        if win is None:
            raise LookupError(f"No visible window matching '{query}' was found.")
        ok = self._try_focus_hwnd(int(win["hwnd"]))
        return {
            "ok": ok,
            "verified": ok,
            "verification_method": "win32_foreground_window_check",
            "action": "focus",
            "hwnd": win["hwnd"],
            "pid": win["pid"],
            "executable": win.get("executable", ""),
            "title": win["title"],
            "process": win["process"],
            "is_marda": bool(win.get("is_marda")),
        }

    def minimize_window(self, query: str) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive("minimize_window", {"query": query})
        if bridged:
            return dict(bridged_out)
        win32gui, win32con, _, _ = _win32_modules()
        win = self.find_window(query, prefer_minimized=False)
        if win is None:
            raise LookupError(f"No visible window matching '{query}' was found.")
        hwnd = int(win["hwnd"])
        canonical = self._canonical_app_name(query)
        if canonical and not win.get("is_marda"):
            self._last_app_hwnds[canonical] = hwnd
            if canonical == "chrome":
                self._managed_chrome_hwnd = hwnd
        win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
        verified = False
        deadline = time.monotonic() + 0.6
        sent_fallback = False
        while time.monotonic() < deadline:
            time.sleep(0.05)
            if win32gui.IsIconic(hwnd):
                verified = True
                break
            if not sent_fallback and (deadline - time.monotonic()) <= 0.4:
                sent_fallback = True
                try:
                    win32gui.PostMessage(hwnd, win32con.WM_SYSCOMMAND, win32con.SC_MINIMIZE, 0)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    win32gui.ShowWindow(hwnd, win32con.SW_FORCEMINIMIZE)
                except Exception:  # noqa: BLE001
                    pass
        return {
            "ok": verified,
            "verified": verified,
            "verification_method": "win32_is_iconic_check",
            "action": "minimize",
            "hwnd": hwnd,
            "pid": win["pid"],
            "executable": win.get("executable", ""),
            "title": win["title"],
            "is_marda": bool(win.get("is_marda")),
            "minimized": verified,
        }

    def maximize_window(self, query: str) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive("maximize_window", {"query": query})
        if bridged:
            return dict(bridged_out)
        win32gui, win32con, _, _ = _win32_modules()
        win = self.find_window(query)
        if win is None:
            raise LookupError(f"No visible window matching '{query}' was found.")
        hwnd = int(win["hwnd"])
        win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
        time.sleep(0.12)
        verified = bool(ctypes.windll.user32.IsZoomed(hwnd))
        return {
            "ok": verified,
            "verified": verified,
            "verification_method": "win32_is_zoomed_check",
            "action": "maximize",
            "hwnd": hwnd,
            "pid": win["pid"],
            "executable": win.get("executable", ""),
            "title": win["title"],
            "is_marda": bool(win.get("is_marda")),
            "maximized": verified,
        }

    def restore_window(self, query: str) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive("restore_window", {"query": query})
        if bridged:
            return dict(bridged_out)
        win32gui, win32con, _, _ = _win32_modules()
        win = self.find_window(query, prefer_minimized=True)
        if win is None:
            raise LookupError(f"No visible window matching '{query}' was found.")
        hwnd = int(win["hwnd"])
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        not_min = False
        deadline = time.monotonic() + 0.35
        while time.monotonic() < deadline:
            time.sleep(0.05)
            if not win32gui.IsIconic(hwnd):
                not_min = True
                break
        if not not_min:
            not_min = not bool(win32gui.IsIconic(hwnd))
        self._try_focus_hwnd(hwnd)
        return {
            "ok": not_min,
            "verified": not_min,
            "verification_method": "win32_window_restore_check",
            "action": "restore",
            "hwnd": hwnd,
            "pid": win["pid"],
            "executable": win.get("executable", ""),
            "title": win["title"],
            "is_marda": bool(win.get("is_marda")),
            "minimized": not not_min,
        }

    @staticmethod
    def _send_unicode_text(text: str) -> int:
        """Type Unicode text into the focused Windows window via Win32 SendInput without clobbering the clipboard."""
        INPUT_KEYBOARD = 1
        KEYEVENTF_UNICODE = 0x0004
        KEYEVENTF_KEYUP = 0x0002

        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _INPUT_UNION(ctypes.Union):
            _fields_ = [("ki", _KEYBDINPUT), ("padding", ctypes.c_ubyte * 32)]

        class _INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]

        sent = 0
        for ch in text:
            if ch == "\n":
                vk_enter = 0x0D
                arr = (_INPUT * 2)()
                arr[0].type = INPUT_KEYBOARD
                arr[0].union.ki = _KEYBDINPUT(vk_enter, 0, 0, 0, 0)
                arr[1].type = INPUT_KEYBOARD
                arr[1].union.ki = _KEYBDINPUT(vk_enter, 0, KEYEVENTF_KEYUP, 0, 0)
                ctypes.windll.user32.SendInput(2, arr, ctypes.sizeof(_INPUT))
                sent += 1
                continue
            code = ord(ch)
            units = [code] if code <= 0xFFFF else [
                0xD800 + ((code - 0x10000) >> 10),
                0xDC00 + ((code - 0x10000) & 0x3FF),
            ]
            for u in units:
                arr = (_INPUT * 2)()
                arr[0].type = INPUT_KEYBOARD
                arr[0].union.ki = _KEYBDINPUT(0, u, KEYEVENTF_UNICODE, 0, 0)
                arr[1].type = INPUT_KEYBOARD
                arr[1].union.ki = _KEYBDINPUT(0, u, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)
                ctypes.windll.user32.SendInput(2, arr, ctypes.sizeof(_INPUT))
            sent += 1
            time.sleep(0.008)
        return sent

    @staticmethod
    def _send_vk(vk: int) -> None:
        if os.name != "nt":
            return
        INPUT_KEYBOARD = 1
        KEYEVENTF_KEYUP = 0x0002

        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _INPUT_UNION(ctypes.Union):
            _fields_ = [("ki", _KEYBDINPUT), ("padding", ctypes.c_ubyte * 32)]

        class _INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]

        arr = (_INPUT * 2)()
        arr[0].type = INPUT_KEYBOARD
        arr[0].union.ki = _KEYBDINPUT(int(vk), 0, 0, 0, 0)
        arr[1].type = INPUT_KEYBOARD
        arr[1].union.ki = _KEYBDINPUT(int(vk), 0, KEYEVENTF_KEYUP, 0, 0)
        ctypes.windll.user32.SendInput(2, arr, ctypes.sizeof(_INPUT))

    @staticmethod
    def _send_hotkey(*vks: int) -> None:
        if os.name != "nt" or not vks:
            return
        INPUT_KEYBOARD = 1
        KEYEVENTF_KEYUP = 0x0002

        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _INPUT_UNION(ctypes.Union):
            _fields_ = [("ki", _KEYBDINPUT), ("padding", ctypes.c_ubyte * 32)]

        class _INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]

        n = len(vks) * 2
        arr = (_INPUT * n)()
        for idx, vk in enumerate(vks):
            arr[idx].type = INPUT_KEYBOARD
            arr[idx].union.ki = _KEYBDINPUT(int(vk), 0, 0, 0, 0)
        for idx, vk in enumerate(reversed(vks)):
            pos = len(vks) + idx
            arr[pos].type = INPUT_KEYBOARD
            arr[pos].union.ki = _KEYBDINPUT(int(vk), 0, KEYEVENTF_KEYUP, 0, 0)
        ctypes.windll.user32.SendInput(n, arr, ctypes.sizeof(_INPUT))

    def message_app_action(
        self,
        platform: str,
        contact: str,
        *,
        message: str = "",
        subject: str = "",
        send: bool = False,
    ) -> dict[str, Any]:
        """Open WhatsApp, Telegram, or Gmail, search for a contact/recipient, and optionally type/send a message."""
        plat = (platform or "").strip().lower()
        clean_contact = (contact or "").strip()
        clean_msg = (message or "").strip()
        clean_subj = (subject or "").strip()
        if plat not in {"whatsapp", "telegram", "gmail"}:
            raise ValueError("Platform must be 'whatsapp', 'telegram', or 'gmail'.")
        if not clean_contact:
            raise ValueError("Contact name or email recipient is required.")

        bridged, bridged_out = self._dispatch_interactive(
            "message_app_action",
            {
                "platform": plat,
                "contact": clean_contact,
                "message": clean_msg,
                "subject": clean_subj,
                "send": bool(send),
            },
        )
        if bridged:
            return dict(bridged_out)

        if plat == "gmail":
            if clean_msg or send:
                target_url = (
                    "https://mail.google.com/mail/?view=cm&fs=1"
                    f"&to={quote_plus(clean_contact)}"
                    f"&su={quote_plus(clean_subj or 'Message')}"
                    f"&body={quote_plus(clean_msg)}"
                )
            else:
                target_url = f"https://mail.google.com/mail/u/0/#search/{quote_plus(clean_contact)}"
            opened = self.chrome_open_url(target_url, new_tab=True)
            ok = bool(opened.get("verified"))
            hwnd = opened.get("hwnd")
            if ok and send and clean_msg and hwnd:
                self._try_focus_hwnd(int(hwnd))
                time.sleep(1.2)
                self._send_hotkey(0x11, 0x0D)
            return {
                **opened,
                "ok": ok,
                "verified": ok,
                "platform": "gmail",
                "contact": clean_contact,
                "message": clean_msg,
                "sent": bool(ok and send and clean_msg),
                "stages": {
                    "app_opened": ok,
                    "searched_contact": ok,
                    "chat_opened": ok,
                    "message_typed": bool(ok and clean_msg),
                    "message_sent": bool(ok and send and clean_msg),
                },
                "verification_method": "chrome_cdp_gmail_action",
                "error": "" if ok else str(opened.get("error") or "Failed to open Gmail in external Chrome."),
            }

        opened = self.open_application(plat)
        hwnd = int(opened.get("hwnd") or 0)
        if not opened.get("verified") or hwnd <= 0:
            return {
                **opened,
                "ok": False,
                "verified": False,
                "platform": plat,
                "contact": clean_contact,
                "message": clean_msg,
                "sent": False,
                "stages": {
                    "app_opened": False,
                    "searched_contact": False,
                    "chat_opened": False,
                    "message_typed": False,
                    "message_sent": False,
                },
                "verification_method": "win32_app_focus_and_sendinput",
                "error": str(opened.get("error") or f"Could not open visible '{plat}' window."),
            }

        self._try_focus_hwnd(hwnd)
        time.sleep(0.35)
        if plat == "telegram":
            self._send_vk(0x1B)
            time.sleep(0.15)
        self._send_hotkey(0x11, 0x46)  # Ctrl+F search contact
        time.sleep(0.25)
        self._send_hotkey(0x11, 0x41)  # Ctrl+A
        self._send_vk(0x08)            # Backspace
        time.sleep(0.1)
        self._send_unicode_text(clean_contact)
        time.sleep(0.7)
        if plat == "whatsapp":
            self._send_vk(0x28)        # Down arrow selects first matching contact row
            time.sleep(0.15)
        self._send_vk(0x0D)            # Enter opens chat
        time.sleep(0.45)

        typed_chars = 0
        if clean_msg:
            typed_chars = self._send_unicode_text(clean_msg)
            time.sleep(0.2)
            if send:
                self._send_vk(0x0D)
                time.sleep(0.25)

        still_open = self.find_window(plat) is not None
        return {
            "ok": bool(still_open),
            "verified": bool(still_open),
            "platform": plat,
            "contact": clean_contact,
            "message": clean_msg,
            "typed_chars": typed_chars,
            "sent": bool(still_open and send and clean_msg),
            "hwnd": hwnd,
            "pid": opened.get("pid"),
            "title": opened.get("title") or plat.title(),
            "stages": {
                "app_opened": True,
                "searched_contact": True,
                "chat_opened": True,
                "message_typed": bool(clean_msg and typed_chars > 0),
                "message_sent": bool(still_open and send and clean_msg),
            },
            "verification_method": "win32_app_focus_and_sendinput",
            "error": "" if still_open else f"'{plat}' window disappeared while messaging '{clean_contact}'.",
        }

    def open_notepad_and_type(self, text: str, *, wait_seconds: float = 3.5) -> dict[str, Any]:
        payload_text = (text or "").strip()[:1000]
        if not payload_text:
            raise ValueError("No text provided to type into Notepad.")
        bridged, bridged_out = self._dispatch_interactive(
            "open_notepad_and_type",
            {"text": payload_text, "wait_seconds": wait_seconds},
        )
        if bridged:
            return dict(bridged_out)
        launched = self.open_application("notepad", wait_seconds=wait_seconds)
        hwnd = launched.get("hwnd")
        if hwnd is None:
            win = self.find_window("notepad")
            hwnd = win["hwnd"] if win else None
        if hwnd is None:
            return {
                **launched,
                "typed": False,
                "typed_chars": 0,
                "readback_text": "",
                "verified": False,
                "error": "Notepad launched, but its visible window handle could not be verified.",
            }
        self._try_focus_hwnd(int(hwnd))
        win32gui, win32con, _, _ = _win32_modules()

        # Poll briefly for Windows 11 RichEditD2DPT or classic Edit child surface
        edit_hwnd: int | None = None
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            candidates: list[int] = []

            def _find_edit(child_hwnd: int, _extra: Any) -> bool:
                cls = (win32gui.GetClassName(child_hwnd) or "").lower()
                if cls in {"richeditd2dpt", "edit"}:
                    candidates.append(int(child_hwnd))
                return True

            win32gui.EnumChildWindows(int(hwnd), _find_edit, None)
            if candidates:
                edit_hwnd = candidates[0]
                break
            time.sleep(0.1)

        sent = 0
        readback_text = ""
        if edit_hwnd is not None:
            # Allow Windows 11 XAML RichEditD2DPT editor surface to settle, then replace atomically via EM_SETSEL + EM_REPLACESEL
            time.sleep(0.55)
            EM_SETSEL = 0x00B1
            EM_REPLACESEL = 0x00C2
            WM_GETTEXTLENGTH = 0x000E
            WM_GETTEXT = 0x000D
            ctypes.windll.user32.SendMessageW(edit_hwnd, EM_SETSEL, 0, -1)
            in_buf = ctypes.create_unicode_buffer(payload_text)
            ctypes.windll.user32.SendMessageW(edit_hwnd, EM_REPLACESEL, 1, in_buf)
            sent = len(payload_text)
            time.sleep(0.25)
            length = int(ctypes.windll.user32.SendMessageW(edit_hwnd, WM_GETTEXTLENGTH, 0, 0))
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 2)
                ctypes.windll.user32.SendMessageW(edit_hwnd, WM_GETTEXT, length + 1, buf)
                readback_text = buf.value
        else:
            sent = self._send_unicode_text(payload_text)
            time.sleep(0.25)

        verified = bool(payload_text in readback_text) if edit_hwnd is not None else False
        return {
            "ok": verified,
            "app": "notepad",
            "pid": launched["pid"],
            "hwnd": hwnd,
            "edit_hwnd": edit_hwnd,
            "executable": launched.get("executable", ""),
            "title": launched.get("title") or "Notepad",
            "text": payload_text,
            "readback_text": readback_text,
            "typed_chars": sent,
            "verified": verified,
            "verification_method": "win32_wm_gettext_readback",
            "error": "" if verified else "Notepad opened, but typed text could not be verified inside editor.",
        }

    def type_text(self, text: str, *, target_window: str | None = None) -> dict[str, Any]:
        """Type text into the currently focused external window or an explicitly targeted window."""
        payload_text = (text or "").strip()[:1500]
        if not payload_text:
            raise ValueError("Text to type cannot be empty.")
        bridged, bridged_out = self._dispatch_interactive(
            "type_text",
            {"text": payload_text, "target_window": target_window},
        )
        if bridged:
            return dict(bridged_out)

        win32gui, _, _, _ = _win32_modules()
        target_win: dict[str, Any] | None = None
        if target_window and target_window.strip():
            target_win = self.find_window(target_window.strip())
            if target_win is None:
                return {
                    "ok": False,
                    "verified": False,
                    "verification_method": "win32_target_window_lookup",
                    "typed_chars": 0,
                    "error": f"No visible external window matching '{target_window.strip()}' was found.",
                }
            self._try_focus_hwnd(int(target_win["hwnd"]))
            time.sleep(0.15)
            hwnd = int(target_win["hwnd"])
        else:
            fg = int(win32gui.GetForegroundWindow() or 0)
            windows = self.list_running_applications()
            target_win = next((w for w in windows if int(w["hwnd"]) == fg), None)
            if target_win is None or target_win.get("is_marda"):
                return {
                    "ok": False,
                    "verified": False,
                    "verification_method": "win32_foreground_guard",
                    "typed_chars": 0,
                    "error": "No external application window is focused (refusing to type into MARDA itself); specify target_window or focus Notepad/another app.",
                }
            hwnd = int(target_win["hwnd"])

        edit_hwnd: int | None = None

        def _find_edit(child_hwnd: int, _extra: Any) -> bool:
            nonlocal edit_hwnd
            cls = (win32gui.GetClassName(child_hwnd) or "").lower()
            if cls in {"richeditd2dpt", "edit"} and edit_hwnd is None:
                edit_hwnd = int(child_hwnd)
            return True

        try:
            win32gui.EnumChildWindows(hwnd, _find_edit, None)
        except Exception:  # noqa: BLE001
            edit_hwnd = None

        if edit_hwnd is not None:
            EM_REPLACESEL = 0x00C2
            WM_GETTEXTLENGTH = 0x000E
            WM_GETTEXT = 0x000D
            in_buf = ctypes.create_unicode_buffer(payload_text)
            ctypes.windll.user32.SendMessageW(edit_hwnd, EM_REPLACESEL, 1, in_buf)
            time.sleep(0.18)
            length = int(ctypes.windll.user32.SendMessageW(edit_hwnd, WM_GETTEXTLENGTH, 0, 0))
            readback = ""
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 2)
                ctypes.windll.user32.SendMessageW(edit_hwnd, WM_GETTEXT, length + 1, buf)
                readback = buf.value
            verified = payload_text in readback
            return {
                "ok": verified,
                "verified": verified,
                "verification_method": "win32_wm_gettext_readback",
                "hwnd": hwnd,
                "pid": target_win.get("pid"),
                "title": target_win.get("title", ""),
                "process": target_win.get("process", ""),
                "typed_chars": len(payload_text),
                "readback_text": readback,
                "error": "" if verified else "Text replacement sent, but WM_GETTEXT did not confirm the typed text.",
            }

        self._try_focus_hwnd(hwnd)
        sent = self._send_unicode_text(payload_text)
        still_visible = bool(win32gui.IsWindowVisible(hwnd))
        return {
            "ok": bool(sent > 0 and still_visible),
            "verified": bool(sent > 0 and still_visible),
            "verification_method": "win32_sendinput_foreground_check",
            "hwnd": hwnd,
            "pid": target_win.get("pid"),
            "title": target_win.get("title", ""),
            "process": target_win.get("process", ""),
            "typed_chars": sent,
            "error": "" if (sent > 0 and still_visible) else "Failed to send Unicode keystrokes to target window.",
        }

    # ------------------------------------------------------- Screenshots
    def _capture_hwnd_image(self, hwnd: int) -> Image.Image:
        win32gui, win32con, _, win32ui = _win32_modules()
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            time.sleep(0.15)
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        width = max(1, right - left)
        height = max(1, bottom - top)

        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        try:
            bitmap.CreateCompatibleBitmap(mfc_dc, width, height)
            save_dc.SelectObject(bitmap)
            # PW_RENDERFULLCONTENT (2) captures modern DWM/Electron/Chromium/Notepad frames cleanly
            res = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 2)
            if res == 0:
                res = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 0)
            bmpinfo = bitmap.GetInfo()
            bmpstr = bitmap.GetBitmapBits(True)
            img = Image.frombuffer(
                "RGB",
                (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
                bmpstr,
                "raw",
                "BGRX",
                0,
                1,
            )
            return img
        finally:
            try:
                win32gui.DeleteObject(bitmap.GetHandle())
            except Exception:
                pass
            try:
                save_dc.DeleteDC()
                mfc_dc.DeleteDC()
                win32gui.ReleaseDC(hwnd, hwnd_dc)
            except Exception:
                pass

    def capture_screenshot(self, window_target: str | None = None) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive(
            "capture_screenshot",
            {"window_target": window_target},
        )
        if bridged:
            meta = dict(bridged_out)
            if meta.get("verified"):
                self._last_screenshot = meta
            return meta
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        filename = f"shot-{stamp}.png"
        out_path = self.screenshots_dir() / filename
        method = "screen"
        captured_title = "Full Desktop"

        if window_target:
            win = self.find_window(window_target)
            if win is None:
                raise LookupError(f"No visible window matching '{window_target}' found to capture.")
            img = self._capture_hwnd_image(int(win["hwnd"]))
            method = "print_window"
            captured_title = win["title"]
        else:
            try:
                img = ImageGrab.grab(all_screens=True)
                method = "desktop_screen"
            except OSError:
                try:
                    img = ImageGrab.grab()
                    method = "desktop_primary_screen"
                except OSError:
                    windows = self.list_running_applications()
                    if not windows:
                        raise RuntimeError(
                            "Cannot capture full screen from a non-interactive desktop session and no visible window is open."
                        )
                    non_marda = [w for w in windows if not w.get("is_marda")]
                    pool = non_marda or windows
                    chosen = next((w for w in pool if w["foreground"]), pool[0])
                    img = self._capture_hwnd_image(int(chosen["hwnd"]))
                    method = "print_window_fallback"
                    captured_title = chosen["title"]

        img.save(out_path, format="PNG")
        size_bytes = out_path.stat().st_size if out_path.is_file() else 0
        decodable = False
        verified_w = 0
        verified_h = 0
        decode_err = ""
        try:
            with Image.open(out_path) as check_img:
                verified_w, verified_h = check_img.size
                check_img.verify()
            decodable = bool(size_bytes > 100 and verified_w > 0 and verified_h > 0)
        except (OSError, UnidentifiedImageError, ValueError) as exc:
            decode_err = str(exc)

        meta = {
            "ok": decodable,
            "verified": decodable,
            "verification_method": "pil_file_decode_and_stat",
            "filename": filename,
            "path": str(out_path),
            "url": f"/api/v1/personal/desktop/screenshots/{filename}",
            "width": verified_w or img.width,
            "height": verified_h or img.height,
            "size_bytes": size_bytes,
            "method": method,
            "target_title": captured_title,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "error": "" if decodable else (decode_err or "Screenshot PNG verification failed."),
        }
        if decodable:
            self._last_screenshot = meta
        return meta

    def last_screenshot(self) -> dict[str, Any] | None:
        if self._last_screenshot and Path(self._last_screenshot["path"]).is_file():
            return self._last_screenshot
        items = self.list_screenshots()
        return items[0] if items else None

    def list_screenshots(self, limit: int = 20) -> list[dict[str, Any]]:
        sdir = self.screenshots_dir()
        files = sorted(sdir.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
        return [
            {
                "filename": f.name,
                "path": str(f),
                "url": f"/api/v1/personal/desktop/screenshots/{f.name}",
                "size_bytes": f.stat().st_size,
                "created_at": datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc).isoformat(),
            }
            for f in files
        ]

    def get_screenshot_path(self, filename: str) -> Path | None:
        clean = Path(filename).name
        if not clean or clean != filename or not clean.lower().endswith(".png"):
            return None
        candidate = (self.screenshots_dir() / clean).resolve()
        if candidate.parent != self.screenshots_dir().resolve() or not candidate.is_file():
            return None
        return candidate

    # ---------------------------------------------------- Files & Folders
    def search_files(
        self,
        query: str,
        *,
        folders_only: bool = False,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clean = (query or "").strip().lower()
        if not clean:
            return []
        tokens = [t for t in clean.split() if len(t) >= 2]
        matches: list[dict[str, Any]] = []
        scanned = 0
        max_scan = 8000

        for root in self.permitted_roots():
            root_depth = len(root.parts)
            for current_root, dirs, files in os.walk(root):
                cur_path = Path(current_root)
                if len(cur_path.parts) - root_depth > 4 or scanned >= max_scan:
                    dirs[:] = []
                    continue
                dirs[:] = [d for d in dirs if not d.startswith(".") and d.lower() not in _SKIP_DIR_NAMES]
                for d in dirs:
                    scanned += 1
                    d_lower = d.lower()
                    if clean in d_lower or (tokens and all(t in d_lower for t in tokens)):
                        p = cur_path / d
                        matches.append(
                            {
                                "name": d,
                                "path": str(p),
                                "kind": "folder",
                                "root": root.name,
                                "exact": clean == d_lower,
                            }
                        )
                if not folders_only:
                    for fname in files:
                        scanned += 1
                        if fname.lower() in _BLOCKED_FILE_NAMES:
                            continue
                        f_lower = fname.lower()
                        if clean in f_lower or (tokens and all(t in f_lower for t in tokens)):
                            p = cur_path / fname
                            matches.append(
                                {
                                    "name": fname,
                                    "path": str(p),
                                    "kind": "file",
                                    "root": root.name,
                                    "exact": clean == f_lower,
                                }
                            )
                if scanned >= max_scan or len(matches) >= limit * 3:
                    break

        matches.sort(key=lambda m: (0 if m["exact"] else 1, len(m["path"])))
        trimmed = matches[:limit]
        if folders_only or any(m["kind"] == "folder" for m in trimmed):
            self._last_folder_results = [m for m in trimmed if m["kind"] == "folder"]
        return trimmed

    def resolve_permitted_folder(self, query: str) -> Path | None:
        raw = (query or "").strip()
        if not raw:
            return None
        home = Path.home()
        known = self._known_user_folders()
        low = re.sub(r"\s+", " ", raw.lower()).strip()
        alias_map = {
            "downloads": known["downloads"],
            "my downloads": known["downloads"],
            "downloads folder": known["downloads"],
            "my downloads folder": known["downloads"],
            "documents": known["documents"],
            "my documents": known["documents"],
            "documents folder": known["documents"],
            "my documents folder": known["documents"],
            "desktop": known["desktop"],
            "my desktop": known["desktop"],
            "desktop folder": known["desktop"],
            "pictures": known["pictures"],
            "my pictures": known["pictures"],
            "pictures folder": known["pictures"],
            "home": home,
        }
        cand = alias_map.get(low)
        if cand is not None and cand.is_dir() and self._is_permitted_path(cand):
            return cand.resolve()
        p = Path(raw)
        if p.exists() and p.is_dir() and self._is_permitted_path(p):
            return p.resolve()
        return None

    def open_folder_or_file(self, path_str: str) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive("open_folder_or_file", {"path_str": path_str})
        if bridged:
            return dict(bridged_out)
        resolved_known = self.resolve_permitted_folder(path_str)
        if resolved_known is not None:
            target = resolved_known
        else:
            target = Path(path_str)
            if not target.exists():
                hits = self.search_files(path_str, folders_only=True, limit=5)
                if not hits:
                    raise FileNotFoundError(f"No permitted file or folder matching '{path_str}' was found.")
                target = Path(hits[0]["path"])

        if not self._is_permitted_path(target):
            raise PermissionError("Path is outside MARDA's permitted user directories or refers to a protected secret file.")

        resolved_target = target.resolve()
        is_dir = resolved_target.is_dir()
        pre_hwnds = {
            int(w["hwnd"])
            for w in self._match_app_windows("explorer", self.list_running_applications(), include_marda=False)
        }
        proc = subprocess.Popen(["explorer.exe", str(resolved_target)])

        if not is_dir:
            return {
                "ok": True,
                "verified": True,
                "verification_method": "win32_explorer_file_launch",
                "path": str(resolved_target),
                "kind": "file",
                "pid": proc.pid,
                "hwnd": None,
                "title": resolved_target.name,
            }

        target_name_low = resolved_target.name.lower()
        matched_win: dict[str, Any] | None = None
        deadline = time.monotonic() + 4.5
        while time.monotonic() < deadline:
            exps = self._match_app_windows("explorer", self.list_running_applications(), include_marda=False)
            for w in exps:
                if int(w["hwnd"]) not in pre_hwnds or (target_name_low and target_name_low in str(w.get("title") or "").lower()):
                    matched_win = w
                    break
            if matched_win is not None:
                break
            time.sleep(0.15)

        if matched_win is not None:
            self._try_focus_hwnd(int(matched_win["hwnd"]))
            self._last_app_hwnds["explorer"] = int(matched_win["hwnd"])
            return {
                "ok": True,
                "verified": True,
                "verification_method": "win32_explorer_folder_window_poll",
                "path": str(resolved_target),
                "kind": "folder",
                "pid": matched_win.get("pid") or proc.pid,
                "hwnd": matched_win["hwnd"],
                "executable": matched_win.get("executable") or shutil.which("explorer.exe") or "explorer.exe",
                "window_class": matched_win.get("window_class", "CabinetWClass"),
                "title": matched_win.get("title") or resolved_target.name,
                "error": "",
            }

        return {
            "ok": False,
            "verified": False,
            "verification_method": "win32_explorer_folder_window_poll",
            "path": str(resolved_target),
            "kind": "folder",
            "pid": proc.pid,
            "hwnd": None,
            "title": resolved_target.name,
            "error": f"Launched File Explorer for '{resolved_target}', but Windows did not confirm a visible Explorer window.",
        }

    # ---------------------------------------------- System & Peripherals
    def system_status(self) -> dict[str, Any]:
        mem = _MEMORYSTATUSEX()
        mem.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem))

        pwr = _SYSTEM_POWER_STATUS()
        ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(pwr))
        disk = shutil.disk_usage(self._settings.data_dir)
        return {
            "memory_load_pct": int(mem.dwMemoryLoad),
            "memory_total_gb": round(mem.ullTotalPhys / (1024**3), 2),
            "memory_avail_gb": round(mem.ullAvailPhys / (1024**3), 2),
            "disk_free_gb": round(disk.free / (1024**3), 2),
            "disk_total_gb": round(disk.total / (1024**3), 2),
            "ac_power": pwr.ACLineStatus == 1,
            "battery_pct": None if pwr.BatteryLifePercent == 255 else int(pwr.BatteryLifePercent),
            "wave_in_count": int(ctypes.windll.winmm.waveInGetNumDevs()),
            "wave_out_count": int(ctypes.windll.winmm.waveOutGetNumDevs()),
        }

    def list_peripherals(self) -> dict[str, Any]:
        cameras: list[str] = []
        audio_endpoints: list[str] = []
        try:
            ps_script = (
                "$c=(Get-PnpDevice -Class Camera,Image -Status OK -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FriendlyName);"
                "$a=(Get-PnpDevice -Class AudioEndpoint -Status OK -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FriendlyName);"
                "Write-Output ('CAMS::' + ($c -join '|'));"
                "Write-Output ('AUDIO::' + ($a -join '|'))"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=4.0,
                **hidden_subprocess_kwargs(),
            )
            for line in proc.stdout.splitlines():
                if line.startswith("CAMS::"):
                    cameras = [x.strip() for x in line[6:].split("|") if x.strip()]
                elif line.startswith("AUDIO::"):
                    audio_endpoints = [x.strip() for x in line[7:].split("|") if x.strip()]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Peripheral PnP query failed: %s", exc)

        microphones = [a for a in audio_endpoints if any(k in a.lower() for k in ("mic", "input", "array", "headset"))]
        speakers = [a for a in audio_endpoints if a not in microphones]
        return {
            "cameras": cameras,
            "microphones": microphones,
            "speakers": speakers,
            "wave_in_count": int(ctypes.windll.winmm.waveInGetNumDevs()),
            "wave_out_count": int(ctypes.windll.winmm.waveOutGetNumDevs()),
        }

    # ----------------------------------------- Chrome DevTools Automation
    def _chrome_raw_tabs(self, debug_port: int | None = None) -> dict[str, Any]:
        port = int(debug_port) if debug_port is not None else self._active_chrome_debug_port
        try:
            with httpx.Client(transport=self._transport, timeout=1.5) as client:
                resp = client.get(f"http://127.0.0.1:{port}/json/list")
                resp.raise_for_status()
            pages = [
                p for p in (resp.json() or [])
                if str(p.get("type", "")).lower() == "page"
            ]
            return {"connected": True, "debug_port": port, "tabs": pages[:25], "error": ""}
        except (httpx.HTTPError, ValueError) as exc:
            return {"connected": False, "debug_port": port, "tabs": [], "error": str(exc)}

    def chrome_list_tabs(self, debug_port: int | None = None) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive("chrome_list_tabs", {"debug_port": debug_port})
        if bridged:
            return dict(bridged_out)
        raw = self._chrome_raw_tabs(debug_port=debug_port)
        if not raw["connected"]:
            return raw
        pages = [
            {"id": p.get("id", ""), "title": p.get("title", ""), "url": p.get("url", "")}
            for p in raw["tabs"]
        ]
        return {"connected": True, "debug_port": raw["debug_port"], "tabs": pages, "error": ""}

    @staticmethod
    def _cdp_eval(ws_url: str, expression: str, *, timeout: float = 6.0) -> Any:
        if not ws_url:
            return None
        try:
            from websockets.sync.client import connect as ws_connect

            with ws_connect(ws_url, open_timeout=2.5, close_timeout=1.5) as ws:
                ws.send(
                    json.dumps(
                        {
                            "id": 1,
                            "method": "Runtime.evaluate",
                            "params": {
                                "expression": expression,
                                "returnByValue": True,
                                "awaitPromise": True,
                            },
                        }
                    )
                )
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    raw_msg = ws.recv(timeout=max(0.2, deadline - time.monotonic()))
                    msg = json.loads(raw_msg)
                    if msg.get("id") == 1:
                        result_obj = (msg.get("result") or {}).get("result") or {}
                        return result_obj.get("value")
        except Exception as exc:  # noqa: BLE001
            logger.debug("CDP evaluate failed on %s: %s", ws_url, exc)
        return None

    def _cdp_navigate(self, ws_url: str, url: str, *, wait_seconds: float = 3.0) -> dict[str, Any]:
        if not ws_url:
            return {"ok": False}
        try:
            from websockets.sync.client import connect as ws_connect

            with ws_connect(ws_url, open_timeout=2.5, close_timeout=1.5) as ws:
                ws.send(json.dumps({"id": 1, "method": "Page.enable"}))
                ws.send(json.dumps({"id": 2, "method": "Page.navigate", "params": {"url": url}}))
                deadline = time.monotonic() + wait_seconds
                while time.monotonic() < deadline:
                    try:
                        raw_msg = ws.recv(timeout=0.35)
                        msg = json.loads(raw_msg)
                        if msg.get("id") == 2 and (msg.get("result") or {}).get("frameId"):
                            break
                    except Exception:
                        break
            time.sleep(1.2)
            meta: Any = None
            redir_deadline = time.monotonic() + 2.5
            while time.monotonic() < redir_deadline:
                meta = self._cdp_eval(
                    ws_url,
                    "(() => ({title: document.title || '', url: location.href || '', readyState: document.readyState || ''}))()",
                    timeout=3.0,
                )
                cur_u = str(meta.get("url") or "") if isinstance(meta, dict) else ""
                if cur_u and "/goto?" not in cur_u and "google.com/url?" not in cur_u:
                    break
                time.sleep(0.35)
            return {"ok": True, **(meta if isinstance(meta, dict) else {"url": url})}
        except Exception as exc:  # noqa: BLE001
            logger.debug("CDP navigate failed: %s", exc)
            return {"ok": False, "error": str(exc)}

    @staticmethod
    def _is_marda_tab_url(url: str) -> bool:
        low = (url or "").strip().lower()
        return low.startswith(("http://127.0.0.1:8000", "http://localhost:8000"))

    def _pick_external_tab(self, tabs: list[dict[str, Any]], *, prefer_url_substr: str = "") -> dict[str, Any] | None:
        external = [t for t in tabs if not self._is_marda_tab_url(str(t.get("url") or ""))]
        pool = external or tabs
        if not pool:
            return None
        if prefer_url_substr:
            hit = next((t for t in pool if prefer_url_substr.lower() in str(t.get("url") or "").lower()), None)
            if hit is not None:
                return hit
        http_first = next((t for t in pool if str(t.get("url") or "").startswith(("http://", "https://"))), None)
        return http_first or pool[0]

    def chrome_open_url(self, url: str, *, debug_port: int | None = None, new_tab: bool = True) -> dict[str, Any]:
        clean = (url or "").strip()
        parts = urlsplit(clean)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("URL must be a valid http:// or https:// address.")
        bridged, bridged_out = self._dispatch_interactive(
            "chrome_open_url",
            {"url": clean, "debug_port": debug_port, "new_tab": new_tab},
        )
        if bridged:
            return dict(bridged_out)
        port = int(debug_port) if debug_port is not None else self._active_chrome_debug_port
        tabs_info = self._chrome_raw_tabs(debug_port=port)
        if tabs_info["connected"]:
            ext_win = self.find_window("chrome")
            if ext_win is not None:
                self._try_focus_hwnd(int(ext_win["hwnd"]))
            try:
                with httpx.Client(transport=self._transport, timeout=2.5) as client:
                    if new_tab or not tabs_info["tabs"]:
                        resp = client.put(f"http://127.0.0.1:{port}/json/new?{clean}")
                        if resp.status_code >= 400:
                            resp = client.get(f"http://127.0.0.1:{port}/json/new?{clean}")
                        resp.raise_for_status()
                        tab = resp.json()
                        tab_id = str(tab.get("id") or "")
                        if tab_id:
                            client.get(f"http://127.0.0.1:{port}/json/activate/{tab_id}")
                        ws_url = str(tab.get("webSocketDebuggerUrl") or "")
                        verified_url = str(tab.get("url") or clean)
                        verified_title = str(tab.get("title") or "")
                        if (ws_url or tab_id) and not (self._transport is not None and verified_url.startswith(("http://", "https://"))):
                            nav_deadline = time.monotonic() + 3.5
                            while time.monotonic() < nav_deadline:
                                if ws_url:
                                    eval_meta = self._cdp_eval(
                                        ws_url,
                                        "(() => ({url: location.href || '', title: document.title || ''}))()",
                                        timeout=1.5,
                                    )
                                    if isinstance(eval_meta, dict) and eval_meta.get("url"):
                                        cand_url = str(eval_meta["url"])
                                        verified_url = cand_url
                                        verified_title = str(eval_meta.get("title") or verified_title)
                                        if cand_url.startswith(("http://", "https://")):
                                            break
                                if tab_id:
                                    cur_tabs = self._chrome_raw_tabs(debug_port=port).get("tabs") or []
                                    hit = next((t for t in cur_tabs if str(t.get("id") or "") == tab_id), None)
                                    if hit and str(hit.get("url") or "").startswith(("http://", "https://")):
                                        verified_url = str(hit["url"])
                                        verified_title = str(hit.get("title") or verified_title)
                                        break
                                time.sleep(0.25)
                        nav_ok = bool((tab_id or tab) and str(verified_url).startswith(("http://", "https://")))
                        return {
                            "ok": nav_ok,
                            "verified": nav_ok,
                            "verification_method": "cdp_tab_create_and_eval",
                            "mode": "devtools_new_tab",
                            "debug_port": port,
                            "url": verified_url,
                            "title": verified_title,
                            "hwnd": ext_win["hwnd"] if ext_win else None,
                            "pid": ext_win["pid"] if ext_win else None,
                            "executable": ext_win.get("executable", "") if ext_win else "",
                            "tab": tab,
                            "error": "" if nav_ok else f"Chrome tab stayed at '{verified_url}' instead of navigating to '{clean}'.",
                        }
            except (httpx.HTTPError, ValueError) as exc:
                logger.debug("CDP open_url failed: %s", exc)
        launched = self.open_application("chrome", url=clean, debug_port=debug_port)
        ok_launch = bool(launched.get("verified"))
        return {
            **launched,
            "ok": ok_launch,
            "verified": ok_launch,
            "mode": "chrome_launch",
            "url": clean,
        }

    @staticmethod
    def _rank_search_results(query: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        q_tokens = set(tokenize(query))
        research_domains = (
            "pubmed", "ncbi.nlm.nih.gov", "pmc.", "ieee", "springer", "sciencedirect",
            "mdpi", "nature", "arxiv", "frontiersin", "plos", "scholar", ".edu", "researchgate",
        )
        ranked: list[dict[str, Any]] = []
        for idx, item in enumerate(items):
            url = str(item.get("url") or "").strip()
            title = str(item.get("title") or "").strip()
            snippet = str(item.get("snippet") or "").strip()
            if not url.startswith(("http://", "https://")) or not title:
                continue
            domain = (str(item.get("display_domain") or "").strip() or urlsplit(url).netloc).lower()
            raw_host = urlsplit(url).netloc.lower()
            if "google." in raw_host and "/url?" not in url and "/goto?" not in url:
                continue
            overlap = len(q_tokens & set(tokenize(f"{title} {snippet}")))
            hay = f"{domain} {url.lower()} {title.lower()} {snippet.lower()}"
            is_research = any(d in hay for d in research_domains)
            score = overlap * 2.0 + (3.0 if is_research else 0.0) - (idx * 0.15)
            ranked.append(
                {
                    "index": len(ranked) + 1,
                    "title": title,
                    "url": url,
                    "domain": domain,
                    "snippet": snippet,
                    "is_research": is_research,
                    "score": round(score, 2),
                }
            )
        return sorted(ranked, key=lambda r: r["score"], reverse=True)

    def _inspect_google_tab(self, ws_url: str, query: str) -> dict[str, Any]:
        js = r"""
        (() => {
          const href = location.href || '';
          const title = document.title || '';
          const bodyText = (document.body && document.body.innerText || '').slice(0, 4000);
          const captcha = href.includes('/sorry/') || /unusual traffic|not a robot|recaptcha/i.test(bodyText);
          const links = [];
          const seen = new Set();
          document.querySelectorAll('a h3, div#search a[href] h3').forEach((h3) => {
            const a = h3.closest('a');
            if (!a || !a.href || seen.has(a.href)) return;
            seen.add(a.href);
            const container = a.closest('div.g, div[data-hveid], div.MjjYud') || a.parentElement?.parentElement;
            const citeEl = (a.querySelector('cite') || (container && container.querySelector('cite')));
            const display_domain = citeEl ? (citeEl.innerText || '').replace(/\s.*$/, '').trim() : '';
            const snippet = container ? (container.innerText || '').replace(/\s+/g, ' ').slice(0, 280) : '';
            links.push({title: (h3.innerText || '').trim(), url: a.href, display_domain, snippet});
          });
          return {href, title, captcha, links: links.slice(0, 12)};
        })()
        """
        data = self._cdp_eval(ws_url, js, timeout=4.5)
        if not isinstance(data, dict):
            return {"verified_loaded": False, "captcha_detected": False, "results": []}
        captcha = bool(data.get("captcha"))
        results = [] if captcha else self._rank_search_results(query, data.get("links") or [])
        return {
            "verified_loaded": bool(data.get("href")),
            "page_title": str(data.get("title") or ""),
            "captcha_detected": captcha,
            "results": results,
        }

    def chrome_google_search(self, query: str, *, debug_port: int | None = None) -> dict[str, Any]:
        q = (query or "").strip()
        if not q:
            raise ValueError("Search query cannot be empty.")
        bridged, bridged_out = self._dispatch_interactive(
            "chrome_google_search",
            {"query": q, "debug_port": debug_port},
        )
        if bridged:
            return dict(bridged_out)
        search_url = f"https://www.google.com/search?q={quote_plus(q)}"
        res = self.chrome_open_url(search_url, debug_port=debug_port, new_tab=True)
        port = int(res.get("debug_port") or debug_port or self._active_chrome_debug_port)
        ws_url = str((res.get("tab") or {}).get("webSocketDebuggerUrl") or "")
        if not ws_url:
            raw_tabs = self._chrome_raw_tabs(debug_port=port).get("tabs", [])
            match = next((t for t in raw_tabs if "google.com/search" in str(t.get("url", ""))), None)
            if match:
                ws_url = str(match.get("webSocketDebuggerUrl") or "")

        self._last_search_query = q
        self._last_search_results = []
        self._last_search_captcha = False
        extracted = {"verified_loaded": False, "captcha_detected": False, "results": []}
        if ws_url:
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                time.sleep(0.55)
                extracted = self._inspect_google_tab(ws_url, q)
                if extracted.get("captcha_detected") or extracted.get("results"):
                    break
            self._last_search_captcha = bool(extracted.get("captcha_detected"))
            self._last_search_results = list(extracted.get("results") or [])

        verified_loaded = bool(extracted.get("verified_loaded"))
        verified = bool(verified_loaded and not self._last_search_captcha and len(self._last_search_results) > 0)
        return {
            **res,
            "ok": bool(res.get("ok") and not self._last_search_captcha),
            "query": q,
            "results": self._last_search_results,
            "result_count": len(self._last_search_results),
            "captcha_detected": self._last_search_captcha,
            "verified_loaded": verified_loaded,
            "verified": verified,
            "verification_method": "cdp_dom_serp_inspection",
            "error": (
                "Google presented a CAPTCHA check in external Chrome. Complete the verification directly in Chrome if desired."
                if self._last_search_captcha
                else ("" if verified else "Opened Google search in external Chrome, but could not verify parsed search results via Chrome CDP.")
            ),
        }

    @staticmethod
    def _parse_result_index(value: str | int | None) -> int | None:
        if value is None:
            return None
        if isinstance(value, int):
            return value
        raw = str(value).strip().lower()
        word_map = {"first": 1, "1st": 1, "one": 1, "second": 2, "2nd": 2, "two": 2, "third": 3, "3rd": 3, "three": 3, "fourth": 4, "4th": 4, "fifth": 5, "5th": 5}
        if raw in word_map:
            return word_map[raw]
        m = re.match(r"^(\d+)", raw)
        if m:
            return int(m.group(1))
        return None

    def chrome_open_search_result(
        self,
        index_or_title: str | int | None = None,
        *,
        prefer_research: bool = True,
        index: int | None = None,
        debug_port: int | None = None,
    ) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive(
            "chrome_open_search_result",
            {
                "index_or_title": index_or_title,
                "prefer_research": prefer_research,
                "index": index,
                "debug_port": debug_port,
            },
        )
        if bridged:
            return dict(bridged_out)
        port = int(debug_port) if debug_port is not None else self._active_chrome_debug_port
        if self._last_search_captcha:
            return {
                "ok": False,
                "verified": False,
                "captcha_detected": True,
                "error": "Google displayed a verification/CAPTCHA check in Chrome. Complete it in Chrome and ask again.",
            }
        candidates = list(self._last_search_results)
        raw_tabs = self._chrome_raw_tabs(debug_port=port)
        search_tab = next(
            (t for t in raw_tabs.get("tabs", []) if "google.com/search" in str(t.get("url", ""))),
            None,
        )
        if not candidates and search_tab and search_tab.get("webSocketDebuggerUrl"):
            live = self._inspect_google_tab(str(search_tab["webSocketDebuggerUrl"]), self._last_search_query or "")
            if live.get("captcha_detected"):
                self._last_search_captcha = True
                return {
                    "ok": False,
                    "verified": False,
                    "captcha_detected": True,
                    "error": "Google displayed a verification/CAPTCHA check in Chrome. Complete it in Chrome and ask again.",
                }
            candidates = list(live.get("results") or [])
            self._last_search_results = candidates

        if not candidates:
            return {
                "ok": False,
                "verified": False,
                "captcha_detected": False,
                "error": "No search results are available to open yet. Run a Google search in Chrome first.",
            }

        resolved_idx = index if index is not None else self._parse_result_index(index_or_title)
        chosen: dict[str, Any] | None = None
        if resolved_idx is not None and 1 <= resolved_idx <= len(candidates):
            chosen = candidates[resolved_idx - 1]
        elif index_or_title and isinstance(index_or_title, str):
            needle = index_or_title.strip().lower()
            chosen = next((c for c in candidates if needle in str(c.get("title") or "").lower() or needle in str(c.get("url") or "").lower()), None)
        if chosen is None:
            if prefer_research:
                research_hits = [c for c in candidates if c.get("is_research")]
                chosen = research_hits[0] if research_hits else candidates[0]
            else:
                chosen = candidates[0]

        nav_title = chosen["title"]
        nav_url = chosen["url"]
        if search_tab and search_tab.get("webSocketDebuggerUrl"):
            nav = self._cdp_navigate(str(search_tab["webSocketDebuggerUrl"]), chosen["url"])
            if nav.get("ok"):
                nav_title = str(nav.get("title") or nav_title)
                nav_url = str(nav.get("url") or nav_url)
                with httpx.Client(transport=self._transport, timeout=2.0) as client:
                    if search_tab.get("id"):
                        client.get(f"http://127.0.0.1:{port}/json/activate/{search_tab['id']}")
                nav_verified = bool(nav_url and "google.com/search" not in nav_url)
                return {
                    "ok": nav_verified,
                    "title": nav_title,
                    "url": nav_url,
                    "domain": chosen.get("domain", ""),
                    "is_research": bool(chosen.get("is_research")),
                    "verified": nav_verified,
                    "verification_method": "cdp_navigation_and_url_check",
                    "error": "" if nav_verified else "Chrome did not navigate away from search results page.",
                }

        opened = self.chrome_open_url(chosen["url"], debug_port=port, new_tab=True)
        nav_ok = bool(opened.get("verified"))
        return {
            "ok": nav_ok,
            "title": str(opened.get("title") or nav_title),
            "url": str(opened.get("url") or nav_url),
            "domain": chosen.get("domain", ""),
            "is_research": bool(chosen.get("is_research")),
            "verified": nav_ok,
            "verification_method": str(opened.get("verification_method") or "cdp_tab_create"),
            "error": "" if nav_ok else str(opened.get("error") or "Failed to open search result URL in Chrome."),
        }

    def chrome_switch_tab(self, target: str, *, debug_port: int | None = None) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive("chrome_switch_tab", {"target": target, "debug_port": debug_port})
        if bridged:
            return dict(bridged_out)
        port = int(debug_port) if debug_port is not None else self._active_chrome_debug_port
        info = self.chrome_list_tabs(debug_port=port)
        if not info["connected"]:
            raise RuntimeError(f"Chrome DevTools is not connected on port {port}.")
        clean = (target or "").strip().lower()
        chosen = next(
            (t for t in info["tabs"] if t["id"] == target or clean in t["title"].lower() or clean in t["url"].lower()),
            None,
        )
        if chosen is None and clean.isdigit():
            idx = int(clean) - 1
            if 0 <= idx < len(info["tabs"]):
                chosen = info["tabs"][idx]
        if chosen is None:
            raise LookupError(f"No open Chrome tab matching '{target}'.")
        with httpx.Client(transport=self._transport, timeout=2.0) as client:
            client.get(f"http://127.0.0.1:{port}/json/activate/{chosen['id']}").raise_for_status()
        ext_win = self.find_window("chrome")
        if ext_win is not None:
            self._try_focus_hwnd(int(ext_win["hwnd"]))
        return {
            "ok": True,
            "verified": True,
            "verification_method": "cdp_activate_tab",
            "tab": chosen,
        }

    def chrome_close_tab(self, target: str, *, debug_port: int | None = None) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive("chrome_close_tab", {"target": target, "debug_port": debug_port})
        if bridged:
            return dict(bridged_out)
        port = int(debug_port) if debug_port is not None else self._active_chrome_debug_port
        info = self.chrome_list_tabs(debug_port=port)
        if not info["connected"]:
            raise RuntimeError(f"Chrome DevTools is not connected on port {port}.")
        tabs = info.get("tabs") or []
        clean = (target or "").strip().lower()
        chosen = next(
            (t for t in tabs if t["id"] == target or (clean and (clean in t["title"].lower() or clean in t["url"].lower()))),
            None,
        )
        if chosen is None and clean.isdigit():
            idx = int(clean) - 1
            if 0 <= idx < len(tabs):
                chosen = tabs[idx]
        if chosen is None:
            raise LookupError(f"No open Chrome tab matching '{target}'.")
        if self._is_marda_tab_url(str(chosen.get("url") or "")):
            raise PermissionError("Refusing to close MARDA's own dashboard tab.")
        tab_id = str(chosen["id"])
        with httpx.Client(transport=self._transport, timeout=2.0) as client:
            client.get(f"http://127.0.0.1:{port}/json/close/{tab_id}").raise_for_status()
        still_open = True
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            time.sleep(0.15)
            after = self.chrome_list_tabs(debug_port=port)
            still_open = any(str(t.get("id")) == tab_id for t in (after.get("tabs") or []))
            if not still_open:
                break
        return {
            "ok": not still_open,
            "verified": not still_open,
            "verification_method": "cdp_close_and_tab_list_recheck",
            "closed_tab_id": tab_id,
            "closed_title": chosen.get("title", ""),
            "error": "" if not still_open else "Tab close requested, but tab is still present in Chrome.",
        }

    def chrome_navigate_history(self, direction: str, *, debug_port: int | None = None) -> dict[str, Any]:
        dir_norm = (direction or "").strip().lower()
        if dir_norm not in {"back", "forward"}:
            raise ValueError("Direction must be 'back' or 'forward'.")
        bridged, bridged_out = self._dispatch_interactive("chrome_navigate_history", {"direction": dir_norm, "debug_port": debug_port})
        if bridged:
            return dict(bridged_out)
        port = int(debug_port) if debug_port is not None else self._active_chrome_debug_port
        raw = self._chrome_raw_tabs(debug_port=port)
        if not raw["connected"]:
            return {
                "ok": False,
                "verified": False,
                "verification_method": "cdp_navigation_history_verify",
                "direction": dir_norm,
                "error": f"Chrome DevTools is not listening on port {port}. Open Chrome via MARDA first.",
            }
        target_tab = self._pick_external_tab(raw.get("tabs") or [])
        if target_tab is None or not target_tab.get("webSocketDebuggerUrl"):
            return {
                "ok": False,
                "verified": False,
                "verification_method": "cdp_navigation_history_verify",
                "direction": dir_norm,
                "error": "No inspectable external Chrome tab found.",
            }
        ws_url = str(target_tab["webSocketDebuggerUrl"])
        previous_url = str(target_tab.get("url") or "")
        try:
            from websockets.sync.client import connect as ws_connect

            with ws_connect(ws_url, open_timeout=2.5, close_timeout=1.5) as ws:
                ws.send(json.dumps({"id": 1, "method": "Page.enable"}))
                ws.send(json.dumps({"id": 2, "method": "Page.getNavigationHistory"}))
                history: dict[str, Any] = {}
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    msg = json.loads(ws.recv(timeout=max(0.2, deadline - time.monotonic())))
                    if msg.get("id") == 2:
                        history = msg.get("result") or {}
                        break
                entries = list(history.get("entries") or [])
                cur_idx = int(history.get("currentIndex") or 0)
                next_idx = cur_idx - 1 if dir_norm == "back" else cur_idx + 1
                if not entries or next_idx < 0 or next_idx >= len(entries):
                    return {
                        "ok": False,
                        "verified": False,
                        "verification_method": "cdp_navigation_history_verify",
                        "direction": dir_norm,
                        "url": previous_url,
                        "error": f"No {dir_norm} history entry is available in this Chrome tab.",
                    }
                entry_id = int(entries[next_idx]["id"])
                ws.send(json.dumps({"id": 3, "method": "Page.navigateToHistoryEntry", "params": {"entryId": entry_id}}))
                deadline2 = time.monotonic() + 2.5
                while time.monotonic() < deadline2:
                    msg = json.loads(ws.recv(timeout=max(0.2, deadline2 - time.monotonic())))
                    if msg.get("id") == 3:
                        break
            time.sleep(0.8)
            meta = self._cdp_eval(
                ws_url,
                "(() => ({url: location.href || '', title: document.title || ''}))()",
                timeout=3.0,
            )
            cur_url = str(meta.get("url") if isinstance(meta, dict) else entries[next_idx].get("url") or "")
            cur_title = str(meta.get("title") if isinstance(meta, dict) else entries[next_idx].get("title") or "")
            moved = bool(cur_url and (cur_url != previous_url or cur_url == entries[next_idx].get("url")))
            return {
                "ok": moved,
                "verified": moved,
                "verification_method": "cdp_navigation_history_verify",
                "direction": dir_norm,
                "previous_url": previous_url,
                "url": cur_url,
                "title": cur_title,
                "error": "" if moved else f"Chrome did not confirm {dir_norm} navigation.",
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "verified": False,
                "verification_method": "cdp_navigation_history_verify",
                "direction": dir_norm,
                "previous_url": previous_url,
                "error": str(exc),
            }

    def chrome_navigate_back(self, *, debug_port: int | None = None) -> dict[str, Any]:
        return self.chrome_navigate_history("back", debug_port=debug_port)

    def chrome_navigate_forward(self, *, debug_port: int | None = None) -> dict[str, Any]:
        return self.chrome_navigate_history("forward", debug_port=debug_port)

    @staticmethod
    def _extract_findings(text: str) -> list[str]:
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text or "") if len(s.strip()) >= 35]
        cues = ("found", "finding", "show", "demonstrat", "result", "conclu", "accuracy", "sensor", "imu", "gait", "suggest", "significant")
        picks = [s for s in sentences if any(c in s.lower() for c in cues)]
        return (picks or sentences)[:4]

    def chrome_read_current_page(self, desktop_service: Any | None = None, *, debug_port: int | None = None) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive("chrome_read_current_page", {"debug_port": debug_port})
        if bridged:
            res = dict(bridged_out)
            if res.get("verified"):
                self._last_page_content = res
            return res
        port = int(debug_port) if debug_port is not None else self._active_chrome_debug_port
        info = self._chrome_raw_tabs(debug_port=port)
        if not info["connected"]:
            return {
                "connected": False,
                "verified": False,
                "error": f"Chrome DevTools is not listening on port {port}. Open Chrome via MARDA first.",
                "title": "",
                "url": "",
                "summary": "",
                "findings": [],
            }
        http_tabs = [t for t in info["tabs"] if str(t.get("url", "")).startswith(("http://", "https://"))]
        if not http_tabs:
            return {
                "connected": True,
                "verified": False,
                "title": info["tabs"][0].get("title", "") if info["tabs"] else "",
                "url": "",
                "summary": "No HTTP(S) page is currently active.",
                "findings": [],
                "error": "No HTTP(S) page is currently active in Chrome.",
            }
        # Prefer external content tabs over MARDA's own localhost dashboard if both are open
        external_tabs = [t for t in http_tabs if not self._is_marda_tab_url(str(t.get("url", "")))]
        active = external_tabs[0] if external_tabs else http_tabs[0]

        ws_url = str(active.get("webSocketDebuggerUrl") or "")
        if ws_url:
            dom = self._cdp_eval(
                ws_url,
                r"""
                (() => {
                  const title = document.title || '';
                  const url = location.href || '';
                  const mainEl = document.querySelector('article, main, [role="main"]') || document.body;
                  const text = (mainEl ? mainEl.innerText : '').replace(/\s+/g, ' ').trim().slice(0, 15000);
                  return {title, url, text};
                })()
                """,
                timeout=4.5,
            )
            if isinstance(dom, dict) and len(str(dom.get("text") or "")) >= 40:
                body_text = str(dom["text"])
                summary = extractive_summary(body_text, max_sentences=4, max_chars=850)
                findings = self._extract_findings(body_text)
                result = {
                    "connected": True,
                    "verified": True,
                    "verification_method": "cdp_dom_text_extraction",
                    "title": str(dom.get("title") or active.get("title") or ""),
                    "url": str(dom.get("url") or active.get("url") or ""),
                    "summary": summary,
                    "findings": findings,
                    "excerpt": body_text[:1500],
                    "content": body_text,
                    "source": "chrome_cdp_dom",
                }
                self._last_page_content = result
                return result

        if desktop_service is not None:
            try:
                inspected = desktop_service.inspect_url("local", active["url"], save_to_knowledge=False, propose_followup=False)
                findings = self._extract_findings(inspected.get("excerpt") or inspected.get("summary") or "")
                result = {
                    "connected": True,
                    "verified": True,
                    "verification_method": "http_inspect_fallback",
                    "title": inspected.get("title") or active.get("title", ""),
                    "url": active["url"],
                    "summary": inspected.get("summary") or "",
                    "findings": findings,
                    "excerpt": inspected.get("excerpt") or "",
                    "source": "http_inspect",
                }
                self._last_page_content = result
                return result
            except Exception as exc:  # noqa: BLE001
                return {
                    "connected": True,
                    "verified": False,
                    "title": active.get("title", ""),
                    "url": active.get("url", ""),
                    "summary": f"Tab is open ({active['url']}), but page text could not be extracted: {exc}",
                    "findings": [],
                    "error": str(exc),
                }

        return {
            "connected": True,
            "verified": False,
            "title": active.get("title", ""),
            "url": active.get("url", ""),
            "summary": f"Tab is open ({active.get('url', '')}), but page DOM text could not be extracted via CDP.",
            "findings": [],
            "error": "Unable to extract page text via Chrome CDP.",
        }

    def last_page_content(self) -> dict[str, Any] | None:
        return self._last_page_content

    # --------------------------------------------------------- Bluetooth Control
    def open_bluetooth_settings(self, *, wait_seconds: float = 4.0) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive(
            "open_bluetooth_settings",
            {"wait_seconds": wait_seconds},
        )
        if bridged:
            return dict(bridged_out)

        before_hwnds = {int(w.get("hwnd") or 0) for w in self.list_running_applications() if w.get("hwnd")}
        proc = subprocess.Popen(["explorer.exe", "ms-settings:bluetooth"])
        deadline = time.monotonic() + max(1.0, float(wait_seconds))
        win: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            wins = self.list_running_applications()
            for w in wins:
                title_low = str(w.get("title") or "").lower()
                proc_low = str(w.get("process") or "").lower()
                is_settings = (
                    "bluetooth" in title_low
                    or "settings" in title_low
                    or "systemsettings" in proc_low
                    or (proc_low == "applicationframehost.exe" and int(w.get("hwnd") or 0) not in before_hwnds)
                )
                if is_settings and not w.get("is_marda"):
                    win = w
                    break
            if win is not None:
                break
            time.sleep(0.25)

        focused = False
        hwnd = int(win.get("hwnd") or 0) if win else 0
        if hwnd:
            focused = self._try_focus_hwnd(hwnd)

        ok = bool(win is not None and hwnd > 0)
        return {
            "ok": ok,
            "verified": ok,
            "app": "bluetooth",
            "uri": "ms-settings:bluetooth",
            "launch_mode": "windows_settings_uri",
            "hwnd": hwnd or None,
            "pid": int(win.get("pid") or proc.pid) if win else int(getattr(proc, "pid", 0) or 0) or None,
            "title": str(win.get("title") or "Settings") if win else "",
            "foreground": focused,
            "verification_method": "win32_settings_window_verify",
            "error": "" if ok else "Triggered Windows Bluetooth settings, but could not verify an open Settings window.",
        }

    def bluetooth_status(self, *, include_devices: bool = True, scan: bool = False) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive(
            "bluetooth_status",
            {"include_devices": include_devices, "scan": scan},
        )
        if bridged:
            return dict(bridged_out)
        return self._bluetooth.status(include_devices=include_devices, scan=scan)

    def bluetooth_set_power(self, enabled: bool) -> dict[str, Any]:
        bridged, bridged_out = self._dispatch_interactive(
            "bluetooth_set_power",
            {"enabled": bool(enabled)},
        )
        if bridged:
            return dict(bridged_out)
        return self._bluetooth.set_radio_state(bool(enabled))

    def bluetooth_pair(self, device: str, *, pin: str | None = None) -> dict[str, Any]:
        clean = (device or "").strip()
        if not clean:
            raise ValueError("Bluetooth device name or MAC address is required to pair.")
        bridged, bridged_out = self._dispatch_interactive(
            "bluetooth_pair",
            {"device": clean, "pin": pin},
        )
        if bridged:
            return dict(bridged_out)
        return self._bluetooth.pair_device(clean, pin=pin)

    def bluetooth_connect(self, device: str) -> dict[str, Any]:
        clean = (device or "").strip()
        if not clean:
            raise ValueError("Bluetooth device name or MAC address is required to connect.")
        bridged, bridged_out = self._dispatch_interactive(
            "bluetooth_connect",
            {"device": clean},
        )
        if bridged:
            return dict(bridged_out)
        return self._bluetooth.connect_device(clean)

    def bluetooth_disconnect(self, device: str) -> dict[str, Any]:
        clean = (device or "").strip()
        if not clean:
            raise ValueError("Bluetooth device name or MAC address is required to disconnect.")
        bridged, bridged_out = self._dispatch_interactive(
            "bluetooth_disconnect",
            {"device": clean},
        )
        if bridged:
            return dict(bridged_out)
        return self._bluetooth.disconnect_device(clean)

    def bluetooth_unpair(self, device: str) -> dict[str, Any]:
        clean = (device or "").strip()
        if not clean:
            raise ValueError("Bluetooth device name or MAC address is required to unpair.")
        bridged, bridged_out = self._dispatch_interactive(
            "bluetooth_unpair",
            {"device": clean},
        )
        if bridged:
            return dict(bridged_out)
        return self._bluetooth.unpair_device(clean)
