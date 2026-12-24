from __future__ import annotations

import hashlib
import logging
import sqlite3
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

from backend.database.connection import DatabaseService
from backend.providers.base import ProviderMessage, estimate_token_count
from backend.providers.router import TIER_FAST
from backend.services.personal.knowledge import KnowledgeLibraryService, build_fts5_query

_SYSTEM_PREAMBLE = (
    "You are MARDA, the user's personal local-first assistant. "
    "Respond concisely, cite retrieved saved knowledge or research sources when used, "
    "and never fabricate unavailable tool results."
)


def truncate_preserving_meaning(text: str, max_chars: int) -> str:
    """Truncate text cleanly at paragraph, sentence, or word boundaries."""
    clean = " ".join((text or "").strip().split())
    if max_chars <= 0 or len(clean) <= max_chars:
        return clean
    if max_chars <= 20:
        return clean[:max_chars].rstrip()
    head = clean[: max_chars - 3]
    for delimiter in (". ", "! ", "? ", "; "):
        idx = head.rfind(delimiter)
        if idx >= int(max_chars * 0.55):
            return head[: idx + 1].rstrip() + "..."
    space_idx = head.rfind(" ")
    if space_idx >= int(max_chars * 0.5):
        return head[:space_idx].rstrip() + "..."
    return head.rstrip() + "..."


@dataclass(frozen=True)
class OptimizedContext:
    messages: list[ProviderMessage]
    recent_turns: int
    recalled_turns: int
    knowledge_hits: int
    project_hits: int
    deduplicated_items: int
    total_chars: int
    estimated_input_tokens: int


