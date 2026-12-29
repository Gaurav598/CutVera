"""Deterministic L1 evidence derivation, candidate windowing, merging & dedup engine."""

from __future__ import annotations

import math
import statistics
import uuid
from dataclasses import dataclass, field
from typing import Any, Sequence

from app.config import DetectionSection, PauseSection, ScoringSection
from app.detection.audio_features import AUDIO_FEATURES_VERSION, AudioFeatureSummary
from app.detection.evidence import (
    INDEPENDENT_FAMILIES,
    EvidenceLayer,
    EvidenceRecord,
    EvidenceType,
    QualityState,
    SourceModality,
    make_evidence,
    utc_now_iso,
)
from app.detection.rules import (
    LoadedRulePack,
    detect_repeated_phrases,
    match_segments_against_pack,
)
from app.detection.scoring import ScoreBreakdown, compute_score_breakdown
from app.transcription.pause_analysis import TimeInterval, snap_boundary


@dataclass(frozen=True)
class CandidateMoment:
    id: str
    media_asset_id: str
    detection_run_id: str
    anchor_sec: float
    requested_start_sec: float
    requested_end_sec: float
    start_sec: float
    end_sec: float
    snap_start_review_required: bool
    snap_end_review_required: bool
    category: str
    title: str
    description: str
    editorial_score: float
    score_tier: str
    evidence_confidence: float
    evidence_coverage: float
    status: str  # "proposed" | "review_required" | "approved" | "rejected" | "merged"
    review_required: bool
    supporting_evidence_ids: tuple[str, ...]
    merge_info: dict[str, Any]
    breakdown: ScoreBreakdown
    rule_pack_version: str
    pipeline_version: str
    ai_advisory: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class DetectionOutput:
    evidence: list[EvidenceRecord]
    candidates: list[CandidateMoment]
    merged_count: int
    dropped_by_density_cap: int
    summary: dict[str, Any]


def _interval_iou(a_s: float, a_e: float, b_s: float, b_e: float) -> float:
    inter = max(0.0, min(a_e, b_e) - max(a_s, b_s))
    if inter <= 0.0:
        return 0.0
    union = max(a_e, b_e) - min(a_s, b_s)
    return inter / union if union > 0.0 else 0.0


def _transcript_quality_state(
    tx_validation_status: str,
    mean_word_prob: float | None,
    script_review_required: bool,
) -> QualityState:
    if script_review_required:
        return QualityState.SCRIPT_REVIEW_REQUIRED
    if tx_validation_status != "ok" or (mean_word_prob is not None and mean_word_prob < 0.55):
        return QualityState.LOW_TRANSCRIPT_QUALITY
    return QualityState.VERIFIED


