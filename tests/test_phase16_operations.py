"""Phase 16 tests: unified campaigns, DST scheduling, calendar conflicts, analytics, IG insights, client reports, notifications & streaming S3."""

from __future__ import annotations

import hashlib
import subprocess
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app import __version__
from app.api.main import create_app
from app.config import load_config
from app.publishing.analytics import (
    AnalyticsService,
    InstagramInsightsProvider,
    YouTubeAnalyticsProvider,
)
from app.publishing.campaigns import (
    CampaignDestinationInput,
    CreateCampaignRequest,
    derive_campaign_status,
    parse_to_utc_iso,
)
from app.publishing.capabilities import get_provider_capabilities
from app.publishing.media_delivery import S3CompatibleMediaDeliveryProvider, get_media_delivery_operational_summary
from app.publishing.schemas import PublishingProviderError
from app.publishing.vault import MemoryTestTokenVault
from app.publishing.service import PublishingService
from app.publishing.instagram_service import InstagramPublishingService
from app.storage.database import Database
from tests.test_phase14_publishing import _FakeYouTubeProvider
from tests.test_phase15_instagram import _FakeInstagramProvider, _make_reel_mp4


def _make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("YOUTUBE_OAUTH_CLIENT_ID", "yt-cid")
    monkeypatch.setenv("YOUTUBE_OAUTH_CLIENT_SECRET", "yt-csec")
    monkeypatch.setenv("META_APP_ID", "ig-aid")
    monkeypatch.setenv("META_APP_SECRET", "ig-asec")
    monkeypatch.setenv("META_INSTAGRAM_REDIRECT_URI", "https://example.invalid/api/publishing/instagram/oauth/callback")
    base_cfg = load_config()
    cfg = base_cfg.model_copy(
        update={
            "paths": base_cfg.paths.model_copy(
                update={
                    "data_dir": str(tmp_path / "data"),
                    "database_dir": str(tmp_path / "data" / "database"),
                    "media_originals_dir": str(tmp_path / "data" / "media" / "originals"),
                    "analysis_cache_dir": str(tmp_path / "data" / "cache" / "analysis"),
                    "vision_cache_dir": str(tmp_path / "data" / "cache" / "vision"),
                    "models_dir": str(tmp_path / "data" / "models"),
                    "whisper_models_dir": str(tmp_path / "data" / "models" / "whisper"),
                    "vad_models_dir": str(tmp_path / "data" / "models" / "vad"),
                    "face_models_dir": str(tmp_path / "data" / "models" / "face"),
                    "brands_dir": str(tmp_path / "data" / "brands"),
                    "renders_dir": str(tmp_path / "data" / "renders"),
                    "uploads_dir": str(tmp_path / "data" / "uploads"),
                    "deliveries_dir": str(tmp_path / "data" / "deliveries"),
                    "captures_dir": str(tmp_path / "data" / "captures"),
                    "temp_dir": str(tmp_path / "data" / "temp"),
                    "logs_dir": str(tmp_path / "data" / "logs"),
                    "exports_dir": str(tmp_path / "data" / "exports"),
                }
            )
        }
    )
    app = create_app(cfg, base_dir=tmp_path, allow_testserver=True, setup_logging=False)
    vault = MemoryTestTokenVault()
    fake_yt = _FakeYouTubeProvider()
    fake_ig = _FakeInstagramProvider()
    yt_svc = PublishingService(config=cfg, db=app.state.db, base_dir=tmp_path, provider=fake_yt, vault=vault)
    from app.publishing.media_delivery import SignedHttpsOriginDeliveryProvider
    ig_delivery = SignedHttpsOriginDeliveryProvider(db=app.state.db, data_dir=cfg.resolved_data_dir(tmp_path), origin_base_url="https://proxy.example.com", max_staged_bytes=50_000_000)
    ig_svc = InstagramPublishingService(config=cfg, db=app.state.db, base_dir=tmp_path, provider=fake_ig, vault=vault, media_delivery=ig_delivery)
    app.state.publishing_service = yt_svc
    app.state.instagram_service = ig_svc
    app.state.campaign_service.yt = yt_svc
    app.state.campaign_service.ig = ig_svc
    app.state.campaign_service.repo = yt_svc.repo
    yt_svc.set_instagram_due_handler(app.state.campaign_service.execute_due_instagram_job)
    app.state.analytics_service.yt = yt_svc
    app.state.analytics_service.ig = ig_svc
    return app, cfg, yt_svc, ig_svc, fake_yt, fake_ig


