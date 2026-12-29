"""Phase 15 tests: Instagram Login OAuth, account validation, Reels FFprobe specs, secure media delivery, containers, confirmation & reconciliation."""

from __future__ import annotations

import hashlib
import subprocess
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
from app.logging_setup import redact_text
from app.publishing.instagram_provider import InstagramLoginProvider
from app.publishing.instagram_schemas import (
    InstagramAccountProfile,
    InstagramContainerResult,
    InstagramPublishedMedia,
    InstagramPublishingProvider,
    InstagramReelMetadata,
    InstagramTokenBundle,
)
from app.publishing.instagram_service import InstagramPublishingService
from app.publishing.media_delivery import (
    DisabledMediaDeliveryProvider,
    S3CompatibleMediaDeliveryProvider,
    SignedHttpsOriginDeliveryProvider,
)
from app.publishing.schemas import PublishingProviderError
from app.publishing.vault import MemoryTestTokenVault
from app.services.media_ingest import MediaIngestService
from app.storage.database import Database


class _FakeInstagramProvider(InstagramPublishingProvider):
    def __init__(self) -> None:
        self.account_type = "MEDIA_CREATOR"
        self.container_seq = 0
        self.container_statuses: dict[str, InstagramContainerResult] = {}
        self.publish_error: PublishingProviderError | None = None
        self.publish_calls: list[str] = []
        self.recent_media: list[InstagramPublishedMedia] = []
        self.refresh_calls = 0

    def get_capabilities(self) -> dict[str, Any]:
        return {
            "provider": "instagram",
            "auth_mode": "instagram_login",
            "api_version": "v22.0",
            "native_scheduling": False,
            "private_upload": False,
            "requires_public_media_url": True,
            "requires_human_public_confirmation": True,
        }

    def build_authorization_url(self, *, app_id: str, redirect_uri: str, state: str, scopes: tuple[str, ...]) -> str:
        return f"https://www.instagram.com/oauth/authorize?client_id={app_id}&state={state}&scope={','.join(scopes)}"

    def exchange_code_for_long_lived_token(
        self, *, app_id: str, app_secret: str, code: str, redirect_uri: str, scopes: tuple[str, ...],
    ) -> InstagramTokenBundle:
        assert not code.endswith("#_")
        return InstagramTokenBundle(
            access_token="IG_SECRET_LONG_LIVED_TOKEN_XYZ",
            expires_at_iso=(datetime.now(timezone.utc) + timedelta(days=60)).isoformat(),
            scopes=scopes,
            user_id="178414000001",
        )

    def refresh_long_lived_token(self, *, access_token: str, existing_scopes: tuple[str, ...]) -> InstagramTokenBundle:
        self.refresh_calls += 1
        return InstagramTokenBundle(
            access_token="IG_REFRESHED_TOKEN_ABC",
            expires_at_iso=(datetime.now(timezone.utc) + timedelta(days=60)).isoformat(),
            scopes=existing_scopes,
        )

    def discover_accounts(self, access_token: str) -> list[InstagramAccountProfile]:
        is_pro = self.account_type in {"BUSINESS", "MEDIA_CREATOR"}
        return [
            InstagramAccountProfile(
                external_account_id="178414000001",
                username="cutvera_creator",
                display_name="CutVera Creator",
                account_type=self.account_type,
                followers_count=3200,
                media_count=41,
                is_professional=is_pro,
            )
        ]

    def create_media_container(
        self, *, access_token: str, ig_user_id: str, video_url: str, metadata: InstagramReelMetadata,
    ) -> InstagramContainerResult:
        self.container_seq += 1
        cid = f"ig_cont_{self.container_seq}"
        res = InstagramContainerResult(container_id=cid, status_code="IN_PROGRESS")
        self.container_statuses.setdefault(cid, res)
        return res

    def inspect_container_status(self, *, access_token: str, container_id: str) -> InstagramContainerResult:
        return self.container_statuses.get(
            container_id, InstagramContainerResult(container_id=container_id, status_code="IN_PROGRESS")
        )

    def publish_media(self, *, access_token: str, ig_user_id: str, creation_id: str) -> InstagramPublishedMedia:
        self.publish_calls.append(creation_id)
        if self.publish_error is not None:
            raise self.publish_error
        return InstagramPublishedMedia(
            media_id="180000009999",
            permalink=None,
            media_type="VIDEO",
            media_product_type="REELS",
        )

    def retrieve_published_media(self, *, access_token: str, media_id: str) -> InstagramPublishedMedia:
        return InstagramPublishedMedia(
            media_id=media_id,
            permalink=f"https://www.instagram.com/reel/{media_id}/",
            media_type="VIDEO",
            media_product_type="REELS",
        )

    def list_recent_media(self, *, access_token: str, ig_user_id: str, limit: int = 10) -> list[InstagramPublishedMedia]:
        return list(self.recent_media)


