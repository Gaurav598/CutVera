"""Phase 7 tests: DAG fingerprints, invalidation, policies, checkpoints, recovery, batch isolation, API & VOD eval."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import AppConfig, ensure_runtime_dirs
from app.detection.candidates import CandidateMoment
from app.detection.evidence import EvidenceLayer, EvidenceRecord, EvidenceType, QualityState, SourceModality
from app.detection.scoring import DimensionScore, ScoreBreakdown
from app.pipeline import orchestrator as orch_mod
from app.pipeline.checkpoints import verify_checkpoint_valid
from app.pipeline.orchestrator import PipelineConflictError, RecordedVideoPipelineOrchestrator
from app.pipeline.policies import ProcessingPolicy, select_recommended_candidates
from app.pipeline.recovery import recover_interrupted_pipeline_runs
from app.pipeline.stages import (
    PipelineStage,
    compute_stage_fingerprints,
    invalidated_stages,
)
from app.rendering.qa import QACheck, QAStatus, RenderQAReport
from app.services.media_ingest import MediaIngestService, MediaRepository
from app.storage.database import Database
from app.transcription.audio import AudioTrackInfo
from app.transcription.validation import SegmentTiming, WordTiming, validate_transcript_data
from app.workspace.repository import WorkspaceRepository


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _seed_media_file(
    config: AppConfig,
    base_dir: Path,
    db: Database,
    *,
    name: str = "sample.mp4",
    payload: bytes = b"synthetic-mp4-bytes-0123456789",
    audio_streams: int = 1,
) -> dict[str, Any]:
    ensure_runtime_dirs(config, base_dir)
    originals = config.resolved_media_originals_dir(base_dir)
    data_dir = config.resolved_data_dir(base_dir)
    rel = f"media/originals/{uuid.uuid4().hex}_{name}"
    dest = data_dir / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(payload)
    digest = _sha256_bytes(payload)
    mid = str(uuid.uuid4())
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO media_assets (
                id, original_filename, managed_rel_path, file_size_bytes, sha256,
                container_format, duration_sec, width, height,
                frame_rate_num, frame_rate_den, frame_rate_raw, avg_frame_rate_raw,
                is_vfr_suspected, video_codec, pixel_format, video_stream_count,
                audio_stream_count, audio_streams_json, probe_status, created_at
            ) VALUES (?, ?, ?, ?, ?, 'mp4', 30.0, 1280, 720, 30, 1, '30/1', '30/1', 0, 'h264', 'yuv420p', 1, ?, '[]', 'valid', '2026-12-28T00:00:00+00:00');
            """,
            (mid, name, rel, len(payload), digest, audio_streams),
        )
    assert originals.is_dir()
    return {"id": mid, "sha256": digest, "rel_path": rel, "abs_path": dest}


