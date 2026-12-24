"""Authenticated local loopback Windows desktop execution bridge & session inspector."""

from __future__ import annotations

import argparse
import atexit
import ctypes
import hmac
import json
import logging
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import uuid
from ctypes import wintypes
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from backend.core.config import Settings

logger = logging.getLogger(__name__)

DEFAULT_BRIDGE_PORT = int(os.getenv("MARDA_DESKTOP_BRIDGE_PORT", "8765") or 8765)
BRIDGE_STATE_FILENAME = "desktop_bridge.json"
BRIDGE_MUTEX_NAME = "Local\\MARDA_DesktopBridge_Mutex"
ALLOWED_BRIDGE_ACTIONS = frozenset({
    "health",
    "diagnostics",
    "list_windows",
    "open_application",
    "focus_window",
    "minimize_window",
    "maximize_window",
    "restore_window",
    "capture_screenshot",
    "open_folder_or_file",
    "open_notepad_and_type",
    "type_text",
    "chrome_list_tabs",
    "chrome_open_url",
    "chrome_google_search",
    "chrome_open_search_result",
    "chrome_switch_tab",
    "chrome_close_tab",
    "chrome_navigate_history",
    "chrome_read_current_page",
    "close_window_approved",
    "open_bluetooth_settings",
    "bluetooth_status",
    "bluetooth_set_power",
    "bluetooth_pair",
    "bluetooth_connect",
    "bluetooth_disconnect",
    "bluetooth_unpair",
    "close_application",
    "close_all_applications",
    "message_app_action",
})


def get_pid_session_id(pid: int) -> int | None:
    if pid <= 0 or os.name != "nt":
        return None
    try:
        sid = wintypes.DWORD()
        ok = ctypes.windll.kernel32.ProcessIdToSessionId(wintypes.DWORD(int(pid)), ctypes.byref(sid))
        return int(sid.value) if ok else None
    except Exception:  # noqa: BLE001
        return None


def get_active_console_session_id() -> int:
    if os.name != "nt":
        return -1
    try:
        return int(ctypes.windll.kernel32.WTSGetActiveConsoleSessionId())
    except Exception:  # noqa: BLE001
        return -1


