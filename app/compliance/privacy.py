"""Client privacy, deletion preview & explicit-confirmation lifecycle service."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from app.storage.database import Database


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class ClientPrivacyService:
    """Separates permanent business records from externally governed API data; never silently deletes recordings."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def preview_client_deletion(self, client_id: str) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            cl = conn.execute("SELECT id, display_name, status FROM clients WHERE id = ?;", (client_id,)).fetchone()
            if cl is None:
                raise KeyError("Client not found.")
            projects = int(conn.execute("SELECT COUNT(*) FROM projects WHERE client_id = ?;", (client_id,)).fetchone()[0])
            media_refs = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT pm.media_asset_id) FROM project_media pm JOIN projects p ON p.id = pm.project_id WHERE p.client_id = ?;",
                    (client_id,),
                ).fetchone()[0]
            )
            deliveries = int(
                conn.execute(
                    "SELECT COUNT(*) FROM delivery_packages dp JOIN projects p ON p.id = dp.project_id WHERE p.client_id = ?;",
                    (client_id,),
                ).fetchone()[0]
            )
            accounts = int(conn.execute("SELECT COUNT(*) FROM publishing_channels WHERE client_id = ?;", (client_id,)).fetchone()[0])
            scheduled = int(
                conn.execute(
                    "SELECT COUNT(*) FROM publishing_jobs WHERE client_id = ? AND status IN ('scheduled', 'pending', 'uploading', 'processing_container');",
                    (client_id,),
                ).fetchone()[0]
            )
            captures = int(
                conn.execute(
                    "SELECT COUNT(*) FROM acquisition_sessions WHERE client_id = ? AND status IN ('CAPTURING', 'RECONNECTING', 'FINALIZING');",
                    (client_id,),
                ).fetchone()[0]
            )
            api_snaps = int(conn.execute("SELECT COUNT(*) FROM analytics_snapshots WHERE client_id = ?;", (client_id,)).fetchone()[0])
        return {
            "client_id": client_id,
            "display_name": str(cl["display_name"]),
            "status": str(cl["status"]),
            "associated": {
                "projects": projects,
                "linked_media_assets": media_refs,
                "delivery_packages": deliveries,
                "publishing_accounts": accounts,
                "pending_or_scheduled_posts": scheduled,
                "active_capture_sessions": captures,
                "analytics_snapshots": api_snaps,
            },
            "consequences": [
                "Source video files on disk are NEVER silently deleted during client deletion.",
                "Disconnecting or deleting a client record does NOT delete already-published videos on YouTube or Instagram.",
                "Provider API analytics snapshots and OAuth tokens for this client will be cleared if delete_api_data=true.",
                "Active capture sessions block immediate deletion until stopped cleanly.",
            ],
            "blocked_by_active_capture": captures > 0,
        }

    def execute_client_deletion(
        self,
        client_id: str,
        *,
        confirmed: bool,
        delete_api_data: bool = True,
        reason: str = "client_deletion_request",
        requested_by: str = "operator",
    ) -> dict[str, Any]:
        if not confirmed:
            raise ValueError("Explicit confirmation (confirmed=true) is required before deleting client data.")
        preview = self.preview_client_deletion(client_id)
        if preview["blocked_by_active_capture"]:
            raise ValueError("Cannot delete client while an active capture session is running; stop the capture first.")
        now = _utc_now()
        req_id = str(uuid.uuid4())
        with self.db.write_transaction() as conn:
            snaps_deleted = 0
            if delete_api_data:
                cur_s = conn.execute("DELETE FROM analytics_snapshots WHERE client_id = ?;", (client_id,))
                snaps_deleted = cur_s.rowcount
                conn.execute("DELETE FROM analytics_sync_runs WHERE client_id = ?;", (client_id,))
                conn.execute(
                    "UPDATE publishing_connections SET status = 'disconnected', token_ciphertext_b64 = '', has_refresh_token = 0, updated_at = ? WHERE client_id = ?;",
                    (now, client_id),
                )
                conn.execute(
                    "UPDATE publishing_channels SET status = 'disconnected', subscriber_count = NULL, video_count = NULL, view_count = NULL, thumbnail_url = '', updated_at = ? WHERE client_id = ?;",
                    (now, client_id),
                )
            conn.execute("DELETE FROM client_report_records WHERE client_id = ?;", (client_id,))
            conn.execute("DELETE FROM user_notifications WHERE client_id = ?;", (client_id,))
            # Archive & scrub contact PII on client row to preserve FK business history safely without retaining deleted PII.
            conn.execute(
                """
                UPDATE clients
                SET display_name = ?, contact_person = '', business_email = '', phone = '',
                    description = '', notes = 'Deleted via explicit client privacy request.',
                    status = 'archived', updated_at = ?
                WHERE id = ?;
                """,
                (f"Deleted Client ({client_id[:8]})", now, client_id),
            )
            summary = {
                "api_snapshots_deleted": snaps_deleted,
                "source_recordings_preserved": True,
                "remote_platform_content_deleted": False,
                "client_pii_scrubbed": True,
            }
            conn.execute(
                """
                INSERT INTO data_deletion_requests (
                    id, scope_type, target_id, client_id, requested_by, status,
                    reason, summary_json, requested_at, completed_at
                ) VALUES (?, 'client', ?, ?, ?, 'completed', ?, ?, ?, ?);
                """,
                (req_id, client_id, client_id, requested_by, reason[:200], json.dumps(summary), now, now),
            )
        return {"request_id": req_id, "status": "completed", **summary}

    def list_deletion_requests(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM data_deletion_requests ORDER BY requested_at DESC LIMIT ?;",
                (min(200, max(1, int(limit))),),
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "scope_type": str(r["scope_type"]),
                "target_id": str(r["target_id"]),
                "client_id": r["client_id"],
                "requested_by": str(r["requested_by"]),
                "status": str(r["status"]),
                "reason": str(r["reason"]),
                "summary": json.loads(r["summary_json"] or "{}"),
                "requested_at": str(r["requested_at"]),
                "completed_at": r["completed_at"],
            }
            for r in rows
        ]

