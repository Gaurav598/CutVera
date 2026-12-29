"""Phase 10 tests: versioned datasets, gold annotations, blind review, rubric, WER/CER, 1-to-1 matching, benchmarks & model registry."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import AppConfig
from app.detection.candidates import CandidateMoment
from app.detection.evidence import EvidenceLayer, EvidenceRecord, EvidenceType, QualityState, SourceModality
from app.detection.scoring import DimensionScore, ScoreBreakdown
from app.evaluation.metrics import (
    compute_benchmark_metrics,
    compute_duplicate_analysis,
    compute_wer_cer,
    match_candidates_to_gold,
)
from app.evaluation.repository import DatasetFrozenError
from app.evaluation.schemas import DatasetStatus
from app.transcription.validation import SegmentTiming, WordTiming, validate_transcript_data


def _seed_media_and_candidates(app, *, name: str = "synth_eval.mp4", duration_sec: float = 120.0):
    mid = str(uuid.uuid4())
    sha = hashlib.sha256(f"{mid}:{name}".encode()).hexdigest()
    with app.state.db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO media_assets (
                id, original_filename, managed_rel_path, file_size_bytes, sha256,
                container_format, duration_sec, width, height,
                frame_rate_num, frame_rate_den, frame_rate_raw, avg_frame_rate_raw,
                is_vfr_suspected, video_codec, pixel_format, video_stream_count,
                audio_stream_count, audio_streams_json, probe_status, created_at
            ) VALUES (?, ?, ?, 5000, ?, 'mp4', ?, 1280, 720, 30, 1, '30/1', '30/1', 0, 'h264', 'yuv420p', 1, 1, '[]', 'valid', '2026-12-29T00:00:00+00:00');
            """,
            (mid, name, f"media/originals/{mid}.mp4", sha, duration_sec),
        )
    tx = app.state.tx_repo.create_transcription(
        media_asset_id=mid, job_id=None, audio_stream_index=1,
        audio_start_time_sec=0.0, source_duration_sec=duration_sec, forced_language="en",
        required_output_script="auto", model_name="large-v3-turbo",
        model_repo="mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        model_revision="0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
        compute_device="cuda", compute_type="int8_float16", settings_fingerprint="p10fp",
    )
    segs = [
        SegmentTiming(0, 0, 10.0, 13.0, "Bhai kya clutch save tha", -0.1, 0.01, (
            WordTiming(0, "Bhai", 10.0, 10.5, 0.95),
            WordTiming(1, "kya", 10.6, 11.0, 0.95),
            WordTiming(2, "clutch", 11.1, 11.8, 0.94),
            WordTiming(3, "save", 11.9, 12.4, 0.96),
            WordTiming(4, "tha", 12.5, 13.0, 0.91),
        ))
    ]
    app.state.tx_repo.finalize_transcription(
        transcription_id=tx.id, segments=segs, detected_language="hi",
        language_probability=0.92, compute_device="cuda", compute_type="int8_float16",
        processing_duration_sec=0.2, validation=validate_transcript_data(segments=segs, source_duration_sec=duration_sec),
        expected_chunk_count=0,
    )
    det = app.state.det_repo.create_run(
        media_asset_id=mid, transcript_id=tx.id, job_id=None, audio_stream_index=1,
        rule_pack_id="general", rule_pack_version="1.0.0", scoring_version="1.0.0",
        config_fingerprint="c-p10", transcript_fingerprint="t-p10",
        media_sha256=sha, audio_track_kind="mixed",
        ai_provider="disabled", ai_model=None, ai_enabled=False, duration_sec=duration_sec,
    )
    ev = EvidenceRecord(
        id=str(uuid.uuid4()), media_asset_id=mid, detection_run_id=det.id,
        evidence_type=EvidenceType.TRANSCRIPT_EVENT_CUE, source_modality=SourceModality.TRANSCRIPT,
        layer=EvidenceLayer.RAW_OBSERVATION, source_record_ids=(),
        start_sec=10.0, end_sec=13.0, raw_measurement={"phrase": "clutch save"},
        normalized_value=0.85, detection_method="rule", rule_id="r1",
        quality_state=QualityState.VERIFIED, score_contribution=0.85, metadata={},
    )
    bd = ScoreBreakdown("1.0.0", 78.0, "strong", 0.85, 0.8, (DimensionScore("event_significance", True, 0.85, 0.4, 0.4, 34.0, "cue"),), (), ("transcript",), "ok")
    c1 = CandidateMoment(
        id=str(uuid.uuid4()), media_asset_id=mid, detection_run_id=det.id,
        anchor_sec=11.5, requested_start_sec=5.0, requested_end_sec=25.0,
        start_sec=5.0, end_sec=25.0, snap_start_review_required=False, snap_end_review_required=False,
        category="surprise", title="Clutch save", description="d1",
        editorial_score=78.0, score_tier="strong", evidence_confidence=0.85, evidence_coverage=0.8,
        status="proposed", review_required=False, supporting_evidence_ids=(ev.id,),
        merge_info={}, breakdown=bd, rule_pack_version="1.0.0", pipeline_version="0.9.0",
    )
    c2 = CandidateMoment(
        id=str(uuid.uuid4()), media_asset_id=mid, detection_run_id=det.id,
        anchor_sec=12.0, requested_start_sec=6.0, requested_end_sec=24.0,
        start_sec=6.0, end_sec=24.0, snap_start_review_required=False, snap_end_review_required=False,
        category="surprise", title="Duplicate clutch", description="d2",
        editorial_score=62.0, score_tier="moderate", evidence_confidence=0.7, evidence_coverage=0.7,
        status="proposed", review_required=False, supporting_evidence_ids=(ev.id,),
        merge_info={}, breakdown=bd, rule_pack_version="1.0.0", pipeline_version="0.9.0",
    )
    c3 = CandidateMoment(
        id=str(uuid.uuid4()), media_asset_id=mid, detection_run_id=det.id,
        anchor_sec=80.0, requested_start_sec=75.0, requested_end_sec=90.0,
        start_sec=75.0, end_sec=90.0, snap_start_review_required=False, snap_end_review_required=False,
        category="other", title="Weak moment", description="d3",
        editorial_score=30.0, score_tier="weak", evidence_confidence=0.5, evidence_coverage=0.6,
        status="proposed", review_required=False, supporting_evidence_ids=(),
        merge_info={}, breakdown=bd, rule_pack_version="1.0.0", pipeline_version="0.9.0",
    )
    app.state.det_repo.persist_results(run_id=det.id, evidence=[ev], candidates=[c1, c2, c3], merged_count=0, processing_duration_sec=0.05, summary={})
    return mid, sha, tx.id, det.id, [c1.id, c2.id, c3.id]