def get_current_thread_desktop() -> str:
    if os.name != "nt":
        return "non-windows"
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        h_desk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        if not h_desk:
            return ""
        buf = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD()
        if user32.GetUserObjectInformationW(h_desk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return str(buf.value or "")
    except Exception:  # noqa: BLE001
        pass
    return ""


def get_active_input_desktop() -> dict[str, Any]:
    if os.name != "nt":
        return {"accessible": False, "error_code": 0, "name": ""}
    DESKTOP_READOBJECTS = 0x0001
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    try:
        h_desk = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
        if not h_desk:
            return {"accessible": False, "error_code": int(kernel32.GetLastError()), "name": ""}
        try:
            buf = ctypes.create_unicode_buffer(256)
            needed = wintypes.DWORD()
            name = ""
            if user32.GetUserObjectInformationW(h_desk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
                name = str(buf.value or "")
            return {"accessible": True, "error_code": 0, "name": name}
        finally:
            user32.CloseDesktop(h_desk)
    except Exception as exc:  # noqa: BLE001
        return {"accessible": False, "error_code": -1, "name": "", "error": str(exc)}


def inspect_current_process_session() -> dict[str, Any]:
    """Return sanctioned Win32 session & desktop ownership details for the current process."""
    pid = os.getpid()
    session_id = get_pid_session_id(pid)
    active_console_sid = get_active_console_session_id()
    thread_desktop = get_current_thread_desktop()
    input_probe = get_active_input_desktop()
    active_input_name = str(input_probe.get("name") or "")
    on_active_interactive_desktop = bool(
        os.name == "nt"
        and session_id is not None
        and active_console_sid >= 0
        and session_id == active_console_sid
        and thread_desktop
        and active_input_name
        and thread_desktop.strip().lower() == active_input_name.strip().lower()
    )
    return {
        "pid": pid,
        "session_id": session_id,
        "active_console_session_id": active_console_sid,
        "thread_desktop": thread_desktop,
        "active_input_desktop": active_input_name,
        "input_desktop_accessible": bool(input_probe.get("accessible")),
        "on_active_interactive_desktop": on_active_interactive_desktop,
    }


def _iter_windows_processes() -> list[tuple[int, str]]:
    """Enumerate running (pid, exe_name) pairs via native Win32 Toolhelp32 snapshot."""
    if os.name != "nt":
        return []
    TH32CS_SNAPPROCESS = 0x00000002

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    invalid = ctypes.c_void_p(-1).value
    if not snap or snap == invalid:
        return []
    out: list[tuple[int, str]] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                out.append((int(entry.th32ProcessID), str(entry.szExeFile or "")))
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    return out


def inspect_key_processes() -> dict[str, list[dict[str, Any]]]:
    """Inspect PIDs and Windows session IDs for key desktop & assistant processes (read-only)."""
    if os.name != "nt":
        return {}
    targets = {"python", "chrome", "msedge", "telegram", "whatsapp", "whatsapp.root", "explorer", "notepad"}
    canonical = {
        "python": "python",
        "chrome": "chrome",
        "msedge": "msedge",
        "telegram": "Telegram",
        "whatsapp": "WhatsApp",
        "whatsapp.root": "WhatsApp",
        "explorer": "explorer",
        "notepad": "Notepad",
    }
    grouped: dict[str, list[dict[str, Any]]] = {}
    try:
        for pid, exe_name in _iter_windows_processes():
            low = exe_name.strip().lower()
            stem = low[:-4] if low.endswith(".exe") else low
            if stem not in targets or pid <= 0:
                continue
            label = canonical.get(stem, exe_name)
            sid = get_pid_session_id(pid)
            grouped.setdefault(label, []).append(
                {
                    "pid": pid,
                    "session_id": sid,
                    "ps_session_id": sid,
                    "executable": exe_name,
                }
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Process session inspection failed: %s", exc)
    return {k: v[:10] for k, v in grouped.items()}


def running_pids_for_process_names(process_names: set[str]) -> list[int]:
    """Return PIDs of currently running processes whose executable/process name matches process_names."""
    if os.name != "nt" or not process_names:
        return []
    targets = {n.strip().lower() for n in process_names if n.strip()}
    stems = {t[:-4] if t.endswith(".exe") else t for t in targets}
    if not stems:
        return []
    pids: list[int] = []
    try:
        for pid, exe_name in _iter_windows_processes():
            low = exe_name.strip().lower()
            stem = low[:-4] if low.endswith(".exe") else low
            if low in targets or stem in stems:
                pids.append(pid)
    except Exception:  # noqa: BLE001
        return []
    return pids


def acquire_named_mutex(name: str) -> int | None:
    """Acquire a named Windows kernel mutex; returns handle or None if another instance already holds it."""
    if os.name != "nt":
        return 1
    ERROR_ALREADY_EXISTS = 183
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, str(name))
    if not handle:
        return None
    if ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        ctypes.windll.kernel32.CloseHandle(handle)
        return None
    return int(handle)


def release_mutex(handle: int | None) -> None:
    if handle and os.name == "nt":
        try:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(int(handle)))
        except Exception:  # noqa: BLE001
            pass


def bridge_state_path(data_dir: Path) -> Path:
    return Path(data_dir) / BRIDGE_STATE_FILENAME


def _is_pid_alive(pid: int) -> bool:
    """Return True if a Windows/POSIX process ID is currently alive."""
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, wintypes.DWORD(int(pid)))
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return int(code.value) == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


