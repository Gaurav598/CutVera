"""Phase 6 backend tests: clients, projects, chunked uploads, Range 206, review, editor, deliveries, reports, CSRF & CSP."""

from __future__ import annotations

import hashlib
import json
import subprocess
import uuid
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import AppConfig
from app.detection.evidence import EvidenceLayer, EvidenceRecord, EvidenceType, QualityState, SourceModality
from app.detection.candidates import CandidateMoment
from app.detection.scoring import DimensionScore, ScoreBreakdown
from app.rendering.qa import QACheck, QAStatus, RenderQAReport
from app.transcription.validation import SegmentTiming, WordTiming, validate_transcript_data


def _make_tiny_mp4(path: Path, ffmpeg_path: str, duration_sec: float = 2.0) -> Path:
    cmd = [
        ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=30:duration={duration_sec}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_sec}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(path),
    ]
    subprocess.run(cmd, check=True, timeout=30)
    return path


def _seed_synthetic_candidate(app, media_asset_id: str, duration_sec: float = 10.0) -> tuple[str, str, list[str]]:
    tx = app.state.tx_repo.create_transcription(
        media_asset_id=media_asset_id,
        job_id=None,
        audio_stream_index=1,
        audio_start_time_sec=0.0,
        source_duration_sec=duration_sec,
        forced_language="en",
        required_output_script="auto",
        model_name="large-v3-turbo",
        model_repo="mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        model_revision="0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
        compute_device="cpu",
        compute_type="int8",
        settings_fingerprint="wsfp",
    )
    segs = [
        SegmentTiming(
            chunk_index=0,
            segment_index=0,
            start_sec=1.0,
            end_sec=3.0,
            text="Whoa crazy save right there!",
            avg_logprob=-0.1,
            no_speech_prob=0.01,
            words=(
                WordTiming(word_index=0, text="Whoa", start_sec=1.0, end_sec=1.4, probability=0.95),
                WordTiming(word_index=1, text="crazy", start_sec=1.5, end_sec=1.9, probability=0.92),
                WordTiming(word_index=2, text="save", start_sec=2.0, end_sec=2.4, probability=0.96),
                WordTiming(word_index=3, text="right", start_sec=2.45, end_sec=2.7, probability=0.93),
                WordTiming(word_index=4, text="there!", start_sec=2.75, end_sec=3.0, probability=0.94),
            ),
        )
    ]
    val = validate_transcript_data(segments=segs, source_duration_sec=duration_sec)
    app.state.tx_repo.finalize_transcription(
        transcription_id=tx.id,
        segments=segs,
        detected_language="en",
        language_probability=0.98,
        compute_device="cpu",
        compute_type="int8",
        processing_duration_sec=0.2,
        validation=val,
        expected_chunk_count=0,
    )
    words = app.state.tx_repo.get_words(tx.id)
    word_ids = [str(w["id"]) for w in words]
    run = app.state.det_repo.create_run(
        media_asset_id=media_asset_id,
        transcript_id=tx.id,
        job_id=None,
        audio_stream_index=1,
        rule_pack_id="general",
        rule_pack_version="1.0.0",
        scoring_version="1.0.0",
        config_fingerprint="cfgfp",
        transcript_fingerprint="txfp",
        media_sha256="b" * 64,
        audio_track_kind="unknown",
        ai_provider="disabled",
        ai_model=None,
        ai_enabled=False,
        duration_sec=duration_sec,
    )
    ev = EvidenceRecord(
        id=str(uuid.uuid4()),
        media_asset_id=media_asset_id,
        detection_run_id=run.id,
        evidence_type=EvidenceType.TRANSCRIPT_EVENT_CUE,
        source_modality=SourceModality.TRANSCRIPT,
        layer=EvidenceLayer.RAW_OBSERVATION,
        source_record_ids=(word_ids[1],),
        start_sec=1.0,
        end_sec=3.0,
        raw_measurement={"matched_phrase": "crazy save"},
        normalized_value=0.8,
        detection_method="rule_pack_phrase_match",
        rule_id="gen_reaction",
        quality_state=QualityState.VERIFIED,
        score_contribution=0.8,
        metadata={},
    )
    bd = ScoreBreakdown(
        scoring_version="1.0.0",
        total_score=74.0,
        tier="strong",
        confidence=0.82,
        coverage=0.75,
        dimensions=(
            DimensionScore("event_significance", True, 0.8, 0.28, 0.28, 22.4, "Cue match"),
        ),
        penalties=(),
        corroboration_families=("transcript",),
        explanation="Synthetic test candidate.",
    )
    cand = CandidateMoment(
        id=str(uuid.uuid4()),
        media_asset_id=media_asset_id,
        detection_run_id=run.id,
        anchor_sec=1.8,
        requested_start_sec=0.5,
        requested_end_sec=4.0,
        start_sec=0.5,
        end_sec=4.0,
        snap_start_review_required=False,
        snap_end_review_required=False,
        category="reaction",
        title="Crazy save moment",
        description="Synthetic fixture candidate.",
        editorial_score=74.0,
        score_tier="strong",
        evidence_confidence=0.82,
        evidence_coverage=0.75,
        status="proposed",
        review_required=False,
        merge_info={},
        supporting_evidence_ids=(ev.id,),
        ai_advisory={},
        breakdown=bd,
        rule_pack_version="1.0.0",
        pipeline_version="0.6.0",
    )
    app.state.det_repo.persist_results(
        run_id=run.id, evidence=[ev], candidates=[cand], merged_count=0, processing_duration_sec=0.05, summary={}
    )
    return tx.id, cand.id, word_ids


