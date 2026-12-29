"""Pure deterministic Phase 10 evaluation metrics (zero silent zeros, zero invented overall scores)."""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Sequence

from app.evaluation.schemas import POSITIVE_IMPORTANCE_LABELS


def _levenshtein(seq_a: Sequence[str], seq_b: Sequence[str]) -> int:
    n, m = len(seq_a), len(seq_b)
    if n == 0:
        return m
    if m == 0:
        return n
    prev = list(range(m + 1))
    for i in range(1, n + 1):
        cur = [i] + [0] * m
        ai = seq_a[i - 1]
        for j in range(1, m + 1):
            cost = 0 if ai == seq_b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[m]


def normalize_for_error_rate(
    text: str,
    *,
    case_sensitive: bool = False,
    strip_punctuation: bool = True,
) -> str:
    """Unicode NFC normalization preserving meaningful script differences (never transliterates)."""
    out = unicodedata.normalize("NFC", str(text or ""))
    if not case_sensitive:
        out = out.lower()
    if strip_punctuation:
        out = "".join(ch for ch in out if not unicodedata.category(ch).startswith("P"))
    out = re.sub(r"\s+", " ", out).strip()
    return out


def compute_wer_cer(
    reference_text: str,
    hypothesis_text: str,
    *,
    case_sensitive: bool = False,
    strip_punctuation: bool = True,
) -> dict[str, Any]:
    """Compute exact WER and CER distinctly against human-corrected reference text only."""
    ref_n = normalize_for_error_rate(reference_text, case_sensitive=case_sensitive, strip_punctuation=strip_punctuation)
    hyp_n = normalize_for_error_rate(hypothesis_text, case_sensitive=case_sensitive, strip_punctuation=strip_punctuation)
    ref_words = ref_n.split() if ref_n else []
    hyp_words = hyp_n.split() if hyp_n else []
    ref_chars = list(ref_n.replace(" ", ""))
    hyp_chars = list(hyp_n.replace(" ", ""))

    word_edits = _levenshtein(ref_words, hyp_words)
    char_edits = _levenshtein(ref_chars, hyp_chars)
    return {
        "wer": round(word_edits / len(ref_words), 4) if ref_words else None,
        "cer": round(char_edits / len(ref_chars), 4) if ref_chars else None,
        "word_edits": word_edits,
        "ref_words": len(ref_words),
        "char_edits": char_edits,
        "ref_chars": len(ref_chars),
        "normalization": {
            "unicode": "NFC",
            "case_sensitive": case_sensitive,
            "strip_punctuation": strip_punctuation,
            "transliterated": False,
        },
    }


def _interval_stats(cs: float, ce: float, gs: float, ge: float) -> dict[str, float]:
    inter = max(0.0, min(ce, ge) - max(cs, gs))
    union = max(ce, ge) - min(cs, gs)
    g_dur = max(0.0, ge - gs)
    c_dur = max(0.0, ce - cs)
    return {
        "intersection_sec": inter,
        "iou": (inter / union) if union > 0.0 else 0.0,
        "gold_coverage": (inter / g_dur) if g_dur > 0.0 else 0.0,
        "candidate_overlap": (inter / c_dur) if c_dur > 0.0 else 0.0,
    }


