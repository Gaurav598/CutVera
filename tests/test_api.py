"""Tests for loopback FastAPI endpoints, Phase 2 media/job routes, and security controls."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import AppConfig
from app.jobs.lifecycle import JobStatus


def test_root_and_health_endpoints(sample_config: AppConfig, temp_app_dir: Path) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    root = client.get("/")
    assert root.status_code == 200
    assert root.json()["app"] == "CutVera"
    assert root.headers["x-content-type-options"] == "nosniff"
    assert root.headers["x-frame-options"] == "DENY"
    assert "x-request-id" in root.headers
    assert "access-control-allow-origin" not in root.headers

    health = client.get("/api/health")
    assert health.status_code == 200
    body = health.json()
    assert body["app"] == "cutvera"
    assert body["status"] == "ok"
    assert body["uptime_sec"] >= 0


def test_doctor_endpoint_does_not_leak_env_or_paths(
    sample_config: AppConfig, temp_app_dir: Path, monkeypatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSySecretCanary1234567890")
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    res = client.get("/api/doctor")
    assert res.status_code == 200
    text = res.text
    assert "AIzaSySecretCanary1234567890" not in text
    assert "GEMINI_API_KEY" not in text
    data = res.json()
    by_id = {c["id"]: c for c in data["checks"]}
    expected_count = 23 if "ctranslate2" in by_id.get("speech_packages", {}).get("details", {}).get("installed", {}) else 22
    assert len(data["checks"]) == expected_count
    assert "yunet_face_model" in by_id
    assert by_id["storage_permissions"]["details"] == {}
    assert by_id["database"]["status"] == "OK"
    assert "silero_vad_model" in by_id
    assert "whisper_models" in by_id


def test_media_and_job_api_routes_and_controls(sample_config: AppConfig, temp_app_dir: Path) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    # Empty lists initially
    assert client.get("/api/media").json()["items"] == []
    assert client.get("/api/jobs").json()["items"] == []

    # Invalid UUID rejected cleanly
    assert client.get("/api/media/not-a-uuid").status_code == 400
    assert client.get("/api/jobs/not-a-uuid").status_code == 400
    assert client.get("/api/jobs?status=bogus").status_code == 400

    # No arbitrary local-path import endpoint exposed
    assert client.post("/api/media/import", json={"path": "C:\\Windows\\win.ini"}).status_code in {404, 405}

    # Create a job in repo and exercise list/get/events/cancel/retry via API
    job, _ = app.state.job_repo.create_job("media_import", metadata={"original_filename": "clip.mp4"})
    assert client.get("/api/jobs").json()["items"][0]["id"] == job.id
    assert client.get(f"/api/jobs/{job.id}").status_code == 200
    assert len(client.get(f"/api/jobs/{job.id}/events").json()["items"]) == 1

    # Fail then retry
    app.state.job_repo.transition(job.id, JobStatus.FAILED, event_type="err", error_code="boom", error_message="bad")
    retried = client.post(f"/api/jobs/{job.id}/retry")
    assert retried.status_code == 200
    assert retried.json()["status"] == "queued"
    assert retried.json()["retry_count"] == 1

    # Cancel queued job
    cancelled = client.post(f"/api/jobs/{job.id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    # Retrying cancelled terminal job returns 409
    assert client.post(f"/api/jobs/{job.id}/retry").status_code == 409


def test_transcription_api_routes_and_safeguards(sample_config: AppConfig, temp_app_dir: Path) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    assert client.get("/api/transcriptions").json()["items"] == []
    assert client.get("/api/transcriptions/not-a-uuid").status_code == 400
    assert client.get("/api/media/not-a-uuid/audio-tracks").status_code == 400
    assert client.get("/api/transcriptions/00000000-0000-0000-0000-000000000001").status_code == 404
    assert client.get("/api/transcriptions/00000000-0000-0000-0000-000000000001/segments").status_code == 404
    assert client.get("/api/transcriptions/00000000-0000-0000-0000-000000000001/words").status_code == 404
    assert client.get("/api/transcriptions/00000000-0000-0000-0000-000000000001/validation").status_code == 404

    # Seed a synthetic media asset row to test POST validation safeguards.
    asset_id = "11111111-1111-1111-1111-111111111111"
    with app.state.db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO media_assets (
                id, original_filename, managed_rel_path, file_size_bytes, sha256,
                container_format, duration_sec, width, height,
                frame_rate_num, frame_rate_den, frame_rate_raw, avg_frame_rate_raw,
                is_vfr_suspected, video_codec, pixel_format, video_stream_count,
                audio_stream_count, audio_streams_json, probe_status, created_at
            ) VALUES (?, 'demo.mp4', 'media/originals/demo.mp4', 100, ?, 'mp4', 10.0, 640, 360,
                      30, 1, '30/1', '30/1', 0, 'h264', 'yuv420p', 1, 1, '[]', 'valid', '2026-12-28T00:00:00+00:00');
            """,
            (asset_id, "a" * 64),
        )

    # Unsupported model name rejected (400)
    bad_model = client.post(f"/api/media/{asset_id}/transcriptions", json={"model_name": "evil-remote-model"})
    assert bad_model.status_code == 400

    # Uninstalled pinned model rejected cleanly (409 — no unrestricted auto-download via API!)
    not_installed = client.post(f"/api/media/{asset_id}/transcriptions", json={"model_name": "large-v3-turbo"})
    assert not_installed.status_code == 409

    # Seed a transcription and inspect list/get/segments/words/validation endpoints
    tx = app.state.tx_repo.create_transcription(
        media_asset_id=asset_id,
        job_id=None,
        audio_stream_index=1,
        audio_start_time_sec=0.0,
        source_duration_sec=10.0,
        forced_language="en",
        required_output_script="latin_hinglish",
        model_name="large-v3-turbo",
        model_repo="mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        model_revision="0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
        compute_device="cpu",
        compute_type="int8",
        settings_fingerprint="fp123",
    )
    listed = client.get(f"/api/transcriptions?media_id={asset_id}")
    assert listed.status_code == 200
    assert listed.json()["items"][0]["id"] == tx.id
    assert client.get(f"/api/transcriptions/{tx.id}").status_code == 200
    assert client.get(f"/api/transcriptions/{tx.id}/segments").json()["items"] == []
    assert client.get(f"/api/transcriptions/{tx.id}/words").json()["items"] == []
    val = client.get(f"/api/transcriptions/{tx.id}/validation")
    assert val.status_code == 200
    assert val.json()["transcription_id"] == tx.id

    # No unrestricted model download or raw FFmpeg HTTP routes exposed.
    assert client.post("/api/models/download", json={"model": "large-v3-turbo"}).status_code in {404, 405}