class DesktopBridgeClient:
    """Authenticated loopback client that talks to a user-session DesktopBridgeServer when active."""

    _LONG_ACTIONS = frozenset({
        "bluetooth_connect",
        "bluetooth_pair",
        "bluetooth_disconnect",
        "bluetooth_unpair",
        "bluetooth_status",
        "bluetooth_set_power",
        "open_application",
        "message_app_action",
        "capture_screenshot",
        "open_notepad_and_type",
    })

    def __init__(self, data_dir: Path, *, transport: httpx.BaseTransport | None = None) -> None:
        self._data_dir = Path(data_dir)
        self._transport = transport

    def _load_state(self) -> dict[str, Any] | None:
        p = bridge_state_path(self._data_dir)
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def status(self) -> dict[str, Any]:
        state = self._load_state()
        if state is None:
            return {
                "connected": False,
                "heartbeat_ok": False,
                "heartbeat_at": "",
                "latency_ms": None,
                "on_active_interactive_desktop": False,
                "bridge_pid": None,
                "bridge_session_id": None,
                "bridge_desktop": "",
                "active_input_desktop": "",
                "port": None,
                "error": "Interactive desktop bridge is not running.",
            }
        port = int(state.get("port") or 0)
        token = str(state.get("token") or "")
        state_pid = int(state.get("pid") or 0)
        if port <= 0 or not token:
            return {
                "connected": False,
                "heartbeat_ok": False,
                "heartbeat_at": "",
                "latency_ms": None,
                "on_active_interactive_desktop": False,
                "bridge_pid": state_pid or None,
                "bridge_session_id": state.get("session_id"),
                "bridge_desktop": str(state.get("thread_desktop") or ""),
                "active_input_desktop": str(state.get("active_input_desktop") or ""),
                "port": port or None,
                "error": "Desktop bridge state file is incomplete.",
            }
        if self._transport is None and state_pid > 0 and not _is_pid_alive(state_pid):
            # Probe briefly on localhost in case a unit test mocked a synthetic PID on a live ephemeral bridge.
            try:
                started = time.perf_counter()
                with httpx.Client(timeout=0.35) as client:
                    resp = client.get(
                        f"http://127.0.0.1:{port}/health",
                        headers={"X-MARDA-Bridge-Token": token},
                    )
                    resp.raise_for_status()
                payload = resp.json()
                latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
                return {
                    "connected": True,
                    "heartbeat_ok": bool(payload.get("heartbeat_ok", True)),
                    "heartbeat_at": str(payload.get("heartbeat_at") or ""),
                    "latency_ms": latency_ms,
                    "uptime_seconds": payload.get("uptime_seconds"),
                    "on_active_interactive_desktop": bool(payload.get("on_active_interactive_desktop")),
                    "bridge_pid": payload.get("pid"),
                    "bridge_session_id": payload.get("session_id"),
                    "bridge_desktop": str(payload.get("thread_desktop") or ""),
                    "active_input_desktop": str(payload.get("active_input_desktop") or ""),
                    "port": port,
                    "error": "",
                }
            except (httpx.HTTPError, ValueError):
                p = bridge_state_path(self._data_dir)
                try:
                    if p.is_file():
                        p.unlink()
                except OSError:
                    pass
                return {
                    "connected": False,
                    "heartbeat_ok": False,
                    "heartbeat_at": "",
                    "latency_ms": None,
                    "on_active_interactive_desktop": False,
                    "bridge_pid": None,
                    "bridge_session_id": None,
                    "bridge_desktop": "",
                    "active_input_desktop": "",
                    "port": None,
                    "error": f"Stale desktop bridge state for stopped PID {state_pid} cleared; start MARDA on your active desktop.",
                }
        started = time.perf_counter()
        try:
            with httpx.Client(transport=self._transport, timeout=1.2) as client:
                resp = client.get(
                    f"http://127.0.0.1:{port}/health",
                    headers={"X-MARDA-Bridge-Token": token},
                )
                resp.raise_for_status()
            payload = resp.json()
            latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
            return {
                "connected": True,
                "heartbeat_ok": bool(payload.get("heartbeat_ok", True)),
                "heartbeat_at": str(payload.get("heartbeat_at") or ""),
                "latency_ms": latency_ms,
                "uptime_seconds": payload.get("uptime_seconds"),
                "on_active_interactive_desktop": bool(payload.get("on_active_interactive_desktop")),
                "bridge_pid": payload.get("pid"),
                "bridge_session_id": payload.get("session_id"),
                "bridge_desktop": str(payload.get("thread_desktop") or ""),
                "active_input_desktop": str(payload.get("active_input_desktop") or ""),
                "port": port,
                "error": "",
            }
        except (httpx.HTTPError, ValueError) as exc:
            return {
                "connected": False,
                "heartbeat_ok": False,
                "heartbeat_at": "",
                "latency_ms": None,
                "on_active_interactive_desktop": False,
                "bridge_pid": state.get("pid"),
                "bridge_session_id": state.get("session_id"),
                "bridge_desktop": str(state.get("thread_desktop") or ""),
                "active_input_desktop": str(state.get("active_input_desktop") or ""),
                "port": port,
                "error": str(exc),
            }

    def call(self, action: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> Any:
        state = self._load_state()
        if state is None:
            raise RuntimeError("Interactive desktop bridge is not running.")
        port = int(state.get("port") or 0)
        token = str(state.get("token") or "")
        eff_timeout = float(timeout) if timeout is not None else (40.0 if action in self._LONG_ACTIONS else 20.0)
        request_id = str(uuid.uuid4())
        try:
            with httpx.Client(transport=self._transport, timeout=eff_timeout) as client:
                resp = client.post(
                    f"http://127.0.0.1:{port}/execute",
                    headers={
                        "X-MARDA-Bridge-Token": token,
                        "X-MARDA-Request-Id": request_id,
                    },
                    json={"action": action, "params": dict(params or {}), "request_id": request_id},
                )
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"Desktop bridge action '{action}' timed out after {eff_timeout:.0f}s.") from exc
        except httpx.TransportError as exc:
            raise RuntimeError(f"Desktop bridge connection interrupted during '{action}': {exc}") from exc

        if resp.status_code >= 400:
            detail = ""
            exc_type = ""
            try:
                parsed = resp.json()
                detail = str(parsed.get("error") or resp.text)
                exc_type = str(parsed.get("exception_type") or "")
            except Exception:  # noqa: BLE001
                detail = resp.text
            if exc_type == "LookupError" or resp.status_code == 404:
                raise LookupError(detail)
            if exc_type == "PermissionError" or resp.status_code == 403:
                raise PermissionError(detail)
            if exc_type == "ValueError" or resp.status_code == 422:
                raise ValueError(detail)
            if exc_type == "FileNotFoundError":
                raise FileNotFoundError(detail)
            if exc_type == "TimeoutError" or resp.status_code == 504:
                raise TimeoutError(detail or f"Desktop bridge action '{action}' timed out.")
            raise RuntimeError(detail or f"Desktop bridge returned HTTP {resp.status_code}")
        body = resp.json()
        return body.get("result")


