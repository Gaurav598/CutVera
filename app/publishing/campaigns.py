"""Unified cross-platform campaigns, DST-aware UTC scheduling, content calendar & independent destination execution."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field

from app.publishing.instagram_schemas import InstagramReelMetadata
from app.publishing.instagram_service import InstagramPublishingService
from app.publishing.notifications import NotificationService
from app.publishing.repository import PublishingRepository
from app.publishing.schemas import PrivacyStatus, YouTubeMetadata
from app.publishing.service import PublishingService
from app.storage.database import Database


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_to_utc_iso(raw_ts: str | None, tz_name: str = "UTC", *, strict_dst: bool = False) -> str | None:
    """Strictly convert a timestamp to UTC ISO-8601 using standard Python zoneinfo + IANA tzdata.

    - Handles every IANA timezone (including Asia/Kolkata, Australia/Sydney, America/New_York, Europe/London).
    - When `strict_dst=True`, rejects nonexistent spring-forward times and ambiguous fall-back times cleanly.
    """
    if not raw_ts or not str(raw_ts).strip():
        return None
    text = str(raw_ts).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"Invalid timestamp format: {text!r}") from exc
    if dt.tzinfo is None:
        name = (tz_name or "").strip()
        if not name:
            raise ValueError("Timezone-free timestamps require an explicit IANA timezone identifier.")
        try:
            tz = ZoneInfo(name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unsupported or unknown IANA timezone identifier: {name!r}") from exc
        if strict_dst:
            dt0 = dt.replace(tzinfo=tz, fold=0)
            dt1 = dt.replace(tzinfo=tz, fold=1)
            # Nonexistent spring-forward wall time fails round-trip!
            rt0 = dt0.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)
            if rt0 != dt:
                raise ValueError(f"Nonexistent local time during DST spring-forward in {name}: {text!r}")
            # Ambiguous fall-back wall time yields different UTC instants for fold=0 vs fold=1!
            if dt0.astimezone(timezone.utc) != dt1.astimezone(timezone.utc):
                raise ValueError(f"Ambiguous local time during DST fall-back in {name}: {text!r}; supply an explicit UTC offset.")
            dt = dt0
        else:
            dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def format_in_timezone(utc_iso: str | None, tz_name: str = "UTC") -> str | None:
    if not utc_iso:
        return None
    try:
        dt = datetime.fromisoformat(str(utc_iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        tz = ZoneInfo((tz_name or "UTC").strip())
        return dt.astimezone(tz).isoformat()
    except (ValueError, ZoneInfoNotFoundError):
        return utc_iso


def derive_campaign_status(dest_statuses: list[str]) -> str:
    """Never hide partial failures: mixed success + failure strictly reports 'partially_published'."""
    if not dest_statuses:
        return "draft"
    s_set = set(dest_statuses)
    done_ok = {"published", "uploaded"}
    failed_like = {"failed", "expired", "needs_attention"}
    active = {"uploading", "processing", "ready_to_publish", "pending"}
    if s_set <= {"cancelled"}:
        return "cancelled"
    non_cancelled = [s for s in dest_statuses if s != "cancelled"]
    nc_set = set(non_cancelled)
    if nc_set and nc_set <= done_ok:
        return "published"
    if (nc_set & done_ok) and (nc_set - done_ok):
        return "partially_published"
    if nc_set & active:
        return "in_progress"
    if nc_set and nc_set <= {"scheduled"}:
        return "scheduled"
    if nc_set & failed_like:
        return "needs_attention" if ("needs_attention" in nc_set) else "failed"
    return "draft"


class CampaignDestinationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(pattern="^(youtube|instagram)$")
    account_id: str = Field(min_length=1, max_length=64)
    scheduled_publish_at: str | None = Field(default=None, max_length=64)
    local_timezone: str = Field(default="UTC", max_length=64)
    privacy_status: str = Field(default="private", pattern="^(private|unlisted|public)$")
    public_publish_confirmed: bool = False
    authorization_basis_confirmed: bool = False
    auto_publish_authorized: bool = False
    youtube_metadata: YouTubeMetadata | None = None
    instagram_metadata: InstagramReelMetadata | None = None
    allow_long_form: bool = False


class CreateCampaignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str | None = Field(default=None, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)
    media_asset_id: str = Field(min_length=1, max_length=64)
    work_item_id: str | None = Field(default=None, max_length=64)
    render_revision_id: str | None = Field(default=None, max_length=64)
    delivery_package_id: str | None = Field(default=None, max_length=64)
    title: str = Field(min_length=1, max_length=120)
    shared_description: str = Field(default="", max_length=5000)
    shared_hashtags: list[str] = Field(default_factory=list, max_length=30)
    language: str = Field(default="en", max_length=16)
    brand_profile_id: str | None = Field(default=None, max_length=64)
    campaign_type: str = Field(default="clip_distribution", max_length=64)
    destinations: list[CampaignDestinationInput] = Field(min_length=1, max_length=20)


class RescheduleDestinationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scheduled_publish_at: str = Field(min_length=1, max_length=64)
    local_timezone: str = Field(default="UTC", max_length=64)


class CampaignService:
    """Orchestrates multi-platform publishing campaigns using the existing YouTube & Instagram services."""

    def __init__(
        self,
        *,
        db: Database,
        repo: PublishingRepository,
        yt_service: PublishingService,
        ig_service: InstagramPublishingService,
        notifications: NotificationService,
    ) -> None:
        self.db = db
        self.repo = repo
        self.yt = yt_service
        self.ig = ig_service
        self.notifications = notifications

    def create_campaign(self, req: CreateCampaignRequest) -> dict[str, Any]:
        """Validate every destination independently and create provider-native jobs without coupling failures."""
        camp_id = str(uuid.uuid4())
        now = _utc_now_iso()
        # Enforce client ownership before persisting anything.
        if req.project_id:
            with self.db.read_connection() as conn:
                proj = conn.execute("SELECT client_id FROM projects WHERE id = ?;", (req.project_id,)).fetchone()
                if proj and req.client_id and proj["client_id"] != req.client_id:
                    raise ValueError("Selected project belongs to a different client.")

        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO publishing_campaigns (
                    id, client_id, project_id, media_asset_id, work_item_id,
                    render_revision_id, delivery_package_id, title, shared_description,
                    shared_hashtags_json, language, brand_profile_id, campaign_type,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?);
                """,
                (
                    camp_id, req.client_id, req.project_id, req.media_asset_id,
                    req.work_item_id, req.render_revision_id, req.delivery_package_id,
                    req.title.strip(), req.shared_description.strip(),
                    json.dumps(req.shared_hashtags), req.language, req.brand_profile_id,
                    req.campaign_type, now, now,
                ),
            )

        dest_results: list[dict[str, Any]] = []
        for idx, d in enumerate(req.destinations):
            dest_id = str(uuid.uuid4())
            norm_sched = parse_to_utc_iso(d.scheduled_publish_at, d.local_timezone)
            if d.provider == "youtube":
                sched_mode = "native_provider" if norm_sched else "immediate"
            else:
                # Instagram Login has NO native publishAt -> local UTC scheduler ONLY!
                sched_mode = "local_utc_scheduler" if norm_sched else "immediate"

            pub_job_id: str | None = None
            dest_status = "scheduled" if norm_sched else "pending"
            err_sum: str | None = None
            override_json: dict[str, Any] = {}
            idem = hashlib.sha256(
                f"camp|{camp_id}|{d.provider}|{d.account_id}|{norm_sched or 'now'}|{idx}".encode("utf-8")
            ).hexdigest()[:32]

            try:
                if d.provider == "youtube":
                    meta = d.youtube_metadata or YouTubeMetadata(
                        title=req.title[:100],
                        description=req.shared_description[:5000],
                        tags=[t.lstrip("#") for t in req.shared_hashtags],
                        default_language=req.language,
                    )
                    override_json = meta.model_dump(mode="json")
                    priv = PrivacyStatus(d.privacy_status)
                    job, _ = self.yt.create_publishing_job(
                        channel_id=d.account_id,
                        media_asset_id=req.media_asset_id,
                        metadata=meta,
                        privacy_status=priv,
                        public_publish_confirmed=d.public_publish_confirmed,
                        scheduled_publish_at=norm_sched,
                        local_timezone=d.local_timezone,
                        client_id=req.client_id,
                        project_id=req.project_id,
                        work_item_id=req.work_item_id,
                        render_revision_id=req.render_revision_id,
                        delivery_package_id=req.delivery_package_id,
                        allow_long_form=d.allow_long_form,
                        start_immediately=False,
                        idempotency_key=idem,
                    )
                    pub_job_id = job["id"]
                    dest_status = "scheduled" if norm_sched else job["status"]
                else:
                    ig_meta = d.instagram_metadata or InstagramReelMetadata(
                        caption=req.shared_description[:2200] or req.title[:2200],
                        hashtags=req.shared_hashtags,
                    )
                    override_json = ig_meta.model_dump(mode="json")
                    job, _ = self.ig.create_reel_job(
                        account_id=d.account_id,
                        media_asset_id=req.media_asset_id,
                        metadata=ig_meta,
                        client_id=req.client_id,
                        project_id=req.project_id,
                        work_item_id=req.work_item_id,
                        render_revision_id=req.render_revision_id,
                        delivery_package_id=req.delivery_package_id,
                        allow_long_form=d.allow_long_form,
                        prepare_now=False,  # Never create IG containers far ahead of schedule!
                        idempotency_key=idem,
                    )
                    pub_job_id = job["id"]
                    if norm_sched:
                        self.repo.update_job(
                            pub_job_id,
                            status="scheduled",
                            scheduled_publish_at=norm_sched,
                            local_timezone=d.local_timezone,
                        )
                        dest_status = "scheduled"
                    else:
                        dest_status = "pending"
            except Exception as exc:
                # Independent destination failure: DO NOT abort sibling destinations!
                dest_status = "failed"
                err_sum = str(exc)[:300]
                self.notifications.notify(
                    category="campaign_destination_failed",
                    severity="error",
                    title=f"{d.provider.title()} destination failed in '{req.title}'",
                    message=err_sum,
                    client_id=req.client_id,
                    project_id=req.project_id,
                    entity_type="campaign",
                    entity_id=camp_id,
                )

            with self.db.write_transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO publishing_campaign_destinations (
                        id, campaign_id, provider, account_id, publishing_job_id,
                        metadata_override_json, scheduled_publish_at, local_timezone,
                        scheduling_mode, auto_publish_authorized, public_publish_confirmed,
                        authorization_basis_confirmed, status, error_summary, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        dest_id, camp_id, d.provider, d.account_id, pub_job_id,
                        json.dumps(override_json, ensure_ascii=False, separators=(",", ":")),
                        norm_sched, d.local_timezone, sched_mode,
                        1 if d.auto_publish_authorized else 0,
                        1 if d.public_publish_confirmed else 0,
                        1 if d.authorization_basis_confirmed else 0,
                        dest_status, err_sum, now, now,
                    ),
                )
            dest_results.append({"id": dest_id, "status": dest_status, "error_summary": err_sum})

        self.refresh_campaign_status(camp_id)
        return self.get_campaign(camp_id) or {}

    def refresh_campaign_status(self, campaign_id: str) -> str:
        """Synchronize destination states from underlying publishing_jobs and compute honest rollup."""
        with self.db.read_connection() as conn:
            dests = conn.execute(
                """
                SELECT d.id, d.status AS d_status, j.status AS j_status
                FROM publishing_campaign_destinations d
                LEFT JOIN publishing_jobs j ON j.id = d.publishing_job_id
                WHERE d.campaign_id = ?;
                """,
                (campaign_id,),
            ).fetchall()
        effective: list[str] = []
        now = _utc_now_iso()
        with self.db.write_transaction() as conn:
            for row in dests:
                jst = str(row["j_status"] or row["d_status"])
                mapped = {
                    "processing_container": "processing",
                    "creating_container": "processing",
                    "preparing_media_delivery": "processing",
                    "validating_media": "pending",
                    "awaiting_approval": "ready_to_publish",
                    "publishing": "uploading",
                }.get(jst, jst)
                if mapped not in {
                    "pending", "scheduled", "uploading", "processing", "ready_to_publish",
                    "published", "uploaded", "failed", "cancelled", "needs_attention", "expired",
                }:
                    mapped = "pending"
                conn.execute(
                    "UPDATE publishing_campaign_destinations SET status = ?, updated_at = ? WHERE id = ?;",
                    (mapped, now, row["id"]),
                )
                effective.append(mapped)
            rollup = derive_campaign_status(effective)
            conn.execute(
                "UPDATE publishing_campaigns SET status = ?, updated_at = ? WHERE id = ?;",
                (rollup, now, campaign_id),
            )
        return rollup

    def get_campaign(self, campaign_id: str, *, client_id: str | None = None) -> dict[str, Any] | None:
        self.refresh_campaign_status(campaign_id)
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT c.*, cl.display_name AS client_name, p.name AS project_name,
                       m.original_filename AS media_filename
                FROM publishing_campaigns c
                LEFT JOIN clients cl ON cl.id = c.client_id
                LEFT JOIN projects p ON p.id = c.project_id
                LEFT JOIN media_assets m ON m.id = c.media_asset_id
                WHERE c.id = ?;
                """,
                (campaign_id,),
            ).fetchone()
            if row is None:
                return None
            if client_id and row["client_id"] and row["client_id"] != client_id:
                return None
            dest_rows = conn.execute(
                """
                SELECT d.*, ch.local_alias AS account_name, ch.handle AS account_handle,
                       j.external_video_id, j.external_video_url, j.status AS job_status,
                       j.error_message AS job_error, j.retry_count
                FROM publishing_campaign_destinations d
                JOIN publishing_channels ch ON ch.id = d.account_id
                LEFT JOIN publishing_jobs j ON j.id = d.publishing_job_id
                WHERE d.campaign_id = ?
                ORDER BY d.created_at ASC;
                """,
                (campaign_id,),
            ).fetchall()
        dests = [
            {
                "id": str(dr["id"]),
                "campaign_id": str(dr["campaign_id"]),
                "provider": str(dr["provider"]),
                "account_id": str(dr["account_id"]),
                "account_name": str(dr["account_name"]),
                "account_handle": str(dr["account_handle"]),
                "publishing_job_id": dr["publishing_job_id"],
                "metadata_override": json.loads(dr["metadata_override_json"] or "{}"),
                "scheduled_publish_at": dr["scheduled_publish_at"],
                "local_timezone": str(dr["local_timezone"]),
                "scheduling_mode": str(dr["scheduling_mode"]),
                "auto_publish_authorized": bool(dr["auto_publish_authorized"]),
                "public_publish_confirmed": bool(dr["public_publish_confirmed"]),
                "authorization_basis_confirmed": bool(dr["authorization_basis_confirmed"]),
                "status": str(dr["status"]),
                "job_status": dr["job_status"],
                "external_video_id": dr["external_video_id"],
                "external_video_url": dr["external_video_url"],
                "retry_count": int(dr["retry_count"] or 0),
                "error_summary": dr["error_summary"] or dr["job_error"],
            }
            for dr in dest_rows
        ]
        ok_cnt = sum(1 for x in dests if x["status"] in {"published", "uploaded"})
        fail_cnt = sum(1 for x in dests if x["status"] in {"failed", "expired", "needs_attention"})
        scheds = sorted(x["scheduled_publish_at"] for x in dests if x["scheduled_publish_at"] and x["status"] == "scheduled")
        urls = [x["external_video_url"] for x in dests if x["external_video_url"]]
        return {
            "id": str(row["id"]),
            "client_id": row["client_id"],
            "client_name": row["client_name"] or "",
            "project_id": row["project_id"],
            "project_name": row["project_name"] or "",
            "media_asset_id": str(row["media_asset_id"]),
            "media_filename": row["media_filename"] or "",
            "work_item_id": row["work_item_id"],
            "render_revision_id": row["render_revision_id"],
            "delivery_package_id": row["delivery_package_id"],
            "title": str(row["title"]),
            "shared_description": str(row["shared_description"]),
            "shared_hashtags": json.loads(row["shared_hashtags_json"] or "[]"),
            "language": str(row["language"]),
            "brand_profile_id": row["brand_profile_id"],
            "campaign_type": str(row["campaign_type"]),
            "status": str(row["status"]),
            "success_count": ok_cnt,
            "failed_count": fail_cnt,
            "next_scheduled_at": scheds[0] if scheds else None,
            "latest_publication_url": urls[-1] if urls else None,
            "destinations": dests,
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def list_campaigns(self, *, client_id: str | None = None, project_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if client_id:
            clauses.append("client_id = ?")
            params.append(client_id)
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(min(200, max(1, int(limit))))
        with self.db.read_connection() as conn:
            ids = [str(r["id"]) for r in conn.execute(f"SELECT id FROM publishing_campaigns {where} ORDER BY created_at DESC LIMIT ?;", params).fetchall()]
        return [c for cid in ids if (c := self.get_campaign(cid)) is not None]

    def reschedule_destination(self, campaign_id: str, dest_id: str, *, scheduled_publish_at: str, local_timezone: str) -> dict[str, Any]:
        norm_utc = parse_to_utc_iso(scheduled_publish_at, local_timezone)
        now = _utc_now_iso()
        with self.db.read_connection() as conn:
            d = conn.execute(
                "SELECT * FROM publishing_campaign_destinations WHERE id = ? AND campaign_id = ?;",
                (dest_id, campaign_id),
            ).fetchone()
        if d is None:
            raise KeyError("Campaign destination not found.")
        if d["status"] in {"published", "cancelled"}:
            raise ValueError(f"Cannot reschedule destination in status '{d['status']}'.")
        sched_mode = "native_provider" if d["provider"] == "youtube" else "local_utc_scheduler"
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE publishing_campaign_destinations
                SET scheduled_publish_at = ?, local_timezone = ?, scheduling_mode = ?, status = 'scheduled', updated_at = ?
                WHERE id = ?;
                """,
                (norm_utc, local_timezone, sched_mode, now, dest_id),
            )
        if d["publishing_job_id"]:
            self.repo.update_job(
                str(d["publishing_job_id"]),
                scheduled_publish_at=norm_utc,
                local_timezone=local_timezone,
                status="scheduled",
            )
        return self.get_campaign(campaign_id) or {}

    def cancel_destination(self, campaign_id: str, dest_id: str) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            d = conn.execute(
                "SELECT * FROM publishing_campaign_destinations WHERE id = ? AND campaign_id = ?;",
                (dest_id, campaign_id),
            ).fetchone()
        if d is None:
            raise KeyError("Campaign destination not found.")
        if d["publishing_job_id"]:
            if d["provider"] == "youtube":
                self.yt.request_cancel(str(d["publishing_job_id"]))
            else:
                self.ig.cancel_job(str(d["publishing_job_id"]))
        with self.db.write_transaction() as conn:
            conn.execute(
                "UPDATE publishing_campaign_destinations SET status = 'cancelled', updated_at = ? WHERE id = ?;",
                (_utc_now_iso(), dest_id),
            )
        return self.get_campaign(campaign_id) or {}

    def retry_destination(self, campaign_id: str, dest_id: str) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            d = conn.execute(
                "SELECT * FROM publishing_campaign_destinations WHERE id = ? AND campaign_id = ?;",
                (dest_id, campaign_id),
            ).fetchone()
        if d is None:
            raise KeyError("Campaign destination not found.")
        if not d["publishing_job_id"]:
            raise ValueError("Destination has no underlying publishing job to retry.")
        if d["provider"] == "youtube":
            self.repo.update_job(str(d["publishing_job_id"]), status="pending", error_code=None, error_message=None)
            self.yt.start_upload_async(str(d["publishing_job_id"]))
        else:
            self.ig.retry_or_reconcile(str(d["publishing_job_id"]))
        return self.get_campaign(campaign_id) or {}

    def execute_due_instagram_job(self, job: dict[str, Any]) -> None:
        """Called by the single existing UTC scheduler in PublishingService (zero second scheduler!)."""
        job_id = str(job["id"])
        # Re-check authorization policy before creating container or publishing!
        with self.db.read_connection() as conn:
            dest = conn.execute(
                "SELECT * FROM publishing_campaign_destinations WHERE publishing_job_id = ? LIMIT 1;",
                (job_id,),
            ).fetchone()
        prepared = self.ig.prepare_container_sync(job_id)
        if prepared["status"] == "processing_container":
            prepared = self.ig.poll_container_once(job_id)
        if prepared["status"] == "ready_to_publish":
            if dest is not None and bool(dest["auto_publish_authorized"]) and bool(dest["public_publish_confirmed"]) and bool(dest["authorization_basis_confirmed"]):
                res = self.ig.confirm_and_publish_reel(
                    job_id,
                    public_publish_confirmed=True,
                    authorization_basis_confirmed=True,
                )
                if res["status"] == "published":
                    self.notifications.notify(
                        category="reel_published",
                        severity="success",
                        title="Scheduled Instagram Reel published",
                        message=f"Published Reel {res.get('external_video_id') or ''}.",
                        client_id=job.get("client_id"),
                        project_id=job.get("project_id"),
                        entity_type="job",
                        entity_id=job_id,
                    )
            else:
                self.repo.update_job(job_id, status="awaiting_approval")
                self.notifications.notify(
                    category="scheduled_item_due",
                    severity="warning",
                    title="Scheduled Instagram Reel awaiting public confirmation",
                    message="Container is ready; review preview and confirm public publication.",
                    client_id=job.get("client_id"),
                    project_id=job.get("project_id"),
                    entity_type="job",
                    entity_id=job_id,
                )

    def get_calendar_entries(
        self,
        *,
        start_utc: str | None = None,
        end_utc: str | None = None,
        timezone_name: str = "UTC",
        client_id: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Individual destination-level calendar items + conflict warnings (within 30 min on same account)."""
        clauses: list[str] = []
        params: list[Any] = []
        if client_id:
            clauses.append("j.client_id = ?")
            params.append(client_id)
        if provider:
            clauses.append("j.provider = ?")
            params.append(provider)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT j.id AS job_id, j.provider, j.status, j.scheduled_publish_at, j.published_at,
                       j.created_at, j.metadata_json, j.external_video_url,
                       ch.id AS account_id, ch.local_alias AS account_name, ch.handle,
                       cl.display_name AS client_name, p.name AS project_name,
                       d.campaign_id, d.scheduling_mode
                FROM publishing_jobs j
                JOIN publishing_channels ch ON ch.id = j.channel_id
                LEFT JOIN clients cl ON cl.id = j.client_id
                LEFT JOIN projects p ON p.id = j.project_id
                LEFT JOIN publishing_campaign_destinations d ON d.publishing_job_id = j.id
                {where}
                ORDER BY COALESCE(j.scheduled_publish_at, j.published_at, j.created_at) ASC
                LIMIT 500;
                """,
                params,
            ).fetchall()

        entries: list[dict[str, Any]] = []
        for r in rows:
            anchor_utc = str(r["scheduled_publish_at"] or r["published_at"] or r["created_at"])
            if start_utc and anchor_utc < start_utc:
                continue
            if end_utc and anchor_utc > end_utc:
                continue
            meta = json.loads(r["metadata_json"] or "{}")
            title = str(meta.get("title") or meta.get("caption") or f"{r['provider'].title()} Post")[:80]
            entries.append(
                {
                    "job_id": str(r["job_id"]),
                    "campaign_id": r["campaign_id"],
                    "title": title,
                    "provider": str(r["provider"]),
                    "account_id": str(r["account_id"]),
                    "account_name": str(r["account_name"]),
                    "client_name": str(r["client_name"] or ""),
                    "project_name": str(r["project_name"] or ""),
                    "status": str(r["status"]),
                    "scheduling_mode": str(r["scheduling_mode"] or ("native_provider" if r["provider"] == "youtube" and r["scheduled_publish_at"] else "local_utc_scheduler" if r["scheduled_publish_at"] else "immediate")),
                    "timestamp_utc": anchor_utc,
                    "timestamp_local": format_in_timezone(anchor_utc, timezone_name),
                    "timezone": timezone_name,
                    "external_video_url": r["external_video_url"],
                }
            )

        # Detect same-account scheduling conflicts within 30 minutes.
        conflicts: list[dict[str, Any]] = []
        by_acct: dict[str, list[dict[str, Any]]] = {}
        for e in entries:
            if e["status"] in {"scheduled", "pending"}:
                by_acct.setdefault(e["account_id"], []).append(e)
        for acct_id, items in by_acct.items():
            items.sort(key=lambda x: x["timestamp_utc"])
            for i in range(1, len(items)):
                prev_dt = datetime.fromisoformat(items[i - 1]["timestamp_utc"].replace("Z", "+00:00"))
                cur_dt = datetime.fromisoformat(items[i]["timestamp_utc"].replace("Z", "+00:00"))
                if (cur_dt - prev_dt) <= timedelta(minutes=30):
                    conflicts.append(
                        {
                            "account_id": acct_id,
                            "account_name": items[i]["account_name"],
                            "job_ids": [items[i - 1]["job_id"], items[i]["job_id"]],
                            "message": f"Two posts scheduled within {int((cur_dt - prev_dt).total_seconds() // 60)} min on {items[i]['account_name']}.",
                        }
                    )
        return {"timezone": timezone_name, "items": entries, "conflicts": conflicts}

    def get_operations_overview(self, *, client_id: str | None = None) -> dict[str, Any]:
        where = "WHERE client_id = ?" if client_id else ""
        params = (client_id,) if client_id else ()
        with self.db.read_connection() as conn:
            rows = conn.execute(f"SELECT status, COUNT(*) AS cnt FROM publishing_jobs {where} GROUP BY status;", params).fetchall()
            counts = {str(r["status"]): int(r["cnt"]) for r in rows}
            camp_cnt = int(conn.execute(f"SELECT COUNT(*) FROM publishing_campaigns {where};", params).fetchone()[0])
            partial_cnt = int(conn.execute(f"SELECT COUNT(*) FROM publishing_campaigns {'WHERE status = ? AND client_id = ?' if client_id else 'WHERE status = ?'};", ("partially_published", client_id) if client_id else ("partially_published",)).fetchone()[0])
        return {
            "total_jobs": sum(counts.values()),
            "total_campaigns": camp_cnt,
            "partially_published_campaigns": partial_cnt,
            "pending": counts.get("pending", 0) + counts.get("validating_media", 0),
            "scheduled": counts.get("scheduled", 0),
            "uploading": counts.get("uploading", 0) + counts.get("publishing", 0),
            "processing": counts.get("processing_container", 0) + counts.get("creating_container", 0) + counts.get("preparing_media_delivery", 0),
            "ready_to_publish": counts.get("ready_to_publish", 0) + counts.get("awaiting_approval", 0),
            "published": counts.get("published", 0) + counts.get("uploaded", 0),
            "failed": counts.get("failed", 0) + counts.get("expired", 0),
            "needs_attention": counts.get("needs_attention", 0),
            "by_status": counts,
        }
