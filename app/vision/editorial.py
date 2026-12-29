"""Advisory editorial recommendation engine — NEVER modifies Phase 4 deterministic scores."""

from __future__ import annotations

from typing import Any

from app.vision.schemas import (
    ConfidenceCategory,
    VisualAnalysisOutput,
    VisualRecommendation,
    VisualVerificationStatus,
)


def derive_visual_recommendation(
    *,
    output: VisualAnalysisOutput | None,
    frame_count: int,
    schema_valid: bool,
    unsupported_claim_count: int = 0,
) -> tuple[VisualRecommendation, str]:
    """Map validated visual output to an explainable advisory recommendation.

    Strictly advisory:
    - Never modifies Phase 4 editorial_score (0–100).
    - Never triggers auto-approval, auto-delivery, or automatic crop edits.
    """
    if frame_count < 2:
        return (
            VisualRecommendation.INSUFFICIENT_FRAMES,
            f"Only {frame_count} frame(s) extracted; minimum 2 required for visual verification.",
        )
    if output is None or not schema_valid:
        return (
            VisualRecommendation.NEEDS_VISUAL_REVIEW,
            "Structured visual output was unavailable or failed schema validation; human visual review required.",
        )

    ev = output.event_verification
    status = ev.status
    conf = ev.confidence_category

    if status == VisualVerificationStatus.INSUFFICIENT_VISUAL_EVIDENCE or conf == ConfidenceCategory.INSUFFICIENT:
        return (
            VisualRecommendation.INSUFFICIENT_FRAMES,
            "Visual evidence in sampled frames was insufficient to confirm or contradict the candidate (not treated as contradiction).",
        )
    if status == VisualVerificationStatus.CONTRADICTED:
        return (
            VisualRecommendation.VISUAL_CONTRADICTION,
            f"Visual frames contradict the transcript/audio event claim ({ev.basis_explanation[:180]}).",
        )
    if status == VisualVerificationStatus.SUPPORTED and conf in {ConfidenceCategory.HIGH, ConfidenceCategory.MEDIUM}:
        if ev.misleading_or_incomplete is True or unsupported_claim_count > 0:
            return (
                VisualRecommendation.NEEDS_VISUAL_REVIEW,
                "Event appears visually supported, but completeness flags or unverified frame citations warrant human check.",
            )
        if output.editorial_quality.vertical_edit_suitability == "poor":
            return (
                VisualRecommendation.NEEDS_VISUAL_REVIEW,
                "Event is visually supported, but vertical edit suitability was flagged poor (check framing/crop in editor).",
            )
        return (
            VisualRecommendation.VISUAL_SUPPORT_STRONG,
            f"Sampled frames support the candidate event with {conf.value} confidence (advisory only; Phase 4 score unchanged).",
        )
    if status == VisualVerificationStatus.PARTIALLY_SUPPORTED:
        return (
            VisualRecommendation.VISUAL_SUPPORT_PARTIAL,
            f"Sampled frames partially support the candidate; verify context boundaries ({output.reaction_analysis.more_context_needed}).",
        )
    return (
        VisualRecommendation.NEEDS_VISUAL_REVIEW,
        f"Visual verification status '{status.value}' with '{conf.value}' confidence requires human review.",
    )


