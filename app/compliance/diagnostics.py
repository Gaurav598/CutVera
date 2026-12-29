"""Unified local operational diagnostics, Meta API compatibility matrix & opt-in quota-aware analytics sync policies."""

from __future__ import annotations

import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app import __version__
from app.config import AppConfig
from app.publishing.media_delivery import get_media_delivery_operational_summary
from app.storage.database import SCHEMA_VERSION, Database

# Verified against developers.facebook.com/docs/graph-api/changelog/versions (2026-12-29)
META_GRAPH_VERSION_MATRIX: list[dict[str, str]] = [
    {"version": "v22.0", "released": "2025-01-21", "available_until": "2027-05-20", "status": "supported"},
    {"version": "v23.0", "released": "2025-05-29", "available_until": "2027-10-08", "status": "supported"},
    {"version": "v24.0", "released": "2025-10-08", "available_until": "2028-02-18", "status": "supported"},
]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def get_api_compatibility_matrix(config: AppConfig) -> dict[str, Any]:
    active_meta = os.environ.get("META_GRAPH_API_VERSION", config.instagram.graph_api_version)
    matched = next((m for m in META_GRAPH_VERSION_MATRIX if m["version"] == active_meta), None)
    return {
        "youtube": {
            "data_api_version": "v3",
            "analytics_api_version": "v2",
            "oauth_flow": "Authorization Code + PKCE S256",
            "minimal_scopes": ["youtube.upload", "youtube.readonly"],
            "optional_analytics_scope": "yt-analytics.readonly",
            "optional_monetary_scope": "yt-analytics-monetary.readonly",
            "verification_status": "OPERATOR_EXTERNAL_SETUP_REQUIRED",
            "data_retention_policy": "30-day refresh/reverification; 7-day deletion SLA on revocation/user request.",
        },
        "meta_instagram": {
            "configured_version": active_meta,
            "configured_version_status": matched["status"] if matched else "verify_manually",
            "configured_available_until": matched["available_until"] if matched else "unknown",
            "supported_matrix": META_GRAPH_VERSION_MATRIX,
            "auth_mode": "instagram_login",
            "required_scopes": ["instagram_business_basic", "instagram_business_content_publish"],
            "insights_metrics_note": "Uses v22.0+ 'views' metric (deprecated 'plays' excluded).",
            "app_review_status": "OPERATOR_EXTERNAL_SETUP_REQUIRED",
        },
    }