def _derive_evidence(
    *,
    media_asset_id: str,
    detection_run_id: str,
    segments: Sequence[dict[str, Any]],
    words: Sequence[dict[str, Any]],
    vad_regions: Sequence[dict[str, Any]],
    audio_features: AudioFeatureSummary | None,
    rule_pack: LoadedRulePack,
    detection_cfg: DetectionSection,
    detected_language: str,
    tx_validation_status: str,
    tx_script_review_required: bool,
) -> tuple[list[EvidenceRecord], dict[str, Any]]:
    evidence: list[EvidenceRecord] = []

    # Transcript quality metadata
    probs = [float(w["probability"]) for w in words if w.get("probability") is not None]
    mean_word_prob = round(sum(probs) / len(probs), 4) if probs else None
    ts_present = sum(1 for w in words if w.get("start_sec") is not None and w.get("end_sec") is not None)
    word_ts_ratio = (ts_present / len(words)) if words else (1.0 if segments else 0.0)
    tx_qstate = _transcript_quality_state(tx_validation_status, mean_word_prob, tx_script_review_required)

    # A. Audio intensity anomaly (relative to adaptive rolling baseline)
    track_kind = audio_features.track_kind if audio_features else ("mic_only" if detection_cfg.track_is_mic_only else "mixed")
    if audio_features is not None:
        audio_qstate = (
            QualityState.VERIFIED if audio_features.track_kind == "mic_only" else QualityState.UNCERTAIN_MIXED_TRACK
        )
        for anom in audio_features.anomalies:
            norm_db = min(
                1.0,
                max(
                    0.0,
                    (anom.delta_db - detection_cfg.baseline_db_delta_min)
                    / max(1.0, detection_cfg.baseline_db_delta_max - detection_cfg.baseline_db_delta_min),
                ),
            )
            evidence.append(
                make_evidence(
                    media_asset_id=media_asset_id,
                    detection_run_id=detection_run_id,
                    evidence_type=EvidenceType.AUDIO_INTENSITY_ANOMALY,
                    source_modality=SourceModality.AUDIO_SIGNAL,
                    layer=EvidenceLayer.RAW_OBSERVATION,
                    source_record_ids=[f"win:{i}" for i in anom.window_indices[:12]],
                    start_sec=anom.start_sec,
                    end_sec=anom.end_sec,
                    raw_measurement={
                        "peak_dbfs": anom.peak_dbfs,
                        "mean_dbfs": anom.mean_dbfs,
                        "baseline_dbfs": anom.baseline_dbfs,
                        "delta_db": anom.delta_db,
                        "robust_z": anom.robust_z,
                        "peak_amplitude": anom.peak_amplitude,
                        "vad_speech_ratio": anom.vad_speech_ratio,
                        "track_kind": anom.track_kind,
                    },
                    normalized_value=round(0.35 + 0.65 * norm_db, 4),
                    detection_method=f"adaptive_baseline_v{AUDIO_FEATURES_VERSION}",
                    rule_id="audio_intensity_relative",
                    quality_state=audio_qstate,
                    metadata={"note": "Relative acoustic change only; not emotion or creator reaction proof."},
                )
            )

    # B. Vocal activity change (long silence -> sudden sustained speech onset via VAD)
    vad_sorted = sorted(
        (r for r in vad_regions if float(r["end_sec"]) > float(r["start_sec"])),
        key=lambda x: float(x["start_sec"]),
    )
    if len(vad_sorted) >= 2:
        prev_end = float(vad_sorted[0]["end_sec"])
        for reg in vad_sorted[1:]:
            s = float(reg["start_sec"])
            e = float(reg["end_sec"])
            gap = s - prev_end
            dur = e - s
            if gap >= 2.0 and dur >= 1.2:
                norm_act = min(1.0, (min(gap, 10.0) / 10.0) * 0.6 + (min(dur, 6.0) / 6.0) * 0.4)
                evidence.append(
                    make_evidence(
                        media_asset_id=media_asset_id,
                        detection_run_id=detection_run_id,
                        evidence_type=EvidenceType.VOCAL_ACTIVITY_CHANGE,
                        source_modality=SourceModality.VAD,
                        layer=EvidenceLayer.DERIVED_FEATURE,
                        source_record_ids=[str(reg.get("id", f"vad:{s:.2f}"))],
                        start_sec=s,
                        end_sec=e,
                        raw_measurement={"preceding_silence_sec": round(gap, 3), "speech_dur_sec": round(dur, 3)},
                        normalized_value=round(norm_act, 4),
                        detection_method="silero_vad_silence_to_speech",
                        rule_id="vad_activity_resume",
                        quality_state=QualityState.VERIFIED if track_kind == "mic_only" else QualityState.UNCERTAIN_MIXED_TRACK,
                    )
                )
            prev_end = max(prev_end, e)

    # C & G. Speech density change & speech bursts (computed from word timestamps when present)
    timed_words = [
        (float(w["start_sec"]), float(w["end_sec"]), str(w.get("id", "")))
        for w in words
        if w.get("start_sec") is not None and w.get("end_sec") is not None and float(w["end_sec"]) > float(w["start_sec"])
    ]
    if timed_words:
        win = detection_cfg.speech_density_window_sec
        max_t = max(tw[1] for tw in timed_words)
        bucket_step = max(2.0, win / 2.0)
        buckets: list[tuple[float, float, int, list[str]]] = []
        t = 0.0
        while t < max_t:
            end_t = t + win
            hits = [tw for tw in timed_words if tw[0] < end_t and tw[1] > t]
            buckets.append((t, end_t, len(hits), [h[2] for h in hits[:10]]))
            t += bucket_step

        rates = [cnt / win for _, _, cnt, _ in buckets if cnt > 0]
        if len(rates) >= 3:
            med_rate = statistics.median(rates)
            mad_rate = max(0.35, 1.4826 * statistics.median([abs(r - med_rate) for r in rates]))
            for bs, be, cnt, w_ids in buckets:
                rate = cnt / win
                z = (rate - med_rate) / mad_rate
                if cnt >= 10 and z >= detection_cfg.speech_density_z_threshold:
                    evidence.append(
                        make_evidence(
                            media_asset_id=media_asset_id,
                            detection_run_id=detection_run_id,
                            evidence_type=EvidenceType.SPEECH_DENSITY_CHANGE,
                            source_modality=SourceModality.TRANSCRIPT,
                            layer=EvidenceLayer.DERIVED_FEATURE,
                            source_record_ids=w_ids,
                            start_sec=bs,
                            end_sec=be,
                            raw_measurement={"words_per_sec": round(rate, 3), "baseline_wps": round(med_rate, 3), "robust_z": round(z, 3), "word_count": cnt},
                            normalized_value=round(min(1.0, max(0.25, z / 4.0)), 4),
                            detection_method="rolling_word_rate_robust_z",
                            rule_id="speech_density_spike",
                            quality_state=tx_qstate,
                        )
                    )

        # Short dense speech bursts (rapid >= 7 words within <= 2.5s window)
        i = 0
        while i < len(timed_words):
            j = i
            while j < len(timed_words) and (timed_words[j][1] - timed_words[i][0]) <= 2.5:
                j += 1
            burst_cnt = j - i
            span = max(0.5, timed_words[j - 1][1] - timed_words[i][0])
            wps = burst_cnt / span
            if burst_cnt >= 7 and wps >= 3.6:
                evidence.append(
                    make_evidence(
                        media_asset_id=media_asset_id,
                        detection_run_id=detection_run_id,
                        evidence_type=EvidenceType.SPEECH_BURST,
                        source_modality=SourceModality.TRANSCRIPT,
                        layer=EvidenceLayer.DERIVED_FEATURE,
                        source_record_ids=[tw[2] for tw in timed_words[i:j][:10]],
                        start_sec=timed_words[i][0],
                        end_sec=timed_words[j - 1][1],
                        raw_measurement={"word_count": burst_cnt, "span_sec": round(span, 3), "words_per_sec": round(wps, 3)},
                        normalized_value=round(min(1.0, max(0.3, (wps - 3.0) / 3.0)), 4),
                        detection_method="rapid_speech_burst_window",
                        rule_id="speech_burst",
                        quality_state=tx_qstate,
                    )
                )
                i = j
            else:
                i += 1

    # E. Transcript event cue matches (from pluggable rule pack)
    cue_matches = match_segments_against_pack(
        segments, rule_pack, detected_language=detected_language
    )
    for cm in cue_matches:
        seg_q = tx_qstate
        # Also mark script review if segment flags require review.
        seg_match = next((s for s in segments if str(s.get("id")) == cm.segment_id), None)
        if seg_match and (seg_match.get("script_flags") or {}).get("review_required"):
            seg_q = QualityState.SCRIPT_REVIEW_REQUIRED
        evidence.append(
            make_evidence(
                media_asset_id=media_asset_id,
                detection_run_id=detection_run_id,
                evidence_type=EvidenceType.TRANSCRIPT_EVENT_CUE,
                source_modality=SourceModality.TRANSCRIPT,
                layer=EvidenceLayer.RAW_OBSERVATION,
                source_record_ids=[cm.segment_id] if cm.segment_id else [],
                start_sec=cm.start_sec,
                end_sec=cm.end_sec,
                raw_measurement={
                    "category": cm.category,
                    "matched_phrase": cm.phrase,
                    "match_count": cm.match_count,
                    "rule_weight": cm.weight,
                    "transcript_excerpt": cm.matched_text,
                },
                normalized_value=round(cm.weight, 4),
                detection_method=f"rule_pack:{rule_pack.pack.pack_id}@{rule_pack.pack.version}",
                rule_id=cm.rule_id,
                quality_state=seg_q,
                metadata={"is_weak": cm.is_weak, "category": cm.category},
            )
        )

    # F. Repeated phrase / verbal emphasis
    for rep in detect_repeated_phrases(segments):
        norm_rep = min(1.0, 0.35 + (rep["repeat_count"] - 3) * 0.18)
        evidence.append(
            make_evidence(
                media_asset_id=media_asset_id,
                detection_run_id=detection_run_id,
                evidence_type=EvidenceType.REPEATED_PHRASE_EMPHASIS,
                source_modality=SourceModality.TRANSCRIPT,
                layer=EvidenceLayer.DERIVED_FEATURE,
                source_record_ids=rep["segment_ids"],
                start_sec=rep["start_sec"],
                end_sec=rep["end_sec"],
                raw_measurement={"token": rep["token"], "repeat_count": rep["repeat_count"]},
                normalized_value=round(norm_rep, 4),
                detection_method="windowed_token_repetition",
                rule_id="repeated_phrase_emphasis",
                quality_state=tx_qstate,
                metadata={"category": "repeated_emphasis"},
            )
        )

    # D. Speech/reaction pattern (explicit exclamation/question punctuation OR cue followed rapidly by acoustic/burst shift)
    base_evidence_snapshot = list(evidence)
    for ev in base_evidence_snapshot:
        if ev.evidence_type != EvidenceType.TRANSCRIPT_EVENT_CUE:
            continue
        near_audio = [
            a for a in base_evidence_snapshot
            if a.evidence_type in {EvidenceType.AUDIO_INTENSITY_ANOMALY, EvidenceType.SPEECH_BURST}
            and max(a.start_sec, ev.start_sec) <= min(a.end_sec, ev.end_sec) + 3.0
        ]
        excerpt = str(ev.raw_measurement.get("transcript_excerpt") or "")
        has_emph_punct = "!" in excerpt or "?!" in excerpt or "??" in excerpt
        if near_audio or has_emph_punct:
            refs = [ev.id] + [a.id for a in near_audio[:3]]
            norm_react = 0.78 if near_audio else 0.45
            evidence.append(
                make_evidence(
                    media_asset_id=media_asset_id,
                    detection_run_id=detection_run_id,
                    evidence_type=EvidenceType.SPEECH_REACTION_PATTERN,
                    source_modality=SourceModality.MULTI_MODAL if near_audio else SourceModality.TRANSCRIPT,
                    layer=EvidenceLayer.DERIVED_FEATURE,
                    source_record_ids=refs,
                    start_sec=min([ev.start_sec] + [a.start_sec for a in near_audio]),
                    end_sec=max([ev.end_sec] + [a.end_sec for a in near_audio]),
                    raw_measurement={
                        "cue_rule_id": ev.rule_id,
                        "paired_signal_count": len(near_audio),
                        "emphatic_punctuation": has_emph_punct,
                    },
                    normalized_value=norm_react,
                    detection_method="cue_plus_dynamics_pairing",
                    rule_id="speech_reaction_pattern",
                    quality_state=(
                        QualityState.UNCERTAIN_MIXED_TRACK
                        if near_audio and track_kind != "mic_only" and all(a.evidence_type == EvidenceType.AUDIO_INTENSITY_ANOMALY for a in near_audio)
                        else tx_qstate
                    ),
                    metadata={"category": ev.metadata.get("category", "reaction")},
                )
            )

    stats = {
        "mean_word_probability": mean_word_prob,
        "word_timestamp_ratio": round(word_ts_ratio, 4),
        "audio_track_kind": track_kind,
        "audio_available": audio_features is not None,
        "vad_available": bool(vad_sorted),
        "transcript_available": bool(segments),
        "tx_validation_status": tx_validation_status,
        "tx_script_review_required": tx_script_review_required,
    }
    return evidence, stats


