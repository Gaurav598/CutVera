"""Gameplay HUD & wide-subtitle framing detector (`portrait_fit` vs `portrait_fill`).

Uses CutVera's configured external FFmpeg binary (`shell=False`, `-protocol_whitelist file,pipe`)
and NumPy — zero bare PATH dependency and zero OpenCV requirement.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

THUMB_W = 320
HUD_SHARE = 0.012
SUBTITLE_SHARE = 0.004
GRAD_MIN = 14.0
STILL_MAX = 5.0
MOTION_MIN = 3.0
OUTLINE_SHARE = 0.012
OUTLINE_KEPT = 0.7
LINE_SPAN = 0.6


@dataclass(frozen=True)
class GameFramingRecommendation:
    recommended_layout: str  # "portrait_fit" | "portrait_fill"
    reason: str
    hud_share: float
    subtitle_share: float
    outline_share: float | None
    moments_measured: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "recommended_layout": self.recommended_layout,
            "reason": self.reason,
            "hud_share": round(self.hud_share, 5),
            "subtitle_share": round(self.subtitle_share, 5),
            "outline_share": round(self.outline_share, 5) if self.outline_share is not None else None,
            "moments_measured": self.moments_measured,
        }


def _extract_gray_frame(ffmpeg_exe: str, video_path: Path, t_sec: float, w: int, h: int) -> np.ndarray | None:
    cmd = [
        ffmpeg_exe,
        "-nostdin",
        "-v", "error",
        "-protocol_whitelist", "file,pipe",
        "-ss", f"{max(0.0, t_sec):.2f}",
        "-i", str(video_path),
        "-frames:v", "1",
        "-vf", f"scale={w}:{h},format=gray",
        "-f", "rawvideo",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, shell=False, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    need = w * h
    if proc.returncode != 0 or len(proc.stdout) < need:
        return None
    return np.frombuffer(proc.stdout[:need], dtype=np.uint8).reshape((h, w)).astype(np.float32)


def measure_side_detail_from_frames(frames: list[np.ndarray]) -> dict[str, float] | None:
    """Pure-NumPy detector measuring sharp static HUD & side-band subtitle pixels outside a 9:16 center crop."""
    if len(frames) < 3:
        return None
    h, w = frames[0].shape
    crop_w = min(w, h * 9.0 / 16.0)
    left = int((w - crop_w) / 2.0)
    right = int((w + crop_w) / 2.0)
    outside = np.ones((h, w), dtype=bool)
    outside[:, left:right] = False
    if not outside.any():
        return {"hud": 0.0, "subtitle": 0.0}

    stack = np.stack(frames, axis=0)
    still = stack.std(axis=0) < STILL_MAX
    gy, gx = np.gradient(frames[len(frames) // 2])
    sharp = np.hypot(gx, gy) > GRAD_MIN
    hud = float((still & sharp)[outside].mean())
    # If the center of the shot barely moves (paused menu/title card), static side pixels say nothing about a HUD.
    if float(stack.std(axis=0)[:, left:right].mean()) < MOTION_MIN:
        hud = 0.0

    band = np.zeros((h, w), dtype=bool)
    band[int(h * 0.76) : int(h * 0.96), int(w * 0.08) : int(w * 0.92)] = True
    band &= outside
    white = float(np.mean([(f >= 235.0)[band].mean() for f in frames])) if band.any() else 0.0
    return {"hud": hud, "subtitle": white}


def measure_fixed_outlines_from_frames(frames: list[np.ndarray]) -> float | None:
    """Detect translucent/see-through HUD outlines (e.g. minimap rings, score boxes) persisting across shots."""
    if len(frames) < 5:
        return None
    h, w = frames[0].shape
    crop_w = min(w, h * 9.0 / 16.0)
    left = int((w - crop_w) / 2.0)
    right = int((w + crop_w) / 2.0)
    stack = np.stack(frames, axis=0)
    if float(stack.std(axis=0)[:, left:right].mean()) < MOTION_MIN:
        return None

    edges = []
    for f in frames:
        gy, gx = np.gradient(f)
        edges.append(np.hypot(gx, gy) > GRAD_MIN)
    kept = np.stack(edges, axis=0).mean(axis=0) >= OUTLINE_KEPT
    # Drop full-width/height letterbox black-bar edges so letterboxing does not masquerade as a HUD.
    kept[kept.mean(axis=1) > LINE_SPAN, :] = False
    kept[:, kept.mean(axis=0) > LINE_SPAN] = False

    outside = np.ones((h, w), dtype=bool)
    outside[:, left:right] = False
    return float(kept[outside].mean()) if outside.any() else None


def recommend_game_framing_from_scores(
    scores: list[dict[str, float] | None],
    outline_share: float | None = None,
) -> GameFramingRecommendation:
    valid = [s for s in scores if s is not None]
    if not valid:
        return GameFramingRecommendation(
            recommended_layout="portrait_fit",
            reason="No frames could be measured; defaulting safely to portrait_fit.",
            hud_share=0.0,
            subtitle_share=0.0,
            outline_share=outline_share,
            moments_measured=0,
        )
    votes = [(s["hud"] >= HUD_SHARE) or (s["subtitle"] >= SUBTITLE_SHARE) for s in valid]
    fit_n = sum(votes)
    max_hud = max(s["hud"] for s in valid)
    max_sub = max(s["subtitle"] for s in valid)
    if fit_n * 3 >= len(valid):
        return GameFramingRecommendation(
            recommended_layout="portrait_fit",
            reason=f"{fit_n} of {len(valid)} moment(s) show static HUD or wide subtitle detail outside the 9:16 center crop.",
            hud_share=max_hud,
            subtitle_share=max_sub,
            outline_share=outline_share,
            moments_measured=len(valid),
        )
    if outline_share is not None and outline_share >= OUTLINE_SHARE:
        return GameFramingRecommendation(
            recommended_layout="portrait_fit",
            reason=f"Translucent side HUD outlines persist across moments (share {outline_share:.3f}).",
            hud_share=max_hud,
            subtitle_share=max_sub,
            outline_share=outline_share,
            moments_measured=len(valid),
        )
    return GameFramingRecommendation(
        recommended_layout="portrait_fill",
        reason=f"Clean side margins across moments (HUD {max_hud:.3f}, subtitles {max_sub:.4f}); portrait_fill preserves action cleanly.",
        hud_share=max_hud,
        subtitle_share=max_sub,
        outline_share=outline_share,
        moments_measured=len(valid),
    )


def recommend_game_framing(
    *,
    ffmpeg_exe: str,
    video_path: Path,
    width: int,
    height: int,
    windows: list[tuple[float, float]],
    shots_per_window: int = 4,
    shot_gap_sec: float = 1.5,
) -> GameFramingRecommendation:
    """Inspect downscaled greyscale frames across candidate windows and advise `portrait_fit` vs `portrait_fill`."""
    if width <= 0 or height <= 0 or not windows or not video_path.is_file():
        return recommend_game_framing_from_scores([])
    if height >= width:
        return GameFramingRecommendation(
            recommended_layout="portrait_fill",
            reason="Source video is already vertical or square; no side HUD is lost by portrait_fill.",
            hud_share=0.0,
            subtitle_share=0.0,
            outline_share=None,
            moments_measured=0,
        )

    h = max(40, int(round(THUMB_W * height / width)))
    selected = windows[:6]
    scores: list[dict[str, float] | None] = []
    outline_pool: list[np.ndarray] = []

    for start_s, end_s in selected:
        win_len = max(0.0, end_s - start_s)
        eff_gap = min(shot_gap_sec, max(0.2, (win_len * 0.8) / max(1, shots_per_window - 1)))
        t0 = max(0.0, start_s + max(0.0, (win_len - eff_gap * (shots_per_window - 1)) / 2.0))
        frames: list[np.ndarray] = []
        for idx in range(shots_per_window):
            f = _extract_gray_frame(ffmpeg_exe, video_path, t0 + idx * eff_gap, THUMB_W, h)
            if f is not None:
                frames.append(f)
        scores.append(measure_side_detail_from_frames(frames))
        outline_pool.extend(frames[:2])

    prelim = recommend_game_framing_from_scores(scores)
    if prelim.recommended_layout == "portrait_fill":
        o_share = measure_fixed_outlines_from_frames(outline_pool)
        return recommend_game_framing_from_scores(scores, outline_share=o_share)
    return prelim