class ContextOptimizer:
    """Builds budgeted, deduplicated chat context with sliding window + FTS5 recall."""

    def __init__(
        self,
        database: DatabaseService,
        knowledge: KnowledgeLibraryService | None = None,
        *,
        window_messages: int = 8,
        max_history_recall: int = 3,
        max_knowledge_items: int = 3,
        max_project_items: int = 2,
        max_budget_chars: int = 10000,
    ) -> None:
        self._db = database
        self._knowledge = knowledge or KnowledgeLibraryService(database)
        self._window_messages = max(2, int(window_messages))
        self._max_history_recall = max(0, int(max_history_recall))
        self._max_knowledge_items = max(0, int(max_knowledge_items))
        self._max_project_items = max(0, int(max_project_items))
        self._max_budget_chars = max(1200, int(max_budget_chars))

    @staticmethod
    def _fingerprint(text: str) -> str:
        normalized = " ".join((text or "").lower().split())
        return hashlib.sha1(normalized.encode("utf-8")).hexdigest()

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (name,),
            ).fetchone()
            is not None
        )

    def _load_recent_messages(
        self,
        connection: sqlite3.Connection,
        conversation_id: str,
        owner_id: str,
    ) -> list[tuple[int, str, str]]:
        rows = connection.execute(
            """
            SELECT messages.id, messages.role, messages.content
            FROM messages
            JOIN conversations ON conversations.id = messages.conversation_id
            WHERE messages.conversation_id = ?
              AND conversations.owner_id = ?
            ORDER BY messages.id DESC
            LIMIT ?
            """,
            (conversation_id, owner_id, self._window_messages),
        ).fetchall()
        return [(int(r["id"]), str(r["role"]), str(r["content"])) for r in reversed(rows)]

    def _recall_older_turns(
        self,
        connection: sqlite3.Connection,
        conversation_id: str,
        owner_id: str,
        query: str,
        recent_ids: set[int],
    ) -> list[tuple[int, str, str]]:
        if self._max_history_recall <= 0 or not query.strip():
            return []
        fts_expr = build_fts5_query(query)
        recalled: list[tuple[int, str, str]] = []
        if fts_expr and self._table_exists(connection, "messages_fts"):
            try:
                rows = connection.execute(
                    """
                    SELECT m.id, m.role, m.content
                    FROM messages_fts
                    JOIN messages m ON m.id = CAST(messages_fts.message_id AS INTEGER)
                    JOIN conversations c ON c.id = m.conversation_id
                    WHERE messages_fts MATCH ?
                      AND m.conversation_id = ?
                      AND c.owner_id = ?
                    ORDER BY bm25(messages_fts, 0.0, 0.0, 0.0, 1.0) ASC
                    LIMIT ?
                    """,
                    (fts_expr, conversation_id, owner_id, self._max_history_recall + len(recent_ids)),
                ).fetchall()
                for row in rows:
                    mid = int(row["id"])
                    if mid in recent_ids:
                        continue
                    recalled.append((mid, str(row["role"]), str(row["content"])))
                    if len(recalled) >= self._max_history_recall:
                        break
            except sqlite3.OperationalError:
                recalled = []
        recalled.sort(key=lambda item: item[0])
        return recalled

    def _retrieve_relevant_projects(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        query: str,
    ) -> list[str]:
        if self._max_project_items <= 0 or not self._table_exists(connection, "workspace_projects"):
            return []
        try:
            rows = connection.execute(
                """
                SELECT id, name, description, status, stage, priority, deadline_at
                FROM workspace_projects
                WHERE owner_id = ? AND status = 'active'
                ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END,
                         updated_at DESC
                LIMIT 8
                """,
                (owner_id,),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            logger.warning("Skipping project context retrieval (%s).", exc)
            return []
        if not rows:
            return []
        query_tokens = {tok.lower() for tok in query.split() if len(tok) >= 3}
        matched: list[str] = []
        for row in rows:
            haystack = f"{row['name']} {row['description']} {row['stage']}".lower()
            is_project_query = "project" in query.lower() or any(tok in haystack for tok in query_tokens)
            if not is_project_query:
                continue
            parts = [f"Project '{row['name']}' (stage={row['stage'] or row['status']}, priority={row['priority']})"]
            if row["deadline_at"]:
                parts.append(f"deadline={row['deadline_at']}")
            if row["description"]:
                parts.append(truncate_preserving_meaning(str(row["description"]), 180))
            matched.append(" — ".join(parts))
            if len(matched) >= self._max_project_items:
                break
        return matched

    def build_context(
        self,
        *,
        conversation_id: str,
        owner_id: str,
        user_query: str = "",
        tier: str = "",
    ) -> OptimizedContext:
        seen_hashes: set[str] = set()
        deduplicated = 0

        with self._db.connect() as connection:
            recent = self._load_recent_messages(connection, conversation_id, owner_id)
            effective_query = user_query.strip()
            if not effective_query:
                for _, role, content in reversed(recent):
                    if role == "user":
                        effective_query = content.strip()
                        break

            recent_ids = {mid for mid, _, _ in recent}
            recalled = (
                []
                if tier == TIER_FAST
                else self._recall_older_turns(connection, conversation_id, owner_id, effective_query, recent_ids)
            )
            project_lines = (
                []
                if tier == TIER_FAST
                else self._retrieve_relevant_projects(connection, owner_id, effective_query)
            )

        # Retrieve top-K saved knowledge / research preserving original source metadata.
        knowledge_lines: list[str] = []
        if tier != TIER_FAST and self._max_knowledge_items > 0 and effective_query:
            hits = self._knowledge.list_items(
                owner_id,
                query=effective_query,
                limit=self._max_knowledge_items * 2,
            )
            for item in hits:
                snippet = item.get("summary") or item.get("content") or ""
                excerpt = truncate_preserving_meaning(str(snippet), 240)
                fp = self._fingerprint(f"{item['title']} {excerpt}")
                if fp in seen_hashes:
                    deduplicated += 1
                    continue
                seen_hashes.add(fp)
                origin = item.get("origin") or "manual"
                src_date = item.get("source_date") or item.get("updated_at") or ""
                ref_parts = [f"title={item['title']}", f"kind={item.get('kind', 'note')}", f"origin={origin}"]
                if src_date:
                    ref_parts.append(f"date={str(src_date)[:10]}")
                if item.get("url"):
                    ref_parts.append(f"url={item['url']}")
                line = f"- [{'; '.join(ref_parts)}]: {excerpt}"
                knowledge_lines.append(line)
                if len(knowledge_lines) >= self._max_knowledge_items:
                    break

        messages: list[ProviderMessage] = []
        system_blocks: list[str] = [_SYSTEM_PREAMBLE]
        used_chars = len(_SYSTEM_PREAMBLE)

        # Format recent window turns first (preserving chronological flow) while deduplicating repeats.
        recent_messages: list[ProviderMessage] = []
        turn_cap = max(350, self._max_budget_chars // max(2, len(recent) + 1))
        for _, role, content in reversed(recent):
            trimmed = truncate_preserving_meaning(content, min(turn_cap * 2, 2400))
            fp = self._fingerprint(trimmed)
            if fp in seen_hashes:
                deduplicated += 1
                continue
            if used_chars + len(trimmed) > int(self._max_budget_chars * 0.72) and recent_messages:
                continue
            seen_hashes.add(fp)
            used_chars += len(trimmed)
            recent_messages.append(ProviderMessage(role=role, content=trimmed))
        recent_messages.reverse()

        remaining_budget = max(0, self._max_budget_chars - used_chars)

        if knowledge_lines and remaining_budget > 120:
            header = "Relevant Saved Knowledge & Research (preserve citations):"
            chosen: list[str] = []
            block_len = len(header) + 1
            for line in knowledge_lines:
                if block_len + len(line) + 1 <= int(remaining_budget * 0.65):
                    chosen.append(line)
                    block_len += len(line) + 1
            if chosen:
                block = header + "\n" + "\n".join(chosen)
                system_blocks.append(block)
                used_chars += len(block)
                remaining_budget = max(0, self._max_budget_chars - used_chars)

        actual_project_count = 0
        if project_lines and remaining_budget > 100:
            p_header = "Relevant Active Projects:"
            chosen_p: list[str] = []
            for line in project_lines:
                fp = self._fingerprint(line)
                if fp in seen_hashes:
                    deduplicated += 1
                    continue
                if len(p_header) + sum(len(x) + 1 for x in chosen_p) + len(line) + 2 <= remaining_budget:
                    seen_hashes.add(fp)
                    chosen_p.append(f"- {line}")
                    actual_project_count += 1
            if chosen_p:
                block = p_header + "\n" + "\n".join(chosen_p)
                system_blocks.append(block)
                used_chars += len(block)
                remaining_budget = max(0, self._max_budget_chars - used_chars)

        actual_recalled = 0
        if recalled and remaining_budget > 100:
            r_header = "Relevant Earlier Conversation Turns:"
            chosen_r: list[str] = []
            for _, role, content in recalled:
                snippet = f"- {role}: {truncate_preserving_meaning(content, 240)}"
                fp = self._fingerprint(content)
                if fp in seen_hashes:
                    deduplicated += 1
                    continue
                if len(r_header) + sum(len(x) + 1 for x in chosen_r) + len(snippet) + 2 <= remaining_budget:
                    seen_hashes.add(fp)
                    chosen_r.append(snippet)
                    actual_recalled += 1
            if chosen_r:
                block = r_header + "\n" + "\n".join(chosen_r)
                system_blocks.append(block)
                used_chars += len(block)

        if len(system_blocks) > 1:
            messages.append(ProviderMessage(role="system", content="\n\n".join(system_blocks)))
        messages.extend(recent_messages)

        total_chars = sum(len(m.content) for m in messages)
        return OptimizedContext(
            messages=messages,
            recent_turns=len(recent_messages),
            recalled_turns=actual_recalled,
            knowledge_hits=len(knowledge_lines),
            project_hits=actual_project_count,
            deduplicated_items=deduplicated,
            total_chars=total_chars,
            estimated_input_tokens=estimate_token_count("".join(m.content for m in messages)),
        )