def _anchor_category(group: Sequence[EvidenceRecord]) -> str:
    cues = [e for e in group if e.evidence_type == EvidenceType.TRANSCRIPT_EVENT_CUE]
    if cues:
        best = max(cues, key=lambda x: x.normalized_value or 0.0)
        return str(best.metadata.get("category") or "general_moment")
    for e in group:
        if e.metadata.get("category"):
            return str(e.metadata["category"])
    if any(e.evidence_type == EvidenceType.AUDIO_INTENSITY_ANOMALY for e in group):
        return "acoustic_anomaly_only"
    if any(e.evidence_type == EvidenceType.REPEATED_PHRASE_EMPHASIS for e in group):
        return "repeated_emphasis"
    return "speech_activity_change"


def _build_title(category: str, group: Sequence[EvidenceRecord]) -> str:
    cues = [e for e in group if e.evidence_type == EvidenceType.TRANSCRIPT_EVENT_CUE]
    label = category.replace("_", " ").title()
    if cues:
        phrase = str(cues[0].raw_measurement.get("matched_phrase") or "").strip()
        if phrase:
            return f"{label}: '{phrase[:40]}'"
    reps = [e for e in group if e.evidence_type == EvidenceType.REPEATED_PHRASE_EMPHASIS]
    if reps:
        best_rep = max(reps, key=lambda x: int(x.raw_measurement.get("repeat_count") or 0))
        tok = str(best_rep.raw_measurement.get("token") or "").strip()
        cnt = int(best_rep.raw_measurement.get("repeat_count") or 0)
        if tok and cnt > 0:
            return f"{label}: '{tok[:32]}' (x{cnt})"
    return f"{label} (Evidence Candidate)"


