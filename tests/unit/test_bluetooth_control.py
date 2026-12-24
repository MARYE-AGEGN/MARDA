from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.application.chat import LOCAL_OWNER_ID
from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.providers.gemini import GeminiProvider
from backend.security.permissions import PermissionBroker
from backend.services.personal.desktop_bridge import DesktopBridgeServer
from backend.services.personal.windows_bluetooth import (
    WindowsBluetoothController,
    _extract_mac_from_aep_id,
    _normalize_mac,
)
from backend.services.personal.windows_desktop import (
    DESKTOP_CONTROLLER_DISCONNECTED_MSG,
    WindowsDesktopService,
)


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        project_root=Path(__file__).resolve().parents[2],
        data_dir=tmp_path / "app-data",
    )


def test_bluetooth_controller_radio_scan_pair_connect_disconnect_unpair(monkeypatch) -> None:
    monkeypatch.setattr("backend.services.personal.windows_bluetooth.os.name", "nt")

    state: dict[str, Any] = {
        "radio_code": 2,  # off initially
        "classic": [
            {
                "name": "AirBass Headphone",
                "address": "00:11:22:33:44:55",
                "address_int": int("952DFF56B8A5", 16),
                "connected": False,
                "remembered": True,
                "paired": True,
                "can_pair": False,
                "protocol": "classic",
                "id": "",
            }
        ],
        "winrt_all": [
            {
                "name": "AirBass Headphone",
                "id": "Bluetooth#Bluetoothaa:bb:cc:dd:ee:01-00:11:22:33:44:55",
                "protocol": "classic",
                "connected": False,
                "paired": True,
                "can_pair": False,
            },
            {
                "name": "GOBOULT Buds",
                "id": "BluetoothLE#BluetoothLEaa:bb:cc:dd:ee:01-11:5b:08:a4:61:dc",
                "protocol": "ble",
                "connected": False,
                "paired": False,
                "can_pair": True,
            },
        ],
    }

    monkeypatch.setattr("backend.services.personal.windows_bluetooth._win32_list_classic_devices", lambda: [dict(d) for d in state["classic"]])

    def fake_set_services(address_int: int, enable: bool) -> dict[str, Any]:
        for d in state["classic"]:
            if d["address_int"] == address_int:
                d["connected"] = bool(enable)
        for d in state["winrt_all"]:
            if _normalize_mac(_extract_mac_from_aep_id(d["id"])) == _normalize_mac(f"{address_int:012X}"):
                d["connected"] = bool(enable)
        return {"attempted": 5, "succeeded": 1}

    def fake_remove_classic(address_int: int) -> bool:
        state["classic"] = [d for d in state["classic"] if d["address_int"] != address_int]
        return True

    monkeypatch.setattr("backend.services.personal.windows_bluetooth._win32_set_classic_services", fake_set_services)
    monkeypatch.setattr("backend.services.personal.windows_bluetooth._win32_remove_classic_device", fake_remove_classic)

    def fake_ps(script: str, timeout: float = 20.0) -> Any:
        if "SetStateAsync" in script:
            state["radio_code"] = 1 if "::On" in script else 2
            return {"available": True, "access_status": "Allowed", "state_code": state["radio_code"], "radio_name": "Bluetooth"}
        if "GetRadiosAsync" in script:
            return {"available": True, "state": "on" if state["radio_code"] == 1 else "off", "state_code": state["radio_code"], "radio_name": "Bluetooth"}
        if "PairAsync" in script:
            for d in state["winrt_all"]:
                if "11:5b:08:a4:61:dc" in d["id"]:
                    d["paired"] = True
                    d["can_pair"] = False
            return {"status": "Paired", "paired": True}
        if "UnpairAsync" in script:
            state["winrt_all"] = [d for d in state["winrt_all"] if "11:5b:08:a4:61:dc" not in d["id"]]
            return {"status": "Unpaired"}
        if "GetDeviceSelectorFromPairingState" in script:
            return [dict(d) for d in state["winrt_all"] if d["paired"]]
        if "FindAllAsync" in script:
            return [dict(d) for d in state["winrt_all"]]
        return {}

    monkeypatch.setattr("backend.services.personal.windows_bluetooth._run_powershell_json", fake_ps)

    ctrl = WindowsBluetoothController()
    assert _extract_mac_from_aep_id("Bluetooth#Bluetoothaa:bb:cc:dd:ee:01-00:11:22:33:44:55") == "00:11:22:33:44:55"

    # Radio off -> turn on -> turn off
    assert ctrl.get_radio_status()["enabled"] is False
    on_res = ctrl.set_radio_state(True)
    assert on_res["ok"] is True and on_res["verified"] is True and on_res["state"] == "on"

    # Paired list excludes unpaired BLE until scan=True
    paired_only = ctrl.list_devices(scan=False)
    assert [d["name"] for d in paired_only] == ["AirBass Headphone"]
    scanned = ctrl.list_devices(scan=True)
    assert [d["name"] for d in scanned] == ["AirBass Headphone", "GOBOULT Buds"]

    # Connect & disconnect existing classic device (AirBass Headphone)
    conn_res = ctrl.connect_device("AirBass Headphone")
    assert conn_res["ok"] is True and conn_res["verified"] is True
    assert conn_res["device"]["connected"] is True

    disc_res = ctrl.disconnect_device("AirBass")
    assert disc_res["ok"] is True and disc_res["verified"] is True
    assert disc_res["device"]["connected"] is False

    # Pair new nearby BLE device then unpair/discontinue it
    pair_res = ctrl.pair_device("GOBOULT Buds")
    assert pair_res["ok"] is True and pair_res["verified"] is True
    assert pair_res["pairing_status"] == "Paired"

    unpair_res = ctrl.unpair_device("GOBOULT Buds")
    assert unpair_res["ok"] is True and unpair_res["verified"] is True

    # Truthful failure when radio toggle does not actually change state
    monkeypatch.setattr(
        "backend.services.personal.windows_bluetooth._run_powershell_json",
        lambda script, timeout=20.0: {"available": True, "access_status": "DeniedByUser", "state_code": 2, "radio_name": "Bluetooth"},
    )
    bad_on = ctrl.set_radio_state(True)
    assert bad_on["ok"] is False and bad_on["verified"] is False

    off_res = ctrl.set_radio_state(False)
    assert off_res["ok"] is True and off_res["verified"] is True


