from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import httpx

from backend.application.calendar_events import CalendarEventsService
from backend.database.connection import DatabaseService
from backend.security.credential_store import CredentialStore

logger = logging.getLogger(__name__)
_BASE = "https://www.googleapis.com/calendar/v3"


class CalendarProviderError(RuntimeError):
    def __init__(self, message: str, *, auth: bool = False) -> None:
        super().__init__(message)
        self.auth = auth


class GoogleCalendarProvider:
    """Thin Google Calendar REST adapter. Used only after the owner has authorised access."""

    name = "google"

    def __init__(self, access_token: str, *, transport: httpx.BaseTransport | None = None, timeout: float = 20.0) -> None:
        self._token = access_token
        self._transport = transport
        self._timeout = timeout

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            with httpx.Client(transport=self._transport, timeout=self._timeout) as client:
                response = client.request(method, f"{_BASE}{path}", headers={"Authorization": f"Bearer {self._token}"}, **kwargs)
        except httpx.HTTPError as exc:
            raise CalendarProviderError("Could not reach Google Calendar (network error).") from exc
        if response.status_code in (401, 403):
            raise CalendarProviderError("Google Calendar rejected the credentials. Reconnect the calendar.", auth=True)
        if response.status_code >= 400:
            raise CalendarProviderError(f"Google Calendar request failed ({response.status_code}).")
        return response.json() if response.content else {}

    def verify(self) -> str:
        data = self._request("GET", "/calendars/primary")
        return str(data.get("summary") or data.get("id") or "primary")

    def list_events(self, time_min: datetime, time_max: datetime) -> list[dict[str, Any]]:
        data = self._request("GET", "/calendars/primary/events", params={"timeMin": time_min.isoformat(), "timeMax": time_max.isoformat(), "singleEvents": "true", "orderBy": "startTime", "maxResults": "250"})
        events = []
        for item in data.get("items") or []:
            if item.get("status") == "cancelled":
                continue
            start, end = item.get("start") or {}, item.get("end") or {}
            if "dateTime" in start:
                s, e, tz = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00")), datetime.fromisoformat(end["dateTime"].replace("Z", "+00:00")), start.get("timeZone") or "UTC"
            elif "date" in start:
                s = datetime.fromisoformat(start["date"]).replace(tzinfo=timezone.utc)
                e = datetime.fromisoformat(end.get("date", start["date"])).replace(tzinfo=timezone.utc)
                tz = "UTC"
            else:
                continue
            if e <= s:
                e = s + timedelta(hours=1)
            events.append({"external_id": item["id"], "title": item.get("summary") or "(no title)", "description": item.get("description") or "", "starts_at": s, "ends_at": e, "timezone": tz})
        return events

    @staticmethod
    def _body(title: str, description: str, starts: datetime, ends: datetime, tz: str) -> dict[str, Any]:
        return {"summary": title, "description": description, "start": {"dateTime": starts.isoformat(), "timeZone": tz}, "end": {"dateTime": ends.isoformat(), "timeZone": tz}}

    def create_event(self, title: str, description: str, starts: datetime, ends: datetime, tz: str) -> str:
        return str(self._request("POST", "/calendars/primary/events", json=self._body(title, description, starts, ends, tz))["id"])

    def update_event(self, external_id: str, title: str, description: str, starts: datetime, ends: datetime, tz: str) -> None:
        self._request("PUT", f"/calendars/primary/events/{external_id}", json=self._body(title, description, starts, ends, tz))


