from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from backend.core.subprocess_utils import hidden_subprocess_kwargs
from backend.database.connection import DatabaseService

logger = logging.getLogger(__name__)

_BRIDGE_PATH = Path(__file__).resolve().with_name("win_notifications_bridge.ps1")
BridgeRunner = Callable[[str, dict[str, Any]], dict[str, Any]]


def _default_bridge_runner(action: str, params: dict[str, Any]) -> dict[str, Any]:
    if os.name != "nt":
        return {
            "supported": False,
            "access_status": "unsupported",
            "notifications": [],
            "error": "Windows UserNotificationListener is only supported on Windows.",
        }
    if not _BRIDGE_PATH.is_file():
        return {
            "supported": False,
            "access_status": "error",
            "notifications": [],
            "error": "Missing Windows notification bridge script.",
        }
    cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(_BRIDGE_PATH),
        "-Action",
        action,
    ]
    if params.get("notification_id") is not None:
        cmd.extend(["-NotificationId", str(int(params["notification_id"]))])
    if params.get("title"):
        cmd.extend(["-Title", str(params["title"])[:200]])
    if params.get("body"):
        cmd.extend(["-Body", str(params["body"])[:500]])

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10.0, **hidden_subprocess_kwargs())
    raw = (proc.stdout or "").strip()
    if not raw:
        err = (proc.stderr or "").strip() or f"Bridge exited with code {proc.returncode}"
        raise RuntimeError(err)
    last_line = raw.splitlines()[-1].strip()
    return json.loads(last_line)