def test_clients_projects_transitions_and_isolation(sample_config: AppConfig, temp_app_dir: Path) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    # Initially zero fake clients or projects exist in DB.
    assert client.get("/api/clients").json()["items"] == []
    assert client.get("/api/projects").json()["items"] == []
    ov = client.get("/api/overview").json()
    assert ov["counts"]["active_clients"] == 0
    assert ov["counts"]["active_projects"] == 0

    # Create client with contact info (never logged) & assigned brand.
    c_res = client.post(
        "/api/clients",
        json={
            "display_name": "Test Studio Alpha",
            "contact_person": "Jordan Doe",
            "business_email": "jordan@example.invalid",
            "phone": "+00-000-0000",
            "content_niche": "gaming",
            "default_brand_id": "apex_horizon",
            "default_export_profile_id": "youtube_shorts",
        },
    )
    assert c_res.status_code == 201
    cid = c_res.json()["id"]

    # Add note, archive & restore client.
    assert client.post(f"/api/clients/{cid}/notes", json={"note_type": "feedback", "content": "Keep intro tight."}).status_code == 201
    assert client.post(f"/api/clients/{cid}/archive").json()["status"] == "archived"
    assert client.post(f"/api/clients/{cid}/restore").json()["status"] == "active"

    # Create project inheriting brand explicitly + optional fee records.
    p_res = client.post(
        "/api/projects",
        json={
            "client_id": cid,
            "name": "Week 1 Shorts Batch",
            "requested_clip_count": 5,
            "quoted_fee": 15000,
            "agreed_fee": 12000,
            "currency": "INR",
            "payment_status": "pending",
        },
    )
    assert p_res.status_code == 201
    proj = p_res.json()
    pid = proj["id"]
    assert proj["brand_profile_id"] == "apex_horizon"
    assert proj["status"] == "planning"
    assert proj["brand_warning"] is False

    # Invalid project transition (planning -> delivered) must be rejected cleanly (409).
    bad_tr = client.post(f"/api/projects/{pid}/status", json={"status": "delivered"})
    assert bad_tr.status_code == 409

    # Valid transition chain planning -> awaiting_media -> media_ready -> editing -> internal_review -> approved -> delivery_ready
    for st in ("awaiting_media", "media_ready", "editing", "internal_review", "approved", "delivery_ready"):
        res = client.post(f"/api/projects/{pid}/status", json={"status": st, "notes": f"Move to {st}"})
        assert res.status_code == 200, res.text
        assert res.json()["status"] == st

    # Guard: delivery_ready -> delivered blocked without at least one delivery package!
    assert client.post(f"/api/projects/{pid}/status", json={"status": "delivered"}).status_code == 409

    # Create a new versioned brand kit (v2) without mutating v1.
    b2 = client.post(
        "/api/brands",
        json={
            "brand_id": "apex_horizon",
            "display_name": "Apex Horizon v2",
            "primary_color": "#FAFAFA",
            "highlight_color": "#22C55E",
        },
    )
    assert b2.status_code == 201
    assert b2.json()["version"] == 2
    assert client.get("/api/brands/apex_horizon?version=1").json()["version"] == 1


