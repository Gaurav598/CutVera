"""Unit tests for Phase 4 evidence, audio features, baseline, rule packs, candidates & scoring."""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np
import pytest

from app.config import AppConfig
from app.detection.audio_features import AdaptiveAudioBaseline, extract_audio_features
from app.detection.candidates import detect_candidates
from app.detection.evidence import (
    EvidenceLayer,
    EvidenceType,
    QualityState,
    SourceModality,
    make_evidence,
)
from app.detection.rules import (
    RulePackError,
    detect_repeated_phrases,
    list_loaded_rule_packs,
    load_rule_pack,
    match_segments_against_pack,
)
from app.detection.scoring import compute_score_breakdown
from app.transcription.pause_analysis import TimeInterval


def _write_wav(path: Path, samples: np.ndarray, sr: int = 16000) -> Path:
    pcm = np.clip(samples * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def test_evidence_contract_and_layer_separation() -> None:
    ev = make_evidence(
        media_asset_id="m1",
        detection_run_id="r1",
        evidence_type=EvidenceType.TRANSCRIPT_EVENT_CUE,
        source_modality=SourceModality.TRANSCRIPT,
        layer=EvidenceLayer.RAW_OBSERVATION,
        source_record_ids=["seg-1"],
        start_sec=10.0,
        end_sec=12.0,
        raw_measurement={"phrase": "no way"},
        normalized_value=0.75,
        detection_method="rule_pack:general@1.0.0",
        rule_id="gen_surprise_01",
    )
    assert ev.is_deterministic is True
    assert ev.correlation_group == "transcript_cue"

    # Editorial recommendations must NEVER be stored inside candidate_evidence.
    with pytest.raises(ValueError, match="candidate_moments"):
        make_evidence(
            media_asset_id="m1",
            detection_run_id="r1",
            evidence_type=EvidenceType.CONTEXTUAL_SEQUENCE,
            source_modality=SourceModality.ADVISORY_LLM,
            layer=EvidenceLayer.EDITORIAL_RECOMMENDATION,
            source_record_ids=[],
            start_sec=0.0,
            end_sec=1.0,
            raw_measurement={},
            normalized_value=None,
            detection_method="bad",
        )


def test_adaptive_baseline_warmup_silence_exclusion_and_spike_resistance() -> None:
    base = AdaptiveAudioBaseline(warmup_sec=2.0, hop_sec=0.25, db_delta_min=6.0, z_threshold=2.0)
    # Silence never shifts baseline or triggers anomaly.
    anom, _, _, _ = base.observe(rms=0.0001, dbfs=-80.0, vad_speech_ratio=0.0)
    assert anom is False
    assert base.warmup_completed is False

    # Warm-up on steady speech (-22 dBFS).
    for _ in range(8):
        anom, _, _, _ = base.observe(rms=0.08, dbfs=-22.0, vad_speech_ratio=0.9)
        assert anom is False
    assert base.warmup_completed is True
    center_before, _ = base.current_stats()

    # Loud spike triggers anomaly WITHOUT permanently dragging baseline up!
    anom, _, delta, rz = base.observe(rms=0.6, dbfs=-4.4, vad_speech_ratio=0.9)
    assert anom is True
    assert delta >= 15.0 and rz >= 2.0
    center_after, _ = base.current_stats()
    assert center_before is not None and center_after is not None
    assert abs(center_after - center_before) < 0.5

    base.reset()
    assert base.warmup_completed is False


def test_streaming_audio_features_detects_sustained_burst_and_rejects_pop(tmp_path: Path) -> None:
    sr = 16000
    t = np.linspace(0, 18.0, 18 * sr, endpoint=False, dtype=np.float32)
    sig = 0.06 * np.sin(2 * np.pi * 220 * t)
    # Sustained loud burst (12.0 - 14.0s)
    sig[12 * sr : 14 * sr] = 0.65 * np.sin(2 * np.pi * 220 * t[12 * sr : 14 * sr])
    # Tiny 1-sample click/pop (16.5s) -> rejected by min_anomaly_windows=2
    sig[int(16.5 * sr)] = 0.99
    wav = _write_wav(tmp_path / "tone.wav", sig, sr)
    vad = [TimeInterval(0.0, 18.0)]
    feat = extract_audio_features(
        wav,
        vad_regions=vad,
        baseline=AdaptiveAudioBaseline(warmup_sec=6.0, hop_sec=0.25, db_delta_min=6.0),
        track_kind="mixed",
    )
    assert len(feat.anomalies) == 1
    assert 11.5 <= feat.anomalies[0].start_sec <= 12.5
    assert feat.anomalies[0].track_kind == "mixed"


def test_rule_packs_unicode_hinglish_devanagari_exclusions_and_immutability() -> None:
    packs = list_loaded_rule_packs()
    ids = {p.pack.pack_id for p in packs}
    assert {"general", "gta_vi"} <= ids

    gta = load_rule_pack("gta_vi")
    assert any("ZERO visual recognition" in lim for lim in gta.pack.limitations)

    raw_text = "Bhai yeh kya tha! गाड़ी ठुक गई in the car!"
    segs = [
        {"id": "s1", "start_sec": 1.0, "end_sec": 4.0, "text": raw_text},
        {"id": "s2", "start_sec": 5.0, "end_sec": 7.0, "text": "Just kidding, no way we do that in theory."},  # excluded!
        {"id": "s3", "start_sec": 8.0, "end_sec": 10.0, "text": "He came out of nowhere in the trailer."},  # excluded!
    ]
    matches = match_segments_against_pack(segs, gta, detected_language="hi")
    # Canonical transcript untouched.
    assert segs[0]["text"] == raw_text
    rule_ids = {m.rule_id for m in matches}
    assert "gta_surprise_01" in rule_ids
    assert "gta_failure_01" in rule_ids
    assert all(m.segment_id == "s1" for m in matches)

    # Repeated phrases
    reps = detect_repeated_phrases(
        [{"id": "r1", "start_sec": 0.0, "end_sec": 4.0, "text": "run run run right now"}]
    )
    assert reps and reps[0]["token"] == "run" and reps[0]["repeat_count"] == 3

    with pytest.raises(RulePackError):
        load_rule_pack("../../escape")


def test_scoring_anti_inflation_caps_missing_modality_and_separation() -> None:
    cfg = AppConfig().scoring

    # 1. Single weak cue match CANNOT score Strong/Excellent.
    weak = make_evidence(
        media_asset_id="m", detection_run_id="r",
        evidence_type=EvidenceType.TRANSCRIPT_EVENT_CUE,
        source_modality=SourceModality.TRANSCRIPT,
        layer=EvidenceLayer.RAW_OBSERVATION,
        source_record_ids=["s1"], start_sec=10.0, end_sec=11.0,
        raw_measurement={}, normalized_value=0.35, detection_method="rule",
        metadata={"is_weak": True},
    )
    bd_weak = compute_score_breakdown(
        evidence=[weak], scoring_cfg=cfg,
        audio_available=True, transcript_available=True, vad_available=True,
        audio_track_kind="mic_only", transcript_validation_status="ok",
        word_timestamp_ratio=1.0, mean_word_probability=0.95,
        has_pre_context=True, has_post_context=True, duration_sec=20.0,
    )
    assert bd_weak.total_score <= cfg.single_weak_cue_cap
    assert bd_weak.tier not in {"strong", "excellent"}

    # 2. Loud audio spike ONLY without semantic cue capped <= 48.
    loud = make_evidence(
        media_asset_id="m", detection_run_id="r",
        evidence_type=EvidenceType.AUDIO_INTENSITY_ANOMALY,
        source_modality=SourceModality.AUDIO_SIGNAL,
        layer=EvidenceLayer.RAW_OBSERVATION,
        source_record_ids=["w1"], start_sec=10.0, end_sec=12.0,
        raw_measurement={}, normalized_value=1.0, detection_method="audio",
        quality_state=QualityState.UNCERTAIN_MIXED_TRACK,
    )
    bd_loud = compute_score_breakdown(
        evidence=[loud], scoring_cfg=cfg,
        audio_available=True, transcript_available=True, vad_available=True,
        audio_track_kind="mixed", transcript_validation_status="ok",
        word_timestamp_ratio=1.0, mean_word_probability=0.95,
        has_pre_context=True, has_post_context=True, duration_sec=20.0,
    )
    assert bd_loud.total_score <= 48.0
    assert any("mixed_audio_track_penalty" in p for p in bd_loud.penalties)

    # 3. Missing modalities lower coverage cleanly (never positive).
    bd_missing = compute_score_breakdown(
        evidence=[weak], scoring_cfg=cfg,
        audio_available=False, transcript_available=False, vad_available=False,
        audio_track_kind="unknown", transcript_validation_status="ok",
        word_timestamp_ratio=0.0, mean_word_probability=None,
        has_pre_context=False, has_post_context=False, duration_sec=5.0,
    )
    assert bd_missing.coverage < 0.5
    assert bd_missing.total_score < bd_weak.total_score
    assert "editorial_suitability_only" in bd_missing.disclaimer


def test_candidate_merging_preserves_evidence_and_keeps_distinct_events_separate() -> None:
    cfg = AppConfig()
    pack = load_rule_pack("gta_vi")
    segs = [
        {"id": "s1", "start_sec": 5.0, "end_sec": 12.0, "text": "Driving peacefully down the avenue."},
        # Overlapping same event at 20-25s
        {"id": "s2", "start_sec": 20.0, "end_sec": 22.0, "text": "No way!"},
        {"id": "s3", "start_sec": 22.5, "end_sec": 25.0, "text": "Are you kidding me! Mission failed!"},
        # Well-separated distinct event at 65s
        {"id": "s4", "start_sec": 65.0, "end_sec": 69.0, "text": "Heist complete! Clean getaway!"},
    ]
    out = detect_candidates(
        media_asset_id="m1",
        detection_run_id="r1",
        duration_sec=90.0,
        segments=segs,
        words=[],
        vad_regions=[{"start_sec": 5.0, "end_sec": 12.0}, {"start_sec": 20.0, "end_sec": 25.0}, {"start_sec": 65.0, "end_sec": 69.0}],
        audio_features=None,
        rule_pack=pack,
        detection_cfg=cfg.detection,
        scoring_cfg=cfg.scoring,
        pause_cfg=cfg.pause,
        detected_language="en",
        tx_validation_status="ok",
        tx_script_review_required=False,
        pipeline_version=cfg.app.version,
    )
    assert out.merged_count >= 1
    assert len(out.candidates) == 2
    assert all(len(c.supporting_evidence_ids) >= 1 for c in out.candidates)
    # Distinct events kept separate (anchors > 35s apart).
    anchors = sorted(c.anchor_sec for c in out.candidates)
    assert anchors[1] - anchors[0] > 35.0