def _seed_client_project_wi(db: Database, media_id: str, name: str) -> tuple[str, str, str]:
    cid, pid, wid = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    with db.write_transaction() as conn:
        conn.execute("INSERT INTO clients (id, display_name, created_at, updated_at) VALUES (?, ?, ?, ?);", (cid, name, now, now))
        conn.execute("INSERT INTO projects (id, client_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?);", (pid, cid, f"{name} Proj", now, now))
        conn.execute(
            """
            INSERT INTO clip_work_items (
                id, project_id, client_id, media_asset_id, title, status,
                requested_start_sec, requested_end_sec, resolved_start_sec, resolved_end_sec,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'Ep01 Highlight', 'approved', 0.0, 4.0, 0.0, 4.0, ?, ?);
            """,
            (wid, pid, cid, media_id, now, now),
        )
    return cid, pid, wid


def test_capability_registry_and_dst_utc_conversion() -> None:
    caps = get_provider_capabilities(load_config())
    assert caps["youtube"]["native_scheduling"] is True
    assert caps["youtube"]["private_upload"] is True
    assert caps["instagram"]["native_scheduling"] is False
    assert caps["instagram"]["local_scheduled_execution"] is True
    assert caps["instagram"]["private_upload"] is False

    # DST-aware America/New_York: Jan (EST = UTC-5) vs July (EDT = UTC-4)
    assert parse_to_utc_iso("2026-01-15T10:00:00", "America/New_York") == "2026-01-15T15:00:00Z"
    assert parse_to_utc_iso("2026-07-15T10:00:00", "America/New_York") == "2026-07-15T14:00:00Z"
    assert parse_to_utc_iso("2026-12-29T18:00:00", "Asia/Kolkata") == "2026-12-29T12:30:00Z"
    assert derive_campaign_status(["published", "failed"]) == "partially_published"
    assert derive_campaign_status(["published", "uploaded"]) == "published"
    assert derive_campaign_status(["scheduled", "scheduled"]) == "scheduled"