def resolve_frame_aliases_and_validate_claims(
    output: VisualAnalysisOutput,
    *,
    alias_to_frame: dict[str, Any],
    timestamp_tolerance_sec: float = 0.25,
) -> tuple[VisualAnalysisOutput, list[dict[str, Any]], int, dict[str, Any]]:
    """Resolve short request-local aliases (F0, F1, ...) strictly back to internal real frame UUIDs.

    Never allows invented aliases, drops duplicates safely, validates timestamps against actual
    resolved frames, and keeps only real UUIDs in the returned VisualAnalysisOutput & claim rows.
    """
    alias_ts = {alias: float(f.timestamp_sec) for alias, f in alias_to_frame.items()}
    all_ts = list(alias_ts.values())
    total_resolved_refs = 0
    rejected_alias_count = 0
    duplicate_alias_count = 0

    def _resolve_refs(raw_ids: list[str], raw_ts: list[float]) -> tuple[list[str], list[str], list[float], list[float], int]:
        seen_aliases: set[str] = set()
        resolved_uuids: list[str] = []
        rejected_ids: list[str] = []
        dups = 0
        for token in raw_ids:
            key = str(token).strip().upper()
            if not key:
                continue
            if key not in alias_to_frame:
                rejected_ids.append(str(token).strip())
                continue
            if key in seen_aliases:
                dups += 1
                continue
            seen_aliases.add(key)
            resolved_uuids.append(str(alias_to_frame[key].id))
        ref_ts_pool = [alias_ts[a] for a in seen_aliases] if seen_aliases else all_ts
        valid_ts: list[float] = []
        bad_ts: list[float] = []
        for ts in raw_ts:
            if any(abs(float(ts) - ref) <= timestamp_tolerance_sec for ref in ref_ts_pool):
                valid_ts.append(round(float(ts), 3))
            else:
                bad_ts.append(float(ts))
        return resolved_uuids, rejected_ids, valid_ts, bad_ts, dups

    # Resolve event_verification references first so stored structured_output holds ONLY real UUIDs!
    ev_uuids, ev_bad, ev_vts, ev_bts, ev_dups = _resolve_refs(
        output.event_verification.supporting_frame_ids,
        output.event_verification.relevant_timestamps_sec,
    )
    total_resolved_refs += len(ev_uuids)
    rejected_alias_count += len(ev_bad)
    duplicate_alias_count += ev_dups

    updated_ev = output.event_verification.model_copy(
        update={
            "supporting_frame_ids": ev_uuids,
            "relevant_timestamps_sec": ev_vts,
        }
    )

    rows: list[dict[str, Any]] = []
    updated_claims = []
    unsupported_count = 0
    for cl in output.claims:
        v_uuids, bad_ids, valid_ts, bad_ts, dups = _resolve_refs(
            cl.supporting_frame_ids,
            cl.relevant_timestamps_sec,
        )
        total_resolved_refs += len(v_uuids)
        rejected_alias_count += len(bad_ids)
        duplicate_alias_count += dups

        refs_ok = (len(bad_ids) == 0 and len(bad_ts) == 0)
        if cl.epistemic_layer.value == "directly_visible" and (not v_uuids or not refs_ok):
            refs_ok = False
        if not refs_ok:
            unsupported_count += 1
        updated_claims.append(
            cl.model_copy(
                update={
                    "supporting_frame_ids": v_uuids,
                    "relevant_timestamps_sec": valid_ts,
                }
            )
        )
        rows.append(
            {
                "task_type": cl.task_type.value,
                "epistemic_layer": cl.epistemic_layer.value,
                "claim_text": cl.claim,
                "supporting_frame_ids": v_uuids,
                "timestamps_sec": valid_ts,
                "confidence_category": cl.confidence_category.value,
                "explanation": cl.explanation,
                "limitations": cl.limitations,
                "verified_refs": refs_ok,
                "rejected_frame_ids": bad_ids,
                "rejected_timestamps": bad_ts,
            }
        )

    resolved_output = output.model_copy(
        update={
            "event_verification": updated_ev,
            "claims": updated_claims,
        }
    )
    stats = {
        "resolved_ref_count": total_resolved_refs,
        "rejected_alias_count": rejected_alias_count,
        "duplicate_alias_dropped": duplicate_alias_count,
        "ev_rejected_aliases": ev_bad,
        "ev_rejected_timestamps": ev_bts,
    }
    return resolved_output, rows, unsupported_count, stats


def validate_claim_references(
    output: VisualAnalysisOutput,
    *,
    allowed_frame_ids: set[str],
    allowed_timestamps: list[float],
    timestamp_tolerance_sec: float = 0.25,
) -> tuple[list[dict[str, Any]], int]:
    """Legacy UUID validation helper (retained for direct callers & unit tests)."""
    rows: list[dict[str, Any]] = []
    unsupported_count = 0
    for cl in output.claims:
        valid_fids = [fid for fid in cl.supporting_frame_ids if fid in allowed_frame_ids]
        bad_fids = [fid for fid in cl.supporting_frame_ids if fid not in allowed_frame_ids]
        valid_ts = [
            round(ts, 3)
            for ts in cl.relevant_timestamps_sec
            if any(abs(ts - ref) <= timestamp_tolerance_sec for ref in allowed_timestamps)
        ]
        bad_ts = [
            ts
            for ts in cl.relevant_timestamps_sec
            if not any(abs(ts - ref) <= timestamp_tolerance_sec for ref in allowed_timestamps)
        ]
        refs_ok = (len(bad_fids) == 0 and len(bad_ts) == 0)
        if cl.epistemic_layer.value == "directly_visible" and (not valid_fids or not refs_ok):
            refs_ok = False
        if not refs_ok:
            unsupported_count += 1
        rows.append(
            {
                "task_type": cl.task_type.value,
                "epistemic_layer": cl.epistemic_layer.value,
                "claim_text": cl.claim,
                "supporting_frame_ids": valid_fids,
                "timestamps_sec": valid_ts,
                "confidence_category": cl.confidence_category.value,
                "explanation": cl.explanation,
                "limitations": cl.limitations,
                "verified_refs": refs_ok,
                "rejected_frame_ids": bad_fids,
                "rejected_timestamps": bad_ts,
            }
        )
    return rows, unsupported_count
