"""Evidence-based temporal evaluation harness & deterministic synthetic fixtures.

Synthetic metrics verify logic/regressions ONLY — never represent real-world gameplay accuracy.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field

from app.config import AppConfig
from app.detection.audio_features import (
    AUDIO_FEATURES_VERSION,
    AudioAnomalyEvent,
    AudioFeatureSummary,
)
from app.detection.candidates import detect_candidates
from app.detection.rules import load_rule_pack

EVAL_DATASET_VERSION = 1
DATASETS_DIR = Path(__file__).resolve().parent / "datasets"


class LabelledInterval(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interval_id: str
    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)
    label: Literal["interesting", "not_interesting", "borderline", "insufficient_evidence"]
    category: str = "general"
    annotator: str = "anonymous_synthetic"
    notes: str = ""


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str
    scenario: str
    duration_sec: float = Field(gt=0.0)
    media_id: str | None = None
    transcript_id: str | None = None
    rule_pack: str = "general"
    audio_track_kind: Literal["mic_only", "mixed", "unknown"] = "mixed"
    detected_language: str = "en"
    tx_validation_status: Literal["ok", "review_required"] = "ok"
    tx_script_review_required: bool = False
    mean_word_probability: float | None = Field(default=0.92, ge=0.0, le=1.0)
    segments: list[dict[str, Any]] = Field(default_factory=list)
    words: list[dict[str, Any]] = Field(default_factory=list)
    vad_regions: list[dict[str, Any]] = Field(default_factory=list)
    audio_anomalies: list[dict[str, Any]] = Field(default_factory=list)
    audio_available: bool = True
    labels: list[LabelledInterval] = Field(default_factory=list)
    provenance: str = "synthetic_phase4_fixture"


class EvalDataset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_id: str
    dataset_version: int = EVAL_DATASET_VERSION
    description: str = ""
    is_synthetic: bool = True
    provenance: str = "synthetic_phase4_fixture"
    cases: list[EvalCase] = Field(min_length=1)


@dataclass(frozen=True)
class EvaluationSummary:
    dataset_id: str
    dataset_version: int
    is_synthetic: bool
    provenance: str
    total_cases: int
    total_duration_sec: float
    min_iou: float
    # Event-level counts (one-to-one matching against interesting ground-truth intervals)
    gt_interesting_count: int
    gt_negative_count: int
    predicted_count: int
    true_positives: int
    false_positives: int
    false_negatives: int
    duplicate_predictions: int
    # Metrics
    precision: float
    recall: float
    f1: float
    false_positive_rate: float
    duplicate_candidate_rate: float
    candidates_per_hour: float
    precision_at_1: float
    precision_at_3: float
    precision_at_5: float
    mean_iou: float
    brier_score: float | None
    candidate_level_summary: dict[str, Any]
    case_results: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def interval_iou(a_s: float, a_e: float, b_s: float, b_e: float) -> float:
    inter = max(0.0, min(a_e, b_e) - max(a_s, b_s))
    if inter <= 0.0:
        return 0.0
    union = max(a_e, b_e) - min(a_s, b_s)
    return inter / union if union > 0.0 else 0.0


def match_intervals_one_to_one(
    predictions: Sequence[tuple[float, float, float]],  # (start, end, score)
    ground_truths: Sequence[tuple[float, float]],
    *,
    min_iou: float = 0.2,
    tolerance_sec: float = 2.0,
) -> tuple[list[tuple[int, int, float]], list[int], list[int], list[int]]:
    """Greedy one-to-one bipartite matching by highest IoU.

    Prevents one ground-truth interval from ever counting as multiple true positives.
    Returns `(matches[(pred_idx, gt_idx, iou)], unmatched_preds, unmatched_gts, duplicate_preds)`.
    """
    pairs: list[tuple[float, int, int]] = []
    for p_i, (ps, pe, _sc) in enumerate(predictions):
        for g_i, (gs, ge) in enumerate(ground_truths):
            iou = interval_iou(ps, pe, gs, ge)
            center_dist = abs(((ps + pe) / 2.0) - ((gs + ge) / 2.0))
            if iou >= min_iou or (iou > 0.0 and center_dist <= tolerance_sec):
                pairs.append((iou, p_i, g_i))
    pairs.sort(key=lambda x: (-x[0], x[1], x[2]))

    used_p: set[int] = set()
    used_g: set[int] = set()
    matches: list[tuple[int, int, float]] = []
    for iou, p_i, g_i in pairs:
        if p_i in used_p or g_i in used_g:
            continue
        used_p.add(p_i)
        used_g.add(g_i)
        matches.append((p_i, g_i, round(iou, 4)))

    duplicate_preds: list[int] = []
    unmatched_preds: list[int] = []
    for p_i, (ps, pe, _sc) in enumerate(predictions):
        if p_i in used_p:
            continue
        # If an unmatched prediction still overlaps an already-matched GT, mark it duplicate!
        overlaps_matched_gt = any(
            interval_iou(ps, pe, ground_truths[g_i][0], ground_truths[g_i][1]) >= min_iou
            for g_i in used_g
        )
        if overlaps_matched_gt:
            duplicate_preds.append(p_i)
        else:
            unmatched_preds.append(p_i)

    unmatched_gts = [g_i for g_i in range(len(ground_truths)) if g_i not in used_g]
    return matches, unmatched_preds, unmatched_gts, duplicate_preds


def _synth_audio_summary(case: EvalCase) -> AudioFeatureSummary | None:
    if not case.audio_available:
        return None
    anoms = tuple(
        AudioAnomalyEvent(
            start_sec=float(a["start_sec"]),
            end_sec=float(a["end_sec"]),
            peak_dbfs=float(a.get("peak_dbfs", -4.0)),
            mean_dbfs=float(a.get("mean_dbfs", -8.0)),
            baseline_dbfs=float(a.get("baseline_dbfs", -22.0)),
            delta_db=float(a.get("delta_db", 14.0)),
            robust_z=float(a.get("robust_z", 4.0)),
            peak_amplitude=float(a.get("peak_amplitude", 0.7)),
            vad_speech_ratio=float(a.get("vad_speech_ratio", 0.9)),
            window_indices=tuple(range(len(a.get("window_indices", [0, 1, 2])))),
            track_kind=case.audio_track_kind,
        )
        for a in case.audio_anomalies
    )
    return AudioFeatureSummary(
        version=AUDIO_FEATURES_VERSION,
        duration_sec=case.duration_sec,
        window_sec=0.5,
        hop_sec=0.25,
        sample_rate=16000,
        track_kind=case.audio_track_kind,
        window_count=max(1, int(case.duration_sec / 0.25)),
        speech_window_count=len(case.vad_regions) * 4,
        baseline_dbfs=-22.0,
        baseline_mad_db=2.5,
        warmup_completed=True,
        mean_speech_dbfs=-21.0,
        p95_dbfs=-6.0 if anoms else -18.0,
        max_peak_amplitude=0.8 if anoms else 0.25,
        windows=(),
        anomalies=anoms,
    )


def _synth_words_from_segments(case: EvalCase) -> list[dict[str, Any]]:
    if case.words:
        return case.words
    out: list[dict[str, Any]] = []
    idx = 0
    for seg in case.segments:
        toks = str(seg.get("text") or "").split()
        if not toks:
            continue
        s = float(seg["start_sec"])
        e = float(seg["end_sec"])
        step = max(0.05, (e - s) / len(toks))
        for ti, tok in enumerate(toks):
            ws = round(s + ti * step, 4)
            we = round(min(e, ws + step * 0.92), 4)
            if we <= ws:
                we = ws + 0.04
            out.append(
                {
                    "id": f"w-{idx}",
                    "text": tok,
                    "start_sec": ws,
                    "end_sec": we,
                    "probability": case.mean_word_probability,
                }
            )
            idx += 1
    return out


def evaluate_dataset(
    dataset: EvalDataset,
    config: AppConfig,
    *,
    min_iou: float = 0.2,
    tolerance_sec: float = 2.0,
    score_cutoff: float = 50.0,
) -> EvaluationSummary:
    """Run deterministic L1 detection across every case and compute strict temporal metrics."""
    tp = 0
    fp = 0
    fn = 0
    dup = 0
    gt_pos_total = 0
    gt_neg_total = 0
    neg_fp_hits = 0
    total_dur = 0.0
    all_ious: list[float] = []
    all_scored_preds: list[tuple[float, int]] = []  # (score, is_tp)
    case_results: list[dict[str, Any]] = []

    for case in dataset.cases:
        total_dur += case.duration_sec
        pack = load_rule_pack(case.rule_pack)
        words = _synth_words_from_segments(case)
        audio = _synth_audio_summary(case)

        out = detect_candidates(
            media_asset_id=case.media_id or f"synth-{case.case_id}",
            detection_run_id=f"eval-{case.case_id}",
            duration_sec=case.duration_sec,
            segments=case.segments,
            words=words,
            vad_regions=case.vad_regions,
            audio_features=audio,
            rule_pack=pack,
            detection_cfg=config.detection,
            scoring_cfg=config.scoring,
            pause_cfg=config.pause,
            detected_language=case.detected_language,
            tx_validation_status=case.tx_validation_status,
            tx_script_review_required=case.tx_script_review_required,
            pipeline_version=config.app.version,
        )

        # Keep candidates meeting editorial score cutoff as positive detections.
        pos_cands = [c for c in out.candidates if c.editorial_score >= score_cutoff]
        preds = [(c.start_sec, c.end_sec, c.editorial_score) for c in pos_cands]
        gt_pos = [(lb.start_sec, lb.end_sec) for lb in case.labels if lb.label == "interesting"]
        gt_neg = [(lb.start_sec, lb.end_sec) for lb in case.labels if lb.label == "not_interesting"]

        matches, unm_p, unm_g, dup_p = match_intervals_one_to_one(
            preds, gt_pos, min_iou=min_iou, tolerance_sec=tolerance_sec
        )
        matched_p_indices = {m[0] for m in matches}
        tp += len(matches)
        fp += len(unm_p) + len(dup_p)
        fn += len(unm_g)
        dup += len(dup_p)
        gt_pos_total += len(gt_pos)
        gt_neg_total += len(gt_neg)
        all_ious.extend(m[2] for m in matches)

        for p_i, cand in enumerate(pos_cands):
            all_scored_preds.append((cand.editorial_score, 1 if p_i in matched_p_indices else 0))

        for gs, ge in gt_neg:
            if any(interval_iou(ps, pe, gs, ge) >= min_iou for ps, pe, _ in preds):
                neg_fp_hits += 1

        case_results.append(
            {
                "case_id": case.case_id,
                "scenario": case.scenario,
                "gt_interesting": len(gt_pos),
                "gt_negative": len(gt_neg),
                "raw_candidates": len(out.candidates),
                "accepted_candidates": len(pos_cands),
                "tp": len(matches),
                "fp": len(unm_p) + len(dup_p),
                "fn": len(unm_g),
                "duplicates": len(dup_p),
                "merged_count": out.merged_count,
                "max_score": round(max((c.editorial_score for c in out.candidates), default=0.0), 2),
                "candidate_tiers": [c.score_tier for c in out.candidates],
            }
        )

    pred_total = tp + fp
    precision = round(tp / pred_total, 4) if pred_total > 0 else (1.0 if gt_pos_total == 0 else 0.0)
    recall = round(tp / gt_pos_total, 4) if gt_pos_total > 0 else 1.0
    f1 = round((2 * precision * recall) / (precision + recall), 4) if (precision + recall) > 0 else 0.0
    fpr = round(neg_fp_hits / gt_neg_total, 4) if gt_neg_total > 0 else 0.0
    dup_rate = round(dup / pred_total, 4) if pred_total > 0 else 0.0
    cph = round(pred_total / max(1e-6, total_dur / 3600.0), 2) if total_dur > 0 else 0.0

    # Precision@K across globally ranked accepted predictions.
    ranked_global = sorted(all_scored_preds, key=lambda x: -x[0])

    def _p_at_k(k: int) -> float:
        top = ranked_global[:k]
        if not top:
            return 0.0
        return round(sum(hit for _, hit in top) / len(top), 4)

    mean_iou = round(sum(all_ious) / len(all_ious), 4) if all_ious else 0.0
    brier: float | None = None
    if len(ranked_global) >= 5:
        brier = round(
            sum(((sc / 100.0) - hit) ** 2 for sc, hit in ranked_global) / len(ranked_global),
            4,
        )

    return EvaluationSummary(
        dataset_id=dataset.dataset_id,
        dataset_version=dataset.dataset_version,
        is_synthetic=dataset.is_synthetic,
        provenance=dataset.provenance,
        total_cases=len(dataset.cases),
        total_duration_sec=round(total_dur, 2),
        min_iou=min_iou,
        gt_interesting_count=gt_pos_total,
        gt_negative_count=gt_neg_total,
        predicted_count=pred_total,
        true_positives=tp,
        false_positives=fp,
        false_negatives=fn,
        duplicate_predictions=dup,
        precision=precision,
        recall=recall,
        f1=f1,
        false_positive_rate=fpr,
        duplicate_candidate_rate=dup_rate,
        candidates_per_hour=cph,
        precision_at_1=_p_at_k(1),
        precision_at_3=_p_at_k(3),
        precision_at_5=_p_at_k(5),
        mean_iou=mean_iou,
        brier_score=brier,
        candidate_level_summary={
            "score_cutoff": score_cutoff,
            "total_predictions_scored": len(ranked_global),
            "positive_matches": sum(hit for _, hit in ranked_global),
            "negative_window_fp_hits": neg_fp_hits,
        },
        case_results=case_results,
    )


def build_synthetic_evaluation_suite() -> EvalDataset:
    """Create all 13 required deterministic synthetic test scenarios (clearly tagged synthetic)."""
    cases = [
        EvalCase(
            case_id="s01_loud_no_meaning",
            scenario="high_audio_energy_no_meaningful_event",
            duration_sec=40.0,
            audio_track_kind="mixed",
            segments=[
                {"id": "s1", "start_sec": 2.0, "end_sec": 8.0, "text": "Okay just walking down the street right now."},
                {"id": "s2", "start_sec": 18.0, "end_sec": 22.0, "text": "Hmm let me check the map settings."},
                {"id": "s3", "start_sec": 28.0, "end_sec": 36.0, "text": "Heading back toward the main road."},
            ],
            vad_regions=[{"start_sec": 2.0, "end_sec": 8.0}, {"start_sec": 18.0, "end_sec": 22.0}, {"start_sec": 28.0, "end_sec": 36.0}],
            audio_anomalies=[{"start_sec": 18.5, "end_sec": 20.5, "delta_db": 18.0}],
            labels=[LabelledInterval(interval_id="l1", start_sec=15.0, end_sec=26.0, label="not_interesting", category="noise")],
        ),
        EvalCase(
            case_id="s02_quiet_meaningful",
            scenario="quiet_but_meaningful_verbal_moment",
            duration_sec=45.0,
            audio_track_kind="mic_only",
            segments=[
                {"id": "s1", "start_sec": 4.0, "end_sec": 12.0, "text": "We have been planning this carefully for twenty minutes."},
                {"id": "s2", "start_sec": 18.0, "end_sec": 24.0, "text": "We finally did it on the first try."},
                {"id": "s3", "start_sec": 28.0, "end_sec": 38.0, "text": "That patience paid off completely."},
            ],
            vad_regions=[{"start_sec": 4.0, "end_sec": 12.0}, {"start_sec": 18.0, "end_sec": 24.0}, {"start_sec": 28.0, "end_sec": 38.0}],
            labels=[LabelledInterval(interval_id="l2", start_sec=8.0, end_sec=34.0, label="interesting", category="achievement_success")],
        ),
        EvalCase(
            case_id="s03_strong_cue_context",
            scenario="strong_event_phrase_with_context",
            duration_sec=50.0,
            rule_pack="gta_vi",
            audio_track_kind="mic_only",
            segments=[
                {"id": "s1", "start_sec": 5.0, "end_sec": 14.0, "text": "Almost at the bridge, keep driving steady."},
                {"id": "s2", "start_sec": 19.0, "end_sec": 23.0, "text": "No way! He came out of nowhere and crashed into us!"},
                {"id": "s3", "start_sec": 27.0, "end_sec": 36.0, "text": "How did we even survive that turn?"},
            ],
            vad_regions=[{"start_sec": 5.0, "end_sec": 14.0}, {"start_sec": 19.0, "end_sec": 23.0}, {"start_sec": 27.0, "end_sec": 36.0}],
            audio_anomalies=[{"start_sec": 19.2, "end_sec": 21.8, "delta_db": 15.0}],
            labels=[LabelledInterval(interval_id="l3", start_sec=8.0, end_sec=32.0, label="interesting", category="surprise")],
        ),
        EvalCase(
            case_id="s04_repeated_phrase",
            scenario="repeated_phrase_emphasis",
            duration_sec=40.0,
            rule_pack="gta_vi",
            audio_track_kind="mic_only",
            segments=[
                {"id": "s1", "start_sec": 3.0, "end_sec": 10.0, "text": "Wait the door is opening slowly."},
                {"id": "s2", "start_sec": 16.0, "end_sec": 22.0, "text": "Run run run run right now!"},
                {"id": "s3", "start_sec": 26.0, "end_sec": 34.0, "text": "We barely made it around the corner."},
            ],
            vad_regions=[{"start_sec": 3.0, "end_sec": 10.0}, {"start_sec": 16.0, "end_sec": 22.0}, {"start_sec": 26.0, "end_sec": 34.0}],
            audio_anomalies=[{"start_sec": 16.5, "end_sec": 19.5, "delta_db": 13.0}],
            labels=[LabelledInterval(interval_id="l4", start_sec=6.0, end_sec=30.0, label="interesting", category="dangerous_situation")],
        ),
        EvalCase(
            case_id="s05_speech_no_reaction",
            scenario="speech_without_reaction",
            duration_sec=40.0,
            segments=[
                {"id": "s1", "start_sec": 2.0, "end_sec": 14.0, "text": "Today we are organizing project folders and checking audio levels."},
                {"id": "s2", "start_sec": 16.0, "end_sec": 30.0, "text": "Everything looks normal and steady with no issues found."},
            ],
            vad_regions=[{"start_sec": 2.0, "end_sec": 14.0}, {"start_sec": 16.0, "end_sec": 30.0}],
            labels=[LabelledInterval(interval_id="l5", start_sec=0.0, end_sec=40.0, label="not_interesting", category="routine")],
        ),
        EvalCase(
            case_id="s06_game_audio_spike",
            scenario="background_game_audio_spike",
            duration_sec=40.0,
            rule_pack="gta_vi",
            audio_track_kind="mixed",
            segments=[
                {"id": "s1", "start_sec": 3.0, "end_sec": 12.0, "text": "Just parking near the alley for a second."},
                {"id": "s2", "start_sec": 20.0, "end_sec": 26.0, "text": "Anyway as I was saying earlier."},
            ],
            vad_regions=[{"start_sec": 3.0, "end_sec": 12.0}, {"start_sec": 20.0, "end_sec": 26.0}],
            audio_anomalies=[{"start_sec": 14.0, "end_sec": 16.0, "delta_db": 20.0, "vad_speech_ratio": 0.1}],
            labels=[LabelledInterval(interval_id="l6", start_sec=10.0, end_sec=22.0, label="not_interesting", category="game_sfx")],
        ),
        EvalCase(
            case_id="s07_long_silence",
            scenario="long_silence",
            duration_sec=60.0,
            segments=[],
            vad_regions=[],
            audio_anomalies=[],
            labels=[LabelledInterval(interval_id="l7", start_sec=0.0, end_sec=60.0, label="not_interesting", category="silence")],
        ),
        EvalCase(
            case_id="s08_multiple_nearby_distinct",
            scenario="multiple_nearby_distinct_events",
            duration_sec=90.0,
            rule_pack="gta_vi",
            audio_track_kind="mic_only",
            segments=[
                {"id": "s1", "start_sec": 4.0, "end_sec": 11.0, "text": "Entering the tunnel now."},
                {"id": "s2", "start_sec": 16.0, "end_sec": 21.0, "text": "That was hilarious! Physics broke completely!"},
                {"id": "s3", "start_sec": 24.0, "end_sec": 32.0, "text": "Alright recovering back to the highway."},
                {"id": "s4", "start_sec": 55.0, "end_sec": 60.0, "text": "Heist complete! Clean getaway!"},
                {"id": "s5", "start_sec": 63.0, "end_sec": 74.0, "text": "Best run of the evening."},
            ],
            vad_regions=[{"start_sec": 4.0, "end_sec": 11.0}, {"start_sec": 16.0, "end_sec": 21.0}, {"start_sec": 24.0, "end_sec": 32.0}, {"start_sec": 55.0, "end_sec": 60.0}, {"start_sec": 63.0, "end_sec": 74.0}],
            audio_anomalies=[{"start_sec": 16.5, "end_sec": 18.5, "delta_db": 14.0}, {"start_sec": 55.5, "end_sec": 57.5, "delta_db": 15.0}],
            labels=[
                LabelledInterval(interval_id="l8a", start_sec=8.0, end_sec=29.0, label="interesting", category="funny_reaction"),
                LabelledInterval(interval_id="l8b", start_sec=44.0, end_sec=68.0, label="interesting", category="achievement_success"),
            ],
        ),
        EvalCase(
            case_id="s09_overlapping_evidence",
            scenario="overlapping_evidence_single_event",
            duration_sec=50.0,
            rule_pack="gta_vi",
            audio_track_kind="mic_only",
            segments=[
                {"id": "s1", "start_sec": 6.0, "end_sec": 14.0, "text": "We have one shot left at the jump."},
                {"id": "s2", "start_sec": 20.0, "end_sec": 24.0, "text": "Nailed that jump! Clip that!"},
                {"id": "s3", "start_sec": 28.0, "end_sec": 38.0, "text": "I can't believe that actually landed clean."},
            ],
            vad_regions=[{"start_sec": 6.0, "end_sec": 14.0}, {"start_sec": 20.0, "end_sec": 24.0}, {"start_sec": 28.0, "end_sec": 38.0}],
            audio_anomalies=[{"start_sec": 20.2, "end_sec": 22.8, "delta_db": 16.0}],
            labels=[LabelledInterval(interval_id="l9", start_sec=10.0, end_sec=32.0, label="interesting", category="achievement_success")],
        ),
        EvalCase(
            case_id="s10_duplicate_detections",
            scenario="duplicate_detections_suppression",
            duration_sec=50.0,
            rule_pack="gta_vi",
            audio_track_kind="mic_only",
            segments=[
                {"id": "s1", "start_sec": 5.0, "end_sec": 14.0, "text": "Careful around the police barricade."},
                {"id": "s2", "start_sec": 20.0, "end_sec": 22.5, "text": "No way!"},
                {"id": "s3", "start_sec": 23.0, "end_sec": 25.5, "text": "Are you kidding me! Police peeche!"},
                {"id": "s4", "start_sec": 29.0, "end_sec": 39.0, "text": "We need a shortcut right now."},
            ],
            vad_regions=[{"start_sec": 5.0, "end_sec": 14.0}, {"start_sec": 20.0, "end_sec": 25.5}, {"start_sec": 29.0, "end_sec": 39.0}],
            audio_anomalies=[{"start_sec": 20.5, "end_sec": 24.5, "delta_db": 15.0}],
            labels=[LabelledInterval(interval_id="l10", start_sec=10.0, end_sec=34.0, label="interesting", category="surprise")],
        ),
        EvalCase(
            case_id="s11_missing_transcript_words",
            scenario="missing_transcript_words",
            duration_sec=40.0,
            segments=[],
            words=[],
            vad_regions=[{"start_sec": 10.0, "end_sec": 18.0}],
            audio_available=False,
            labels=[LabelledInterval(interval_id="l11", start_sec=10.0, end_sec=20.0, label="insufficient_evidence", category="missing")],
        ),
        EvalCase(
            case_id="s12_low_confidence_asr",
            scenario="low_confidence_transcription",
            duration_sec=45.0,
            mean_word_probability=0.35,
            tx_validation_status="review_required",
            segments=[
                {"id": "s1", "start_sec": 4.0, "end_sec": 12.0, "text": "Unclear mumbling setup."},
                {"id": "s2", "start_sec": 18.0, "end_sec": 22.0, "text": "No way garbled output."},
                {"id": "s3", "start_sec": 27.0, "end_sec": 36.0, "text": "Static noise trailing off."},
            ],
            vad_regions=[{"start_sec": 4.0, "end_sec": 12.0}, {"start_sec": 18.0, "end_sec": 22.0}, {"start_sec": 27.0, "end_sec": 36.0}],
            labels=[LabelledInterval(interval_id="l12", start_sec=10.0, end_sec=32.0, label="borderline", category="low_conf")],
        ),
        EvalCase(
            case_id="s13_hinglish_mixed_script",
            scenario="hinglish_and_mixed_script_text",
            duration_sec=50.0,
            rule_pack="gta_vi",
            detected_language="hi",
            audio_track_kind="mic_only",
            segments=[
                {"id": "s1", "start_sec": 5.0, "end_sec": 14.0, "text": "Chalo bridge ke paas chalte hain."},
                {"id": "s2", "start_sec": 19.0, "end_sec": 24.0, "text": "Bhai yeh kya tha! Police peeche pad gayi गाड़ी ठुक गई!"},
                {"id": "s3", "start_sec": 28.0, "end_sec": 39.0, "text": "Bhaag lo jaldi se bach gaye!"},
            ],
            vad_regions=[{"start_sec": 5.0, "end_sec": 14.0}, {"start_sec": 19.0, "end_sec": 24.0}, {"start_sec": 28.0, "end_sec": 39.0}],
            audio_anomalies=[{"start_sec": 19.2, "end_sec": 22.5, "delta_db": 14.5}],
            labels=[LabelledInterval(interval_id="l13", start_sec=10.0, end_sec=33.0, label="interesting", category="dangerous_situation")],
        ),
    ]
    return EvalDataset(
        dataset_id="synthetic_phase4_v1",
        dataset_version=EVAL_DATASET_VERSION,
        description="Deterministic synthetic evaluation suite covering 13 edge cases (NOT real-world gameplay metrics).",
        is_synthetic=True,
        provenance="synthetic_phase4_fixture",
        cases=cases,
    )


def load_eval_dataset(dataset_id_or_path: str | Path, *, datasets_dir: Path | None = None) -> EvalDataset:
    raw = str(dataset_id_or_path).strip()
    if raw == "synthetic_phase4_v1":
        candidate = (datasets_dir or DATASETS_DIR) / "synthetic_phase4_eval.json"
        if not candidate.is_file():
            return build_synthetic_evaluation_suite()
        return EvalDataset.model_validate_json(candidate.read_text(encoding="utf-8-sig"))
    p = Path(raw)
    if not p.is_file() and datasets_dir is not None:
        p = datasets_dir / f"{raw}.json"
    if not p.is_file():
        raise FileNotFoundError(f"Evaluation dataset not found: {raw}")
    return EvalDataset.model_validate_json(p.read_text(encoding="utf-8-sig"))