class AnalyticsSyncPolicyService:
    """Opt-in per-account automatic analytics sync policies (DISABLED by default; quota & backoff aware)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def upsert_policy(
        self,
        *,
        account_id: str,
        provider: str,
        enabled: bool = False,
        interval_minutes: int = 1440,
        daily_quota_budget: int = 100,
    ) -> dict[str, Any]:
        if provider not in {"youtube", "instagram"}:
            raise ValueError("Unsupported provider.")
        min_interval = 60
        eff_interval = max(min_interval, min(43_200, int(interval_minutes)))
        now = _utc_now()
        today = now.strftime("%Y-%m-%d")
        next_at = _iso(now + timedelta(minutes=eff_interval)) if enabled else None
        with self.db.read_connection() as conn:
            acct = conn.execute("SELECT client_id FROM publishing_channels WHERE id = ? AND provider = ?;", (account_id, provider)).fetchone()
            if acct is None:
                raise KeyError("Publishing account not found.")
            client_id = acct["client_id"]
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO analytics_sync_policies (
                    account_id, provider, client_id, enabled, interval_minutes,
                    daily_quota_budget, quota_used_today, quota_reset_date,
                    next_scheduled_sync_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    interval_minutes = excluded.interval_minutes,
                    daily_quota_budget = excluded.daily_quota_budget,
                    next_scheduled_sync_at = excluded.next_scheduled_sync_at,
                    updated_at = excluded.updated_at;
                """,
                (
                    account_id, provider, client_id, 1 if enabled else 0, eff_interval,
                    max(1, int(daily_quota_budget)), today, next_at, _iso(now),
                ),
            )
        return self.get_policy(account_id) or {}

    def get_policy(self, account_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM analytics_sync_policies WHERE account_id = ?;", (account_id,)).fetchone()
        return self._to_dict(row) if row else None

    def list_policies(self, *, client_id: str | None = None) -> list[dict[str, Any]]:
        where = "WHERE client_id = ?" if client_id else ""
        params = (client_id,) if client_id else ()
        with self.db.read_connection() as conn:
            rows = conn.execute(f"SELECT * FROM analytics_sync_policies {where} ORDER BY updated_at DESC;", params).fetchall()
        return [self._to_dict(r) for r in rows]

    def can_run_sync(self, account_id: str, *, now_dt: datetime | None = None) -> tuple[bool, str]:
        pol = self.get_policy(account_id)
        if pol is None:
            return False, "policy_missing"
        if not pol["enabled"]:
            return False, "disabled"
        now = now_dt or _utc_now()
        today = now.strftime("%Y-%m-%d")
        if pol["quota_reset_date"] == today and pol["quota_used_today"] >= pol["daily_quota_budget"]:
            return False, "daily_quota_exhausted"
        if pol["backoff_until"] and pol["backoff_until"] > _iso(now):
            return False, "backoff_active"
        if pol["next_scheduled_sync_at"] and pol["next_scheduled_sync_at"] > _iso(now):
            return False, "not_due"
        return True, "due"

    def record_sync_result(self, account_id: str, *, success: bool, quota_cost: int = 1, permission_status: str = "ok") -> None:
        pol = self.get_policy(account_id)
        if pol is None:
            return
        now = _utc_now()
        today = now.strftime("%Y-%m-%d")
        used = (pol["quota_used_today"] if pol["quota_reset_date"] == today else 0) + max(0, int(quota_cost))
        fails = 0 if success else (pol["consecutive_failures"] + 1)
        backoff = None if success else _iso(now + timedelta(minutes=min(360, 15 * (2 ** min(fails, 5)))))
        next_at = _iso(now + timedelta(minutes=pol["interval_minutes"])) if pol["enabled"] else None
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE analytics_sync_policies
                SET quota_used_today = ?, quota_reset_date = ?,
                    last_successful_sync_at = CASE WHEN ? = 1 THEN ? ELSE last_successful_sync_at END,
                    next_scheduled_sync_at = ?, consecutive_failures = ?, backoff_until = ?,
                    permission_status = ?, updated_at = ?
                WHERE account_id = ?;
                """,
                (used, today, 1 if success else 0, _iso(now), next_at, fails, backoff, permission_status, _iso(now), account_id),
            )

    @staticmethod
    def _to_dict(r: Any) -> dict[str, Any]:
        return {
            "account_id": str(r["account_id"]),
            "provider": str(r["provider"]),
            "client_id": r["client_id"],
            "enabled": bool(r["enabled"]),
            "interval_minutes": int(r["interval_minutes"]),
            "daily_quota_budget": int(r["daily_quota_budget"]),
            "quota_used_today": int(r["quota_used_today"]),
            "quota_reset_date": str(r["quota_reset_date"]),
            "last_successful_sync_at": r["last_successful_sync_at"],
            "next_scheduled_sync_at": r["next_scheduled_sync_at"],
            "consecutive_failures": int(r["consecutive_failures"]),
            "backoff_until": r["backoff_until"],
            "permission_status": str(r["permission_status"]),
            "updated_at": str(r["updated_at"]),
        }


class OperationalDiagnosticsService:
    """Unified zero-secret local operational health payload covering system, processing, integrations & recovery."""

    def __init__(self, *, db: Database, config: AppConfig, base_dir: Path | None = None) -> None:
        self.db = db
        self.config = config
        self.base_dir = base_dir

    def collect(self) -> dict[str, Any]:
        db_file = self.db.db_path
        wal_file = db_file.with_name(f"{db_file.name}-wal")
        data_dir = self.config.resolved_data_dir(self.base_dir)
        disk = shutil.disk_usage(str(data_dir if data_dir.exists() else db_file.parent))
        with self.db.read_connection() as conn:
            active_acq = int(conn.execute("SELECT COUNT(*) FROM acquisition_sessions WHERE status IN ('CAPTURING', 'RECONNECTING', 'FINALIZING');").fetchone()[0])
            rec_acq = int(conn.execute("SELECT COUNT(*) FROM acquisition_sessions WHERE status = 'RECOVERY_REQUIRED';").fetchone()[0])
            pending_jobs = int(conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'validating', 'copying', 'probing', 'running');").fetchone()[0])
            failed_jobs = int(conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'failed';").fetchone()[0])
            active_renders = int(conn.execute("SELECT COUNT(*) FROM render_revisions WHERE status = 'running';").fetchone()[0])
            pub_queue = int(conn.execute("SELECT COUNT(*) FROM publishing_jobs WHERE status IN ('pending', 'scheduled', 'uploading', 'processing_container', 'ready_to_publish', 'awaiting_approval');").fetchone()[0])
            incomplete_uploads = int(conn.execute("SELECT COUNT(*) FROM publishing_jobs WHERE status IN ('paused', 'needs_attention');").fetchone()[0])
            exp_containers = int(conn.execute("SELECT COUNT(*) FROM instagram_media_containers WHERE status_code = 'EXPIRED';").fetchone()[0])
            stale_yt = int(conn.execute("SELECT COUNT(*) FROM youtube_api_data_lifecycle WHERE deletion_status IN ('stale_refresh_due', 'deletion_pending');").fetchone()[0])
            yt_conns = int(conn.execute("SELECT COUNT(*) FROM publishing_connections WHERE provider = 'youtube' AND status = 'connected';").fetchone()[0])
            ig_conns = int(conn.execute("SELECT COUNT(*) FROM publishing_connections WHERE provider = 'instagram' AND status = 'connected';").fetchone()[0])
            last_backup = conn.execute("SELECT created_at, status, integrity_ok FROM backup_audit_log ORDER BY created_at DESC LIMIT 1;").fetchone()
            an_pols_on = int(conn.execute("SELECT COUNT(*) FROM analytics_sync_policies WHERE enabled = 1;").fetchone()[0])

        return {
            "checked_at": _iso(_utc_now()),
            "system_health": {
                "app_version": __version__,
                "schema_version": SCHEMA_VERSION,
                "db_size_bytes": db_file.stat().st_size if db_file.is_file() else 0,
                "wal_size_bytes": wal_file.stat().st_size if wal_file.is_file() else 0,
                "free_disk_bytes": disk.free,
                "total_disk_bytes": disk.total,
                "loopback_bind": f"{self.config.server.host}:{self.config.server.port}",
                "ffmpeg_configured": Path(self.config.ffmpeg.ffmpeg_path).is_file(),
            },
            "processing_health": {
                "active_acquisitions": active_acq,
                "pending_backend_jobs": pending_jobs,
                "failed_backend_jobs": failed_jobs,
                "active_renders": active_renders,
                "publishing_queue_depth": pub_queue,
            },
            "integration_health": {
                "obs_password_configured": bool(os.environ.get("OBS_WEBSOCKET_PASSWORD") or os.environ.get("OBS_PASSWORD")),
                "youtube_oauth_configured": bool(os.environ.get(self.config.publishing.oauth_client_id_env) and os.environ.get(self.config.publishing.oauth_client_secret_env)),
                "youtube_connected_accounts": yt_conns,
                "instagram_oauth_configured": bool(os.environ.get(self.config.instagram.app_id_env) and os.environ.get(self.config.instagram.app_secret_env)),
                "instagram_connected_accounts": ig_conns,
                "auto_analytics_sync_enabled_accounts": an_pols_on,
                "media_delivery": get_media_delivery_operational_summary(self.db),
                "api_compatibility": get_api_compatibility_matrix(self.config),
            },
            "recovery_health": {
                "recovery_required_sessions": rec_acq,
                "incomplete_uploads": incomplete_uploads,
                "expired_instagram_containers": exp_containers,
                "stale_or_pending_youtube_lifecycle": stale_yt,
                "last_backup_at": last_backup["created_at"] if last_backup else None,
                "last_backup_status": last_backup["status"] if last_backup else "none",
            },
        }

