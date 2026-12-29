"""Phase 14 tests: DPAPI vault, OAuth PKCE/state, multi-channel, validation, metadata, resumable uploads, scheduling & routes."""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from app import __version__
from app.api.main import create_app
from app.config import load_config
from app.publishing.metadata import render_metadata_template
from app.publishing.schemas import (
    DiscoveredChannel,
    PrivacyStatus,
    PublishingProvider,
    PublishingProviderError,
    ResumableUploadStart,
    TokenBundle,
    UploadChunkOutcome,
    YouTubeMetadata,
)
from app.publishing.service import PublishingService
from app.publishing.vault import DpapiTokenVault, MemoryTestTokenVault, OAuthStateStore
from app.publishing.youtube_provider import YouTubePublishingProvider
from app.services.media_ingest import MediaIngestService
from app.storage.database import Database


class _FakeYouTubeProvider(PublishingProvider):
    """In-memory fake provider simulating Google OAuth 2.0 + YouTube Data API v3 cleanly."""

    provider_id = "youtube"

    def __init__(self) -> None:
        self.revoked_tokens: list[str] = []
        self.upload_calls: list[dict[str, Any]] = []
        self.probe_outcome: UploadChunkOutcome | None = None
        self.upload_outcome: UploadChunkOutcome | None = None
        self.refresh_error: PublishingProviderError | None = None
        self.updated_videos: list[dict[str, Any]] = []
        self.channels: list[DiscoveredChannel] = [
            DiscoveredChannel(
                external_channel_id="UC_CHANNEL_ONE",
                official_title="Main Creator Channel",
                handle="@maincreator",
                subscriber_count=12500,
                video_count=84,
                view_count=980000,
                permissions={"privacy_status": "public", "long_uploads_status": "allowed"},
            ),
            DiscoveredChannel(
                external_channel_id="UC_CHANNEL_TWO",
                official_title="Hindi Clips Brand Account",
                handle="@hindiclips",
                subscriber_count=4200,
                video_count=29,
                view_count=210000,
                permissions={"privacy_status": "public", "long_uploads_status": "eligible"},
            ),
        ]

    def build_authorization_url(self, *, client_id: str, redirect_uri: str, state: str, code_challenge: str, scopes: tuple[str, ...]) -> str:
        return f"https://accounts.google.com/o/oauth2/v2/auth?client_id={client_id}&state={state}&code_challenge={code_challenge}&code_challenge_method=S256"

    def exchange_code_for_tokens(self, *, client_id: str, client_secret: str, code: str, redirect_uri: str, code_verifier: str) -> TokenBundle:
        exp = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        return TokenBundle(
            access_token="fake-access-token-secret-123",
            refresh_token="fake-refresh-token-secret-456",
            expires_at_iso=exp,
            scopes=("https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly"),
        )

    def refresh_tokens(self, *, client_id: str, client_secret: str, refresh_token: str, existing_scopes: tuple[str, ...]) -> TokenBundle:
        if self.refresh_error is not None:
            raise self.refresh_error
        exp = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        return TokenBundle(
            access_token="fake-refreshed-access-token-789",
            refresh_token="fake-rotated-refresh-token-999",
            expires_at_iso=exp,
            scopes=existing_scopes,
        )

    def revoke_token(self, token: str) -> bool:
        self.revoked_tokens.append(token)
        return True

    def list_channels(self, access_token: str) -> list[DiscoveredChannel]:
        return list(self.channels)

    def list_playlists(self, access_token: str) -> list[dict[str, str]]:
        return [{"id": "PL_TEST_1", "title": "Best Clips"}]

    def initiate_resumable_upload(
        self, *, access_token: str, metadata: YouTubeMetadata, privacy_status: PrivacyStatus,
        scheduled_publish_at: str | None, total_bytes: int, mime_type: str,
    ) -> ResumableUploadStart:
        return ResumableUploadStart(upload_uri="https://www.googleapis.com/upload/youtube/v3/videos?upload_id=FAKE_SECRET_URI")

    def upload_file_resumable(
        self, *, access_token: str, upload_uri: str, file_path: Path, start_offset: int,
        total_bytes: int, chunk_size_bytes: int, mime_type: str,
        on_progress: Callable[[int, int, float | None, float | None], None] | None = None,
        should_stop: Callable[[], str | None] | None = None,
    ) -> UploadChunkOutcome:
        self.upload_calls.append({"start_offset": start_offset, "total_bytes": total_bytes, "chunk_size": chunk_size_bytes})
        if self.upload_outcome is not None:
            return self.upload_outcome
        if on_progress is not None:
            on_progress(total_bytes, total_bytes, 1_000_000.0, 0.0)
        return UploadChunkOutcome(
            completed=True, next_byte_offset=total_bytes, http_status=200,
            external_video_id="yt_vid_abc123", external_video_url="https://www.youtube.com/watch?v=yt_vid_abc123",
        )

    def probe_upload_status(self, *, access_token: str, upload_uri: str, total_bytes: int) -> UploadChunkOutcome:
        if self.probe_outcome is not None:
            return self.probe_outcome
        return UploadChunkOutcome(completed=False, next_byte_offset=0, http_status=308)

    def update_video(
        self, *, access_token: str, video_id: str, metadata: YouTubeMetadata | None = None,
        privacy_status: PrivacyStatus | None = None, scheduled_publish_at: str | None = None,
    ) -> dict[str, Any]:
        entry = {"video_id": video_id, "privacy": privacy_status.value if privacy_status else None}
        self.updated_videos.append(entry)
        return entry

    def get_video_status(self, *, access_token: str, video_id: str) -> dict[str, Any]:
        return {"id": video_id, "status": {"privacyStatus": "private"}}


