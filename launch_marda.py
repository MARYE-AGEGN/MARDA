"""MARDA single-icon Windows desktop launcher with optional system tray & global hotkey."""

from __future__ import annotations

import argparse
import atexit
import ctypes
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from backend.core.config import Settings
from backend.core.subprocess_utils import hidden_subprocess_kwargs
from backend.services.personal.desktop_bridge import (
    DesktopBridgeClient,
    acquire_named_mutex,
    inspect_current_process_session,
    release_mutex,
)

ROOT = Path(__file__).resolve().parent
DEFAULT_URL = "http://127.0.0.1:8000/"
HEALTH_URL = "http://127.0.0.1:8000/api/v1/health"
ICON_PATH = ROOT / "frontend" / "assets" / "marda.ico"
_HOTKEY_ID = 0x4D41
_WM_TRAY = 0x8000 + 20


def ensure_icon(path: Path = ICON_PATH) -> Path:
    """Create a minimal 32x32 32-bit ICO icon if none exists (zero external dependencies)."""
    if path.is_file():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    w = h = 32
    pixels = bytearray()
    for y in range(h):
        for x in range(w):
            row = h - 1 - y
            dx, dy = abs(x - 15.5), abs(row - 15.5)
            inside = (dx * dx + dy * dy) <= 15.0 * 15.0
            letter = (
                (7 <= x <= 10 and 8 <= row <= 23)
                or (21 <= x <= 24 and 8 <= row <= 23)
                or (10 <= x <= 15 and row == x + 1)
                or (16 <= x <= 21 and row == 32 - x)
            )
            if letter and inside:
                pixels.extend((255, 255, 255, 255))
            elif inside:
                pixels.extend((241, 102, 99, 255))
            else:
                pixels.extend((0, 0, 0, 0))
    and_mask = b"\x00" * ((w // 8) * h)
    bmi_header = struct.pack("<IIIHHIIIIII", 40, w, h * 2, 1, 32, 0, len(pixels) + len(and_mask), 0, 0, 0, 0)
    bmp_data = bmi_header + bytes(pixels) + and_mask
    ico_header = struct.pack("<HHH", 0, 1, 1)
    dir_entry = struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(bmp_data), 6 + 16)
    path.write_bytes(ico_header + dir_entry + bmp_data)
    return path


def is_server_running(url: str = HEALTH_URL) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1.5) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def open_desktop_window(url: str = DEFAULT_URL) -> None:
    """Open MARDA in Chrome/Edge --app mode for a dedicated desktop window, falling back to browser."""
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    for exe in candidates:
        if exe.is_file():
            subprocess.Popen([str(exe), f"--app={url}"], cwd=str(ROOT))
            return
    for name in ("chrome", "msedge"):
        found = shutil.which(name)
        if found:
            subprocess.Popen([found, f"--app={url}"], cwd=str(ROOT))
            return
    webbrowser.open(url)


def _pythonw_exe() -> str:
    exe = Path(sys.executable)
    pw = exe.with_name("pythonw.exe")
    return str(pw) if pw.is_file() else str(exe)


def get_startup_status() -> dict[str, object]:
    """Read HKCU Run entry for MARDA launch-at-login."""
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, "MARDA")
            return {"enabled": bool(str(val).strip()), "command": str(val)}
    except (FileNotFoundError, OSError, ImportError):
        return {"enabled": False, "command": ""}


def register_startup_shortcut(*, enable: bool) -> str:
    """Add or remove an explicit HKCU Run entry for silent launch-at-login."""
    import winreg

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
        if enable:
            cmd = f'"{_pythonw_exe()}" "{ROOT / "launch_marda.py"}" --tray --background'
            winreg.SetValueEx(key, "MARDA", 0, winreg.REG_SZ, cmd)
            return f"Registered silent launch-at-login command: {cmd}"
        try:
            winreg.DeleteValue(key, "MARDA")
            return "Removed MARDA launch-at-login entry."
        except FileNotFoundError:
            return "MARDA launch-at-login entry was not registered."