class CalendarSyncService:
    def __init__(self, database: DatabaseService, events: CalendarEventsService, credentials: CredentialStore, *, transport: httpx.BaseTransport | None = None) -> None:
        self._db, self._events, self._credentials, self._transport = database, events, credentials, transport

    @staticmethod
    def _cred_key(owner_id: str) -> str:
        return f"calendar.google.{owner_id}"

    def status(self, owner_id: str) -> dict[str, Any]:
        with self._db.connect() as connection:
            row = connection.execute("SELECT * FROM calendar_connections WHERE owner_id = ? AND provider = 'google'", (owner_id,)).fetchone()
            logs = [dict(r) for r in connection.execute("SELECT direction, status, detail, created_at FROM calendar_sync_log WHERE owner_id = ? ORDER BY created_at DESC LIMIT 10", (owner_id,))]
        base = {"provider": "google", "status": "not_connected", "account_label": "", "last_sync_at": None, "last_error": "", "recent_sync": logs}
        if row is not None:
            base.update(status=row["status"], account_label=row["account_label"], last_sync_at=row["last_sync_at"], last_error=row["last_error"])
        return base

    def connect(self, owner_id: str, *, access_token: str) -> dict[str, Any]:
        """Authenticate first. Nothing is marked connected unless Google accepts the token."""
        provider = GoogleCalendarProvider(access_token.strip(), transport=self._transport)
        try:
            label = provider.verify()
        except CalendarProviderError as exc:
            self._set_status(owner_id, "error", error=str(exc))
            raise
        self._credentials.set(self._cred_key(owner_id), json.dumps({"access_token": access_token.strip()}))
        self._set_status(owner_id, "connected", label=label, credential_ref=self._cred_key(owner_id))
        return self.status(owner_id)

    def disconnect(self, owner_id: str) -> dict[str, Any]:
        self._credentials.delete(self._cred_key(owner_id))
        with self._db.connect() as connection:
            connection.execute("DELETE FROM calendar_connections WHERE owner_id = ? AND provider = 'google'", (owner_id,))
        return self.status(owner_id)

    def _provider(self, owner_id: str) -> GoogleCalendarProvider:
        if self.status(owner_id)["status"] != "connected":
            raise CalendarProviderError("No external calendar is connected.")
        raw = self._credentials.get(self._cred_key(owner_id))
        if not raw:
            self._set_status(owner_id, "error", error="Stored calendar credential is missing.")
            raise CalendarProviderError("Stored calendar credential is missing. Reconnect the calendar.", auth=True)
        return GoogleCalendarProvider(json.loads(raw)["access_token"], transport=self._transport)

    def pull(self, owner_id: str, *, days_back: int = 7, days_ahead: int = 60) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        try:
            events = self._provider(owner_id).list_events(now - timedelta(days=days_back), now + timedelta(days=days_ahead))
        except CalendarProviderError as exc:
            self._log(owner_id, "pull", "failed", str(exc))
            if exc.auth:
                self._set_status(owner_id, "error", error=str(exc))
            else:
                self._set_error(owner_id, str(exc))
            raise
        created = updated = 0
        for ev in events:
            with self._db.connect() as connection:
                row = connection.execute("SELECT id FROM workspace_calendar_events WHERE owner_id = ? AND external_provider = 'google' AND external_id = ?", (owner_id, ev["external_id"])).fetchone()
            if row is None:
                local = self._events.create_event(owner_id, title=ev["title"][:200], description=ev["description"], starts_at=ev["starts_at"], ends_at=ev["ends_at"], timezone_name=ev["timezone"][:64])
                with self._db.connect() as connection:
                    connection.execute("UPDATE workspace_calendar_events SET external_provider = 'google', external_id = ?, sync_status = 'synced' WHERE id = ?", (ev["external_id"], local["id"]))
                created += 1
            else:
                self._events.update_event(owner_id, row["id"], {"title": ev["title"][:200], "description": ev["description"], "starts_at": ev["starts_at"], "ends_at": ev["ends_at"], "timezone": ev["timezone"][:64]})
                updated += 1
        self._log(owner_id, "pull", "succeeded", f"{created} new, {updated} refreshed")
        self._set_status(owner_id, "connected", touch_sync=True)
        return {"created": created, "updated": updated, "total": len(events)}

    def push_event(self, owner_id: str, event_id: str) -> dict[str, Any]:
        event = self._events.get_event(owner_id, event_id)
        if event is None:
            raise CalendarProviderError("Event not found.")
        starts, ends = datetime.fromisoformat(str(event["starts_at"])), datetime.fromisoformat(str(event["ends_at"]))
        try:
            provider = self._provider(owner_id)
            with self._db.connect() as connection:
                ext = connection.execute("SELECT external_id FROM workspace_calendar_events WHERE id = ?", (event_id,)).fetchone()["external_id"]
            if ext:
                provider.update_event(ext, str(event["title"]), str(event["description"]), starts, ends, str(event["timezone"]))
                external_id = ext
            else:
                external_id = provider.create_event(str(event["title"]), str(event["description"]), starts, ends, str(event["timezone"]))
        except CalendarProviderError as exc:
            with self._db.connect() as connection:
                connection.execute("UPDATE workspace_calendar_events SET sync_status = 'failed' WHERE id = ?", (event_id,))
            self._log(owner_id, "push", "failed", str(exc))
            if exc.auth:
                self._set_status(owner_id, "error", error=str(exc))
            raise
        with self._db.connect() as connection:
            connection.execute("UPDATE workspace_calendar_events SET external_provider = 'google', external_id = ?, sync_status = 'synced' WHERE id = ?", (external_id, event_id))
        self._log(owner_id, "push", "succeeded", str(event["title"]))
        return {"event_id": event_id, "external_id": external_id}

    def conflicts(self, owner_id: str, start: datetime, end: datetime, *, exclude_event_id: str | None = None) -> list[dict[str, Any]]:
        found = self._events.list_events(owner_id, start=start - timedelta(days=1), end=end + timedelta(days=1), limit=500)
        out = []
        for ev in found:
            if exclude_event_id and ev["id"] == exclude_event_id:
                continue
            s, e = datetime.fromisoformat(str(ev["starts_at"])), datetime.fromisoformat(str(ev["ends_at"]))
            if s < end and start < e:
                out.append(ev)
        return out

    def _log(self, owner_id: str, direction: str, status: str, detail: str) -> None:
        with self._db.connect() as connection:
            connection.execute("INSERT INTO calendar_sync_log (id, owner_id, provider, direction, status, detail) VALUES (?, ?, 'google', ?, ?, ?)", (str(uuid4()), owner_id, direction, status, detail[:500]))

    def _set_error(self, owner_id: str, message: str) -> None:
        with self._db.connect() as connection:
            connection.execute("UPDATE calendar_connections SET last_error = ? WHERE owner_id = ? AND provider = 'google'", (message[:500], owner_id))

    def _set_status(self, owner_id: str, status: str, *, label: str = "", error: str = "", credential_ref: str | None = None, touch_sync: bool = False) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._db.connect() as connection:
            row = connection.execute("SELECT id FROM calendar_connections WHERE owner_id = ? AND provider = 'google'", (owner_id,)).fetchone()
            if row is None:
                connection.execute("INSERT INTO calendar_connections (id, owner_id, provider, status, account_label, credential_ref, last_error) VALUES (?, ?, 'google', ?, ?, ?, ?)", (str(uuid4()), owner_id, status, label, credential_ref, error))
            else:
                connection.execute(
                    "UPDATE calendar_connections SET status = ?, account_label = COALESCE(NULLIF(?, ''), account_label), last_error = ?, last_sync_at = CASE WHEN ? THEN ? ELSE last_sync_at END, updated_at = ? WHERE id = ?",
                    (status, label, error, 1 if touch_sync else 0, now, now, row["id"]),
                )
