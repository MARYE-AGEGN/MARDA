from uuid import uuid4

from backend.database.connection import DatabaseService


class KnowledgeNotesService:
    def __init__(self, database: DatabaseService) -> None:
        self._database = database

    def list_notes(
        self,
        owner_id: str,
        *,
        query: str = "",
        tag: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, object]]:
        sql = """
            SELECT id, title, body, created_at, updated_at
            FROM knowledge_notes
            WHERE owner_id = ?
        """
        parameters: list[object] = [owner_id]
        if query:
            escaped_query = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            pattern = f"%{escaped_query}%"
            sql += " AND (title LIKE ? ESCAPE '!' OR body LIKE ? ESCAPE '!')"
            parameters.extend((pattern, pattern))
        if tag:
            sql += """
                AND EXISTS (
                    SELECT 1
                    FROM knowledge_note_tags
                    WHERE note_id = knowledge_notes.id AND tag = ? COLLATE NOCASE
                )
            """
            parameters.append(tag)
        sql += " ORDER BY updated_at DESC, id LIMIT ?"
        parameters.append(limit)

        with self._database.connect() as connection:
            rows = connection.execute(sql, parameters).fetchall()
            note_ids = [row["id"] for row in rows]
            tags_by_note = self._get_tags(connection, note_ids)
        return [
            self._serialize(row, tags_by_note.get(row["id"], []))
            for row in rows
        ]

    def get_note(self, owner_id: str, note_id: str) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                """
                SELECT id, title, body, created_at, updated_at
                FROM knowledge_notes
                WHERE id = ? AND owner_id = ?
                """,
                (note_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            tags = self._get_tags(connection, [note_id]).get(note_id, [])
        return self._serialize(row, tags)

    def create_note(
        self,
        owner_id: str,
        *,
        title: str,
        body: str,
        tags: list[str],
    ) -> dict[str, object]:
        note_id = str(uuid4())
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO knowledge_notes (id, owner_id, title, body)
                VALUES (?, ?, ?, ?)
                """,
                (note_id, owner_id, title, body),
            )
            self._replace_tags(connection, note_id, tags)
            connection.commit()
        note = self.get_note(owner_id, note_id)
        if note is None:
            raise RuntimeError("The created note could not be read back.")
        return note

    def update_note(
        self,
        owner_id: str,
        note_id: str,
        *,
        title: str | None = None,
        body: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, object] | None:
        updates: list[str] = []
        parameters: list[object] = []
        if title is not None:
            updates.append("title = ?")
            parameters.append(title)
        if body is not None:
            updates.append("body = ?")
            parameters.append(body)

        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            exists = connection.execute(
                "SELECT 1 FROM knowledge_notes WHERE id = ? AND owner_id = ?",
                (note_id, owner_id),
            ).fetchone()
            if exists is None:
                connection.rollback()
                return None
            if updates:
                updates.append("updated_at = CURRENT_TIMESTAMP")
                connection.execute(
                    f"UPDATE knowledge_notes SET {', '.join(updates)} "
                    "WHERE id = ? AND owner_id = ?",
                    [*parameters, note_id, owner_id],
                )
            if tags is not None:
                self._replace_tags(connection, note_id, tags)
                connection.execute(
                    """
                    UPDATE knowledge_notes
                    SET updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ?
                    """,
                    (note_id, owner_id),
                )
            connection.commit()
        return self.get_note(owner_id, note_id)

    def delete_note(self, owner_id: str, note_id: str) -> bool:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "DELETE FROM knowledge_notes WHERE id = ? AND owner_id = ?",
                (note_id, owner_id),
            )
            connection.commit()
        return cursor.rowcount == 1

    @staticmethod
    def _replace_tags(connection, note_id: str, tags: list[str]) -> None:
        connection.execute(
            "DELETE FROM knowledge_note_tags WHERE note_id = ?",
            (note_id,),
        )
        connection.executemany(
            "INSERT INTO knowledge_note_tags (note_id, tag) VALUES (?, ?)",
            [(note_id, tag) for tag in tags],
        )

    @staticmethod
    def _get_tags(connection, note_ids: list[str]) -> dict[str, list[str]]:
        if not note_ids:
            return {}
        placeholders = ", ".join("?" for _ in note_ids)
        rows = connection.execute(
            f"""
            SELECT note_id, tag
            FROM knowledge_note_tags
            WHERE note_id IN ({placeholders})
            ORDER BY tag COLLATE NOCASE
            """,
            note_ids,
        ).fetchall()
        tags_by_note: dict[str, list[str]] = {note_id: [] for note_id in note_ids}
        for row in rows:
            tags_by_note[row["note_id"]].append(row["tag"])
        return tags_by_note

    @staticmethod
    def _serialize(row, tags: list[str]) -> dict[str, object]:
        return {
            "id": row["id"],
            "title": row["title"],
            "body": row["body"],
            "tags": tags,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
