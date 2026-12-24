from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import os
import threading
from pathlib import Path
from typing import Protocol

from cryptography.fernet import Fernet, InvalidToken


class CredentialStoreUnavailable(RuntimeError):
    pass


class CredentialStore(Protocol):
    def get(self, name: str) -> str | None: ...

    def set(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> None: ...


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _dpapi_protect(raw_bytes: bytes) -> bytes:
    if os.name != "nt":
        raise CredentialStoreUnavailable(
            "Windows DPAPI key protection is only available on Windows."
        )
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buffer = (ctypes.c_ubyte * len(raw_bytes)).from_buffer_copy(raw_bytes)
    in_blob = _DataBlob(len(raw_bytes), buffer)
    out_blob = _DataBlob()
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "MARDA Credential Vault",
        None,
        None,
        None,
        0x01,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    ):
        raise CredentialStoreUnavailable("Windows DPAPI could not protect the vault key.")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(protected_bytes: bytes) -> bytes:
    if os.name != "nt":
        raise CredentialStoreUnavailable(
            "Windows DPAPI key protection is only available on Windows."
        )
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buffer = (ctypes.c_ubyte * len(protected_bytes)).from_buffer_copy(protected_bytes)
    in_blob = _DataBlob(len(protected_bytes), buffer)
    out_blob = _DataBlob()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0x01,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(out_blob),
    ):
        raise CredentialStoreUnavailable(
            "Windows DPAPI could not unprotect the vault key."
        )
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


class EncryptedLocalVault:
    """Thread-safe Fernet-encrypted credential store backed by Windows DPAPI."""

    def __init__(
        self,
        vault_path: Path,
        *,
        key: bytes | None = None,
    ) -> None:
        self._vault_path = Path(vault_path)
        self._key_path = self._vault_path.with_suffix(".key.dpapi")
        self._explicit_key = key
        self._lock = threading.Lock()

    @property
    def vault_path(self) -> Path:
        return self._vault_path

    def get(self, name: str) -> str | None:
        if not name or not name.strip():
            return None
        with self._lock:
            payload = self._read_vault_unlocked()
            value = payload.get(name)
            return value if isinstance(value, str) else None

    def set(self, name: str, value: str) -> None:
        if not name or not name.strip():
            raise ValueError("Credential key name cannot be empty.")
        with self._lock:
            payload = self._read_vault_unlocked()
            payload[name] = value
            self._write_vault_unlocked(payload)

    def delete(self, name: str) -> None:
        if not name or not name.strip():
            return
        with self._lock:
            payload = self._read_vault_unlocked()
            if name in payload:
                payload.pop(name, None)
                self._write_vault_unlocked(payload)

    def _get_or_create_fernet(self) -> Fernet:
        if self._explicit_key is not None:
            return Fernet(self._explicit_key)

        self._vault_path.parent.mkdir(parents=True, exist_ok=True)
        if self._key_path.is_file():
            protected = self._key_path.read_bytes()
            raw_key = _dpapi_unprotect(protected)
            return Fernet(raw_key)

        raw_key = Fernet.generate_key()
        protected = _dpapi_protect(raw_key)
        self._atomic_write(self._key_path, protected)
        return Fernet(raw_key)

    def _read_vault_unlocked(self) -> dict[str, str]:
        if not self._vault_path.is_file():
            return {}
        fernet = self._get_or_create_fernet()
        ciphertext = self._vault_path.read_bytes()
        if not ciphertext:
            return {}
        try:
            plaintext = fernet.decrypt(ciphertext)
            data = json.loads(plaintext.decode("utf-8"))
        except (InvalidToken, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CredentialStoreUnavailable(
                "Encrypted credential vault could not be decrypted."
            ) from exc
        if not isinstance(data, dict):
            raise CredentialStoreUnavailable(
                "Encrypted credential vault format is invalid."
            )
        return {
            str(k): str(v)
            for k, v in data.items()
            if isinstance(k, str) and isinstance(v, str)
        }

    def _write_vault_unlocked(self, payload: dict[str, str]) -> None:
        fernet = self._get_or_create_fernet()
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        ciphertext = fernet.encrypt(encoded)
        self._atomic_write(self._vault_path, ciphertext)

    @staticmethod
    def _atomic_write(target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp_path = target.with_suffix(target.suffix + ".tmp")
        temp_path.write_bytes(data)
        temp_path.replace(target)


class InMemoryCredentialStore:
    """Ephemeral in-memory credential store for isolated unit tests."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}
        self._lock = threading.Lock()

    def get(self, name: str) -> str | None:
        with self._lock:
            return self._values.get(name)

    def set(self, name: str, value: str) -> None:
        with self._lock:
            self._values[name] = value

    def delete(self, name: str) -> None:
        with self._lock:
            self._values.pop(name, None)


def _default_vault_path() -> Path:
    local_app_data = os.getenv("LOCALAPPDATA")
    base = Path(local_app_data) / "MARDA" if local_app_data else Path.home() / "AppData" / "Local" / "MARDA"
    return base / "data" / "credentials.vault"


class WindowsCredentialStore:
    """Credential store using Windows Credential Manager when available, falling back to DPAPI-encrypted local vault."""

    _SERVICE_NAME = "MARDA"

    def __init__(self, data_dir: Path | None = None) -> None:
        vault_path = (
            Path(data_dir) / "data" / "credentials.vault"
            if data_dir is not None
            else _default_vault_path()
        )
        self._vault = EncryptedLocalVault(vault_path)
        self._keyring_mod = None
        self._win_vault_cls = None
        try:
            import keyring
            from keyring.backends.Windows import WinVaultKeyring

            if os.name == "nt" and isinstance(keyring.get_keyring(), WinVaultKeyring):
                self._keyring_mod = keyring
                self._win_vault_cls = WinVaultKeyring
        except Exception:
            self._keyring_mod = None

    def get(self, name: str) -> str | None:
        if self._keyring_mod is not None:
            try:
                value = self._keyring_mod.get_password(self._SERVICE_NAME, name)
                if value is not None:
                    return value
            except Exception as exc:
                raise CredentialStoreUnavailable(
                    "Could not read a credential from Windows Credential Manager."
                ) from exc
        return self._vault.get(name)

    def set(self, name: str, value: str) -> None:
        if self._keyring_mod is not None:
            try:
                self._keyring_mod.set_password(self._SERVICE_NAME, name, value)
                return
            except Exception as exc:
                raise CredentialStoreUnavailable(
                    "Could not store a credential in Windows Credential Manager."
                ) from exc
        self._vault.set(name, value)

    def delete(self, name: str) -> None:
        if self._keyring_mod is not None:
            try:
                self._keyring_mod.delete_password(self._SERVICE_NAME, name)
                return
            except Exception as exc:
                if type(exc).__name__ != "PasswordDeleteError":
                    raise CredentialStoreUnavailable(
                        "Could not remove a credential from Windows Credential Manager."
                    ) from exc
        self._vault.delete(name)