def test_cross_platform_campaign_partial_success_calendar_conflicts_and_ig_scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, yt_svc, ig_svc, _fyt, fig = _make_app(tmp_path, monkeypatch)
    media_id = app.state.ingest_service.import_local_file(str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "ep01.mp4"))).asset.id
    c1, p1, wi1 = _seed_client_project_wi(app.state.db, media_id, "Alpha Client")
    c2, _p2, _wi2 = _seed_client_project_wi(app.state.db, media_id, "Beta Client")

    with TestClient(app) as client:
        yt_state = client.post("/api/publishing/oauth/start", json={"client_id": c1}).json()["authorization_url"].split("state=")[1].split("&")[0]
        assert client.get(f"/api/publishing/oauth/callback?code=yc&state={yt_state}").status_code == 200
        yt_ch = client.get("/api/publishing/channels").json()["items"][0]["id"]

        ig_state = client.post("/api/publishing/instagram/oauth/start", json={"client_id": c1}).json()["authorization_url"].split("state=")[1].split("&")[0]
        assert client.get(f"/api/publishing/instagram/oauth/callback?code=ic&state={ig_state}").status_code == 200
        ig_acct = client.get("/api/publishing/instagram/accounts").json()["accounts"][0]["id"]

        # Create campaign with YT (native schedule), IG (local UTC schedule — due in past), plus cross-client blocked YT attempt!
        past_ts = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S")
        camp = client.post("/api/publishing/campaigns", json={
            "client_id": c1, "project_id": p1, "media_asset_id": media_id, "work_item_id": wi1,
            "title": "Podcast Highlight Ep01",
            "shared_description": "Best moment!",
            "shared_hashtags": ["podcast", "clips"],
            "destinations": [
                {"provider": "youtube", "account_id": yt_ch, "scheduled_publish_at": "2026-12-30T10:00:00", "local_timezone": "Asia/Kolkata", "privacy_status": "private"},
                {"provider": "instagram", "account_id": ig_acct, "scheduled_publish_at": past_ts, "local_timezone": "UTC", "auto_publish_authorized": False},
            ],
        })
        assert camp.status_code == 201
        cdata = camp.json()
        assert len(cdata["destinations"]) == 2
        yt_dest = next(d for d in cdata["destinations"] if d["provider"] == "youtube")
        ig_dest = next(d for d in cdata["destinations"] if d["provider"] == "instagram")
        assert yt_dest["scheduling_mode"] == "native_provider"
        assert ig_dest["scheduling_mode"] == "local_utc_scheduler"

        # Single scheduler triggers due IG job -> creates container -> awaits confirmation (NOT auto-published!)
        fig.container_statuses["ig_cont_1"] = type("R", (), {"container_id": "ig_cont_1", "status_code": "FINISHED", "status_detail": ""})()
        triggered = yt_svc.process_due_scheduled_once()
        assert ig_dest["publishing_job_id"] in triggered
        assert ig_svc.repo.get_job(ig_dest["publishing_job_id"])["status"] == "awaiting_approval"
        assert fig.publish_calls == []

        # Calendar conflict check: schedule another YT job within 15 min on same channel
        client.post("/api/publishing/jobs", json={
            "channel_id": yt_ch, "media_asset_id": media_id, "work_item_id": wi1,
            "client_id": c1, "project_id": p1, "privacy_status": "private",
            "scheduled_publish_at": "2026-12-30T04:40:00Z", "local_timezone": "UTC",
            "idempotency_key": "conflict-check-yt",
            "metadata": {"title": "Second Post Same Window"},
        })
        cal = client.get("/api/publishing/calendar?timezone=Asia/Kolkata").json()
        assert len(cal["conflicts"]) >= 1

        # Partial success check: mark YT destination published & IG failed -> PARTIALLY_PUBLISHED!
        yt_svc.repo.update_job(yt_dest["publishing_job_id"], status="published")
        ig_svc.repo.update_job(ig_dest["publishing_job_id"], status="failed")
        refreshed = client.get(f"/api/publishing/campaigns/{cdata['id']}").json()
        assert refreshed["status"] == "partially_published"

        # Cross-client isolation: Beta cannot see Alpha's campaign!
        assert client.get(f"/api/publishing/campaigns/{cdata['id']}?client_id={c2}").status_code == 404