def _terminate_process(proc: subprocess.Popen[str] | None) -> None:
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _ensure_desktop_bridge(data_dir: Path, *, silent: bool = False) -> subprocess.Popen[str] | None:
    """Start the local user-session Desktop Execution Bridge unless already healthy."""
    client = DesktopBridgeClient(data_dir)
    current = client.status()
    if current.get("connected") and current.get("on_active_interactive_desktop"):
        print(
            f"Desktop controller connected on {current.get('bridge_desktop') or 'Default'} "
            f"(Session {current.get('bridge_session_id')}, PID {current.get('bridge_pid')})."
        )
        return None
    print("Starting MARDA user-session Desktop Execution Bridge...")
    spawn_kwargs = hidden_subprocess_kwargs() if silent else {}
    bridge_proc = subprocess.Popen(
        [sys.executable, "-m", "backend.services.personal.desktop_bridge"],
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        **spawn_kwargs,
    )
    assert bridge_proc.stdout is not None

    def _drain_bridge() -> None:
        assert bridge_proc.stdout is not None
        for line in bridge_proc.stdout:
            print(line, end="", flush=True)

    threading.Thread(target=_drain_bridge, daemon=True).start()
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline and bridge_proc.poll() is None:
        st = client.status()
        if st.get("connected"):
            print(
                f"Desktop bridge ready on {st.get('bridge_desktop') or 'unknown'} "
                f"(Session {st.get('bridge_session_id')}, PID {st.get('bridge_pid')}, "
                f"Port {st.get('port')}, Heartbeat OK).",
            )
            break
        time.sleep(0.2)
    return bridge_proc