def _make_tiny_mp4(ffmpeg_exe: str, out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg_exe, "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=navy:s=360x640:r=30:d=1.2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(out_path),
        ],
        check=True,
        shell=False,
    )
    return out_path


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("YOUTUBE_OAUTH_CLIENT_ID", "test-client-id.apps.googleusercontent.com")
    monkeypatch.setenv("YOUTUBE_OAUTH_CLIENT_SECRET", "test-client-secret-never-leak")
    base_cfg = load_config()
    cfg = base_cfg.model_copy(
        update={
            "paths": base_cfg.paths.model_copy(
                update={
                    "data_dir": str(tmp_path / "data"),
                    "database_path": str(tmp_path / "data" / "database" / "autoclipper.sqlite3"),
                    "media_originals_dir": str(tmp_path / "data" / "media" / "originals"),
                    "cache_dir": str(tmp_path / "data" / "cache"),
                    "temp_dir": str(tmp_path / "data" / "temp"),
                    "logs_dir": str(tmp_path / "data" / "logs"),
                    "exports_dir": str(tmp_path / "data" / "exports"),
                }
            )
        }
    )
    app = create_app(cfg, base_dir=tmp_path, allow_testserver=True, setup_logging=False)
    fake_provider = _FakeYouTubeProvider()
    svc = PublishingService(config=cfg, db=app.state.db, base_dir=tmp_path, provider=fake_provider, vault=MemoryTestTokenVault())
    app.state.publishing_service = svc
    return app, cfg, svc, fake_provider


def _import_media_asset(app, cfg, tmp_path: Path) -> str:
    mp4 = _make_tiny_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "src_clip.mp4")
    svc: MediaIngestService = app.state.ingest_service
    res = svc.import_local_file(str(mp4))
    return res.asset.id


def _create_client_and_project(db: Database, name: str) -> tuple[str, str]:
    cid = str(uuid.uuid4())
    pid = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO clients (id, display_name, created_at, updated_at) VALUES (?, ?, ?, ?);",
            (cid, name, now, now),
        )
        conn.execute(
            "INSERT INTO projects (id, client_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?);",
            (pid, cid, f"{name} Project", now, now),
        )
    return cid, pid


