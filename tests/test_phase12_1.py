"""Phase 12.1 regression tests: short frame aliases, podcast_interview rule pack,
zero-duration Whisper edge hardening & OBS environment diagnostics."""

from __future__ import annotations

import json
import uuid

from app.acquisition.obs_adapter import probe_obs_environment
from app.config import ScoringSection
from app.detection.evidence import EvidenceLayer, EvidenceType, QualityState, SourceModality, make_evidence
from app.detection.rules import load_rule_pack, match_segments_against_pack
from app.detection.scoring import compute_score_breakdown
from app.transcription.validation import SegmentTiming, WordTiming, validate_transcript_data
from app.vision.editorial import resolve_frame_aliases_and_validate_claims
from app.vision.prompts import build_frame_aliases, build_vision_analysis_prompt
from app.vision.schemas import SampledFrame, VisualAnalysisOutput


def _frame(idx: int, ts: float) -> SampledFrame:
    return SampledFrame(
        id=str(uuid.uuid4()),
        frame_index=idx,
        timestamp_sec=ts,
        sampling_reason="event_interval",
        width=640,
        height=360,
        size_bytes=5000,
        sha256=f"{idx:064d}",
    )


def _sample_output(claim_fids: list[str], claim_ts: list[float], *, ev_fids: list[str] | None = None) -> VisualAnalysisOutput:
    return VisualAnalysisOutput.model_validate({
        "scene_understanding": {"primary_scene_type": "speaker_interview", "secondary_scene_types": [], "summary": "Studio chat", "confidence_category": "high"},
        "event_verification": {
            "status": "SUPPORTED", "basis_explanation": "Speaker gesturing",
            "supporting_frame_ids": ev_fids if ev_fids is not None else claim_fids,
            "relevant_timestamps_sec": claim_ts, "confidence_category": "high",
            "standalone_understandable": True, "misleading_or_incomplete": False,
        },
        "reaction_analysis": {"person_visible": True, "visible_reaction_present": True, "reaction_within_window": True, "more_context_needed": "none", "explanation": "Clear"},
        "gameplay_context": None,
        "editorial_quality": {"subject_out_of_frame": False, "important_content_cropped": False, "excessive_obstruction": False, "unclear_subject": False, "important_text_unreadable": False, "facecam_missing_when_required": None, "caption_obstruction_risk": "low", "vertical_edit_suitability": "suitable", "suggested_editor_notes": []},
        "claims": [{
            "task_type": "event_verification", "epistemic_layer": "directly_visible",
            "claim": "Speaker sits near mic.", "supporting_frame_ids": claim_fids,
            "relevant_timestamps_sec": claim_ts, "confidence_category": "high",
            "explanation": "Visible.", "limitations": "",
        }],
        "overall_limitations": "",
    })


def test_short_frame_aliases_resolve_uuids_and_reject_unknown_or_bad_ts() -> None:
    frames = [_frame(0, 10.0), _frame(1, 15.0), _frame(2, 20.0)]
    a2f, f2a = build_frame_aliases(frames)
    assert list(a2f.keys()) == ["F0", "F1", "F2"]
    sys_p, user_p = build_vision_analysis_prompt(
        content_type="podcast", candidate_category="important_qa", start_sec=10.0, end_sec=20.0,
        frames=frames, transcript_window="test", evidence_summaries=[], frame_id_to_alias=f2a,
    )
    assert "F0" in user_p and "F2" in user_p
    assert frames[0].id not in user_p  # ZERO 36-char UUIDs leaked into prompt!
    assert "short frame_id aliases" in sys_p

    # Valid aliases with duplicate F0 -> deduped cleanly & resolved to real internal UUIDs!
    out_ok = _sample_output(["F0", "F0", "F2"], [10.0, 20.0])
    resolved, rows, unsup, stats = resolve_frame_aliases_and_validate_claims(out_ok, alias_to_frame=a2f)
    assert unsup == 0
    assert stats["duplicate_alias_dropped"] == 2
    assert rows[0]["supporting_frame_ids"] == [frames[0].id, frames[2].id]
    assert resolved.event_verification.supporting_frame_ids == [frames[0].id, frames[2].id]
    assert "F0" not in json.dumps(resolved.model_dump())

    # Unknown alias F99 -> rejected & flagged unverified!
    out_bad = _sample_output(["F99"], [10.0])
    _r2, rows2, unsup2, stats2 = resolve_frame_aliases_and_validate_claims(out_bad, alias_to_frame=a2f)
    assert unsup2 == 1 and rows2[0]["verified_refs"] is False and stats2["rejected_alias_count"] >= 1

    # Wrong timestamp (50.0 vs frame F0=10.0) -> rejected!
    out_ts = _sample_output(["F0"], [50.0])
    _r3, rows3, unsup3, _s3 = resolve_frame_aliases_and_validate_claims(out_ts, alias_to_frame=a2f)
    assert unsup3 == 1 and rows3[0]["verified_refs"] is False and rows3[0]["rejected_timestamps"] == [50.0]

    # Missing frame refs on directly_visible claim -> unverified!
    out_empty = _sample_output([], [])
    _r4, rows4, unsup4, _s4 = resolve_frame_aliases_and_validate_claims(out_empty, alias_to_frame=a2f)
    assert unsup4 == 1 and rows4[0]["verified_refs"] is False


