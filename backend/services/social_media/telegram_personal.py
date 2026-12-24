from __future__ import annotations

import base64
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import threading
from typing import Any, Callable, Protocol
from uuid import uuid4

from backend.security.credential_store import CredentialStore
from backend.services.social_media.base import (
    PlatformAdapterError,
    PlatformAuthError,
    PlatformPermissionError,
)


_APP_CONFIG_PREFIX = "telegram.tdlib.app."
_DB_KEY_PREFIX = "telegram.tdlib.db_key."


def _render_qr_data_url(qr_url: str) -> str:
    """Render a tg://login URI to a CSP-safe PNG data URL (img-src 'self' data:)."""
    import qrcode

    img = qrcode.make(qr_url, box_size=7, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _default_data_dir() -> Path:
    local_app = os.getenv("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "MARDA"
    return Path.home() / "AppData" / "Local" / "MARDA"


class TdJsonBridge(Protocol):
    def td_create_client_id(self) -> int: ...

    def td_send(self, client_id: int, request: dict[str, Any]) -> None: ...

    def td_receive(self, timeout: float) -> dict[str, Any] | None: ...

    def td_execute(self, request: dict[str, Any]) -> dict[str, Any] | None: ...


class LiveTdJsonBridge:
    """Thread-safe ctypes/tdjson wrapper around official Telegram TDLib."""

    def __init__(self) -> None:
        import tdjson as _tdjson  # type: ignore[import-untyped]

        self._tdjson = _tdjson
        self.td_execute({"@type": "setLogVerbosityLevel", "new_verbosity_level": 1})

    @staticmethod
    def _decode(raw: bytes | str | None) -> dict[str, Any] | None:
        if not raw:
            return None
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None

    def td_create_client_id(self) -> int:
        return int(self._tdjson.td_create_client_id())

    def td_send(self, client_id: int, request: dict[str, Any]) -> None:
        payload = json.dumps(request, separators=(",", ":")).encode("utf-8")
        self._tdjson.td_send(int(client_id), payload)

    def td_receive(self, timeout: float) -> dict[str, Any] | None:
        return self._decode(self._tdjson.td_receive(float(timeout)))

    def td_execute(self, request: dict[str, Any]) -> dict[str, Any] | None:
        payload = json.dumps(request, separators=(",", ":")).encode("utf-8")
        return self._decode(self._tdjson.td_execute(payload))


def _extract_user_profile(user: dict[str, Any]) -> dict[str, Any]:
    uid = str(user.get("id") or "")
    first = str(user.get("first_name") or "").strip()
    last = str(user.get("last_name") or "").strip()
    usernames = user.get("usernames") or {}
    active = usernames.get("active_usernames") or []
    uname = str(usernames.get("editable_username") or (active[0] if active else "") or user.get("username") or "").lstrip("@").strip()
    phone = str(user.get("phone_number") or "").strip()
    display_name = f"{first} {last}".strip() or (f"@{uname}" if uname else f"Telegram User {uid}")
    return {
        "external_id": uid,
        "display_name": display_name,
        "first_name": first,
        "last_name": last,
        "username": f"@{uname}" if uname else (phone or f"id:{uid}"),
        "profile_image_url": "",
        "profile_url": f"https://t.me/{uname}" if uname else "",
        "followers_count": None,
        "phone": phone,
    }


def _extract_message_content(msg: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    content = msg.get("content") or {}
    ctype = str(content.get("@type") or "")
    if ctype == "messageText":
        txt = str(((content.get("text") or {}).get("text")) or "").strip()
        return txt, None

    caption = str(((content.get("caption") or {}).get("text")) or "").strip()
    if ctype == "messagePhoto":
        sizes = ((content.get("photo") or {}).get("sizes")) or []
        best = sizes[-1] if sizes else {}
        photo_file = best.get("photo") or {}
        meta = {
            "media_type": "photo",
            "width": best.get("width"),
            "height": best.get("height"),
            "file_size": photo_file.get("size") or photo_file.get("expected_size"),
            "caption": caption,
        }
        return (caption or "[Photo]"), meta
    if ctype == "messageDocument":
        doc = content.get("document") or {}
        doc_file = doc.get("document") or {}
        fname = str(doc.get("file_name") or "document")
        meta = {
            "media_type": "document",
            "file_name": fname,
            "mime_type": str(doc.get("mime_type") or ""),
            "file_size": doc_file.get("size") or doc_file.get("expected_size"),
            "caption": caption,
        }
        return (f"{caption} [Document: {fname}]".strip() if caption else f"[Document: {fname}]"), meta
    if ctype == "messageVideo":
        vid = content.get("video") or {}
        vfile = vid.get("video") or {}
        meta = {
            "media_type": "video",
            "file_name": str(vid.get("file_name") or ""),
            "mime_type": str(vid.get("mime_type") or ""),
            "duration": vid.get("duration"),
            "width": vid.get("width"),
            "height": vid.get("height"),
            "file_size": vfile.get("size") or vfile.get("expected_size"),
            "caption": caption,
        }
        return (caption or "[Video]"), meta
    if ctype == "messageVoiceNote":
        vn = content.get("voice_note") or {}
        vfile = vn.get("voice") or {}
        meta = {
            "media_type": "voice_note",
            "mime_type": str(vn.get("mime_type") or ""),
            "duration": vn.get("duration"),
            "file_size": vfile.get("size") or vfile.get("expected_size"),
            "caption": caption,
        }
        return (caption or f"[Voice note ({vn.get('duration', 0)}s)]"), meta
    if ctype == "messageAudio":
        au = content.get("audio") or {}
        afile = au.get("audio") or {}
        meta = {
            "media_type": "audio",
            "title": str(au.get("title") or ""),
            "performer": str(au.get("performer") or ""),
            "file_name": str(au.get("file_name") or ""),
            "duration": au.get("duration"),
            "file_size": afile.get("size") or afile.get("expected_size"),
            "caption": caption,
        }
        return (caption or f"[Audio: {au.get('title') or au.get('file_name') or 'track'}]"), meta
    if ctype == "messageSticker":
        st = content.get("sticker") or {}
        emoji = str(st.get("emoji") or "")
        return (f"[Sticker {emoji}]".strip()), {"media_type": "sticker", "emoji": emoji}
    if ctype == "messageAnimation":
        an = content.get("animation") or {}
        return (caption or "[GIF/Animation]"), {"media_type": "animation", "file_name": str(an.get("file_name") or "")}
    return (caption or (f"[{ctype.removeprefix('message')}]" if ctype else "")), ({"media_type": ctype} if ctype else None)


class TelegramPersonalManager:
    """Official TDLib personal Telegram account manager protected by Windows DPAPI."""

    def __init__(
        self,
        credential_store: CredentialStore,
        *,
        data_dir: Path | None = None,
        tdjson_bridge: TdJsonBridge | None = None,
        on_new_message: Callable[[str, dict[str, Any]], None] | None = None,
        on_auth_ready: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._credentials = credential_store
        self._data_dir = Path(data_dir) if data_dir is not None else _default_data_dir()
        self._bridge_override = tdjson_bridge
        self._bridge: TdJsonBridge | None = tdjson_bridge
        self._bridge_error: str = ""
        self._on_new_message = on_new_message
        self._on_auth_ready = on_auth_ready

        self._lock = threading.RLock()
        self._clients: dict[str, dict[str, Any]] = {}
        self._client_to_owner: dict[int, str] = {}
        self._pending_rpc: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._pending_sends: dict[tuple[int, int], tuple[threading.Event, dict[str, Any]]] = {}
        self._recent_send_results: dict[tuple[int, int], dict[str, Any]] = {}
        self._recv_stop = threading.Event()
        self._recv_thread: threading.Thread | None = None

    def _get_bridge(self) -> TdJsonBridge:
        with self._lock:
            if self._bridge is not None:
                return self._bridge
            try:
                self._bridge = LiveTdJsonBridge()
                self._bridge_error = ""
                return self._bridge
            except Exception as exc:  # noqa: BLE001
                self._bridge_error = str(exc)
                raise PlatformAdapterError(f"Official TDLib library is unavailable: {exc}") from exc

    def get_tdlib_info(self) -> tuple[bool, str]:
        try:
            bridge = self._get_bridge()
            res = bridge.td_execute({"@type": "getOption", "name": "version"}) or {}
            ver = str(res.get("value") or "tdlib")
            return True, ver
        except Exception:
            return False, ""

    def _owner_tdlib_dir(self, owner_id: str) -> Path:
        safe_owner = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in owner_id) or "local"
        return self._data_dir / "telegram-tdlib" / safe_owner

    def _config_key(self, owner_id: str) -> str:
        return f"{_APP_CONFIG_PREFIX}{owner_id}"

    def _db_key_cred_name(self, owner_id: str) -> str:
        return f"{_DB_KEY_PREFIX}{owner_id}"

    def _get_or_create_db_key(self, owner_id: str) -> str:
        existing = self._credentials.get(self._db_key_cred_name(owner_id))
        if existing and existing.strip():
            return existing.strip()
        key_b64 = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
        self._credentials.set(self._db_key_cred_name(owner_id), key_b64)
        return key_b64

    def _load_app_creds(self, owner_id: str) -> tuple[int, str]:
        raw = self._credentials.get(self._config_key(owner_id))
        if not raw:
            raise PlatformPermissionError(
                "Configure your Telegram api_id and api_hash from https://my.telegram.org before authenticating."
            )
        try:
            data = json.loads(raw)
            api_id = int(data.get("api_id"))
            api_hash = str(data.get("api_hash") or "").strip()
        except (TypeError, ValueError) as exc:
            raise PlatformPermissionError("Saved Telegram API credentials are invalid.") from exc
        if api_id <= 0 or len(api_hash) < 16:
            raise PlatformPermissionError("Telegram api_id must be positive and api_hash must be valid.")
        return api_id, api_hash

    def get_app_config(self, owner_id: str) -> dict[str, Any]:
        avail, ver = self.get_tdlib_info()
        raw = self._credentials.get(self._config_key(owner_id))
        configured = False
        masked = ""
        if raw:
            try:
                data = json.loads(raw)
                aid = str(data.get("api_id") or "")
                ah = str(data.get("api_hash") or "")
                configured = bool(aid.isdigit() and len(ah) >= 16)
                masked = f"{aid[:2]}***{aid[-2:]}" if len(aid) >= 4 else aid
            except ValueError:
                pass
        return {
            "configured": configured,
            "api_id_masked": masked if configured else "",
            "tdlib_available": avail,
            "tdlib_version": ver,
        }

    def save_app_config(self, owner_id: str, *, api_id: int | str, api_hash: str) -> dict[str, Any]:
        try:
            parsed_id = int(str(api_id).strip())
        except ValueError as exc:
            raise PlatformPermissionError("Telegram api_id must be a positive integer.") from exc
        clean_hash = api_hash.strip()
        if parsed_id <= 0 or len(clean_hash) < 16:
            raise PlatformPermissionError("Provide valid Telegram api_id and api_hash from https://my.telegram.org.")
        self._credentials.set(
            self._config_key(owner_id),
            json.dumps({"api_id": parsed_id, "api_hash": clean_hash}),
        )
        return self.get_app_config(owner_id)

    def _start_recv_thread(self) -> None:
        with self._lock:
            if self._recv_thread is not None and self._recv_thread.is_alive():
                return
            self._recv_stop.clear()
            self._recv_thread = threading.Thread(
                target=self._receive_loop,
                name="marda-tdlib-recv",
                daemon=True,
            )
            self._recv_thread.start()

    def _receive_loop(self) -> None:
        while not self._recv_stop.is_set():
            try:
                bridge = self._bridge
                if bridge is None:
                    self._recv_stop.wait(0.2)
                    continue
                ev = bridge.td_receive(0.35)
                if not ev:
                    continue
                self._dispatch_td_event(ev)
            except Exception:
                self._recv_stop.wait(0.1)

    def _dispatch_td_event(self, ev: dict[str, Any]) -> None:
        extra = ev.get("@extra")
        if isinstance(extra, str):
            with self._lock:
                pending = self._pending_rpc.pop(extra, None)
            if pending is not None:
                done_ev, box = pending
                box["response"] = ev
                done_ev.set()

        ev_type = str(ev.get("@type") or "")
        client_id = int(ev.get("@client_id") or 0)
        with self._lock:
            owner_id = self._client_to_owner.get(client_id)
            st = self._clients.get(owner_id) if owner_id else None

        if ev_type == "updateAuthorizationState" and owner_id and st is not None:
            auth_obj = ev.get("authorization_state") or {}
            atype = str(auth_obj.get("@type") or "")
            with self._lock:
                st["auth_state"] = atype
                st["last_error"] = ""
                if atype == "authorizationStateWaitPassword":
                    st["password_hint"] = str(auth_obj.get("password_hint") or "")
                if atype == "authorizationStateWaitOtherDeviceConfirmation":
                    link = str(auth_obj.get("link") or "")
                    st["qr_url"] = link
                    st["qr_image_data_url"] = _render_qr_data_url(link) if link else ""
                if atype in {"authorizationStateClosed", "authorizationStateClosing", "authorizationStateLoggingOut"}:
                    if atype == "authorizationStateClosed":
                        st["user_profile"] = None
                        st["qr_url"] = ""
                        st["qr_image_data_url"] = ""
                st["auth_event"].set()

            if atype == "authorizationStateWaitTdlibParameters":
                self._send_tdlib_parameters(owner_id, client_id)
            elif atype == "authorizationStateReady":
                threading.Thread(
                    target=self._hydrate_ready_profile,
                    args=(owner_id,),
                    daemon=True,
                ).start()
            return

        if ev_type == "updateMessageSendSucceeded":
            old_id = int(ev.get("old_message_id") or 0)
            msg = ev.get("message") or {}
            result_obj = {"status": "sent", "message": msg}
            with self._lock:
                pending_send = self._pending_sends.pop((client_id, old_id), None)
                if pending_send is None and old_id:
                    if len(self._recent_send_results) > 200:
                        self._recent_send_results.clear()
                    self._recent_send_results[(client_id, old_id)] = result_obj
            if pending_send is not None:
                sev, sbox = pending_send
                sbox["result"] = result_obj
                sev.set()
            return

        if ev_type == "updateMessageSendFailed":
            old_id = int(ev.get("old_message_id") or 0)
            err = ev.get("error") or {}
            result_obj = {
                "status": "failed",
                "error": str(err.get("message") or "Telegram rejected sending message."),
            }
            with self._lock:
                pending_send = self._pending_sends.pop((client_id, old_id), None)
                if pending_send is None and old_id:
                    if len(self._recent_send_results) > 200:
                        self._recent_send_results.clear()
                    self._recent_send_results[(client_id, old_id)] = result_obj
            if pending_send is not None:
                sev, sbox = pending_send
                sbox["result"] = result_obj
                sev.set()
            return

        if ev_type == "updateNewMessage" and owner_id and st is not None and self._on_new_message is not None:
            if st.get("auth_state") == "authorizationStateReady":
                msg = ev.get("message") or {}
                if isinstance(msg, dict) and msg.get("id"):
                    threading.Thread(
                        target=self._handle_new_message_async,
                        args=(owner_id, msg),
                        daemon=True,
                    ).start()

    def _send_tdlib_parameters(self, owner_id: str, client_id: int) -> None:
        try:
            api_id, api_hash = self._load_app_creds(owner_id)
            db_key = self._get_or_create_db_key(owner_id)
            base_dir = self._owner_tdlib_dir(owner_id)
            db_dir = base_dir / "db"
            files_dir = base_dir / "files"
            db_dir.mkdir(parents=True, exist_ok=True)
            files_dir.mkdir(parents=True, exist_ok=True)
            bridge = self._get_bridge()
            bridge.td_send(
                client_id,
                {
                    "@type": "setTdlibParameters",
                    "use_test_dc": False,
                    "database_directory": str(db_dir),
                    "files_directory": str(files_dir),
                    "database_encryption_key": db_key,
                    "use_file_database": True,
                    "use_chat_info_database": True,
                    "use_message_database": True,
                    "use_secret_chats": False,
                    "api_id": api_id,
                    "api_hash": api_hash,
                    "system_language_code": "en",
                    "device_model": "MARDA Local Desktop",
                    "system_version": "Windows",
                    "application_version": "MARDA-TDLib-F1",
                },
            )
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                st = self._clients.get(owner_id)
                if st is not None:
                    st["last_error"] = str(exc)
                    st["auth_event"].set()

    def _hydrate_ready_profile(self, owner_id: str) -> None:
        try:
            me = self._request(owner_id, {"@type": "getMe"}, timeout=10.0)
            profile = _extract_user_profile(me)
            with self._lock:
                st = self._clients.get(owner_id)
                if st is not None:
                    st["user_profile"] = profile
            if self._on_auth_ready is not None:
                self._on_auth_ready(owner_id, profile)
        except Exception:
            pass

    def _handle_new_message_async(self, owner_id: str, msg: dict[str, Any]) -> None:
        try:
            item = self._normalize_message(owner_id, msg, include_reply_context=False)
            if item is not None and self._on_new_message is not None:
                self._on_new_message(owner_id, item)
        except Exception:
            pass

    def _ensure_client(self, owner_id: str) -> dict[str, Any]:
        self._load_app_creds(owner_id)
        bridge = self._get_bridge()
        self._start_recv_thread()
        with self._lock:
            st = self._clients.get(owner_id)
            if st is not None and st.get("auth_state") not in {"authorizationStateClosed", "authorizationStateClosing"}:
                return st
            cid = bridge.td_create_client_id()
            st = {
                "client_id": cid,
                "auth_state": "authorizationStateInitializing",
                "password_hint": "",
                "qr_url": "",
                "qr_image_data_url": "",
                "user_profile": None,
                "last_error": "",
                "auth_event": threading.Event(),
            }
            self._clients[owner_id] = st
            self._client_to_owner[cid] = owner_id
        # Trigger initial updateAuthorizationState
        bridge.td_send(cid, {"@type": "getAuthorizationState"})
        return st

    def _request(
        self,
        owner_id: str,
        payload: dict[str, Any],
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        with self._lock:
            st = self._clients.get(owner_id)
        if st is None or st.get("auth_state") == "authorizationStateClosed":
            st = self._ensure_client(owner_id)
        bridge = self._get_bridge()
        extra = uuid4().hex
        done_ev = threading.Event()
        box: dict[str, Any] = {}
        with self._lock:
            self._pending_rpc[extra] = (done_ev, box)
        req = dict(payload)
        req["@extra"] = extra
        bridge.td_send(int(st["client_id"]), req)
        if not done_ev.wait(timeout=timeout):
            with self._lock:
                self._pending_rpc.pop(extra, None)
            raise PlatformAdapterError(f"TDLib request '{payload.get('@type')}' timed out.")
        res = box.get("response") or {}
        if res.get("@type") == "error":
            code = int(res.get("code") or 0)
            msg = str(res.get("message") or "TDLib error.")
            if code in (401, 403) or "UNAUTHORIZED" in msg.upper():
                raise PlatformAuthError(msg)
            raise PlatformAdapterError(msg)
        return res

    def _wait_for_auth_state(
        self,
        owner_id: str,
        targets: set[str],
        *,
        timeout: float = 8.0,
    ) -> str:
        deadline = threading.Event()
        import time as _t

        end = _t.monotonic() + timeout
        while True:
            with self._lock:
                st = self._clients.get(owner_id)
                if st is None:
                    return "authorizationStateClosed"
                cur = str(st.get("auth_state") or "")
                if cur in targets:
                    return cur
                err = str(st.get("last_error") or "")
                if err:
                    raise PlatformAdapterError(err)
                ev = st["auth_event"]
                ev.clear()
            rem = end - _t.monotonic()
            if rem <= 0:
                return cur
            ev.wait(timeout=min(rem, 0.25))
            deadline.wait(0.0)

    def _require_ready(self, owner_id: str) -> dict[str, Any]:
        st = self._ensure_client(owner_id)
        if st.get("auth_state") != "authorizationStateReady":
            state_now = self._wait_for_auth_state(
                owner_id,
                {"authorizationStateReady", "authorizationStateWaitPhoneNumber", "authorizationStateWaitCode", "authorizationStateWaitPassword"},
                timeout=4.0,
            )
            if state_now != "authorizationStateReady":
                raise PlatformAuthError(f"Telegram Personal Account is not authenticated (state={state_now}).")
        return self._clients[owner_id]

    # ------------------------------------------------------------------
    # Authorization State & Login Flows (Phone + OTP + 2FA + QR)
    # ------------------------------------------------------------------

    def get_auth_state(self, owner_id: str) -> dict[str, Any]:
        cfg = self.get_app_config(owner_id)
        with self._lock:
            st = self._clients.get(owner_id)
            if st is None:
                return {
                    **cfg,
                    "auth_state": "authorizationStateUnstarted",
                    "authorized": False,
                    "user": None,
                    "password_hint": "",
                    "qr_url": "",
                    "qr_image_data_url": "",
                    "last_error": self._bridge_error,
                }
            snapshot = {
                **cfg,
                "auth_state": st.get("auth_state"),
                "authorized": st.get("auth_state") == "authorizationStateReady",
                "user": st.get("user_profile"),
                "password_hint": st.get("password_hint") or "",
                "qr_url": st.get("qr_url") or "",
                "qr_image_data_url": st.get("qr_image_data_url") or "",
                "last_error": st.get("last_error") or "",
            }
        if snapshot["authorized"] and snapshot["user"] is None:
            try:
                snapshot["user"] = self.verify_session(owner_id)
            except Exception:
                pass
        return snapshot

    def start_phone_login(self, owner_id: str, phone_number: str) -> dict[str, Any]:
        clean_phone = phone_number.strip()
        if len(clean_phone) < 7:
            raise PlatformPermissionError("Enter a valid international phone number (e.g. +491701234567).")
        self._ensure_client(owner_id)
        state = self._wait_for_auth_state(
            owner_id,
            {
                "authorizationStateWaitPhoneNumber",
                "authorizationStateWaitCode",
                "authorizationStateWaitPassword",
                "authorizationStateReady",
                "authorizationStateWaitOtherDeviceConfirmation",
            },
            timeout=10.0,
        )
        if state == "authorizationStateReady":
            prof = self.verify_session(owner_id)
            return {"login_id": f"tdlib-{owner_id}", "status": "authorized", "profile": prof}
        if state not in {"authorizationStateWaitPhoneNumber", "authorizationStateWaitOtherDeviceConfirmation"}:
            return {"login_id": f"tdlib-{owner_id}", "status": state}

        self._request(
            owner_id,
            {
                "@type": "setAuthenticationPhoneNumber",
                "phone_number": clean_phone,
                "settings": {"@type": "phoneNumberAuthenticationSettings", "allow_flash_call": False, "is_current_phone_number": False},
            },
            timeout=20.0,
        )
        next_state = self._wait_for_auth_state(
            owner_id,
            {"authorizationStateWaitCode", "authorizationStateWaitPassword", "authorizationStateReady"},
            timeout=10.0,
        )
        if next_state == "authorizationStateReady":
            return {"login_id": f"tdlib-{owner_id}", "status": "authorized", "profile": self.verify_session(owner_id)}
        return {"login_id": f"tdlib-{owner_id}", "status": "code_sent", "auth_state": next_state}

    def verify_phone_login(
        self,
        owner_id: str,
        *,
        code: str,
        password: str = "",
        login_id: str = "",
    ) -> dict[str, Any]:
        clean_code = code.strip()
        if not clean_code:
            raise PlatformPermissionError("Verification code is required.")
        self._ensure_client(owner_id)
        self._request(
            owner_id,
            {"@type": "checkAuthenticationCode", "code": clean_code},
            timeout=20.0,
        )
        next_state = self._wait_for_auth_state(
            owner_id,
            {"authorizationStateReady", "authorizationStateWaitPassword"},
            timeout=10.0,
        )
        if next_state == "authorizationStateWaitPassword":
            if password:
                return self.submit_2fa_password(owner_id, password=password, login_id=login_id)
            st = self.get_auth_state(owner_id)
            return {
                "login_id": login_id or f"tdlib-{owner_id}",
                "status": "password_required",
                "password_hint": st.get("password_hint") or "",
            }
        if next_state == "authorizationStateReady":
            return {
                "login_id": login_id or f"tdlib-{owner_id}",
                "status": "authorized",
                "profile": self.verify_session(owner_id),
            }
        raise PlatformAuthError(f"Unexpected TDLib state after verification code: {next_state}")

    def submit_2fa_password(
        self,
        owner_id: str,
        *,
        password: str,
        login_id: str = "",
    ) -> dict[str, Any]:
        if not password:
            raise PlatformPermissionError("Two-step verification password is required.")
        self._ensure_client(owner_id)
        self._request(
            owner_id,
            {"@type": "checkAuthenticationPassword", "password": password},
            timeout=20.0,
        )
        next_state = self._wait_for_auth_state(owner_id, {"authorizationStateReady"}, timeout=10.0)
        if next_state != "authorizationStateReady":
            raise PlatformAuthError("Telegram 2FA password verification did not complete.")
        return {
            "login_id": login_id or f"tdlib-{owner_id}",
            "status": "authorized",
            "profile": self.verify_session(owner_id),
        }

    def start_qr_login(self, owner_id: str) -> dict[str, Any]:
        self._ensure_client(owner_id)
        state = self._wait_for_auth_state(
            owner_id,
            {
                "authorizationStateWaitPhoneNumber",
                "authorizationStateWaitOtherDeviceConfirmation",
                "authorizationStateReady",
            },
            timeout=10.0,
        )
        if state == "authorizationStateReady":
            return {
                "login_id": f"tdlib-{owner_id}",
                "status": "authorized",
                "profile": self.verify_session(owner_id),
                "qr_url": "",
                "qr_image_data_url": "",
            }
        if state != "authorizationStateWaitOtherDeviceConfirmation":
            self._request(
                owner_id,
                {"@type": "requestQrCodeAuthentication", "other_user_ids": []},
                timeout=15.0,
            )
            state = self._wait_for_auth_state(
                owner_id,
                {"authorizationStateWaitOtherDeviceConfirmation", "authorizationStateReady"},
                timeout=10.0,
            )
        st = self.get_auth_state(owner_id)
        return {
            "login_id": f"tdlib-{owner_id}",
            "status": "authorized" if state == "authorizationStateReady" else "waiting_scan",
            "qr_url": st.get("qr_url") or "",
            "qr_image_data_url": st.get("qr_image_data_url") or "",
            "profile": st.get("user"),
        }

    def poll_qr_login(self, owner_id: str, login_id: str = "") -> dict[str, Any]:
        st = self.get_auth_state(owner_id)
        cur = str(st.get("auth_state") or "")
        if cur == "authorizationStateReady":
            prof = st.get("user") or self.verify_session(owner_id)
            return {"login_id": login_id or f"tdlib-{owner_id}", "status": "authorized", "profile": prof}
        if cur == "authorizationStateWaitPassword":
            return {
                "login_id": login_id or f"tdlib-{owner_id}",
                "status": "password_required",
                "password_hint": st.get("password_hint") or "",
            }
        if cur in {"authorizationStateClosed", "authorizationStateClosing", "authorizationStateUnstarted"}:
            return {"login_id": login_id or f"tdlib-{owner_id}", "status": "expired", "error": "TDLib QR session closed."}
        return {
            "login_id": login_id or f"tdlib-{owner_id}",
            "status": "waiting_scan",
            "auth_state": cur,
            "qr_url": st.get("qr_url") or "",
            "qr_image_data_url": st.get("qr_image_data_url") or "",
        }

    def recover_session(self, owner_id: str) -> dict[str, Any] | None:
        cfg = self.get_app_config(owner_id)
        if not cfg.get("configured"):
            return None
        db_dir = self._owner_tdlib_dir(owner_id) / "db"
        has_db_key = bool(self._credentials.get(self._db_key_cred_name(owner_id)))
        if not has_db_key or not db_dir.exists():
            return None
        if not any(db_dir.iterdir()):
            return None
        try:
            self._ensure_client(owner_id)
            state = self._wait_for_auth_state(
                owner_id,
                {"authorizationStateReady", "authorizationStateWaitPhoneNumber", "authorizationStateWaitCode", "authorizationStateClosed"},
                timeout=8.0,
            )
            if state == "authorizationStateReady":
                return self.verify_session(owner_id)
        except Exception:
            return None
        return None

    def logout(self, owner_id: str) -> bool:
        cid: int | None = None
        with self._lock:
            st = self._clients.get(owner_id)
            if st is not None:
                cid = int(st["client_id"])
        logged_out = False
        if cid is not None:
            try:
                self._request(owner_id, {"@type": "logOut"}, timeout=10.0)
                self._wait_for_auth_state(owner_id, {"authorizationStateClosed"}, timeout=6.0)
                logged_out = True
            except Exception:
                try:
                    self._get_bridge().td_send(cid, {"@type": "close"})
                except Exception:
                    pass
            with self._lock:
                self._clients.pop(owner_id, None)
                self._client_to_owner.pop(cid, None)
        base_dir = self._owner_tdlib_dir(owner_id)
        if base_dir.exists():
            shutil.rmtree(base_dir, ignore_errors=True)
        self._credentials.delete(self._db_key_cred_name(owner_id))
        return logged_out or True

    def shutdown(self) -> None:
        with self._lock:
            items = list(self._clients.items())
            self._clients.clear()
            self._client_to_owner.clear()
        for _owner, st in items:
            try:
                if self._bridge is not None:
                    self._bridge.td_send(int(st["client_id"]), {"@type": "close"})
            except Exception:
                pass
        self._recv_stop.set()

    # ------------------------------------------------------------------
    # Real Personal Account Operations via Official TDLib
    # ------------------------------------------------------------------

    def verify_session(self, owner_id: str) -> dict[str, Any]:
        self._require_ready(owner_id)
        me = self._request(owner_id, {"@type": "getMe"}, timeout=10.0)
        profile = _extract_user_profile(me)
        with self._lock:
            st = self._clients.get(owner_id)
            if st is not None:
                st["user_profile"] = profile
        return profile

    def _chat_kind_and_url(self, owner_id: str, chat: dict[str, Any]) -> tuple[str, str]:
        ctype = chat.get("type") or {}
        tname = str(ctype.get("@type") or "")
        if tname in {"chatTypePrivate", "chatTypeSecret"}:
            return "private", ""
        if tname == "chatTypeBasicGroup":
            return "group", ""
        if tname == "chatTypeSupergroup":
            is_chan = bool(ctype.get("is_channel", False))
            uname = ""
            sg_id = ctype.get("supergroup_id")
            if sg_id:
                try:
                    sg = self._request(owner_id, {"@type": "getSupergroup", "supergroup_id": int(sg_id)}, timeout=6.0)
                    is_chan = bool(sg.get("is_channel", is_chan))
                    usernames = sg.get("usernames") or {}
                    active = usernames.get("active_usernames") or []
                    uname = str(usernames.get("editable_username") or (active[0] if active else "") or "").lstrip("@")
                except Exception:
                    pass
            return ("channel" if is_chan else "supergroup"), uname
        return "private", ""

    def list_chats(
        self,
        owner_id: str,
        *,
        chat_type: str | None = None,
        unread_only: bool = False,
        search: str = "",
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        self._require_ready(owner_id)
        capped = max(1, min(int(limit), 100))
        try:
            self._request(
                owner_id,
                {"@type": "loadChats", "chat_list": {"@type": "chatListMain"}, "limit": capped},
                timeout=10.0,
            )
        except PlatformAdapterError:
            pass

        if search.strip():
            chats_res = self._request(
                owner_id,
                {"@type": "searchChats", "query": search.strip(), "limit": capped},
                timeout=10.0,
            )
        else:
            chats_res = self._request(
                owner_id,
                {"@type": "getChats", "chat_list": {"@type": "chatListMain"}, "limit": capped},
                timeout=10.0,
            )

        results: list[dict[str, Any]] = []
        wanted_type = (chat_type or "").strip().lower()
        q_lower = search.strip().lower()
        for raw_cid in chats_res.get("chat_ids") or []:
            try:
                chat = self._request(owner_id, {"@type": "getChat", "chat_id": int(raw_cid)}, timeout=8.0)
            except PlatformAdapterError:
                continue
            kind, uname = self._chat_kind_and_url(owner_id, chat)
            if wanted_type and wanted_type != "all":
                if wanted_type == "group" and kind not in {"group", "supergroup"}:
                    continue
                if wanted_type != "group" and kind != wanted_type:
                    continue
            unread_cnt = int(chat.get("unread_count") or 0)
            marked_unread = bool(chat.get("is_marked_as_unread", False))
            if unread_only and unread_cnt == 0 and not marked_unread:
                continue
            title = str(chat.get("title") or "Telegram Chat")
            if q_lower and q_lower not in title.lower() and q_lower not in uname.lower():
                continue
            last_msg = chat.get("last_message") or {}
            preview_txt, _media = _extract_message_content(last_msg)
            last_ts = last_msg.get("date")
            last_at = (
                datetime.fromtimestamp(int(last_ts), tz=timezone.utc).isoformat()
                if last_ts
                else None
            )
            results.append(
                {
                    "chat_id": str(chat.get("id") or raw_cid),
                    "title": title,
                    "chat_type": kind,
                    "username": f"@{uname}" if uname else "",
                    "unread_count": unread_cnt,
                    "unread_mention_count": int(chat.get("unread_mention_count") or 0),
                    "is_marked_as_unread": marked_unread,
                    "last_message_preview": preview_txt[:180],
                    "last_message_at": last_at,
                    "original_url": f"https://t.me/{uname}" if uname else "",
                }
            )
        return results

    def _resolve_sender(self, owner_id: str, sender_id: dict[str, Any] | None, fallback_title: str) -> tuple[str, str, str]:
        if not isinstance(sender_id, dict):
            return "", fallback_title, ""
        stype = str(sender_id.get("@type") or "")
        if stype == "messageSenderUser":
            uid = sender_id.get("user_id")
            if uid:
                try:
                    u = self._request(owner_id, {"@type": "getUser", "user_id": int(uid)}, timeout=6.0)
                    p = _extract_user_profile(u)
                    return str(uid), p["display_name"], p["username"]
                except Exception:
                    return str(uid), f"User {uid}", str(uid)
        if stype == "messageSenderChat":
            cid = sender_id.get("chat_id")
            if cid:
                try:
                    ch = self._request(owner_id, {"@type": "getChat", "chat_id": int(cid)}, timeout=6.0)
                    return str(cid), str(ch.get("title") or fallback_title), str(cid)
                except Exception:
                    return str(cid), fallback_title, str(cid)
        return "", fallback_title, ""

    def _normalize_message(
        self,
        owner_id: str,
        msg: dict[str, Any],
        *,
        chat: dict[str, Any] | None = None,
        kind: str = "",
        uname: str = "",
        include_reply_context: bool = True,
    ) -> dict[str, Any] | None:
        mid = int(msg.get("id") or 0)
        chat_id = str(msg.get("chat_id") or (chat.get("id") if chat else "") or "")
        if mid <= 0 or not chat_id:
            return None
        if chat is None:
            try:
                chat = self._request(owner_id, {"@type": "getChat", "chat_id": int(chat_id)}, timeout=6.0)
            except Exception:
                chat = {"id": int(chat_id), "title": f"Chat {chat_id}", "type": {"@type": "chatTypePrivate"}}
        if not kind:
            kind, uname = self._chat_kind_and_url(owner_id, chat)

        text, media_meta = _extract_message_content(msg)
        if not text:
            return None
        chat_title = str(chat.get("title") or "Telegram Chat")
        is_outgoing = bool(msg.get("is_outgoing", False))
        s_ext_id, s_name, s_handle = self._resolve_sender(owner_id, msg.get("sender_id"), chat_title)

        reply_excerpt = f"Chat: {chat_title}"
        reply_to_id: str | None = None
        reply_to = msg.get("reply_to") or {}
        if isinstance(reply_to, dict) and reply_to.get("@type") == "messageReplyToMessage":
            rmid = int(reply_to.get("message_id") or 0)
            if rmid > 0:
                reply_to_id = str(rmid)
                if include_reply_context:
                    try:
                        ref_msg = self._request(
                            owner_id,
                            {"@type": "getMessage", "chat_id": int(reply_to.get("chat_id") or chat_id), "message_id": rmid},
                            timeout=5.0,
                        )
                        ref_txt, _ = _extract_message_content(ref_msg)
                        if ref_txt:
                            reply_excerpt = f"Reply to: {ref_txt[:180]}"
                    except Exception:
                        pass

        ts = msg.get("date")
        received_at = (
            datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
            if ts
            else datetime.now(timezone.utc).isoformat()
        )
        msg_server_num = mid >> 20 if mid >= (1 << 20) else mid
        orig_url = f"https://t.me/{uname}/{msg_server_num}" if uname else ""
        last_read_id = int(chat.get("last_read_inbox_message_id") or 0)
        unread_cnt = int(chat.get("unread_count") or 0)
        is_read = is_outgoing or unread_cnt == 0 or (last_read_id > 0 and mid <= last_read_id)
        item_type = "direct_message" if kind == "private" else ("reply" if reply_to_id else "comment")
        conv_type = (
            "direct_message"
            if kind == "private"
            else ("channel_post" if kind == "channel" else "group_discussion")
        )
        return {
            "item_type": item_type,
            "conversation_type": conv_type,
            "chat_type": kind,
            "chat_id": chat_id,
            "chat_title": chat_title,
            "message_id": str(mid),
            "reply_to_message_id": reply_to_id,
            "external_id": f"td:{chat_id}:{mid}",
            "external_thread_id": f"tg_user:chat:{chat_id}",
            "related_post_id": chat_id,
            "related_post_excerpt": reply_excerpt,
            "sender_external_id": s_ext_id or chat_id,
            "sender_name": s_name,
            "sender_handle": s_handle,
            "body": text,
            "received_at": received_at,
            "original_url": orig_url,
            "is_read": bool(is_read),
            "is_outgoing": is_outgoing,
            "media_metadata": media_meta,
            "extra_metadata": {
                "tdlib_chat_id": chat_id,
                "tdlib_message_id": str(mid),
                "chat_type": kind,
                "is_outgoing": is_outgoing,
                "reply_to_message_id": reply_to_id or "",
                "media_metadata": media_meta,
            },
        }

    def get_chat_history(
        self,
        owner_id: str,
        chat_id: int | str,
        *,
        limit: int = 30,
        from_message_id: int = 0,
    ) -> dict[str, Any]:
        self._require_ready(owner_id)
        cid = int(chat_id)
        chat = self._request(owner_id, {"@type": "getChat", "chat_id": cid}, timeout=10.0)
        kind, uname = self._chat_kind_and_url(owner_id, chat)
        hist = self._request(
            owner_id,
            {
                "@type": "getChatHistory",
                "chat_id": cid,
                "from_message_id": int(from_message_id),
                "offset": 0,
                "limit": max(1, min(int(limit), 100)),
                "only_local": False,
            },
            timeout=15.0,
        )
        messages: list[dict[str, Any]] = []
        for raw_msg in hist.get("messages") or []:
            norm = self._normalize_message(owner_id, raw_msg, chat=chat, kind=kind, uname=uname)
            if norm is not None:
                messages.append(norm)
        messages.sort(key=lambda m: str(m.get("received_at") or ""))
        return {
            "chat_id": str(cid),
            "title": str(chat.get("title") or ""),
            "chat_type": kind,
            "username": f"@{uname}" if uname else "",
            "unread_count": int(chat.get("unread_count") or 0),
            "messages": messages,
        }

    def search_messages(
        self,
        owner_id: str,
        query: str = "",
        *,
        chat_id: int | str | None = None,
        contact_or_chat: str = "",
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        self._require_ready(owner_id)
        capped = max(1, min(int(limit), 50))
        target_chat_ids: list[int] = []
        if chat_id is not None and str(chat_id).strip():
            target_chat_ids = [int(chat_id)]
        elif contact_or_chat.strip():
            matched = self.list_chats(owner_id, search=contact_or_chat.strip(), limit=5)
            target_chat_ids = [int(c["chat_id"]) for c in matched]

        found_raw: list[dict[str, Any]] = []
        if target_chat_ids:
            for cid in target_chat_ids[:5]:
                res = self._request(
                    owner_id,
                    {
                        "@type": "searchChatMessages",
                        "chat_id": cid,
                        "query": query.strip(),
                        "from_message_id": 0,
                        "offset": 0,
                        "limit": capped,
                    },
                    timeout=15.0,
                )
                found_raw.extend(res.get("messages") or [])
        else:
            res = self._request(
                owner_id,
                {
                    "@type": "searchMessages",
                    "query": query.strip(),
                    "offset": "",
                    "limit": capped,
                },
                timeout=15.0,
            )
            found_raw.extend(res.get("messages") or [])

        normalized: list[dict[str, Any]] = []
        for raw_msg in found_raw[:capped]:
            norm = self._normalize_message(owner_id, raw_msg)
            if norm is not None:
                normalized.append(norm)
        return normalized

    def sync_dialogs_and_messages(
        self,
        owner_id: str,
        *,
        dialog_limit: int = 20,
        messages_per_dialog: int = 6,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        profile = self.verify_session(owner_id)
        chats = self.list_chats(owner_id, limit=dialog_limit)
        items: list[dict[str, Any]] = []
        for ch in chats:
            try:
                hist = self.get_chat_history(owner_id, ch["chat_id"], limit=messages_per_dialog)
                items.extend(hist["messages"])
            except PlatformAdapterError:
                continue
        return profile, items

    def send_message(
        self,
        owner_id: str,
        *,
        chat_id: int | str,
        text: str,
        reply_to_message_id: int | str | None = None,
    ) -> dict[str, Any]:
        st = self._require_ready(owner_id)
        cid = int(chat_id)
        req: dict[str, Any] = {
            "@type": "sendMessage",
            "chat_id": cid,
            "input_message_content": {
                "@type": "inputMessageText",
                "text": {"@type": "formattedText", "text": text},
            },
        }
        if reply_to_message_id is not None and str(reply_to_message_id).strip().isdigit():
            rid = int(reply_to_message_id)
            if rid > 0:
                req["reply_to"] = {"@type": "messageReplyToMessage", "message_id": rid}

        sent_msg = self._request(owner_id, req, timeout=20.0)
        temp_id = int(sent_msg.get("id") or 0)
        send_ev = threading.Event()
        send_box: dict[str, Any] = {}
        client_int = int(st["client_id"])
        if temp_id:
            with self._lock:
                early = self._recent_send_results.pop((client_int, temp_id), None)
                if early is not None:
                    send_box["result"] = early
                else:
                    self._pending_sends[(client_int, temp_id)] = (send_ev, send_box)
            if early is None and not send_ev.wait(timeout=4.0):
                with self._lock:
                    self._pending_sends.pop((client_int, temp_id), None)

        res_info = send_box.get("result") or {}
        if res_info.get("status") == "failed":
            raise PlatformAdapterError(str(res_info.get("error") or "Telegram rejected message."))

        final_msg = res_info.get("message") or sent_msg
        final_id = int(final_msg.get("id") or temp_id or 0)
        delivery_state = "sent" if res_info.get("status") == "sent" else "submitted"
        return {
            "external_reply_id": f"td:{cid}:{final_id}",
            "message_id": str(final_id),
            "temporary_message_id": str(temp_id),
            "chat_id": str(cid),
            "delivery_state": delivery_state,
            "verified": bool(res_info.get("status") == "sent"),
        }

    def edit_message(
        self,
        owner_id: str,
        *,
        chat_id: int | str,
        message_id: int | str,
        text: str,
    ) -> dict[str, Any]:
        self._require_ready(owner_id)
        cid = int(chat_id)
        mid = int(message_id)
        self._request(
            owner_id,
            {
                "@type": "editMessageText",
                "chat_id": cid,
                "message_id": mid,
                "input_message_content": {
                    "@type": "inputMessageText",
                    "text": {"@type": "formattedText", "text": text},
                },
            },
            timeout=15.0,
        )
        return {"edited": True, "chat_id": str(cid), "message_id": str(mid)}

    def delete_messages(
        self,
        owner_id: str,
        *,
        chat_id: int | str,
        message_ids: list[int | str],
        revoke: bool = True,
    ) -> dict[str, Any]:
        self._require_ready(owner_id)
        cid = int(chat_id)
        mids = [int(m) for m in message_ids if str(m).strip()]
        if not mids:
            raise PlatformPermissionError("At least one message_id is required to delete.")
        self._request(
            owner_id,
            {
                "@type": "deleteMessages",
                "chat_id": cid,
                "message_ids": mids,
                "revoke": bool(revoke),
            },
            timeout=15.0,
        )
        return {"deleted": True, "chat_id": str(cid), "message_ids": [str(m) for m in mids]}