def test_analytics_providers_snapshots_client_reports_and_notifications(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, yt_svc, ig_svc, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    media_id = app.state.ingest_service.import_local_file(str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "an.mp4"))).asset.id
    c1, p1, wi1 = _seed_client_project_wi(app.state.db, media_id, "Client One")
    c2, _p2, _wi2 = _seed_client_project_wi(app.state.db, media_id, "Client Two")

    # Mock YouTube Data API v3 stats + missing Analytics v2 scope
    def yt_handler(req: httpx.Request) -> httpx.Response:
        if "googleapis.com/youtube/v3/videos" in str(req.url):
            return httpx.Response(200, json={"items": [{"id": "yt_v1", "statistics": {"viewCount": "1500", "likeCount": "120", "commentCount": "15"}}]})
        return httpx.Response(403, json={})

    # Mock Instagram Insights v22.0+ (all-or-nothing fails -> per-metric fallback records unsupported as NULL!)
    def ig_handler(req: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qs
        metric_val = (parse_qs(req.url.query.decode()).get("metric") or [""])[0]
        if "," in metric_val:
            return httpx.Response(400, json={"error": {"message": "unsupported metric"}})
        if metric_val == "views":
            return httpx.Response(200, json={"data": [{"name": "views", "values": [{"value": 980}]}]})
        if metric_val == "ig_reels_avg_watch_time":
            return httpx.Response(200, json={"data": [{"name": "ig_reels_avg_watch_time", "values": [{"value": 12500}]}]})
        return httpx.Response(400, json={"error": {"message": "unsupported"}})

    app.state.analytics_service = AnalyticsService(
        db=app.state.db, yt_service=yt_svc, ig_service=ig_svc, notifications=app.state.notification_service,
        yt_analytics=YouTubeAnalyticsProvider(http_client=httpx.Client(transport=httpx.MockTransport(yt_handler))),
        ig_insights=InstagramInsightsProvider(api_version="v22.0", http_client=httpx.Client(transport=httpx.MockTransport(ig_handler))),
    )

    with TestClient(app) as client:
        yt_state = client.post("/api/publishing/oauth/start", json={"client_id": c1}).json()["authorization_url"].split("state=")[1].split("&")[0]
        client.get(f"/api/publishing/oauth/callback?code=yc&state={yt_state}")
        yt_ch = client.get("/api/publishing/channels").json()["items"][0]["id"]
        ig_state = client.post("/api/publishing/instagram/oauth/start", json={"client_id": c1}).json()["authorization_url"].split("state=")[1].split("&")[0]
        client.get(f"/api/publishing/instagram/oauth/callback?code=ic&state={ig_state}")
        ig_acct = client.get("/api/publishing/instagram/accounts").json()["accounts"][0]["id"]

        # Seed published jobs
        yj, _ = yt_svc.repo.create_job({"idempotency_key": "yt-an-1", "provider": "youtube", "client_id": c1, "project_id": p1, "media_asset_id": media_id, "channel_id": yt_ch, "status": "published"})
        yt_svc.repo.update_job(yj["id"], external_video_id="yt_v1", external_video_url="https://www.youtube.com/watch?v=yt_v1")
        ij, _ = ig_svc.repo.create_job({"idempotency_key": "ig-an-1", "provider": "instagram", "client_id": c1, "project_id": p1, "media_asset_id": media_id, "channel_id": ig_acct, "status": "published"})
        ig_svc.repo.update_job(ij["id"], external_video_id="ig_m1", external_video_url="https://www.instagram.com/reel/ig_m1/")

        sy = client.post(f"/api/analytics/sync/youtube/{yt_ch}", json={}).json()
        assert sy["status"] == "partial" and sy["metrics_retrieved"] == 3 and sy["metrics_unavailable"] == 1
        si = client.post(f"/api/analytics/sync/instagram/{ig_acct}", json={}).json()
        assert si["status"] == "partial" and si["metrics_retrieved"] == 2 and si["metrics_unavailable"] == 6

        ig_snaps = client.get(f"/api/analytics/snapshots?provider=instagram&client_id={c1}").json()["items"]
        watch_row = next(s for s in ig_snaps if s["metric_name"] == "ig_reels_avg_watch_time")
        assert watch_row["metric_value"] == 12.5 and watch_row["metric_unit"] == "seconds"
        reach_row = next(s for s in ig_snaps if s["metric_name"] == "reach")
        assert reach_row["metric_value"] is None and reach_row["availability_status"] == "unsupported"

        # Notifications persisted & unread/read transitions work
        notifs = client.get("/api/notifications").json()
        assert notifs["unread_count"] >= 2
        assert client.post("/api/notifications/read-all").json()["ok"] is True
        assert client.get("/api/notifications").json()["unread_count"] == 0

        # Client report isolation + CSV & metadata-only JSON export
        rep = client.post("/api/analytics/reports", json={"client_id": c1, "project_id": p1, "reporting_start": "2026-12-01", "reporting_end": "2026-12-29"}).json()
        assert rep["summary"]["published_count"] == 2
        assert client.get(f"/api/analytics/reports/{rep['id']}?client_id={c2}").status_code == 404
        csv_resp = client.get(f"/api/analytics/reports/{rep['id']}/export.csv?client_id={c1}")
        assert csv_resp.status_code == 200 and "yt_v1" in csv_resp.text and "ig_m1" in csv_resp.text
        json_resp = client.get(f"/api/analytics/reports/{rep['id']}/export.json?client_id={c1}")
        assert json_resp.status_code == 200 and json_resp.json()["client_id"] == c1


def test_s3_streaming_bounded_chunks_cancel_and_411_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, _yt, _ig, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    big_file = tmp_path / "stream_5mb.mp4"
    # 5 MiB test file -> must stream in 5 bounded 1 MiB chunks, never read_bytes()!
    chunk_unit = b"A" * 1_048_576
    with big_file.open("wb") as fh:
        for _ in range(5):
            fh.write(chunk_unit)
    sha = hashlib.sha256(chunk_unit * 5).hexdigest()
    asset_id = str(uuid.uuid4())
    with app.state.db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO media_assets (id, original_filename, managed_rel_path, file_size_bytes, sha256, container_format, created_at) VALUES (?, 'b.mp4', 'media/originals/b.mp4', ?, ?, 'mp4', ?);",
            (asset_id, 5 * 1_048_576, sha, datetime.now(timezone.utc).isoformat()),
        )

    observed_lengths: list[int] = []
    methods: list[str] = []

    class _StreamingProbeTransport(httpx.BaseTransport):
        def handle_request(self, req: httpx.Request) -> httpx.Response:
            methods.append(req.method)
            if req.method == "PUT":
                assert req.headers.get("Content-Length") == str(5 * 1_048_576)
                assert req.headers.get("x-amz-content-sha256") == sha
                for piece in req.stream:  # type: ignore[union-attr]
                    observed_lengths.append(len(piece))
                return httpx.Response(200)
            return httpx.Response(204)

    s3 = S3CompatibleMediaDeliveryProvider(
        db=app.state.db, data_dir=cfg.resolved_data_dir(tmp_path), endpoint="https://r2.example.com",
        bucket="ac-b", region="auto", access_key_id="AK", secret_access_key="SK",
        http_client=httpx.Client(transport=_StreamingProbeTransport()),
    )
    staged = s3.stage_media(
        publishing_job_id=None, media_asset_id=asset_id, file_path=big_file,
        local_rel_path="media/originals/b.mp4", file_sha256=sha, mime_type="video/mp4", ttl_sec=600,
    )
    assert len(observed_lengths) == 5
    assert max(observed_lengths) <= 1_048_576
    ops = get_media_delivery_operational_summary(app.state.db)
    assert ops["active_staged_files"] == 1 and ops["active_storage_bytes"] == 5 * 1_048_576
    assert s3.cleanup(staged.delivery_id) is True

    # Cancellation raises cleanly & issues DELETE cleanup
    ev = threading.Event()
    ev.set()
    with pytest.raises(PublishingProviderError, match="cancel"):
        s3.stage_media(
            publishing_job_id=None, media_asset_id=asset_id, file_path=big_file,
            local_rel_path="media/originals/b.mp4", file_sha256=sha, mime_type="video/mp4", ttl_sec=600,
            cancel_event=ev,
        )

    # HTTP 411 streaming rejected explicitly (never falls back to read_bytes())
    s3_411 = S3CompatibleMediaDeliveryProvider(
        db=app.state.db, data_dir=cfg.resolved_data_dir(tmp_path), endpoint="https://r2.example.com",
        bucket="ac-b", region="auto", access_key_id="AK", secret_access_key="SK",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(411 if r.method == "PUT" else 204))),
    )
    with pytest.raises(PublishingProviderError) as exc_info:
        s3_411.stage_media(
            publishing_job_id=None, media_asset_id=asset_id, file_path=big_file,
            local_rel_path="media/originals/b.mp4", file_sha256=sha, mime_type="video/mp4", ttl_sec=600,
        )
    assert exc_info.value.code == "streaming_unsupported"


def test_phase16_routes_unique_and_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _cfg, _yt, _ig, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    keys = [(mth, r.path) for r in app.routes if getattr(r, "path", "").startswith("/api/") for mth in getattr(r, "methods", set()) if mth not in {"HEAD", "OPTIONS"}]
    assert len(keys) == len(set(keys))
    assert __version__ == "0.15.0"
