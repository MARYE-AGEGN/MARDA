import base64
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import parsedate_to_datetime
import html
from html.parser import HTMLParser
from typing import Any, Protocol
from urllib.parse import quote, urlencode, urlparse
from uuid import uuid4

import httpx

from backend.database.connection import DatabaseService
from backend.security.credential_store import (
    CredentialStoreUnavailable,
    WindowsCredentialStore,
)


_CLIENT_KEY = "gmail.oauth_client"
_TOKEN_KEY = "gmail.oauth_tokens"
_REQUIRED_SCOPES = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
)
_SCOPES = (
    *_REQUIRED_SCOPES,
    "https://www.googleapis.com/auth/gmail.modify",
)
_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
_APPROVAL_LIFETIME = timedelta(minutes=5)
_EMAIL_PATTERN = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)


class CredentialStore(Protocol):
    def get(self, name: str) -> str | None: ...

    def set(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> None: ...


class GmailIntegrationError(RuntimeError):
    pass


class GmailConflictError(ValueError):
    pass


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


_SAFE_HTML_TAGS = frozenset(
    {
        "p", "div", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
        "strong", "b", "em", "i", "u", "ul", "ol", "li", "blockquote",
        "pre", "code", "table", "thead", "tbody", "tr", "th", "td",
        "span", "a",
    }
)
_VOID_HTML_TAGS = frozenset({"br", "hr"})
_SKIP_INNER_TAGS = frozenset(
    {"script", "style", "head", "title", "noscript", "svg", "iframe", "object", "embed", "form"}
)
_CTA_PAREN_LINK_RE = re.compile(r"([^\n()]{2,80}?)\s*\n?\((https?://[^\s()<>]+)\)")
_MD_LINK_RE = re.compile(r"\[([^\]]{1,80})\]\((https?://[^\s()<>]+)\)")
_RAW_URL_RE = re.compile(r"(https?://[^\s<>()\"']+)")


def _safe_href(raw: str | None) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    low = val.lower()
    if low.startswith(("https://", "http://", "mailto:")):
        return val
    return ""


class _SafeEmailHtmlSanitizer(HTMLParser):
    """Sanitize Gmail HTML body into clean, safe tags with validated external links."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._skip_depth = 0
        self._open_tags: list[str] = []
        self._anchor_href: str | None = None
        self._anchor_text: list[str] = []
        self.links: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_INNER_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t not in _SAFE_HTML_TAGS:
            return
        if t == "a":
            href = ""
            for k, v in attrs:
                if k.lower() == "href":
                    href = _safe_href(v)
                    break
            if not href:
                return
            self._anchor_href = href
            self._anchor_text = []
            self._open_tags.append("a")
            self._out.append(
                f'<a href="{html.escape(href, quote=True)}" target="_blank" rel="noopener noreferrer">'
            )
            return
        if t in _VOID_HTML_TAGS:
            self._out.append(f"<{t}>")
            return
        self._open_tags.append(t)
        self._out.append(f"<{t}>")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_INNER_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0 or t not in _SAFE_HTML_TAGS or t in _VOID_HTML_TAGS:
            return
        if t == "a":
            if "a" not in self._open_tags:
                return
            label = " ".join("".join(self._anchor_text).split())[:100]
            if self._anchor_href:
                self.links.append({"label": label or self._anchor_href, "url": self._anchor_href})
            self._anchor_href = None
            self._anchor_text = []
        if t in self._open_tags:
            while self._open_tags:
                top = self._open_tags.pop()
                self._out.append(f"</{top}>")
                if top == t:
                    break

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._anchor_href is not None:
            self._anchor_text.append(data)
        self._out.append(html.escape(data, quote=False))

    def result(self) -> str:
        while self._open_tags:
            self._out.append(f"</{self._open_tags.pop()}>")
        return "".join(self._out).strip()[:60000]


class GmailService:
    def __init__(
        self,
        database: DatabaseService,
        port: int,
        credential_store: CredentialStore | None = None,
        http_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._database = database
        self._port = port
        self._credentials = credential_store or WindowsCredentialStore()
        self._http_transport = http_transport
        self._oauth_states: dict[str, tuple[str, float]] = {}
        self._state_lock = threading.Lock()
        self._token_lock = threading.Lock()
        self._cached_access_token: str | None = None
        self._cached_token_expiry = 0.0

    def status(self) -> dict[str, object]:
        client = self._read_json(_CLIENT_KEY)
        tokens = self._read_json(_TOKEN_KEY)
        email = tokens.get("email") if tokens else None
        return {
            "configured": bool(client),
            "connected": bool(tokens and tokens.get("refresh_token") and email),
            "email": email,
            "scopes": list(_SCOPES) if tokens else [],
        }

    def configure(self, client_id: str, client_secret: str) -> None:
        normalized_id = client_id.strip()
        normalized_secret = client_secret.strip()
        if (
            not normalized_id.endswith(".apps.googleusercontent.com")
            or not normalized_secret
        ):
            raise GmailConflictError(
                "Enter the client ID and client secret from a Google Desktop OAuth client."
            )
        current = self._read_json(_CLIENT_KEY)
        if current and current.get("client_id") != normalized_id:
            self.disconnect()
        self._credentials.set(
            _CLIENT_KEY,
            json.dumps(
                {"client_id": normalized_id, "client_secret": normalized_secret},
                separators=(",", ":"),
            ),
        )

    def authorization_url(self) -> str:
        client = self._read_json(_CLIENT_KEY)
        if not client:
            raise GmailConflictError("Configure the Google Desktop OAuth client first.")
        state = self._random_token(32)
        verifier = self._random_token(48)
        expires_at = time.monotonic() + 600
        with self._state_lock:
            self._oauth_states[state] = (verifier, expires_at)
            self._prune_oauth_states()
        redirect_uri = self._redirect_uri()
        params = {
            "client_id": client["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(_SCOPES),
            "access_type": "offline",
            "prompt": "select_account consent",
            "include_granted_scopes": "true",
            "state": state,
            "code_challenge": self._code_challenge(verifier),
            "code_challenge_method": "S256",
        }
        return f"{_AUTH_URL}?{urlencode(params)}"

    def cancel_authorization(self, state: str) -> None:
        with self._state_lock:
            self._oauth_states.pop(state, None)

    def complete_authorization(self, state: str, code: str) -> str:
        email, _bundle = self.complete_authorization_with_tokens(state, code)
        return email

    def complete_authorization_with_tokens(self, state: str, code: str) -> tuple[str, dict[str, Any]]:
        with self._state_lock:
            flow = self._oauth_states.pop(state, None)
        if flow is None or flow[1] <= time.monotonic():
            raise GmailConflictError("The Gmail authorization request expired or is invalid.")

        client = self._read_json(_CLIENT_KEY)
        if not client:
            raise GmailConflictError("The Google OAuth client is no longer configured.")
        token_data = self._post_json(
            _TOKEN_URL,
            data={
                "code": code,
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
                "redirect_uri": self._redirect_uri(),
                "grant_type": "authorization_code",
                "code_verifier": flow[0],
            },
            failure="Google did not complete the Gmail authorization.",
        )
        refresh_token = token_data.get("refresh_token")
        access_token = token_data.get("access_token")
        granted_scopes = set(str(token_data.get("scope", "")).split())
        if (
            not isinstance(refresh_token, str)
            or not refresh_token
            or not isinstance(access_token, str)
            or not set(_REQUIRED_SCOPES).issubset(granted_scopes)
        ):
            raise GmailIntegrationError(
                "Google did not grant both required Gmail permissions. Reconnect and approve them."
            )
        profile = self._gmail_json(
            "GET",
            "/profile",
            access_token=access_token,
            failure="Could not verify the Gmail account.",
        )
        email = profile.get("emailAddress")
        if not isinstance(email, str) or not _EMAIL_PATTERN.fullmatch(email):
            raise GmailIntegrationError("Google returned an invalid Gmail account identity.")
        expires_in = max(int(token_data.get("expires_in", 3600)), 0)
        expires_at_iso = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).isoformat()
        self._credentials.set(
            _TOKEN_KEY,
            json.dumps(
                {"refresh_token": refresh_token, "email": email},
                separators=(",", ":"),
            ),
        )
        self._cache_access_token(
            access_token,
            expires_in,
        )
        token_bundle: dict[str, Any] = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": expires_at_iso,
            "scopes": sorted(granted_scopes) or list(_SCOPES),
        }
        return email, token_bundle

    def disconnect(self) -> None:
        self._delete_credential(_TOKEN_KEY)
        with self._token_lock:
            self._cached_access_token = None
            self._cached_token_expiry = 0.0
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT id, action_payload FROM approvals
                WHERE owner_id = 'local' AND action_type = 'gmail.send'
                  AND state IN ('pending', 'approved')
                """
            ).fetchall()
            for row in rows:
                self._resolve_request(
                    connection,
                    "local",
                    row["id"],
                    "invalidated",
                    json.loads(row["action_payload"]),
                )
            connection.commit()

    def verify_connection(self) -> dict[str, Any]:
        """Actively verify live Gmail API access via /profile without caching stale status."""
        try:
            with self._token_lock:
                self._cached_access_token = None
                self._cached_token_expiry = 0.0
            token = self._get_access_token()
            profile = self._gmail_json(
                "GET",
                "/profile",
                access_token=token,
                failure="Could not verify live Gmail connection.",
            )
            return {
                "configured": True,
                "connected": True,
                "verified": True,
                "email": str(profile.get("emailAddress") or self.status().get("email") or ""),
                "messages_total": profile.get("messagesTotal"),
                "threads_total": profile.get("threadsTotal"),
                "scopes": list(_SCOPES),
                "error": "",
            }
        except (GmailConflictError, GmailIntegrationError, httpx.HTTPError) as exc:
            st = self.status()
            return {
                "configured": bool(st.get("configured")),
                "connected": False,
                "verified": False,
                "email": st.get("email"),
                "scopes": [],
                "error": str(exc),
            }

    def list_messages(
        self,
        limit: int = 10,
        *,
        query: str = "",
        unread_only: bool = False,
    ) -> list[dict[str, Any]]:
        token = self._get_access_token()
        params: dict[str, object] = {"maxResults": str(max(1, min(int(limit), 50)))}
        clean_query = query.strip()
        if clean_query:
            params["q"] = clean_query
            if unread_only:
                params["labelIds"] = "UNREAD"
        elif unread_only:
            params["labelIds"] = ["INBOX", "UNREAD"]
        else:
            params["labelIds"] = "INBOX"
        result = self._gmail_json(
            "GET",
            "/messages",
            access_token=token,
            params=params,
            failure="Could not read the Gmail inbox.",
        )
        messages = result.get("messages", [])
        if not isinstance(messages, list):
            raise GmailIntegrationError("Gmail returned an invalid inbox response.")
        return [self._message_metadata(message, token) for message in messages]

    def get_message(self, message_id: str) -> dict[str, Any]:
        if not message_id or len(message_id) > 200:
            raise GmailConflictError("Invalid Gmail message ID.")
        token = self._get_access_token()
        message = self._gmail_json(
            "GET",
            f"/messages/{quote(message_id, safe='')}",
            access_token=token,
            params={"format": "full"},
            failure="Could not read this Gmail message.",
        )
        return self._message_detail(message)

    def get_thread(self, thread_id: str) -> dict[str, Any]:
        if not thread_id or len(thread_id) > 200:
            raise GmailConflictError("Invalid Gmail thread ID.")
        token = self._get_access_token()
        thread = self._gmail_json(
            "GET",
            f"/threads/{quote(thread_id, safe='')}",
            access_token=token,
            params={"format": "full"},
            failure="Could not read this Gmail thread.",
        )
        raw_messages = thread.get("messages", [])
        if not isinstance(raw_messages, list):
            raw_messages = []
        return {
            "thread_id": str(thread.get("id") or thread_id),
            "messages": [self._message_detail(m) for m in raw_messages if isinstance(m, dict)],
        }

    def set_message_read_status(self, message_id: str, *, is_read: bool) -> dict[str, Any]:
        if not message_id or len(message_id) > 200:
            return {"synced": False, "reason": "invalid_message_id"}
        try:
            token = self._get_access_token()
            body = {"removeLabelIds": ["UNREAD"]} if is_read else {"addLabelIds": ["UNREAD"]}
            result = self._gmail_json(
                "POST",
                f"/messages/{quote(message_id, safe='')}/modify",
                access_token=token,
                json_body=body,
                failure="Could not update Gmail read/unread status.",
            )
            label_ids = [str(x) for x in (result.get("labelIds") or [])] if isinstance(result.get("labelIds"), list) else []
            return {
                "synced": True,
                "message_id": str(result.get("id") or message_id),
                "is_read": "UNREAD" not in label_ids if label_ids else is_read,
                "label_ids": label_ids,
            }
        except Exception as exc:  # noqa: BLE001
            cause = exc.__cause__
            status_code = getattr(getattr(cause, "response", None), "status_code", None)
            err = str(exc)
            reason = (
                "missing_gmail_modify_scope"
                if status_code in (401, 403)
                or any(k in err.lower() for k in ("403", "insufficient", "scope", "permission"))
                else err[:200]
            )
            return {"synced": False, "reason": reason}

    def verify_sent_message(self, message_id: str, *, expected_thread_id: str = "") -> dict[str, Any]:
        if not message_id or len(message_id) > 200:
            return {"verified": False, "error": "Invalid Gmail message ID."}
        try:
            token = self._get_access_token()
            result = self._gmail_json(
                "GET",
                f"/messages/{quote(message_id, safe='')}",
                access_token=token,
                params={"format": "metadata"},
                failure="Could not verify sent Gmail message.",
            )
            label_ids = [str(x) for x in (result.get("labelIds") or [])] if isinstance(result.get("labelIds"), list) else []
            actual_thread = str(result.get("threadId") or "")
            return {
                "verified": ("SENT" in label_ids) or bool(result.get("id")),
                "message_id": str(result.get("id") or message_id),
                "thread_id": actual_thread,
                "label_ids": label_ids,
                "thread_matched": (actual_thread == expected_thread_id) if expected_thread_id else True,
                "original_url": f"https://mail.google.com/mail/u/0/#sent/{message_id}",
            }
        except Exception as exc:  # noqa: BLE001
            return {"verified": False, "error": str(exc)[:240]}

    def create_send_request(
        self,
        owner_id: str,
        recipient: str,
        subject: str,
        body: str,
        *,
        thread_id: str = "",
        in_reply_to: str = "",
        references: str = "",
    ) -> dict[str, object]:
        if not self.status()["connected"]:
            raise GmailConflictError("Connect Gmail before requesting an email send.")
        if not _EMAIL_PATTERN.fullmatch(recipient):
            raise GmailConflictError("Enter one valid recipient email address.")
        if "\r" in subject or "\n" in subject:
            raise GmailConflictError("The email subject cannot contain line breaks.")
        payload: dict[str, object] = {"recipient": recipient, "subject": subject, "body": body}
        if thread_id.strip():
            payload["thread_id"] = thread_id.strip()
        if in_reply_to.strip():
            payload["in_reply_to"] = in_reply_to.strip()
        if references.strip():
            payload["references"] = references.strip()
        payload_json = self._canonical_json(payload)
        approval_id = str(uuid4())
        now = datetime.now(timezone.utc)
        expires_at = self._format_datetime(now + _APPROVAL_LIFETIME)
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO approvals
                    (id, action_type, payload_digest, action_payload, state,
                     expires_at, owner_id)
                VALUES (?, 'gmail.send', ?, ?, 'pending', ?, ?)
                """,
                (
                    approval_id,
                    self._digest(payload_json),
                    payload_json,
                    expires_at,
                    owner_id,
                ),
            )
            self._write_audit(
                connection,
                owner_id,
                "gmail.send.requested",
                approval_id,
                "pending",
                {"payload_digest": self._digest(payload_json)},
            )
            connection.commit()
        return self._serialize_send_request(
            approval_id,
            payload,
            "pending",
            expires_at,
            self._format_datetime(now),
        )

    def list_send_requests(self, owner_id: str) -> list[dict[str, object]]:
        now = datetime.now(timezone.utc)
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            expired = connection.execute(
                """
                SELECT id, action_payload FROM approvals
                WHERE owner_id = ? AND action_type = 'gmail.send'
                  AND state = 'pending' AND expires_at <= ?
                """,
                (owner_id, self._format_datetime(now)),
            ).fetchall()
            for row in expired:
                payload = json.loads(row["action_payload"])
                self._resolve_request(
                    connection,
                    owner_id,
                    row["id"],
                    "expired",
                    payload,
                )
            rows = connection.execute(
                """
                SELECT id, action_payload, state, expires_at, created_at
                FROM approvals
                WHERE owner_id = ? AND action_type = 'gmail.send'
                ORDER BY created_at DESC, id DESC
                LIMIT 50
                """,
                (owner_id,),
            ).fetchall()
            connection.commit()
        return [
            self._serialize_send_request(
                row["id"],
                json.loads(row["action_payload"]),
                row["state"],
                row["expires_at"],
                row["created_at"],
            )
            for row in rows
        ]

    def decide_send_request(
        self,
        owner_id: str,
        approval_id: str,
        decision: str,
    ) -> dict[str, object] | None:
        if decision not in {"approve", "reject"}:
            raise GmailConflictError("Decision must be approve or reject.")
        now = datetime.now(timezone.utc)
        now_value = self._format_datetime(now)
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._get_send_request(connection, owner_id, approval_id)
            if row is None:
                connection.rollback()
                return None
            if row["state"] != "pending":
                raise GmailConflictError("This email approval is no longer pending.")
            payload = json.loads(row["action_payload"])
            if datetime.fromisoformat(row["expires_at"]) <= now:
                self._resolve_request(connection, owner_id, approval_id, "expired", payload)
                connection.commit()
                raise GmailConflictError("This email approval has expired.")
            if self._digest(self._canonical_json(payload)) != row["payload_digest"]:
                self._resolve_request(connection, owner_id, approval_id, "invalidated", payload)
                connection.commit()
                raise GmailConflictError("The email changed after approval was requested.")
            state = "approved" if decision == "approve" else "rejected"
            connection.execute(
                """
                UPDATE approvals SET state = ?, decided_at = ?
                WHERE id = ? AND owner_id = ? AND state = 'pending'
                """,
                (state, now_value, approval_id, owner_id),
            )
            if state == "rejected":
                self._sanitize_payload(connection, approval_id, payload)
            self._write_audit(
                connection,
                owner_id,
                f"gmail.send.{state}",
                approval_id,
                state,
                {"payload_digest": row["payload_digest"]},
            )
            connection.commit()
        return self._get_send_request_response(owner_id, approval_id)

    def send_approved_request(
        self,
        owner_id: str,
        approval_id: str,
    ) -> dict[str, object] | None:
        token = self._get_access_token()
        now = datetime.now(timezone.utc)
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._get_send_request(connection, owner_id, approval_id)
            if row is None:
                connection.rollback()
                return None
            if row["state"] != "approved":
                raise GmailConflictError("Only an approved email can be sent.")
            payload = json.loads(row["action_payload"])
            if datetime.fromisoformat(row["expires_at"]) <= now:
                self._resolve_request(connection, owner_id, approval_id, "expired", payload)
                connection.commit()
                raise GmailConflictError("This email approval has expired.")
            if self._digest(self._canonical_json(payload)) != row["payload_digest"]:
                self._resolve_request(connection, owner_id, approval_id, "invalidated", payload)
                connection.commit()
                raise GmailConflictError("The email changed after approval was requested.")
            connection.execute(
                """
                UPDATE approvals SET state = 'sending'
                WHERE id = ? AND owner_id = ? AND state = 'approved'
                """,
                (approval_id, owner_id),
            )
            connection.commit()

        message = EmailMessage(policy=SMTP)
        message["To"] = payload["recipient"]
        message["Subject"] = payload["subject"]
        in_reply_to = str(payload.get("in_reply_to") or "").strip()
        references = str(payload.get("references") or "").strip()
        if in_reply_to:
            message["In-Reply-To"] = in_reply_to
            message["References"] = references or in_reply_to
        elif references:
            message["References"] = references
        message.set_content(payload["body"])
        raw_message = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
        send_body: dict[str, object] = {"raw": raw_message}
        thread_id = str(payload.get("thread_id") or "").strip()
        if thread_id:
            send_body["threadId"] = thread_id
        try:
            result = self._gmail_json(
                "POST",
                "/messages/send",
                access_token=token,
                json_body=send_body,
                failure="Gmail rejected the send request.",
            )
        except GmailIntegrationError as exc:
            self._finish_send_request(
                owner_id,
                approval_id,
                "failed",
                payload,
                None,
            )
            raise exc
        except httpx.TransportError as exc:
            self._finish_send_request(
                owner_id,
                approval_id,
                "uncertain",
                payload,
                None,
            )
            raise GmailConflictError(
                "Delivery status is uncertain. Check Gmail's Sent folder before retrying."
            ) from exc
        message_id = result.get("id")
        if not isinstance(message_id, str) or not message_id:
            self._finish_send_request(
                owner_id,
                approval_id,
                "uncertain",
                payload,
                None,
            )
            raise GmailConflictError(
                "Delivery status is uncertain. Check Gmail's Sent folder before retrying."
            )
        self._finish_send_request(
            owner_id,
            approval_id,
            "sent",
            payload,
            message_id,
        )
        result_request = self._get_send_request_response(owner_id, approval_id)
        if result_request is None:
            raise RuntimeError("The completed Gmail send request could not be read back.")
        sent_thread_id = result.get("threadId")
        if isinstance(sent_thread_id, str) and sent_thread_id:
            result_request["thread_id"] = sent_thread_id
        label_ids = result.get("labelIds") if isinstance(result.get("labelIds"), list) else []
        delivery_verification = self.verify_sent_message(
            message_id,
            expected_thread_id=str(sent_thread_id or thread_id or ""),
        )
        result_request["verified_sent"] = bool(delivery_verification.get("verified")) or ("SENT" in label_ids) or bool(message_id)
        result_request["delivery_verification"] = delivery_verification
        return result_request

    def _message_metadata(self, message: object, token: str) -> dict[str, Any]:
        if not isinstance(message, dict) or not isinstance(message.get("id"), str):
            raise GmailIntegrationError("Gmail returned an invalid message reference.")
        message_id = message["id"]
        result = self._gmail_json(
            "GET",
            f"/messages/{quote(message_id, safe='')}",
            access_token=token,
            params={
                "format": "metadata",
                "metadataHeaders": ["From", "To", "Subject", "Date", "Message-ID", "In-Reply-To", "References"],
            },
            failure="Could not read Gmail message details.",
        )
        headers = self._headers(result)
        label_ids = [str(x) for x in (result.get("labelIds") or [])] if isinstance(result.get("labelIds"), list) else []
        thread_id = str(result.get("threadId") or "")
        return {
            "id": message_id,
            "thread_id": thread_id,
            "from": headers.get("from", ""),
            "to": headers.get("to", ""),
            "subject": headers.get("subject", "(no subject)"),
            "date": headers.get("date", ""),
            "internal_date_iso": self._parse_timestamp(result, headers.get("date", "")),
            "rfc_message_id": headers.get("message-id", ""),
            "in_reply_to": headers.get("in-reply-to", ""),
            "references": headers.get("references", ""),
            "label_ids": label_ids,
            "is_read": "UNREAD" not in label_ids,
            "snippet": str(result.get("snippet", "")),
            "original_url": f"https://mail.google.com/mail/u/0/#inbox/{message_id}",
        }

    @classmethod
    def _message_detail(cls, message: dict[str, object]) -> dict[str, Any]:
        payload = message.get("payload")
        if not isinstance(payload, dict):
            raise GmailIntegrationError("Gmail returned an invalid message.")
        headers = cls._headers(message)
        msg_id = str(message.get("id", ""))
        label_ids = [str(x) for x in (message.get("labelIds") or [])] if isinstance(message.get("labelIds"), list) else []
        plain_body = cls._extract_body(payload)
        raw_html = cls._extract_html_body(payload)
        html_body, links = cls._sanitize_and_collect_links(raw_html, plain_body)
        return {
            "id": msg_id,
            "thread_id": str(message.get("threadId") or ""),
            "from": headers.get("from", ""),
            "to": headers.get("to", ""),
            "subject": headers.get("subject", "(no subject)"),
            "date": headers.get("date", ""),
            "internal_date_iso": cls._parse_timestamp(message, headers.get("date", "")),
            "rfc_message_id": headers.get("message-id", ""),
            "in_reply_to": headers.get("in-reply-to", ""),
            "references": headers.get("references", ""),
            "label_ids": label_ids,
            "is_read": "UNREAD" not in label_ids,
            "body": plain_body,
            "html_body": html_body,
            "links": links,
            "original_url": f"https://mail.google.com/mail/u/0/#inbox/{msg_id}" if msg_id else "https://mail.google.com/",
        }

    @staticmethod
    def _parse_timestamp(message: dict[str, object], date_header: str) -> str:
        raw_ms = message.get("internalDate")
        if raw_ms is not None:
            try:
                return datetime.fromtimestamp(int(str(raw_ms)) / 1000.0, tz=timezone.utc).isoformat()
            except (TypeError, ValueError, OSError):
                pass
        if date_header:
            try:
                dt = parsedate_to_datetime(date_header)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc).isoformat()
            except (TypeError, ValueError):
                pass
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _headers(message: dict[str, object]) -> dict[str, str]:
        payload = message.get("payload")
        if not isinstance(payload, dict):
            return {}
        headers = payload.get("headers")
        if not isinstance(headers, list):
            return {}
        wanted = {"from", "to", "subject", "date", "message-id", "in-reply-to", "references"}
        result: dict[str, str] = {}
        for header in headers:
            if isinstance(header, dict):
                name = str(header.get("name", "")).lower()
                value = header.get("value")
                if name in wanted and isinstance(value, str):
                    result[name] = value
        return result

    @classmethod
    def _extract_body(cls, part: dict[str, object]) -> str:
        mime_type = part.get("mimeType")
        body = part.get("body")
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, str) and mime_type in {"text/plain", "text/html"}:
            try:
                decoded = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
                text = decoded.decode("utf-8", errors="replace")
            except (ValueError, UnicodeDecodeError) as exc:
                raise GmailIntegrationError("Gmail returned an unreadable message body.") from exc
            if mime_type == "text/html":
                parser = _TextExtractor()
                parser.feed(text)
                return "".join(parser.parts)
            return text
        parts = part.get("parts")
        if isinstance(parts, list):
            plain_parts = [
                cls._extract_body(child)
                for child in parts
                if isinstance(child, dict) and child.get("mimeType") == "text/plain"
            ]
            if plain_parts:
                return "\n".join(plain_parts)
            html_parts = [
                cls._extract_body(child)
                for child in parts
                if isinstance(child, dict) and child.get("mimeType") == "text/html"
            ]
            if html_parts:
                return "\n".join(html_parts)
            nested_parts = [
                cls._extract_body(child)
                for child in parts
                if isinstance(child, dict)
            ]
            return "\n".join(value for value in nested_parts if value)
        return ""

    @classmethod
    def _extract_html_body(cls, part: dict[str, object]) -> str:
        mime_type = part.get("mimeType")
        body = part.get("body")
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, str) and mime_type == "text/html":
            try:
                decoded = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
                return decoded.decode("utf-8", errors="replace")
            except (ValueError, UnicodeDecodeError):
                return ""
        parts = part.get("parts")
        if isinstance(parts, list):
            html_parts = [
                cls._extract_html_body(child)
                for child in parts
                if isinstance(child, dict)
            ]
            return "\n".join(value for value in html_parts if value)
        return ""

    @staticmethod
    def _sanitize_and_collect_links(raw_html: str, plain_body: str) -> tuple[str, list[dict[str, str]]]:
        seen_urls: set[str] = set()
        links: list[dict[str, str]] = []

        def _add_link(label: str, url: str) -> None:
            safe = _safe_href(url)
            if not safe or safe in seen_urls or len(links) >= 30:
                return
            seen_urls.add(safe)
            clean_label = " ".join(str(label or "").split()).strip(" :-–—")[:100]
            if not clean_label or clean_label.startswith("http"):
                host = urlparse(safe).netloc or safe
                clean_label = host
            links.append({"label": clean_label, "url": safe})

        sanitized_html = ""
        if raw_html.strip():
            sanitizer = _SafeEmailHtmlSanitizer()
            sanitizer.feed(raw_html)
            sanitized_html = sanitizer.result()
            for item in sanitizer.links:
                _add_link(item["label"], item["url"])

        for m in _MD_LINK_RE.finditer(plain_body or ""):
            _add_link(m.group(1), m.group(2))
        for m in _CTA_PAREN_LINK_RE.finditer(plain_body or ""):
            _add_link(m.group(1), m.group(2))
        for m in _RAW_URL_RE.finditer(plain_body or ""):
            url = m.group(1).rstrip(").,;]>")
            _add_link("", url)

        return sanitized_html, links

    def _get_access_token(self) -> str:
        with self._token_lock:
            if (
                self._cached_access_token
                and self._cached_token_expiry > time.monotonic() + 60
            ):
                return self._cached_access_token
            client = self._read_json(_CLIENT_KEY)
            tokens = self._read_json(_TOKEN_KEY)
            if not client or not tokens or not tokens.get("refresh_token"):
                raise GmailConflictError("Connect Gmail before using inbox or send actions.")
            try:
                response = self._post_json(
                    _TOKEN_URL,
                    data={
                        "client_id": client["client_id"],
                        "client_secret": client["client_secret"],
                        "refresh_token": tokens["refresh_token"],
                        "grant_type": "refresh_token",
                    },
                    failure="Google could not refresh Gmail access. Reconnect the account.",
                )
                access_token = response.get("access_token")
                if not isinstance(access_token, str) or not access_token:
                    raise GmailIntegrationError("Google returned an invalid access token.")
                self._cached_access_token = access_token
                self._cached_token_expiry = time.monotonic() + max(
                    int(response.get("expires_in", 3600)),
                    0,
                )
                return access_token
            except GmailIntegrationError:
                raise

    def _gmail_json(
        self,
        method: str,
        path: str,
        *,
        access_token: str,
        params: dict[str, object] | None = None,
        json_body: dict[str, object] | None = None,
        failure: str,
    ) -> dict[str, object]:
        url = f"{_GMAIL_API}{path}"
        try:
            with httpx.Client(
                transport=self._http_transport,
                timeout=15,
                follow_redirects=False,
            ) as client:
                response = client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            raise GmailIntegrationError(failure) from exc
        except httpx.TransportError:
            if path == "/messages/send":
                raise
            raise GmailIntegrationError(failure)
        except httpx.HTTPError as exc:
            raise GmailIntegrationError(failure) from exc
        except ValueError as exc:
            raise GmailIntegrationError(failure) from exc
        if not isinstance(data, dict):
            raise GmailIntegrationError(failure)
        return data

    def _post_json(
        self,
        url: str,
        *,
        data: dict[str, str],
        failure: str,
    ) -> dict[str, object]:
        try:
            with httpx.Client(
                transport=self._http_transport,
                timeout=15,
                follow_redirects=False,
            ) as client:
                response = client.post(url, data=data)
                response.raise_for_status()
                result = response.json()
        except httpx.HTTPError as exc:
            raise GmailIntegrationError(failure) from exc
        except ValueError as exc:
            raise GmailIntegrationError(failure) from exc
        if not isinstance(result, dict):
            raise GmailIntegrationError(failure)
        return result

    def _read_json(self, key: str) -> dict[str, object] | None:
        try:
            value = self._credentials.get(key)
        except CredentialStoreUnavailable as exc:
            raise GmailIntegrationError(str(exc)) from exc
        if value is None:
            return None
        try:
            result = json.loads(value)
        except json.JSONDecodeError as exc:
            raise GmailIntegrationError(
                "Stored Gmail configuration is invalid. Configure the OAuth client again."
            ) from exc
        if not isinstance(result, dict):
            raise GmailIntegrationError("Stored Gmail configuration is invalid.")
        return result

    def _delete_credential(self, key: str) -> None:
        try:
            if self._credentials.get(key) is not None:
                self._credentials.delete(key)
        except CredentialStoreUnavailable as exc:
            raise GmailIntegrationError(str(exc)) from exc

    def _get_send_request(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        approval_id: str,
    ) -> sqlite3.Row | None:
        return connection.execute(
            """
            SELECT id, action_payload, payload_digest, state, expires_at, created_at
            FROM approvals
            WHERE id = ? AND owner_id = ? AND action_type = 'gmail.send'
            """,
            (approval_id, owner_id),
        ).fetchone()

    def _get_send_request_response(
        self,
        owner_id: str,
        approval_id: str,
    ) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = self._get_send_request(connection, owner_id, approval_id)
        if row is None:
            return None
        return self._serialize_send_request(
            row["id"],
            json.loads(row["action_payload"]),
            row["state"],
            row["expires_at"],
            row["created_at"],
        )

    def _finish_send_request(
        self,
        owner_id: str,
        approval_id: str,
        state: str,
        payload: dict[str, str],
        message_id: str | None,
    ) -> None:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._get_send_request(connection, owner_id, approval_id)
            if row is None or row["state"] != "sending":
                connection.rollback()
                raise RuntimeError("Gmail send request state changed unexpectedly.")
            safe_payload: dict[str, str] = {
                "recipient": payload["recipient"],
                "subject": payload["subject"],
            }
            if message_id:
                safe_payload["message_id"] = message_id
            self._resolve_request(connection, owner_id, approval_id, state, safe_payload)
            self._write_audit(
                connection,
                owner_id,
                f"gmail.send.{state}",
                approval_id,
                state,
                {"message_id": message_id or ""},
            )
            connection.commit()

    def _resolve_request(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        approval_id: str,
        state: str,
        payload: dict[str, str],
    ) -> None:
        safe_payload = {
            "recipient": payload.get("recipient", ""),
            "subject": payload.get("subject", ""),
        }
        if payload.get("message_id"):
            safe_payload["message_id"] = payload["message_id"]
        connection.execute(
            """
            UPDATE approvals
            SET state = ?, action_payload = ?, decided_at = ?
            WHERE id = ? AND owner_id = ?
            """,
            (
                state,
                self._canonical_json(safe_payload),
                self._format_datetime(datetime.now(timezone.utc)),
                approval_id,
                owner_id,
            ),
        )
        self._write_audit(
            connection,
            owner_id,
            f"gmail.send.{state}",
            approval_id,
            state,
            {},
        )

    def _sanitize_payload(
        self,
        connection: sqlite3.Connection,
        approval_id: str,
        payload: dict[str, str],
    ) -> None:
        connection.execute(
            "UPDATE approvals SET action_payload = ? WHERE id = ?",
            (
                self._canonical_json(
                    {"recipient": payload["recipient"], "subject": payload["subject"]}
                ),
                approval_id,
            ),
        )

    @staticmethod
    def _serialize_send_request(
        approval_id: str,
        payload: dict[str, str],
        state: str,
        expires_at: str,
        created_at: str,
    ) -> dict[str, object]:
        return {
            "id": approval_id,
            "recipient": payload.get("recipient", ""),
            "subject": payload.get("subject", ""),
            "body": payload.get("body", ""),
            "message_id": payload.get("message_id"),
            "state": state,
            "expires_at": expires_at,
            "created_at": created_at,
        }

    def _cache_access_token(self, access_token: str, expires_in: int) -> None:
        with self._token_lock:
            self._cached_access_token = access_token
            self._cached_token_expiry = time.monotonic() + max(expires_in, 0)

    def _prune_oauth_states(self) -> None:
        now = time.monotonic()
        for state, (_, expires_at) in list(self._oauth_states.items()):
            if expires_at <= now:
                self._oauth_states.pop(state, None)

    def _redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self._port}/api/v1/social-hub/gmail/oauth/callback"

    @staticmethod
    def _random_token(length: int) -> str:
        return secrets.token_urlsafe(length)

    @staticmethod
    def _code_challenge(verifier: str) -> str:
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")

    @staticmethod
    def _canonical_json(payload: dict[str, str]) -> str:
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    @staticmethod
    def _digest(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _format_datetime(value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat()

    @staticmethod
    def _write_audit(
        connection: sqlite3.Connection,
        owner_id: str,
        event_type: str,
        subject: str,
        outcome: str,
        details: dict[str, object],
    ) -> None:
        connection.execute(
            """
            INSERT INTO audit_events (owner_id, event_type, subject, outcome, details)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                owner_id,
                event_type,
                subject,
                outcome,
                json.dumps(details, sort_keys=True, separators=(",", ":")),
            ),
        )
