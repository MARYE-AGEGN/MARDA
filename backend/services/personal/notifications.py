from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from backend.database.connection import DatabaseService

CATEGORIES = (
    "personal_communication",
    "work_academic",
    "research_publications",
    "social_media",
    "calendar_meetings",
    "reminders_tasks",
    "finance_transactions",
    "system_security",
    "news_information",
    "other",
)

_PRIORITY_RANK = {"low": 0, "normal": 1, "high": 2, "urgent": 3}
_SEVERITY_TO_PRIORITY = {"low": "low", "normal": "normal", "high": "high", "critical": "urgent"}
_PRIORITY_TO_SEVERITY = {"low": "low", "normal": "normal", "high": "high", "urgent": "critical", "critical": "critical"}

# Strict evidence patterns (never infer finance/security/critical without concrete evidence)
_CRITICAL_SECURITY_RE = re.compile(
    r"\b(?:security alert|suspicious sign[\s-]?in|unauthori[sz]ed access|account compromise|data breach|"
    r"2fa code|verification code|malware detected|quarantine|urgent|asap|immediately)\b",
    re.I,
)
_CRITICAL_FINANCE_RE = re.compile(
    r"\b(?:payment failed|card declined|overdue invoice|final notice|fraudulent charge|wire transfer|"
    r"bank transaction|unauthorized charge)\b",
    re.I,
)
_FINANCE_EVIDENCE_RE = re.compile(
    r"\b(?:invoice|payment|transaction|debited|credited|bank account|card ending|"
    r"billing statement|subscription charge|refund|payroll|wire transfer)\b|(?:\$\s?\d+(?:[.,]\d{2})?)",
    re.I,
)
_SECURITY_SYSTEM_RE = re.compile(
    r"\b(?:security|defender|antivirus|firewall|password|login|sign[\s-]?in|restart required|"
    r"windows update|driver|disk space|battery critical)\b",
    re.I,
)
_CALENDAR_RE = re.compile(
    r"\b(?:calendar|appointment|Zoom|Teams call|Google Meet|rsvp|starts in \d+|meeting invite|team\s+meeting|meeting\s+at\s+\d+)\b",
    re.I,
)
_REMINDER_TASK_RE = re.compile(
    r"\b(?:reminder|todo|to-do|task due|deadline|due today|due tomorrow|overdue|follow[\s-]?up)\b",
    re.I,
)
_RESEARCH_RE = re.compile(
    r"\b(?:arxiv|preprint|paper|manuscript|journal|peer review|reviewer|grant|conference|symposium|"
    r"doi|pubmed|citation|research|study)\b",
    re.I,
)
_WORK_ACADEMIC_RE = re.compile(
    r"\b(?:thesis|dissertation|syllabus|lecture|assignment|exam|dean|faculty|lab meeting|sprint|"
    r"pull request|commit|build failed|deploy|client|proposal|report)\b",
    re.I,
)
_PERSONAL_COMM_RE = re.compile(
    r"\b(?:direct message|sent you a message|missed call|voicemail|whatsapp|telegram|signal|"
    r"outlook|gmail|replied to you|messaged you)\b",
    re.I,
)
_SOCIAL_APP_RE = re.compile(
    r"\b(?:linkedin|twitter|x\.com|reddit|instagram|facebook|youtube|threads|tiktok|follower|"
    r"mentioned you|commented on|liked your)\b",
    re.I,
)
_NEWS_RE = re.compile(
    r"\b(?:breaking news|newsletter|digest|morning brief|headlines|weather|weekly update|release notes)\b",
    re.I,
)
_LOW_NOISE_RE = re.compile(
    r"\b(?:promotion|sale|discount|unsubscribe|marketing|coupon|deal of the day|digest|newsletter)\b",
    re.I,
)
_RESPONSE_SIGNAL_RE = re.compile(
    r"\?|\b(?:please reply|let me know|can you|could you|rsvp|confirm|waiting for your|"
    r"respond by|get back to|need your approval|follow[\s-]?up)\b",
    re.I,
)