def match_candidates_to_gold(
    candidates: Sequence[dict[str, Any]],
    gold_annotations: Sequence[dict[str, Any]],
    *,
    iou_thresholds: Sequence[float] = (0.15, 0.25, 0.4, 0.5),
    min_gold_coverage: float = 0.5,
) -> dict[str, Any]:
    """One-to-one bipartite matching across multiple IoU thresholds.

    Allows contextual lead-in/reaction when gold_coverage >= min_gold_coverage even if IoU is modest,
    while preventing duplicate candidates from claiming credit for the same gold moment.
    """
    gold_pos = [g for g in gold_annotations if g.get("is_active", True) and g.get("importance_label") in POSITIVE_IMPORTANCE_LABELS]
    if not gold_pos:
        return {
            "gold_positive_count": 0,
            "candidate_count": len(candidates),
            "thresholds": {},
            "note": "No positive human gold moments annotated yet; recall/coverage are unavailable (not zero).",
        }

    thresholds_out: dict[str, Any] = {}
    for thr in iou_thresholds:
        thr_f = round(float(thr), 3)
        pairs: list[tuple[float, float, int, int, dict[str, float]]] = []
        for ci, c in enumerate(candidates):
            cs, ce = float(c["start_sec"]), float(c["end_sec"])
            for gi, g in enumerate(gold_pos):
                gs = float(g.get("expected_clip_start_sec") if g.get("expected_clip_start_sec") is not None else g["start_sec"])
                ge = float(g.get("expected_clip_end_sec") if g.get("expected_clip_end_sec") is not None else g["end_sec"])
                st = _interval_stats(cs, ce, gs, ge)
                if st["intersection_sec"] > 0.0 and (st["iou"] >= thr_f or st["gold_coverage"] >= min_gold_coverage):
                    # Prefer higher gold coverage + IoU (context-friendly matching!).
                    rank_key = st["gold_coverage"] * 0.5 + st["iou"] * 0.5
                    pairs.append((rank_key, st["iou"], ci, gi, st))
        pairs.sort(key=lambda x: (-x[0], -x[1], x[2], x[3]))

        used_c: set[int] = set()
        used_g: set[int] = set()
        matched_rows: list[dict[str, Any]] = []
        for _rk, _iou, ci, gi, st in pairs:
            if ci in used_c or gi in used_g:
                continue
            used_c.add(ci)
            used_g.add(gi)
            matched_rows.append({
                "candidate_id": str(candidates[ci]["id"]),
                "gold_annotation_id": str(gold_pos[gi]["id"]),
                "intersection_sec": round(st["intersection_sec"], 3),
                "gold_coverage": round(st["gold_coverage"], 4),
                "candidate_overlap": round(st["candidate_overlap"], 4),
                "iou": round(st["iou"], 4),
            })

        mean_cov = round(sum(r["gold_coverage"] for r in matched_rows) / len(matched_rows), 4) if matched_rows else None
        mean_iou = round(sum(r["iou"] for r in matched_rows) / len(matched_rows), 4) if matched_rows else None
        mean_ov = round(sum(r["candidate_overlap"] for r in matched_rows) / len(matched_rows), 4) if matched_rows else None
        recall = round(len(matched_rows) / len(gold_pos), 4) if gold_pos else None
        precision = round(len(matched_rows) / len(candidates), 4) if candidates else None
        thresholds_out[str(thr_f)] = {
            "matched_count": len(matched_rows),
            "recall": recall,
            "precision": precision,
            "mean_gold_coverage": mean_cov,
            "mean_candidate_overlap": mean_ov,
            "mean_iou": mean_iou,
            "unmatched_gold_ids": [str(gold_pos[gi]["id"]) for gi in range(len(gold_pos)) if gi not in used_g],
            "unmatched_candidate_ids": [str(candidates[ci]["id"]) for ci in range(len(candidates)) if ci not in used_c],
            "matches": matched_rows,
        }

    return {
        "gold_positive_count": len(gold_pos),
        "candidate_count": len(candidates),
        "min_gold_coverage_for_match": min_gold_coverage,
        "thresholds": thresholds_out,
    }


