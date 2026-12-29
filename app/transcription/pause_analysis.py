"""Deterministic pause/silence discovery and safe clip-boundary snapping.

Never selects a boundary inside a known word interval and never silently shifts
beyond `max_snap_sec`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Sequence


@dataclass(frozen=True)
class TimeInterval:
    start: float
    end: float


@dataclass(frozen=True)
class PauseGap:
    start: float
    end: float
    duration: float
    source: str  # "words" | "vad" | "segments" | "edge"


@dataclass(frozen=True)
class SnapResult:
    requested_sec: float
    snapped_sec: float
    moved_sec: float
    snapped: bool
    side: Literal["start", "end"]
    pause: PauseGap | None
    reason: str
    review_required: bool = False


def _merge_intervals(intervals: Sequence[TimeInterval]) -> list[TimeInterval]:
    cleaned = sorted(
        (TimeInterval(float(i.start), float(i.end)) for i in intervals if i.end > i.start),
        key=lambda x: (x.start, x.end),
    )
    if not cleaned:
        return []
    merged = [cleaned[0]]
    for item in cleaned[1:]:
        prev = merged[-1]
        if item.start <= prev.end:
            merged[-1] = TimeInterval(prev.start, max(prev.end, item.end))
        else:
            merged.append(item)
    return merged


def _point_inside_any(t: float, intervals: Sequence[TimeInterval], *, eps: float = 1e-6) -> bool:
    for iv in intervals:
        if (iv.start + eps) < t < (iv.end - eps):
            return True
    return False


def find_pause_gaps(
    *,
    duration_sec: float,
    words: Sequence[TimeInterval] = (),
    segments: Sequence[TimeInterval] = (),
    vad_regions: Sequence[TimeInterval] = (),
    min_pause_sec: float = 0.25,
) -> list[PauseGap]:
    """Discover safe silence/pause gaps combining word, segment, and VAD speech intervals."""
    total = max(0.0, float(duration_sec))
    threshold = max(0.0, float(min_pause_sec))
    if total <= 0.0:
        return []

    # Busy intervals combine ALL known words (highest priority) and VAD speech/segments.
    # If word timestamps exist we treat merged words + VAD speech as occupied when both present,
    # while always refusing to land inside any known word.
    busy_sources: list[TimeInterval] = []
    source_label = "edge"
    if words:
        busy_sources.extend(words)
        source_label = "words"
    if vad_regions:
        busy_sources.extend(vad_regions)
        source_label = "vad" if not words else "words+vad"
    elif not words and segments:
        busy_sources.extend(segments)
        source_label = "segments"

    occupied = _merge_intervals(busy_sources)
    if not occupied:
        if total >= threshold:
            return [PauseGap(start=0.0, end=total, duration=total, source="edge")]
        return []

    gaps: list[PauseGap] = []
    cursor = 0.0
    for iv in occupied:
        iv_start = max(0.0, min(total, iv.start))
        iv_end = max(0.0, min(total, iv.end))
        if iv_start > cursor:
            dur = round(iv_start - cursor, 6)
            if dur >= threshold:
                gaps.append(
                    PauseGap(
                        start=round(cursor, 6),
                        end=round(iv_start, 6),
                        duration=dur,
                        source="edge" if cursor == 0.0 else source_label,
                    )
                )
        cursor = max(cursor, iv_end)

    if total > cursor:
        dur = round(total - cursor, 6)
        if dur >= threshold:
            gaps.append(
                PauseGap(
                    start=round(cursor, 6),
                    end=round(total, 6),
                    duration=dur,
                    source="edge",
                )
            )
    return gaps


def _best_point_in_pause(pause: PauseGap, requested: float, side: Literal["start", "end"]) -> float:
    """Pick a clean safe anchor inside a valid pause without cutting edge speech."""
    if pause.start <= requested <= pause.end:
        return requested
    # Leave a small natural cushion inside the pause when moving into a gap.
    pad = min(0.08, pause.duration * 0.25)
    if side == "start":
        # Prefer right before the next speech onset (pause.end - pad).
        return round(max(pause.start, pause.end - pad), 6)
    # Prefer right after the previous speech offset (pause.start + pad).
    return round(min(pause.end, pause.start + pad), 6)


def snap_boundary(
    requested_sec: float,
    *,
    side: Literal["start", "end"],
    duration_sec: float,
    words: Sequence[TimeInterval] = (),
    segments: Sequence[TimeInterval] = (),
    vad_regions: Sequence[TimeInterval] = (),
    min_pause_sec: float = 0.25,
    max_snap_sec: float = 0.5,
) -> SnapResult:
    """Snap a requested start/end boundary to a nearby safe pause.

    - Conservative default `max_snap_sec=0.5` prevents large silent boundary shifts.
    - Never selects a point strictly inside any known word interval.
    - Returns original (clamped to [0, duration_sec]) with `review_required=True` if no safe pause lies within max_snap_sec.
    """
    total = max(0.0, float(duration_sec))
    max_dist = max(0.0, float(max_snap_sec))
    req = max(0.0, min(total, float(requested_sec)))

    merged_words = _merge_intervals(words)

    # Exact file edges are always valid if not inside a word.
    if side == "start" and req == 0.0 and not _point_inside_any(0.0, merged_words):
        return SnapResult(req, 0.0, 0.0, False, side, None, "already_at_file_start")
    if side == "end" and req == total and not _point_inside_any(total, merged_words):
        return SnapResult(req, total, 0.0, False, side, None, "already_at_file_end")

    gaps = find_pause_gaps(
        duration_sec=total,
        words=words,
        segments=segments,
        vad_regions=vad_regions,
        min_pause_sec=min_pause_sec,
    )
    if not gaps:
        inside_word = _point_inside_any(req, merged_words)
        return SnapResult(
            req, req, 0.0, False, side, None, "no_valid_pause_available", review_required=inside_word
        )

    best_candidate: tuple[float, float, PauseGap] | None = None
    for gap in gaps:
        point = _best_point_in_pause(gap, req, side)
        if _point_inside_any(point, merged_words):
            continue
        dist = abs(point - req)
        if dist > max_dist + 1e-9:
            continue
        if best_candidate is None or dist < best_candidate[0]:
            best_candidate = (dist, point, gap)

    if best_candidate is None:
        return SnapResult(
            req,
            req,
            0.0,
            False,
            side,
            None,
            "no_pause_within_max_snap_distance",
            review_required=True,
        )

    dist, snapped, gap = best_candidate
    moved = round(snapped - req, 6)
    already_safe = abs(moved) < 1e-6
    return SnapResult(
        requested_sec=req,
        snapped_sec=snapped,
        moved_sec=moved,
        snapped=not already_safe,
        side=side,
        pause=gap,
        reason="already_inside_safe_pause" if already_safe else "snapped_to_safe_pause",
        review_required=False,
    )