def _make_fake_pipelines(app, *, fail_media_ids: set[str] | None = None):
    fail_ids = fail_media_ids or set()
    calls: dict[str, list[str]] = {"tx": [], "det": [], "render": []}

    class FakeTxResult:
        def __init__(self, tx_rec, cache_hit: bool = False):
            self.transcription = tx_rec
            self.cache_hit = cache_hit

    class FakeTxPipeline:
        def run(self, media_id: str, **kwargs: Any):
            calls["tx"].append(media_id)
            if media_id in fail_ids:
                raise RuntimeError("simulated_transcription_failure")
            tx = app.state.tx_repo.create_transcription(
                media_asset_id=media_id,
                job_id=None,
                audio_stream_index=int(kwargs.get("audio_stream_index", 1)),
                audio_start_time_sec=0.0,
                source_duration_sec=30.0,
                forced_language="en",
                required_output_script="auto",
                model_name=kwargs["settings"].model_name,
                model_repo="fake/repo",
                model_revision="deadbeef",
                compute_device="cpu",
                compute_type="int8",
                settings_fingerprint="fp-test",
            )
            segs = [
                SegmentTiming(
                    chunk_index=0, segment_index=0, start_sec=2.0, end_sec=5.0,
                    text="Whoa what a crazy save!", avg_logprob=-0.1, no_speech_prob=0.01,
                    words=(
                        WordTiming(word_index=0, text="Whoa", start_sec=2.0, end_sec=2.5, probability=0.95),
                        WordTiming(word_index=1, text="crazy", start_sec=2.6, end_sec=3.2, probability=0.94),
                        WordTiming(word_index=2, text="save!", start_sec=3.3, end_sec=4.0, probability=0.93),
                    ),
                )
            ]
            val = validate_transcript_data(segments=segs, source_duration_sec=30.0)
            app.state.tx_repo.finalize_transcription(
                transcription_id=tx.id, segments=segs, detected_language="en",
                language_probability=0.99, compute_device="cpu", compute_type="int8",
                processing_duration_sec=0.1, validation=val, expected_chunk_count=0,
            )
            return FakeTxResult(app.state.tx_repo.get_by_id(tx.id))

    class FakeDetResult:
        def __init__(self, run, candidate_count: int):
            self.run = run
            self.candidate_count = candidate_count

    class FakeDetPipeline:
        def run(self, media_id: str, **kwargs: Any):
            calls["det"].append(media_id)
            asset = app.state.media_repo.get_by_id(media_id)
            run = app.state.det_repo.create_run(
                media_asset_id=media_id,
                transcript_id=kwargs["transcript_id"],
                job_id=None,
                audio_stream_index=1,
                rule_pack_id=kwargs.get("rule_pack_id") or "general",
                rule_pack_version="1.0.0",
                scoring_version="1.0.0",
                config_fingerprint="det-fp",
                transcript_fingerprint="tx-fp",
                media_sha256=asset.sha256,
                audio_track_kind="unknown",
                ai_provider="disabled",
                ai_model=None,
                ai_enabled=False,
                duration_sec=30.0,
            )
            ev = EvidenceRecord(
                id=str(uuid.uuid4()),
                media_asset_id=media_id,
                detection_run_id=run.id,
                evidence_type=EvidenceType.TRANSCRIPT_EVENT_CUE,
                source_modality=SourceModality.TRANSCRIPT,
                layer=EvidenceLayer.RAW_OBSERVATION,
                source_record_ids=(),
                start_sec=2.0,
                end_sec=4.0,
                raw_measurement={"phrase": "crazy save"},
                normalized_value=0.8,
                detection_method="rule_cue",
                rule_id="gen_surprise",
                quality_state=QualityState.VERIFIED,
                score_contribution=0.8,
                metadata={},
            )
            bd = ScoreBreakdown(
                scoring_version="1.0.0",
                total_score=76.0,
                tier="strong",
                confidence=0.84,
                coverage=0.80,
                dimensions=(
                    DimensionScore("event_significance", True, 0.8, 0.4, 0.4, 32.0, "cue"),
                ),
                penalties=(),
                corroboration_families=("transcript",),
                explanation="Synthetic test candidate.",
            )
            cand = CandidateMoment(
                id=str(uuid.uuid4()),
                media_asset_id=media_id,
                detection_run_id=run.id,
                anchor_sec=3.0,
                requested_start_sec=0.5,
                requested_end_sec=16.5,
                start_sec=0.5,
                end_sec=16.5,
                snap_start_review_required=False,
                snap_end_review_required=False,
                category="surprise",
                title="Crazy save",
                description="Synthetic test candidate.",
                editorial_score=76.0,
                score_tier="strong",
                evidence_confidence=0.84,
                evidence_coverage=0.80,
                status="proposed",
                review_required=False,
                merge_info={},
                supporting_evidence_ids=(ev.id,),
                ai_advisory={},
                breakdown=bd,
                rule_pack_version="1.0.0",
                pipeline_version="0.7.0",
            )
            app.state.det_repo.persist_results(
                run_id=run.id, evidence=[ev], candidates=[cand], merged_count=0,
                processing_duration_sec=0.05, summary={},
            )
            return FakeDetResult(app.state.det_repo.get_run(run.id), 1)

    @dataclass
    class FakeRenderResult:
        render_spec_id: str
        revision_id: str
        revision_number: int
        qa_report: RenderQAReport

    class FakeRenderPipeline:
        def render_interval(self, **kwargs: Any):
            calls["render"].append(kwargs["media_asset_id"])
            app.state.render_repo.seed_defaults()
            spec_id = kwargs.get("existing_spec_id") or str(uuid.uuid4())
            rev_id = str(uuid.uuid4())
            rel_out = f"renders/{rev_id}.mp4"
            out_abs = app.state.config.resolved_data_dir(app.state.base_dir) / rel_out
            out_abs.parent.mkdir(parents=True, exist_ok=True)
            out_bytes = b"fake-rendered-mp4-output-bytes-999"
            out_abs.write_bytes(out_bytes)
            with app.state.db.write_transaction() as conn:
                if not kwargs.get("existing_spec_id"):
                    conn.execute(
                        """
                        INSERT INTO render_specs (
                            id, media_asset_id, candidate_id, detection_run_id, transcript_id,
                            brand_profile_id, brand_profile_version, export_profile_id, export_profile_version,
                            layout_mode, start_sec, end_sec, spec_json, spec_fingerprint, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, 1, 'portrait_fit', ?, ?, '{}', 'rfp', '2026-12-28T00:00:00+00:00');
                        """,
                        (
                            spec_id, kwargs["media_asset_id"], kwargs.get("candidate_id"),
                            kwargs.get("detection_run_id"), kwargs.get("transcript_id"),
                            kwargs.get("brand_id") or "apex_horizon",
                            kwargs.get("export_profile_id") or "youtube_shorts",
                            float(kwargs["start_sec"]), float(kwargs["end_sec"]),
                        ),
                    )
                conn.execute(
                    """
                    INSERT INTO render_revisions (
                        id, render_spec_id, revision_number, status, approved, is_preview,
                        output_rel_path, output_size_bytes, encoder_used, fallback_used,
                        processing_duration_sec, manifest_json, render_engine_version, created_at, completed_at
                    ) VALUES (?, ?, 1, 'completed', 0, 0, ?, ?, 'libx264', 0, 0.25, '{}', '0.7.0', '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00');
                    """,
                    (rev_id, spec_id, rel_out, len(out_bytes)),
                )
            qa = RenderQAReport(
                overall_status=QAStatus.PASS,
                technical_checks=(QACheck(id="stream_check", status=QAStatus.PASS, detail="ok"),),
                visual_checks=(QACheck(id="safe_area", status=QAStatus.PASS, detail="ok"),),
                measured_lufs=-14.0,
                measured_true_peak=-1.5,
                summary="Synthetic QA PASS.",
            )
            with app.state.db.write_transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO render_qa_reports (
                        id, render_revision_id, overall_status, technical_checks_json,
                        visual_checks_json, summary, created_at
                    ) VALUES (?, ?, ?, '[]', '[]', ?, '2026-12-28T00:00:00+00:00');
                    """,
                    (str(uuid.uuid4()), rev_id, qa.overall_status.value, qa.summary),
                )
            return FakeRenderResult(render_spec_id=spec_id, revision_id=rev_id, revision_number=1, qa_report=qa)

    return FakeTxPipeline(), FakeDetPipeline(), FakeRenderPipeline(), calls


def _single_track(_ffprobe, _path, **_kw):
    return [AudioTrackInfo(stream_index=1, codec="aac", language="eng", title="Main", channels=2, sample_rate=48000, duration_sec=30.0, start_time_sec=0.0)]


def _dual_tracks(_ffprobe, _path, **_kw):
    return [
        AudioTrackInfo(stream_index=1, codec="aac", language="eng", title="Mic", channels=2, sample_rate=48000, duration_sec=30.0, start_time_sec=0.0),
        AudioTrackInfo(stream_index=2, codec="aac", language="eng", title="Game", channels=2, sample_rate=48000, duration_sec=30.0, start_time_sec=0.0),
    ]


def test_stage_fingerprints_and_surgical_invalidation() -> None:
    base = compute_stage_fingerprints(
        media_sha256="a" * 64,
        selected_audio_stream_index=1,
        transcription_cfg={"model": "large-v3-turbo", "language": "auto", "script": "auto", "vad": True, "beam": 5},
        detection_cfg={"rule_pack": "general", "scoring_v": "1.0.0", "advisory": False},
        candidate_policy_cfg={"target": 5, "min_dur": 10.0, "max_dur": 60.0},
        edit_style_cfg={"brand_id": "apex_horizon", "brand_version": 1, "layout": "portrait_fit", "wpg": 3, "mask": False},
        export_cfg={"export_profile_id": "youtube_shorts", "encoder": "auto"},
    )
    # 1. Caption/brand/layout edit MUST NOT invalidate transcription, detection, or candidate_preparation.
    style_changed = compute_stage_fingerprints(
        media_sha256="a" * 64,
        selected_audio_stream_index=1,
        transcription_cfg={"model": "large-v3-turbo", "language": "auto", "script": "auto", "vad": True, "beam": 5},
        detection_cfg={"rule_pack": "general", "scoring_v": "1.0.0", "advisory": False},
        candidate_policy_cfg={"target": 5, "min_dur": 10.0, "max_dur": 60.0},
        edit_style_cfg={"brand_id": "chaibyte_gaming", "brand_version": 2, "layout": "stacked_split", "wpg": 2, "mask": True},
        export_cfg={"export_profile_id": "youtube_shorts", "encoder": "auto"},
    )
    assert invalidated_stages(base, style_changed) == [
        PipelineStage.EDIT_RENDER_PREP,
        PipelineStage.RENDERING,
        PipelineStage.QA,
        PipelineStage.HUMAN_APPROVAL,
        PipelineStage.DELIVERY,
    ]
    # 2. Export codec change MUST NOT invalidate transcription, detection, candidates, or edit drafts.
    export_changed = compute_stage_fingerprints(
        media_sha256="a" * 64,
        selected_audio_stream_index=1,
        transcription_cfg={"model": "large-v3-turbo", "language": "auto", "script": "auto", "vad": True, "beam": 5},
        detection_cfg={"rule_pack": "general", "scoring_v": "1.0.0", "advisory": False},
        candidate_policy_cfg={"target": 5, "min_dur": 10.0, "max_dur": 60.0},
        edit_style_cfg={"brand_id": "apex_horizon", "brand_version": 1, "layout": "portrait_fit", "wpg": 3, "mask": False},
        export_cfg={"export_profile_id": "client_master", "encoder": "libx264"},
    )
    assert invalidated_stages(base, export_changed) == [
        PipelineStage.RENDERING,
        PipelineStage.QA,
        PipelineStage.HUMAN_APPROVAL,
        PipelineStage.DELIVERY,
    ]
    # 3. Audio stream change invalidates transcription and everything downstream.
    aud_changed = compute_stage_fingerprints(
        media_sha256="a" * 64,
        selected_audio_stream_index=2,
        transcription_cfg={"model": "large-v3-turbo", "language": "auto", "script": "auto", "vad": True, "beam": 5},
        detection_cfg={"rule_pack": "general", "scoring_v": "1.0.0", "advisory": False},
        candidate_policy_cfg={"target": 5, "min_dur": 10.0, "max_dur": 60.0},
        edit_style_cfg={"brand_id": "apex_horizon", "brand_version": 1, "layout": "portrait_fit", "wpg": 3, "mask": False},
        export_cfg={"export_profile_id": "youtube_shorts", "encoder": "auto"},
    )
    inv_aud = invalidated_stages(base, aud_changed)
    assert inv_aud[0] == PipelineStage.AUDIO_SELECTION
    assert PipelineStage.TRANSCRIPTION in inv_aud
    assert PipelineStage.DELIVERY in inv_aud


def test_candidate_selection_policy_never_inflates_scores() -> None:
    policy = ProcessingPolicy(
        target_clip_count=5,
        min_editorial_score=60.0,
        min_confidence=0.5,
        min_duration_sec=10.0,
        max_duration_sec=45.0,
        min_separation_sec=10.0,
    )
    cands = [
        {"id": "c1", "editorial_score": 82.0, "evidence_confidence": 0.9, "start_sec": 0.0, "end_sec": 20.0, "anchor_sec": 10.0, "category": "surprise"},
        {"id": "c2", "editorial_score": 78.0, "evidence_confidence": 0.85, "start_sec": 5.0, "end_sec": 25.0, "anchor_sec": 14.0, "category": "reaction"},  # crowded!
        {"id": "c3", "editorial_score": 38.0, "evidence_confidence": 0.9, "start_sec": 30.0, "end_sec": 50.0, "anchor_sec": 40.0, "category": "surprise"},  # low score!
        {"id": "c4", "editorial_score": 75.0, "evidence_confidence": 0.2, "start_sec": 60.0, "end_sec": 80.0, "anchor_sec": 70.0, "category": "surprise"},  # low conf!
        {"id": "c5", "editorial_score": 75.0, "evidence_confidence": 0.8, "start_sec": 90.0, "end_sec": 94.0, "anchor_sec": 92.0, "category": "surprise"},  # too short!
    ]
    res = select_recommended_candidates(cands, policy)
    assert res.recommended_ids == ("c1",)
    assert set(res.review_only_ids) == {"c2", "c3", "c4", "c5"}
    assert "not inflated" in res.reasons["c3"]


def test_full_happy_path_gates_and_verified_delivery(
    sample_config: AppConfig, temp_app_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    monkeypatch.setattr(orch_mod, "probe_audio_tracks", _single_track)
    tx_p, det_p, ren_p, calls = _make_fake_pipelines(app)
    orch = RecordedVideoPipelineOrchestrator(
        config=sample_config, db=app.state.db, base_dir=temp_app_dir,
        transcription_pipeline=tx_p, detection_pipeline=det_p, render_pipeline=ren_p,
    )

    ws = WorkspaceRepository(app.state.db)
    client = ws.create_client(display_name="Test Client", default_brand_id="apex_horizon", default_brand_version=1)
    proj = ws.create_project(client_id=client["id"], name="VOD Run 1", data={"content_type": "gaming", "requested_clip_count": 3})
    media = _seed_media_file(sample_config, temp_app_dir, app.state.db)
    ws.attach_media(proj["id"], media["id"])

    run = orch.create_media_run(media_asset_id=media["id"], project_id=proj["id"])
    # 1. Run stops BEFORE rendering (no auto-render!).
    r1 = orch.execute_run(run["id"])
    assert r1["status"] == "waiting_for_input"
    assert r1["waiting_reason"] == "candidate_selection_required"
    assert r1["selected_audio_stream_index"] == 1
    assert len(r1["work_item_ids"]) == 1
    assert calls["render"] == []

    # 2. Resume with selected clip -> renders + QA -> stops at human_approval_required (NO auto-approval!).
    wid = r1["work_item_ids"][0]
    r2 = orch.execute_run(run["id"], selected_work_item_ids=[wid], render_selected=True)
    assert r2["status"] == "waiting_for_input"
    assert r2["waiting_reason"] == "human_approval_required"
    assert len(r2["render_revision_ids"]) == 1
    assert len(r2["qa_report_ids"]) == 1
    assert len(calls["tx"]) == 1
    assert len(calls["det"]) == 1
    assert len(calls["render"]) == 1
    assert r2["delivery_package_id"] is None

    # 3. Human explicitly approves work item & revision, then resumes -> Stage J packages & verifies SHA-256!
    rev_id = r2["render_revision_ids"][0]
    with app.state.db.write_transaction() as conn:
        conn.execute("UPDATE render_revisions SET approved = 1, status = 'approved' WHERE id = ?;", (rev_id,))
    ws.transition_work_item(wid, "approved", notes="Human QA approved.", revision_id=rev_id)

    r3 = orch.execute_run(run["id"])
    assert r3["status"] == "completed"
    assert r3["progress"] == 100.0
    assert r3["delivery_package_id"] is not None
    # Crucial: Whisper, Detection, and Render were NOT rerun when resuming after approval!
    assert len(calls["tx"]) == 1
    assert len(calls["det"]) == 1
    assert len(calls["render"]) == 1

    # Summary reflects real persisted rows.
    summary = app.state.pipeline_repo.refresh_project_summary(proj["id"])
    assert summary["candidates_detected"] == 1
    assert summary["candidates_rendered"] == 1
    assert summary["candidates_approved"] == 1


def test_ambiguous_multitrack_pauses_and_resumes(
    sample_config: AppConfig, temp_app_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    monkeypatch.setattr(orch_mod, "probe_audio_tracks", _dual_tracks)
    tx_p, det_p, ren_p, calls = _make_fake_pipelines(app)
    orch = RecordedVideoPipelineOrchestrator(
        config=sample_config, db=app.state.db, base_dir=temp_app_dir,
        transcription_pipeline=tx_p, detection_pipeline=det_p, render_pipeline=ren_p,
    )
    media = _seed_media_file(sample_config, temp_app_dir, app.state.db, audio_streams=2)
    run = orch.create_media_run(media_asset_id=media["id"])

    p1 = orch.execute_run(run["id"])
    assert p1["status"] == "waiting_for_input"
    assert p1["waiting_reason"] == "audio_track_selection_required"
    assert len(p1["waiting_payload"]["tracks"]) == 2
    assert calls["tx"] == []

    p2 = orch.execute_run(run["id"], audio_stream_index=2)
    assert p2["selected_audio_stream_index"] == 2
    assert p2["audio_selection_reason"] == "explicit_user_selection"
    assert p2["status"] == "waiting_for_input"
    assert p2["waiting_reason"] == "candidate_selection_required"
    assert len(calls["tx"]) == 1


def test_interrupted_recovery_source_tamper_retry_and_cancel(
    sample_config: AppConfig, temp_app_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    monkeypatch.setattr(orch_mod, "probe_audio_tracks", _single_track)
    tx_p, det_p, ren_p, calls = _make_fake_pipelines(app)
    orch = RecordedVideoPipelineOrchestrator(
        config=sample_config, db=app.state.db, base_dir=temp_app_dir,
        transcription_pipeline=tx_p, detection_pipeline=det_p, render_pipeline=ren_p,
    )
    media = _seed_media_file(sample_config, temp_app_dir, app.state.db)
    run = orch.create_media_run(media_asset_id=media["id"])

    # Duplicate active run raises conflict!
    with pytest.raises(PipelineConflictError):
        orch.create_media_run(media_asset_id=media["id"])

    # Execute through candidate prep, then retry MOMENT_DETECTION -> preserves A..C, clears D..J.
    r1 = orch.execute_run(run["id"])
    assert r1["waiting_reason"] == "candidate_selection_required"
    assert len(calls["tx"]) == 1
    assert len(calls["det"]) == 1
    r_retry = orch.retry_stage(run["id"], PipelineStage.MOMENT_DETECTION)
    assert len(calls["tx"]) == 1  # Whisper NOT rerun!
    assert len(calls["det"]) == 2
    assert r_retry["waiting_reason"] == "candidate_selection_required"

    # Simulate unexpected crash mid-run while A is verified -> startup recovery marks interrupted.
    app.state.pipeline_repo.update_run(run["id"], status="running")
    recovered = recover_interrupted_pipeline_runs(
        db=app.state.db,
        pipeline_repo=app.state.pipeline_repo,
        data_dir=sample_config.resolved_data_dir(temp_app_dir),
        originals_dir=sample_config.resolved_media_originals_dir(temp_app_dir),
        renders_dir=sample_config.resolved_renders_dir(temp_app_dir),
    )
    assert len(recovered) == 1
    assert recovered[0]["status"] == "interrupted"
    assert recovered[0]["recovery_meta"]["last_verified_stage"] in {"candidate_preparation", "moment_detection", "transcription", "audio_selection", "source_validation"}

    # Cancel transitions cleanly.
    cancelled = orch.cancel_run(run["id"])
    assert cancelled["status"] == "cancelled"

    # Tamper source media bytes -> checkpoint validation rejects changed hash.
    media["abs_path"].write_bytes(b"corrupted-or-replaced-bytes")
    cp = app.state.pipeline_repo.get_checkpoints(run["id"], media_asset_id=media["id"])["source_validation"]
    fps = app.state.pipeline_repo.get_run(run["id"])["stage_fingerprints"]
    ok, reason = verify_checkpoint_valid(
        stage=PipelineStage.SOURCE_VALIDATION,
        checkpoint=cp,
        expected_fingerprint=fps["source_validation"],
        db=app.state.db,
        data_dir=sample_config.resolved_data_dir(temp_app_dir),
        originals_dir=sample_config.resolved_media_originals_dir(temp_app_dir),
        renders_dir=sample_config.resolved_renders_dir(temp_app_dir),
    )
    assert ok is False
    assert reason == "source_hash_changed"

    # Delete source media on a fresh run -> Stage A fails cleanly with source_deleted.
    media["abs_path"].unlink()
    run2 = orch.create_media_run(media_asset_id=media["id"])
    r_del = orch.execute_run(run2["id"])
    assert r_del["status"] == "failed"
    assert r_del["error_code"] == "source_deleted"


def test_batch_processing_isolates_failed_item(
    sample_config: AppConfig, temp_app_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    monkeypatch.setattr(orch_mod, "probe_audio_tracks", _single_track)
    ws = WorkspaceRepository(app.state.db)
    client = ws.create_client(display_name="Batch Client", default_brand_id="apex_horizon", default_brand_version=1)
    proj = ws.create_project(client_id=client["id"], name="Batch Project", data={"content_type": "podcast"})
    m1 = _seed_media_file(sample_config, temp_app_dir, app.state.db, name="bad.mp4", payload=b"bad-video-bytes-1")
    m2 = _seed_media_file(sample_config, temp_app_dir, app.state.db, name="good.mp4", payload=b"good-video-bytes-2")
    ws.attach_media(proj["id"], m1["id"])
    ws.attach_media(proj["id"], m2["id"])

    tx_p, det_p, ren_p, _ = _make_fake_pipelines(app, fail_media_ids={m1["id"]})
    orch = RecordedVideoPipelineOrchestrator(
        config=sample_config, db=app.state.db, base_dir=temp_app_dir,
        transcription_pipeline=tx_p, detection_pipeline=det_p, render_pipeline=ren_p,
    )
    batch = orch.create_project_batch_run(project_id=proj["id"])
    res = orch.execute_run(batch["id"])
    statuses = {b["media_asset_id"]: b["status"] for b in res["batch_items"]}
    assert statuses[m1["id"]] == "failed"
    assert statuses[m2["id"]] == "waiting_for_input"
    assert res["status"] == "completed"  # Failed item isolated; healthy item proceeded!


def test_pipeline_api_endpoints_and_vod_evaluation(
    sample_config: AppConfig, temp_app_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    monkeypatch.setattr(orch_mod, "probe_audio_tracks", _single_track)
    tx_p, det_p, ren_p, _ = _make_fake_pipelines(app)
    app.state.pipeline_orchestrator = RecordedVideoPipelineOrchestrator(
        config=sample_config, db=app.state.db, base_dir=temp_app_dir,
        transcription_pipeline=tx_p, detection_pipeline=det_p, render_pipeline=ren_p,
    )
    client = TestClient(app)

    c_resp = client.post("/api/clients", json={"display_name": "API Client"}).json()
    p_resp = client.post("/api/projects", json={"client_id": c_resp["id"], "name": "API Project", "content_type": "general"}).json()
    media = _seed_media_file(sample_config, temp_app_dir, app.state.db)
    client.post(f"/api/projects/{p_resp['id']}/media", json={"media_asset_id": media["id"], "role": "source"})

    # Synchronous run via API.
    r_create = client.post(
        "/api/pipeline/runs",
        json={"project_id": p_resp["id"], "media_asset_id": media["id"], "run_async": False},
    )
    assert r_create.status_code == 202
    run = r_create.json()
    assert run["waiting_reason"] == "candidate_selection_required"

    # Stages, policies, list & summary endpoints.
    assert client.get(f"/api/pipeline/runs/{run['id']}/stages").status_code == 200
    assert len(client.get(f"/api/pipeline/runs?project_id={p_resp['id']}").json()["items"]) == 1
    assert len(client.get("/api/pipeline/policies").json()["items"]) >= 1
    summary = client.get(f"/api/projects/{p_resp['id']}/processing-summary")
    assert summary.status_code == 200
    assert summary.json()["candidates_detected"] == 1

    # Human VOD evaluation endpoint computes honest TP/FP/FN/P/R/F1 against ground truth.
    eval_resp = client.post(
        "/api/pipeline/evaluate-vod",
        json={
            "dataset_id": "synthetic_smoke_v1",
            "detection_run_id": run["detection_run_id"],
            "is_synthetic": True,
            "fixture_provenance": "unit_test_synthetic",
            "labels": [
                {"label": "good_moment", "start_sec": 0.5, "end_sec": 16.5, "reason": "Matches synthetic cue."},
                {"label": "missing_important_moment", "start_sec": 20.0, "end_sec": 28.0, "reason": "Missed moment."},
            ],
            "iou_threshold": 0.3,
        },
    )
    assert eval_resp.status_code == 201
    m = eval_resp.json()["metrics"]
    assert m["tp"] == 1
    assert m["fp"] == 0
    assert m["fn"] == 1
    assert m["precision"] == 1.0
    assert m["recall"] == 0.5