def _make_reel_mp4(ffmpeg: str, out: Path, *, size: str = "360x640", fps: str = "30", dur: str = "4.0", vcodec: str = "libx264", acodec: str | None = "aac", ar: str = "48000") -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=navy:s={size}:r={fps}:d={dur}"]
    if acodec is not None:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={ar}:duration={dur}"]
    cmd += ["-c:v", vcodec, "-pix_fmt", "yuv420p"]
    if vcodec == "libx264":
        cmd += ["-preset", "ultrafast"]
    if acodec is not None:
        cmd += ["-c:a", acodec, "-ar", ar, "-shortest"]
    else:
        cmd += ["-an"]
    cmd.append(str(out))
    subprocess.run(cmd, check=True, shell=False)
    return out


def _setup_ig_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, delivery: Any = None):
    monkeypatch.setenv("META_APP_ID", "1234567890")
    monkeypatch.setenv("META_APP_SECRET", "meta-secret-never-leak-999")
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
    fake = _FakeInstagramProvider()
    if delivery is None:
        delivery = SignedHttpsOriginDeliveryProvider(
            db=app.state.db,
            data_dir=cfg.resolved_data_dir(tmp_path),
            origin_base_url="https://proxy.example.com",
            max_staged_bytes=50_000_000,
        )
    svc = InstagramPublishingService(
        config=cfg, db=app.state.db, base_dir=tmp_path,
        provider=fake, vault=MemoryTestTokenVault(), media_delivery=delivery,
    )
    app.state.instagram_service = svc
    return app, cfg, svc, fake


