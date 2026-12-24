from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from backend.core.config import Settings
from backend.database.connection import DatabaseService
from backend.services.personal.settings_store import SettingsStore

logger = logging.getLogger(__name__)

MEDIA_CATEGORIES = ("temporary_capture", "saved_media", "temporary_voice")
MEDIA_TYPES = ("screenshot", "camera_photo", "voice_audio", "research_image", "document")
ORIGIN_TYPES = ("confirmed_user_fact", "ai_inference", "project_decision", "workflow_rule")

_SECRET_KEYS = ("api_key", "apikey", "password", "passwd", "secret", "token", "authorization", "cookie")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def redact_sensitive(obj: Any) -> Any:
    """Recursively mask keys/strings that look like API keys, tokens, passwords, or secrets."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(sk in kl for sk in _SECRET_KEYS):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = redact_sensitive(v)
        return cleaned
    if isinstance(obj, list):
        return [redact_sensitive(item) for item in obj]
    if isinstance(obj, tuple):
        return [redact_sensitive(item) for item in obj]
    if isinstance(obj, str):
        text = obj
        if text.startswith("AQ.") or text.startswith("AIza") or "x-goog-api-key" in text.lower():
            return "[REDACTED]"
        return text
    return obj


def _dir_size(path: Path) -> tuple[int, int]:
    if not path.exists():
        return 0, 0
    total = 0
    count = 0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                total += int(item.stat().st_size)
                count += 1
            except OSError:
                pass
    return total, count


class StorageManager:
    """Unified registry for media lifecycles, conversations, curated long-term memory, and sanitized execution audits."""

    def __init__(
        self,
        database: DatabaseService,
        settings_store: SettingsStore,
        app_settings: Settings,
    ) -> None:
        self._db = database
        self._store = settings_store
        self._settings = app_settings

    def saved_media_dir(self) -> Path:
        path = self._settings.data_dir / "saved-media"
        path.mkdir(parents=True, exist_ok=True)
        return path

    # --------------------------------------------------------- Media Registry
    @staticmethod
    def _versioned_url(media_id: str, file_path: Path) -> str:
        try:
            ver = int(file_path.stat().st_mtime_ns)
        except OSError:
            ver = 0
        return f"/api/v1/personal/media/items/{media_id}/content?v={ver}"

    @classmethod
    def _serialize_media(cls, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        p = Path(str(d.get("file_path") or ""))
        exists = p.is_file()
        meta: dict[str, Any] = {}
        try:
            meta = json.loads(d.pop("metadata_json", "{}") or "{}")
        except ValueError:
            meta = {}
        d["metadata"] = meta
        d["is_pinned"] = bool(d.get("is_pinned"))
        d["exists_on_disk"] = exists
        d["url"] = cls._versioned_url(str(d["media_id"]), p) if exists and not d.get("deleted_at") else ""
        return d

    def register_media(
        self,
        owner_id: str,
        *,
        media_type: str,
        category: str,
        source: str,
        file_path: str | Path,
        title: str = "",
        mime_type: str = "image/png",
        width: int = 0,
        height: int = 0,
        conversation_id: str = "",
        is_pinned: bool = False,
        ttl_hours: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if category not in MEDIA_CATEGORIES:
            raise ValueError(f"Unsupported media category '{category}'.")
        p = Path(file_path).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Cannot register missing media file: {p}")
        size = int(p.stat().st_size)

        if width <= 0 and mime_type.startswith("image/"):
            try:
                with Image.open(p) as im:
                    width, height = im.size
            except (OSError, UnidentifiedImageError):
                pass

        now = datetime.now(timezone.utc)
        created_iso = now.isoformat()
        if category == "saved_media" or is_pinned:
            expires_iso = None
            policy = "permanent"
        else:
            hours = ttl_hours if ttl_hours is not None else (
                self._store.temp_voice_retention_hours(owner_id)
                if category == "temporary_voice"
                else self._store.temp_capture_retention_hours(owner_id)
            )
            expires_iso = (now + timedelta(hours=max(1, int(hours)))).isoformat()
            policy = f"temporary_{hours}h"

        media_id = str(uuid.uuid4())
        clean_title = (title or p.name)[:200]
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO media_registry (
                    media_id, owner_id, media_type, category, source, title,
                    file_path, mime_type, file_size, width, height, created_at,
                    expires_at, retention_policy, is_pinned, conversation_id, metadata_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    media_id,
                    owner_id,
                    media_type,
                    category,
                    source,
                    clean_title,
                    str(p),
                    mime_type,
                    size,
                    int(width),
                    int(height),
                    created_iso,
                    expires_iso,
                    policy,
                    1 if (is_pinned or category == "saved_media") else 0,
                    conversation_id[:120],
                    json.dumps(redact_sensitive(metadata or {}), default=str)[:4000],
                ),
            )
            row = conn.execute("SELECT * FROM media_registry WHERE media_id = ?", (media_id,)).fetchone()
        return self._serialize_media(row)

    def get_media(self, owner_id: str, media_id: str) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM media_registry WHERE media_id = ? AND owner_id = ? AND deleted_at IS NULL",
                (media_id, owner_id),
            ).fetchone()
        if row is None:
            return None
        item = self._serialize_media(row)
        if not item["exists_on_disk"]:
            return None
        exp = _parse_iso(item.get("expires_at"))
        if exp is not None and exp <= datetime.now(timezone.utc) and not item["is_pinned"]:
            return None
        return item

    def get_media_file(self, owner_id: str, media_id: str) -> tuple[dict[str, Any], Path] | None:
        item = self.get_media(owner_id, media_id)
        if item is None:
            return None
        p = Path(item["file_path"]).resolve()
        if not p.is_file():
            return None
        return item, p

    def list_media(
        self,
        owner_id: str,
        *,
        category: str | None = None,
        media_type: str | None = None,
        search: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = ["owner_id = ?", "deleted_at IS NULL"]
        params: list[Any] = [owner_id]
        if category:
            clauses.append("category = ?")
            params.append(category)
        if media_type:
            clauses.append("media_type = ?")
            params.append(media_type)
        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(title LIKE ? OR source LIKE ? OR media_type LIKE ?)")
            params.extend([like, like, like])
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM media_registry WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                [*params, max(1, min(int(limit), 200))],
            ).fetchall()

        now = datetime.now(timezone.utc)
        out: list[dict[str, Any]] = []
        stale_ids: list[str] = []
        for row in rows:
            item = self._serialize_media(row)
            exp = _parse_iso(item.get("expires_at"))
            is_expired = exp is not None and exp <= now and not item["is_pinned"]
            if not item["exists_on_disk"] or is_expired:
                stale_ids.append(str(item["media_id"]))
                continue
            out.append(item)

        if stale_ids:
            with self._db.connect() as conn:
                now_str = _now_iso()
                for sid in stale_ids:
                    conn.execute("UPDATE media_registry SET deleted_at = ? WHERE media_id = ? AND deleted_at IS NULL", (now_str, sid))
        return out

    def save_media(self, owner_id: str, media_id: str, *, title: str | None = None) -> dict[str, Any]:
        """Promote a temporary capture into persistent saved-media storage and verify integrity."""
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM media_registry WHERE media_id = ? AND owner_id = ? AND deleted_at IS NULL",
                (media_id, owner_id),
            ).fetchone()
        if row is None:
            raise LookupError("Media item not found or already deleted.")
        src = Path(str(row["file_path"])).resolve()
        if not src.is_file():
            raise FileNotFoundError("Source capture file is missing from disk.")

        dest_dir = self.saved_media_dir()
        dest = (dest_dir / src.name).resolve()
        if dest != src:
            if dest.exists():
                stem = src.stem
                dest = (dest_dir / f"{stem}-{uuid.uuid4().hex[:6]}{src.suffix}").resolve()
            shutil.copy2(src, dest)
            if str(row["mime_type"]).startswith("image/"):
                with Image.open(dest) as im:
                    im.verify()
            try:
                src.unlink(missing_ok=True)
            except OSError:
                pass
        elif str(row["mime_type"]).startswith("image/"):
            with Image.open(dest) as im:
                im.verify()

        new_title = (title or row["title"] or dest.name).strip()[:200]
        with self._db.connect() as conn:
            conn.execute(
                """
                UPDATE media_registry
                SET category = 'saved_media',
                    title = ?,
                    file_path = ?,
                    file_size = ?,
                    expires_at = NULL,
                    retention_policy = 'permanent',
                    is_pinned = 1
                WHERE media_id = ? AND owner_id = ?
                """,
                (new_title, str(dest), int(dest.stat().st_size), media_id, owner_id),
            )
            updated = conn.execute("SELECT * FROM media_registry WHERE media_id = ?", (media_id,)).fetchone()
        return self._serialize_media(updated)

    def rename_media(self, owner_id: str, media_id: str, title: str) -> dict[str, Any]:
        clean = (title or "").strip()[:200]
        if not clean:
            raise ValueError("Title cannot be empty.")
        with self._db.connect() as conn:
            cur = conn.execute(
                "UPDATE media_registry SET title = ? WHERE media_id = ? AND owner_id = ? AND deleted_at IS NULL",
                (clean, media_id, owner_id),
            )
            if cur.rowcount == 0:
                raise LookupError("Media item not found.")
            row = conn.execute("SELECT * FROM media_registry WHERE media_id = ?", (media_id,)).fetchone()
        return self._serialize_media(row)

    def delete_media(self, owner_id: str, media_id: str) -> dict[str, Any]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM media_registry WHERE media_id = ? AND owner_id = ? AND deleted_at IS NULL",
                (media_id, owner_id),
            ).fetchone()
        if row is None:
            raise LookupError("Media item not found or already deleted.")

        p = Path(str(row["file_path"])).resolve()
        if p.exists():
            p.unlink()
        if p.exists():
            raise OSError(f"Failed to remove media file from disk: {p}")

        deleted_at = _now_iso()
        with self._db.connect() as conn:
            conn.execute(
                "UPDATE media_registry SET deleted_at = ? WHERE media_id = ? AND owner_id = ?",
                (deleted_at, media_id, owner_id),
            )
        return {"deleted": True, "media_id": media_id, "file_removed": not p.exists(), "deleted_at": deleted_at}

    def clear_temporary_media(
        self,
        owner_id: str,
        *,
        expired_only: bool = False,
        categories: tuple[str, ...] = ("temporary_capture", "temporary_voice"),
    ) -> dict[str, Any]:
        allowed_cats = tuple(c for c in categories if c in ("temporary_capture", "temporary_voice"))
        if not allowed_cats:
            return {"removed_count": 0, "freed_bytes": 0, "skipped_saved": True}

        placeholders = ", ".join("?" for _ in allowed_cats)
        with self._db.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM media_registry
                WHERE owner_id = ? AND deleted_at IS NULL AND is_pinned = 0 AND category IN ({placeholders})
                """,
                [owner_id, *allowed_cats],
            ).fetchall()

        now = datetime.now(timezone.utc)
        removed_ids: list[str] = []
        freed = 0
        errors: list[str] = []
        for r in rows:
            exp = _parse_iso(r["expires_at"])
            if expired_only and (exp is None or exp > now):
                continue
            p = Path(str(r["file_path"]))
            size = int(r["file_size"] or 0)
            try:
                if p.is_file():
                    size = int(p.stat().st_size)
                    p.unlink()
                if not p.exists():
                    removed_ids.append(str(r["media_id"]))
                    freed += size
                else:
                    errors.append(f"Could not delete {p.name}")
            except OSError as exc:
                errors.append(f"{p.name}: {exc}")

        if removed_ids:
            now_str = _now_iso()
            with self._db.connect() as conn:
                for mid in removed_ids:
                    conn.execute(
                        "UPDATE media_registry SET deleted_at = ? WHERE media_id = ? AND owner_id = ?",
                        (now_str, mid, owner_id),
                    )
        return {
            "removed_count": len(removed_ids),
            "freed_bytes": freed,
            "expired_only": expired_only,
            "errors": errors,
        }

    # --------------------------------------------------------- Conversations
    def ensure_conversation(
        self,
        owner_id: str,
        conversation_id: str,
        *,
        title: str = "",
        channel: str = "voice",
    ) -> dict[str, Any]:
        cid = (conversation_id or "voice-default").strip()[:120]
        now = _now_iso()
        clean_title = (title or f"Conversation ({cid})").strip()[:160]
        with self._db.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM agent_conversations WHERE conversation_id = ? AND owner_id = ?",
                (cid, owner_id),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO agent_conversations (conversation_id, owner_id, title, channel, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (cid, owner_id, clean_title, channel[:40], now, now),
                )
            else:
                conn.execute(
                    "UPDATE agent_conversations SET updated_at = ? WHERE conversation_id = ? AND owner_id = ?",
                    (now, cid, owner_id),
                )
            row = conn.execute("SELECT * FROM agent_conversations WHERE conversation_id = ?", (cid,)).fetchone()
        return dict(row)

    def list_conversations(self, owner_id: str, *, search: str = "", limit: int = 40) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            # Merge explicit agent_conversations rows with any orphan turns from pre-015 sessions
            orphan_rows = conn.execute(
                """
                SELECT t.conversation_id, MIN(t.created_at) AS first_at, MAX(t.created_at) AS last_at,
                       MAX(t.channel) AS channel, MIN(t.user_message) AS first_msg
                FROM agent_conversation_turns t
                LEFT JOIN agent_conversations c
                  ON c.conversation_id = t.conversation_id AND c.owner_id = t.owner_id
                WHERE t.owner_id = ? AND c.conversation_id IS NULL
                GROUP BY t.conversation_id
                """,
                (owner_id,),
            ).fetchall()
            for orph in orphan_rows:
                title = str(orph["first_msg"] or orph["conversation_id"])[:70]
                conn.execute(
                    """
                    INSERT OR IGNORE INTO agent_conversations (conversation_id, owner_id, title, channel, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (orph["conversation_id"], owner_id, title, orph["channel"] or "voice", orph["first_at"], orph["last_at"]),
                )

            clauses = ["c.owner_id = ?"]
            params: list[Any] = [owner_id]
            if search.strip():
                like = f"%{search.strip()}%"
                clauses.append(
                    "(c.title LIKE ? OR c.conversation_id LIKE ? OR EXISTS ("
                    "SELECT 1 FROM agent_conversation_turns t2 "
                    "WHERE t2.owner_id = c.owner_id AND t2.conversation_id = c.conversation_id "
                    "AND (t2.user_message LIKE ? OR t2.assistant_reply LIKE ?)))"
                )
                params.extend([like, like, like, like])
            rows = conn.execute(
                f"""
                SELECT c.conversation_id, c.title, c.channel, c.created_at, c.updated_at,
                       COUNT(t.id) AS turn_count,
                       MAX(t.user_message) AS last_user_message
                FROM agent_conversations c
                LEFT JOIN agent_conversation_turns t
                  ON t.conversation_id = c.conversation_id AND t.owner_id = c.owner_id
                WHERE {' AND '.join(clauses)}
                GROUP BY c.conversation_id
                ORDER BY c.updated_at DESC
                LIMIT ?
                """,
                [*params, max(1, min(int(limit), 100))],
            ).fetchall()
        return [dict(r) for r in rows]

    def rename_conversation(self, owner_id: str, conversation_id: str, title: str) -> dict[str, Any]:
        clean = (title or "").strip()[:160]
        if not clean:
            raise ValueError("Conversation title cannot be empty.")
        with self._db.connect() as conn:
            cur = conn.execute(
                "UPDATE agent_conversations SET title = ?, updated_at = ? WHERE conversation_id = ? AND owner_id = ?",
                (clean, _now_iso(), conversation_id, owner_id),
            )
            if cur.rowcount == 0:
                raise LookupError("Conversation not found.")
            row = conn.execute("SELECT * FROM agent_conversations WHERE conversation_id = ?", (conversation_id,)).fetchone()
        return dict(row)

    def delete_conversation(self, owner_id: str, conversation_id: str) -> dict[str, Any]:
        with self._db.connect() as conn:
            c1 = conn.execute(
                "DELETE FROM agent_conversation_turns WHERE owner_id = ? AND conversation_id = ?",
                (owner_id, conversation_id),
            ).rowcount
            c2 = conn.execute(
                "DELETE FROM agent_conversations WHERE owner_id = ? AND conversation_id = ?",
                (owner_id, conversation_id),
            ).rowcount
        return {"deleted": bool(c1 or c2), "conversation_id": conversation_id, "turns_deleted": c1}

    def delete_all_conversations(self, owner_id: str, *, confirm: bool = False) -> dict[str, Any]:
        if not confirm:
            raise ValueError("Explicit confirmation (confirm=true) is required to delete all conversations.")
        with self._db.connect() as conn:
            c1 = conn.execute("DELETE FROM agent_conversation_turns WHERE owner_id = ?", (owner_id,)).rowcount
            c2 = conn.execute("DELETE FROM agent_conversations WHERE owner_id = ?", (owner_id,)).rowcount
        return {"deleted_conversations": c2, "deleted_turns": c1}

    # --------------------------------------------------------- Long-Term Memory
    def create_memory(
        self,
        owner_id: str,
        *,
        content: str,
        topic: str = "general",
        category: str = "preference",
        origin_type: str = "confirmed_user_fact",
        source_conversation_id: str = "",
        source_excerpt: str = "",
    ) -> dict[str, Any]:
        clean = (content or "").strip()[:2000]
        if not clean:
            raise ValueError("Memory content cannot be empty.")
        if origin_type not in ORIGIN_TYPES:
            origin_type = "confirmed_user_fact"
        mem_id = str(uuid.uuid4())
        now = _now_iso()
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO long_term_memories (
                    id, owner_id, topic, category, content, origin_type,
                    source_conversation_id, source_excerpt, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mem_id,
                    owner_id,
                    (topic or "general").strip()[:100],
                    (category or "preference").strip()[:60],
                    clean,
                    origin_type,
                    source_conversation_id[:120],
                    source_excerpt[:400],
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM long_term_memories WHERE id = ?", (mem_id,)).fetchone()
        return dict(row)

    def list_memories(
        self,
        owner_id: str,
        *,
        query: str = "",
        topic: str = "",
        origin_type: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        if topic.strip():
            clauses.append("topic = ? COLLATE NOCASE")
            params.append(topic.strip())
        if origin_type.strip():
            clauses.append("origin_type = ?")
            params.append(origin_type.strip())
        if query.strip():
            like = f"%{query.strip()}%"
            clauses.append("(topic LIKE ? OR content LIKE ? OR source_excerpt LIKE ?)")
            params.extend([like, like, like])
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM long_term_memories WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT ?",
                [*params, max(1, min(int(limit), 200))],
            ).fetchall()
        return [dict(r) for r in rows]

    def update_memory(
        self,
        owner_id: str,
        memory_id: str,
        *,
        content: str | None = None,
        topic: str | None = None,
        origin_type: str | None = None,
    ) -> dict[str, Any]:
        updates: list[str] = []
        params: list[Any] = []
        if content is not None:
            clean = content.strip()[:2000]
            if not clean:
                raise ValueError("Memory content cannot be empty.")
            updates.append("content = ?")
            params.append(clean)
        if topic is not None:
            updates.append("topic = ?")
            params.append((topic.strip() or "general")[:100])
        if origin_type is not None and origin_type in ORIGIN_TYPES:
            updates.append("origin_type = ?")
            params.append(origin_type)
        if not updates:
            raise ValueError("No fields to update.")
        updates.append("updated_at = ?")
        params.append(_now_iso())
        params.extend([memory_id, owner_id])
        with self._db.connect() as conn:
            cur = conn.execute(
                f"UPDATE long_term_memories SET {', '.join(updates)} WHERE id = ? AND owner_id = ?",
                params,
            )
            if cur.rowcount == 0:
                raise LookupError("Memory item not found.")
            row = conn.execute("SELECT * FROM long_term_memories WHERE id = ?", (memory_id,)).fetchone()
        return dict(row)

    def delete_memory(self, owner_id: str, memory_id: str) -> dict[str, Any]:
        with self._db.connect() as conn:
            cur = conn.execute("DELETE FROM long_term_memories WHERE id = ? AND owner_id = ?", (memory_id, owner_id))
        if cur.rowcount == 0:
            raise LookupError("Memory item not found.")
        return {"deleted": True, "id": memory_id}

    def forget_topic(self, owner_id: str, topic: str) -> dict[str, Any]:
        needle = (topic or "").strip()
        if not needle:
            raise ValueError("Topic cannot be empty.")
        like = f"%{needle}%"
        with self._db.connect() as conn:
            cur = conn.execute(
                "DELETE FROM long_term_memories WHERE owner_id = ? AND (topic LIKE ? OR content LIKE ?)",
                (owner_id, like, like),
            )
        return {"deleted_count": cur.rowcount, "topic": needle}

    def clear_memories(self, owner_id: str, *, confirm: bool = False) -> dict[str, Any]:
        if not confirm:
            raise ValueError("Explicit confirmation (confirm=true) is required to clear all memories.")
        with self._db.connect() as conn:
            cur = conn.execute("DELETE FROM long_term_memories WHERE owner_id = ?", (owner_id,))
        return {"deleted_count": cur.rowcount}

    def relevant_memories(self, owner_id: str, query_text: str, *, limit: int = 6) -> list[dict[str, Any]]:
        all_items = self.list_memories(owner_id, limit=60)
        if not all_items:
            return []
        q_words = {w for w in (query_text or "").lower().split() if len(w) >= 3}
        scored: list[tuple[float, dict[str, Any]]] = []
        for idx, m in enumerate(all_items):
            hay = f"{m['topic']} {m['content']}".lower()
            overlap = sum(1 for w in q_words if w in hay)
            pin_bonus = 1.5 if m["origin_type"] == "confirmed_user_fact" else 0.5
            recency_bonus = max(0.0, 1.0 - idx * 0.03)
            scored.append((overlap * 3.0 + pin_bonus + recency_bonus, m))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [m for _, m in scored[:limit]]

    # --------------------------------------------------------- Tool Execution Audit
    def record_tool_execution(
        self,
        owner_id: str,
        *,
        execution_id: str,
        conversation_id: str,
        user_request: str,
        tool_name: str,
        arguments: dict[str, Any],
        permission_decision: str,
        status: str,
        success: bool,
        verified: bool,
        verification_method: str,
        evidence: dict[str, Any] | None = None,
        error: str = "",
    ) -> dict[str, Any]:
        safe_args = redact_sensitive(arguments or {})
        safe_ev = redact_sensitive(evidence or {})
        safe_req = str(redact_sensitive(user_request[:1000]))
        now = _now_iso()
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO tool_execution_audit (
                    execution_id, owner_id, conversation_id, user_request, tool_name,
                    arguments_json, permission_decision, status, success, verified,
                    verification_method, evidence_json, error, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    execution_id[:80],
                    owner_id,
                    conversation_id[:120],
                    safe_req,
                    tool_name[:120],
                    json.dumps(safe_args, default=str)[:4000],
                    permission_decision[:60],
                    status[:40],
                    1 if success else 0,
                    1 if verified else 0,
                    verification_method[:160],
                    json.dumps(safe_ev, default=str)[:4000],
                    str(redact_sensitive(error))[:1000],
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tool_execution_audit WHERE execution_id = ?", (execution_id[:80],)).fetchone()
        return self._serialize_audit(row)

    @staticmethod
    def _serialize_audit(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        d["success"] = bool(d.get("success"))
        d["verified"] = bool(d.get("verified"))
        for src, dst in (("arguments_json", "arguments"), ("evidence_json", "evidence")):
            try:
                d[dst] = json.loads(d.pop(src, "{}") or "{}")
            except ValueError:
                d[dst] = {}
        return d

    def list_tool_executions(
        self,
        owner_id: str,
        *,
        tool_name: str = "",
        status: str = "",
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        clauses = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        if tool_name.strip():
            clauses.append("tool_name LIKE ?")
            params.append(f"%{tool_name.strip()}%")
        if status.strip():
            clauses.append("status = ?")
            params.append(status.strip())
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM tool_execution_audit WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                [*params, max(1, min(int(limit), 200))],
            ).fetchall()
        return [self._serialize_audit(r) for r in rows]

    # --------------------------------------------------------- Storage Summary & Safe Cleanup
    def storage_summary(self, owner_id: str) -> dict[str, Any]:
        data_dir = self._settings.data_dir
        saved_bytes, saved_files = _dir_size(self.saved_media_dir())
        shots_bytes, shots_files = _dir_size(data_dir / "screenshots")
        snaps_bytes, snaps_files = _dir_size(data_dir / "camera-snapshots")
        voice_bytes, voice_files = _dir_size(data_dir / "voice-samples")
        tts_bytes, tts_files = _dir_size(data_dir / "tts-audio")
        logs_bytes, logs_files = _dir_size(data_dir / "logs")
        db_bytes = int(self._settings.database_path.stat().st_size) if self._settings.database_path.is_file() else 0

        with self._db.connect() as conn:
            conv_count = int(conn.execute("SELECT COUNT(*) FROM agent_conversations WHERE owner_id = ?", (owner_id,)).fetchone()[0])
            turn_row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(user_message) + LENGTH(assistant_reply) + LENGTH(tool_calls_json) + LENGTH(tool_results_json)), 0) "
                "FROM agent_conversation_turns WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
            mem_row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(topic) + LENGTH(content) + LENGTH(source_excerpt)), 0) "
                "FROM long_term_memories WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
            know_row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(title) + LENGTH(content) + LENGTH(summary)), 0) "
                "FROM knowledge_items WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
            audit_count = int(conn.execute("SELECT COUNT(*) FROM tool_execution_audit WHERE owner_id = ?", (owner_id,)).fetchone()[0])
            saved_reg = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(file_size), 0) FROM media_registry WHERE owner_id = ? AND deleted_at IS NULL AND category = 'saved_media'",
                (owner_id,),
            ).fetchone()
            temp_reg = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(file_size), 0) FROM media_registry WHERE owner_id = ? AND deleted_at IS NULL AND category = 'temporary_capture'",
                (owner_id,),
            ).fetchone()

        temp_cap_bytes = shots_bytes + snaps_bytes
        temp_voice_bytes = voice_bytes + tts_bytes
        total_disk_bytes = db_bytes + saved_bytes + temp_cap_bytes + temp_voice_bytes + logs_bytes

        return {
            "conversation_history": {"conversations": conv_count, "turns": int(turn_row[0]), "estimated_bytes": int(turn_row[1])},
            "long_term_memory": {"count": int(mem_row[0]), "estimated_bytes": int(mem_row[1])},
            "knowledge_library": {"count": int(know_row[0]), "estimated_bytes": int(know_row[1])},
            "saved_media": {"count": int(saved_reg[0]) or saved_files, "disk_files": saved_files, "bytes": saved_bytes},
            "temporary_media": {"count": int(temp_reg[0]) or (shots_files + snaps_files), "disk_files": shots_files + snaps_files, "bytes": temp_cap_bytes},
            "voice_recordings": {"disk_files": voice_files + tts_files, "bytes": temp_voice_bytes},
            "logs_and_audit": {"audit_records": audit_count, "log_files": logs_files, "bytes": logs_bytes},
            "database": {"path": str(self._settings.database_path), "bytes": db_bytes},
            "total_marda_bytes": total_disk_bytes,
            "retention": {
                "knowledge_retention_days": self._store.retention_days(owner_id),
                "temp_capture_retention_hours": self._store.temp_capture_retention_hours(owner_id),
                "temp_voice_retention_hours": self._store.temp_voice_retention_hours(owner_id),
            },
        }
