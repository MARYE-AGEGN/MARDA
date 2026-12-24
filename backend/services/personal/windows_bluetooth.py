"""Real Windows Bluetooth radio, discovery, pairing, connect/disconnect, and unpair controller."""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import time
import uuid
from ctypes import wintypes
from typing import Any

from backend.core.subprocess_utils import hidden_subprocess_kwargs

_SERVICE_GUID_STRINGS = (
    "0000110b-0000-1000-8000-00805f9b34fb",  # Audio Sink (A2DP)
    "0000111e-0000-1000-8000-00805f9b34fb",  # Handsfree
    "00001108-0000-1000-8000-00805f9b34fb",  # Headset
    "00001124-0000-1000-8000-00805f9b34fb",  # Human Interface Device
    "0000110a-0000-1000-8000-00805f9b34fb",  # Audio Source
)

_RADIO_STATE_NAMES = {
    0: "unknown",
    1: "on",
    2: "off",
    3: "disabled",
}

_WINRT_PREAMBLE = """
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Devices.Radios.Radio,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Radios.RadioAccessStatus,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Radios.RadioState,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Enumeration.DeviceInformation,Windows.Devices.Enumeration,ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Enumeration.DeviceInformationKind,Windows.Devices.Enumeration,ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Enumeration.DevicePairingKinds,Windows.Devices.Enumeration,ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Bluetooth.BluetoothDevice,Windows.Devices.Bluetooth,ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Bluetooth.BluetoothLEDevice,Windows.Devices.Bluetooth,ContentType=WindowsRuntime] | Out-Null
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}
"""


def _format_bt_address(raw_int: int) -> str:
    """Format a 48-bit Bluetooth hardware address integer as XX:XX:XX:XX:XX:XX."""
    return ":".join(f"{(int(raw_int) >> (8 * i)) & 0xFF:02X}" for i in reversed(range(6)))


def _normalize_mac(text: str) -> str:
    """Normalize a Bluetooth MAC string to uppercase 12 hex chars for matching."""
    cleaned = re.sub(r"[^0-9A-Fa-f]", "", str(text or ""))
    return cleaned.upper() if len(cleaned) == 12 else ""


def _extract_mac_from_aep_id(aep_id: str) -> str:
    """Extract formatted Bluetooth MAC address from a Windows AEP instance ID."""
    m = re.search(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})$", str(aep_id or "").strip())
    return m.group(1).upper() if m else ""


def _parse_ps_json(raw: str) -> Any:
    text = (raw or "").strip()
    if not text:
        return None
    return json.loads(text)


def _run_powershell_json(script: str, timeout: float = 20.0) -> Any:
    """Run a PowerShell 5.1 snippet and parse its JSON stdout cleanly."""
    if os.name != "nt":
        raise RuntimeError("Windows Bluetooth control requires Windows.")
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        **hidden_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(err or f"PowerShell exited with code {proc.returncode}")
    return _parse_ps_json(proc.stdout)


class _SYSTEMTIME(ctypes.Structure):
    _fields_ = [
        ("wYear", wintypes.WORD),
        ("wMonth", wintypes.WORD),
        ("wDayOfWeek", wintypes.WORD),
        ("wDay", wintypes.WORD),
        ("wHour", wintypes.WORD),
        ("wMinute", wintypes.WORD),
        ("wSecond", wintypes.WORD),
        ("wMilliseconds", wintypes.WORD),
    ]


class _BLUETOOTH_FIND_RADIO_PARAMS(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD)]


class _BLUETOOTH_DEVICE_SEARCH_PARAMS(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("fReturnAuthenticated", wintypes.BOOL),
        ("fReturnRemembered", wintypes.BOOL),
        ("fReturnUnknown", wintypes.BOOL),
        ("fReturnConnected", wintypes.BOOL),
        ("fIssueInquiry", wintypes.BOOL),
        ("cTimeoutMultiplier", ctypes.c_ubyte),
        ("hRadio", wintypes.HANDLE),
    ]


class _BLUETOOTH_DEVICE_INFO(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("Address", ctypes.c_uint64),
        ("ulClassofDevice", wintypes.ULONG),
        ("fConnected", wintypes.BOOL),
        ("fRemembered", wintypes.BOOL),
        ("fAuthenticated", wintypes.BOOL),
        ("stLastSeen", _SYSTEMTIME),
        ("stLastUsed", _SYSTEMTIME),
        ("szName", wintypes.WCHAR * 248),
    ]


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid_from_str(value: str) -> _GUID:
    raw = uuid.UUID(value).bytes_le
    return _GUID.from_buffer_copy(raw)