def test_bluetooth_settings_launch_routes_gemini_and_bridge(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    headers = {"Origin": "http://127.0.0.1:8000"}
    app = create_app(
        settings,
        bootstrap_token="bt-control-bootstrap-token-00001",
        database=Database(settings),
        provider=GeminiProvider("k", sync_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))),
    )

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/api/v1/session", json={"bootstrap_token": "bt-control-bootstrap-token-00001"}, headers=headers).status_code == 200
        wd: WindowsDesktopService = app.state.windows_desktop
        ga = app.state.gemini_agent

        state: dict[str, Any] = {
            "windows": [],
            "spawns": [],
            "enabled": True,
            "paired": True,
            "connected": False,
        }
        monkeypatch.setattr(wd, "list_running_applications", lambda: list(state["windows"]))
        monkeypatch.setattr(wd, "_try_focus_hwnd", lambda hwnd: True)

        def fake_popen(args: list[str], **_kw: Any):
            state["spawns"].append(args)
            if "ms-settings:bluetooth" in " ".join(args):
                state["windows"].append(
                    {
                        "hwnd": 6101,
                        "pid": 7101,
                        "process": "ApplicationFrameHost.exe",
                        "executable": r"C:\Windows\System32\ApplicationFrameHost.exe",
                        "window_class": "ApplicationFrameWindow",
                        "title": "Settings — Bluetooth & devices",
                        "is_marda": False,
                        "minimized": False,
                        "maximized": False,
                        "foreground": True,
                        "rect": [0, 0, 1000, 700],
                    }
                )
            return types.SimpleNamespace(pid=7101)

        monkeypatch.setattr("backend.services.personal.windows_desktop.subprocess.Popen", fake_popen)

        def _cur_devs() -> list[dict[str, Any]]:
            if not state["paired"]:
                return []
            return [
                {
                    "name": "X15",
                    "address": "11:22:33:44:55:66",
                    "address_int": int("80F6D9EB272A", 16),
                    "connected": state["connected"],
                    "paired": True,
                    "can_pair": False,
                    "protocol": "classic",
                    "id": "Bluetooth#Bluetoothaa:bb:cc:dd:ee:01-11:22:33:44:55:66",
                }
            ]

        monkeypatch.setattr(
            wd._bluetooth,  # noqa: SLF001
            "status",
            lambda include_devices=True, scan=False: {
                "ok": True,
                "radio": {"available": True, "enabled": state["enabled"], "state": "on" if state["enabled"] else "off", "radio_name": "Bluetooth", "error": ""},
                "devices": _cur_devs(),
                "paired_count": 1 if state["paired"] else 0,
                "connected_count": 1 if state["connected"] else 0,
                "scanned": bool(scan),
            },
        )
        monkeypatch.setattr(
            wd._bluetooth,  # noqa: SLF001
            "set_radio_state",
            lambda en: (
                state.update({"enabled": bool(en)})
                or {"ok": True, "verified": True, "state": "on" if en else "off", "enabled": bool(en), "access_status": "Allowed", "verification_method": "winrt_radio_state_readback", "error": ""}
            ),
        )
        monkeypatch.setattr(
            wd._bluetooth,  # noqa: SLF001
            "connect_device",
            lambda dev: (
                state.update({"connected": True})
                or {"ok": True, "verified": True, "device": _cur_devs()[0], "verification_method": "win32_bt_connection_readback", "error": ""}
            ),
        )
        monkeypatch.setattr(
            wd._bluetooth,  # noqa: SLF001
            "disconnect_device",
            lambda dev: (
                state.update({"connected": False})
                or {"ok": True, "verified": True, "device": _cur_devs()[0], "verification_method": "win32_bt_connection_readback", "error": ""}
            ),
        )
        monkeypatch.setattr(
            wd._bluetooth,  # noqa: SLF001
            "unpair_device",
            lambda dev: (
                state.update({"paired": False, "connected": False})
                or {"ok": True, "verified": True, "device": {"name": dev}, "unpair_status": "Unpaired", "verification_method": "winrt_unpair_readback", "error": ""}
            ),
        )

        # Open via open_application("bluetooth") and API routes
        open_res = wd.open_application("bluetooth")
        assert open_res["verified"] is True
        assert open_res["uri"] == "ms-settings:bluetooth"

        r_get = client.get("/api/v1/personal/desktop/bluetooth", headers=headers)
        assert r_get.status_code == 200
        assert r_get.json()["radio"]["state"] == "on"

        r_conn = client.post("/api/v1/personal/desktop/bluetooth/action", headers=headers, json={"action": "connect", "device": "X15"})
        assert r_conn.status_code == 200 and r_conn.json()["verified"] is True

        # Gemini control_bluetooth tool covers discontinue (unpair when device given, turn_off when no device)
        env_disc = ga._execute_tool(LOCAL_OWNER_ID, "control_bluetooth", {"action": "disconnect", "device": "X15"})  # noqa: SLF001
        assert env_disc["status"] == "SUCCESS_VERIFIED"

        env_unpair = ga._execute_tool(LOCAL_OWNER_ID, "control_bluetooth", {"action": "discontinue", "device": "X15"})  # noqa: SLF001
        assert env_unpair["status"] == "SUCCESS_VERIFIED" and state["paired"] is False

        env_off = ga._execute_tool(LOCAL_OWNER_ID, "control_bluetooth", {"action": "discontinue"})  # noqa: SLF001
        assert env_off["status"] == "SUCCESS_VERIFIED" and state["enabled"] is False