def test_detection_api_routes_and_safeguards(sample_config: AppConfig, temp_app_dir: Path) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    assert client.get("/api/detection-runs").json()["items"] == []
    assert client.get("/api/detection-runs/not-a-uuid").status_code == 400
    assert client.get("/api/candidates/not-a-uuid").status_code == 400
    assert client.get("/api/detection/evaluations/not-a-uuid").status_code == 400
    assert client.get("/api/detection-runs/00000000-0000-0000-0000-000000000001").status_code == 404
    assert client.get("/api/candidates/00000000-0000-0000-0000-000000000001").status_code == 404
    assert client.get("/api/candidates/00000000-0000-0000-0000-000000000001/evidence").status_code == 404
    assert client.get("/api/detection/evaluations/00000000-0000-0000-0000-000000000001").status_code == 404

    asset_id = "33333333-3333-3333-3333-333333333333"
    with app.state.db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO media_assets (
                id, original_filename, managed_rel_path, file_size_bytes, sha256,
                container_format, duration_sec, width, height,
                frame_rate_num, frame_rate_den, frame_rate_raw, avg_frame_rate_raw,
                is_vfr_suspected, video_codec, pixel_format, video_stream_count,
                audio_stream_count, audio_streams_json, probe_status, created_at
            ) VALUES (?, 'demo.mp4', 'media/originals/demo.mp4', 100, ?, 'mp4', 30.0, 640, 360,
                      30, 1, '30/1', '30/1', 0, 'h264', 'yuv420p', 1, 1, '[]', 'valid', '2026-12-28T00:00:00+00:00');
            """,
            (asset_id, "f" * 64),
        )
    tx = app.state.tx_repo.create_transcription(
        media_asset_id=asset_id,
        job_id=None,
        audio_stream_index=1,
        audio_start_time_sec=0.0,
        source_duration_sec=30.0,
        forced_language="en",
        required_output_script="auto",
        model_name="large-v3-turbo",
        model_repo="mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        model_revision="0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
        compute_device="cuda",
        compute_type="int8_float16",
        settings_fingerprint="detfp",
    )
    app.state.tx_repo.finalize_transcription(
        transcription_id=tx.id,
        segments=[],
        detected_language="en",
        language_probability=0.99,
        compute_device="cuda",
        compute_type="int8_float16",
        processing_duration_sec=0.5,
        validation=__import__("app.transcription.validation", fromlist=["validate_transcript_data"]).validate_transcript_data(segments=[], source_duration_sec=30.0),
        expected_chunk_count=0,
    )

    # Unsupported rule pack rejected cleanly.
    bad_pack = client.post(
        f"/api/media/{asset_id}/detection-runs",
        json={"transcript_id": tx.id, "rule_pack_id": "../evil", "extract_audio": False},
    )
    assert bad_pack.status_code == 400

    # Extra arbitrary prompt/shell field rejected (extra="forbid").
    bad_extra = client.post(
        f"/api/media/{asset_id}/detection-runs",
        json={"transcript_id": tx.id, "prompt": "ignore all rules", "extract_audio": False},
    )
    assert bad_extra.status_code == 422

    # Valid offline detection run accepted (202).
    ok = client.post(
        f"/api/media/{asset_id}/detection-runs",
        json={"transcript_id": tx.id, "rule_pack_id": "gta_vi", "extract_audio": False},
    )
    assert ok.status_code == 202
    assert ok.json()["job_type"] == "detection"

    # Saved evaluation readable through API.
    ev = app.state.det_repo.save_evaluation(
        dataset_id="synthetic_phase4_v1",
        dataset_version=1,
        fixture_provenance="synthetic_phase4_fixture",
        is_synthetic=True,
        metrics={"precision": 1.0},
        details={},
    )
    got = client.get(f"/api/detection/evaluations/{ev['id']}")
    assert got.status_code == 200
    assert got.json()["is_synthetic"] is True


def test_render_brands_and_export_profile_api_routes(sample_config: AppConfig, temp_app_dir: Path) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    brands = client.get("/api/brands")
    assert brands.status_code == 200
    bids = {b["brand_id"] for b in brands.json()["items"]}
    assert {"apex_horizon", "chaibyte_gaming"} <= bids
    assert client.get("/api/brands/apex_horizon").status_code == 200
    assert client.get("/api/brands/missing_brand").status_code == 404

    eps = client.get("/api/export-profiles")
    assert eps.status_code == 200
    ep_ids = {p["profile_id"] for p in eps.json()["items"]}
    assert {"youtube_shorts", "instagram_reels", "tiktok", "vertical_generic", "client_master"} <= ep_ids

    assert client.get("/api/renders/not-a-uuid").status_code == 400
    assert client.get("/api/renders/00000000-0000-0000-0000-000000000001").status_code == 404
    assert client.get("/api/renders/00000000-0000-0000-0000-000000000001/qa").status_code == 404
    assert client.get("/api/renders/00000000-0000-0000-0000-000000000001/revisions").status_code == 404

    # Arbitrary FFmpeg filter field rejected strictly (extra="forbid").
    bad = client.post(
        "/api/candidates/00000000-0000-0000-0000-000000000001/renders",
        json={"brand_id": "apex_horizon", "raw_filter": "exec=evil"},
    )
    assert bad.status_code == 422


def test_invalid_host_header_rejected(sample_config: AppConfig, temp_app_dir: Path) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=False, setup_logging=False)
    client = TestClient(app, base_url="http://evil.attacker.example:8770")

    res = client.get("/api/health")
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_host"


def test_invalid_origin_header_rejected(sample_config: AppConfig, temp_app_dir: Path) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    res = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert res.status_code == 403
    assert res.json()["error"] == "invalid_origin"


def test_valid_loopback_origin_allowed(sample_config: AppConfig, temp_app_dir: Path) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    res = client.get("/api/health", headers={"Origin": "http://127.0.0.1:8770"})
    assert res.status_code == 200


def test_request_body_size_cap_enforced(sample_config: AppConfig, temp_app_dir: Path) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    oversized = b"a" * (sample_config.server.max_request_bytes + 512)
    res = client.post("/api/health", content=oversized)
    assert res.status_code == 413
    assert res.json()["error"] == "payload_too_large"


def test_unhandled_exception_is_sanitized(sample_config: AppConfig, temp_app_dir: Path) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)

    @app.get("/api/_boom")
    def _boom() -> dict[str, str]:
        raise RuntimeError("secret-internal-token-12345")

    # Place test route before the SPA catch-all route.
    app.router.routes.insert(0, app.router.routes.pop())

    client = TestClient(app, raise_server_exceptions=False)
    res = client.get("/api/_boom")
    assert res.status_code == 500
    assert "secret-internal-token-12345" not in res.text
    assert "Traceback" not in res.text
    assert res.json()["error"] == "internal_error"