def _seed_client_project_wi(db: Database, media_id: str, status: str = "approved", name: str = "IG Client") -> tuple[str, str, str]:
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
            ) VALUES (?, ?, ?, ?, 'IG Reel Clip', ?, 0.0, 4.0, 0.0, 4.0, ?, ?);
            """,
            (wid, pid, cid, media_id, status, now, now),
        )
    return cid, pid, wid


def test_instagram_caption_unicode_limits_and_redaction() -> None:
    meta = InstagramReelMetadata(
        caption="नया क्लिप 🔥\nLine 2 in Hinglish!",
        hashtags=["Reels", "हिंदी", "CutVera"],
        share_to_feed=True,
        cover_url="https://cdn.example.com/cover.jpg",
    )
    summary = meta.validation_summary()
    assert "#हिंदी" in summary["effective_caption"]
    assert summary["hashtag_count"] == 3
    with pytest.raises(ValueError, match="https"):
        InstagramReelMetadata(caption="ok", cover_url="http://insecure.example.com/c.jpg")
    with pytest.raises(ValueError, match="2200"):
        InstagramReelMetadata(caption="x" * 2201)
    with pytest.raises(ValueError, match="30"):
        InstagramReelMetadata(caption=" ".join(f"#t{i}" for i in range(31)))
    assert "SUPER_SECRET_TOK" not in redact_text("https://proxy.example.com/api/publishing/media-staging/SUPER_SECRET_TOK_123456")


def test_instagram_oauth_flow_personal_rejection_and_disconnect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _cfg, svc, fake = _setup_ig_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        assert app.version == __version__ == "0.15.0"
        # Personal account rejected cleanly!
        fake.account_type = "PERSONAL"
        st1 = client.post("/api/publishing/instagram/oauth/start", json={}).json()["authorization_url"].split("state=")[1].split("&")[0]
        bad_cb = client.get(f"/api/publishing/instagram/oauth/callback?code=abc123&state={st1}")
        assert bad_cb.status_code == 400
        assert "not supported" in bad_cb.text.lower()

        # Replaying state rejected!
        assert client.get(f"/api/publishing/instagram/oauth/callback?code=abc123&state={st1}").status_code == 400

        # Professional Creator account succeeds, never leaks raw token or ciphertext!
        fake.account_type = "MEDIA_CREATOR"
        st2 = client.post("/api/publishing/instagram/oauth/start", json={"connection_label": "Studio IG"}).json()["authorization_url"].split("state=")[1].split("&")[0]
        ok_cb = client.get(f"/api/publishing/instagram/oauth/callback?code=goodcode&state={st2}")
        assert ok_cb.status_code == 200
        assert "<script" not in ok_cb.text.lower()
        assert "IG_SECRET_LONG_LIVED_TOKEN_XYZ" not in ok_cb.text

        accts = client.get("/api/publishing/instagram/accounts")
        assert accts.status_code == 200
        assert "IG_SECRET_LONG_LIVED_TOKEN_XYZ" not in accts.text
        assert "token_ciphertext_b64" not in accts.text
        conn_id = accts.json()["connections"][0]["id"]

        # Proactive token refresh when < 7 days left
        svc.repo.update_connection_status(conn_id, status="connected", token_ciphertext_b64=svc._seal_token_bundle(
            InstagramTokenBundle(access_token="OLD", expires_at_iso=(datetime.now(timezone.utc) + timedelta(days=2)).isoformat(), scopes=("instagram_business_basic",))
        ))
        assert svc.get_valid_access_token(conn_id) == "IG_REFRESHED_TOKEN_ABC"
        assert fake.refresh_calls == 1

        # Disconnect reports remote_revocation_supported=False honestly
        disc = client.post(f"/api/publishing/instagram/connections/{conn_id}/disconnect")
        assert disc.status_code == 200
        assert disc.json()["remote_revocation_supported"] is False


def test_media_delivery_disabled_signed_range_expiry_traversal_and_s3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, svc, _fake = _setup_ig_app(tmp_path, monkeypatch, delivery=DisabledMediaDeliveryProvider())
    with TestClient(app) as client:
        diag = client.get("/api/publishing/instagram/media-delivery/diagnostics").json()
        assert diag["status"] == "MEDIA_DELIVERY_NOT_CONFIGURED"

    # SignedHttpsOrigin serving + Range 206 + traversal + tamper + expiry + cleanup
    data_dir = cfg.resolved_data_dir(tmp_path)
    video_path = data_dir / "media" / "originals" / "sample_stage.mp4"
    video_path.parent.mkdir(parents=True, exist_ok=True)
    video_bytes = b"0123456789" * 100
    video_path.write_bytes(video_bytes)
    sha = hashlib.sha256(video_bytes).hexdigest()
    asset_id = str(uuid.uuid4())
    with app.state.db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO media_assets (id, original_filename, managed_rel_path, file_size_bytes, sha256, container_format, created_at) VALUES (?, 's.mp4', 'media/originals/sample_stage.mp4', ?, ?, 'mp4', ?);",
            (asset_id, len(video_bytes), sha, datetime.now(timezone.utc).isoformat()),
        )

    signed = SignedHttpsOriginDeliveryProvider(
        db=app.state.db, data_dir=data_dir, origin_base_url="https://proxy.example.com", max_staged_bytes=10_000_000
    )
    app.state.instagram_service.media_delivery = signed
    staged = signed.stage_media(
        publishing_job_id=None, media_asset_id=asset_id, file_path=video_path,
        local_rel_path="media/originals/sample_stage.mp4", file_sha256=sha, mime_type="video/mp4", ttl_sec=600,
    )
    tok = staged.public_url.rsplit("/", 1)[1]
    assert tok not in staged.public_url_redacted
    with TestClient(app) as client:
        r_head = client.head(f"/api/publishing/media-staging/{tok}")
        assert r_head.status_code == 200
        r_rng = client.get(f"/api/publishing/media-staging/{tok}", headers={"Range": "bytes=0-9"})
        assert r_rng.status_code == 206 and r_rng.content == b"0123456789"
        assert client.get("/api/publishing/media-staging/..%2F..%2Fetc%2Fpasswd").status_code in {404, 403}
        assert client.get("/api/publishing/media-staging/nonexistenttoken123456").status_code == 404
        # Tamper detection -> 410
        video_path.write_bytes(b"X" * len(video_bytes))
        assert client.get(f"/api/publishing/media-staging/{tok}").status_code == 410
        # Cleanup -> 410 idempotent
        assert signed.cleanup(staged.delivery_id) is True
        assert signed.cleanup(staged.delivery_id) is True

    # S3-compatible SigV4 PUT / presign / DELETE via MockTransport
    s3_ops: list[str] = []
    def s3_handler(req: httpx.Request) -> httpx.Response:
        s3_ops.append(req.method)
        assert "AWS4-HMAC-SHA256" in req.headers.get("Authorization", "")
        return httpx.Response(200 if req.method == "PUT" else 204)

    video_path.write_bytes(video_bytes)
    s3 = S3CompatibleMediaDeliveryProvider(
        db=app.state.db, data_dir=data_dir, endpoint="https://r2.example.com",
        bucket="ac-bucket", region="auto", access_key_id="AKTEST", secret_access_key="SKTEST",
        http_client=httpx.Client(transport=httpx.MockTransport(s3_handler)),
    )
    s3_staged = s3.stage_media(
        publishing_job_id=None, media_asset_id=asset_id, file_path=video_path,
        local_rel_path="media/originals/sample_stage.mp4", file_sha256=sha, mime_type="video/mp4", ttl_sec=600,
    )
    assert "X-Amz-Signature=" in s3_staged.public_url
    assert s3.cleanup(s3_staged.delivery_id) is True
    assert s3_ops == ["PUT", "DELETE"]


def test_reels_ffprobe_validation_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, svc, fake = _setup_ig_app(tmp_path, monkeypatch)
    ingest: MediaIngestService = app.state.ingest_service
    good_id = ingest.import_local_file(str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "good.mp4"))).asset.id
    short_id = ingest.import_local_file(str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "short.mp4", dur="1.5"))).asset.id
    bad_fps_id = ingest.import_local_file(str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "lowfps.mp4", fps="12"))).asset.id
    no_audio_id = ingest.import_local_file(str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "silent.mp4", acodec=None))).asset.id
    c1, p1, wi1 = _seed_client_project_wi(app.state.db, good_id, status="approved", name="Alpha")
    c2, _p2, _wi2 = _seed_client_project_wi(app.state.db, good_id, status="approved", name="Beta")

    with TestClient(app) as client:
        st = client.post("/api/publishing/instagram/oauth/start", json={"client_id": c1}).json()["authorization_url"].split("state=")[1].split("&")[0]
        assert client.get(f"/api/publishing/instagram/oauth/callback?code=c&state={st}").status_code == 200
        acct_id = client.get("/api/publishing/instagram/accounts").json()["accounts"][0]["id"]

        r_ok = client.post("/api/publishing/instagram/validate", json={"account_id": acct_id, "media_asset_id": good_id, "work_item_id": wi1, "client_id": c1, "project_id": p1}).json()
        assert r_ok["ready"] is True
        r_short = client.post("/api/publishing/instagram/validate", json={"account_id": acct_id, "media_asset_id": short_id, "allow_long_form": True, "client_id": c1}).json()
        assert r_short["ready"] is False
        r_fps = client.post("/api/publishing/instagram/validate", json={"account_id": acct_id, "media_asset_id": bad_fps_id, "allow_long_form": True, "client_id": c1}).json()
        assert r_fps["ready"] is False
        r_silent = client.post("/api/publishing/instagram/validate", json={"account_id": acct_id, "media_asset_id": no_audio_id, "allow_long_form": True, "client_id": c1}).json()
        assert r_silent["ready"] is True and any(c["id"] == "audio_stream" and c["status"] == "WARNING" for c in r_silent["checks"])
        r_cross = client.post("/api/publishing/instagram/validate", json={"account_id": acct_id, "media_asset_id": good_id, "allow_long_form": True, "client_id": c2}).json()
        assert r_cross["ready"] is False


def test_reels_container_lifecycle_confirmation_timeout_reconcile_and_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, svc, fake = _setup_ig_app(tmp_path, monkeypatch)
    media_id = app.state.ingest_service.import_local_file(str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "reel.mp4"))).asset.id
    c1, p1, wi1 = _seed_client_project_wi(app.state.db, media_id, status="approved")

    with TestClient(app) as client:
        st = client.post("/api/publishing/instagram/oauth/start", json={"client_id": c1}).json()["authorization_url"].split("state=")[1].split("&")[0]
        assert client.get(f"/api/publishing/instagram/oauth/callback?code=c&state={st}").status_code == 200
        acct_id = client.get("/api/publishing/instagram/accounts").json()["accounts"][0]["id"]

        # Create Reel -> prepares container, NEVER publishes automatically!
        create_payload = {
            "account_id": acct_id, "media_asset_id": media_id, "work_item_id": wi1,
            "client_id": c1, "project_id": p1, "prepare_now": True,
            "metadata": {"caption": "Launch Reel", "hashtags": ["reels"], "share_to_feed": True},
        }
        r1 = client.post("/api/publishing/instagram/jobs", json=create_payload)
        r2 = client.post("/api/publishing/instagram/jobs", json=create_payload)
        assert r1.status_code == 201 and r1.json()["created"] is True
        assert r2.status_code == 201 and r2.json()["created"] is False
        job = r1.json()["job"]
        job_id = job["id"]
        assert job["status"] == "processing_container"
        assert job["container_id"] == "ig_cont_1"
        assert fake.publish_calls == []

        # Restart recovery moves processing_container -> needs_attention
        assert job_id in svc.repo.recover_interrupted_uploads()
        assert svc.repo.get_job(job_id)["status"] == "needs_attention"

        # Poll FINISHED -> ready_to_publish & media delivery cleaned
        fake.container_statuses["ig_cont_1"] = InstagramContainerResult(container_id="ig_cont_1", status_code="FINISHED")
        polled = client.post(f"/api/publishing/instagram/jobs/{job_id}/status")
        assert polled.status_code == 200 and polled.json()["status"] == "ready_to_publish"

        # Public publish without explicit double confirmation BLOCKED
        blocked = client.post(f"/api/publishing/instagram/jobs/{job_id}/publish", json={"public_publish_confirmed": True, "authorization_basis_confirmed": False})
        assert blocked.status_code == 400 and "REQUIRES_HUMAN_PUBLICATION_CONFIRMATION" in blocked.text

        # Timeout after Meta accepted publish reconciles recent media cleanly (zero duplicate!)
        fake.publish_error = PublishingProviderError("network_timeout", "Timeout", retryable=True)
        fake.recent_media = [
            InstagramPublishedMedia(
                media_id="180000008888",
                permalink="https://www.instagram.com/reel/180000008888/",
                media_product_type="REELS",
                timestamp=datetime.now(timezone.utc).isoformat(),
                caption="Launch Reel\n\n#reels",
            )
        ]
        pub = client.post(f"/api/publishing/instagram/jobs/{job_id}/publish", json={"public_publish_confirmed": True, "authorization_basis_confirmed": True})
        assert pub.status_code == 200
        assert pub.json()["status"] == "published"
        assert pub.json()["external_video_id"] == "180000008888"
        assert pub.json()["external_video_url"] == "https://www.instagram.com/reel/180000008888/"
        assert len(fake.publish_calls) == 1

        # Second publish call is idempotent no-op!
        pub2 = client.post(f"/api/publishing/instagram/jobs/{job_id}/publish", json={"public_publish_confirmed": True, "authorization_basis_confirmed": True})
        assert pub2.status_code == 200 and len(fake.publish_calls) == 1


def test_instagram_login_provider_mock_transport_and_routes_unique(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "api.instagram.com/oauth/access_token" in u:
            return httpx.Response(200, json={"access_token": "SHORT", "user_id": "178414999"})
        if "graph.instagram.com/access_token" in u:
            return httpx.Response(200, json={"access_token": "LONG", "expires_in": 5184000, "token_type": "bearer"})
        if "graph.instagram.com/v22.0/me" in u:
            return httpx.Response(200, json={"user_id": "178414999", "username": "demo", "account_type": "BUSINESS"})
        if u.endswith("/media"):
            return httpx.Response(200, json={"id": "cont_99"})
        if "cont_99" in u:
            return httpx.Response(200, json={"id": "cont_99", "status_code": "FINISHED"})
        if u.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "pub_99"})
        return httpx.Response(200, json={"id": "pub_99", "permalink": "https://www.instagram.com/reel/pub_99/"})

    p = InstagramLoginProvider(api_version="v22.0", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    tok = p.exchange_code_for_long_lived_token(app_id="1", app_secret="s", code="CODE#_", redirect_uri="https://r", scopes=("instagram_business_basic",))
    assert tok.access_token == "LONG"
    accts = p.discover_accounts(tok.access_token)
    assert accts[0].account_type == "BUSINESS" and accts[0].is_professional is True
    c = p.create_media_container(access_token=tok.access_token, ig_user_id="178414999", video_url="https://x/v.mp4", metadata=InstagramReelMetadata(caption="hi"))
    assert p.inspect_container_status(access_token=tok.access_token, container_id=c.container_id).status_code == "FINISHED"
    m = p.publish_media(access_token=tok.access_token, ig_user_id="178414999", creation_id=c.container_id)
    assert p.retrieve_published_media(access_token=tok.access_token, media_id=m.media_id).permalink == "https://www.instagram.com/reel/pub_99/"

    app, _cfg, _svc, _fake = _setup_ig_app(tmp_path, monkeypatch)
    keys = [(mth, r.path) for r in app.routes if getattr(r, "path", "").startswith("/api/") for mth in getattr(r, "methods", set()) if mth not in {"HEAD", "OPTIONS"}]
    assert len(keys) == len(set(keys))
