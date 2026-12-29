"""YouTube API Services Developer Policies (Section III.E) data lifecycle & deletion service.

Policy rules implemented:
- Non-authorized public API data: refresh or delete within 30 calendar days.
- Authorized statistics / analytics / other authorized data: re-verify authorization & remote
  resource existence at least every 30 calendar days, or delete.
- OAuth revocation / user data deletion request: delete all corresponding Authorized Data within
  7 calendar days (executed immediately on explicit user request inside CutVera).
- Does NOT fabricate or derive prohibited proprietary metrics from YouTube API data.
- Explicitly discloses that deleting local CutVera records does NOT delete videos on YouTube.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from app.storage.database import Database

REFRESH_WINDOW_DAYS = 30
DELETION_SLA_DAYS = 7


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class YouTubeDataLifecycleService:
    """Tracks retention deadlines, authorization rechecks, revocation cleanup, and user deletions."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def record_data_fetch(
        self,
        *,
        connection_id: str | None,
        client_id: str | None,
        remote_resource_id: str,
        data_category: str,
        remote_resource_exists: bool = True,
        notes: str = "",
    ) -> dict[str, Any]:
        if data_category not in {
            "authorized_statistics",
            "authorized_analytics",
            "non_authorized_public",
            "other_authorized",
        }:
            raise ValueError(f"Unsupported YouTube data category: {data_category!r}")
        now = _utc_now()
        deadline = now + timedelta(days=REFRESH_WINDOW_DAYS)
        now_s = _iso(now)
        dl_s = _iso(deadline)
        with self.db.write_transaction() as conn:
            existing = conn.execute(
                """
                SELECT id FROM youtube_api_data_lifecycle
                WHERE connection_id IS ? AND remote_resource_id = ? AND data_category = ?;
                """,
                (connection_id, remote_resource_id, data_category),
            ).fetchone()
            if existing is not None:
                lid = str(existing["id"])
                conn.execute(
                    """
                    UPDATE youtube_api_data_lifecycle
                    SET last_verified_at = ?, refresh_deadline_at = ?,
                        remote_resource_exists = ?, deletion_status = 'active',
                        notes = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (now_s, dl_s, 1 if remote_resource_exists else 0, notes[:300], now_s, lid),
                )
            else:
                lid = str(uuid.uuid4())
                conn.execute(
                    """
                    INSERT INTO youtube_api_data_lifecycle (
                        id, connection_id, client_id, remote_resource_id, data_category,
                        last_verified_at, refresh_deadline_at, remote_resource_exists,
                        deletion_status, notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?);
                    """,
                    (
                        lid, connection_id, client_id, remote_resource_id, data_category,
                        now_s, dl_s, 1 if remote_resource_exists else 0,
                        notes[:300], now_s, now_s,
                    ),
                )
        return {"id": lid, "remote_resource_id": remote_resource_id, "data_category": data_category, "refresh_deadline_at": dl_s}

    def mark_remote_resource_deleted(self, *, remote_resource_id: str) -> int:
        """Ensure deleted remote YouTube videos/channels stop appearing as currently available."""
        now_s = _iso(_utc_now())
        dl_s = _iso(_utc_now() + timedelta(days=DELETION_SLA_DAYS))
        with self.db.write_transaction() as conn:
            cur = conn.execute(
                """
                UPDATE youtube_api_data_lifecycle
                SET remote_resource_exists = 0, deletion_status = 'deletion_pending',
                    deletion_deadline_at = COALESCE(deletion_deadline_at, ?),
                    notes = 'Remote YouTube resource no longer available.', updated_at = ?
                WHERE remote_resource_id = ? AND deletion_status != 'deleted';
                """,
                (dl_s, now_s, remote_resource_id),
            )
            # Mark snapshots referencing the deleted remote video unavailable (never fake live availability).
            conn.execute(
                """
                UPDATE analytics_snapshots
                SET availability_status = 'unavailable', data_freshness = 'unavailable',
                    note = 'Remote YouTube resource marked deleted/unavailable.'
                WHERE provider = 'youtube' AND remote_media_id = ?;
                """,
                (remote_resource_id,),
            )
            return cur.rowcount

    def mark_connection_revoked(self, connection_id: str) -> dict[str, Any]:
        """Set 7-calendar-day deletion deadline upon OAuth revocation per YouTube Developer Policies."""
        now = _utc_now()
        dl = now + timedelta(days=DELETION_SLA_DAYS)
        with self.db.write_transaction() as conn:
            cur = conn.execute(
                """
                UPDATE youtube_api_data_lifecycle
                SET revocation_requested_at = ?, deletion_deadline_at = ?,
                    deletion_status = 'deletion_pending', updated_at = ?
                WHERE connection_id = ? AND deletion_status != 'deleted';
                """,
                (_iso(now), _iso(dl), _iso(now), connection_id),
            )
        return {"connection_id": connection_id, "marked_pending": cur.rowcount, "deletion_deadline_at": _iso(dl)}

    def request_user_data_deletion(
        self,
        connection_id: str,
        *,
        purge_immediately: bool = True,
        disconnect_credentials: bool = True,
        reason: str = "user_requested",
        requested_by: str = "operator",
    ) -> dict[str, Any]:
        """Delete stored YouTube API data for a connection while preserving a redacted audit entry."""
        now = _utc_now()
        now_s = _iso(now)
        dl_s = _iso(now + timedelta(days=DELETION_SLA_DAYS))
        req_id = str(uuid.uuid4())
        snapshots_deleted = 0
        lifecycle_marked = 0
        client_id: str | None = None

        with self.db.read_connection() as conn:
            conn_row = conn.execute(
                "SELECT id, client_id FROM publishing_connections WHERE id = ? AND provider = 'youtube';",
                (connection_id,),
            ).fetchone()
            if conn_row is None:
                raise KeyError("YouTube publishing connection not found.")
            client_id = conn_row["client_id"]
            ch_ids = [
                str(r["id"])
                for r in conn.execute(
                    "SELECT id FROM publishing_channels WHERE connection_id = ?;", (connection_id,)
                ).fetchall()
            ]

        with self.db.write_transaction() as conn:
            if purge_immediately and ch_ids:
                ph = ",".join("?" for _ in ch_ids)
                cur_s = conn.execute(
                    f"DELETE FROM analytics_snapshots WHERE provider = 'youtube' AND account_id IN ({ph});",
                    ch_ids,
                )
                snapshots_deleted = cur_s.rowcount
                conn.execute(
                    f"DELETE FROM analytics_sync_runs WHERE provider = 'youtube' AND account_id IN ({ph});",
                    ch_ids,
                )
                # Strip cached API stats from publishing_channels while preserving local alias/audit identity.
                conn.execute(
                    f"""
                    UPDATE publishing_channels
                    SET subscriber_count = NULL, video_count = NULL, view_count = NULL,
                        thumbnail_url = '', permissions_json = '{{}}',
                        status = CASE WHEN ? = 1 THEN 'disconnected' ELSE status END,
                        updated_at = ?
                    WHERE id IN ({ph});
                    """,
                    [1 if disconnect_credentials else 0, now_s, *ch_ids],
                )
                cur_l = conn.execute(
                    """
                    UPDATE youtube_api_data_lifecycle
                    SET deletion_status = 'deleted', deleted_at = ?, revocation_requested_at = COALESCE(revocation_requested_at, ?),
                        deletion_deadline_at = ?, updated_at = ?
                    WHERE connection_id = ? AND deletion_status != 'deleted';
                    """,
                    (now_s, now_s, dl_s, now_s, connection_id),
                )
                lifecycle_marked = cur_l.rowcount
            else:
                cur_l = conn.execute(
                    """
                    UPDATE youtube_api_data_lifecycle
                    SET deletion_status = 'deletion_pending', revocation_requested_at = ?,
                        deletion_deadline_at = ?, updated_at = ?
                    WHERE connection_id = ? AND deletion_status != 'deleted';
                    """,
                    (now_s, dl_s, now_s, connection_id),
                )
                lifecycle_marked = cur_l.rowcount

            if disconnect_credentials:
                conn.execute(
                    """
                    UPDATE publishing_connections
                    SET status = 'disconnected', token_ciphertext_b64 = '', has_refresh_token = 0, updated_at = ?
                    WHERE id = ?;
                    """,
                    (now_s, connection_id),
                )

            summary = {
                "snapshots_deleted": snapshots_deleted,
                "lifecycle_records_updated": lifecycle_marked,
                "credentials_cleared": disconnect_credentials,
                "remote_content_deleted": False,
                "notice": "Deleting data inside CutVera does NOT delete videos from YouTube itself.",
            }
            conn.execute(
                """
                INSERT INTO data_deletion_requests (
                    id, scope_type, target_id, client_id, requested_by, status,
                    reason, summary_json, requested_at, completed_at
                ) VALUES (?, 'youtube_connection', ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    req_id, connection_id, client_id, requested_by,
                    "completed" if purge_immediately else "pending",
                    reason[:200], json.dumps(summary), now_s,
                    now_s if purge_immediately else None,
                ),
            )
        return {"request_id": req_id, "status": "completed" if purge_immediately else "pending", **summary}

    def run_lifecycle_cleanup(self, *, now_dt: datetime | None = None) -> dict[str, int]:
        """Mark records stale past 30d and purge non-authorized/revoked records past deadline."""
        now = now_dt or _utc_now()
        now_s = _iso(now)
        marked_stale = 0
        purged_non_auth = 0
        purged_revoked = 0

        with self.db.write_transaction() as conn:
            # 1. Non-authorized public API data past 30 calendar days MUST be deleted!
            stale_public = conn.execute(
                """
                SELECT id, remote_resource_id FROM youtube_api_data_lifecycle
                WHERE data_category = 'non_authorized_public'
                  AND refresh_deadline_at <= ?
                  AND deletion_status != 'deleted';
                """,
                (now_s,),
            ).fetchall()
            for r in stale_public:
                conn.execute(
                    "DELETE FROM analytics_snapshots WHERE provider = 'youtube' AND remote_media_id = ?;",
                    (r["remote_resource_id"],),
                )
                conn.execute(
                    "UPDATE youtube_api_data_lifecycle SET deletion_status = 'deleted', deleted_at = ?, updated_at = ? WHERE id = ?;",
                    (now_s, now_s, r["id"]),
                )
                purged_non_auth += 1

            # 2. Authorized records past 30d marked stale_refresh_due (requires recheck/refresh).
            cur_stale = conn.execute(
                """
                UPDATE youtube_api_data_lifecycle
                SET deletion_status = 'stale_refresh_due', updated_at = ?
                WHERE data_category != 'non_authorized_public'
                  AND refresh_deadline_at <= ?
                  AND deletion_status = 'active';
                """,
                (now_s, now_s),
            )
            marked_stale = cur_stale.rowcount

            # 3. Revoked / deletion_pending records past 7-calendar-day SLA purged!
            overdue_del = conn.execute(
                """
                SELECT id, connection_id, remote_resource_id FROM youtube_api_data_lifecycle
                WHERE deletion_status = 'deletion_pending'
                  AND deletion_deadline_at IS NOT NULL
                  AND deletion_deadline_at <= ?;
                """,
                (now_s,),
            ).fetchall()
            for r in overdue_del:
                conn.execute(
                    "DELETE FROM analytics_snapshots WHERE provider = 'youtube' AND remote_media_id = ?;",
                    (r["remote_resource_id"],),
                )
                conn.execute(
                    "UPDATE youtube_api_data_lifecycle SET deletion_status = 'deleted', deleted_at = ?, updated_at = ? WHERE id = ?;",
                    (now_s, now_s, r["id"]),
                )
                purged_revoked += 1

        return {
            "marked_stale_refresh_due": marked_stale,
            "purged_non_authorized_30d": purged_non_auth,
            "purged_revoked_past_7d_sla": purged_revoked,
        }

    def list_records(self, *, client_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        where = "WHERE client_id = ?" if client_id else ""
        params = (client_id, min(200, max(1, int(limit)))) if client_id else (min(200, max(1, int(limit))),)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM youtube_api_data_lifecycle {where} ORDER BY updated_at DESC LIMIT ?;",
                params,
            ).fetchall()
        return [dict(r) for r in rows]