def test_podcast_interview_rule_pack_triggers_and_false_positive_controls() -> None:
    pack = load_rule_pack("podcast_interview")
    assert pack.pack.pack_id == "podcast_interview"
    assert len(pack.pack.rules) == 10

    cases = [
        ("s1", "Here is what you can do step by step each morning.", "practical_actionable_advice", True),
        ("s2", "It is counterintuitive because the opposite is true in practice.", "counterintuitive_explanation", True),
        ("s3", "That is a big misconception that people misunderstand.", "misconception_clarification", True),
        ("s4", "That's a great question and the answer is that habits compound.", "important_qa", True),
        ("s5", "the the the um yeah uh okay right so anyway", None, False),  # Irrelevant filler
        ("s6", "sleep sleep sleep coffee coffee coffee water water", None, False),  # Repetition alone
        ("s7", "The chair is brown and the wall is painted grey.", None, False),  # Calm plain statement
        ("s8", "If you remember one thing, the bottom line is consistency.", "strong_conclusion", True),
        ("s9", "There is no misconception here and nothing counterintuitive.", None, False),  # Negated exclusion!
    ]
    for sid, text, expected_cat, should_match in cases:
        seg = {"id": sid, "start_sec": 0.0, "end_sec": 10.0, "text": text}
        matches = match_segments_against_pack([seg], pack)
        active = [m for m in matches if not m.excluded]
        if should_match:
            assert any(m.category == expected_cat for m in active), f"Expected {expected_cat} for {text!r}, got {active}"
        else:
            assert len(active) == 0, f"Unexpected false positive for {text!r}: {active}"


def test_zero_duration_whisper_edge_anomaly_tolerance_and_fatal_rejection() -> None:
    # 1. Realistic 2/1000 = 0.2% isolated zero-duration edge words -> status='ok' WITH warnings preserved!
    words_ok = []
    for i in range(1000):
        s = float(i) * 0.5
        e = s if i in (400, 999) else s + 0.4
        words_ok.append(WordTiming(i, f"w{i}", s, e, 0.96))
    rep = validate_transcript_data(
        segments=[SegmentTiming(0, 0, 0.0, 500.0, "clean speech", -0.1, 0.01, tuple(words_ok))],
        source_duration_sec=500.0,
    )
    assert rep.status == "ok"
    assert rep.timestamp_integrity_status == "minor_edge_anomalies"
    assert rep.edge_anomaly_count == 2
    assert rep.fatal_invalid_word_count == 0
    assert rep.total_word_count == 1000
    assert any("edge_anomaly" in msg and "preserved verbatim" in msg for msg in rep.issues)

    # Confirm scoring does NOT collapse confidence when validation_status == 'ok'!
    ev = make_evidence(
        media_asset_id="m1", detection_run_id="r1",
        evidence_type=EvidenceType.TRANSCRIPT_EVENT_CUE, source_modality=SourceModality.TRANSCRIPT,
        layer=EvidenceLayer.RAW_OBSERVATION, source_record_ids=("s1",), start_sec=10.0, end_sec=15.0,
        raw_measurement={"matched_phrase": "step by step"}, normalized_value=0.7,
        detection_method="rule", rule_id="pod_actionable_01", quality_state=QualityState.VERIFIED,
    )
    bd = compute_score_breakdown(
        evidence=[ev], scoring_cfg=ScoringSection(), audio_available=True, transcript_available=True,
        vad_available=True, audio_track_kind="mixed", transcript_validation_status=rep.status,
        word_timestamp_ratio=1.0, mean_word_probability=0.97, has_pre_context=True, has_post_context=True, duration_sec=30.0,
    )
    assert bd.confidence > 0.65
    assert "transcript_validation_review_required" not in bd.penalties

    # 2. Excessive zero-duration rate (2/10 = 20% > 0.5%) -> strict review_required!
    words_many = [WordTiming(i, f"w{i}", float(i), float(i) if i in (2, 7) else float(i) + 0.4, 0.9) for i in range(10)]
    rep_bad = validate_transcript_data(
        segments=[SegmentTiming(0, 0, 0.0, 12.0, "corrupt timing", -0.1, 0.01, tuple(words_many))],
        source_duration_sec=12.0,
    )
    assert rep_bad.status == "review_required"
    assert rep_bad.timestamp_integrity_status == "review_required"

    # 3. Single negative-duration word (end < start) -> ALWAYS review_required!
    rep_neg = validate_transcript_data(
        segments=[SegmentTiming(0, 0, 0.0, 10.0, "bad order", -0.1, 0.01, (WordTiming(0, "bad", 2.0, 1.5, 0.9),))],
        source_duration_sec=10.0,
    )
    assert rep_neg.status == "review_required" and rep_neg.fatal_invalid_word_count == 1


def test_obs_environment_diagnostics_safe_no_password_leak() -> None:
    env = probe_obs_environment()
    assert "password" not in json.dumps({k: v for k, v in env.items() if k != "env_password_set"}).lower()
    assert isinstance(env["installed"], bool)
    assert isinstance(env["running"], bool)
    assert isinstance(env["websocket_port"], int)