def test_wer_cer_preserves_scripts_and_normalizes_nfc() -> None:
    r_exact = compute_wer_cer("Bhai kya clutch save tha!", "bhai kya clutch save tha")
    assert r_exact["wer"] == 0.0 and r_exact["cer"] == 0.0
    assert r_exact["normalization"]["transliterated"] is False

    r_edit = compute_wer_cer("Bhai kya clutch save tha", "Bhai kya crash save tha")
    assert r_edit["word_edits"] == 1
    assert r_edit["wer"] == 0.2
    assert 0.0 < r_edit["cer"] < 0.3

    # Script mismatch MUST NOT be silently transliterated away!
    r_script = compute_wer_cer("Bhai save", "भाई सेव")
    assert r_script["wer"] == 1.0


def test_one_to_one_matching_context_leadin_and_duplicates() -> None:
    # Candidate is longer (lead-in + reaction) than gold moment [10, 14], so IoU = 4/20 = 0.20,
    # BUT gold_coverage = 1.0 -> context-friendly match MUST succeed without duplicate double-credit!
    cands = [
        {"id": "c1", "start_sec": 5.0, "end_sec": 25.0, "editorial_score": 80.0},
        {"id": "c2", "start_sec": 6.0, "end_sec": 24.0, "editorial_score": 60.0},  # overlapping duplicate!
        {"id": "c3", "start_sec": 70.0, "end_sec": 85.0, "editorial_score": 30.0},
    ]
    golds = [
        {"id": "g1", "start_sec": 10.0, "end_sec": 14.0, "importance_label": "excellent_moment", "is_active": True},
        {"id": "g2", "start_sec": 45.0, "end_sec": 55.0, "importance_label": "good_moment", "is_active": True},
    ]
    m = match_candidates_to_gold(cands, golds, iou_thresholds=(0.15, 0.25, 0.5), min_gold_coverage=0.5)
    assert m["gold_positive_count"] == 2
    assert m["thresholds"]["0.5"]["matched_count"] == 1  # g1 matched via gold_coverage=1.0, g2 unmatched!
    assert m["thresholds"]["0.5"]["recall"] == 0.5
    assert m["thresholds"]["0.5"]["unmatched_gold_ids"] == ["g2"]
    # c2 [6, 24] has higher IoU (4/18=0.222) than c1 [5, 25] (4/20=0.200) at equal gold_coverage=1.0,
    # so strict one-to-one geometric matching assigns g1 to c2 and leaves c1 + c3 unmatched (no double-credit!).
    assert m["thresholds"]["0.5"]["matches"][0]["candidate_id"] == "c2"
    assert set(m["thresholds"]["0.5"]["unmatched_candidate_ids"]) == {"c1", "c3"}

    dups = compute_duplicate_analysis(cands, overlap_iou_threshold=0.3, human_reviews=[{"decision": "REJECT", "rejection_reason": "duplicate_moment"}, {"decision": "ACCEPT"}])
    assert dups["overlapping_cluster_count"] == 1
    assert dups["duplicate_candidate_count"] == 1
    assert dups["human_confirmed_duplicate_rate"] == 0.5


