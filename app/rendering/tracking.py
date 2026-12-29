"""Temporal face tracking, anonymous track summaries, & stabilized crop/zoom planner.

Associates face-like detections across sampled frames without claiming biometric
identity or active-speaker identification. Track labels are strictly anonymous
within a single analysis run (`Track A`, `Track B`, `Track C`, ...).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Literal, Sequence

from app.rendering.edl import EasingType, ZoomKeyframeModel, track_index_to_label
from app.rendering.face_detector import FaceDetection

SelectionStrategy = Literal["largest_face", "center_weighted", "manual_track", "keep_full_scene"]


@dataclass(frozen=True)
class TrackSample:
    timestamp_sec: float
    x_norm: float
    y_norm: float
    w_norm: float
    h_norm: float
    confidence: float

    @property
    def cx_norm(self) -> float:
        return self.x_norm + self.w_norm / 2.0

    @property
    def cy_norm(self) -> float:
        return self.y_norm + self.h_norm / 2.0

    @property
    def area_norm(self) -> float:
        return self.w_norm * self.h_norm

    def to_dict(self) -> dict[str, float]:
        return {
            "timestamp_sec": round(self.timestamp_sec, 4),
            "x_norm": round(self.x_norm, 5),
            "y_norm": round(self.y_norm, 5),
            "w_norm": round(self.w_norm, 5),
            "h_norm": round(self.h_norm, 5),
            "confidence": round(self.confidence, 4),
        }


@dataclass(frozen=True)
class FaceTrack:
    track_index: int
    samples: tuple[TrackSample, ...]
    start_sec: float
    end_sec: float
    avg_confidence: float
    mean_area_norm: float
    center_distance_norm: float

    @property
    def track_label(self) -> str:
        return track_index_to_label(self.track_index)


@dataclass(frozen=True)
class CropPoint:
    timestamp_sec: float
    center_x_norm: float
    center_y_norm: float
    confidence: float
    is_fallback: bool = False
    reason: str = "tracked"


@dataclass(frozen=True)
class StabilizedCropPlan:
    strategy: SelectionStrategy
    selected_track_index: int | None
    points: tuple[CropPoint, ...]
    fallback_events: tuple[dict[str, Any], ...]
    coverage_ratio: float
    review_required: bool
    scene_cuts_applied: tuple[float, ...] = field(default_factory=tuple)


def summarize_face_tracks(tracks: Sequence[FaceTrack], duration_sec: float) -> list[dict[str, Any]]:
    """Serialize anonymous per-track metadata (`Track A`, `Track B`, ...) for Editor & QA."""
    dur = max(0.1, float(duration_sec))
    summaries: list[dict[str, Any]] = []
    for tr in tracks:
        vis_span = max(0.0, tr.end_sec - tr.start_sec)
        mean_cx = sum(s.cx_norm for s in tr.samples) / max(1, len(tr.samples))
        mean_cy = sum(s.cy_norm for s in tr.samples) / max(1, len(tr.samples))
        summaries.append(
            {
                "track_index": tr.track_index,
                "track_label": tr.track_label,
                "entry_sec": round(tr.start_sec, 3),
                "exit_sec": round(tr.end_sec, 3),
                "visibility_ratio": round(min(1.0, vis_span / dur), 4),
                "detection_count": len(tr.samples),
                "avg_confidence": round(tr.avg_confidence, 4),
                "mean_area_norm": round(tr.mean_area_norm, 5),
                "center_distance_norm": round(tr.center_distance_norm, 5),
                "mean_cx_norm": round(mean_cx, 4),
                "mean_cy_norm": round(mean_cy, 4),
            }
        )
    return summaries


def apply_easing(frac: float, easing: EasingType = "ease_in_out") -> float:
    """Apply smooth bounded easing curve to normalized progress `frac` in [0, 1]."""
    x = max(0.0, min(1.0, float(frac)))
    if easing == "linear":
        return x
    if easing == "ease_in":
        return x * x
    if easing == "ease_out":
        return 1.0 - (1.0 - x) * (1.0 - x)
    # smoothstep cubic ease_in_out
    return x * x * (3.0 - 2.0 * x)


def compute_max_safe_zoom(
    *,
    src_width: int,
    src_height: int,
    crop_width: int,
    crop_height: int,
    out_width: int,
    out_height: int,
    requested_max: float = 1.25,
    prevent_upscale: bool = True,
) -> float:
    """Guard zoom factor so reframing avoids excessive soft upscaling past source resolution."""
    req = max(1.0, min(1.5, float(requested_max)))
    if not prevent_upscale:
        return round(req, 3)
    # Allow mild editorial punch-in even on 1080p vertical crops (608->1080), while preventing heavy degradation.
    min_dim_ratio = min(crop_width / max(1, out_width), crop_height / max(1, out_height))
    if min_dim_ratio >= 1.0:
        safe_cap = min(req, max(1.0, min_dim_ratio))
    elif src_height >= 1000:
        # 1080p landscape cropped to 9:16 tolerates up to ~1.22x editorial punch-in cleanly.
        safe_cap = min(req, 1.22)
    else:
        # Sub-1080p sources stay conservative.
        safe_cap = min(req, 1.12)
    return round(max(1.0, safe_cap), 3)


def suggest_zoom_keyframes(
    *,
    duration_sec: float,
    enabled: bool,
    max_zoom: float = 1.16,
    focus_cx: float = 0.5,
    focus_cy: float = 0.42,
) -> list[ZoomKeyframeModel]:
    """Generate restrained editorial auto-zoom suggestions (subtle push-in & settle)."""
    dur = max(0.5, float(duration_sec))
    if not enabled or max_zoom <= 1.02 or dur < 4.0:
        return []
    z_peak = round(min(1.22, max(1.04, max_zoom)), 3)
    fx = round(max(0.15, min(0.85, focus_cx)), 4)
    fy = round(max(0.15, min(0.85, focus_cy)), 4)
    t_mid1 = round(min(dur * 0.35, 10.0), 2)
    t_mid2 = round(max(t_mid1 + 1.0, min(dur * 0.72, dur - 2.0)), 2)
    return [
        ZoomKeyframeModel(timestamp_sec=0.0, zoom_factor=1.0, focus_x_norm=fx, focus_y_norm=fy, easing="ease_out", source="auto_suggestion"),
        ZoomKeyframeModel(timestamp_sec=t_mid1, zoom_factor=z_peak, focus_x_norm=fx, focus_y_norm=fy, easing="ease_in_out", source="auto_suggestion"),
        ZoomKeyframeModel(timestamp_sec=t_mid2, zoom_factor=z_peak, focus_x_norm=fx, focus_y_norm=fy, easing="ease_in_out", source="auto_suggestion"),
        ZoomKeyframeModel(timestamp_sec=round(dur, 2), zoom_factor=1.0, focus_x_norm=fx, focus_y_norm=fy, easing="ease_in_out", source="auto_suggestion"),
    ]


def build_zoom_points(
    *,
    duration_sec: float,
    zoom_keyframes: Sequence[ZoomKeyframeModel],
    max_safe_zoom: float = 1.25,
    intro_zoom_in_sec: float = 0.0,
    outro_zoom_out_sec: float = 0.0,
    step_sec: float = 0.5,
) -> tuple[tuple[float, float, float, float], ...]:
    """Sample eased `(timestamp_sec, zoom_factor, focus_x, focus_y)` trajectory capped safely."""
    dur = max(0.1, float(duration_sec))
    cap = max(1.0, min(1.5, float(max_safe_zoom)))
    kfs = sorted(zoom_keyframes, key=lambda k: k.timestamp_sec)

    has_intro = intro_zoom_in_sec > 0.05 and cap >= 1.05
    has_outro = outro_zoom_out_sec > 0.05 and cap >= 1.05
    if not kfs and not has_intro and not has_outro:
        return ()

    def _eval_kf(t: float) -> tuple[float, float, float]:
        if not kfs:
            return 1.0, 0.5, 0.5
        if t <= kfs[0].timestamp_sec:
            return min(cap, kfs[0].zoom_factor), kfs[0].focus_x_norm, kfs[0].focus_y_norm
        if t >= kfs[-1].timestamp_sec:
            return min(cap, kfs[-1].zoom_factor), kfs[-1].focus_x_norm, kfs[-1].focus_y_norm
        for i in range(1, len(kfs)):
            a, b = kfs[i - 1], kfs[i]
            if t <= b.timestamp_sec:
                raw_frac = (t - a.timestamp_sec) / max(1e-6, b.timestamp_sec - a.timestamp_sec)
                e = apply_easing(raw_frac, b.easing)
                z = a.zoom_factor + (b.zoom_factor - a.zoom_factor) * e
                fx = a.focus_x_norm + (b.focus_x_norm - a.focus_x_norm) * e
                fy = a.focus_y_norm + (b.focus_y_norm - a.focus_y_norm) * e
                return min(cap, max(1.0, z)), fx, fy
        return 1.0, 0.5, 0.5

    pts: list[tuple[float, float, float, float]] = []
    t = 0.0
    while t <= dur + 1e-4:
        tt = min(dur, round(t, 4))
        z, fx, fy = _eval_kf(tt)
        if has_intro and tt < intro_zoom_in_sec:
            e = apply_easing(tt / intro_zoom_in_sec, "ease_out")
            z = min(cap, z + (1.0 - e) * min(0.10, cap - 1.0))
        if has_outro and tt > dur - outro_zoom_out_sec:
            e = apply_easing((tt - (dur - outro_zoom_out_sec)) / outro_zoom_out_sec, "ease_in_out")
            z = min(cap, z + e * min(0.08, cap - 1.0))
        pts.append((tt, round(z, 4), round(fx, 4), round(fy, 4)))
        if tt >= dur:
            break
        t += max(0.15, float(step_sec))
    return tuple(pts)


def project_face_boxes_to_canvas(
    tracks: Sequence[FaceTrack],
    *,
    src_width: int,
    src_height: int,
    gameplay_crop: Any | None,
    out_width: int,
    out_height: int,
    layout_mode: str,
) -> list[tuple[float, float, float, float]]:
    """Project representative detected face boxes into normalized output canvas coordinates."""
    if not tracks or src_width <= 0 or src_height <= 0 or out_width <= 0 or out_height <= 0:
        return []
    boxes: list[tuple[float, float, float, float]] = []
    for tr in tracks:
        if tr.avg_confidence < 0.5 or not tr.samples:
            continue
        mx = sum(s.x_norm for s in tr.samples) / len(tr.samples)
        my = sum(s.y_norm for s in tr.samples) / len(tr.samples)
        mw = sum(s.w_norm for s in tr.samples) / len(tr.samples)
        mh = sum(s.h_norm for s in tr.samples) / len(tr.samples)
        if layout_mode == "portrait_fit":
            # Compute letterboxed foreground rectangle inside output canvas.
            scale = min(out_width / src_width, out_height / src_height)
            fg_w = src_width * scale
            fg_h = src_height * scale
            off_x = (out_width - fg_w) / 2.0
            off_y = (out_height - fg_h) / 2.0
            ox = (off_x + mx * fg_w) / out_width
            oy = (off_y + my * fg_h) / out_height
            ow = (mw * fg_w) / out_width
            oh = (mh * fg_h) / out_height
            boxes.append((round(ox, 4), round(oy, 4), round(ow, 4), round(oh, 4)))
        elif gameplay_crop is not None:
            sx = mx * src_width
            sy = my * src_height
            sw = mw * src_width
            sh = mh * src_height
            rx = (sx - gameplay_crop.x) / max(1, gameplay_crop.w)
            ry = (sy - gameplay_crop.y) / max(1, gameplay_crop.h)
            rw = sw / max(1, gameplay_crop.w)
            rh = sh / max(1, gameplay_crop.h)
            if rx + rw > 0.0 and rx < 1.0 and ry + rh > 0.0 and ry < 1.0:
                boxes.append((round(max(0.0, rx), 4), round(max(0.0, ry), 4), round(min(1.0, rw), 4), round(min(1.0, rh), 4)))
    return boxes


def _rect_iou(a: TrackSample, b: TrackSample) -> float:
    ax1, ay1, ax2, ay2 = a.x_norm, a.y_norm, a.x_norm + a.w_norm, a.y_norm + a.h_norm
    bx1, by1, bx2, by2 = b.x_norm, b.y_norm, b.x_norm + b.w_norm, b.y_norm + b.h_norm
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    union = a.area_norm + b.area_norm - inter
    return inter / union if union > 0.0 else 0.0


def build_face_tracks(
    detections: Sequence[FaceDetection],
    *,
    scene_cuts: Sequence[float] = (),
    max_gap_sec: float = 1.5,
    min_iou: float = 0.15,
    max_center_disp: float = 0.25,
) -> list[FaceTrack]:
    """Group face detections into temporal tracks, hard-breaking across scene cuts."""
    if not detections:
        return []
    cuts = sorted(float(c) for c in scene_cuts)
    ordered = sorted(detections, key=lambda d: (d.timestamp_sec, -d.confidence))

    active: list[list[TrackSample]] = []
    finished: list[list[TrackSample]] = []

    def _crossed_cut(t0: float, t1: float) -> bool:
        return any(t0 < c <= t1 for c in cuts)

    for det in ordered:
        sample = TrackSample(
            timestamp_sec=det.timestamp_sec,
            x_norm=det.x_norm,
            y_norm=det.y_norm,
            w_norm=det.w_norm,
            h_norm=det.h_norm,
            confidence=det.confidence,
        )
        still_active: list[list[TrackSample]] = []
        for tr in active:
            last = tr[-1]
            if (sample.timestamp_sec - last.timestamp_sec) > max_gap_sec or _crossed_cut(
                last.timestamp_sec, sample.timestamp_sec
            ):
                finished.append(tr)
            else:
                still_active.append(tr)
        active = still_active

        best_idx = -1
        best_score = -1.0
        for idx, tr in enumerate(active):
            last = tr[-1]
            if last.timestamp_sec == sample.timestamp_sec:
                continue
            iou = _rect_iou(last, sample)
            disp = math.hypot(sample.cx_norm - last.cx_norm, sample.cy_norm - last.cy_norm)
            size_ratio = min(sample.area_norm, last.area_norm) / max(sample.area_norm, last.area_norm, 1e-6)
            if iou < min_iou and disp > max_center_disp:
                continue
            assoc = iou * 0.55 + max(0.0, 1.0 - disp / max_center_disp) * 0.3 + size_ratio * 0.15
            if assoc > best_score:
                best_score = assoc
                best_idx = idx

        if best_idx >= 0:
            active[best_idx].append(sample)
        else:
            active.append([sample])

    all_raw = finished + active
    tracks: list[FaceTrack] = []
    for t_idx, raw in enumerate(sorted(all_raw, key=lambda r: (r[0].timestamp_sec, -len(r)))):
        avg_conf = sum(s.confidence for s in raw) / len(raw)
        mean_area = sum(s.area_norm for s in raw) / len(raw)
        mean_cd = sum(math.hypot(s.cx_norm - 0.5, s.cy_norm - 0.5) for s in raw) / len(raw)
        tracks.append(
            FaceTrack(
                track_index=t_idx,
                samples=tuple(raw),
                start_sec=raw[0].timestamp_sec,
                end_sec=raw[-1].timestamp_sec,
                avg_confidence=round(avg_conf, 4),
                mean_area_norm=round(mean_area, 5),
                center_distance_norm=round(mean_cd, 5),
            )
        )
    return tracks


def select_track(
    tracks: Sequence[FaceTrack],
    *,
    strategy: SelectionStrategy = "largest_face",
    manual_track_index: int | None = None,
    min_track_confidence: float = 0.5,
) -> FaceTrack | None:
    """Select target face track cleanly without claiming active-speaker identity."""
    if strategy == "keep_full_scene":
        return None
    eligible = [t for t in tracks if t.avg_confidence >= min_track_confidence]
    if not eligible:
        return None
    if strategy == "manual_track":
        if manual_track_index is None:
            return None
        for t in eligible:
            if t.track_index == manual_track_index:
                return t
        return None
    if strategy == "center_weighted":
        return max(
            eligible,
            key=lambda t: (
                t.mean_area_norm * 0.45
                + max(0.0, 1.0 - t.center_distance_norm * 1.4) * 0.40
                + t.avg_confidence * 0.15
            ),
        )
    return max(eligible, key=lambda t: (t.mean_area_norm, len(t.samples), t.avg_confidence))


def stabilize_crop_track(
    *,
    duration_sec: float,
    tracks: Sequence[FaceTrack],
    strategy: SelectionStrategy = "largest_face",
    manual_track_index: int | None = None,
    scene_cuts: Sequence[float] = (),
    min_track_confidence: float = 0.5,
    smoothing_alpha: float = 0.25,
    dead_zone_ratio: float = 0.03,
    max_speed_norm_per_sec: float = 0.45,
    hold_loss_sec: float = 1.0,
    fallback_cx_norm: float = 0.5,
    fallback_cy_norm: float = 0.5,
    step_sec: float = 0.5,
) -> StabilizedCropPlan:
    """Produce a jitter-free, scene-cut-aware, loss-resilient crop trajectory."""
    dur = max(0.1, float(duration_sec))
    chosen = select_track(
        tracks,
        strategy=strategy,
        manual_track_index=manual_track_index,
        min_track_confidence=min_track_confidence,
    )
    if chosen is None or strategy == "keep_full_scene":
        return StabilizedCropPlan(
            strategy=strategy,
            selected_track_index=None,
            points=(
                CropPoint(0.0, fallback_cx_norm, fallback_cy_norm, 0.0, True, "no_reliable_face_fallback"),
                CropPoint(round(dur, 4), fallback_cx_norm, fallback_cy_norm, 0.0, True, "no_reliable_face_fallback"),
            ),
            fallback_events=(
                {"timestamp_sec": 0.0, "reason": "keep_full_scene" if strategy == "keep_full_scene" else "no_reliable_face_track"},
            ),
            coverage_ratio=0.0,
            review_required=strategy != "keep_full_scene",
            scene_cuts_applied=tuple(scene_cuts),
        )

    cuts = sorted(float(c) for c in scene_cuts)
    samples = chosen.samples
    cur_cx = samples[0].cx_norm
    cur_cy = samples[0].cy_norm
    last_good_t = samples[0].timestamp_sec
    last_t = 0.0
    tracked_steps = 0
    total_steps = 0
    points: list[CropPoint] = []
    fallbacks: list[dict[str, Any]] = []
    in_fallback = False

    def _interp_sample(t: float) -> TrackSample | None:
        if t < samples[0].timestamp_sec - hold_loss_sec or t > samples[-1].timestamp_sec + hold_loss_sec:
            return None
        for i in range(len(samples)):
            if samples[i].timestamp_sec >= t:
                if i == 0:
                    return samples[0] if (samples[0].timestamp_sec - t) <= hold_loss_sec else None
                a, b = samples[i - 1], samples[i]
                if (b.timestamp_sec - a.timestamp_sec) > (hold_loss_sec * 2.5):
                    return None
                frac = (t - a.timestamp_sec) / max(1e-6, b.timestamp_sec - a.timestamp_sec)
                return TrackSample(
                    timestamp_sec=t,
                    x_norm=a.x_norm + (b.x_norm - a.x_norm) * frac,
                    y_norm=a.y_norm + (b.y_norm - a.y_norm) * frac,
                    w_norm=a.w_norm + (b.w_norm - a.w_norm) * frac,
                    h_norm=a.h_norm + (b.h_norm - a.h_norm) * frac,
                    confidence=a.confidence + (b.confidence - a.confidence) * frac,
                )
        if (t - samples[-1].timestamp_sec) <= hold_loss_sec:
            return samples[-1]
        return None

    t = 0.0
    while t <= dur + 1e-4:
        tt = min(dur, round(t, 4))
        total_steps += 1
        dt = max(0.05, tt - last_t)
        hit_cut = any(last_t < c <= tt for c in cuts)
        target = _interp_sample(tt)

        if target is not None and target.confidence >= min_track_confidence:
            tracked_steps += 1
            last_good_t = tt
            in_fallback = False
            tx, ty = target.cx_norm, target.cy_norm
            if hit_cut:
                cur_cx, cur_cy = tx, ty
                reason = "scene_cut_reset"
            else:
                dx, dy = tx - cur_cx, ty - cur_cy
                if abs(dx) < dead_zone_ratio:
                    dx = 0.0
                if abs(dy) < dead_zone_ratio:
                    dy = 0.0
                step_x = dx * smoothing_alpha
                step_y = dy * smoothing_alpha
                max_move = max_speed_norm_per_sec * dt
                mag = math.hypot(step_x, step_y)
                if mag > max_move > 0:
                    step_x *= max_move / mag
                    step_y *= max_move / mag
                cur_cx = max(0.0, min(1.0, cur_cx + step_x))
                cur_cy = max(0.0, min(1.0, cur_cy + step_y))
                reason = "tracked"
            points.append(
                CropPoint(tt, round(cur_cx, 5), round(cur_cy, 5), round(target.confidence, 4), False, reason)
            )
        else:
            gap = tt - last_good_t
            if gap <= hold_loss_sec:
                points.append(
                    CropPoint(tt, round(cur_cx, 5), round(cur_cy, 5), 0.0, True, "hold_previous_crop")
                )
            else:
                if not in_fallback:
                    in_fallback = True
                    fallbacks.append({"timestamp_sec": tt, "reason": "tracking_lost_return_to_center"})
                dx = fallback_cx_norm - cur_cx
                dy = fallback_cy_norm - cur_cy
                max_move = max_speed_norm_per_sec * dt * 0.5
                mag = math.hypot(dx, dy)
                if mag > max_move > 0:
                    cur_cx += dx * (max_move / mag)
                    cur_cy += dy * (max_move / mag)
                else:
                    cur_cx, cur_cy = fallback_cx_norm, fallback_cy_norm
                points.append(
                    CropPoint(tt, round(cur_cx, 5), round(cur_cy, 5), 0.0, True, "fallback_center")
                )

        last_t = tt
        if tt >= dur:
            break
        t += max(0.1, float(step_sec))

    coverage = round(tracked_steps / max(1, total_steps), 4)
    return StabilizedCropPlan(
        strategy=strategy,
        selected_track_index=chosen.track_index,
        points=tuple(points),
        fallback_events=tuple(fallbacks),
        coverage_ratio=coverage,
        review_required=coverage < 0.6 or len(fallbacks) > 0,
        scene_cuts_applied=tuple(cuts),
    )


def interpolate_center_at(points: Sequence[CropPoint], t_sec: float) -> tuple[float, float]:
    if not points:
        return 0.5, 0.5
    if t_sec <= points[0].timestamp_sec:
        return points[0].center_x_norm, points[0].center_y_norm
    if t_sec >= points[-1].timestamp_sec:
        return points[-1].center_x_norm, points[-1].center_y_norm
    for i in range(1, len(points)):
        a, b = points[i - 1], points[i]
        if t_sec <= b.timestamp_sec:
            frac = (t_sec - a.timestamp_sec) / max(1e-6, b.timestamp_sec - a.timestamp_sec)
            return (
                round(a.center_x_norm + (b.center_x_norm - a.center_x_norm) * frac, 5),
                round(a.center_y_norm + (b.center_y_norm - a.center_y_norm) * frac, 5),
            )
    return points[-1].center_x_norm, points[-1].center_y_norm
