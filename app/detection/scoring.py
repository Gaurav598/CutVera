"""Deterministic, explainable editorial scoring (0-100) with separate confidence & coverage.

Scores measure editorial quality and suitability ONLY — never virality or predicted views.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Sequence

from app.config import ScoringSection
from app.detection.evidence import (
    INDEPENDENT_FAMILIES,
    EvidenceRecord,
    EvidenceType,
    QualityState,
)

EDITORIAL_DISCLAIMER = (
    "editorial_suitability_only_not_virality_or_predicted_views"
)


@dataclass(frozen=True)
class DimensionScore:
    name: str
    available: bool
    raw_0_1: float | None
    weight: float
    effective_weight: float
    contribution_0_100: float
    reason: str


@dataclass(frozen=True)
class ScoreBreakdown:
    scoring_version: str
    total_score: float
    tier: str  # "excellent" | "strong" | "moderate" | "weak" | "insufficient"
    confidence: float
    coverage: float
    dimensions: tuple[DimensionScore, ...]
    penalties: tuple[str, ...]
    corroboration_families: tuple[str, ...]
    explanation: str
    disclaimer: str = EDITORIAL_DISCLAIMER

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "dimensions": [asdict(d) for d in self.dimensions],
            "penalties": list(self.penalties),
            "corroboration_families": list(self.corroboration_families),
        }


def _diminishing_group_aggregate(values: Sequence[float]) -> float:
    """Aggregate correlated evidence without double-counting (max + bounded residual)."""
    if not values:
        return 0.0
    ordered = sorted((max(0.0, min(1.0, float(v))) for v in values), reverse=True)
    primary = ordered[0]
    residual = sum(ordered[1:]) * 0.15
    return round(min(1.0, primary + min(0.18, residual)), 4)


def _tier_for_score(score: float, cfg: ScoringSection) -> str:
    t = cfg.thresholds
    if score >= t.excellent:
        return "excellent"
    if score >= t.strong:
        return "strong"
    if score >= t.moderate:
        return "moderate"
    if score >= t.weak:
        return "weak"
    return "insufficient"


def compute_score_breakdown(
    *,
    evidence: Sequence[EvidenceRecord],
    scoring_cfg: ScoringSection,
    audio_available: bool,
    transcript_available: bool,
    vad_available: bool,
    audio_track_kind: str,
    transcript_validation_status: str,
    word_timestamp_ratio: float,
    mean_word_probability: float | None,
    has_pre_context: bool,
    has_post_context: bool,
    duration_sec: float,
) -> ScoreBreakdown:
    """Score one candidate using ONLY deterministic L1 evidence (never L2 AI guesses)."""
    det = [e for e in evidence if e.is_deterministic]
    penalties: list[str] = []

    by_type: dict[EvidenceType, list[EvidenceRecord]] = {}
    for ev in det:
        by_type.setdefault(ev.evidence_type, []).append(ev)

    # 1. Event significance (transcript cues + reaction patterns + repeated phrase emphasis)
    cue_evs = by_type.get(EvidenceType.TRANSCRIPT_EVENT_CUE, [])
    react_evs = by_type.get(EvidenceType.SPEECH_REACTION_PATTERN, [])
    rep_evs = by_type.get(EvidenceType.REPEATED_PHRASE_EMPHASIS, [])
    if not transcript_available:
        dim_event_avail = False
        dim_event_raw: float | None = None
        dim_event_reason = "Transcript unavailable."
    else:
        dim_event_avail = True
        cue_vals = [e.normalized_value or 0.0 for e in cue_evs]
        react_vals = [e.normalized_value or 0.0 for e in react_evs]
        rep_vals = [e.normalized_value or 0.0 for e in rep_evs]
        # Aggregate within correlated transcript cue family.
        dim_event_raw = _diminishing_group_aggregate(cue_vals + react_vals + rep_vals)
        if not (cue_vals or react_vals or rep_vals):
            dim_event_reason = "No explicit transcript event cue or emphasis matched."
        else:
            dim_event_reason = (
                f"{len(cue_evs)} cue(s), {len(react_evs)} reaction pattern(s), "
                f"{len(rep_evs)} emphasis hit(s)."
            )

    # 2. Vocal intensity / acoustic anomaly (relative to baseline; penalized on mixed game+mic)
    audio_evs = by_type.get(EvidenceType.AUDIO_INTENSITY_ANOMALY, [])
    if not audio_available:
        dim_audio_avail = False
        dim_audio_raw: float | None = None
        dim_audio_reason = "Acoustic features unavailable."
    else:
        dim_audio_avail = True
        audio_vals = [e.normalized_value or 0.0 for e in audio_evs]
        dim_audio_raw = _diminishing_group_aggregate(audio_vals)
        if audio_vals and audio_track_kind != "mic_only":
            factor = 1.0 - scoring_cfg.mixed_audio_vocal_penalty
            dim_audio_raw = round(dim_audio_raw * factor, 4)
            penalties.append(
                f"mixed_audio_track_penalty(-{int(scoring_cfg.mixed_audio_vocal_penalty * 100)}% acoustic intensity)"
            )
            dim_audio_reason = (
                f"{len(audio_evs)} relative acoustic anomaly event(s) on mixed/unknown track (reduced reliability)."
            )
        elif audio_vals:
            dim_audio_reason = f"{len(audio_evs)} relative acoustic anomaly event(s) on mic-only track."
        else:
            dim_audio_reason = "No sustained relative acoustic anomaly above baseline."

    # 3. Reaction & speech dynamics (density change + speech burst + vocal activity change)
    dyn_evs = (
        by_type.get(EvidenceType.SPEECH_DENSITY_CHANGE, [])
        + by_type.get(EvidenceType.SPEECH_BURST, [])
        + by_type.get(EvidenceType.VOCAL_ACTIVITY_CHANGE, [])
    )
    if not (transcript_available or vad_available):
        dim_dyn_avail = False
        dim_dyn_raw: float | None = None
        dim_dyn_reason = "Neither transcript nor VAD available for speech dynamics."
    else:
        dim_dyn_avail = True
        dim_dyn_raw = _diminishing_group_aggregate([e.normalized_value or 0.0 for e in dyn_evs])
        dim_dyn_reason = (
            f"{len(dyn_evs)} speech-dynamics observation(s) (density/burst/activity, diminishing sum)."
            if dyn_evs
            else "No notable speech-tempo or activity change."
        )

    # 4. Context completeness (contextual sequence evidence + pre/post speech + reasonable clip length)
    ctx_evs = by_type.get(EvidenceType.CONTEXTUAL_SEQUENCE, [])
    if not transcript_available and not vad_available:
        dim_ctx_avail = False
        dim_ctx_raw: float | None = None
        dim_ctx_reason = "Context unavailable without transcript or VAD."
    else:
        dim_ctx_avail = True
        base_ctx = 0.0
        if has_pre_context:
            base_ctx += 0.35
        if has_post_context:
            base_ctx += 0.35
        if 8.0 <= duration_sec <= 55.0:
            base_ctx += 0.2
        elif duration_sec >= 5.0:
            base_ctx += 0.1
        seq_bonus = _diminishing_group_aggregate([e.normalized_value or 0.0 for e in ctx_evs]) * 0.25
        dim_ctx_raw = round(min(1.0, base_ctx + seq_bonus), 4)
        dim_ctx_reason = (
            f"pre_context={has_pre_context}, post_context={has_post_context}, duration={duration_sec:.1f}s."
        )

    # 5. Independent evidence corroboration (counts DISTINCT sensory/semantic families!)
    families = sorted(
        {
            INDEPENDENT_FAMILIES[e.evidence_type]
            for e in det
            if e.evidence_type in INDEPENDENT_FAMILIES
            and (e.normalized_value or 0.0) >= 0.25
            and e.evidence_type != EvidenceType.CONTEXTUAL_SEQUENCE
        }
    )
    dim_corr_avail = len(det) > 0 or transcript_available or audio_available
    if len(families) >= 3:
        dim_corr_raw = 1.0
    elif len(families) == 2:
        dim_corr_raw = 0.68
    elif len(families) == 1:
        dim_corr_raw = 0.22
    else:
        dim_corr_raw = 0.0
    dim_corr_reason = f"{len(families)} independent family/ies: {', '.join(families) or 'none'}."

    # 6. Transcript & evidence reliability (never positive if missing!)
    if not transcript_available:
        dim_rel_avail = False
        dim_rel_raw: float | None = None
        dim_rel_reason = "Transcript unavailable."
    else:
        dim_rel_avail = True
        prob_factor = mean_word_probability if mean_word_probability is not None else 0.6
        val_factor = 1.0 if transcript_validation_status == "ok" else 0.65
        ts_factor = max(0.0, min(1.0, word_timestamp_ratio))
        dim_rel_raw = round(max(0.0, min(1.0, 0.45 * ts_factor + 0.35 * prob_factor + 0.20 * val_factor)), 4)
        dim_rel_reason = (
            f"validation={transcript_validation_status}, word_ts_ratio={ts_factor:.2f}, "
            f"mean_prob={mean_word_probability if mean_word_probability is not None else 'n/a'}."
        )
        if transcript_validation_status != "ok":
            penalties.append("transcript_validation_review_required")
        if mean_word_probability is not None and mean_word_probability < 0.55:
            penalties.append("low_asr_word_probability")
        if ts_factor < 0.8:
            penalties.append("missing_word_timestamps")

    w = scoring_cfg.weights
    raw_specs = [
        ("event_significance", dim_event_avail, dim_event_raw, w.event_significance, dim_event_reason),
        ("vocal_intensity", dim_audio_avail, dim_audio_raw, w.vocal_intensity, dim_audio_reason),
        ("reaction_speech_dynamics", dim_dyn_avail, dim_dyn_raw, w.reaction_speech_dynamics, dim_dyn_reason),
        ("context_completeness", dim_ctx_avail, dim_ctx_raw, w.context_completeness, dim_ctx_reason),
        ("independent_corroboration", dim_corr_avail, dim_corr_raw, w.independent_corroboration, dim_corr_reason),
        ("transcript_reliability", dim_rel_avail, dim_rel_raw, w.transcript_reliability, dim_rel_reason),
    ]

    total_configured_w = sum(s[3] for s in raw_specs)
    avail_w = sum(s[3] for s in raw_specs if s[1] and s[2] is not None)
    coverage = round(avail_w / total_configured_w, 4) if total_configured_w > 0 else 0.0

    dims: list[DimensionScore] = []
    score_sum = 0.0
    for name, avail, raw_v, weight, reason in raw_specs:
        if avail and raw_v is not None and avail_w > 0:
            eff_w = weight / avail_w
            contrib = raw_v * eff_w * 100.0
            score_sum += contrib
        else:
            eff_w = 0.0
            contrib = 0.0
        dims.append(
            DimensionScore(
                name=name,
                available=avail,
                raw_0_1=round(raw_v, 4) if raw_v is not None else None,
                weight=round(weight, 4),
                effective_weight=round(eff_w, 4),
                contribution_0_100=round(contrib, 2),
                reason=reason,
            )
        )

    total_score = max(0.0, min(100.0, score_sum))

    # Penalty for low transcript reliability across candidate when ASR itself is weak.
    if transcript_available and (
        transcript_validation_status != "ok"
        or (mean_word_probability is not None and mean_word_probability < 0.55)
    ):
        total_score *= (1.0 - scoring_cfg.low_transcript_penalty)
        penalties.append(
            f"low_transcript_penalty(-{int(scoring_cfg.low_transcript_penalty * 100)}%)"
        )

    # Anti-inflation caps:
    # 1. Single weak cue match with no corroboration cannot become Strong/Excellent.
    only_weak_cue = (
        bool(cue_evs)
        and all(bool(e.metadata.get("is_weak")) for e in cue_evs)
        and not react_evs
        and not rep_evs
        and len(families) <= 1
    )
    if only_weak_cue and total_score > scoring_cfg.single_weak_cue_cap:
        total_score = scoring_cfg.single_weak_cue_cap
        penalties.append(f"single_weak_cue_cap(<={scoring_cfg.single_weak_cue_cap:.0f})")

    # 2. Loud moment ONLY (acoustic spike with zero semantic cue/emphasis) cannot score Strong/Excellent!
    no_semantic_support = not (cue_evs or react_evs or rep_evs)
    if no_semantic_support and audio_evs and total_score > 48.0:
        total_score = 48.0
        penalties.append("audio_only_without_semantic_context_cap(<=48)")

    # Scale gently when very little coverage exists so unavailable modalities never look positive.
    if coverage < 0.5:
        total_score *= 0.65
        penalties.append("low_modality_coverage_penalty")

    total_score = round(max(0.0, min(100.0, total_score)), 2)

    # Separate Evidence Confidence (reliability of observed evidence, NOT how exciting the moment is).
    if not det:
        confidence = 0.0
    else:
        q_weights = {
            QualityState.VERIFIED: 1.0,
            QualityState.UNCERTAIN_MIXED_TRACK: 0.6,
            QualityState.LOW_TRANSCRIPT_QUALITY: 0.45,
            QualityState.SCRIPT_REVIEW_REQUIRED: 0.5,
            QualityState.MISSING_DATA: 0.2,
            QualityState.UNVERIFIED_ADVISORY: 0.0,
        }
        q_mean = sum(q_weights.get(e.quality_state, 0.5) for e in det) / len(det)
        corr_boost = min(0.25, max(0, len(families) - 1) * 0.12)
        confidence = round(max(0.0, min(1.0, q_mean * 0.65 + coverage * 0.25 + corr_boost)), 4)
        if any(e.quality_state == QualityState.LOW_TRANSCRIPT_QUALITY for e in det):
            confidence = round(min(confidence, 0.55), 4)

    tier = _tier_for_score(total_score, scoring_cfg)
    explanation = (
        f"Score {total_score:.1f}/100 ({tier}) from {len(det)} deterministic evidence item(s) "
        f"across {len(families)} independent family/ies; confidence={confidence:.2f}, coverage={coverage:.2f}."
    )
    if penalties:
        explanation += f" Adjustments: {', '.join(penalties)}."

    return ScoreBreakdown(
        scoring_version=scoring_cfg.scoring_version,
        total_score=total_score,
        tier=tier,
        confidence=confidence,
        coverage=coverage,
        dimensions=tuple(dims),
        penalties=tuple(penalties),
        corroboration_families=tuple(families),
        explanation=explanation,
    )
