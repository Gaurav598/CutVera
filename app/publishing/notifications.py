"""Persistent local in-app notification center (zero paid services, strictly SQLite WAL)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from app.logging_setup import redact_text
from app.storage.database import Database


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class NotificationService:
    """Stores auditable persistent operational alerts with read/unread state."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def notify(
        self,
        *,
        category: str,
        title: str,
        message: str = "",
        severity: str = "info",
        client_id: str | None = None,
        project_id: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
    ) -> dict[str, Any]:
        nid = str(uuid.uuid4())
        sev = severity if severity in {"info", "success", "warning", "error"} else "info"
        now = _utc_now()
        safe_title = redact_text(title)[:180]
        safe_msg = redact_text(message)[:600]
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO user_notifications (
                    id, client_id, project_id, category, severity, title, message,
                    entity_type, entity_id, is_read, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?);
                """,
                (nid, client_id, project_id, category[:64], sev, safe_title, safe_msg, entity_type, entity_id, now),
            )
        return {
            "id": nid,
            "client_id": client_id,
            "project_id": project_id,
            "category": category,
            "severity": sev,
            "title": safe_title,
            "message": safe_msg,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "is_read": False,
            "created_at": now,
            "read_at": None,
        }

    def list_notifications(
        self,
        *,
        unread_only: bool = False,
        client_id: str | None = None,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if unread_only:
            clauses.append("is_read = 0")
        if client_id:
            clauses.append("client_id = ?")
            params.append(client_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(min(200, max(1, int(limit))))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM user_notifications {where} ORDER BY created_at DESC LIMIT ?;",
                params,
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "client_id": r["client_id"],
                "project_id": r["project_id"],
                "category": str(r["category"]),
                "severity": str(r["severity"]),
                "title": str(r["title"]),
                "message": str(r["message"]),
                "entity_type": r["entity_type"],
                "entity_id": r["entity_id"],
                "is_read": bool(r["is_read"]),
                "created_at": str(r["created_at"]),
                "read_at": r["read_at"],
            }
            for r in rows
        ]

    def unread_count(self) -> int:
        with self.db.read_connection() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM user_notifications WHERE is_read = 0;").fetchone()[0])

    def mark_read(self, notification_id: str) -> bool:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            cur = conn.execute(
                "UPDATE user_notifications SET is_read = 1, read_at = COALESCE(read_at, ?) WHERE id = ?;",
                (now, notification_id),
            )
            return cur.rowcount > 0

    def mark_all_read(self) -> int:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            cur = conn.execute(
                "UPDATE user_notifications SET is_read = 1, read_at = ? WHERE is_read = 0;",
                (now,),
            )
            return cur.rowcount