class DesktopBridgeServer:
    """Loopback-only authenticated HTTP executor running inside the user's interactive Windows session."""

    def __init__(
        self,
        settings: Settings,
        *,
        port: int = DEFAULT_BRIDGE_PORT,
        token: str | None = None,
        desktop_executor: Any | None = None,
        enforce_mutex: bool = False,
    ) -> None:
        self._settings = settings
        self._token = token or secrets.token_urlsafe(32)
        self._enforce_mutex = enforce_mutex
        self._mutex_handle: int | None = None
        self._started_monotonic = time.monotonic()
        self._started_at = datetime.now(timezone.utc).isoformat()
        self._idempotency_lock = threading.Lock()
        self._recent_results: dict[str, tuple[float, int, dict[str, Any]]] = {}
        self._inflight: dict[str, threading.Event] = {}

        if desktop_executor is not None:
            self._desktop = desktop_executor
        else:
            from backend.database.connection import Database
            from backend.security.permissions import PermissionBroker
            from backend.services.personal.windows_desktop import WindowsDesktopService

            db = Database(settings)
            db.initialize()
            broker = PermissionBroker(db)
            self._desktop = WindowsDesktopService(
                settings,
                broker,
                use_bridge=False,
                enforce_interactive_session=False,
            )

        if self._enforce_mutex:
            self._mutex_handle = acquire_named_mutex(BRIDGE_MUTEX_NAME)
            if self._mutex_handle is None:
                raise RuntimeError("An active MARDA Desktop Bridge instance is already running.")

        outer = self

        class _BridgeHandler(BaseHTTPRequestHandler):
            server_version = "MARDADesktopBridge/1.0"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                logger.debug("desktop_bridge: " + format, *args)

            def _send_json(self, code: int, payload: dict[str, Any]) -> bool:
                if getattr(self, "_response_started", False):
                    return False
                self._response_started = True
                raw = json.dumps(payload, default=str).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    self.wfile.flush()
                    return True
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError) as exc:
                    logger.info(
                        "desktop_bridge: client disconnected before response completed (code=%s, err=%s)",
                        code,
                        exc,
                    )
                    return False

            def _is_authorized(self) -> bool:
                provided = str(self.headers.get("X-MARDA-Bridge-Token") or "")
                return bool(provided) and hmac.compare_digest(provided, outer._token)

            def do_GET(self) -> None:  # noqa: N802
                self._response_started = False
                if not self._is_authorized():
                    self._send_json(401, {"error": "Unauthorized desktop bridge request."})
                    return
                if self.path == "/health":
                    sess = inspect_current_process_session()
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "heartbeat_ok": True,
                            "heartbeat_at": datetime.now(timezone.utc).isoformat(),
                            "uptime_seconds": round(time.monotonic() - outer._started_monotonic, 2),
                            **sess,
                            "port": outer.port,
                        },
                    )
                    return
                if self.path == "/diagnostics":
                    sess = inspect_current_process_session()
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "heartbeat_ok": True,
                            "heartbeat_at": datetime.now(timezone.utc).isoformat(),
                            "uptime_seconds": round(time.monotonic() - outer._started_monotonic, 2),
                            **sess,
                            "port": outer.port,
                            "processes": inspect_key_processes(),
                        },
                    )
                    return
                self._send_json(404, {"error": "Not found."})

            def do_POST(self) -> None:  # noqa: N802
                self._response_started = False
                if not self._is_authorized():
                    self._send_json(401, {"error": "Unauthorized desktop bridge request."})
                    return
                if self.path != "/execute":
                    self._send_json(404, {"error": "Not found."})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length <= 0 or length > 262_144:
                    self._send_json(400, {"error": "Invalid request payload length."})
                    return
                try:
                    raw_body = self.rfile.read(length)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError) as exc:
                    logger.info("desktop_bridge: client disconnected while sending request body (%s)", exc)
                    return
                try:
                    req = json.loads(raw_body.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self._send_json(400, {"error": "Invalid JSON body."})
                    return
                action = str(req.get("action") or "").strip()
                params = req.get("params") or {}
                if action not in ALLOWED_BRIDGE_ACTIONS or not isinstance(params, dict):
                    self._send_json(403, {"error": f"Action '{action}' is not permitted on DesktopBridge."})
                    return

                request_id = str(
                    self.headers.get("X-MARDA-Request-Id") or req.get("request_id") or ""
                ).strip()[:80]

                cached = outer._get_cached_or_wait_inflight(request_id)
                if cached is not None:
                    self._send_json(cached[0], cached[1])
                    return

                inflight_ev = outer._mark_inflight(request_id)
                status_code = 200
                response_payload: dict[str, Any]
                try:
                    result = outer._dispatch(action, params)
                    response_payload = {"ok": True, "result": result}
                except LookupError as exc:
                    status_code = 404
                    response_payload = {"error": str(exc), "exception_type": "LookupError"}
                except PermissionError as exc:
                    status_code = 403
                    response_payload = {"error": str(exc), "exception_type": "PermissionError"}
                except FileNotFoundError as exc:
                    status_code = 404
                    response_payload = {"error": str(exc), "exception_type": "FileNotFoundError"}
                except ValueError as exc:
                    status_code = 422
                    response_payload = {"error": str(exc), "exception_type": "ValueError"}
                except TimeoutError as exc:
                    status_code = 504
                    response_payload = {"error": str(exc), "exception_type": "TimeoutError"}
                except Exception as exc:  # noqa: BLE001
                    status_code = 500
                    response_payload = {"error": str(exc), "exception_type": type(exc).__name__}
                finally:
                    outer._finish_inflight(request_id, inflight_ev, status_code, locals().get("response_payload"))

                self._send_json(status_code, response_payload)

        try:
            self._httpd = ThreadingHTTPServer(("127.0.0.1", int(port)), _BridgeHandler)
        except Exception:
            release_mutex(self._mutex_handle)
            self._mutex_handle = None
            raise
        self.port = int(self._httpd.server_address[1])
        self._thread: threading.Thread | None = None

    def _prune_recent_locked(self, now: float) -> None:
        expired = [k for k, (ts, _, _) in self._recent_results.items() if (now - ts) > 30.0]
        for k in expired:
            self._recent_results.pop(k, None)
        while len(self._recent_results) > 128:
            oldest_key = next(iter(self._recent_results))
            self._recent_results.pop(oldest_key, None)

    def _get_cached_or_wait_inflight(self, request_id: str) -> tuple[int, dict[str, Any]] | None:
        if not request_id:
            return None
        wait_ev: threading.Event | None = None
        now = time.monotonic()
        with self._idempotency_lock:
            self._prune_recent_locked(now)
            cached = self._recent_results.get(request_id)
            if cached is not None:
                return cached[1], cached[2]
            wait_ev = self._inflight.get(request_id)
        if wait_ev is not None:
            wait_ev.wait(timeout=35.0)
            with self._idempotency_lock:
                cached = self._recent_results.get(request_id)
                if cached is not None:
                    return cached[1], cached[2]
        return None

    def _mark_inflight(self, request_id: str) -> threading.Event | None:
        if not request_id:
            return None
        ev = threading.Event()
        with self._idempotency_lock:
            self._inflight[request_id] = ev
        return ev

    def _finish_inflight(
        self,
        request_id: str,
        ev: threading.Event | None,
        status_code: int,
        payload: dict[str, Any] | None,
    ) -> None:
        if not request_id:
            return
        with self._idempotency_lock:
            now = time.monotonic()
            self._prune_recent_locked(now)
            if payload is not None:
                self._recent_results[request_id] = (now, status_code, payload)
            self._inflight.pop(request_id, None)
        if ev is not None:
            ev.set()

    def _dispatch(self, action: str, p: dict[str, Any]) -> Any:
        d = self._desktop
        if action == "health":
            return inspect_current_process_session()
        if action == "diagnostics":
            return {**inspect_current_process_session(), "processes": inspect_key_processes()}
        if action == "list_windows":
            return d.list_running_applications()
        if action == "open_application":
            return d.open_application(
                str(p.get("app_name") or ""),
                url=p.get("url"),
                debug_port=p.get("debug_port"),
                wait_seconds=float(p.get("wait_seconds") or 5.0),
                new_window=bool(p.get("new_window", False)),
            )
        if action == "focus_window":
            return d.focus_window(str(p.get("query") or ""))
        if action == "minimize_window":
            return d.minimize_window(str(p.get("query") or ""))
        if action == "maximize_window":
            return d.maximize_window(str(p.get("query") or ""))
        if action == "restore_window":
            return d.restore_window(str(p.get("query") or ""))
        if action == "capture_screenshot":
            return d.capture_screenshot(window_target=p.get("window_target"))
        if action == "open_folder_or_file":
            return d.open_folder_or_file(str(p.get("path_str") or ""))
        if action == "open_notepad_and_type":
            return d.open_notepad_and_type(str(p.get("text") or ""), wait_seconds=float(p.get("wait_seconds") or 3.5))
        if action == "type_text":
            return d.type_text(str(p.get("text") or ""), target_window=p.get("target_window"))
        if action == "chrome_list_tabs":
            return d.chrome_list_tabs(debug_port=p.get("debug_port"))
        if action == "chrome_open_url":
            return d.chrome_open_url(str(p.get("url") or ""), debug_port=p.get("debug_port"), new_tab=bool(p.get("new_tab", True)))
        if action == "chrome_google_search":
            return d.chrome_google_search(str(p.get("query") or ""), debug_port=p.get("debug_port"))
        if action == "chrome_open_search_result":
            return d.chrome_open_search_result(
                p.get("index_or_title"),
                prefer_research=bool(p.get("prefer_research", True)),
                index=p.get("index"),
                debug_port=p.get("debug_port"),
            )
        if action == "chrome_switch_tab":
            return d.chrome_switch_tab(str(p.get("target") or ""), debug_port=p.get("debug_port"))
        if action == "chrome_close_tab":
            return d.chrome_close_tab(str(p.get("target") or ""), debug_port=p.get("debug_port"))
        if action == "chrome_navigate_history":
            return d.chrome_navigate_history(str(p.get("direction") or ""), debug_port=p.get("debug_port"))
        if action == "chrome_read_current_page":
            return d.chrome_read_current_page(desktop_service=None, debug_port=p.get("debug_port"))
        if action == "close_window_approved":
            return d._exec_close_application("local", {"target": str(p.get("target") or "")})
        if action == "open_bluetooth_settings":
            return d.open_bluetooth_settings(wait_seconds=float(p.get("wait_seconds") or 4.0))
        if action == "bluetooth_status":
            return d.bluetooth_status(
                include_devices=bool(p.get("include_devices", True)),
                scan=bool(p.get("scan", False)),
            )
        if action == "bluetooth_set_power":
            return d.bluetooth_set_power(bool(p.get("enabled", True)))
        if action == "bluetooth_pair":
            return d.bluetooth_pair(str(p.get("device") or ""), pin=p.get("pin"))
        if action == "bluetooth_connect":
            return d.bluetooth_connect(str(p.get("device") or ""))
        if action == "bluetooth_disconnect":
            return d.bluetooth_disconnect(str(p.get("device") or ""))
        if action == "bluetooth_unpair":
            return d.bluetooth_unpair(str(p.get("device") or ""))
        if action == "close_application":
            return d.close_application(
                str(p.get("target") or ""),
                force_if_stuck=bool(p.get("force_if_stuck", True)),
                wait_seconds=float(p.get("wait_seconds") or 1.8),
            )
        if action == "close_all_applications":
            return d.close_all_applications(
                force_if_stuck=bool(p.get("force_if_stuck", True)),
                wait_seconds=float(p.get("wait_seconds") or 2.0),
            )
        if action == "message_app_action":
            return d.message_app_action(
                str(p.get("platform") or ""),
                str(p.get("contact") or ""),
                message=str(p.get("message") or ""),
                subject=str(p.get("subject") or ""),
                send=bool(p.get("send", False)),
            )
        raise PermissionError(f"Unsupported action: {action}")

    def _write_state_file(self) -> None:
        settings_dir = Path(self._settings.data_dir)
        settings_dir.mkdir(parents=True, exist_ok=True)
        sess = inspect_current_process_session()
        state = {
            "port": self.port,
            "token": self._token,
            "pid": sess["pid"],
            "session_id": sess["session_id"],
            "active_console_session_id": sess["active_console_session_id"],
            "thread_desktop": sess["thread_desktop"],
            "active_input_desktop": sess["active_input_desktop"],
            "on_active_interactive_desktop": sess["on_active_interactive_desktop"],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        bridge_state_path(settings_dir).write_text(json.dumps(state, indent=2), encoding="utf-8")

    def _remove_state_file(self) -> None:
        p = bridge_state_path(self._settings.data_dir)
        try:
            if p.is_file():
                cur = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(cur, dict) and int(cur.get("pid") or 0) == os.getpid():
                    p.unlink()
        except Exception:  # noqa: BLE001
            pass

    def start_background(self) -> dict[str, Any]:
        self._write_state_file()
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True, name="marda-desktop-bridge")
        self._thread.start()
        return {"port": self.port, **inspect_current_process_session()}

    def serve_forever(self) -> None:
        self._write_state_file()
        atexit.register(self.stop)
        try:
            self._httpd.serve_forever()
        finally:
            self.stop()

    def stop(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        self._remove_state_file()
        release_mutex(self._mutex_handle)
        self._mutex_handle = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MARDA Interactive Windows Desktop Bridge")
    parser.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT, help="Loopback TCP port for bridge")
    args = parser.parse_args(argv)

    settings = Settings.from_environment()
    try:
        server = DesktopBridgeServer(settings, port=args.port, enforce_mutex=True)
    except RuntimeError as exc:
        print(f"MARDA Desktop Bridge: {exc}", flush=True)
        return 1

    sess = inspect_current_process_session()
    print(
        f"MARDA Desktop Bridge listening on http://127.0.0.1:{server.port} "
        f"(pid={sess['pid']}, session_id={sess['session_id']}, desktop={sess['thread_desktop'] or '?'}, "
        f"interactive={sess['on_active_interactive_desktop']})",
        flush=True,
    )

    def _sig_handler(_signum: int, _frame: Any) -> None:
        server.stop()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