def test_bluetooth_routes_via_bridge_when_backend_isolated(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings)
    db.initialize()
    broker = PermissionBroker(db)

    monkeypatch.setattr(
        "backend.services.personal.windows_desktop.inspect_current_process_session",
        lambda: {
            "pid": 1111,
            "session_id": 1,
            "active_console_session_id": 1,
            "thread_desktop": "exebox-BT",
            "active_input_desktop": "Default",
            "input_desktop_accessible": True,
            "on_active_interactive_desktop": False,
        },
    )
    monkeypatch.setattr(
        "backend.services.personal.desktop_bridge.inspect_current_process_session",
        lambda: {
            "pid": 2222,
            "session_id": 1,
            "active_console_session_id": 1,
            "thread_desktop": "Default",
            "active_input_desktop": "Default",
            "input_desktop_accessible": True,
            "on_active_interactive_desktop": True,
        },
    )

    class _InteractiveBtStub:
        def bluetooth_status(self, *, include_devices: bool = True, scan: bool = False) -> dict[str, Any]:
            return {"ok": True, "radio": {"available": True, "enabled": True, "state": "on"}, "devices": [], "paired_count": 0, "connected_count": 0, "scanned": scan}

        def bluetooth_set_power(self, enabled: bool) -> dict[str, Any]:
            return {"ok": True, "verified": True, "state": "on" if enabled else "off", "enabled": enabled}

    bridge = DesktopBridgeServer(
        settings,
        port=0,
        token="bt-bridge-token-001",
        desktop_executor=_InteractiveBtStub(),
        enforce_mutex=False,
    )
    bridge.start_background()
    try:
        wd = WindowsDesktopService(settings, broker, enforce_interactive_session=True, use_bridge=True)
        res = wd.bluetooth_set_power(True)
        assert res["verified"] is True and res["state"] == "on"
    finally:
        bridge.stop()

    # After bridge stops, isolated backend honestly raises DesktopSessionUnavailableError
    wd_iso = WindowsDesktopService(settings, broker, enforce_interactive_session=True, use_bridge=True)
    with pytest.raises(Exception, match="not connected to your active desktop session"):
        wd_iso.bluetooth_status()