def test_missing_data_returns_none_never_zero() -> None:
    metrics = compute_benchmark_metrics(
        candidates=[],
        gold_annotations=[],
        human_reviews=[],
        rubric_ratings=[],
        transcript_corrections=[],
        source_duration_sec=0.0,
    )
    assert metrics["candidate_selection"]["human_acceptance_rate"] is None
    assert metrics["candidate_selection"]["rejection_rate"] is None
    assert metrics["candidate_selection"]["precision_at_k"]["p@1"] is None
    assert metrics["transcript_evaluation"]["wer"] is None
    assert metrics["transcript_evaluation"]["cer"] is None
    assert metrics["weighted_overall_score"] is None
    assert metrics["sample_reliability"]["statistically_conclusive"] is False
    assert set(metrics["sample_reliability"]["missing_dimensions"]) == {
        "gold_annotations", "candidate_reviews", "rubric_ratings", "transcript_corrections"
    }


def test_end_to_end_evaluation_lifecycle_isolation_freeze_and_api(
    sample_config: AppConfig, temp_app_dir: Path
) -> None:
    app = create_app(sample_config, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    # 1. Seeded profiles & model license registry
    ov = client.get("/api/evaluation/overview").json()
    assert len(ov["profiles"]) == 7
    assert ov["real_media_member_count"] == 0
    assert len(ov["warnings"]) == 1

    models = client.get("/api/evaluation/models").json()["items"]
    names = {m["model_name"] for m in models}
    assert {"qwen3-vl:4b", "nomic-embed-text:latest", "ornith-1.5:9b", "nanbeige/Nanbeige4.3-3B:q4_k_m", "inkling-2-mini:latest", "faster-whisper large-v3-turbo", "silero_vad_v5.onnx"} <= names

    # 2. Client/project isolation check
    c_resp = client.post("/api/clients", json={"display_name": "Iso Client"}).json()
    p_resp = client.post("/api/projects", json={"client_id": c_resp["id"], "name": "Iso Project", "content_type": "gaming"}).json()
    mid, sha, tx_id, det_id, [c1, c2, c3] = _seed_media_and_candidates(app)

    ds = client.post("/api/evaluation/datasets", json={
        "dataset_key": "hinglish_gaming_eval",
        "name": "Synthetic Hinglish Gaming",
        "content_type": "gaming",
        "primary_language": "hinglish",
        "script_profile": "latin_hinglish",
        "client_id": c_resp["id"],
        "project_id": p_resp["id"],
        "is_synthetic": True,
    }).json()
    assert ds["version"] == 1

    # Media not yet attached to project -> MUST be rejected!
    assert client.post(f"/api/evaluation/datasets/{ds['id']}/media", json={"media_asset_id": mid}).status_code == 400
    client.post(f"/api/projects/{p_resp['id']}/media", json={"media_asset_id": mid})
    assert client.post(f"/api/evaluation/datasets/{ds['id']}/media", json={"media_asset_id": mid}).status_code == 201

    # 3. Gold annotation invalid bounds rejected; valid annotation created + edited (versioned history!)
    assert client.post(f"/api/evaluation/datasets/{ds['id']}/annotations", json={"media_asset_id": mid, "start_sec": 15.0, "end_sec": 10.0, "event_category": "funny"}).status_code == 422
    ann = client.post(f"/api/evaluation/datasets/{ds['id']}/annotations", json={
        "media_asset_id": mid, "start_sec": 10.0, "end_sec": 14.0,
        "event_category": "gameplay_achievement", "importance_label": "excellent_moment",
        "event_description": "Clutch save", "reaction_required": True,
    }).json()
    ann_v2 = client.patch(f"/api/evaluation/datasets/{ds['id']}/annotations/{ann['id']}", json={"end_sec": 15.0, "notes": "Extended reaction."}).json()
    assert ann_v2["annotation_version"] == 2 and ann_v2["supersedes_id"] == ann["id"]
    assert len(client.get(f"/api/evaluation/annotations/{ann['id']}/history").json()["items"]) == 2

    # 4. Blind candidate review + rejection reason + independent rubric ratings
    r1 = client.post(f"/api/evaluation/datasets/{ds['id']}/reviews", json={
        "candidate_id": c1, "blind_mode": True, "decision": "ACCEPT", "review_duration_sec": 12.5,
        "rubric_ratings": [{"dimension_group": "moment_quality", "dimension_key": "interest", "rating": 5}],
    }).json()
    assert r1["initial_human_decision"] == "ACCEPT" and r1["revealed_score_at"] is None
    client.post(f"/api/evaluation/datasets/{ds['id']}/reviews", json={"candidate_id": c2, "blind_mode": False, "decision": "REJECT", "rejection_reason": "duplicate_moment"})
    client.post(f"/api/evaluation/datasets/{ds['id']}/reviews", json={"candidate_id": c3, "blind_mode": False, "decision": "REJECT", "rejection_reason": "not_interesting"})

    # 5. Transcript correction (canonical transcript remains untouched!)
    client.post(f"/api/evaluation/datasets/{ds['id']}/transcript-corrections", json={
        "transcription_id": tx_id, "original_text": "Bhai kya clutch save tha", "corrected_text": "Bhai kya clutch save tha",
        "original_script": "latin", "corrected_script": "latin_hinglish",
    })

    # 6. Run immutable reproducible benchmark -> freezes dataset!
    b1 = client.post(f"/api/evaluation/datasets/{ds['id']}/benchmarks", json={"detection_run_id": det_id, "freeze_dataset": True}).json()
    assert b1["source_hashes"][mid] == sha
    assert b1["metrics"]["candidate_selection"]["human_acceptance_rate"] == round(1 / 3, 4)
    assert b1["metrics"]["candidate_selection"]["precision_at_k"]["p@1"] == 1.0
    assert b1["metrics"]["weighted_overall_score"] is None
    assert b1["metrics"]["transcript_evaluation"]["wer"] == 0.0

    # Frozen dataset refuses mutation (409)!
    assert client.post(f"/api/evaluation/datasets/{ds['id']}/annotations", json={
        "media_asset_id": mid, "start_sec": 1.0, "end_sec": 3.0, "event_category": "other"
    }).status_code == 409

    # Clone v2 allows further annotation; compare & safe metadata-only export work!
    ds2 = client.post(f"/api/evaluation/datasets/{ds['id']}/clone").json()
    assert ds2["version"] == 2 and ds2["status"] == DatasetStatus.DRAFT.value
    b2 = client.post(f"/api/evaluation/datasets/{ds2['id']}/benchmarks", json={"detection_run_id": det_id, "freeze_dataset": False}).json()
    cmp_res = client.get(f"/api/evaluation/benchmarks/compare?run_a={b1['id']}&run_b={b2['id']}").json()
    assert cmp_res["same_source_hashes"] is True
    exp = client.get(f"/api/evaluation/benchmarks/{b1['id']}/export").json()
    assert exp["includes_media_bytes"] is False
