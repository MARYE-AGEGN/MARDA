from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from backend.database.connection import DatabaseService
from backend.services.personal.text import content_hash, normalize_url, rank

KINDS = (
    "paper", "article", "social_discussion", "reddit_post", "telegram_message",
    "linkedin_discussion", "link", "document", "note", "media", "idea",
    "explanation", "opportunity", "decision", "lesson", "email", "other",
)
_COLUMNS = (
    "id, kind, title, content, summary, url, origin, origin_ref, topic, project_id, "
    "user_notes, source_date, retention_days, created_at, updated_at"
)
_K_COLUMNS = ", ".join(f"k.{part.strip()}" for part in _COLUMNS.split(","))
_FTS_TOKEN_RE = re.compile(r"[0-9A-Za-z_]{2,}")


def build_fts5_query(query: str) -> str:
    """Build a safe OR-joined FTS5 MATCH expression with sanitized quoted tokens."""
    seen: list[str] = []
    for match in _FTS_TOKEN_RE.findall(query or ""):
        token = match.lower()
        if token not in seen:
            seen.append(token)
        if len(seen) >= 12:
            break
    if not seen:
        return ""
    return " OR ".join(f'"{tok}"' for tok in seen)


class KnowledgeError(ValueError):
    pass


class KnowledgeDuplicateError(KnowledgeError):
    def __init__(self, existing_id: str) -> None:
        super().__init__("This item is already in the knowledge library.")
        self.existing_id = existing_id


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class KnowledgeLibraryService:
    """Single shared memory for research, discussions, notes, ideas and decisions."""

    def __init__(self, database: DatabaseService) -> None:
        self._db = database

    # ------------------------------------------------------------------ create
    def create_item(
        self,
        owner_id: str,
        *,
        title: str,
        kind: str = "note",
        content: str = "",
        summary: str = "",
        url: str = "",
        origin: str = "manual",
        origin_ref: str = "",
        topic: str = "",
        project_id: str | None = None,
        user_notes: str = "",
        source_date: str | None = None,
        tags: list[str] | None = None,
        retention_days: int | None = None,
        on_duplicate: str = "reject",
    ) -> dict[str, Any]:
        title = (title or "").strip()
        if not title or len(title) > 300:
            raise KnowledgeError("Title must be between 1 and 300 characters.")
        if kind not in KINDS:
            raise KnowledgeError(f"Unknown item kind '{kind}'.")
        canonical = normalize_url(url) if url.strip() else content_hash(title, content)
        item_id = str(uuid4())
        with self._db.connect() as connection:
            existing = connection.execute(
                "SELECT id FROM knowledge_items WHERE owner_id = ? AND canonical_key = ?",
                (owner_id, canonical),
            ).fetchone()
            if existing is not None:
                if on_duplicate == "merge":
                    return self.update_item(
                        owner_id,
                        existing["id"],
                        user_notes=user_notes or None,
                        tags=tags,
                        merge_tags=True,
                    ) or {}
                raise KnowledgeDuplicateError(existing["id"])
            self._check_project(connection, owner_id, project_id)
            connection.execute(
                """
                INSERT INTO knowledge_items
                    (id, owner_id, kind, title, content, summary, url, canonical_key,
                     content_hash, origin, origin_ref, topic, project_id, user_notes,
                     source_date, retention_days)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id, owner_id, kind, title, content, summary, url.strip(), canonical,
                    content_hash(title, content), origin, origin_ref, topic.strip(), project_id,
                    user_notes, source_date or _now(), retention_days,
                ),
            )
            self._replace_tags(connection, item_id, tags or [])
        created = self.get_item(owner_id, item_id)
        assert created is not None
        return created

    # -------------------------------------------------------------------- read
    def get_item(self, owner_id: str, item_id: str) -> dict[str, Any] | None:
        with self._db.connect() as connection:
            row = connection.execute(
                f"SELECT {_COLUMNS} FROM knowledge_items WHERE owner_id = ? AND id = ?",
                (owner_id, item_id),
            ).fetchone()
            if row is None:
                return None
            return self._serialize(connection, row)

    def has_fts5(self) -> bool:
        with self._db.connect() as connection:
            return self._table_exists(connection, "knowledge_items_fts")

    def list_items(
        self,
        owner_id: str,
        *,
        query: str = "",
        kind: str | None = None,
        origin: str | None = None,
        tag: str | None = None,
        topic: str | None = None,
        project_id: str | None = None,
        collection_id: str | None = None,
        semantic: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        filter_clauses = ["k.owner_id = ?"]
        filter_params: list[Any] = [owner_id]
        for column, value in (("kind", kind), ("origin", origin), ("project_id", project_id)):
            if value:
                filter_clauses.append(f"k.{column} = ?")
                filter_params.append(value)
        if topic:
            filter_clauses.append("k.topic = ? COLLATE NOCASE")
            filter_params.append(topic)
        if tag:
            filter_clauses.append("k.id IN (SELECT item_id FROM knowledge_item_tags WHERE tag = ? COLLATE NOCASE)")
            filter_params.append(tag)
        if collection_id:
            filter_clauses.append("k.id IN (SELECT item_id FROM knowledge_collection_items WHERE collection_id = ?)")
            filter_params.append(collection_id)
        where_sql = " AND ".join(filter_clauses)

        clean_query = query.strip()
        if not clean_query:
            sql = f"SELECT {_K_COLUMNS} FROM knowledge_items k WHERE {where_sql} ORDER BY k.updated_at DESC LIMIT ?"
            with self._db.connect() as connection:
                rows = connection.execute(sql, [*filter_params, max(1, int(limit))]).fetchall()
                tags = self._get_tags(connection, [r["id"] for r in rows])
            return [self._row_to_item(r, tags.get(r["id"], [])) for r in rows]

        fts_expr = build_fts5_query(clean_query)
        needle = clean_query.lower()
        results_by_id: dict[str, dict[str, Any]] = {}

        with self._db.connect() as connection:
            if fts_expr and self._table_exists(connection, "knowledge_items_fts"):
                try:
                    fts_sql = (
                        f"SELECT {_K_COLUMNS}, "
                        "bm25(knowledge_items_fts, 0.0, 0.0, 0.0, 0.0, 5.0, 3.0, 2.0, 1.0, 1.5) AS bm25_rank "
                        "FROM knowledge_items_fts "
                        "JOIN knowledge_items k ON k.id = knowledge_items_fts.item_id "
                        f"WHERE knowledge_items_fts MATCH ? AND {where_sql} "
                        "ORDER BY bm25_rank ASC "
                        "LIMIT ?"
                    )
                    fts_rows = connection.execute(
                        fts_sql,
                        [fts_expr, *filter_params, max(50, limit * 3)],
                    ).fetchall()
                    tags = self._get_tags(connection, [r["id"] for r in fts_rows])
                    for row in fts_rows:
                        item = self._row_to_item(row, tags.get(row["id"], []))
                        item_tags = " ".join(item["tags"]).lower()
                        haystack = f"{item['title']} {item['summary']} {item['content']} {item['user_notes']} {item['url']} {item_tags}".lower()
                        literal = needle in haystack
                        bm25_score = max(0.01, -float(row["bm25_rank"] or 0.0))
                        score = bm25_score + (1.0 if literal else 0.0)
                        results_by_id[item["id"]] = {
                            **item,
                            "score": round(score, 4),
                            "match": "literal" if literal else "fts5_bm25",
                        }
                except sqlite3.OperationalError:
                    results_by_id.clear()

            if len(results_by_id) < limit:
                fallback_sql = f"SELECT {_K_COLUMNS} FROM knowledge_items k WHERE {where_sql} ORDER BY k.updated_at DESC LIMIT 1000"
                rows = connection.execute(fallback_sql, filter_params).fetchall()
                tags = self._get_tags(connection, [r["id"] for r in rows])
                items = [self._row_to_item(r, tags.get(r["id"], [])) for r in rows]
                unmatched = [i for i in items if i["id"] not in results_by_id]
                docs = [
                    (
                        i["id"],
                        f"{i['title']} {i['title']} {i['summary']} {i['content']} {i['topic']} {i['user_notes']} {' '.join(i['tags'])}",
                    )
                    for i in unmatched
                ]
                scores = rank(clean_query, docs) if (semantic and docs) else {}
                for item in unmatched:
                    haystack = f"{item['title']} {item['content']} {item['summary']} {item['user_notes']} {item['url']} {' '.join(item['tags'])}".lower()
                    literal = needle in haystack
                    score = scores.get(item["id"], 0.0) + (1.0 if literal else 0.0)
                    if score > 0:
                        results_by_id[item["id"]] = {
                            **item,
                            "score": round(score, 4),
                            "match": "literal" if literal else "semantic",
                        }

        results = sorted(results_by_id.values(), key=lambda r: r["score"], reverse=True)
        return results[:limit]

    def search_social_inbox(self, owner_id: str, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
        clean = query.strip()
        if not clean:
            return []
        fts_expr = build_fts5_query(clean)
        capped = max(1, min(int(limit), 50))
        with self._db.connect() as connection:
            if fts_expr and self._table_exists(connection, "social_inbox_fts"):
                try:
                    rows = connection.execute(
                        """
                        SELECT s.id, s.platform, s.item_type, s.sender_name, s.sender_handle,
                               s.related_post_excerpt, s.body, s.received_at, s.original_url,
                               bm25(social_inbox_fts, 0.0, 0.0, 0.0, 0.0, 2.0, 2.0, 1.5, 3.0) AS bm25_rank
                        FROM social_inbox_fts
                        JOIN social_inbox_items s ON s.id = social_inbox_fts.item_id
                        WHERE social_inbox_fts MATCH ? AND s.owner_id = ?
                        ORDER BY bm25_rank ASC
                        LIMIT ?
                        """,
                        (fts_expr, owner_id, capped),
                    ).fetchall()
                    return [
                        {
                            **dict(row),
                            "score": round(max(0.01, -float(row["bm25_rank"] or 0.0)), 4),
                            "match": "fts5_bm25",
                        }
                        for row in rows
                    ]
                except sqlite3.OperationalError:
                    pass
            like_pattern = f"%{clean}%"
            rows = connection.execute(
                """
                SELECT id, platform, item_type, sender_name, sender_handle,
                       related_post_excerpt, body, received_at, original_url
                FROM social_inbox_items
                WHERE owner_id = ? AND (body LIKE ? OR sender_name LIKE ? OR related_post_excerpt LIKE ?)
                ORDER BY received_at DESC
                LIMIT ?
                """,
                (owner_id, like_pattern, like_pattern, like_pattern, capped),
            ).fetchall()
            return [{**dict(row), "score": 0.5, "match": "like"} for row in rows]

    def find_similar(self, owner_id: str, item_id: str, limit: int = 5) -> list[dict[str, Any]]:
        item = self.get_item(owner_id, item_id)
        if item is None:
            return []
        hits = self.list_items(owner_id, query=f"{item['title']} {item['summary'] or item['content'][:500]}", limit=limit + 1)
        return [h for h in hits if h["id"] != item_id][:limit]

    # ------------------------------------------------------------------ update
    def update_item(
        self,
        owner_id: str,
        item_id: str,
        *,
        title: str | None = None,
        kind: str | None = None,
        content: str | None = None,
        summary: str | None = None,
        topic: str | None = None,
        project_id: str | None = None,
        project_id_supplied: bool = False,
        user_notes: str | None = None,
        tags: list[str] | None = None,
        merge_tags: bool = False,
        retention_days: int | None = None,
        retention_supplied: bool = False,
    ) -> dict[str, Any] | None:
        if kind is not None and kind not in KINDS:
            raise KnowledgeError(f"Unknown item kind '{kind}'.")
        updates: list[str] = []
        params: list[Any] = []
        for column, value in (("title", title), ("kind", kind), ("content", content), ("summary", summary), ("topic", topic), ("user_notes", user_notes)):
            if value is not None:
                updates.append(f"{column} = ?")
                params.append(value)
        if project_id_supplied:
            updates.append("project_id = ?")
            params.append(project_id)
        if retention_supplied:
            updates.append("retention_days = ?")
            params.append(retention_days)
        with self._db.connect() as connection:
            if connection.execute("SELECT 1 FROM knowledge_items WHERE owner_id = ? AND id = ?", (owner_id, item_id)).fetchone() is None:
                return None
            if project_id_supplied:
                self._check_project(connection, owner_id, project_id)
            if updates:
                updates.append("updated_at = ?")
                params.append(_now())
                connection.execute(
                    f"UPDATE knowledge_items SET {', '.join(updates)} WHERE owner_id = ? AND id = ?",
                    [*params, owner_id, item_id],
                )
            if tags is not None:
                if merge_tags:
                    current = [r["tag"] for r in connection.execute("SELECT tag FROM knowledge_item_tags WHERE item_id = ?", (item_id,))]
                    tags = list({*current, *tags})
                self._replace_tags(connection, item_id, tags)
        return self.get_item(owner_id, item_id)

    def delete_item(self, owner_id: str, item_id: str) -> bool:
        with self._db.connect() as connection:
            cursor = connection.execute("DELETE FROM knowledge_items WHERE owner_id = ? AND id = ?", (owner_id, item_id))
        return cursor.rowcount == 1

    # ------------------------------------------------------------- collections
    def list_collections(self, owner_id: str) -> list[dict[str, Any]]:
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT c.id, c.name, c.description, c.created_at, COUNT(ci.item_id) AS item_count
                FROM knowledge_collections c
                LEFT JOIN knowledge_collection_items ci ON ci.collection_id = c.id
                WHERE c.owner_id = ? GROUP BY c.id ORDER BY c.name COLLATE NOCASE
                """,
                (owner_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def create_collection(self, owner_id: str, *, name: str, description: str = "") -> dict[str, Any]:
        name = name.strip()
        if not name:
            raise KnowledgeError("Collection name is required.")
        collection_id = str(uuid4())
        try:
            with self._db.connect() as connection:
                connection.execute(
                    "INSERT INTO knowledge_collections (id, owner_id, name, description) VALUES (?, ?, ?, ?)",
                    (collection_id, owner_id, name, description),
                )
        except sqlite3.IntegrityError as exc:
            raise KnowledgeError("A collection with this name already exists.") from exc
        return {"id": collection_id, "name": name, "description": description, "item_count": 0}

    def delete_collection(self, owner_id: str, collection_id: str) -> bool:
        with self._db.connect() as connection:
            cursor = connection.execute("DELETE FROM knowledge_collections WHERE owner_id = ? AND id = ?", (owner_id, collection_id))
        return cursor.rowcount == 1

    def set_collection_membership(self, owner_id: str, collection_id: str, item_id: str, *, member: bool) -> bool:
        with self._db.connect() as connection:
            ok = connection.execute(
                "SELECT 1 FROM knowledge_collections c, knowledge_items k WHERE c.id = ? AND c.owner_id = ? AND k.id = ? AND k.owner_id = ?",
                (collection_id, owner_id, item_id, owner_id),
            ).fetchone()
            if ok is None:
                return False
            if member:
                connection.execute("INSERT OR IGNORE INTO knowledge_collection_items (collection_id, item_id) VALUES (?, ?)", (collection_id, item_id))
            else:
                connection.execute("DELETE FROM knowledge_collection_items WHERE collection_id = ? AND item_id = ?", (collection_id, item_id))
        return True

    def list_tags(self, owner_id: str) -> list[dict[str, Any]]:
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT t.tag AS tag, COUNT(*) AS count FROM knowledge_item_tags t
                JOIN knowledge_items k ON k.id = t.item_id WHERE k.owner_id = ?
                GROUP BY t.tag COLLATE NOCASE ORDER BY count DESC, t.tag
                """,
                (owner_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ----------------------------------------------------------- export / purge
    def export_items(self, owner_id: str, fmt: str = "json", **filters: Any) -> tuple[bytes, str, str]:
        items = self.list_items(owner_id, limit=100000, **filters)
        if fmt == "json":
            return json.dumps(items, indent=2, ensure_ascii=False).encode("utf-8"), "application/json", "marda-knowledge.json"
        if fmt == "csv":
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            writer.writerow(["id", "kind", "title", "url", "origin", "topic", "tags", "source_date", "user_notes"])
            for i in items:
                writer.writerow([i["id"], i["kind"], i["title"], i["url"], i["origin"], i["topic"], ";".join(i["tags"]), i["source_date"], i["user_notes"]])
            return buffer.getvalue().encode("utf-8"), "text/csv", "marda-knowledge.csv"
        if fmt == "markdown":
            lines = ["# MARDA knowledge export", ""]
            for i in items:
                lines += [f"## {i['title']}", f"- kind: {i['kind']} | origin: {i['origin']} | date: {i['source_date']}", f"- url: {i['url']}", f"- tags: {', '.join(i['tags'])}", "", i["summary"] or i["content"][:800], ""]
            return "\n".join(lines).encode("utf-8"), "text/markdown", "marda-knowledge.md"
        raise KnowledgeError("Export format must be json, csv or markdown.")

    def purge_expired(self, owner_id: str, *, default_retention_days: int | None = None) -> int:
        """Delete items older than their own retention period (or the owner default)."""
        now = datetime.now(timezone.utc)
        removed = 0
        with self._db.connect() as connection:
            rows = connection.execute("SELECT id, created_at, retention_days FROM knowledge_items WHERE owner_id = ?", (owner_id,)).fetchall()
            for row in rows:
                days = row["retention_days"] or default_retention_days
                if not days:
                    continue
                created = self._parse(row["created_at"])
                if created is not None and created + timedelta(days=days) <= now:
                    connection.execute("DELETE FROM knowledge_items WHERE id = ?", (row["id"],))
                    removed += 1
        return removed

    def import_legacy_notes(self, owner_id: str) -> int:
        """Mirror the original Knowledge Notes into the library (idempotent)."""
        imported = 0
        with self._db.connect() as connection:
            notes = connection.execute("SELECT id, title, body, created_at FROM knowledge_notes WHERE owner_id = ?", (owner_id,)).fetchall()
            for note in notes:
                key = f"legacy-note:{note['id']}"
                if connection.execute("SELECT 1 FROM knowledge_items WHERE owner_id = ? AND canonical_key = ?", (owner_id, key)).fetchone():
                    continue
                item_id = str(uuid4())
                connection.execute(
                    """
                    INSERT INTO knowledge_items (id, owner_id, kind, title, content, canonical_key, content_hash, origin, origin_ref, source_date)
                    VALUES (?, ?, 'note', ?, ?, ?, ?, 'legacy_note', ?, ?)
                    """,
                    (item_id, owner_id, note["title"], note["body"], key, content_hash(note["title"], note["body"]), note["id"], note["created_at"]),
                )
                tag_rows = connection.execute("SELECT tag FROM knowledge_note_tags WHERE note_id = ?", (note["id"],)).fetchall()
                self._replace_tags(connection, item_id, [t["tag"] for t in tag_rows])
                imported += 1
        return imported

    def stats(self, owner_id: str) -> dict[str, Any]:
        with self._db.connect() as connection:
            total = connection.execute("SELECT COUNT(*) AS c FROM knowledge_items WHERE owner_id = ?", (owner_id,)).fetchone()["c"]
            by_kind = connection.execute("SELECT kind, COUNT(*) AS c FROM knowledge_items WHERE owner_id = ? GROUP BY kind", (owner_id,)).fetchall()
            by_origin = connection.execute("SELECT origin, COUNT(*) AS c FROM knowledge_items WHERE owner_id = ? GROUP BY origin", (owner_id,)).fetchall()
        return {"total": total, "by_kind": {r["kind"]: r["c"] for r in by_kind}, "by_origin": {r["origin"]: r["c"] for r in by_origin}}

    # ----------------------------------------------------------------- helpers
    @staticmethod
    def _parse(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00").replace(" ", "T"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    @staticmethod
    def _check_project(connection: sqlite3.Connection, owner_id: str, project_id: str | None) -> None:
        if project_id and connection.execute("SELECT 1 FROM workspace_projects WHERE id = ? AND owner_id = ?", (project_id, owner_id)).fetchone() is None:
            raise KnowledgeError("The selected project does not exist.")

    @staticmethod
    def _replace_tags(connection: sqlite3.Connection, item_id: str, tags: list[str]) -> None:
        connection.execute("DELETE FROM knowledge_item_tags WHERE item_id = ?", (item_id,))
        seen: set[str] = set()
        for tag in tags:
            clean = tag.strip().lower()[:40]
            if clean and clean not in seen:
                seen.add(clean)
                connection.execute("INSERT INTO knowledge_item_tags (item_id, tag) VALUES (?, ?)", (item_id, clean))

    @staticmethod
    def _get_tags(connection: sqlite3.Connection, ids: list[str]) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            for row in connection.execute(f"SELECT item_id, tag FROM knowledge_item_tags WHERE item_id IN ({marks}) ORDER BY tag", chunk):
                result.setdefault(row["item_id"], []).append(row["tag"])
        return result

    @staticmethod
    def _row_to_item(row: sqlite3.Row, tags: list[str]) -> dict[str, Any]:
        return {**dict(row), "tags": tags}

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table_name,),
            ).fetchone()
            is not None
        )

    def _serialize(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        return self._row_to_item(row, self._get_tags(connection, [row["id"]]).get(row["id"], []))