def _win32_list_classic_devices() -> list[dict[str, Any]]:
    """Enumerate remembered/paired Classic Bluetooth devices via BluetoothAPIs.dll."""
    if os.name != "nt":
        return []
    try:
        bth = ctypes.WinDLL("BluetoothAPIs.dll")
    except OSError:
        return []

    params = _BLUETOOTH_DEVICE_SEARCH_PARAMS()
    params.dwSize = ctypes.sizeof(params)
    params.fReturnAuthenticated = True
    params.fReturnRemembered = True
    params.fReturnConnected = True
    params.fReturnUnknown = False
    params.fIssueInquiry = False
    params.cTimeoutMultiplier = 1
    params.hRadio = None

    info = _BLUETOOTH_DEVICE_INFO()
    info.dwSize = ctypes.sizeof(info)

    bth.BluetoothFindFirstDevice.argtypes = [
        ctypes.POINTER(_BLUETOOTH_DEVICE_SEARCH_PARAMS),
        ctypes.POINTER(_BLUETOOTH_DEVICE_INFO),
    ]
    bth.BluetoothFindFirstDevice.restype = wintypes.HANDLE
    bth.BluetoothFindNextDevice.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BLUETOOTH_DEVICE_INFO),
    ]
    bth.BluetoothFindNextDevice.restype = wintypes.BOOL
    bth.BluetoothFindDeviceClose.argtypes = [wintypes.HANDLE]
    bth.BluetoothFindDeviceClose.restype = wintypes.BOOL

    handle = bth.BluetoothFindFirstDevice(ctypes.byref(params), ctypes.byref(info))
    if not handle:
        return []
    devices: list[dict[str, Any]] = []
    try:
        while True:
            addr_int = int(info.Address)
            devices.append(
                {
                    "name": str(info.szName or "").strip(),
                    "address": _format_bt_address(addr_int),
                    "address_int": addr_int,
                    "connected": bool(info.fConnected),
                    "remembered": bool(info.fRemembered),
                    "paired": bool(info.fAuthenticated or info.fRemembered),
                    "can_pair": False,
                    "protocol": "classic",
                    "id": "",
                }
            )
            if not bth.BluetoothFindNextDevice(handle, ctypes.byref(info)):
                break
    finally:
        bth.BluetoothFindDeviceClose(handle)
    return devices


def _win32_get_classic_device_info(address_int: int) -> dict[str, Any] | None:
    """Fast Win32 lookup (< 5ms, no PowerShell spawn) for Classic BT state."""
    if os.name != "nt" or not address_int:
        return None
    target_addr = int(address_int)
    for d in _win32_list_classic_devices():
        if int(d.get("address_int") or 0) == target_addr:
            return d
    try:
        bth = ctypes.WinDLL("BluetoothAPIs.dll")
    except OSError:
        return None

    info = _BLUETOOTH_DEVICE_INFO()
    info.dwSize = ctypes.sizeof(info)
    info.Address = ctypes.c_uint64(target_addr)
    bth.BluetoothGetDeviceInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_BLUETOOTH_DEVICE_INFO)]
    bth.BluetoothGetDeviceInfo.restype = wintypes.DWORD
    rc = bth.BluetoothGetDeviceInfo(None, ctypes.byref(info))
    if rc != 0:
        return None
    return {
        "name": str(info.szName or "").strip(),
        "address": _format_bt_address(int(info.Address)),
        "address_int": int(info.Address),
        "connected": bool(info.fConnected),
        "remembered": bool(info.fRemembered),
        "paired": bool(info.fAuthenticated or info.fRemembered),
        "protocol": "classic",
    }


