"""Client-isolated performance reporting (CSV & metadata-only JSON, zero fabricated metrics)."""

from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from app.storage.database import Database


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class ClientReportService:
    """Strictly scopes every report query to one client_id (never leaks cross-client data)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def generate_report(
        self,
        *,
        client_id: str,
        reporting_start: str,
        reporting_end: str,
        project_id: str | None = None,
        platforms: list[str] | None = None,
        title: str = "",
    ) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            cl = conn.execute("SELECT id, display_name FROM clients WHERE id = ?;", (client_id,)).fetchone()
            if cl is None:
                raise KeyError("Client not found.")
            if project_id:
                pr = conn.execute("SELECT client_id FROM projects WHERE id = ?;", (project_id,)).fetchone()
                if pr is None or pr["client_id"] != client_id:
                    raise ValueError("Selected project does not belong to this client.")

            plats = [p for p in (platforms or ["youtube", "instagram"]) if p in {"youtube", "instagram"}]
            placeholders = ",".join("?" for _ in plats)
            p_filter = "AND j.project_id = ?" if project_id else ""
            params: list[Any] = [client_id, *plats]
            if project_id:
                params.append(project_id)

            jobs = conn.execute(
                f"""
                SELECT j.id, j.provider, j.status, j.external_video_id, j.external_video_url,
                       j.metadata_json, j.published_at, j.created_at, ch.local_alias AS account_name
                FROM publishing_jobs j
                JOIN publishing_channels ch ON ch.id = j.channel_id
                WHERE j.client_id = ? AND j.provider IN ({placeholders}) {p_filter}
                ORDER BY COALESCE(j.published_at, j.created_at) DESC;
                """,
                params,
            ).fetchall()

            snaps = conn.execute(
                f"""
                SELECT provider, remote_media_id, metric_name, metric_value, metric_unit,
                       data_freshness, availability_status, retrieved_at
                FROM analytics_snapshots
                WHERE client_id = ? AND provider IN ({placeholders})
                ORDER BY retrieved_at DESC LIMIT 500;
                """,
                [client_id, *plats],
            ).fetchall()

        published = [dict(r) for r in jobs if r["status"] in {"published", "uploaded"}]
        pending = [dict(r) for r in jobs if r["status"] in {"pending", "scheduled", "uploading", "processing_container", "ready_to_publish", "awaiting_approval"}]
        failed = [dict(r) for r in jobs if r["status"] in {"failed", "expired", "needs_attention"}]

        yt_metrics: list[dict[str, Any]] = []
        ig_metrics: list[dict[str, Any]] = []
        limitations: list[str] = [
            "YouTube views and Instagram reach/views use distinct platform definitions and are reported separately.",
            "Missing or permission-gated metrics are preserved as null/unavailable rather than zero.",
            "YouTube Analytics API reports typically lag 48–72 hours.",
        ]
        for s in snaps:
            row = dict(s)
            if row["provider"] == "youtube":
                yt_metrics.append(row)
            else:
                ig_metrics.append(row)

        if not yt_metrics and "youtube" in plats:
            limitations.append("No YouTube analytics snapshots retrieved for this client in the selected period.")
        if not ig_metrics and "instagram" in plats:
            limitations.append("No Instagram Insights snapshots retrieved for this client in the selected period.")

        summary = {
            "client_id": client_id,
            "client_name": str(cl["display_name"]),
            "project_id": project_id,
            "reporting_start": reporting_start,
            "reporting_end": reporting_end,
            "published_count": len(published),
            "pending_count": len(pending),
            "failed_count": len(failed),
            "published_assets": [
                {
                    "job_id": str(j["id"]),
                    "provider": str(j["provider"]),
                    "account_name": str(j["account_name"]),
                    "status": str(j["status"]),
                    "remote_media_id": j["external_video_id"],
                    "url": j["external_video_url"],
                    "published_at": j["published_at"],
                }
                for j in published
            ],
            "youtube_metrics": yt_metrics[:100],
            "instagram_metrics": ig_metrics[:100],
            "generated_at": _utc_now_iso(),
        }
        rid = str(uuid.uuid4())
        rep_title = title.strip() or f"{cl['display_name']} — {reporting_start} to {reporting_end}"
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO client_report_records (
                    id, client_id, project_id, title, reporting_start, reporting_end,
                    platforms_json, campaign_ids_json, summary_json, limitations_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?);
                """,
                (
                    rid, client_id, project_id, rep_title, reporting_start, reporting_end,
                    json.dumps(plats), json.dumps(summary), json.dumps(limitations), _utc_now_iso(),
                ),
            )
        return self.get_report(rid) or {}

    def get_report(self, report_id: str, *, client_id: str | None = None) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM client_report_records WHERE id = ?;", (report_id,)).fetchone()
        if row is None:
            return None
        if client_id and row["client_id"] != client_id:
            return None
        return {
            "id": str(row["id"]),
            "client_id": str(row["client_id"]),
            "project_id": row["project_id"],
            "title": str(row["title"]),
            "reporting_start": str(row["reporting_start"]),
            "reporting_end": str(row["reporting_end"]),
            "platforms": json.loads(row["platforms_json"] or "[]"),
            "summary": json.loads(row["summary_json"] or "{}"),
            "limitations": json.loads(row["limitations_json"] or "[]"),
            "created_at": str(row["created_at"]),
        }

    def list_reports(self, *, client_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        where = "WHERE client_id = ?" if client_id else ""
        params = (client_id, min(200, max(1, int(limit)))) if client_id else (min(200, max(1, int(limit))),)
        with self.db.read_connection() as conn:
            ids = [str(r["id"]) for r in conn.execute(f"SELECT id FROM client_report_records {where} ORDER BY created_at DESC LIMIT ?;", params).fetchall()]
        return [r for rid in ids if (r := self.get_report(rid)) is not None]

    def format_csv(self, report: dict[str, Any]) -> str:
        """RFC 4180 CSV export of publication records & native platform metrics (no media bytes)."""
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["section", "platform", "remote_media_id", "metric_or_account", "value_or_status", "unit", "freshness", "timestamp"])
        summary = report.get("summary") or {}
        for asset in summary.get("published_assets") or []:
            writer.writerow(["publication", asset.get("provider"), asset.get("remote_media_id") or "", asset.get("account_name"), asset.get("status"), "", "", asset.get("published_at") or ""])
        for m in (summary.get("youtube_metrics") or []) + (summary.get("instagram_metrics") or []):
            val = "" if m.get("metric_value") is None else m.get("metric_value")
            writer.writerow(["metric", m.get("provider"), m.get("remote_media_id") or "", m.get("metric_name"), val if m.get("availability_status") == "available" else m.get("availability_status"), m.get("metric_unit"), m.get("data_freshness"), m.get("retrieved_at")])
        return buf.getvalue()
