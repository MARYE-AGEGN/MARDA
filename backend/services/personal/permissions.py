from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from backend.database.connection import DatabaseService

logger = logging.getLogger(__name__)
Executor = Callable[[str, dict[str, Any]], dict[str, Any]]


class PermissionError_(RuntimeError):
    pass


class PermissionBroker:
    """Central deny-by-default approval gate with mandatory backend risk classification and hard limits."""

    def __init__(self, database: DatabaseService) -> None:
        self._db = database
        self._executors: dict[str, Executor] = {}

    def register(self, action_type: str, executor: Executor) -> None:
        self._executors[action_type] = executor

    def registered_actions(self) -> list[str]:
        return sorted(self._executors)

    @staticmethod
    def _known_recipients(connection: Any, owner_id: str) -> set[str]:
        known: set[str] = set()
        for table, cols in (
            ("social_inbox_items", ("sender_handle", "sender_external_id", "sender_name")),
            ("connected_accounts", ("account_identifier", "username")),
        ):
            try:
                rows = connection.execute(
                    f"SELECT {', '.join(cols)} FROM {table} WHERE owner_id = ?",
                    (owner_id,),
                ).fetchall()
            except sqlite3.Error:
                continue
            for row in rows:
                for c in cols:
                    val = str(row[c] or "").strip().lower()
                    if val:
                        known.add(val)
        return known

    def can_auto_execute(
        self,
        owner_id: str,
        action_type: str,
        payload: dict[str, Any],
        summary: str = "",
        *,
        standing_preferences: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        from backend.security.permissions import enforce_hard_limits

        with self._db.connect() as connection:
            known = self._known_recipients(connection, owner_id)
        allowed, _assessment, reason = enforce_hard_limits(
            action_type,
            payload,
            summary,
            known_recipients=known,
            standing_preferences=standing_preferences,
        )
        return allowed, reason

    def request(
        self,
        owner_id: str,
        *,
        action_type: str,
        summary: str,
        payload: dict[str, Any],
        risk: str = "medium",
        requested_by: str = "agent",
        ttl_hours: int = 48,
    ) -> dict[str, Any]:
        from backend.security.permissions import (
            build_permission_preview,
            classify_action_risk,
            compute_request_hash,
            redact_secrets,
        )

        if action_type not in self._executors:
            raise PermissionError_(f"No executor is registered for '{action_type}'.")

        payload_copy = dict(payload or {})
        payload_json = json.dumps(payload_copy, sort_keys=True, default=str)
        content_hash = compute_request_hash(action_type, summary, payload_copy)

        with self._db.connect() as connection:
            known = self._known_recipients(connection, owner_id)
            assessment = classify_action_risk(
                action_type,
                payload_copy,
                summary,
                known_recipients=known,
                requested_risk=risk,
            )
            preview = build_permission_preview(action_type, summary, payload_copy, assessment)
            for row in connection.execute(
                "SELECT id, action_type, summary, payload_json FROM permission_requests WHERE owner_id = ? AND status = 'pending' AND action_type = ?",
                (owner_id, action_type),
            ):
                existing_hash = compute_request_hash(
                    row["action_type"],
                    row["summary"],
                    json.loads(row["payload_json"] or "{}"),
                )
                if existing_hash == content_hash:
                    return self.get(owner_id, row["id"]) or {}

            request_id = str(uuid4())
            expires = (datetime.now(timezone.utc) + timedelta(hours=ttl_hours)).isoformat()
            connection.execute(
                """
                INSERT INTO permission_requests (
                    id, owner_id, action_type, summary, risk, caller_risk,
                    risk_reasons_json, hard_limit_triggered, hard_limit_rule,
                    preview_json, content_hash, payload_json, requested_by, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    owner_id,
                    action_type,
                    summary,
                    assessment.risk,
                    assessment.caller_risk,
                    json.dumps(list(assessment.reasons)),
                    1 if assessment.hard_limit else 0,
                    assessment.hard_limit_rule,
                    json.dumps(preview, sort_keys=True, default=str),
                    content_hash,
                    payload_json,
                    requested_by,
                    expires,
                ),
            )
            redacted_summary = str(redact_secrets(summary))
            self._audit(
                connection,
                owner_id,
                request_id,
                "requested",
                f"{requested_by}: {redacted_summary}",
                action_type=action_type,
                requested_by=requested_by,
                risk=assessment.risk,
            )
        return self.get(owner_id, request_id) or {}

    def update_request(
        self,
        owner_id: str,
        request_id: str,
        *,
        summary: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Modify a request's summary or payload; automatically invalidates any prior approval."""
        from backend.security.permissions import (
            build_permission_preview,
            classify_action_risk,
            compute_request_hash,
            redact_secrets,
        )

        with self._db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM permission_requests WHERE id = ? AND owner_id = ?",
                (request_id, owner_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["status"] in {"executed", "failed", "expired", "denied", "revoked"}:
                connection.rollback()
                raise PermissionError_(f"Cannot edit request that is already {row['status']}.")

            new_summary = summary.strip() if summary is not None and summary.strip() else row["summary"]
            new_payload = dict(payload) if payload is not None else json.loads(row["payload_json"] or "{}")
            known = self._known_recipients(connection, owner_id)
            assessment = classify_action_risk(
                row["action_type"],
                new_payload,
                new_summary,
                known_recipients=known,
                requested_risk=row["caller_risk"] if "caller_risk" in row.keys() else row["risk"],
            )
            preview = build_permission_preview(row["action_type"], new_summary, new_payload, assessment)
            new_hash = compute_request_hash(row["action_type"], new_summary, new_payload)
            was_approved = row["status"] == "approved"
            connection.execute(
                """
                UPDATE permission_requests
                SET summary = ?,
                    risk = ?,
                    risk_reasons_json = ?,
                    hard_limit_triggered = ?,
                    hard_limit_rule = ?,
                    preview_json = ?,
                    content_hash = ?,
                    payload_json = ?,
                    status = 'pending',
                    decided_at = NULL
                WHERE id = ? AND owner_id = ?
                """,
                (
                    new_summary,
                    assessment.risk,
                    json.dumps(list(assessment.reasons)),
                    1 if assessment.hard_limit else 0,
                    assessment.hard_limit_rule,
                    json.dumps(preview, sort_keys=True, default=str),
                    new_hash,
                    json.dumps(new_payload, sort_keys=True, default=str),
                    request_id,
                    owner_id,
                ),
            )
            event_name = "invalidated_by_edit" if was_approved else "edited"
            self._audit(
                connection,
                owner_id,
                request_id,
                event_name,
                str(redact_secrets(new_summary)),
                action_type=row["action_type"],
                requested_by=row["requested_by"],
                risk=assessment.risk,
            )
            connection.commit()
        res = self.get(owner_id, request_id)
        if res is not None:
            res["approval_invalidated"] = True
        return res

    def approve(
        self,
        owner_id: str,
        request_id: str,
        *,
        expected_content_hash: str | None = None,
    ) -> dict[str, Any] | None:
        """Owner approval. Executes once atomically; rejects expired, already-decided, or tampered requests."""
        from backend.security.permissions import compute_request_hash, redact_secrets

        with self._db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM permission_requests WHERE id = ? AND owner_id = ?",
                (request_id, owner_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["status"] != "pending":
                connection.rollback()
                raise PermissionError_(f"Request is already {row['status']}.")
            if row["expires_at"] and datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
                connection.execute("UPDATE permission_requests SET status = 'expired' WHERE id = ?", (request_id,))
                self._audit(
                    connection,
                    owner_id,
                    request_id,
                    "expired",
                    "Approval attempted after expiry.",
                    action_type=row["action_type"],
                    requested_by=row["requested_by"],
                    risk=row["risk"],
                )
                connection.commit()
                raise PermissionError_("This request expired. Ask for it again.")

            stored_payload = json.loads(row["payload_json"] or "{}")
            computed_hash = compute_request_hash(row["action_type"], row["summary"], stored_payload)
            recorded_hash = str(row["content_hash"] or "") if "content_hash" in row.keys() else ""
            if (recorded_hash and recorded_hash != computed_hash) or (
                expected_content_hash is not None and expected_content_hash != computed_hash
            ):
                connection.execute(
                    "UPDATE permission_requests SET status = 'revoked', decided_at = ? WHERE id = ?",
                    (datetime.now(timezone.utc).isoformat(), request_id),
                )
                self._audit(
                    connection,
                    owner_id,
                    request_id,
                    "invalidated_by_edit",
                    "Request payload or summary changed after approval preview; approval invalidated.",
                    action_type=row["action_type"],
                    requested_by=row["requested_by"],
                    risk=row["risk"],
                )
                connection.commit()
                raise PermissionError_("Request content changed after preview; previous approval invalidated.")

            cur = connection.execute(
                "UPDATE permission_requests SET status = 'approved', decided_at = ? WHERE id = ? AND status = 'pending'",
                (datetime.now(timezone.utc).isoformat(), request_id),
            )
            if cur.rowcount != 1:
                connection.rollback()
                raise PermissionError_("Request state changed concurrently; approval aborted.")
            self._audit(
                connection,
                owner_id,
                request_id,
                "approved",
                str(redact_secrets(row["summary"])),
                action_type=row["action_type"],
                requested_by=row["requested_by"],
                risk=row["risk"],
            )
            connection.commit()

        executor = self._executors.get(row["action_type"])
        status, result = "executed", {}
        try:
            if executor is None:
                raise PermissionError_(f"No executor registered for '{row['action_type']}'.")
            result = executor(owner_id, stored_payload) or {}
        except Exception as exc:  # noqa: BLE001 - surfaced to the owner as a failed request
            logger.warning("Approved action %s failed: %s", row["action_type"], redact_secrets(str(exc)))
            status, result = "failed", {"error": str(redact_secrets(str(exc)))[:500]}

        redacted_result = redact_secrets(result)
        with self._db.connect() as connection:
            connection.execute(
                "UPDATE permission_requests SET status = ?, result_json = ?, executed_at = ? WHERE id = ?",
                (
                    status,
                    json.dumps(redacted_result, default=str),
                    datetime.now(timezone.utc).isoformat(),
                    request_id,
                ),
            )
            self._audit(
                connection,
                owner_id,
                request_id,
                status,
                json.dumps(redacted_result, default=str)[:500],
                action_type=row["action_type"],
                requested_by=row["requested_by"],
                risk=row["risk"],
            )
        return self.get(owner_id, request_id)

    def deny(self, owner_id: str, request_id: str) -> dict[str, Any] | None:
        return self._transition(owner_id, request_id, "denied")

    def revoke(self, owner_id: str, request_id: str) -> dict[str, Any] | None:
        return self._transition(owner_id, request_id, "revoked")

    def _transition(self, owner_id: str, request_id: str, status: str) -> dict[str, Any] | None:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT status, action_type, requested_by, risk FROM permission_requests WHERE id = ? AND owner_id = ?",
                (request_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            if row["status"] != "pending":
                raise PermissionError_(f"Request is already {row['status']}.")
            connection.execute(
                "UPDATE permission_requests SET status = ?, decided_at = ? WHERE id = ?",
                (status, datetime.now(timezone.utc).isoformat(), request_id),
            )
            self._audit(
                connection,
                owner_id,
                request_id,
                status,
                "",
                action_type=row["action_type"],
                requested_by=row["requested_by"],
                risk=row["risk"],
            )
        return self.get(owner_id, request_id)

    def expire_stale(self, owner_id: str) -> int:
        with self._db.connect() as connection:
            rows = connection.execute(
                "SELECT id, action_type, requested_by, risk FROM permission_requests WHERE owner_id = ? AND status = 'pending' AND expires_at <= ?",
                (owner_id, datetime.now(timezone.utc).isoformat()),
            ).fetchall()
            for row in rows:
                connection.execute("UPDATE permission_requests SET status = 'expired' WHERE id = ?", (row["id"],))
                self._audit(
                    connection,
                    owner_id,
                    row["id"],
                    "expired",
                    "",
                    action_type=row["action_type"],
                    requested_by=row["requested_by"],
                    risk=row["risk"],
                )
        return len(rows)

    def get(self, owner_id: str, request_id: str) -> dict[str, Any] | None:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM permission_requests WHERE id = ? AND owner_id = ?",
                (request_id, owner_id),
            ).fetchone()
        return self._row(row) if row else None

    def preview(self, owner_id: str, request_id: str) -> dict[str, Any] | None:
        item = self.get(owner_id, request_id)
        return item.get("preview") if item is not None else None

    def list(self, owner_id: str, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        self.expire_stale(owner_id)
        sql, params = "SELECT * FROM permission_requests WHERE owner_id = ?", [owner_id]
        if status:
            sql += " AND status = ?"
            params.append(status)
        with self._db.connect() as connection:
            rows = connection.execute(sql + " ORDER BY created_at DESC LIMIT ?", [*params, limit]).fetchall()
        return [self._row(r) for r in rows]

    def audit_log(self, owner_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, request_id, action_type, requested_by, risk, operation_id, event, detail, created_at
                FROM permission_audit
                WHERE owner_id = ?
                ORDER BY sequence DESC
                LIMIT ?
                """,
                (owner_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def clear_history(self, owner_id: str, *, include_audit: bool = True) -> dict[str, int]:
        with self._db.connect() as connection:
            req_cnt = connection.execute(
                "DELETE FROM permission_requests WHERE owner_id = ? AND status != 'pending'",
                (owner_id,),
            ).rowcount
            audit_cnt = 0
            if include_audit:
                audit_cnt = connection.execute(
                    "DELETE FROM permission_audit WHERE owner_id = ?",
                    (owner_id,),
                ).rowcount
            connection.commit()
        return {"cleared_requests": int(req_cnt), "cleared_audit": int(audit_cnt)}

    @staticmethod
    def _audit(
        connection: Any,
        owner_id: str,
        request_id: str | None,
        event: str,
        detail: str,
        *,
        action_type: str = "",
        requested_by: str = "",
        risk: str = "",
        operation_id: str = "",
    ) -> None:
        from backend.security.permissions import redact_secrets

        safe_detail = str(redact_secrets(detail))[:1000]
        try:
            connection.execute(
                """
                INSERT INTO permission_audit
                    (id, owner_id, request_id, event, detail, action_type, requested_by, risk, operation_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid4()),
                    owner_id,
                    request_id,
                    event,
                    safe_detail,
                    action_type,
                    requested_by,
                    risk,
                    operation_id or (request_id or ""),
                ),
            )
        except sqlite3.OperationalError:
            connection.execute(
                "INSERT INTO permission_audit (id, owner_id, request_id, event, detail) VALUES (?, ?, ?, ?, ?)",
                (str(uuid4()), owner_id, request_id, event, safe_detail),
            )

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        from backend.security.permissions import redact_secrets

        data = dict(row)
        payload = json.loads(data.pop("payload_json") or "{}")
        result = json.loads(data.pop("result_json") or "{}")
        data["payload"] = payload
        data["result"] = result
        data["risk_reasons"] = json.loads(data.pop("risk_reasons_json") or "[]")
        preview_raw = data.pop("preview_json", None)
        data["preview"] = json.loads(preview_raw) if preview_raw else {"parameters": redact_secrets(payload)}
        data["hard_limit_triggered"] = bool(data.get("hard_limit_triggered"))
        return data