def _run_tray_loop(
    server_proc: subprocess.Popen[str] | None,
    bridge_proc: subprocess.Popen[str] | None = None,
) -> int:
    """Host a lightweight Win32 system tray icon with Open / Minimize / Quit + Ctrl+Alt+M hotkey."""
    import win32con
    import win32gui

    icon_file = str(ensure_icon())

    def _shutdown_and_quit(hwnd: int) -> None:
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (hwnd, 0))
        except Exception:
            pass
        try:
            ctypes.windll.user32.UnregisterHotKey(hwnd, _HOTKEY_ID)
        except Exception:
            pass
        _terminate_process(server_proc)
        _terminate_process(bridge_proc)
        win32gui.DestroyWindow(hwnd)
        win32gui.PostQuitMessage(0)

    def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == win32con.WM_HOTKEY and wparam == _HOTKEY_ID:
            open_desktop_window()
            return 0
        if msg == _WM_TRAY:
            if lparam == win32con.WM_LBUTTONDBLCLK:
                open_desktop_window()
            elif lparam == win32con.WM_RBUTTONUP:
                menu = win32gui.CreatePopupMenu()
                win32gui.AppendMenu(menu, win32con.MF_STRING, 1001, "Open MARDA (Ctrl+Alt+M)")
                win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
                win32gui.AppendMenu(menu, win32con.MF_STRING, 1002, "Quit MARDA")
                pt_x, pt_y = win32gui.GetCursorPos()
                win32gui.SetForegroundWindow(hwnd)
                cmd = win32gui.TrackPopupMenu(
                    menu,
                    win32con.TPM_LEFTALIGN | win32con.TPM_RETURNCMD,
                    pt_x,
                    pt_y,
                    0,
                    hwnd,
                    None,
                )
                win32gui.DestroyMenu(menu)
                if cmd == 1001:
                    open_desktop_window()
                elif cmd == 1002:
                    _shutdown_and_quit(hwnd)
            return 0
        if msg == win32con.WM_DESTROY:
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    wc = win32gui.WNDCLASS()
    wc.hInstance = win32gui.GetModuleHandle(None)
    wc.lpszClassName = "MARDATrayWindow"
    wc.lpfnWndProc = _wndproc
    cls_atom = win32gui.RegisterClass(wc)
    hwnd = win32gui.CreateWindow(cls_atom, "MARDA Tray", 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)

    hicon = win32gui.LoadImage(
        0,
        icon_file,
        win32con.IMAGE_ICON,
        0,
        0,
        win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE,
    )
    nid = (hwnd, 0, win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP, _WM_TRAY, hicon, "MARDA Personal Assistant (Ctrl+Alt+M)")
    win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
    # Register Ctrl+Alt+M (MOD_ALT=1 | MOD_CONTROL=2)
    ctypes.windll.user32.RegisterHotKey(hwnd, _HOTKEY_ID, 0x0001 | 0x0002, ord("M"))
    win32gui.PumpMessages()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MARDA Desktop Launcher")
    parser.add_argument("--tray", action="store_true", help="Host MARDA in the Windows system tray with Ctrl+Alt+M hotkey.")
    parser.add_argument("--background", action="store_true", help="Start silently in background without auto-opening a window.")
    parser.add_argument("--bridge-only", action="store_true", help="Run only the user-session Desktop Execution Bridge in foreground.")
    parser.add_argument("--register-startup", action="store_true", help="Enable optional launch-at-login for MARDA tray.")
    parser.add_argument("--unregister-startup", action="store_true", help="Remove MARDA launch-at-login entry.")
    args = parser.parse_args(argv)

    # Under pythonw.exe stdout/stderr may be None; route logs cleanly to %LOCALAPPDATA%\MARDA\logs\launcher.log
    if sys.stdout is None or sys.stderr is None:
        log_dir = Settings.from_environment().log_dir
        log_dir.mkdir(parents=True, exist_ok=True)
        log_fh = open(log_dir / "launcher.log", "a", encoding="utf-8", buffering=1)  # noqa: SIM115
        if sys.stdout is None:
            sys.stdout = log_fh
        if sys.stderr is None:
            sys.stderr = log_fh

    if args.register_startup:
        print(register_startup_shortcut(enable=True))
        return 0
    if args.unregister_startup:
        print(register_startup_shortcut(enable=False))
        return 0
    if args.bridge_only:
        from backend.services.personal.desktop_bridge import main as bridge_main

        return bridge_main([])

    mutex_handle = acquire_named_mutex("Local\\MARDA_Launcher_Mutex")
    if mutex_handle is None:
        if is_server_running():
            print("MARDA is already running on http://127.0.0.1:8000/")
            open_desktop_window()
        else:
            print("Another MARDA launcher instance is already active.")
        return 0

    ensure_icon()
    launcher_sess = inspect_current_process_session()
    print(
        f"MARDA launcher process PID {launcher_sess['pid']} running in Session {launcher_sess['session_id']} "
        f"(Active Console: {launcher_sess['active_console_session_id']}, "
        f"Desktop: '{launcher_sess['thread_desktop'] or '?'}', Input Desktop: '{launcher_sess['active_input_desktop'] or '?'}')."
    )
    if not launcher_sess.get("on_active_interactive_desktop"):
        print(
            "WARNING: Launcher is NOT on your active interactive Default desktop. "
            "Desktop window control will stay disconnected unless started from your logged-in Windows desktop.",
            flush=True,
        )
    settings = Settings.from_environment()
    bridge_proc: subprocess.Popen[str] | None = None
    server_proc: subprocess.Popen[str] | None = None

    def _cleanup_all() -> None:
        _terminate_process(server_proc)
        _terminate_process(bridge_proc)
        release_mutex(mutex_handle)

    atexit.register(_cleanup_all)
    try:
        silent_mode = bool(args.tray or args.background)
        bridge_proc = _ensure_desktop_bridge(settings.data_dir, silent=silent_mode)
        if is_server_running():
            print("MARDA is already running on http://127.0.0.1:8000/")
            if not args.tray:
                if not args.background:
                    open_desktop_window()
                if bridge_proc is not None:
                    return bridge_proc.wait()
                return 0
            if not args.background:
                open_desktop_window()
            return _run_tray_loop(None, bridge_proc)

        print("Starting MARDA local server...")
        spawn_kwargs = hidden_subprocess_kwargs() if silent_mode else {}
        server_proc = subprocess.Popen(
            [sys.executable, str(ROOT / "run.py")],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            **spawn_kwargs,
        )
        opened = False
        deadline = time.monotonic() + 25.0
        assert server_proc.stdout is not None

        def _drain() -> None:
            assert server_proc is not None and server_proc.stdout is not None
            for line in server_proc.stdout:
                print(line, end="", flush=True)

        if args.tray:
            threading.Thread(target=_drain, daemon=True).start()
            while time.monotonic() < deadline and not is_server_running():
                time.sleep(0.25)
            if not args.background:
                open_desktop_window()
            return _run_tray_loop(server_proc, bridge_proc)

        for line in server_proc.stdout:
            print(line, end="", flush=True)
            if not opened and ("Uvicorn running" in line or is_server_running()):
                open_desktop_window()
                opened = True
            elif not opened and time.monotonic() > deadline:
                break
        return server_proc.wait()
    except KeyboardInterrupt:
        return 0
    finally:
        _terminate_process(server_proc)
        _terminate_process(bridge_proc)
        release_mutex(mutex_handle)


if __name__ == "__main__":
    raise SystemExit(main())