def _match_app_category(source_app: str, source_app_id: str) -> str:
    combined = f"{source_app} {source_app_id}".lower()
    if any(k in combined for k in ("telegram", "whatsapp", "signal", "outlook", "thunderbird", "mail", "messages")):
        return "personal_communication"
    if any(k in combined for k in ("teams", "slack", "zoom", "code", "visual studio")):
        return "work_academic"
    if any(k in combined for k in ("linkedin", "discord", "reddit", "twitter", "instagram")):
        return "social_media"
    if any(k in combined for k in ("calendar",)):
        return "calendar_meetings"
    if any(k in combined for k in ("security", "defender", "settings", "system", "vantage")):
        return "system_security"
    return ""


def _summarize_notification(title: str, body: str, source_app: str) -> str:
    clean_title = " ".join((title or "").strip().split())
    clean_body = " ".join((body or "").strip().split())
    prefix = f"[{source_app}] " if source_app else ""
    if clean_title and clean_body and clean_body.lower() != clean_title.lower():
        joined = f"{prefix}{clean_title}: {clean_body}"
    else:
        joined = f"{prefix}{clean_title or clean_body}"
    return joined[:220] + ("..." if len(joined) > 220 else "")


def classify_notification(
    title: str,
    body: str = "",
    *,
    source_app: str = "",
    source_app_id: str = "",
    category_hint: str = "",
    app_rule: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic classification across 10 categories, 4 severities, summaries, and suggested actions."""
    text = f"{title} {body}".strip()
    app_hint = _match_app_category(source_app, source_app_id)

    # Strict category matching (evidence-grounded)
    if category_hint in CATEGORIES:
        category = category_hint
    elif _FINANCE_EVIDENCE_RE.search(text) or _CRITICAL_FINANCE_RE.search(text):
        category = "finance_transactions"
    elif _CRITICAL_SECURITY_RE.search(text) or _SECURITY_SYSTEM_RE.search(text):
        category = "system_security"
    elif _CALENDAR_RE.search(text):
        category = "calendar_meetings"
    elif re.match(r"^(?:reminder|to-?do)\b", text, re.I) or "todoist" in f"{source_app} {source_app_id}".lower():
        category = "reminders_tasks"
    elif _RESEARCH_RE.search(text):
        category = "research_publications"
    elif _REMINDER_TASK_RE.search(text):
        category = "reminders_tasks"
    elif _WORK_ACADEMIC_RE.search(text):
        category = "work_academic"
    elif _SOCIAL_APP_RE.search(text):
        category = "social_media"
    elif _PERSONAL_COMM_RE.search(text):
        category = "personal_communication"
    elif app_hint:
        category = app_hint
    elif _NEWS_RE.search(text):
        category = "news_information"
    else:
        category = "other"

    # Severity / priority determination (never escalate without concrete evidence)
    if _CRITICAL_SECURITY_RE.search(text) or _CRITICAL_FINANCE_RE.search(text):
        severity = "critical"
    elif (
        _CALENDAR_RE.search(text)
        or _REMINDER_TASK_RE.search(text)
        or _RESEARCH_RE.search(text)
        or _FINANCE_EVIDENCE_RE.search(text)
        or re.search(r"\b(?:meeting|interview|offer|review|reviewer|contract|grant|deadline)\b", text, re.I)
    ):
        severity = "high"
    elif _LOW_NOISE_RE.search(text) or category == "news_information":
        severity = "low"
    else:
        severity = "normal"

    if app_rule:
        if app_rule.get("default_category") in CATEGORIES:
            category = str(app_rule["default_category"])
        override = str(app_rule.get("priority_override") or "").strip().lower()
        if override in _PRIORITY_TO_SEVERITY:
            severity = _PRIORITY_TO_SEVERITY[override]

    priority = _SEVERITY_TO_PRIORITY.get(severity, "normal")
    requires_response = bool(_RESPONSE_SIGNAL_RE.search(text)) or category == "personal_communication"

    actions: list[dict[str, str]] = []
    if severity in {"critical", "high"} or _REMINDER_TASK_RE.search(text) or requires_response:
        actions.append({"action": "create_task", "label": "Create follow-up task"})
        actions.append({"action": "propose_reminder", "label": "Schedule reminder"})
    if category in {"research_publications", "work_academic", "news_information"}:
        actions.append({"action": "save_knowledge", "label": "Save to Knowledge Library"})
    if not actions:
        actions.append({"action": "mark_read", "label": "Mark as read"})

    if severity == "critical":
        rec = "Critical alert requiring immediate review; create a task or inspect the originating app directly."
    elif severity == "high":
        rec = "Create a follow-up task or reminder so this deadline/request is not lost."
    elif severity == "low":
        rec = "Low-priority informational alert; safe to archive or review later."
    elif requires_response:
        rec = "Appears to ask a question or request a reply; review in the originating app (PermissionBroker required for supported MARDA senders)."
    else:
        rec = "Review when convenient or save useful notes to your Knowledge Library."

    return {
        "category": category,
        "severity": severity,
        "priority": priority,
        "recommendation": rec,
        "ai_summary": _summarize_notification(title, body, source_app),
        "suggested_actions": actions,
        "requires_response": requires_response,
    }


class NotificationService:
    """Common notification centre combining native Windows acquisition, desktop triage, scheduler, and Social Hub."""

    def __init__(self, database: DatabaseService, event_broker: Any | None = None) -> None:
        self._db = database
        self._events = event_broker

    # -------------------------------------------------------- App Rule Config
    def list_app_rules(self, owner_id: str) -> list[dict[str, Any]]:
        try:
            with self._db.connect() as connection:
                rows = connection.execute(
                    "SELECT * FROM notification_app_rules WHERE owner_id = ? ORDER BY app_pattern COLLATE NOCASE",
                    (owner_id,),
                ).fetchall()
            return [{**dict(r), "muted": bool(r["muted"]), "auto_archive": bool(r["auto_archive"])} for r in rows]
        except sqlite3.OperationalError:
            return []

    def upsert_app_rule(
        self,
        owner_id: str,
        *,
        app_pattern: str,
        default_category: str = "",
        priority_override: str = "",
        muted: bool = False,
        auto_archive: bool = False,
    ) -> dict[str, Any]:
        clean_pattern = (app_pattern or "").strip()
        if not clean_pattern:
            raise ValueError("app_pattern cannot be empty.")
        cat = default_category.strip()
        if cat and cat not in CATEGORIES:
            raise ValueError(f"Unsupported category '{cat}'.")
        prio = priority_override.strip().lower()
        if prio and prio not in _PRIORITY_TO_SEVERITY:
            raise ValueError("priority_override must be critical, urgent, high, normal, low, or blank.")
        with self._db.connect() as connection:
            existing = connection.execute(
                "SELECT id FROM notification_app_rules WHERE owner_id = ? AND app_pattern = ? COLLATE NOCASE",
                (owner_id, clean_pattern),
            ).fetchone()
            rule_id = existing["id"] if existing else str(uuid4())
            connection.execute(
                """
                INSERT INTO notification_app_rules
                    (id, owner_id, app_pattern, default_category, priority_override, muted, auto_archive)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id, app_pattern) DO UPDATE SET
                    default_category = excluded.default_category,
                    priority_override = excluded.priority_override,
                    muted = excluded.muted,
                    auto_archive = excluded.auto_archive,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (rule_id, owner_id, clean_pattern, cat, prio, 1 if muted else 0, 1 if auto_archive else 0),
            )
            row = connection.execute("SELECT * FROM notification_app_rules WHERE id = ?", (rule_id,)).fetchone()
        return {**dict(row), "muted": bool(row["muted"]), "auto_archive": bool(row["auto_archive"])}

    def delete_app_rule(self, owner_id: str, rule_id: str) -> bool:
        with self._db.connect() as connection:
            cur = connection.execute(
                "DELETE FROM notification_app_rules WHERE id = ? AND owner_id = ?",
                (rule_id, owner_id),
            )
            return cur.rowcount == 1

    def _matching_rule(self, owner_id: str, source_app: str, source_app_id: str, source: str) -> dict[str, Any] | None:
        haystack = f"{source_app} {source_app_id} {source}".lower()
        for rule in self.list_app_rules(owner_id):
            pat = str(rule["app_pattern"]).strip().lower()
            if pat and pat in haystack:
                return rule
        return None

    # ----------------------------------------------------------- Ingestion
    def publish(
        self,
        owner_id: str,
        *,
        source: str,
        title: str,
        body: str = "",
        category: str = "",
        priority: str | None = None,
        reference_type: str = "",
        reference_id: str = "",
        recommendation: str | None = None,
        event_key: str | None = None,
        source_app: str = "",
        source_app_id: str = "",
        native_notification_id: str = "",
        received_at: str | None = None,
        acquired_at: str | None = None,
        duplicate_fingerprint: str = "",
        metadata: dict[str, Any] | None = None,
        ai_summary: str | None = None,
        suggested_actions: list[dict[str, str]] | None = None,
        requires_response: bool | None = None,
        processing_status: str = "processed",
    ) -> tuple[dict[str, Any], bool]:
        """Insert a notification. Deduplicates by ``event_key`` and ``duplicate_fingerprint``."""
        resolved_app = source_app.strip() or (source.split(":", 1)[1] if ":" in source else source)
        rule = self._matching_rule(owner_id, resolved_app, source_app_id, source)
        if rule and rule.get("muted"):
            return {"id": "", "muted": True, "source_app": resolved_app, "title": title}, False

        classified = classify_notification(
            title,
            body,
            source_app=resolved_app,
            source_app_id=source_app_id,
            category_hint=category if category in CATEGORIES else "",
            app_rule=rule,
        )
        final_category = category if (category and category not in {"", "general", "desktop_notification"}) else classified["category"]
        if rule and rule.get("default_category") in CATEGORIES:
            final_category = str(rule["default_category"])

        if priority in _PRIORITY_TO_SEVERITY:
            final_severity = _PRIORITY_TO_SEVERITY[priority]
            final_priority = _SEVERITY_TO_PRIORITY[final_severity]
        else:
            final_severity = classified["severity"]
            final_priority = classified["priority"]

        final_rec = classified["recommendation"] if recommendation is None else recommendation
        final_summary = classified["ai_summary"] if ai_summary is None else ai_summary
        final_actions = classified["suggested_actions"] if suggested_actions is None else suggested_actions
        final_resp = classified["requires_response"] if requires_response is None else bool(requires_response)
        key = event_key or f"{source}:{reference_type}:{reference_id}:{title}"
        now_iso = self.now()
        notif_id = str(uuid4())
        auto_archived = 1 if (rule and rule.get("auto_archive")) else 0

        with self._db.connect() as connection:
            existing = connection.execute(
                "SELECT * FROM app_notifications WHERE owner_id = ? AND event_key = ?",
                (owner_id, key),
            ).fetchone()
            if existing is not None:
                return self._row(existing), False
            if duplicate_fingerprint:
                dup = connection.execute(
                    "SELECT * FROM app_notifications WHERE owner_id = ? AND duplicate_fingerprint = ?",
                    (owner_id, duplicate_fingerprint),
                ).fetchone()
                if dup is not None:
                    return self._row(dup), False

            connection.execute(
                """
                INSERT INTO app_notifications (
                    id, owner_id, source, category, priority, severity, title, body,
                    reference_type, reference_id, recommendation, event_key,
                    source_app, source_app_id, native_notification_id, received_at, acquired_at,
                    is_archived, is_dismissed, duplicate_fingerprint, metadata_json,
                    ai_summary, suggested_actions_json, requires_response, processing_status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
                """,
                (
                    notif_id,
                    owner_id,
                    source,
                    final_category,
                    final_priority,
                    final_severity,
                    title,
                    body,
                    reference_type,
                    reference_id,
                    final_rec,
                    key,
                    resolved_app,
                    source_app_id,
                    native_notification_id,
                    received_at or now_iso,
                    acquired_at or now_iso,
                    auto_archived,
                    duplicate_fingerprint,
                    json.dumps(metadata or {}, default=str),
                    final_summary,
                    json.dumps(final_actions, default=str),
                    1 if final_resp else 0,
                    processing_status if processing_status in {"pending", "processed", "failed"} else "processed",
                ),
            )
            row = connection.execute("SELECT * FROM app_notifications WHERE id = ?", (notif_id,)).fetchone()
        item = self._row(row)
        if self._events is not None:
            self._events.publish_all(
                "notification.created",
                {"id": item["id"], "title": title, "priority": final_priority, "severity": final_severity, "source": source, "source_app": resolved_app},
            )
        return item, True

    # ------------------------------------------------------------ Queries
    def get(self, owner_id: str, notification_id: str) -> dict[str, Any] | None:
        if notification_id.startswith("social:"):
            sid = notification_id[7:]
            with self._db.connect() as connection:
                r = connection.execute(
                    "SELECT * FROM social_notifications WHERE id = ? AND owner_id = ?",
                    (sid, owner_id),
                ).fetchone()
            return self._social_row(r) if r else None
        with self._db.connect() as connection:
            r = connection.execute(
                "SELECT * FROM app_notifications WHERE id = ? AND owner_id = ?",
                (notification_id, owner_id),
            ).fetchone()
        return self._row(r) if r else None

    def list(
        self,
        owner_id: str,
        *,
        unread_only: bool = False,
        source: str | None = None,
        category: str | None = None,
        priority: str | None = None,
        source_app: str | None = None,
        search: str | None = None,
        requires_response: bool | None = None,
        include_archived: bool = False,
        include_dismissed: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        with self._db.connect() as connection:
            clauses = ["owner_id = ?"]
            params: list[Any] = [owner_id]
            if unread_only:
                clauses.append("is_read = 0")
            if not include_archived:
                clauses.append("is_archived = 0")
            if not include_dismissed:
                clauses.append("is_dismissed = 0")
            if source:
                clauses.append("source = ?")
                params.append(source)
            if category:
                clauses.append("category = ?")
                params.append(category)
            if priority:
                p_norm = priority.lower()
                if p_norm in {"critical", "urgent"}:
                    clauses.append("(priority = 'urgent' OR severity = 'critical')")
                else:
                    clauses.append("priority = ?")
                    params.append(p_norm)
            if source_app:
                clauses.append("(LOWER(source_app) LIKE ? OR LOWER(source) LIKE ?)")
                pat = f"%{source_app.strip().lower()}%"
                params.extend([pat, pat])
            if requires_response is True:
                clauses.append("requires_response = 1")
            if search and search.strip():
                like = f"%{search.strip()}%"
                clauses.append("(title LIKE ? OR body LIKE ? OR source_app LIKE ? OR category LIKE ?)")
                params.extend([like, like, like, like])

            sql = f"SELECT * FROM app_notifications WHERE {' AND '.join(clauses)} ORDER BY COALESCE(received_at, created_at) DESC LIMIT ?"
            items += [self._row(r) for r in connection.execute(sql, [*params, limit * 2])]

            if source in (None, "social") and not include_archived:
                s_clauses = ["owner_id = ?"]
                s_params: list[Any] = [owner_id]
                if unread_only:
                    s_clauses.append("is_read = 0")
                for r in connection.execute(
                    f"SELECT * FROM social_notifications WHERE {' AND '.join(s_clauses)} ORDER BY created_at DESC LIMIT ?",
                    [*s_params, limit],
                ):
                    row_dict = self._social_row(r)
                    if category and row_dict["category"] != category:
                        continue
                    if priority:
                        p_norm = priority.lower()
                        if p_norm in {"critical", "urgent"}:
                            if row_dict["priority"] != "urgent":
                                continue
                        elif row_dict["priority"] != p_norm:
                            continue
                    if source_app and source_app.strip().lower() not in row_dict["source_app"].lower():
                        continue
                    if requires_response is True and not row_dict["requires_response"]:
                        continue
                    if search and search.strip():
                        hay = f"{row_dict['title']} {row_dict['body']} {row_dict['source_app']}".lower()
                        if search.strip().lower() not in hay:
                            continue
                    items.append(row_dict)

        items.sort(key=lambda i: (str(i.get("received_at") or i["created_at"]), i["id"]), reverse=True)
        return items[:limit]

    def summarize(
        self,
        owner_id: str,
        *,
        unread_only: bool = False,
        today_only: bool = False,
    ) -> dict[str, Any]:
        items = self.list(owner_id, unread_only=unread_only, limit=200)
        if today_only:
            today_str = datetime.now(timezone.utc).date().isoformat()
            items = [i for i in items if str(i.get("received_at") or i.get("created_at") or "")[:10] == today_str]
        by_app: dict[str, int] = {}
        by_cat: dict[str, int] = {}
        high_or_crit: list[dict[str, Any]] = []
        needs_reply: list[dict[str, Any]] = []
        for it in items:
            app = str(it.get("source_app") or it.get("source") or "MARDA")
            by_app[app] = by_app.get(app, 0) + 1
            cat = str(it.get("category") or "other")
            by_cat[cat] = by_cat.get(cat, 0) + 1
            if it.get("severity") in {"critical", "high"} or it.get("priority") in {"urgent", "high"}:
                high_or_crit.append(it)
            if it.get("requires_response"):
                needs_reply.append(it)
        top_highlights = [f"[{i.get('source_app') or i['source']}] {i['title']} ({i.get('severity') or i['priority']})" for i in (high_or_crit or items)[:5]]
        summary_text = (
            f"{len(items)} notification(s): {len(high_or_crit)} critical/high priority, {len(needs_reply)} may need follow-up."
            + (" Top: " + "; ".join(top_highlights) if top_highlights else "")
        )
        return {
            "total": len(items),
            "unread": sum(1 for i in items if not i.get("is_read")),
            "high_priority_count": len(high_or_crit),
            "requires_response_count": len(needs_reply),
            "by_app": by_app,
            "by_category": by_cat,
            "highlights": high_or_crit[:10],
            "summary_text": summary_text,
        }

    # ------------------------------------------------------------ Actions
    def mark_read(self, owner_id: str, notification_id: str) -> bool:
        with self._db.connect() as connection:
            if notification_id.startswith("social:"):
                cursor = connection.execute(
                    "UPDATE social_notifications SET is_read = 1 WHERE id = ? AND owner_id = ?",
                    (notification_id[7:], owner_id),
                )
            else:
                cursor = connection.execute(
                    "UPDATE app_notifications SET is_read = 1 WHERE id = ? AND owner_id = ?",
                    (notification_id, owner_id),
                )
        return cursor.rowcount == 1

    def archive(self, owner_id: str, notification_id: str) -> bool:
        if notification_id.startswith("social:"):
            return self.mark_read(owner_id, notification_id)
        with self._db.connect() as connection:
            cursor = connection.execute(
                "UPDATE app_notifications SET is_archived = 1, is_read = 1 WHERE id = ? AND owner_id = ?",
                (notification_id, owner_id),
            )
        return cursor.rowcount == 1

    def dismiss(
        self,
        owner_id: str,
        notification_id: str,
        *,
        windows_listener: Any | None = None,
    ) -> dict[str, Any]:
        item = self.get(owner_id, notification_id)
        if item is None:
            return {"ok": False, "native_dismissed": False, "reason": "Notification not found."}
        if notification_id.startswith("social:"):
            self.mark_read(owner_id, notification_id)
            return {"ok": True, "native_dismissed": False}
        native_res = {"ok": False}
        native_id = str(item.get("native_notification_id") or "")
        if windows_listener is not None and native_id:
            native_res = windows_listener.dismiss_native(owner_id, native_id)
        with self._db.connect() as connection:
            connection.execute(
                "UPDATE app_notifications SET is_dismissed = 1, is_archived = 1, is_read = 1 WHERE id = ? AND owner_id = ?",
                (notification_id, owner_id),
            )
        return {"ok": True, "native_dismissed": bool(native_res.get("ok")), "native_detail": native_res}

    def mark_all_read(self, owner_id: str) -> int:
        with self._db.connect() as connection:
            a = connection.execute(
                "UPDATE app_notifications SET is_read = 1 WHERE owner_id = ? AND is_read = 0 AND is_archived = 0",
                (owner_id,),
            ).rowcount
            b = connection.execute(
                "UPDATE social_notifications SET is_read = 1 WHERE owner_id = ? AND is_read = 0",
                (owner_id,),
            ).rowcount
        return a + b

    def clear_history(self, owner_id: str, *, read_only: bool = False) -> int:
        with self._db.connect() as connection:
            if read_only:
                a = connection.execute(
                    "DELETE FROM app_notifications WHERE owner_id = ? AND (is_read = 1 OR is_archived = 1 OR is_dismissed = 1)",
                    (owner_id,),
                ).rowcount
                b = connection.execute(
                    "DELETE FROM social_notifications WHERE owner_id = ? AND is_read = 1",
                    (owner_id,),
                ).rowcount
            else:
                a = connection.execute(
                    "DELETE FROM app_notifications WHERE owner_id = ?",
                    (owner_id,),
                ).rowcount
                b = connection.execute(
                    "DELETE FROM social_notifications WHERE owner_id = ?",
                    (owner_id,),
                ).rowcount
            connection.commit()
        cleared = int(a + b)
        if self._events is not None:
            try:
                self._events.publish(owner_id, None, "notifications.cleared", {"cleared": cleared, "read_only": read_only})
            except Exception:  # noqa: BLE001
                pass
        return cleared

    def unread_count(self, owner_id: str) -> int:
        with self._db.connect() as connection:
            a = connection.execute(
                "SELECT COUNT(*) AS c FROM app_notifications WHERE owner_id = ? AND is_read = 0 AND is_archived = 0 AND is_dismissed = 0",
                (owner_id,),
            ).fetchone()["c"]
            b = connection.execute(
                "SELECT COUNT(*) AS c FROM social_notifications WHERE owner_id = ? AND is_read = 0",
                (owner_id,),
            ).fetchone()["c"]
        return a + b

    def create_task_from_notification(
        self,
        owner_id: str,
        notification_id: str,
        tasks_service: Any,
    ) -> dict[str, Any]:
        item = self.get(owner_id, notification_id)
        if item is None:
            raise LookupError("Notification not found.")
        prio = "high" if item.get("priority") in {"urgent", "high"} else "normal"
        app = item.get("source_app") or item["source"]
        task = tasks_service.create_task(
            owner_id,
            title=f"Follow up [{app}]: {item['title'][:150]}",
            description=str(item.get("body") or item.get("ai_summary") or "")[:1000],
            priority=prio,
        )
        self.mark_read(owner_id, notification_id)
        return {"notification": item, "task": task}

    def propose_reminder_from_notification(
        self,
        owner_id: str,
        notification_id: str,
        planner_service: Any,
        *,
        when: datetime | None = None,
    ) -> dict[str, Any]:
        from datetime import timedelta

        item = self.get(owner_id, notification_id)
        if item is None:
            raise LookupError("Notification not found.")
        target_when = when or (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
        app = item.get("source_app") or item["source"]
        proposal = planner_service.propose_reminder(
            owner_id,
            title=f"Follow up [{app}]: {item['title'][:150]}",
            when=target_when,
            description=str(item.get("body") or "")[:400],
            requested_by="notifications",
        )
        return {"notification": item, "proposal": proposal}

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        data = dict(row)
        data["is_read"] = bool(data.get("is_read"))
        data["is_archived"] = bool(data.get("is_archived"))
        data["is_dismissed"] = bool(data.get("is_dismissed"))
        data["requires_response"] = bool(data.get("requires_response"))
        data["metadata"] = json.loads(data.pop("metadata_json", "{}") or "{}")
        data["suggested_actions"] = json.loads(data.pop("suggested_actions_json", "[]") or "[]")
        if not data.get("severity"):
            data["severity"] = _PRIORITY_TO_SEVERITY.get(str(data.get("priority") or "normal"), "normal")
        if not data.get("source_app"):
            src = str(data.get("source") or "")
            data["source_app"] = src.split(":", 1)[1] if ":" in src else src
        return data

    @staticmethod
    def _social_row(row: Any) -> dict[str, Any]:
        return {
            "id": f"social:{row['id']}",
            "source": "social",
            "source_app": str(row["platform"]).capitalize(),
            "source_app_id": str(row["platform"]),
            "native_notification_id": "",
            "category": "social_media",
            "priority": row["priority"],
            "severity": "critical" if row["priority"] == "urgent" else row["priority"],
            "title": row["title"],
            "body": row["body"],
            "reference_type": row["reference_type"],
            "reference_id": row["reference_id"],
            "recommendation": "",
            "ai_summary": f"[{str(row['platform']).capitalize()}] {row['title']}",
            "suggested_actions": [],
            "requires_response": str(row["category"]) in {"comment", "direct_message", "mention", "question"},
            "event_key": row["event_key"],
            "is_read": bool(row["is_read"]),
            "is_archived": False,
            "is_dismissed": False,
            "received_at": row["created_at"],
            "acquired_at": row["created_at"],
            "created_at": row["created_at"],
            "platform": row["platform"],
            "metadata": {},
            "processing_status": "processed",
        }

    @staticmethod
    def now() -> str:
        return datetime.now(timezone.utc).isoformat()