def _win32_set_classic_services(address_int: int, enable: bool) -> dict[str, Any]:
    """Enable or disable standard Classic Bluetooth services for connect/disconnect."""
    if os.name != "nt" or not address_int:
        return {"attempted": 0, "succeeded": 0}
    try:
        bth = ctypes.WinDLL("BluetoothAPIs.dll")
        kernel32 = ctypes.windll.kernel32
    except OSError as exc:
        return {"attempted": 0, "succeeded": 0, "error": str(exc)}

    find_params = _BLUETOOTH_FIND_RADIO_PARAMS(dwSize=ctypes.sizeof(_BLUETOOTH_FIND_RADIO_PARAMS))
    h_radio = wintypes.HANDLE()

    bth.BluetoothFindFirstRadio.argtypes = [
        ctypes.POINTER(_BLUETOOTH_FIND_RADIO_PARAMS),
        ctypes.POINTER(wintypes.HANDLE),
    ]
    bth.BluetoothFindFirstRadio.restype = wintypes.HANDLE
    bth.BluetoothFindRadioClose.argtypes = [wintypes.HANDLE]
    bth.BluetoothFindRadioClose.restype = wintypes.BOOL
    bth.BluetoothSetServiceState.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BLUETOOTH_DEVICE_INFO),
        ctypes.POINTER(_GUID),
        wintypes.DWORD,
    ]
    bth.BluetoothSetServiceState.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    h_find = bth.BluetoothFindFirstRadio(ctypes.byref(find_params), ctypes.byref(h_radio))
    if not h_find:
        return {"attempted": 0, "succeeded": 0, "error": "No local Bluetooth radio handle available."}

    info = _BLUETOOTH_DEVICE_INFO()
    info.dwSize = ctypes.sizeof(info)
    info.Address = ctypes.c_uint64(int(address_int))
    flag = 0x00000001 if enable else 0x00000000
    attempted = 0
    succeeded = 0
    try:
        for guid_str in _SERVICE_GUID_STRINGS:
            guid = _guid_from_str(guid_str)
            attempted += 1
            rc = bth.BluetoothSetServiceState(h_radio, ctypes.byref(info), ctypes.byref(guid), flag)
            if rc == 0:
                succeeded += 1
            if enable:
                cur = _win32_get_classic_device_info(address_int)
                if cur is not None and cur.get("connected"):
                    break
    finally:
        if h_radio:
            kernel32.CloseHandle(h_radio)
        bth.BluetoothFindRadioClose(h_find)
    return {"attempted": attempted, "succeeded": succeeded}


def _win32_remove_classic_device(address_int: int) -> bool:
    """Remove authentication/pairing record for a Classic Bluetooth device via BluetoothRemoveDevice."""
    if os.name != "nt" or not address_int:
        return False
    try:
        bth = ctypes.WinDLL("BluetoothAPIs.dll")
    except OSError:
        return False

    class _BLUETOOTH_ADDRESS(ctypes.Structure):
        _fields_ = [("ullLong", ctypes.c_uint64)]

    bth.BluetoothRemoveDevice.argtypes = [ctypes.POINTER(_BLUETOOTH_ADDRESS)]
    bth.BluetoothRemoveDevice.restype = wintypes.DWORD
    addr = _BLUETOOTH_ADDRESS(ullLong=ctypes.c_uint64(int(address_int)))
    rc = bth.BluetoothRemoveDevice(ctypes.byref(addr))
    # 0 = ERROR_SUCCESS, 1168 = ERROR_NOT_FOUND (already removed)
    return rc in (0, 1168)


