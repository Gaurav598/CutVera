"""Typed transcript contract and strict timing/script validation."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from app.transcription.script_analysis import ScriptClassification, classify_script

TRANSCRIPT_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class WordTiming:
    word_index: int
    text: str
    start_sec: float | None
    end_sec: float | None
    probability: float | None
    timing_status: str = "valid"  # "valid" | "invalid" | "missing"
    script_flags: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SegmentTiming:
    chunk_index: int
    segment_index: int
    start_sec: float
    end_sec: float
    text: str
    avg_logprob: float | None = None
    no_speech_prob: float | None = None
    words: tuple[WordTiming, ...] = ()
    script_flags: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChunkResult:
    chunk_index: int
    start_sec: float
    end_sec: float
    overlap_before_sec: float
    overlap_after_sec: float
    segments: tuple[SegmentTiming, ...]
    detected_language: str
    language_probability: float | None


@dataclass(frozen=True)
class ValidationReport:
    status: str  # "ok" | "review_required" (DB CHECK safe; minor edge anomalies keep warnings in issues!)
    issues: list[str]
    script_summary: dict[str, Any]
    invalid_word_count: int
    missing_word_timestamp_count: int
    out_of_order_count: int
    edge_anomaly_count: int = 0
    fatal_invalid_word_count: int = 0
    edge_anomaly_ratio: float = 0.0
    total_word_count: int = 0
    segment_validity_ok: bool = True
    timestamp_integrity_status: str = "ok"  # "ok" | "minor_edge_anomalies" | "review_required"
    asr_recognition_ok: bool = True


def validate_transcript_data(
    *,
    segments: list[SegmentTiming],
    source_duration_sec: float,
    required_output_script: str = "auto",
    duration_tolerance_sec: float = 0.5,
    max_edge_anomaly_count: int = 5,
    max_edge_anomaly_ratio: float = 0.005,
) -> ValidationReport:
    """Validate segment/word timing invariants and script safeguards without fabricating data.

    Separates:
    - ASR recognition confidence (preserved separately from timestamp edge artifacts),
    - Isolated zero-duration edge anomalies (`start == end` non-negative, finite, monotonic,
      within duration) — kept verbatim with explicit warning; tolerated ONLY when count <=
      `max_edge_anomaly_count` AND ratio <= `max_edge_anomaly_ratio`,
    - Fatal timing defects (non-finite, negative, `end < start`, out-of-order, duration overrun,
      invalid segment, or excessive edge anomalies) -> strict `review_required`.
    """
    issues: list[str] = []
    fatal_issues = 0
    invalid_words = 0
    edge_anomalies = 0
    fatal_invalid_words = 0
    missing_word_ts = 0
    out_of_order = 0
    total_words = 0
    segment_validity_ok = True
    max_allowed = max(0.0, float(source_duration_sec)) + max(0.0, float(duration_tolerance_sec))

    full_text_parts: list[str] = []
    prev_seg_start = -1.0

    for seg in segments:
        full_text_parts.append(seg.text)
        if not math.isfinite(seg.start_sec) or not math.isfinite(seg.end_sec):
            segment_validity_ok = False
            fatal_issues += 1
            issues.append(f"segment[{seg.segment_index}] has non-finite timestamp")
        else:
            if seg.start_sec < 0:
                segment_validity_ok = False
                fatal_issues += 1
                issues.append(f"segment[{seg.segment_index}] start < 0 ({seg.start_sec:.3f})")
            if seg.end_sec <= seg.start_sec:
                segment_validity_ok = False
                fatal_issues += 1
                issues.append(
                    f"segment[{seg.segment_index}] end <= start ({seg.start_sec:.3f} -> {seg.end_sec:.3f})"
                )
            if source_duration_sec > 0 and seg.end_sec > max_allowed:
                segment_validity_ok = False
                fatal_issues += 1
                issues.append(
                    f"segment[{seg.segment_index}] end exceeds source duration ({seg.end_sec:.3f} > {max_allowed:.3f})"
                )
            if seg.start_sec + 1e-6 < prev_seg_start:
                segment_validity_ok = False
                out_of_order += 1
                fatal_issues += 1
                issues.append(
                    f"segment[{seg.segment_index}] out of order ({seg.start_sec:.3f} < {prev_seg_start:.3f})"
                )
            prev_seg_start = seg.start_sec

        prev_word_start = -1.0
        for w in seg.words:
            total_words += 1
            if w.start_sec is None or w.end_sec is None:
                missing_word_ts += 1
                continue
            if not math.isfinite(w.start_sec) or not math.isfinite(w.end_sec):
                invalid_words += 1
                fatal_invalid_words += 1
                fatal_issues += 1
                issues.append(f"word[{w.word_index}] has non-finite timestamp")
                continue

            is_zero_dur_edge = (
                w.start_sec >= 0.0
                and abs(w.end_sec - w.start_sec) <= 1e-9
                and (source_duration_sec <= 0.0 or w.end_sec <= max_allowed)
                and (w.start_sec + 1e-6 >= prev_word_start)
            )
            if is_zero_dur_edge:
                invalid_words += 1
                edge_anomalies += 1
                issues.append(
                    f"edge_anomaly: word[{w.word_index}] zero-duration bounds "
                    f"({w.start_sec:.3f} -> {w.end_sec:.3f}) [preserved verbatim]"
                )
                prev_word_start = w.start_sec
                continue

            if w.start_sec < 0 or w.end_sec < w.start_sec:
                invalid_words += 1
                fatal_invalid_words += 1
                fatal_issues += 1
                issues.append(
                    f"word[{w.word_index}] invalid bounds ({w.start_sec:.3f} -> {w.end_sec:.3f})"
                )
            if source_duration_sec > 0 and w.end_sec > max_allowed:
                invalid_words += 1
                fatal_invalid_words += 1
                fatal_issues += 1
                issues.append(
                    f"word[{w.word_index}] exceeds source duration ({w.end_sec:.3f} > {max_allowed:.3f})"
                )
            if w.start_sec + 1e-6 < prev_word_start:
                out_of_order += 1
                invalid_words += 1
                fatal_invalid_words += 1
                fatal_issues += 1
                issues.append(
                    f"word[{w.word_index}] out of order ({w.start_sec:.3f} < {prev_word_start:.3f})"
                )
            prev_word_start = w.start_sec

    edge_ratio = (edge_anomalies / total_words) if total_words > 0 else 0.0
    excessive_edge_anomalies = edge_anomalies > 0 and (
        edge_anomalies > max(0, int(max_edge_anomaly_count))
        or edge_ratio > max(0.0, float(max_edge_anomaly_ratio))
    )
    if excessive_edge_anomalies:
        fatal_issues += 1
        issues.append(
            f"zero-duration edge anomaly rate exceeded tolerance "
            f"({edge_anomalies}/{total_words} = {edge_ratio * 100:.3f}%)"
        )

    script_info: ScriptClassification = classify_script(
        " ".join(full_text_parts),
        required_output_script=required_output_script,
    )
    if script_info.review_required:
        fatal_issues += 1
        issues.append(
            f"script safeguard triggered ({', '.join(script_info.flags)})"
        )

    if fatal_issues > 0:
        ts_status = "review_required"
        overall_status = "review_required"
    elif edge_anomalies > 0:
        ts_status = "minor_edge_anomalies"
        overall_status = "ok"
    else:
        ts_status = "ok"
        overall_status = "ok"

    return ValidationReport(
        status=overall_status,
        issues=issues,
        script_summary=script_info.to_dict(),
        invalid_word_count=invalid_words,
        missing_word_timestamp_count=missing_word_ts,
        out_of_order_count=out_of_order,
        edge_anomaly_count=edge_anomalies,
        fatal_invalid_word_count=fatal_invalid_words,
        edge_anomaly_ratio=round(edge_ratio, 6),
        total_word_count=total_words,
        segment_validity_ok=segment_validity_ok,
        timestamp_integrity_status=ts_status,
        asr_recognition_ok=bool(segments) and not script_info.review_required,
    )