def compute_duplicate_analysis(
    candidates: Sequence[dict[str, Any]],
    *,
    overlap_iou_threshold: float = 0.3,
    human_reviews: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Identify overlapping candidate clusters and human-confirmed duplicate rate."""
    n = len(candidates)
    adj: dict[int, set[int]] = {i: set() for i in range(n)}
    overlap_pairs = 0
    for i in range(n):
        s1, e1 = float(candidates[i]["start_sec"]), float(candidates[i]["end_sec"])
        for j in range(i + 1, n):
            s2, e2 = float(candidates[j]["start_sec"]), float(candidates[j]["end_sec"])
            if _interval_stats(s1, e1, s2, e2)["iou"] >= overlap_iou_threshold:
                adj[i].add(j)
                adj[j].add(i)
                overlap_pairs += 1

    visited: set[int] = set()
    clusters: list[list[str]] = []
    dup_count = 0
    for i in range(n):
        if i in visited:
            continue
        stack = [i]
        comp: list[int] = []
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            comp.append(cur)
            stack.extend(adj[cur] - visited)
        if len(comp) > 1:
            clusters.append([str(candidates[k]["id"]) for k in sorted(comp)])
            dup_count += len(comp) - 1

    rejected_dups = sum(
        1 for r in human_reviews if r.get("decision") == "REJECT" and r.get("rejection_reason") == "duplicate_moment"
    )
    reviewed_n = len(human_reviews)
    return {
        "overlapping_pair_count": overlap_pairs,
        "overlapping_cluster_count": len(clusters),
        "duplicate_candidate_count": dup_count,
        "repeated_event_ratio": round(dup_count / n, 4) if n > 0 else None,
        "human_confirmed_duplicate_count": rejected_dups,
        "human_confirmed_duplicate_rate": round(rejected_dups / reviewed_n, 4) if reviewed_n > 0 else None,
        "clusters": clusters,
    }


def compute_benchmark_metrics(
    *,
    candidates: Sequence[dict[str, Any]],
    gold_annotations: Sequence[dict[str, Any]],
    human_reviews: Sequence[dict[str, Any]],
    rubric_ratings: Sequence[dict[str, Any]],
    transcript_corrections: Sequence[dict[str, Any]],
    source_duration_sec: float,
    iou_thresholds: Sequence[float] = (0.15, 0.25, 0.4, 0.5),
    k_values: Sequence[int] = (1, 3, 5, 10),
    min_gold_coverage: float = 0.5,
    caption_override_count: int = 0,
    crop_keyframe_count: int = 0,
    render_revision_count: int = 0,
    render_failed_count: int = 0,
    delivery_total_count: int = 0,
    delivery_failed_count: int = 0,
    case_sensitive_wer: bool = False,
    strip_punctuation_wer: bool = True,
) -> dict[str, Any]:
    """Compute honest, reproducible metrics — missing data is ALWAYS `None`, never `0`."""
    review_by_cid = {str(r["candidate_id"]): r for r in human_reviews}
    reviewed_n = len(review_by_cid)
    unreviewed_n = max(0, len(candidates) - reviewed_n)
    hours = (source_duration_sec / 3600.0) if source_duration_sec > 0.0 else None

    accept_n = sum(1 for r in review_by_cid.values() if r["decision"] == "ACCEPT")
    accept_edit_n = sum(1 for r in review_by_cid.values() if r["decision"] == "ACCEPT_WITH_EDIT")
    needs_rev_n = sum(1 for r in review_by_cid.values() if r["decision"] == "NEEDS_REVIEW")
    reject_n = sum(1 for r in review_by_cid.values() if r["decision"] == "REJECT")

    rej_reasons: dict[str, int] = {}
    for r in review_by_cid.values():
        if r["decision"] == "REJECT":
            key = str(r.get("rejection_reason") or "unspecified")
            rej_reasons[key] = rej_reasons.get(key, 0) + 1

    # Precision@K strictly over reviewed ranked candidates (skip unreviewed rather than assuming false!)
    ranked_reviewed = [
        c for c in sorted(candidates, key=lambda x: float(x.get("editorial_score", 0.0)), reverse=True)
        if str(c["id"]) in review_by_cid
    ]
    precision_at_k: dict[str, float | None] = {}
    for k in k_values:
        if len(ranked_reviewed) == 0:
            precision_at_k[f"p@{k}"] = None
        else:
            top = ranked_reviewed[: min(k, len(ranked_reviewed))]
            hits = sum(1 for c in top if review_by_cid[str(c["id"])]["decision"] in {"ACCEPT", "ACCEPT_WITH_EDIT"})
            precision_at_k[f"p@{k}"] = round(hits / len(top), 4)

    review_durs = [float(r["review_duration_sec"]) for r in human_reviews if r.get("review_duration_sec") is not None]
    avg_review_sec = round(sum(review_durs) / len(review_durs), 2) if review_durs else None

    # Independent rubric dimension summaries (NO invented weighted overall score!)
    dim_buckets: dict[str, list[int]] = {}
    for rr in rubric_ratings:
        if rr.get("rating") is not None:
            k = f"{rr['dimension_group']}.{rr['dimension_key']}"
            dim_buckets.setdefault(k, []).append(int(rr["rating"]))
    rubric_summary = {
        k: {"count": len(vals), "mean_1_to_5": round(sum(vals) / len(vals), 3), "min": min(vals), "max": max(vals)}
        for k, vals in sorted(dim_buckets.items())
    }

    # Optional transcript WER/CER strictly from manually corrected entries
    tx_eval: dict[str, Any]
    if transcript_corrections:
        orig_joined = " ".join(str(c["original_text"]) for c in transcript_corrections if str(c["original_text"]).strip())
        corr_joined = " ".join(str(c["corrected_text"]) for c in transcript_corrections if str(c["corrected_text"]).strip())
        tx_eval = {
            "correction_count": len(transcript_corrections),
            **compute_wer_cer(
                corr_joined,
                orig_joined,
                case_sensitive=case_sensitive_wer,
                strip_punctuation=strip_punctuation_wer,
            ),
        }
    else:
        tx_eval = {
            "correction_count": 0,
            "wer": None,
            "cer": None,
            "note": "No human transcript corrections submitted; WER/CER unavailable.",
        }

    missing_dims: list[str] = []
    if not gold_annotations:
        missing_dims.append("gold_annotations")
    if reviewed_n == 0:
        missing_dims.append("candidate_reviews")
    if not rubric_ratings:
        missing_dims.append("rubric_ratings")
    if not transcript_corrections:
        missing_dims.append("transcript_corrections")

    accepted_total = accept_n + accept_edit_n
    return {
        "sample_reliability": {
            "source_duration_sec": round(source_duration_sec, 3),
            "candidate_count": len(candidates),
            "reviewed_count": reviewed_n,
            "unreviewed_count": unreviewed_n,
            "gold_annotation_count": len(gold_annotations),
            "missing_dimensions": missing_dims,
            "statistically_conclusive": (reviewed_n >= 30 and source_duration_sec >= 3600.0),
            "confidence_note": (
                "Insufficient sample size for statistically conclusive claims; treat as directional baseline only."
                if (reviewed_n < 30 or source_duration_sec < 3600.0)
                else "Minimum sample threshold reached (still monitor domain diversity)."
            ),
        },
        "candidate_selection": {
            "accept_count": accept_n,
            "accept_with_edit_count": accept_edit_n,
            "needs_review_count": needs_rev_n,
            "reject_count": reject_n,
            "human_acceptance_rate": round(accept_n / reviewed_n, 4) if reviewed_n > 0 else None,
            "accept_or_edit_rate": round(accepted_total / reviewed_n, 4) if reviewed_n > 0 else None,
            "acceptance_with_edit_rate": round(accept_edit_n / reviewed_n, 4) if reviewed_n > 0 else None,
            "rejection_rate": round(reject_n / reviewed_n, 4) if reviewed_n > 0 else None,
            "rejection_reasons": rej_reasons,
            "precision_at_k": precision_at_k,
            "candidates_per_source_hour": round(len(candidates) / hours, 2) if hours else None,
            "accepted_per_source_hour": round(accepted_total / hours, 2) if (hours and reviewed_n > 0) else None,
        },
        "gold_moment_coverage": match_candidates_to_gold(
            candidates, gold_annotations, iou_thresholds=iou_thresholds, min_gold_coverage=min_gold_coverage
        ),
        "duplicate_analysis": compute_duplicate_analysis(candidates, human_reviews=human_reviews),
        "editing_quality": {
            "caption_correction_count": caption_override_count,
            "caption_correction_rate": round(caption_override_count / accepted_total, 4) if accepted_total > 0 else None,
            "crop_correction_count": crop_keyframe_count,
            "human_revision_rate": round(accept_edit_n / accepted_total, 4) if accepted_total > 0 else None,
            "acceptance_without_editing_rate": round(accept_n / accepted_total, 4) if accepted_total > 0 else None,
        },
        "production_efficiency": {
            "avg_review_time_sec": avg_review_sec,
            "render_revision_count": render_revision_count,
            "render_failure_rate": round(render_failed_count / render_revision_count, 4) if render_revision_count > 0 else None,
            "delivery_total_count": delivery_total_count,
            "delivery_failure_rate": round(delivery_failed_count / delivery_total_count, 4) if delivery_total_count > 0 else None,
        },
        "transcript_evaluation": tx_eval,
        "rubric_dimensions": rubric_summary,
        "weighted_overall_score": None,
        "weighted_overall_score_note": "Intentionally omitted: rubric dimensions remain independent until justified by real evaluation evidence.",
    }