class WindowsBluetoothController:
    """Verified Windows Bluetooth control covering radio power, scan, pair, connect, disconnect, and unpair."""

    def get_radio_status(self) -> dict[str, Any]:
        if os.name != "nt":
            return {"available": False, "enabled": False, "state": "unavailable", "radio_name": "", "error": "Windows only."}
        script = _WINRT_PREAMBLE + """
$radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
$bt = $radios | Where-Object { $_.Kind -eq 'Bluetooth' } | Select-Object -First 1
if ($null -eq $bt) {
    [PSCustomObject]@{ available = $false; state = 'unavailable'; state_code = 0; radio_name = '' } | ConvertTo-Json -Compress
} else {
    $code = [int]$bt.State
    [PSCustomObject]@{ available = $true; state = $bt.State.ToString().ToLowerInvariant(); state_code = $code; radio_name = [string]$bt.Name } | ConvertTo-Json -Compress
}
"""
        try:
            data = _run_powershell_json(script, timeout=15.0) or {}
            code = int(data.get("state_code") or 0)
            state_str = _RADIO_STATE_NAMES.get(code, str(data.get("state") or "unknown").lower())
            available = bool(data.get("available"))
            return {
                "available": available,
                "enabled": bool(available and state_str == "on"),
                "state": state_str,
                "radio_name": str(data.get("radio_name") or "Bluetooth"),
                "error": "" if available else "No Bluetooth adapter radio found.",
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "available": False,
                "enabled": False,
                "state": "unknown",
                "radio_name": "",
                "error": str(exc),
            }

    def set_radio_state(self, enabled: bool) -> dict[str, Any]:
        requested = "on" if enabled else "off"
        if os.name != "nt":
            return {
                "ok": False,
                "verified": False,
                "requested_state": requested,
                "state": "unavailable",
                "enabled": False,
                "access_status": "DeniedBySystem",
                "radio_name": "",
                "verification_method": "winrt_radio_state_readback",
                "error": "Bluetooth control requires Windows.",
            }
        target_enum = "On" if enabled else "Off"
        script = _WINRT_PREAMBLE + f"""
$access = Await ([Windows.Devices.Radios.Radio]::RequestAccessAsync()) ([Windows.Devices.Radios.RadioAccessStatus])
$radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
$bt = $radios | Where-Object {{ $_.Kind -eq 'Bluetooth' }} | Select-Object -First 1
if ($null -eq $bt) {{
    [PSCustomObject]@{{ available = $false; access_status = $access.ToString(); state = 'unavailable'; state_code = 0; radio_name = '' }} | ConvertTo-Json -Compress
}} else {{
    $setRes = Await ($bt.SetStateAsync([Windows.Devices.Radios.RadioState]::{target_enum})) ([Windows.Devices.Radios.RadioAccessStatus])
    Start-Sleep -Milliseconds 350
    $radiosAfter = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
    $btAfter = $radiosAfter | Where-Object {{ $_.Kind -eq 'Bluetooth' }} | Select-Object -First 1
    $finalCode = if ($btAfter) {{ [int]$btAfter.State }} else {{ [int]$bt.State }}
    $finalName = if ($btAfter) {{ [string]$btAfter.Name }} else {{ [string]$bt.Name }}
    [PSCustomObject]@{{
        available = $true
        access_status = $setRes.ToString()
        state_code = $finalCode
        radio_name = $finalName
    }} | ConvertTo-Json -Compress
}}
"""
        try:
            data = _run_powershell_json(script, timeout=20.0) or {}
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "verified": False,
                "requested_state": requested,
                "state": "unknown",
                "enabled": False,
                "access_status": "Error",
                "radio_name": "",
                "verification_method": "winrt_radio_state_readback",
                "error": str(exc),
            }

        available = bool(data.get("available"))
        code = int(data.get("state_code") or 0)
        final_state = _RADIO_STATE_NAMES.get(code, "unknown") if available else "unavailable"
        final_enabled = bool(available and final_state == "on")
        access_status = str(data.get("access_status") or "")
        verified = bool(available and final_enabled == bool(enabled))
        err = ""
        if not available:
            err = "No Bluetooth adapter radio found on this device."
        elif not verified:
            err = f"Bluetooth radio state remained '{final_state}' (access: {access_status or 'unknown'})."
        return {
            "ok": verified,
            "verified": verified,
            "requested_state": requested,
            "state": final_state,
            "enabled": final_enabled,
            "access_status": access_status,
            "radio_name": str(data.get("radio_name") or "Bluetooth"),
            "verification_method": "winrt_radio_state_readback",
            "error": err,
        }

    def list_devices(self, scan: bool = False) -> list[dict[str, Any]]:
        """List paired/remembered Bluetooth devices, or scan nearby Classic+BLE devices when scan=True."""
        if os.name != "nt":
            return []
        classic_devices = _win32_list_classic_devices()
        if scan:
            script = _WINRT_PREAMBLE + """
$aqs = '(System.Devices.Aep.ProtocolId:="{e0cbf06c-cd8b-4647-bb8a-263b43f0f974}" OR System.Devices.Aep.ProtocolId:="{bb7bb05e-5972-42b5-94fc-76eaa7084d49}")'
$props = [string[]]@('System.Devices.Aep.IsConnected','System.Devices.Aep.IsPaired','System.Devices.Aep.CanPair','System.Devices.Aep.DeviceAddress')
$devs = Await ([Windows.Devices.Enumeration.DeviceInformation]::FindAllAsync($aqs, $props, [Windows.Devices.Enumeration.DeviceInformationKind]::AssociationEndpoint)) ([Windows.Devices.Enumeration.DeviceInformationCollection])
$out = @()
foreach ($d in $devs) {
    $idStr = [string]$d.Id
    $proto = if ($idStr -like 'BluetoothLE#*') { 'ble' } else { 'classic' }
    $out += [PSCustomObject]@{
        name = [string]$d.Name
        id = $idStr
        protocol = $proto
        connected = [bool]$d.Properties['System.Devices.Aep.IsConnected']
        paired = [bool]$d.Pairing.IsPaired
        can_pair = [bool]$d.Pairing.CanPair
    }
}
$out | ConvertTo-Json -Compress
"""
        else:
            script = _WINRT_PREAMBLE + """
$out = @()
$selClassic = [Windows.Devices.Bluetooth.BluetoothDevice]::GetDeviceSelectorFromPairingState($true)
$devsClassic = Await ([Windows.Devices.Enumeration.DeviceInformation]::FindAllAsync($selClassic)) ([Windows.Devices.Enumeration.DeviceInformationCollection])
foreach ($d in $devsClassic) {
    $idStr = [string]$d.Id
    $conn = $false
    try {
        $bt = Await ([Windows.Devices.Bluetooth.BluetoothDevice]::FromIdAsync($idStr)) ([Windows.Devices.Bluetooth.BluetoothDevice])
        if ($bt) { $conn = ($bt.ConnectionStatus.ToString() -eq 'Connected') }
    } catch {}
    $out += [PSCustomObject]@{
        name = [string]$d.Name
        id = $idStr
        protocol = 'classic'
        connected = $conn
        paired = $true
        can_pair = $false
    }
}
$selBle = [Windows.Devices.Bluetooth.BluetoothLEDevice]::GetDeviceSelectorFromPairingState($true)
$devsBle = Await ([Windows.Devices.Enumeration.DeviceInformation]::FindAllAsync($selBle)) ([Windows.Devices.Enumeration.DeviceInformationCollection])
foreach ($d in $devsBle) {
    $idStr = [string]$d.Id
    $conn = $false
    try {
        $ble = Await ([Windows.Devices.Bluetooth.BluetoothLEDevice]::FromIdAsync($idStr)) ([Windows.Devices.Bluetooth.BluetoothLEDevice])
        if ($ble) { $conn = ($ble.ConnectionStatus.ToString() -eq 'Connected') }
    } catch {}
    $out += [PSCustomObject]@{
        name = [string]$d.Name
        id = $idStr
        protocol = 'ble'
        connected = $conn
        paired = $true
        can_pair = $false
    }
}
$out | ConvertTo-Json -Compress
"""
        winrt_rows: list[dict[str, Any]] = []
        try:
            parsed = _run_powershell_json(script, timeout=40.0 if scan else 15.0)
            if isinstance(parsed, dict):
                winrt_rows = [parsed]
            elif isinstance(parsed, list):
                winrt_rows = [r for r in parsed if isinstance(r, dict)]
        except Exception:  # noqa: BLE001
            winrt_rows = []

        merged: dict[str, dict[str, Any]] = {}
        for item in classic_devices:
            norm = _normalize_mac(item.get("address", "")) or f"name:{item.get('name', '').lower()}"
            merged[norm] = dict(item)

        for row in winrt_rows:
            aep_id = str(row.get("id") or "")
            mac = _extract_mac_from_aep_id(aep_id)
            name = str(row.get("name") or "").strip()
            paired = bool(row.get("paired"))
            can_pair = bool(row.get("can_pair"))
            if not name and not paired:
                # Skip anonymous unpairable BLE beacons unless explicitly named or paired
                continue
            key = _normalize_mac(mac) or f"id:{aep_id.lower()}"
            existing = merged.get(key)
            if existing is None:
                merged[key] = {
                    "name": name or (f"Bluetooth ({mac})" if mac else "Unknown Bluetooth Device"),
                    "address": mac,
                    "address_int": int(_normalize_mac(mac), 16) if _normalize_mac(mac) else 0,
                    "connected": bool(row.get("connected")),
                    "remembered": paired,
                    "paired": paired,
                    "can_pair": can_pair,
                    "protocol": str(row.get("protocol") or "classic"),
                    "id": aep_id,
                }
            else:
                if name and (not existing.get("name") or existing["name"].startswith("Bluetooth (")):
                    existing["name"] = name
                if aep_id and (not existing.get("id") or existing.get("protocol") == "classic"):
                    existing["id"] = aep_id
                existing["connected"] = bool(existing.get("connected") or row.get("connected"))
                existing["paired"] = bool(existing.get("paired") or paired)
                existing["can_pair"] = bool(existing.get("can_pair") or can_pair)

        result = list(merged.values())
        result.sort(
            key=lambda d: (
                not bool(d.get("connected")),
                not bool(d.get("paired")),
                str(d.get("name") or "").lower(),
            )
        )
        return result

    def status(self, *, include_devices: bool = True, scan: bool = False) -> dict[str, Any]:
        radio = self.get_radio_status()
        devices = self.list_devices(scan=scan) if include_devices else []
        paired_count = sum(1 for d in devices if d.get("paired"))
        connected_count = sum(1 for d in devices if d.get("connected"))
        return {
            "ok": True,
            "radio": radio,
            "devices": devices,
            "paired_count": paired_count,
            "connected_count": connected_count,
            "scanned": bool(scan),
        }

    def find_device(self, query: str, *, allow_scan: bool = False) -> dict[str, Any] | None:
        raw = (query or "").strip()
        if not raw:
            return None
        q_low = raw.lower()
        q_mac = _normalize_mac(raw)

        def _match(items: list[dict[str, Any]]) -> dict[str, Any] | None:
            for d in items:
                if d.get("id") and str(d["id"]).lower() == q_low:
                    return d
            if q_mac:
                for d in items:
                    if _normalize_mac(d.get("address", "")) == q_mac:
                        return d
            for d in items:
                if str(d.get("name") or "").strip().lower() == q_low:
                    return d
            for d in items:
                if q_low in str(d.get("name") or "").strip().lower():
                    return d
            return None

        hit = _match(self.list_devices(scan=False))
        if hit is not None or not allow_scan:
            return hit
        return _match(self.list_devices(scan=True))

    def pair_device(self, query: str, *, pin: str | None = None) -> dict[str, Any]:
        dev = self.find_device(query, allow_scan=True)
        if dev is None:
            return {
                "ok": False,
                "verified": False,
                "pairing_status": "NotFound",
                "device": None,
                "verification_method": "winrt_pairing_readback",
                "error": f"No discoverable or paired Bluetooth device matching '{query}' was found. Make sure it is in pairing mode and Bluetooth is turned on.",
            }
        if dev.get("paired"):
            return {
                "ok": True,
                "verified": True,
                "pairing_status": "AlreadyPaired",
                "device": dev,
                "verification_method": "winrt_pairing_readback",
                "error": "",
            }
        aep_id = str(dev.get("id") or "").strip()
        if not aep_id:
            return {
                "ok": False,
                "verified": False,
                "pairing_status": "MissingEndpointId",
                "device": dev,
                "verification_method": "winrt_pairing_readback",
                "error": f"Device '{dev.get('name') or query}' does not expose a Windows pairing endpoint ID.",
            }

        id_lit = aep_id.replace("'", "''")
        pin_lit = (pin or "").replace("'", "''")
        script = _WINRT_PREAMBLE + f"""
$dev = Await ([Windows.Devices.Enumeration.DeviceInformation]::CreateFromIdAsync('{id_lit}')) ([Windows.Devices.Enumeration.DeviceInformation])
if ($dev.Pairing.IsPaired) {{
    [PSCustomObject]@{{ status = 'AlreadyPaired'; paired = $true }} | ConvertTo-Json -Compress
}} else {{
    $custom = $dev.Pairing.Custom
    $scriptPin = '{pin_lit}'
    $handler = {{
        param($sender, $args)
        if ($args.PairingKind -eq [Windows.Devices.Enumeration.DevicePairingKinds]::ConfirmOnly -or [string]::IsNullOrEmpty($scriptPin)) {{
            $args.Accept()
        }} else {{
            $args.Accept($scriptPin)
        }}
    }}
    $custom.add_PairingRequested($handler)
    try {{
        $kinds = [Windows.Devices.Enumeration.DevicePairingKinds]::ConfirmOnly -bor [Windows.Devices.Enumeration.DevicePairingKinds]::ProvidePin
        $pairRes = Await ($custom.PairAsync($kinds)) ([Windows.Devices.Enumeration.DevicePairingResult])
        $after = Await ([Windows.Devices.Enumeration.DeviceInformation]::CreateFromIdAsync('{id_lit}')) ([Windows.Devices.Enumeration.DeviceInformation])
        [PSCustomObject]@{{
            status = $pairRes.Status.ToString()
            paired = [bool]$after.Pairing.IsPaired
        }} | ConvertTo-Json -Compress
    }} finally {{
        $custom.remove_PairingRequested($handler)
    }}
}}
"""
        try:
            res = _run_powershell_json(script, timeout=35.0) or {}
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "verified": False,
                "pairing_status": "Error",
                "device": dev,
                "verification_method": "winrt_pairing_readback",
                "error": str(exc),
            }

        status_str = str(res.get("status") or "Failed")
        paired_now = bool(res.get("paired"))
        updated = self.find_device(aep_id or str(dev.get("address") or dev.get("name") or query), allow_scan=False)
        if updated is not None and updated.get("paired"):
            paired_now = True
        verified = bool(paired_now and status_str in {"Paired", "AlreadyPaired"})
        return {
            "ok": verified,
            "verified": verified,
            "pairing_status": status_str,
            "device": updated or {**dev, "paired": paired_now},
            "verification_method": "winrt_pairing_readback",
            "error": "" if verified else f"Bluetooth pairing did not complete (status: {status_str}).",
        }

    def connect_device(self, query: str) -> dict[str, Any]:
        radio = self.get_radio_status()
        if not radio.get("available") or not radio.get("enabled"):
            return {
                "ok": False,
                "verified": False,
                "already_connected": False,
                "device": None,
                "verification_method": "winrt_radio_state_readback",
                "error": str(radio.get("error") or f"Bluetooth radio is {radio.get('state', 'off')}. Turn Bluetooth on before connecting."),
            }

        dev = self.find_device(query, allow_scan=False)
        if dev is None or not dev.get("paired"):
            return {
                "ok": False,
                "verified": False,
                "already_connected": False,
                "device": dev,
                "verification_method": "win32_bt_connection_readback",
                "error": f"Paired Bluetooth device '{query}' was not found. Pair it first.",
            }
        if dev.get("connected"):
            return {
                "ok": True,
                "verified": True,
                "already_connected": True,
                "device": dev,
                "verification_method": "win32_bt_connection_readback",
                "error": "",
            }

        addr_int = int(dev.get("address_int") or 0)
        if addr_int:
            _win32_set_classic_services(addr_int, enable=True)
            fast = _win32_get_classic_device_info(addr_int)
            if fast is not None and fast.get("connected"):
                merged = {**dev, "connected": True, "name": fast.get("name") or dev.get("name")}
                return {
                    "ok": True,
                    "verified": True,
                    "already_connected": False,
                    "device": merged,
                    "verification_method": "win32_bt_connection_readback",
                    "error": "",
                }

        aep_id = str(dev.get("id") or "").strip()
        if aep_id:
            id_lit = aep_id.replace("'", "''")
            is_ble = str(dev.get("protocol") or "").lower() == "ble" or aep_id.startswith("BluetoothLE#")
            if is_ble:
                probe_script = _WINRT_PREAMBLE + (
                    "[Windows.Devices.Bluetooth.BluetoothCacheMode,Windows.Devices.Bluetooth,ContentType=WindowsRuntime] | Out-Null; "
                    "[Windows.Devices.Bluetooth.GenericAttributeProfile.GattDeviceServicesResult,Windows.Devices.Bluetooth,ContentType=WindowsRuntime] | Out-Null; "
                    f"$d = Await ([Windows.Devices.Bluetooth.BluetoothLEDevice]::FromIdAsync('{id_lit}')) ([Windows.Devices.Bluetooth.BluetoothLEDevice]); "
                    "if ($d) { "
                    "try { $null = Await ($d.GetGattServicesAsync([Windows.Devices.Bluetooth.BluetoothCacheMode]::Uncached)) ([Windows.Devices.Bluetooth.GenericAttributeProfile.GattDeviceServicesResult]) } catch {}; "
                    "[PSCustomObject]@{ status = $d.ConnectionStatus.ToString() } | ConvertTo-Json -Compress "
                    "}"
                )
            else:
                probe_script = _WINRT_PREAMBLE + (
                    "[Windows.Devices.Bluetooth.BluetoothCacheMode,Windows.Devices.Bluetooth,ContentType=WindowsRuntime] | Out-Null; "
                    "[Windows.Devices.Bluetooth.Rfcomm.RfcommDeviceServicesResult,Windows.Devices.Bluetooth,ContentType=WindowsRuntime] | Out-Null; "
                    f"$d = Await ([Windows.Devices.Bluetooth.BluetoothDevice]::FromIdAsync('{id_lit}')) ([Windows.Devices.Bluetooth.BluetoothDevice]); "
                    "if ($d) { "
                    "try { $null = Await ($d.GetRfcommServicesAsync([Windows.Devices.Bluetooth.BluetoothCacheMode]::Uncached)) ([Windows.Devices.Bluetooth.Rfcomm.RfcommDeviceServicesResult]) } catch {}; "
                    "[PSCustomObject]@{ status = $d.ConnectionStatus.ToString() } | ConvertTo-Json -Compress "
                    "}"
                )
            try:
                probe_res = _run_powershell_json(probe_script, timeout=12.0) or {}
                if isinstance(probe_res, dict) and str(probe_res.get("status") or "").lower() == "connected":
                    if not addr_int:
                        return {
                            "ok": True,
                            "verified": True,
                            "already_connected": False,
                            "device": {**dev, "connected": True},
                            "verification_method": "winrt_bt_connection_readback",
                            "error": "",
                        }
            except Exception:  # noqa: BLE001
                pass

        latest = dev
        if addr_int:
            deadline = time.monotonic() + 3.5
            while time.monotonic() < deadline:
                fast = _win32_get_classic_device_info(addr_int)
                if fast is not None:
                    latest = {**dev, "connected": bool(fast.get("connected"))}
                    if fast.get("connected"):
                        return {
                            "ok": True,
                            "verified": True,
                            "already_connected": False,
                            "device": latest,
                            "verification_method": "win32_bt_connection_readback",
                            "error": "",
                        }
                time.sleep(0.35)
        else:
            time.sleep(0.8)
            cur = self.find_device(str(dev.get("address") or dev.get("name") or query), allow_scan=False)
            if cur is not None:
                latest = cur
                if cur.get("connected"):
                    return {
                        "ok": True,
                        "verified": True,
                        "already_connected": False,
                        "device": cur,
                        "verification_method": "winrt_bt_connection_readback",
                        "error": "",
                    }

        return {
            "ok": False,
            "verified": False,
            "already_connected": False,
            "device": latest,
            "verification_method": "win32_bt_connection_readback",
            "error": f"Triggered connection for '{latest.get('name') or query}', but Windows still reports it Disconnected. Ensure the device is powered on, out of its case, and in range.",
        }

    def disconnect_device(self, query: str) -> dict[str, Any]:
        dev = self.find_device(query, allow_scan=False)
        if dev is None:
            return {
                "ok": False,
                "verified": False,
                "already_disconnected": False,
                "device": None,
                "verification_method": "win32_bt_connection_readback",
                "error": f"No paired Bluetooth device matching '{query}' was found.",
            }
        if not dev.get("connected"):
            return {
                "ok": True,
                "verified": True,
                "already_disconnected": True,
                "device": dev,
                "verification_method": "win32_bt_connection_readback",
                "error": "",
            }

        addr_int = int(dev.get("address_int") or 0)
        if addr_int:
            _win32_set_classic_services(addr_int, enable=False)

        latest = dev
        if addr_int:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                fast = _win32_get_classic_device_info(addr_int)
                if fast is not None:
                    latest = {**dev, "connected": bool(fast.get("connected"))}
                    if not fast.get("connected"):
                        return {
                            "ok": True,
                            "verified": True,
                            "already_disconnected": False,
                            "device": latest,
                            "verification_method": "win32_bt_connection_readback",
                            "error": "",
                        }
                time.sleep(0.3)
        else:
            time.sleep(0.6)
            cur = self.find_device(str(dev.get("address") or dev.get("name") or query), allow_scan=False)
            if cur is not None:
                latest = cur
                if not cur.get("connected"):
                    return {
                        "ok": True,
                        "verified": True,
                        "already_disconnected": False,
                        "device": cur,
                        "verification_method": "winrt_bt_connection_readback",
                        "error": "",
                    }

        return {
            "ok": False,
            "verified": False,
            "already_disconnected": False,
            "device": latest,
            "verification_method": "win32_bt_connection_readback",
            "error": f"Attempted to disconnect '{latest.get('name') or query}', but Windows still reports it Connected.",
        }

    def unpair_device(self, query: str) -> dict[str, Any]:
        dev = self.find_device(query, allow_scan=False)
        if dev is None or not dev.get("paired"):
            return {
                "ok": False,
                "verified": False,
                "device": dev,
                "unpair_status": "NotFound",
                "verification_method": "winrt_unpair_readback",
                "error": f"No paired Bluetooth device matching '{query}' was found.",
            }

        aep_id = str(dev.get("id") or "").strip()
        addr_int = int(dev.get("address_int") or 0)
        winrt_status = ""
        if aep_id:
            id_lit = aep_id.replace("'", "''")
            script = _WINRT_PREAMBLE + f"""
$dev = Await ([Windows.Devices.Enumeration.DeviceInformation]::CreateFromIdAsync('{id_lit}')) ([Windows.Devices.Enumeration.DeviceInformation])
$res = Await ($dev.Pairing.UnpairAsync()) ([Windows.Devices.Enumeration.DeviceUnpairingResult])
[PSCustomObject]@{{ status = $res.Status.ToString() }} | ConvertTo-Json -Compress
"""
            try:
                parsed = _run_powershell_json(script, timeout=15.0) or {}
                winrt_status = str(parsed.get("status") or "")
            except Exception:  # noqa: BLE001
                winrt_status = "Error"

        classic_removed = False
        if addr_int:
            classic_removed = _win32_remove_classic_device(addr_int)

        time.sleep(0.3)
        remaining = self.find_device(str(dev.get("address") or dev.get("id") or dev.get("name") or query), allow_scan=False)
        still_paired = bool(remaining and remaining.get("paired"))
        verified = not still_paired and (winrt_status in {"Unpaired", "AlreadyUnpaired", ""} or classic_removed)
        return {
            "ok": verified,
            "verified": verified,
            "device": dev,
            "unpair_status": winrt_status or ("Removed" if classic_removed else "Failed"),
            "verification_method": "winrt_unpair_readback",
            "error": "" if verified else f"Failed to unpair '{dev.get('name') or query}' from Windows.",
        }