def _create_work_item(db: Database, *, client_id: str, project_id: str, media_asset_id: str, status: str) -> str:
    wid = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO clip_work_items (
                id, project_id, client_id, media_asset_id, title,
                status, requested_start_sec, requested_end_sec,
                resolved_start_sec, resolved_end_sec, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0.0, 1.0, 0.0, 1.0, ?, ?);
            """,
            (wid, project_id, client_id, media_asset_id, "Test Clip", status, now, now),
        )
    return wid


def test_windows_dpapi_vault_roundtrip() -> None:
    if os.name != "nt":
        pytest.skip("DPAPI is Windows-only")
    vault = DpapiTokenVault()
    secret = "ya29.super-secret-oauth-token-हिंदी-🔐"
    cipher = vault.encrypt(secret)
    assert secret not in cipher
    assert cipher != secret
    assert vault.decrypt(cipher) == secret
    with pytest.raises(PublishingProviderError):
        vault.decrypt("not-valid-base64!!!")


def test_oauth_state_store_pkce_single_use_and_expiry() -> None:
    store = OAuthStateStore(ttl_sec=60.0)
    pending = store.create(
        redirect_uri="http://127.0.0.1:8770/api/publishing/oauth/callback",
        client_id=None,
        connection_label="Test",
        scopes=("https://www.googleapis.com/auth/youtube.upload",),
    )
    assert len(pending.state) >= 32
    assert len(pending.code_challenge) >= 32
    assert pending.code_challenge != pending.code_verifier
    consumed = store.consume(pending.state)
    assert consumed is not None and consumed.state == pending.state
    # Single-use replay rejected!
    assert store.consume(pending.state) is None
    assert store.consume("forged-state") is None


def test_metadata_validation_unicode_hindi_emoji_and_templates() -> None:
    meta = YouTubeMetadata(
        title="बड़ा क्लिप! Amazing Moment 🔥",
        description="Hinglish caption + हिंदी विवरण।",
        tags=["Gaming", "हिंदी", "CutVera"],
        category_id="20",
        default_language="hi",
        append_hashtags=True,
    )
    eff = meta.effective_description()
    assert "#Gaming" in eff
    assert "#हिंदी" in eff
    with pytest.raises(ValueError, match="angle brackets"):
        YouTubeMetadata(title="Bad <title>")
    with pytest.raises(ValueError):
        YouTubeMetadata(title="x" * 101)
    with pytest.raises(ValueError, match="500"):
        YouTubeMetadata(title="Ok", tags=["a" * 95, "b" * 95, "c" * 95, "d" * 95, "e" * 95, "f" * 95])

    rendered = render_metadata_template(
        {"title_template": "{{title}} — {{project}}", "description_template": "Client: {{client}}", "tags": ["clips"], "category_id": "22", "default_language": "en"},
        fallback_title="Clutch Play",
        project_name="S1",
        client_name="Acme",
    )
    assert rendered["title"] == "Clutch Play — S1"
    assert rendered["description"] == "Client: Acme"


def test_oauth_multi_channel_token_isolation_rename_default_and_disconnect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _cfg, svc, fake = _setup_env(tmp_path, monkeypatch)
    with TestClient(app) as client:
        assert app.version == __version__
        start = client.post("/api/publishing/oauth/start", json={"connection_label": "Studio Acct"})
        assert start.status_code == 200
        auth_url = start.json()["authorization_url"]
        assert "code_challenge_method=S256" in auth_url
        state = auth_url.split("state=")[1].split("&")[0]

        cb = client.get(f"/api/publishing/oauth/callback?code=authcode123&state={state}")
        assert cb.status_code == 200
        assert "YouTube Channel Connected" in cb.text
        assert "<script" not in cb.text.lower()
        assert "fake-access-token-secret-123" not in cb.text

        # Reusing state fails safely.
        cb_replay = client.get(f"/api/publishing/oauth/callback?code=authcode123&state={state}")
        assert cb_replay.status_code == 400
        assert "Invalid, reused, or expired" in cb_replay.text

        # Public connection response MUST NOT leak token ciphertext or raw secrets!
        conns_resp = client.get("/api/publishing/connections")
        assert conns_resp.status_code == 200
        raw_text = conns_resp.text
        assert "token_ciphertext_b64" not in raw_text
        assert "fake-access-token-secret-123" not in raw_text
        assert "fake-refresh-token-secret-456" not in raw_text
        conn_id = conns_resp.json()["items"][0]["id"]

        # Two channels discovered from one Google account!
        ch_resp = client.get("/api/publishing/channels")
        assert ch_resp.status_code == 200
        channels = ch_resp.json()["items"]
        assert len(channels) == 2
        ch2_id = next(c["id"] for c in channels if c["external_channel_id"] == "UC_CHANNEL_TWO")

        # Rename alias & switch default
        ren = client.patch(f"/api/publishing/channels/{ch2_id}", json={"local_alias": "Hindi Shorts Desk"})
        assert ren.status_code == 200 and ren.json()["local_alias"] == "Hindi Shorts Desk"
        dflt = client.post(f"/api/publishing/channels/{ch2_id}/default")
        assert dflt.status_code == 200 and dflt.json()["is_default"] is True

        # Disconnect revokes token & disables channels
        disc = client.post(f"/api/publishing/connections/{conn_id}/disconnect")
        assert disc.status_code == 200 and disc.json()["remote_revoked"] is True
        assert fake.revoked_tokens == ["fake-refresh-token-secret-456"]
        assert all(c["status"] == "disconnected" for c in client.get("/api/publishing/channels").json()["items"])


def test_validation_blocks_unapproved_cross_client_and_public_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, svc, _fake = _setup_env(tmp_path, monkeypatch)
    media_id = _import_media_asset(app, cfg, tmp_path)
    c1, p1 = _create_client_and_project(app.state.db, "Client Alpha")
    c2, p2 = _create_client_and_project(app.state.db, "Client Beta")
    wi_unapproved = _create_work_item(app.state.db, client_id=c1, project_id=p1, media_asset_id=media_id, status="editing")
    wi_approved = _create_work_item(app.state.db, client_id=c1, project_id=p1, media_asset_id=media_id, status="approved")

    with TestClient(app) as client:
        start = client.post("/api/publishing/oauth/start", json={"client_id": c1})
        state = start.json()["authorization_url"].split("state=")[1].split("&")[0]
        assert client.get(f"/api/publishing/oauth/callback?code=c&state={state}").status_code == 200
        ch_id = client.get("/api/publishing/channels").json()["items"][0]["id"]

        # Unapproved work item BLOCKED
        v1 = client.post("/api/publishing/validate", json={"channel_id": ch_id, "media_asset_id": media_id, "work_item_id": wi_unapproved, "client_id": c1, "project_id": p1})
        assert v1.status_code == 200 and v1.json()["ready"] is False

        # Cross-client upload BLOCKED until explicit toggle enabled
        v2 = client.post("/api/publishing/validate", json={"channel_id": ch_id, "media_asset_id": media_id, "allow_long_form": True, "client_id": c2, "project_id": p2})
        assert v2.status_code == 200 and v2.json()["ready"] is False
        assert client.post(f"/api/publishing/channels/{ch_id}/cross-client", json={"allow_cross_client": True}).status_code == 200
        v3 = client.post("/api/publishing/validate", json={"channel_id": ch_id, "media_asset_id": media_id, "allow_long_form": True, "client_id": c2, "project_id": p2})
        assert v3.status_code == 200 and v3.json()["ready"] is True

        # Public publish without explicit confirmation rejected (422)
        bad_pub = client.post("/api/publishing/jobs", json={
            "channel_id": ch_id, "media_asset_id": media_id, "work_item_id": wi_approved,
            "client_id": c1, "project_id": p1, "privacy_status": "public", "public_publish_confirmed": False,
            "metadata": {"title": "No confirm"},
        })
        assert bad_pub.status_code == 422

        # Approved + Private succeeds & duplicate idempotency returns same job
        ok_req = {
            "channel_id": ch_id, "media_asset_id": media_id, "work_item_id": wi_approved,
            "client_id": c1, "project_id": p1, "privacy_status": "private",
            "metadata": {"title": "Approved Private Clip"},
        }
        r1 = client.post("/api/publishing/jobs", json=ok_req)
        r2 = client.post("/api/publishing/jobs", json=ok_req)
        assert r1.status_code == 201 and r1.json()["created"] is True
        assert r2.status_code == 201 and r2.json()["created"] is False
        assert r1.json()["job"]["id"] == r2.json()["job"]["id"]


def test_resumable_upload_reconciliation_restart_recovery_and_scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, svc, fake = _setup_env(tmp_path, monkeypatch)
    media_id = _import_media_asset(app, cfg, tmp_path)
    c1, p1 = _create_client_and_project(app.state.db, "Client Gamma")
    wi = _create_work_item(app.state.db, client_id=c1, project_id=p1, media_asset_id=media_id, status="approved")

    with TestClient(app) as client:
        state = client.post("/api/publishing/oauth/start", json={"client_id": c1}).json()["authorization_url"].split("state=")[1].split("&")[0]
        assert client.get(f"/api/publishing/oauth/callback?code=c&state={state}").status_code == 200
        ch_id = client.get("/api/publishing/channels").json()["items"][0]["id"]

        # Create job & simulate crash mid-upload with an encrypted upload session already accepted by YouTube
        created = client.post("/api/publishing/jobs", json={
            "channel_id": ch_id, "media_asset_id": media_id, "work_item_id": wi,
            "client_id": c1, "project_id": p1, "privacy_status": "private",
            "metadata": {"title": "Recoverable Upload"},
        }).json()["job"]
        job_id = created["id"]
        svc.repo.update_job(job_id, status="uploading")
        svc.repo.upsert_upload_session(
            publishing_job_id=job_id, cipher_scheme=svc.vault.scheme,
            upload_uri_ciphertext_b64=svc.vault.encrypt("https://www.googleapis.com/upload/youtube/v3/videos?upload_id=REC"),
            chunk_size_bytes=262_144, next_byte_offset=262_144, total_bytes=created["total_bytes"],
            file_sha256=created["source_file_sha256"] or ("0" * 64), status="active",
        )
        recovered = svc.recover_on_startup()
        assert job_id in recovered
        assert svc.repo.get_job(job_id)["status"] == "needs_attention"

        # Probe returns ALREADY COMPLETED -> finalize without re-uploading any bytes!
        fake.probe_outcome = UploadChunkOutcome(
            completed=True, next_byte_offset=created["total_bytes"], http_status=200,
            external_video_id="yt_reconciled_99", external_video_url="https://www.youtube.com/watch?v=yt_reconciled_99",
        )
        done = svc.execute_upload_sync(job_id)
        assert done["status"] == "uploaded"
        assert done["external_video_id"] == "yt_reconciled_99"
        assert fake.upload_calls == []  # Zero duplicate upload bytes!

        # Publish-now requires confirmation for public
        bad_pn = client.post(f"/api/publishing/jobs/{job_id}/publish-now", json={"privacy_status": "public", "public_publish_confirmed": False})
        assert bad_pn.status_code == 400
        ok_pn = client.post(f"/api/publishing/jobs/{job_id}/publish-now", json={"privacy_status": "public", "public_publish_confirmed": True})
        assert ok_pn.status_code == 200 and ok_pn.json()["status"] == "published"

        # Due scheduled job triggers cleanly & approval withdrawal cancels upload!
        wi2 = _create_work_item(app.state.db, client_id=c1, project_id=p1, media_asset_id=media_id, status="approved")
        past_iso = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        j2 = client.post("/api/publishing/jobs", json={
            "channel_id": ch_id, "media_asset_id": media_id, "work_item_id": wi2,
            "client_id": c1, "project_id": p1, "privacy_status": "private",
            "scheduled_publish_at": past_iso, "idempotency_key": "sched-withdraw-test",
            "metadata": {"title": "Withdrawn Clip"},
        }).json()["job"]
        with app.state.db.write_transaction() as conn:
            conn.execute("UPDATE clip_work_items SET status = 'rejected' WHERE id = ?;", (wi2,))
        res_j2 = svc.execute_upload_sync(j2["id"])
        assert res_j2["status"] == "cancelled"
        assert res_j2["error_code"] == "approval_withdrawn"


def test_youtube_provider_resumable_chunks_via_mock_transport(tmp_path: Path) -> None:
    calls: list[dict[str, str]] = []
    # 600 KiB file -> 3 bounded chunks of 256 KiB (256 KiB, 256 KiB, 88 KiB)
    payload_file = tmp_path / "chunked.mp4"
    payload_file.write_bytes(b"X" * (600 * 1024))

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"method": request.method, "url": str(request.url), "range": request.headers.get("Content-Range", "")})
        if request.headers.get("Content-Range", "").startswith("bytes 524288-"):
            return httpx.Response(200, json={"id": "yt_chunked_ok"})
        end = request.headers["Content-Range"].split("-")[1].split("/")[0]
        return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})

    provider = YouTubePublishingProvider(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    outcome = provider.upload_file_resumable(
        access_token="tok",
        upload_uri="https://www.googleapis.com/upload/youtube/v3/videos?upload_id=mock",
        file_path=payload_file,
        start_offset=0,
        total_bytes=payload_file.stat().st_size,
        chunk_size_bytes=262_144,
    )
    assert outcome.completed is True
    assert outcome.external_video_id == "yt_chunked_ok"
    assert len(calls) == 3
    assert calls[0]["range"] == f"bytes 0-262143/{600 * 1024}"
    assert calls[2]["range"] == f"bytes 524288-{600 * 1024 - 1}/{600 * 1024}"


def test_project_policy_hook_queues_private_only_after_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, svc, _fake = _setup_env(tmp_path, monkeypatch)
    media_id = _import_media_asset(app, cfg, tmp_path)
    c1, p1 = _create_client_and_project(app.state.db, "Client Delta")
    wi = _create_work_item(app.state.db, client_id=c1, project_id=p1, media_asset_id=media_id, status="approved")

    with TestClient(app) as client:
        state = client.post("/api/publishing/oauth/start", json={"client_id": c1}).json()["authorization_url"].split("state=")[1].split("&")[0]
        assert client.get(f"/api/publishing/oauth/callback?code=c&state={state}").status_code == 200
        ch_id = client.get("/api/publishing/channels").json()["items"][0]["id"]

        pol = client.put("/api/publishing/policies", json={
            "project_id": p1, "client_id": c1, "enabled": True, "auto_queue_approved": True,
            "default_channel_id": ch_id, "default_privacy": "public", "require_public_confirmation": True,
        })
        assert pol.status_code == 200

        job = svc.apply_project_policy_for_approved_asset(project_id=p1, media_asset_id=media_id, work_item_id=wi)
        assert job is not None
        # Policy NEVER auto-publishes publicly!
        assert job["privacy_status"] == "private"
        assert job["public_publish_confirmed"] is False
        assert job["status"] == "pending"


def test_api_routes_unique_and_version_consistent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _cfg, _svc, _fake = _setup_env(tmp_path, monkeypatch)
    route_keys: list[tuple[str, str]] = []
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/"):
            continue
        for method in getattr(route, "methods", set()):
            if method in {"HEAD", "OPTIONS"}:
                continue
            route_keys.append((method, path))
    assert len(route_keys) == len(set(route_keys)), f"Duplicate routes: {route_keys}"
    assert __version__ == "0.15.0"