def test_chunked_upload_range_streaming_and_guards(
    sample_config: AppConfig, temp_app_dir: Path, tmp_path: Path, real_ffmpeg_paths: tuple[str, str]
) -> None:
    ff_exe, fp_exe = real_ffmpeg_paths
    cfg = sample_config.model_copy(
        update={"ffmpeg": sample_config.ffmpeg.model_copy(update={"ffmpeg_path": ff_exe, "ffprobe_path": fp_exe})}
    )
    app = create_app(cfg, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    # Disallowed extension rejected.
    assert client.post("/api/uploads", json={"filename": "evil.exe", "total_size_bytes": 100}).status_code == 400
    assert client.post("/api/uploads", json={"filename": "../../escape.mp4", "total_size_bytes": 100}).status_code == 201  # basename sanitized!

    src = _make_tiny_mp4(tmp_path / "synthetic_upload.mp4", ff_exe, duration_sec=1.5)
    raw = src.read_bytes()
    chunk_sz = 65_536
    full_sha = hashlib.sha256(raw).hexdigest()

    sess = client.post(
        "/api/uploads",
        json={
            "filename": "synthetic_upload.mp4",
            "total_size_bytes": len(raw),
            "chunk_size_bytes": chunk_sz,
            "expected_sha256": full_sha,
        },
    )
    assert sess.status_code == 201
    sid = sess.json()["id"]
    total_chunks = sess.json()["total_chunks"]

    # Completing early returns 409 missing_chunks.
    assert client.post(f"/api/uploads/{sid}/complete").status_code == 409

    # Upload all chunks with SHA-256 verification.
    for i in range(total_chunks):
        piece = raw[i * chunk_sz : (i + 1) * chunk_sz]
        c_sha = hashlib.sha256(piece).hexdigest()
        # Verify checksum mismatch is rejected!
        if i == 0:
            bad = client.put(
                f"/api/uploads/{sid}/chunks/0",
                content=piece,
                headers={"x-chunk-sha256": "0" * 64},
            )
            assert bad.status_code == 400
        ok = client.put(
            f"/api/uploads/{sid}/chunks/{i}",
            content=piece,
            headers={"x-chunk-sha256": c_sha},
        )
        assert ok.status_code == 200

    done = client.post(f"/api/uploads/{sid}/complete")
    assert done.status_code == 200, done.text
    mid = done.json()["media_asset_id"]
    assert mid

    # Verify Range 206, HEAD, and invalid 416 handling on streamed media preview.
    head = client.head(f"/api/media/{mid}/stream")
    assert head.status_code == 200
    assert head.headers["accept-ranges"] == "bytes"
    assert head.headers["content-type"] == "video/mp4"

    part = client.get(f"/api/media/{mid}/stream", headers={"Range": "bytes=0-1023"})
    assert part.status_code == 206
    assert part.headers["content-range"].startswith("bytes 0-1023/")
    assert len(part.content) == 1024
    assert part.content == raw[:1024]

    bad_range = client.get(f"/api/media/{mid}/stream", headers={"Range": "bytes=999999999-9999999999"})
    assert bad_range.status_code == 416

    multi_range = client.get(f"/api/media/{mid}/stream", headers={"Range": "bytes=0-10,20-30"})
    assert multi_range.status_code == 416


def test_review_editor_overrides_approval_delivery_and_reports(
    sample_config: AppConfig, temp_app_dir: Path, tmp_path: Path, real_ffmpeg_paths: tuple[str, str]
) -> None:
    ff_exe, fp_exe = real_ffmpeg_paths
    cfg = sample_config.model_copy(
        update={"ffmpeg": sample_config.ffmpeg.model_copy(update={"ffmpeg_path": ff_exe, "ffprobe_path": fp_exe})}
    )
    app = create_app(cfg, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    # Create client + project + import synthetic video.
    cid = client.post("/api/clients", json={"display_name": "Creator Beta", "default_brand_id": "chaibyte_gaming"}).json()["id"]
    pid = client.post(
        "/api/projects",
        json={"client_id": cid, "name": "Beta Highlights", "requested_clip_count": 1, "agreed_fee": 5000, "currency": "INR", "payment_status": "paid"},
    ).json()["id"]
    src = _make_tiny_mp4(tmp_path / "beta.mp4", ff_exe, duration_sec=6.0)
    imp = app.state.ingest_service.import_local_file(str(src))
    mid = imp.asset.id
    client.post(f"/api/projects/{pid}/media", json={"media_asset_id": mid})

    tx_id, cand_id, word_ids = _seed_synthetic_candidate(app, mid, duration_sec=6.0)

    # Candidate appears in enriched review API.
    cands = client.get(f"/api/candidates?project_id={pid}&min_score=50").json()["items"]
    assert len(cands) == 1
    assert cands[0]["id"] == cand_id

    # Create work item, shortlist, move to editing.
    wi = client.post("/api/clip-work-items", json={"candidate_id": cand_id, "project_id": pid}).json()
    wid = wi["id"]
    assert client.post(f"/api/clip-work-items/{wid}/status", json={"status": "shortlisted"}).status_code == 200
    assert client.post(f"/api/clip-work-items/{wid}/status", json={"status": "editing"}).status_code == 200

    # Editor pause-snap preview respects 0.5 s max_snap_sec cap.
    snap = client.post(
        f"/api/editor/{wid}/snap-preview",
        json={"requested_start_sec": 0.8, "requested_end_sec": 3.2},
    )
    assert snap.status_code == 200
    assert snap.json()["max_snap_sec"] == 0.5
    assert abs(snap.json()["resolved_start_sec"] - snap.json()["requested_start_sec"]) <= 0.5 + 1e-6

    # Save draft, crop keyframes, and caption override (never alters canonical transcript_words!).
    orig_word_text = app.state.tx_repo.get_words(tx_id)[1]["text"]
    assert client.put(
        f"/api/editor/{wid}/draft",
        json={"start_sec": 0.5, "end_sec": 3.5, "layout_mode": "portrait_fit", "words_per_group": 2},
    ).status_code == 200
    assert client.put(
        f"/api/editor/{wid}/caption-overrides",
        json={"items": [{"transcript_word_id": word_ids[1], "override_text": "INSANE", "hidden": False}]},
    ).status_code == 200
    assert client.put(
        f"/api/editor/{wid}/crop-keyframes",
        json={"keyframes": [{"timestamp_sec": 0.0, "x": 0.1, "y": 0.0, "w": 0.5, "h": 1.0}]},
    ).status_code == 200
    # Verify canonical transcript word untouched!
    assert app.state.tx_repo.get_words(tx_id)[1]["text"] == orig_word_text

    # Unapproved clip cannot be packaged into delivery.
    assert client.post("/api/deliveries", json={"project_id": pid, "work_item_ids": [wid]}).status_code == 409

    # Create a real output file + completed render revision + PASS QA report for packaging test.
    spec_id, rev_id, _ = app.state.render_repo.create_spec_and_revision(
        spec_id=None, media_asset_id=mid, candidate_id=cand_id, detection_run_id=wi["detection_run_id"],
        transcript_id=tx_id, brand_profile_id="chaibyte_gaming", brand_profile_version=1,
        export_profile_id="youtube_shorts", export_profile_version=1, layout_mode="portrait_fit",
        start_sec=0.5, end_sec=3.5, spec_dict={}, spec_fingerprint="sfp1", job_id=None,
        is_preview=False, render_engine_version="0.6.0",
    )
    out_dir = sample_config.resolved_renders_dir(temp_app_dir) / spec_id
    out_dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = out_dir / "rev_001_render.mp4"
    out_mp4.write_bytes(src.read_bytes())
    qa = RenderQAReport(
        overall_status=QAStatus.PASS,
        technical_checks=(QACheck("container", QAStatus.PASS, "ok"),),
        visual_checks=(QACheck("crop", QAStatus.PASS, "ok"),),
        measured_lufs=-14.0,
        measured_true_peak=-1.5,
        summary="QA=PASS: synthetic test.",
    )
    app.state.render_repo.finish_revision(
        revision_id=rev_id, status="completed",
        output_rel_path=out_mp4.relative_to(sample_config.resolved_data_dir(temp_app_dir)).as_posix(),
        contact_sheet_rel_path=None, output_size_bytes=out_mp4.stat().st_size,
        encoder_used="libx264", fallback_used=False, measured_lufs=-14.0, measured_true_peak=-1.5,
        loudness_action="normalized", processing_duration_sec=2.5, manifest={}, qa_report=qa,
    )
    with app.state.db.write_transaction() as conn:
        conn.execute(
            "UPDATE clip_work_items SET active_render_spec_id = ?, active_revision_id = ? WHERE id = ?;",
            (spec_id, rev_id, wid),
        )

    # Approve via workflow -> creates explicit approval event.
    assert client.post(f"/api/clip-work-items/{wid}/status", json={"status": "internal_review"}).status_code == 200
    app_res = client.post(f"/api/clip-work-items/{wid}/status", json={"status": "approved", "notes": "Looks crisp."})
    assert app_res.status_code == 200
    assert app_res.json()["status"] == "approved"

    # Package delivery + verify checksums + ZIP + mark delivered.
    deliv = client.post(
        "/api/deliveries",
        json={"project_id": pid, "work_item_ids": [wid], "label": "Batch 1", "create_zip": True},
    )
    assert deliv.status_code == 201, deliv.text
    pkg_id = deliv.json()["id"]
    ver = client.post(f"/api/deliveries/{pkg_id}/verify").json()
    assert ver["ok"] is True
    assert ver["manifest_sha256_match"] is True

    zdl = client.get(f"/api/deliveries/{pkg_id}/download")
    assert zdl.status_code == 200
    assert zdl.headers["content-type"] == "application/zip"
    pkg_dir = sample_config.resolved_data_dir(temp_app_dir) / deliv.json()["rel_dir"]
    with zipfile.ZipFile(pkg_dir / "delivery-001.zip", "r") as zf:
        assert "manifest.json" in zf.namelist()
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["item_count"] == 1

    assert client.post(f"/api/deliveries/{pkg_id}/mark-delivered", json={"notes": "Sent locally."}).json()["status"] == "delivered"

    # Business report & CSV reflect real persisted data (no fake profit/revenue claims).
    rep = client.get("/api/reports/business").json()
    assert rep["active_clients"] == 1
    assert rep["clips_delivered"] == 1
    assert rep["fee_totals_by_currency"]["INR"]["paid"] == 5000.0
    csv_res = client.get("/api/reports/business.csv")
    assert csv_res.status_code == 200
    assert "Beta Highlights" in csv_res.text


def test_csrf_protection_and_spa_csp(sample_config: AppConfig, temp_app_dir: Path) -> None:
    # Build tiny synthetic frontend dist to verify SPA static serving & strict CSP.
    dist = temp_app_dir / "frontend" / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><html><body>CutVera SPA</body></html>", encoding="utf-8")

    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    # Browser Accept: text/html gets SPA with strict CSP (no external CDNs/unsafe script).
    html = client.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
    assert html.status_code == 200
    assert "CutVera SPA" in html.text
    assert "script-src 'self'" in html.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in html.headers["content-security-policy"]

    # Deep SPA route returns index.html; unknown /api route stays JSON 404.
    assert client.get("/clients/123").status_code == 200
    assert client.get("/api/does-not-exist").status_code == 404

    # Mutating browser request with Origin but no CSRF token rejected (403).
    blocked = client.post(
        "/api/clients",
        json={"display_name": "Evil CSRF"},
        headers={"Origin": "http://127.0.0.1:8770"},
    )
    assert blocked.status_code == 403
    assert blocked.json()["error"] == "csrf_failed"

    # Fetch CSRF token and retry with header -> succeeds!
    tok_res = client.get("/api/csrf-token")
    assert tok_res.status_code == 200
    tok = tok_res.json()["csrf_token"]
    allowed = client.post(
        "/api/clients",
        json={"display_name": "Legit Client"},
        headers={"Origin": "http://127.0.0.1:8770", "X-CutVera-CSRF": tok},
    )
    assert allowed.status_code == 201
