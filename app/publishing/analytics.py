"""Unified Analytics Abstraction (YouTube Data v3 + Analytics API v2 & Instagram Insights v22.0+).

Non-negotiable integrity rules:
- Official authorized APIs ONLY (zero scraping, zero browser automation).
- Missing or unsupported metrics are stored as NULL (`availability_status != 'available'`), NEVER 0.
- Append-only historical snapshots (`analytics_snapshots`) preserve provenance, reporting window,
  API version, endpoint, retrieval timestamp, and freshness (`realtime_counter` vs `delayed_48_72h`).
- Never silently widens YouTube OAuth scopes; checks granted scopes before calling Analytics API v2.
- Content performance breakdown is strictly descriptive (zero causal claims or viral predictions).
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.publishing.instagram_service import InstagramPublishingService
from app.publishing.notifications import NotificationService
from app.publishing.schemas import PublishingProviderError
from app.publishing.service import PublishingService
from app.storage.database import Database

YOUTUBE_DATA_API_BASE = "https://www.googleapis.com/youtube/v3"
YOUTUBE_ANALYTICS_API_URL = "https://youtubeanalytics.googleapis.com/v2/reports"
YT_ANALYTICS_SCOPE = "https://www.googleapis.com/auth/yt-analytics.readonly"
YT_ANALYTICS_MONETARY_SCOPE = "https://www.googleapis.com/auth/yt-analytics-monetary.readonly"
IG_GRAPH_HOST = "https://graph.instagram.com"

# Current Meta Graph API v22.0+ Reels insight metrics (uses 'views', NEVER deprecated 'plays').
IG_REELS_METRICS: tuple[tuple[str, str], ...] = (
    ("views", "count"),
    ("reach", "count"),
    ("likes", "count"),
    ("comments", "count"),
    ("shares", "count"),
    ("saved", "count"),
    ("total_interactions", "count"),
    ("ig_reels_avg_watch_time", "seconds"),  # API returns ms; converted to seconds cleanly.
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class MetricObservation:
    metric_name: str
    metric_value: float | None
    metric_unit: str
    availability_status: str  # available | unavailable | permission_missing | unsupported
    data_freshness: str  # realtime_counter | delayed_48_72h | cached | unavailable
    source_endpoint: str
    api_version: str
    reporting_start: str | None = None
    reporting_end: str | None = None
    remote_media_id: str | None = None
    media_asset_id: str | None = None
    campaign_id: str | None = None
    note: str = ""


class AnalyticsProvider(ABC):
    provider_id: str

    @abstractmethod
    def fetch_media_metrics(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        media_items: list[dict[str, Any]],
        reporting_start: str,
        reporting_end: str,
    ) -> list[MetricObservation]: ...


class YouTubeAnalyticsProvider(AnalyticsProvider):
    provider_id = "youtube"

    def __init__(self, *, http_client: httpx.Client | None = None, timeout_sec: float = 30.0) -> None:
        self._client = http_client
        self.timeout_sec = timeout_sec

    def _get(self, url: str, *, params: dict[str, Any], access_token: str) -> httpx.Response:
        headers = {"Authorization": f"Bearer {access_token}"}
        if self._client is not None:
            return self._client.get(url, params=params, headers=headers, timeout=self.timeout_sec)
        with httpx.Client(timeout=self.timeout_sec, follow_redirects=False) as client:
            return client.get(url, params=params, headers=headers)

    def fetch_media_metrics(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        media_items: list[dict[str, Any]],
        reporting_start: str,
        reporting_end: str,
    ) -> list[MetricObservation]:
        out: list[MetricObservation] = []
        vids = [str(m["external_video_id"]) for m in media_items if m.get("external_video_id")]
        by_vid = {str(m["external_video_id"]): m for m in media_items if m.get("external_video_id")}
        if not vids:
            return out

        # 1. Official YouTube Data API v3 public/current statistics counters (batches of 50)
        for i in range(0, len(vids), 50):
            batch = vids[i : i + 50]
            resp = self._get(
                f"{YOUTUBE_DATA_API_BASE}/videos",
                params={"part": "statistics", "id": ",".join(batch)},
                access_token=access_token,
            )
            if resp.status_code in {401, 403}:
                raise PublishingProviderError("youtube_stats_permission", f"YouTube statistics rejected (HTTP {resp.status_code}).", reauth_required=resp.status_code == 401)
            if resp.status_code == 429:
                raise PublishingProviderError("youtube_rate_limit", "YouTube Data API rate/quota limit reached.", http_status=429, retryable=True)
            if resp.status_code != 200:
                raise PublishingProviderError("youtube_stats_error", f"YouTube Data API statistics HTTP {resp.status_code}.", http_status=resp.status_code, retryable=resp.status_code >= 500)
            for item in resp.json().get("items") or []:
                vid = str(item.get("id") or "")
                stats = item.get("statistics") or {}
                src = by_vid.get(vid, {})
                for key, label in (("viewCount", "views"), ("likeCount", "likes"), ("commentCount", "comments")):
                    raw_val = stats.get(key)
                    val = float(raw_val) if raw_val is not None and str(raw_val).isdigit() else None
                    out.append(
                        MetricObservation(
                            metric_name=label,
                            metric_value=val,
                            metric_unit="count",
                            availability_status="available" if val is not None else "unavailable",
                            data_freshness="realtime_counter",
                            source_endpoint="youtube.videos.list?part=statistics",
                            api_version="v3",
                            reporting_start=reporting_start,
                            reporting_end=reporting_end,
                            remote_media_id=vid,
                            media_asset_id=src.get("media_asset_id"),
                            campaign_id=src.get("campaign_id"),
                            note="Public API counter snapshot (not audience retention analytics).",
                        )
                    )

        # 2. Optional YouTube Analytics API v2 (ONLY when yt-analytics.readonly explicitly granted!)
        granted = set(account.get("granted_scopes") or [])
        if YT_ANALYTICS_SCOPE not in granted:
            out.append(
                MetricObservation(
                    metric_name="youtube_analytics_api_v2",
                    metric_value=None,
                    metric_unit="bundle",
                    availability_status="permission_missing",
                    data_freshness="unavailable",
                    source_endpoint="youtubeAnalytics.reports.query",
                    api_version="v2",
                    reporting_start=reporting_start,
                    reporting_end=reporting_end,
                    note=f"Optional scope '{YT_ANALYTICS_SCOPE}' not granted. Reauthorize incrementally to enable watch-time/retention reports (48-72h latency).",
                )
            )
            return out

        metrics_list = [
            "views", "estimatedMinutesWatched", "averageViewDuration",
            "averageViewPercentage", "likes", "comments", "shares", "subscribersGained",
        ]
        # Only request monetary metrics if explicitly granted!
        if YT_ANALYTICS_MONETARY_SCOPE in granted:
            metrics_list.append("estimatedRevenue")

        resp = self._get(
            YOUTUBE_ANALYTICS_API_URL,
            params={
                "ids": "channel==MINE",
                "startDate": reporting_start[:10],
                "endDate": reporting_end[:10],
                "dimensions": "video",
                "metrics": ",".join(metrics_list),
                "filters": f"video=={','.join(vids[:200])}",
            },
            access_token=access_token,
        )
        if resp.status_code == 200:
            data = resp.json()
            headers = [str(h.get("name")) for h in (data.get("columnHeaders") or [])]
            for row in data.get("rows") or []:
                row_map = dict(zip(headers, row))
                vid = str(row_map.get("video") or "")
                src = by_vid.get(vid, {})
                for mname in metrics_list:
                    raw = row_map.get(mname)
                    val = float(raw) if isinstance(raw, (int, float)) else None
                    unit = "minutes" if mname == "estimatedMinutesWatched" else ("seconds" if mname == "averageViewDuration" else ("percent" if mname == "averageViewPercentage" else ("currency" if mname == "estimatedRevenue" else "count")))
                    out.append(
                        MetricObservation(
                            metric_name=mname,
                            metric_value=val,
                            metric_unit=unit,
                            availability_status="available" if val is not None else "unavailable",
                            data_freshness="delayed_48_72h",
                            source_endpoint="youtubeAnalytics.reports.query",
                            api_version="v2",
                            reporting_start=reporting_start[:10],
                            reporting_end=reporting_end[:10],
                            remote_media_id=vid,
                            media_asset_id=src.get("media_asset_id"),
                            campaign_id=src.get("campaign_id"),
                            note="YouTube Analytics data commonly lags 48–72 hours.",
                        )
                    )
        else:
            out.append(
                MetricObservation(
                    metric_name="youtube_analytics_api_v2",
                    metric_value=None,
                    metric_unit="bundle",
                    availability_status="permission_missing" if resp.status_code in {401, 403} else "unavailable",
                    data_freshness="unavailable",
                    source_endpoint="youtubeAnalytics.reports.query",
                    api_version="v2",
                    reporting_start=reporting_start[:10],
                    reporting_end=reporting_end[:10],
                    note=f"YouTube Analytics API returned HTTP {resp.status_code}.",
                )
            )
        return out


class InstagramInsightsProvider(AnalyticsProvider):
    provider_id = "instagram"

    def __init__(self, *, api_version: str = "v22.0", http_client: httpx.Client | None = None, timeout_sec: float = 30.0) -> None:
        self.api_version = api_version.strip() or "v22.0"
        self._client = http_client
        self.timeout_sec = timeout_sec

    def _get(self, url: str, *, params: dict[str, Any], access_token: str) -> httpx.Response:
        headers = {"Authorization": f"Bearer {access_token}"}
        if self._client is not None:
            return self._client.get(url, params=params, headers=headers, timeout=self.timeout_sec)
        with httpx.Client(timeout=self.timeout_sec, follow_redirects=False) as client:
            return client.get(url, params=params, headers=headers)

    def fetch_media_metrics(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        media_items: list[dict[str, Any]],
        reporting_start: str,
        reporting_end: str,
    ) -> list[MetricObservation]:
        out: list[MetricObservation] = []
        base = f"{IG_GRAPH_HOST}/{self.api_version}"
        metric_names = ",".join(m for m, _ in IG_REELS_METRICS)
        units = dict(IG_REELS_METRICS)

        for item in media_items:
            mid = str(item.get("external_video_id") or "")
            if not mid:
                continue
            resp = self._get(f"{base}/{mid}/insights", params={"metric": metric_names}, access_token=access_token)
            if resp.status_code == 200:
                found: dict[str, float | None] = {}
                for entry in resp.json().get("data") or []:
                    name = str(entry.get("name") or "")
                    vals = entry.get("values") or []
                    raw_v = vals[0].get("value") if vals and isinstance(vals[0], dict) else None
                    if isinstance(raw_v, (int, float)):
                        found[name] = round(float(raw_v) / 1000.0, 3) if name == "ig_reels_avg_watch_time" else float(raw_v)
                    else:
                        found[name] = None
                for mname, unit in IG_REELS_METRICS:
                    v = found.get(mname)
                    out.append(
                        MetricObservation(
                            metric_name=mname,
                            metric_value=v,
                            metric_unit=unit,
                            availability_status="available" if v is not None else "unsupported",
                            data_freshness="realtime_counter",
                            source_endpoint=f"/{mid}/insights",
                            api_version=self.api_version,
                            reporting_start=reporting_start,
                            reporting_end=reporting_end,
                            remote_media_id=mid,
                            media_asset_id=item.get("media_asset_id"),
                            campaign_id=item.get("campaign_id"),
                            note="Converted from ms to seconds." if mname == "ig_reels_avg_watch_time" and v is not None else "",
                        )
                    )
            elif resp.status_code in {401, 403}:
                raise PublishingProviderError(
                    "instagram_insights_permission",
                    f"Instagram Insights permission denied (HTTP {resp.status_code}).",
                    http_status=resp.status_code,
                    reauth_required=resp.status_code == 401,
                )
            elif resp.status_code == 429:
                raise PublishingProviderError("instagram_rate_limit", "Instagram Insights rate limit reached.", http_status=429, retryable=True)
            else:
                # Per-metric fallback so one unsupported metric doesn't wipe all valid insights!
                for mname, unit in IG_REELS_METRICS:
                    r_one = self._get(f"{base}/{mid}/insights", params={"metric": mname}, access_token=access_token)
                    if r_one.status_code == 200:
                        data = r_one.json().get("data") or []
                        vals = data[0].get("values") if data else []
                        raw_v = vals[0].get("value") if vals and isinstance(vals[0], dict) else None
                        v = (round(float(raw_v) / 1000.0, 3) if mname == "ig_reels_avg_watch_time" else float(raw_v)) if isinstance(raw_v, (int, float)) else None
                        status = "available" if v is not None else "unavailable"
                    else:
                        v = None
                        status = "unsupported"
                    out.append(
                        MetricObservation(
                            metric_name=mname,
                            metric_value=v,
                            metric_unit=units[mname],
                            availability_status=status,
                            data_freshness="realtime_counter" if status == "available" else "unavailable",
                            source_endpoint=f"/{mid}/insights?metric={mname}",
                            api_version=self.api_version,
                            reporting_start=reporting_start,
                            reporting_end=reporting_end,
                            remote_media_id=mid,
                            media_asset_id=item.get("media_asset_id"),
                            campaign_id=item.get("campaign_id"),
                            note="Per-metric fallback (unsupported metric recorded as NULL, not 0)." if status != "available" else "",
                        )
                    )
        return out


class AnalyticsService:
    """Persists append-only analytics snapshots, sync audit runs & descriptive content breakdowns."""

    def __init__(
        self,
        *,
        db: Database,
        yt_service: PublishingService,
        ig_service: InstagramPublishingService,
        notifications: NotificationService,
        yt_analytics: YouTubeAnalyticsProvider | None = None,
        ig_insights: InstagramInsightsProvider | None = None,
    ) -> None:
        self.db = db
        self.yt = yt_service
        self.ig = ig_service
        self.notifications = notifications
        self.yt_provider = yt_analytics or YouTubeAnalyticsProvider()
        self.ig_provider = ig_insights or InstagramInsightsProvider(api_version=ig_service.config.instagram.graph_api_version)

    def sync_account(
        self,
        *,
        provider: str,
        account_id: str,
        reporting_start: str | None = None,
        reporting_end: str | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        rep_end = reporting_end or now.strftime("%Y-%m-%d")
        rep_start = reporting_start or (now - timedelta(days=30)).strftime("%Y-%m-%d")
        run_id = str(uuid.uuid4())
        started_iso = now.isoformat().replace("+00:00", "Z")

        with self.db.read_connection() as conn:
            acct_row = conn.execute(
                """
                SELECT ch.*, cn.granted_scopes_json, cn.status AS connection_status
                FROM publishing_channels ch
                JOIN publishing_connections cn ON cn.id = ch.connection_id
                WHERE ch.id = ? AND ch.provider = ?;
                """,
                (account_id, provider),
            ).fetchone()
            if acct_row is None:
                raise KeyError(f"{provider.title()} account not found.")
            acct = dict(acct_row)
            import json
            acct["granted_scopes"] = json.loads(acct.get("granted_scopes_json") or "[]")
            media_rows = conn.execute(
                """
                SELECT j.external_video_id, j.media_asset_id, j.project_id, j.client_id,
                       d.campaign_id
                FROM publishing_jobs j
                LEFT JOIN publishing_campaign_destinations d ON d.publishing_job_id = j.id
                WHERE j.channel_id = ? AND j.external_video_id IS NOT NULL AND j.status IN ('published', 'uploaded')
                LIMIT 100;
                """,
                (account_id,),
            ).fetchall()
            media_items = [dict(r) for r in media_rows]

        api_ver = "v3/v2" if provider == "youtube" else self.ig_provider.api_version
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO analytics_sync_runs (
                    id, provider, account_id, client_id, scope_kind, status,
                    reporting_start, reporting_end, api_version, started_at
                ) VALUES (?, ?, ?, ?, 'media', 'running', ?, ?, ?, ?);
                """,
                (run_id, provider, account_id, acct.get("client_id"), rep_start, rep_end, api_ver, started_iso),
            )

        status = "completed"
        err_code: str | None = None
        err_msg: str | None = None
        retrieved = 0
        unavailable = 0
        try:
            tok = self.yt.get_valid_access_token(acct["connection_id"]) if provider == "youtube" else self.ig.get_valid_access_token(acct["connection_id"])
            obs = (
                self.yt_provider.fetch_media_metrics(access_token=tok, account=acct, media_items=media_items, reporting_start=rep_start, reporting_end=rep_end)
                if provider == "youtube"
                else self.ig_provider.fetch_media_metrics(access_token=tok, account=acct, media_items=media_items, reporting_start=rep_start, reporting_end=rep_end)
            )
            now_iso = _utc_now_iso()
            with self.db.write_transaction() as conn:
                for o in obs:
                    if o.availability_status == "available":
                        retrieved += 1
                    else:
                        unavailable += 1
                    conn.execute(
                        """
                        INSERT INTO analytics_snapshots (
                            id, sync_run_id, provider, account_id, remote_media_id,
                            media_asset_id, campaign_id, client_id, project_id,
                            metric_name, metric_value, metric_unit, metric_definition_version,
                            reporting_start, reporting_end, retrieved_at, data_freshness,
                            api_version, source_endpoint, availability_status, note
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '1.0', ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            str(uuid.uuid4()), run_id, provider, account_id, o.remote_media_id,
                            o.media_asset_id, o.campaign_id, acct.get("client_id"), None,
                            o.metric_name, o.metric_value, o.metric_unit,
                            o.reporting_start, o.reporting_end, now_iso, o.data_freshness,
                            o.api_version, o.source_endpoint, o.availability_status, o.note[:300],
                        ),
                    )
            if unavailable > 0 and retrieved > 0:
                status = "partial"
            elif unavailable > 0 and retrieved == 0:
                status = "permission_missing" if any(o.availability_status == "permission_missing" for o in obs) else "partial"
            self.notifications.notify(
                category="analytics_refreshed",
                severity="success" if status == "completed" else "warning",
                title=f"{provider.title()} analytics sync ({status})",
                message=f"Retrieved {retrieved} metric(s), {unavailable} unavailable/permission-gated.",
                client_id=acct.get("client_id"),
                entity_type="account",
                entity_id=account_id,
            )
        except PublishingProviderError as exc:
            err_code = exc.code
            err_msg = exc.message
            status = "rate_limited" if exc.http_status == 429 else ("permission_missing" if exc.reauth_required else "failed")
            if exc.reauth_required:
                self.notifications.notify(
                    category="reauthorization_required",
                    severity="error",
                    title=f"{provider.title()} reauthorization required",
                    message=exc.message,
                    client_id=acct.get("client_id"),
                    entity_type="account",
                    entity_id=account_id,
                )

        done_iso = _utc_now_iso()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE analytics_sync_runs
                SET status = ?, metrics_retrieved = ?, metrics_unavailable = ?,
                    error_code = ?, error_message = ?, completed_at = ?
                WHERE id = ?;
                """,
                (status, retrieved, unavailable, err_code, err_msg, done_iso, run_id),
            )
        return {
            "id": run_id,
            "provider": provider,
            "account_id": account_id,
            "status": status,
            "metrics_retrieved": retrieved,
            "metrics_unavailable": unavailable,
            "reporting_start": rep_start,
            "reporting_end": rep_end,
            "error_code": err_code,
            "error_message": err_msg,
            "completed_at": done_iso,
        }

    def list_snapshots(
        self,
        *,
        provider: str | None = None,
        client_id: str | None = None,
        account_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if provider:
            clauses.append("provider = ?")
            params.append(provider)
        if client_id:
            clauses.append("client_id = ?")
            params.append(client_id)
        if account_id:
            clauses.append("account_id = ?")
            params.append(account_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(min(500, max(1, int(limit))))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM analytics_snapshots {where} ORDER BY retrieved_at DESC LIMIT ?;",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def list_sync_runs(self, *, client_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        where = "WHERE client_id = ?" if client_id else ""
        params = (client_id, min(200, max(1, int(limit)))) if client_id else (min(200, max(1, int(limit))),)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM analytics_sync_runs {where} ORDER BY started_at DESC LIMIT ?;",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def get_business_overview(self, *, client_id: str | None = None) -> dict[str, Any]:
        c_where = "WHERE client_id = ?" if client_id else ""
        params = (client_id,) if client_id else ()
        with self.db.read_connection() as conn:
            approved_clips = int(conn.execute(f"SELECT COUNT(*) FROM clip_work_items {'WHERE status IN (\"approved\",\"delivery_ready\",\"delivered\") AND client_id = ?' if client_id else 'WHERE status IN (\"approved\",\"delivery_ready\",\"delivered\")'};", params).fetchone()[0])
            total_pubs = int(conn.execute(f"SELECT COUNT(*) FROM publishing_jobs {c_where};", params).fetchone()[0])
            ok_pubs = int(conn.execute(f"SELECT COUNT(*) FROM publishing_jobs {'WHERE status IN (\"published\",\"uploaded\") AND client_id = ?' if client_id else 'WHERE status IN (\"published\",\"uploaded\")'};", params).fetchone()[0])
            fail_pubs = int(conn.execute(f"SELECT COUNT(*) FROM publishing_jobs {'WHERE status IN (\"failed\",\"expired\",\"needs_attention\") AND client_id = ?' if client_id else 'WHERE status IN (\"failed\",\"expired\",\"needs_attention\")'};", params).fetchone()[0])
            pending_pubs = int(conn.execute(f"SELECT COUNT(*) FROM publishing_jobs {'WHERE status IN (\"pending\",\"scheduled\",\"uploading\",\"processing_container\",\"ready_to_publish\",\"awaiting_approval\") AND client_id = ?' if client_id else 'WHERE status IN (\"pending\",\"scheduled\",\"uploading\",\"processing_container\",\"ready_to_publish\",\"awaiting_approval\")'};", params).fetchone()[0])
            last_sync = conn.execute(f"SELECT MAX(completed_at) FROM analytics_sync_runs {c_where};", params).fetchone()[0]
        success_rate = round((ok_pubs / total_pubs) * 100.0, 1) if total_pubs > 0 else None
        return {
            "approved_clips": approved_clips,
            "published_assets": ok_pubs,
            "total_publications": total_pubs,
            "publication_success_rate_pct": success_rate,
            "pending_content": pending_pubs,
            "failed_operations": fail_pubs,
            "last_analytics_sync_at": last_sync,
            "freshness_note": "Platform analytics are never aggregated blindly across YouTube and Instagram; missing metrics stay null.",
        }

    def get_content_performance_breakdown(self, *, client_id: str | None = None) -> dict[str, Any]:
        """Strictly descriptive breakdowns by platform, duration band, and posting hour (zero causal claims)."""
        c_where = "AND j.client_id = ?" if client_id else ""
        params = (client_id,) if client_id else ()
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT j.id, j.provider, j.published_at, j.media_asset_id, m.duration_sec,
                       p.content_type
                FROM publishing_jobs j
                LEFT JOIN media_assets m ON m.id = j.media_asset_id
                LEFT JOIN projects p ON p.id = j.project_id
                WHERE j.status IN ('published', 'uploaded') {c_where};
                """,
                params,
            ).fetchall()
        by_platform: dict[str, int] = {}
        by_duration: dict[str, int] = {}
        by_content_type: dict[str, int] = {}
        for r in rows:
            prov = str(r["provider"])
            by_platform[prov] = by_platform.get(prov, 0) + 1
            ct = str(r["content_type"] or "unspecified")
            by_content_type[ct] = by_content_type.get(ct, 0) + 1
            dur = r["duration_sec"]
            band = "unknown" if dur is None else ("<30s" if dur < 30 else ("30-60s" if dur <= 60 else ("60-90s" if dur <= 90 else ">90s")))
            by_duration[band] = by_duration.get(band, 0) + 1
        return {
            "sample_count": len(rows),
            "by_platform": by_platform,
            "by_duration_band": by_duration,
            "by_content_type": by_content_type,
            "disclaimer": "Descriptive counts only — not causal claims, viral predictions, or universal posting-time advice.",
        }

    def get_operational_analytics(self, *, client_id: str | None = None) -> dict[str, Any]:
        c_where = "WHERE client_id = ?" if client_id else ""
        params = (client_id,) if client_id else ()
        with self.db.read_connection() as conn:
            retries = int(conn.execute(f"SELECT COALESCE(SUM(retry_count), 0) FROM publishing_jobs {c_where};", params).fetchone()[0])
            err_rows = conn.execute(
                f"SELECT error_code, COUNT(*) AS cnt FROM publishing_jobs WHERE error_code IS NOT NULL {'AND client_id = ?' if client_id else ''} GROUP BY error_code ORDER BY cnt DESC LIMIT 10;",
                params,
            ).fetchall()
            if client_id:
                # Phase 17 fix: strictly isolate container failures through publishing_jobs.client_id!
                cont_fail = int(
                    conn.execute(
                        """
                        SELECT COUNT(*)
                        FROM instagram_media_containers c
                        JOIN publishing_jobs j ON j.id = c.publishing_job_id
                        WHERE c.status_code IN ('ERROR', 'EXPIRED') AND j.client_id = ?;
                        """,
                        (client_id,),
                    ).fetchone()[0]
                )
            else:
                cont_fail = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM instagram_media_containers WHERE status_code IN ('ERROR', 'EXPIRED');"
                    ).fetchone()[0]
                )
            last_sync = conn.execute(
                f"SELECT MAX(completed_at) FROM analytics_sync_runs WHERE status IN ('completed', 'partial') {'AND client_id = ?' if client_id else ''};",
                params,
            ).fetchone()[0]
        return {
            "scope": "client" if client_id else "global_admin",
            "client_id": client_id,
            "total_retries": retries,
            "container_failures": cont_fail,
            "errors_by_code": [{"error_code": str(r["error_code"]), "count": int(r["cnt"])} for r in err_rows],
            "last_successful_sync_at": last_sync,
        }