def compute_notification_fingerprint(app_id: str, app_name: str, title: str, body: str, received_at: str) -> str:
    # Minute-bucketed received timestamp + normalized app/title/body catches duplicates across restarts/re-emits.
    minute_bucket = (received_at or "")[:16]
    source_norm = (app_id or app_name or "").strip().lower()
    title_norm = " ".join((title or "").strip().lower().split())
    body_norm = " ".join((body or "").strip().lower().split())
    payload = f"{source_norm}|{title_norm}|{body_norm}|{minute_bucket}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class WindowsNotificationListenerService:
    """Native Windows notification acquisition via UserNotificationListener bridge with durable state & backoff."""

    def __init__(
        self,
        database: DatabaseService,
        notifications: Any,
        *,
        bridge_runner: BridgeRunner | None = None,
        retry_base_seconds: float = 30.0,
        max_backoff_seconds: float = 300.0,
    ) -> None:
        self._db = database
        self._notifications = notifications
        self._bridge = bridge_runner or _default_bridge_runner
        self._retry_base = max(5.0, float(retry_base_seconds))
        self._max_backoff = max(self._retry_base, float(max_backoff_seconds))

    def _ensure_state(self, owner_id: str) -> dict[str, Any]:
        with self._db.connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO notification_listener_state (owner_id, enabled, access_status, os_supported)
                VALUES (?, 1, 'unknown', ?)
                """,
                (owner_id, 1 if os.name == "nt" else 0),
            )
            row = connection.execute(
                "SELECT * FROM notification_listener_state WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
        res = dict(row)
        res["enabled"] = bool(res["enabled"])
        res["os_supported"] = bool(res["os_supported"])
        return res

    def _save_state(
        self,
        owner_id: str,
        *,
        access_status: str | None = None,
        os_supported: bool | None = None,
        last_poll_at: str | None = None,
        last_success_at: str | None = None,
        last_error: str | None = None,
        consecutive_errors: int | None = None,
        retry_after: str | None = "",
        acquired_delta: int = 0,
    ) -> dict[str, Any]:
        self._ensure_state(owner_id)
        sets = ["updated_at = CURRENT_TIMESTAMP"]
        params: list[Any] = []
        if access_status is not None:
            sets.append("access_status = ?")
            params.append(access_status)
        if os_supported is not None:
            sets.append("os_supported = ?")
            params.append(1 if os_supported else 0)
        if last_poll_at is not None:
            sets.append("last_poll_at = ?")
            params.append(last_poll_at)
        if last_success_at is not None:
            sets.append("last_success_at = ?")
            params.append(last_success_at)
        if last_error is not None:
            sets.append("last_error = ?")
            params.append(last_error[:400])
        if consecutive_errors is not None:
            sets.append("consecutive_errors = ?")
            params.append(max(0, int(consecutive_errors)))
        if retry_after != "":
            sets.append("retry_after = ?")
            params.append(retry_after)
        if acquired_delta > 0:
            sets.append("acquired_total = acquired_total + ?")
            params.append(int(acquired_delta))
        params.append(owner_id)
        with self._db.connect() as connection:
            connection.execute(
                f"UPDATE notification_listener_state SET {', '.join(sets)} WHERE owner_id = ?",
                params,
            )
        return self._ensure_state(owner_id)

    def set_enabled(self, owner_id: str, enabled: bool) -> dict[str, Any]:
        self._ensure_state(owner_id)
        with self._db.connect() as connection:
            connection.execute(
                "UPDATE notification_listener_state SET enabled = ?, updated_at = CURRENT_TIMESTAMP WHERE owner_id = ?",
                (1 if enabled else 0, owner_id),
            )
        return self._ensure_state(owner_id)

    def get_status(self, owner_id: str, *, refresh: bool = False) -> dict[str, Any]:
        state = self._ensure_state(owner_id)
        if refresh or state["access_status"] == "unknown":
            try:
                res = self._bridge("status", {})
                state = self._save_state(
                    owner_id,
                    access_status=str(res.get("access_status") or "unknown"),
                    os_supported=bool(res.get("supported", True)),
                    last_error=str(res.get("error") or ""),
                )
            except Exception as exc:  # noqa: BLE001
                state = self._save_state(owner_id, last_error=str(exc))
        return state

    def request_access(self, owner_id: str) -> dict[str, Any]:
        try:
            res = self._bridge("request_access", {})
            return self._save_state(
                owner_id,
                access_status=str(res.get("access_status") or "unknown"),
                os_supported=bool(res.get("supported", True)),
                last_error=str(res.get("error") or ""),
                consecutive_errors=0 if not res.get("error") else 1,
                retry_after=None,
            )
        except Exception as exc:  # noqa: BLE001
            return self._save_state(owner_id, access_status="error", last_error=str(exc))

    def poll_once(
        self,
        owner_id: str,
        *,
        force: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_iso = moment.isoformat()
        state = self._ensure_state(owner_id)

        if not state["enabled"]:
            return {"status": "paused", "acquired": 0, "skipped_duplicates": 0, "state": state}

        if not force and state.get("retry_after"):
            try:
                retry_dt = datetime.fromisoformat(str(state["retry_after"]))
                if moment < retry_dt:
                    return {"status": "backoff", "acquired": 0, "skipped_duplicates": 0, "state": state}
            except ValueError:
                pass

        try:
            res = self._bridge("list", {})
        except Exception as exc:  # noqa: BLE001
            failures = int(state.get("consecutive_errors") or 0) + 1
            delay = min(self._max_backoff, self._retry_base * (2 ** min(failures - 1, 5)))
            retry_at = (moment + timedelta(seconds=delay)).isoformat()
            new_state = self._save_state(
                owner_id,
                access_status="error",
                last_poll_at=now_iso,
                last_error=str(exc),
                consecutive_errors=failures,
                retry_after=retry_at,
            )
            logger.warning("Windows notification listener poll failed: %s", exc)
            return {"status": "error", "acquired": 0, "skipped_duplicates": 0, "error": str(exc), "state": new_state}

        supported = bool(res.get("supported", True))
        access_status = str(res.get("access_status") or "unknown")
        if not supported:
            new_state = self._save_state(
                owner_id,
                access_status="unsupported",
                os_supported=False,
                last_poll_at=now_iso,
                last_error=str(res.get("error") or "Unsupported Windows notification API."),
                retry_after=None,
            )
            return {"status": "unsupported", "acquired": 0, "skipped_duplicates": 0, "state": new_state}

        if access_status != "Allowed":
            new_state = self._save_state(
                owner_id,
                access_status=access_status,
                os_supported=True,
                last_poll_at=now_iso,
                last_error=str(res.get("error") or f"Windows notification access status: {access_status}"),
                retry_after=None,
            )
            return {"status": f"access_{access_status.lower()}", "acquired": 0, "skipped_duplicates": 0, "state": new_state}

        acquired = 0
        duplicates = 0
        raw_items = res.get("notifications") or []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            native_id = str(item.get("native_id") or "").strip()
            app_name = str(item.get("app_name") or "Windows").strip()[:120]
            app_id = str(item.get("app_id") or "").strip()[:200]
            title = str(item.get("title") or app_name or "Notification").strip()[:200]
            body = str(item.get("body") or "").strip()[:2000]
            received_at = str(item.get("received_at") or now_iso).strip()
            metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            fingerprint = compute_notification_fingerprint(app_id, app_name, title, body, received_at)
            event_key = f"win:{native_id}" if native_id else f"winfp:{fingerprint}"

            _, created = self._notifications.publish(
                owner_id,
                source=f"windows:{app_name.lower()}",
                source_app=app_name,
                source_app_id=app_id,
                native_notification_id=native_id,
                title=title,
                body=body,
                received_at=received_at,
                acquired_at=now_iso,
                duplicate_fingerprint=fingerprint,
                metadata=metadata,
                reference_type="windows_notification",
                reference_id=native_id or fingerprint[:16],
                event_key=event_key,
            )
            if created:
                acquired += 1
            else:
                duplicates += 1

        new_state = self._save_state(
            owner_id,
            access_status=access_status,
            os_supported=True,
            last_poll_at=now_iso,
            last_success_at=now_iso,
            last_error="",
            consecutive_errors=0,
            retry_after=None,
            acquired_delta=acquired,
        )
        return {
            "status": "ok",
            "acquired": acquired,
            "skipped_duplicates": duplicates,
            "total_seen": len(raw_items),
            "state": new_state,
        }

    def dismiss_native(self, owner_id: str, native_notification_id: str) -> dict[str, Any]:
        clean = (native_notification_id or "").strip()
        if not clean.isdigit():
            return {"ok": False, "reason": "No numeric Windows notification ID."}
        try:
            res = self._bridge("dismiss", {"notification_id": int(clean)})
            return dict(res)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not dismiss native Windows notification %s: %s", clean, exc)
            return {"ok": False, "error": str(exc)}

    def send_test_toast(self, title: str, body: str) -> dict[str, Any]:
        return dict(self._bridge("send_test", {"title": title, "body": body}))