def _build_description(category: str, group: Sequence[EvidenceRecord], breakdown: ScoreBreakdown) -> str:
    cues = [e for e in group if e.evidence_type == EvidenceType.TRANSCRIPT_EVENT_CUE]
    if cues:
        excerpt = str(cues[0].raw_measurement.get("transcript_excerpt") or "").strip()[:160]
        return f"Detected via {len(group)} evidence item(s) ({category}). Excerpt: \"{excerpt}\" | {breakdown.explanation}"
    return f"Detected via {len(group)} evidence item(s) ({category}). {breakdown.explanation}"


def detect_candidates(
    *,
    media_asset_id: str,
    detection_run_id: str,
    duration_sec: float,
    segments: Sequence[dict[str, Any]],
    words: Sequence[dict[str, Any]],
    vad_regions: Sequence[dict[str, Any]],
    audio_features: AudioFeatureSummary | None,
    rule_pack: LoadedRulePack,
    detection_cfg: DetectionSection,
    scoring_cfg: ScoringSection,
    pause_cfg: PauseSection,
    detected_language: str,
    tx_validation_status: str,
    tx_script_review_required: bool,
    pipeline_version: str,
) -> DetectionOutput:
    """Run full deterministic L1 pipeline: evidence -> seed clusters -> merge -> window -> score -> cap."""
    evidence, stats = _derive_evidence(
        media_asset_id=media_asset_id,
        detection_run_id=detection_run_id,
        segments=segments,
        words=words,
        vad_regions=vad_regions,
        audio_features=audio_features,
        rule_pack=rule_pack,
        detection_cfg=detection_cfg,
        detected_language=detected_language,
        tx_validation_status=tx_validation_status,
        tx_script_review_required=tx_script_review_required,
    )

    # Seed events worthy of generating candidate moments (pure lone vocal_activity_change does NOT spam candidates).
    seed_types = frozenset(
        {
            EvidenceType.TRANSCRIPT_EVENT_CUE,
            EvidenceType.AUDIO_INTENSITY_ANOMALY,
            EvidenceType.REPEATED_PHRASE_EMPHASIS,
            EvidenceType.SPEECH_REACTION_PATTERN,
            EvidenceType.SPEECH_BURST,
        }
    )
    seeds = sorted(
        (e for e in evidence if e.evidence_type in seed_types),
        key=lambda e: (e.start_sec, e.end_sec),
    )

    # Step 1: Build raw pre-merge seed groups (keep distinct categories separated beyond min_separation_sec).
    raw_groups: list[dict[str, Any]] = []
    for seed in seeds:
        cat = str(seed.metadata.get("category") or seed.evidence_type.value)
        raw_groups.append(
            {
                "seed_id": str(uuid.uuid4()),
                "category": cat,
                "start": seed.start_sec,
                "end": seed.end_sec,
                "evidence": [seed],
                "merged_ids": [],
                "merge_reasons": [],
            }
        )

    # Step 2: Merge justified nearby/overlapping groups without losing ANY source evidence.
    merged_groups: list[dict[str, Any]] = []
    merged_count = 0
    for grp in raw_groups:
        if not merged_groups:
            merged_groups.append(grp)
            continue
        prev = merged_groups[-1]
        gap = grp["start"] - prev["end"]
        same_cat = grp["category"] == prev["category"] or prev["category"] in {"audio_intensity_anomaly", "speech_burst"} or grp["category"] in {"audio_intensity_anomaly", "speech_burst"}
        iou = _interval_iou(prev["start"], prev["end"], grp["start"], grp["end"])

        should_merge = False
        reason = ""
        if iou >= 0.25 or gap <= 0.0:
            should_merge = True
            reason = f"overlapping_evidence(iou={iou:.2f})"
        elif same_cat and gap <= (detection_cfg.merge_window_sec + detection_cfg.cooldown_sec):
            should_merge = True
            reason = f"same_or_supporting_within_cooldown(gap={gap:.2f}s)"
        elif gap < detection_cfg.min_separation_sec and (
            grp["category"] == prev["category"] or grp["evidence"][0].evidence_type != prev["evidence"][0].evidence_type
        ):
            should_merge = True
            reason = f"below_min_separation_multi_signal(gap={gap:.2f}s)"

        if should_merge:
            prev["start"] = min(prev["start"], grp["start"])
            prev["end"] = max(prev["end"], grp["end"])
            existing_ids = {e.id for e in prev["evidence"]}
            for e in grp["evidence"]:
                if e.id not in existing_ids:
                    prev["evidence"].append(e)
            prev["merged_ids"].append(grp["seed_id"])
            prev["merge_reasons"].append(reason)
            # Prefer specific transcript category over generic acoustic label.
            if prev["category"] in {"audio_intensity_anomaly", "speech_burst"} and grp["category"] not in {"audio_intensity_anomaly", "speech_burst"}:
                prev["category"] = grp["category"]
            merged_count += 1
        else:
            merged_groups.append(grp)

    word_intervals = [
        TimeInterval(float(w["start_sec"]), float(w["end_sec"]))
        for w in words
        if w.get("start_sec") is not None and w.get("end_sec") is not None and float(w["end_sec"]) > float(w["start_sec"])
    ]
    seg_intervals = [
        TimeInterval(float(s["start_sec"]), float(s["end_sec"]))
        for s in segments
        if float(s["end_sec"]) > float(s["start_sec"])
    ]
    vad_intervals = [
        TimeInterval(float(v["start_sec"]), float(v["end_sec"]))
        for v in vad_regions
        if float(v["end_sec"]) > float(v["start_sec"])
    ]

    # Step 3: Attach nearby supporting evidence, propose context windows, snap conservatively, and score.
    all_candidates: list[CandidateMoment] = []
    for grp in merged_groups:
        ev_start = grp["start"]
        ev_end = grp["end"]
        anchor = round((ev_start + ev_end) / 2.0, 6)
        raw_req_s = max(0.0, ev_start - detection_cfg.pre_context_sec)
        raw_req_e = min(duration_sec, ev_end + detection_cfg.post_context_sec) if duration_sec > 0 else (ev_end + detection_cfg.post_context_sec)

        # Enforce min/max window durations cleanly around the event.
        if (raw_req_e - raw_req_s) < detection_cfg.min_candidate_duration_sec and duration_sec > 0:
            need = detection_cfg.min_candidate_duration_sec - (raw_req_e - raw_req_s)
            raw_req_s = max(0.0, raw_req_s - need / 2.0)
            raw_req_e = min(duration_sec, raw_req_e + need / 2.0)
        if (raw_req_e - raw_req_s) > detection_cfg.max_candidate_duration_sec:
            excess = (raw_req_e - raw_req_s) - detection_cfg.max_candidate_duration_sec
            raw_req_s += excess * 0.55
            raw_req_e -= excess * 0.45

        req_s = round(max(0.0, raw_req_s), 6)
        req_e = round(max(req_s + 0.1, raw_req_e), 6)

        snap_s = snap_boundary(
            req_s,
            side="start",
            duration_sec=max(duration_sec, req_e),
            words=word_intervals,
            segments=seg_intervals,
            vad_regions=vad_intervals,
            min_pause_sec=pause_cfg.min_pause_sec,
            max_snap_sec=pause_cfg.max_snap_sec,
        )
        snap_e = snap_boundary(
            req_e,
            side="end",
            duration_sec=max(duration_sec, req_e),
            words=word_intervals,
            segments=seg_intervals,
            vad_regions=vad_intervals,
            min_pause_sec=pause_cfg.min_pause_sec,
            max_snap_sec=pause_cfg.max_snap_sec,
        )
        res_s = snap_s.snapped_sec
        res_e = max(res_s + 0.5, snap_e.snapped_sec)

        # Attach ALL deterministic evidence overlapping [ev_start - 3, ev_end + 3].
        grp_evs: dict[str, EvidenceRecord] = {e.id: e for e in grp["evidence"]}
        for ev in evidence:
            if max(ev.start_sec, ev_start - 3.0) <= min(ev.end_sec, ev_end + 3.0):
                grp_evs[ev.id] = ev

        has_pre = any(float(s["start_sec"]) < ev_start - 1.5 and float(s["end_sec"]) >= res_s for s in segments) or any(
            v.start < ev_start - 1.5 and v.end >= res_s for v in vad_intervals
        )
        has_post = any(float(s["end_sec"]) > ev_end + 1.5 and float(s["start_sec"]) <= res_e for s in segments) or any(
            v.end > ev_end + 1.5 and v.start <= res_e for v in vad_intervals
        )

        # Derive contextual sequence (H) and independent corroboration (I) evidence records!
        if has_pre and has_post:
            ctx_ev = make_evidence(
                media_asset_id=media_asset_id,
                detection_run_id=detection_run_id,
                evidence_type=EvidenceType.CONTEXTUAL_SEQUENCE,
                source_modality=SourceModality.TRANSCRIPT if segments else SourceModality.VAD,
                layer=EvidenceLayer.DERIVED_FEATURE,
                source_record_ids=[str(s.get("id", "")) for s in segments if float(s["start_sec"]) >= res_s and float(s["end_sec"]) <= res_e][:8],
                start_sec=res_s,
                end_sec=res_e,
                raw_measurement={"has_pre_context": has_pre, "has_post_context": has_post},
                normalized_value=0.85,
                detection_method="pre_anchor_post_context_check",
                rule_id="contextual_sequence",
                quality_state=QualityState.VERIFIED if segments else QualityState.UNCERTAIN_MIXED_TRACK,
            )
            evidence.append(ctx_ev)
            grp_evs[ctx_ev.id] = ctx_ev

        distinct_fams = sorted(
            {
                INDEPENDENT_FAMILIES[e.evidence_type]
                for e in grp_evs.values()
                if e.evidence_type in INDEPENDENT_FAMILIES
                and e.evidence_type != EvidenceType.CONTEXTUAL_SEQUENCE
                and (e.normalized_value or 0.0) >= 0.25
            }
        )
        if len(distinct_fams) >= 2:
            corr_ev = make_evidence(
                media_asset_id=media_asset_id,
                detection_run_id=detection_run_id,
                evidence_type=EvidenceType.INDEPENDENT_CORROBORATION,
                source_modality=SourceModality.MULTI_MODAL,
                layer=EvidenceLayer.DERIVED_FEATURE,
                source_record_ids=list(grp_evs.keys())[:12],
                start_sec=ev_start,
                end_sec=ev_end,
                raw_measurement={"families": distinct_fams, "family_count": len(distinct_fams)},
                normalized_value=round(min(1.0, len(distinct_fams) / 3.0), 4),
                detection_method="independent_family_count",
                rule_id="independent_corroboration",
                quality_state=QualityState.VERIFIED,
            )
            evidence.append(corr_ev)
            grp_evs[corr_ev.id] = corr_ev

        ev_list = list(grp_evs.values())
        breakdown = compute_score_breakdown(
            evidence=ev_list,
            scoring_cfg=scoring_cfg,
            audio_available=stats["audio_available"],
            transcript_available=stats["transcript_available"],
            vad_available=stats["vad_available"],
            audio_track_kind=stats["audio_track_kind"],
            transcript_validation_status=stats["tx_validation_status"],
            word_timestamp_ratio=stats["word_timestamp_ratio"],
            mean_word_probability=stats["mean_word_probability"],
            has_pre_context=has_pre,
            has_post_context=has_post,
            duration_sec=res_e - res_s,
        )

        category = _anchor_category(ev_list)
        needs_review = (
            snap_s.review_required
            or snap_e.review_required
            or tx_validation_status != "ok"
            or tx_script_review_required
        )
        status = "review_required" if needs_review else "proposed"
        all_candidates.append(
            CandidateMoment(
                id=grp["seed_id"],
                media_asset_id=media_asset_id,
                detection_run_id=detection_run_id,
                anchor_sec=anchor,
                requested_start_sec=req_s,
                requested_end_sec=req_e,
                start_sec=res_s,
                end_sec=res_e,
                snap_start_review_required=snap_s.review_required,
                snap_end_review_required=snap_e.review_required,
                category=category,
                title=_build_title(category, ev_list),
                description=_build_description(category, ev_list, breakdown),
                editorial_score=breakdown.total_score,
                score_tier=breakdown.tier,
                evidence_confidence=breakdown.confidence,
                evidence_coverage=breakdown.coverage,
                status=status,
                review_required=needs_review,
                supporting_evidence_ids=tuple(e.id for e in ev_list),
                merge_info={
                    "merged_candidate_ids": grp["merged_ids"],
                    "reasons": grp["merge_reasons"],
                    "snap_start": {
                        "requested": snap_s.requested_sec,
                        "resolved": snap_s.snapped_sec,
                        "moved_sec": snap_s.moved_sec,
                        "snapped": snap_s.snapped,
                        "reason": snap_s.reason,
                        "review_required": snap_s.review_required,
                    },
                    "snap_end": {
                        "requested": snap_e.requested_sec,
                        "resolved": snap_e.snapped_sec,
                        "moved_sec": snap_e.moved_sec,
                        "snapped": snap_e.snapped,
                        "reason": snap_e.reason,
                        "review_required": snap_e.review_required,
                    },
                },
                breakdown=breakdown,
                rule_pack_version=f"{rule_pack.pack.pack_id}@{rule_pack.pack.version}",
                pipeline_version=pipeline_version,
            )
        )

    # Step 4: Duplicate window suppression (by IoU keeping highest deterministic editorial score).
    ranked = sorted(all_candidates, key=lambda c: (-c.editorial_score, c.start_sec))
    kept: list[CandidateMoment] = []
    dup_suppressed = 0
    for cand in ranked:
        if any(_interval_iou(cand.start_sec, cand.end_sec, k.start_sec, k.end_sec) >= detection_cfg.duplicate_iou_threshold for k in kept):
            dup_suppressed += 1
            continue
        kept.append(cand)

    # Step 5: Enforce max_candidates_per_hour density cap cleanly.
    # Floor short clips (< 5 min) at a 5-min window so two distinct events inside a 90s clip aren't forced to 1.
    hours = max(300.0 / 3600.0, duration_sec / 3600.0)
    max_allowed = max(1, int(math.ceil(detection_cfg.max_candidates_per_hour * hours)))
    dropped_density = max(0, len(kept) - max_allowed)
    final_candidates = kept[:max_allowed]

    summary = {
        "evidence_count": len(evidence),
        "raw_seed_count": len(raw_groups),
        "merged_count": merged_count,
        "duplicate_suppressed_count": dup_suppressed,
        "dropped_by_density_cap": dropped_density,
        "final_candidate_count": len(final_candidates),
        "max_candidates_allowed": max_allowed,
        **stats,
    }
    return DetectionOutput(
        evidence=evidence,
        candidates=final_candidates,
        merged_count=merged_count,
        dropped_by_density_cap=dropped_density,
        summary=summary,
    )
