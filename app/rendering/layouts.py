"""6-mode typed composition & layout engine enforcing valid geometry & facecam exclusion.

Never guesses GTA HUD boxes or camera ROIs — flags ambiguous layouts for human review.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Sequence

from app.rendering.tracking import CropPoint, FaceTrack, StabilizedCropPlan

LayoutMode = Literal[
    "portrait_fill",
    "portrait_fit",
    "stacked_split",
    "gaming_facecam",
    "speaker_focus",
    "manual_crop",
]


@dataclass(frozen=True)
class NormalizedRect:
    x: float
    y: float
    w: float
    h: float

    def validate(self) -> None:
        if not (0.0 <= self.x < 1.0 and 0.0 <= self.y < 1.0):
            raise ValueError(f"NormalizedRect origin out of [0,1): ({self.x}, {self.y})")
        if not (0.0 < self.w <= 1.0 and 0.0 < self.h <= 1.0):
            raise ValueError(f"NormalizedRect size out of (0,1]: ({self.w}, {self.h})")
        if self.x + self.w > 1.0001 or self.y + self.h > 1.0001:
            raise ValueError("NormalizedRect extends beyond source frame bounds.")

    def to_even_pixels(self, src_w: int, src_h: int) -> "PixelRect":
        x = max(0, min(src_w - 2, int(round(self.x * src_w)) // 2 * 2))
        y = max(0, min(src_h - 2, int(round(self.y * src_h)) // 2 * 2))
        w = max(2, min(src_w - x, int(round(self.w * src_w)) // 2 * 2))
        h = max(2, min(src_h - y, int(round(self.h * src_h)) // 2 * 2))
        return PixelRect(x=x, y=y, w=w, h=h)


@dataclass(frozen=True)
class PixelRect:
    x: int
    y: int
    w: int
    h: int

    def inside(self, src_w: int, src_h: int) -> bool:
        return (
            self.x >= 0
            and self.y >= 0
            and self.w >= 2
            and self.h >= 2
            and (self.x + self.w) <= src_w
            and (self.y + self.h) <= src_h
        )


@dataclass(frozen=True)
class CropKeyframe:
    timestamp_sec: float
    crop: NormalizedRect


@dataclass(frozen=True)
class LayoutRequest:
    mode: LayoutMode = "portrait_fit"
    split_ratio: float = 0.62  # Top gameplay share for stacked_split
    facecam_roi: NormalizedRect | None = None
    gameplay_roi: NormalizedRect | None = None
    manual_crop: NormalizedRect | None = None
    manual_keyframes: tuple[CropKeyframe, ...] = ()
    exclusion_regions: tuple[NormalizedRect, ...] = ()
    safe_regions: tuple[NormalizedRect, ...] = ()
    background_blur_sigma: int = 24
    blur_dim_brightness: float = -0.12
    border_px: int = 4
    facecam_margin_px: int = 24
    facecam_scale_width_ratio: float = 0.42  # gaming_facecam overlay width share
    multi_face_split: bool = False  # Anonymous two-face podcast stacked split


@dataclass(frozen=True)
class LayoutPlan:
    mode: LayoutMode
    src_width: int
    src_height: int
    out_width: int
    out_height: int
    gameplay_crop: PixelRect | None
    facecam_crop: PixelRect | None
    gameplay_target: PixelRect | None
    facecam_target: PixelRect | None
    crop_points: tuple[CropPoint, ...]
    background_blur_sigma: int
    border_px: int
    degraded_to_fit: bool
    review_required: bool
    notes: tuple[str, ...] = field(default_factory=tuple)
    blur_dim_brightness: float = -0.12
    zoom_points: tuple[tuple[float, float, float, float], ...] = ()
    max_safe_zoom: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "src_width": self.src_width,
            "src_height": self.src_height,
            "out_width": self.out_width,
            "out_height": self.out_height,
            "gameplay_crop": asdict(self.gameplay_crop) if self.gameplay_crop else None,
            "facecam_crop": asdict(self.facecam_crop) if self.facecam_crop else None,
            "gameplay_target": asdict(self.gameplay_target) if self.gameplay_target else None,
            "facecam_target": asdict(self.facecam_target) if self.facecam_target else None,
            "crop_point_count": len(self.crop_points),
            "background_blur_sigma": self.background_blur_sigma,
            "blur_dim_brightness": self.blur_dim_brightness,
            "border_px": self.border_px,
            "zoom_point_count": len(self.zoom_points),
            "max_safe_zoom": self.max_safe_zoom,
            "degraded_to_fit": self.degraded_to_fit,
            "review_required": self.review_required,
            "notes": list(self.notes),
        }


def _compute_aspect_crop(src_w: int, src_h: int, target_ar: float, cx_norm: float = 0.5, cy_norm: float = 0.5) -> PixelRect:
    """Compute the largest even-sized aspect-ratio-correct crop centered around `(cx_norm, cy_norm)`."""
    src_ar = src_w / max(1, src_h)
    if src_ar >= target_ar:
        ch = src_h
        cw = int(round(ch * target_ar))
    else:
        cw = src_w
        ch = int(round(cw / target_ar))
    cw = max(2, min(src_w, cw // 2 * 2))
    ch = max(2, min(src_h, ch // 2 * 2))
    cx = int(round(max(0.0, min(1.0, cx_norm)) * src_w))
    cy = int(round(max(0.0, min(1.0, cy_norm)) * src_h))
    x = max(0, min(src_w - cw, (cx - cw // 2) // 2 * 2))
    y = max(0, min(src_h - ch, (cy - ch // 2) // 2 * 2))
    return PixelRect(x=x, y=y, w=cw, h=ch)


def _rects_overlap(a: PixelRect, b: PixelRect) -> bool:
    return not (
        (a.x + a.w) <= b.x or (b.x + b.w) <= a.x or (a.y + a.h) <= b.y or (b.y + b.h) <= a.y
    )


def _exclude_facecam_from_gameplay(
    gp_crop: PixelRect,
    fc_crop: PixelRect,
    src_w: int,
    src_h: int,
    target_ar: float,
) -> tuple[PixelRect, bool]:
    """Shift or shrink gameplay crop to avoid including a known facecam overlay box."""
    if not _rects_overlap(gp_crop, fc_crop):
        return gp_crop, False
    # Prefer shifting horizontally away from corner facecam first.
    if fc_crop.x >= src_w // 2:
        shifted_x = max(0, (fc_crop.x - gp_crop.w) // 2 * 2)
        cand = PixelRect(shifted_x, gp_crop.y, gp_crop.w, gp_crop.h)
        if not _rects_overlap(cand, fc_crop) and cand.inside(src_w, src_h):
            return cand, True
        # Shrink width to end cleanly before facecam left edge.
        max_w = max(2, (fc_crop.x - 4) // 2 * 2)
        if max_w >= src_w * 0.4:
            nh = max(2, min(src_h, int(round(max_w / target_ar)) // 2 * 2))
            ny = max(0, min(src_h - nh, (gp_crop.y) // 2 * 2))
            return PixelRect(0, ny, max_w, nh), True
    else:
        right_start = min(src_w - 2, (fc_crop.x + fc_crop.w + 4 + 1) // 2 * 2)
        avail_w = max(2, (src_w - right_start) // 2 * 2)
        if avail_w >= src_w * 0.4:
            cw = min(gp_crop.w, avail_w)
            nh = max(2, min(src_h, int(round(cw / target_ar)) // 2 * 2))
            return PixelRect(right_start, gp_crop.y, cw, nh), True
    return gp_crop, False


def build_layout_plan(
    req: LayoutRequest,
    *,
    src_width: int,
    src_height: int,
    out_width: int,
    out_height: int,
    track_plan: StabilizedCropPlan | None = None,
    face_tracks: Sequence[FaceTrack] = (),
) -> LayoutPlan:
    """Resolve a validated, aspect-ratio-safe composition plan for any of the 6 layout modes."""
    if src_width < 16 or src_height < 16 or out_width < 16 or out_height < 16:
        raise ValueError("Invalid video dimensions for layout planning.")
    out_ar = out_width / out_height
    notes: list[str] = []
    review_req = False
    degraded = False

    if req.manual_keyframes:
        # Manual keyframes override automated tracking cleanly.
        kfs = sorted(req.manual_keyframes, key=lambda k: k.timestamp_sec)
        for kf in kfs:
            kf.crop.validate()
        pts = tuple(
            CropPoint(kf.timestamp_sec, kf.crop.x + kf.crop.w / 2.0, kf.crop.y + kf.crop.h / 2.0, 1.0, False, "manual_keyframe")
            for kf in kfs
        )
        base_crop = kfs[0].crop.to_even_pixels(src_width, src_height)
        notes.append(f"Applied {len(kfs)} manual crop keyframe(s).")
        return LayoutPlan(
            mode="manual_crop",
            src_width=src_width, src_height=src_height,
            out_width=out_width, out_height=out_height,
            gameplay_crop=base_crop, facecam_crop=None,
            gameplay_target=PixelRect(0, 0, out_width, out_height), facecam_target=None,
            crop_points=pts,
            background_blur_sigma=req.background_blur_sigma, border_px=req.border_px,
            degraded_to_fit=False, review_required=False, notes=tuple(notes),
        )

    if req.mode == "manual_crop":
        if req.manual_crop is None:
            raise ValueError("manual_crop layout requires an explicit NormalizedRect.")
        req.manual_crop.validate()
        px = req.manual_crop.to_even_pixels(src_width, src_height)
        return LayoutPlan(
            mode="manual_crop",
            src_width=src_width, src_height=src_height,
            out_width=out_width, out_height=out_height,
            gameplay_crop=px, facecam_crop=None,
            gameplay_target=PixelRect(0, 0, out_width, out_height), facecam_target=None,
            crop_points=(),
            background_blur_sigma=req.background_blur_sigma, border_px=req.border_px,
            degraded_to_fit=False, review_required=False, notes=("Explicit manual crop.",),
        )

    if req.multi_face_split:
        # Anonymous multi-face podcast split: pick the two largest distinct face tracks (no identity claim).
        eligible = sorted(
            [t for t in face_tracks if t.avg_confidence >= 0.5 and t.samples],
            key=lambda t: (t.mean_area_norm, len(t.samples)),
            reverse=True,
        )
        # Filter out temporally overlapping duplicates at the same screen region (mean center dist >= 0.18).
        picked: list[FaceTrack] = []
        for cand in eligible:
            cx_c = sum(s.cx_norm for s in cand.samples) / len(cand.samples)
            cy_c = sum(s.cy_norm for s in cand.samples) / len(cand.samples)
            too_close = False
            for p in picked:
                cx_p = sum(s.cx_norm for s in p.samples) / len(p.samples)
                cy_p = sum(s.cy_norm for s in p.samples) / len(p.samples)
                if ((cx_c - cx_p) ** 2 + (cy_c - cy_p) ** 2) ** 0.5 < 0.18:
                    too_close = True
                    break
            if not too_close:
                picked.append(cand)
            if len(picked) >= 2:
                break
        if len(picked) >= 2:
            top_h = (out_height // 2) // 2 * 2
            bot_h = out_height - top_h
            half_ar = out_width / max(1, top_h)
            c0 = picked[0]
            c1 = picked[1]
            cx0 = sum(s.cx_norm for s in c0.samples) / len(c0.samples)
            cy0 = sum(s.cy_norm for s in c0.samples) / len(c0.samples)
            cx1 = sum(s.cx_norm for s in c1.samples) / len(c1.samples)
            cy1 = sum(s.cy_norm for s in c1.samples) / len(c1.samples)
            # Order top/bottom left-to-right deterministically for visual consistency.
            if cx0 > cx1:
                cx0, cy0, cx1, cy1 = cx1, cy1, cx0, cy0
                lbl_top, lbl_bot = c1.track_label, c0.track_label
            else:
                lbl_top, lbl_bot = c0.track_label, c1.track_label
            return LayoutPlan(
                mode="stacked_split",
                src_width=src_width, src_height=src_height,
                out_width=out_width, out_height=out_height,
                gameplay_crop=_compute_aspect_crop(src_width, src_height, half_ar, cx0, cy0),
                facecam_crop=_compute_aspect_crop(src_width, src_height, half_ar, cx1, cy1),
                gameplay_target=PixelRect(0, 0, out_width, top_h),
                facecam_target=PixelRect(0, top_h, out_width, bot_h),
                crop_points=(),
                background_blur_sigma=req.background_blur_sigma,
                blur_dim_brightness=req.blur_dim_brightness,
                border_px=max(2, req.border_px),
                degraded_to_fit=False,
                review_required=True,
                notes=(f"Anonymous multi-face split ({lbl_top} / {lbl_bot}); no active-speaker identity matching.",),
            )
        notes.append("multi_face_split requested but <2 spatially distinct face tracks found; falling back.")

    if req.mode == "portrait_fit":
        return LayoutPlan(
            mode="portrait_fit",
            src_width=src_width, src_height=src_height,
            out_width=out_width, out_height=out_height,
            gameplay_crop=PixelRect(0, 0, src_width, src_height), facecam_crop=None,
            gameplay_target=PixelRect(0, 0, out_width, out_height), facecam_target=None,
            crop_points=(),
            background_blur_sigma=req.background_blur_sigma, border_px=0,
            degraded_to_fit=False, review_required=False,
            notes=("Full landscape preserved over dimmed blurred background fill.",),
            blur_dim_brightness=req.blur_dim_brightness,
        )

    if req.mode in {"portrait_fill", "speaker_focus"}:
        cx_n = 0.5
        cy_n = 0.5
        pts: tuple[CropPoint, ...] = ()
        if track_plan is not None and track_plan.points:
            pts = track_plan.points
            if track_plan.selected_track_index is not None:
                cx_n = pts[0].center_x_norm
                cy_n = pts[0].center_y_norm
            if track_plan.review_required:
                review_req = True
                notes.append("Face tracking coverage limited or fallback occurred; review framing.")
        elif req.mode == "speaker_focus":
            # Never pretend active-speaker framing worked with zero face track!
            review_req = True
            degraded = True
            notes.append("No reliable face track for speaker_focus; degraded safely to portrait_fit.")
            return LayoutPlan(
                mode="portrait_fit",
                src_width=src_width, src_height=src_height,
                out_width=out_width, out_height=out_height,
                gameplay_crop=PixelRect(0, 0, src_width, src_height), facecam_crop=None,
                gameplay_target=PixelRect(0, 0, out_width, out_height), facecam_target=None,
                crop_points=(),
                background_blur_sigma=req.background_blur_sigma, border_px=0,
                degraded_to_fit=True, review_required=True, notes=tuple(notes),
            )
        if req.mode == "speaker_focus":
            notes.append("Tracks selected face region only (no active-speaker identity matching).")
        crop = _compute_aspect_crop(src_width, src_height, out_ar, cx_n, cy_n)
        for ex in req.exclusion_regions:
            ex.validate()
            ex_px = ex.to_even_pixels(src_width, src_height)
            crop, shifted = _exclude_facecam_from_gameplay(crop, ex_px, src_width, src_height, out_ar)
            if shifted:
                notes.append("Shifted crop to avoid configured exclusion region.")
        return LayoutPlan(
            mode=req.mode,
            src_width=src_width, src_height=src_height,
            out_width=out_width, out_height=out_height,
            gameplay_crop=crop, facecam_crop=None,
            gameplay_target=PixelRect(0, 0, out_width, out_height), facecam_target=None,
            crop_points=pts,
            background_blur_sigma=req.background_blur_sigma, border_px=0,
            degraded_to_fit=degraded, review_required=review_req, notes=tuple(notes),
        )

    # Gaming split / overlay modes require explicit facecam ROI (never guess a camera box).
    if req.facecam_roi is None:
        notes.append(f"{req.mode} requires explicit facecam_roi; safely degraded to portrait_fit for review.")
        return LayoutPlan(
            mode="portrait_fit",
            src_width=src_width, src_height=src_height,
            out_width=out_width, out_height=out_height,
            gameplay_crop=PixelRect(0, 0, src_width, src_height), facecam_crop=None,
            gameplay_target=PixelRect(0, 0, out_width, out_height), facecam_target=None,
            crop_points=(),
            background_blur_sigma=req.background_blur_sigma, border_px=0,
            degraded_to_fit=True, review_required=True, notes=tuple(notes),
        )

    req.facecam_roi.validate()
    fc_crop = req.facecam_roi.to_even_pixels(src_width, src_height)

    if req.mode == "stacked_split":
        ratio = max(0.35, min(0.8, float(req.split_ratio)))
        top_h = (int(round(out_height * ratio)) // 2) * 2
        bot_h = out_height - top_h
        gp_target = PixelRect(0, 0, out_width, top_h)
        fc_target = PixelRect(0, top_h, out_width, bot_h)
        gp_ar = out_width / max(1, top_h)
        if req.gameplay_roi is not None:
            req.gameplay_roi.validate()
            gp_crop = req.gameplay_roi.to_even_pixels(src_width, src_height)
        else:
            gp_crop = _compute_aspect_crop(src_width, src_height, gp_ar, 0.5, 0.5)
        gp_crop, avoided = _exclude_facecam_from_gameplay(gp_crop, fc_crop, src_width, src_height, gp_ar)
        if avoided:
            notes.append("Gameplay crop adjusted to exclude facecam ROI.")
        elif _rects_overlap(gp_crop, fc_crop):
            review_req = True
            notes.append("Gameplay crop still overlaps facecam ROI; review layout or supply gameplay_roi.")
        return LayoutPlan(
            mode="stacked_split",
            src_width=src_width, src_height=src_height,
            out_width=out_width, out_height=out_height,
            gameplay_crop=gp_crop, facecam_crop=fc_crop,
            gameplay_target=gp_target, facecam_target=fc_target,
            crop_points=(),
            background_blur_sigma=req.background_blur_sigma, border_px=req.border_px,
            degraded_to_fit=False, review_required=review_req, notes=tuple(notes),
        )

    # gaming_facecam: full vertical gameplay/fit + scaled corner facecam overlay with margins & border
    if req.gameplay_roi is not None:
        req.gameplay_roi.validate()
        gp_crop = req.gameplay_roi.to_even_pixels(src_width, src_height)
    else:
        gp_crop = _compute_aspect_crop(src_width, src_height, out_ar, 0.5, 0.5)
    gp_crop, avoided = _exclude_facecam_from_gameplay(gp_crop, fc_crop, src_width, src_height, out_ar)
    if avoided:
        notes.append("Background gameplay crop shifted away from facecam ROI.")

    ov_w = max(120, min(out_width - 2 * req.facecam_margin_px, (int(round(out_width * req.facecam_scale_width_ratio)) // 2) * 2))
    fc_ar = fc_crop.w / max(1, fc_crop.h)
    ov_h = max(90, (int(round(ov_w / max(0.3, fc_ar))) // 2) * 2)
    ov_x = max(0, (out_width - ov_w - req.facecam_margin_px) // 2 * 2)
    ov_y = max(0, (req.facecam_margin_px) // 2 * 2)
    return LayoutPlan(
        mode="gaming_facecam",
        src_width=src_width, src_height=src_height,
        out_width=out_width, out_height=out_height,
        gameplay_crop=gp_crop, facecam_crop=fc_crop,
        gameplay_target=PixelRect(0, 0, out_width, out_height),
        facecam_target=PixelRect(ov_x, ov_y, ov_w, ov_h),
        crop_points=(),
        background_blur_sigma=req.background_blur_sigma, border_px=req.border_px,
        degraded_to_fit=False, review_required=review_req, notes=tuple(notes),
    )
