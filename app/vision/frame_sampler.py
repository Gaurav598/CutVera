"""Bounded, evidence-guided, timestamp-accurate FFmpeg frame sampling service."""

from __future__ import annotations

import hashlib
import shutil
import struct
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Sequence

from app.services.resources import OperationCancelledError
from app.storage.paths import ensure_safe_contained_path
from app.vision.schemas import SampledFrame, SamplingConfig

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """Minimal stdlib JPEG SOF header parser (no Pillow/OpenCV required)."""
    if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
        raise ValueError("Extracted file is not a valid JPEG.")
    idx = 2
    n = len(data)
    while idx < n - 8:
        if data[idx] != 0xFF:
            idx += 1
            continue
        while idx < n and data[idx] == 0xFF:
            idx += 1
        if idx >= n:
            break
        marker = data[idx]
        idx += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if idx + 2 > n:
            break
        seg_len = struct.unpack(">H", data[idx : idx + 2])[0]
        if seg_len < 2 or idx + seg_len > n:
            break
        if marker in (0xC0, 0xC1, 0xC2) and seg_len >= 7:
            h, w = struct.unpack(">HH", data[idx + 3 : idx + 7])
            if w > 0 and h > 0:
                return int(w), int(h)
        idx += seg_len
    return 0, 0


def _jpeg_quality_to_qscale(quality: int) -> int:
    # Map 40..95 JPEG quality onto FFmpeg mjpeg -q:v scale (2 best .. 20 coarse).
    q = max(40, min(95, int(quality)))
    return max(2, min(20, round(2 + (95 - q) * (18 / 55))))


def _detect_scene_change_timestamps(
    media_path: Path,
    start_sec: float,
    end_sec: float,
    *,
    threshold: float,
    max_probes: int = 36,
) -> dict[float, float]:
    """Optional lightweight PyAV grayscale MAD scene-change detector (bounded CPU)."""
    try:
        import av  # type: ignore
        import numpy as np  # type: ignore
    except Exception:
        return {}

    dur = max(0.2, end_sec - start_sec)
    step = max(0.5, dur / max_probes)
    results: dict[float, float] = {}
    prev_gray = None
    try:
        with av.open(str(media_path)) as container:
            stream = next((s for s in container.streams if s.type == "video"), None)
            if stream is None:
                return {}
            t = start_sec
            while t <= end_sec and len(results) < 6:
                try:
                    container.seek(int(t * 1_000_000), any_frame=False, backward=True)
                    frame = next(container.decode(video=0), None)
                except Exception:
                    t += step
                    continue
                if frame is not None:
                    arr = frame.to_ndarray(format="rgb24")
                    # Downsample coarsely for fast MAD comparison.
                    small = arr[:: max(1, arr.shape[0] // 48), :: max(1, arr.shape[1] // 64), :]
                    gray = small.mean(axis=2)
                    if prev_gray is not None and gray.shape == prev_gray.shape:
                        delta = float(np.mean(np.abs(gray - prev_gray)))
                        if delta >= threshold:
                            results[round(t, 3)] = round(delta, 2)
                    prev_gray = gray
                t += step
    except Exception:
        return {}
    return results


def plan_sampling_timestamps(
    *,
    start_sec: float,
    end_sec: float,
    media_duration_sec: float,
    evidence_timestamps: Sequence[float],
    cfg: SamplingConfig,
    scene_changes: dict[float, float] | None = None,
) -> list[tuple[float, str, float]]:
    """Deterministically plan ordered, bounded, evidence-guided timestamps (no duplicates)."""
    max_t = max(0.0, float(media_duration_sec) - 0.05) if media_duration_sec > 0 else float(end_sec)
    eff_start = max(0.0, min(float(start_sec), max_t))
    eff_end = max(eff_start, min(float(end_sec), eff_start + cfg.max_candidate_duration_sec, max_t))

    # Prioritized anchors: (timestamp, reason, priority, scene_delta)
    anchors: list[tuple[float, str, int, float]] = []
    anchors.append((eff_start, "candidate_start", 100, 0.0))
    pre_t = max(0.0, eff_start - cfg.pre_context_offset_sec)
    if eff_start - pre_t >= 0.4:
        anchors.append((pre_t, "pre_event_context", 90, 0.0))
    for et in evidence_timestamps:
        clamped = max(eff_start, min(float(et), eff_end))
        anchors.append((clamped, "peak_event", 95, 0.0))
    if scene_changes:
        for st, delta in sorted(scene_changes.items(), key=lambda x: -x[1])[:4]:
            if eff_start <= st <= eff_end:
                anchors.append((st, "scene_change", 85, float(delta)))
    post_t = min(max_t, eff_end + cfg.post_context_offset_sec)
    if post_t - eff_end >= 0.4:
        anchors.append((post_t, "post_event_reaction", 88, 0.0))
    if eff_end - eff_start >= 0.2:
        anchors.append((eff_end, "candidate_end", 92, 0.0))

    # Uniform interior interval fill based on target_fps.
    win_dur = max(0.0, eff_end - eff_start)
    if win_dur > 0.4:
        step = max(0.5, 1.0 / cfg.target_fps)
        t = eff_start + step
        while t < eff_end - 0.25 and len(anchors) < cfg.max_frames * 4:
            anchors.append((t, "event_interval", 60, 0.0))
            t += step

    # Deduplicate timestamps within 0.35s keeping highest priority.
    anchors.sort(key=lambda x: (-x[2], x[0]))
    chosen: list[tuple[float, str, float]] = []
    for ts, reason, _prio, delta in anchors:
        if len(chosen) >= cfg.max_frames:
            break
        if any(abs(ts - ex[0]) < 0.35 for ex in chosen):
            continue
        chosen.append((round(ts, 3), reason, delta))

    # Guarantee strictly chronological order.
    chosen.sort(key=lambda x: x[0])
    return chosen


class FrameSamplingError(RuntimeError):
    """Raised when bounded FFmpeg frame extraction fails."""


class FrameSamplingService:
    """Extracts bounded JPEG frames strictly from candidate windows (never whole long videos)."""

    def __init__(
        self,
        *,
        ffmpeg_path: str,
        vision_cache_dir: Path,
        data_dir: Path,
        timeout_sec: int = 30,
    ) -> None:
        self.ffmpeg_path = (ffmpeg_path or "").strip()
        self.vision_cache_dir = vision_cache_dir.resolve()
        self.data_dir = data_dir.resolve()
        self.timeout_sec = max(5, int(timeout_sec))

    def extract_candidate_frames(
        self,
        *,
        run_id: str,
        media_path: Path,
        start_sec: float,
        end_sec: float,
        media_duration_sec: float,
        evidence_timestamps: Sequence[float],
        cfg: SamplingConfig,
        cancel_event: threading.Event | None = None,
    ) -> list[SampledFrame]:
        if not self.ffmpeg_path or not Path(self.ffmpeg_path).is_file():
            raise FrameSamplingError("Configured FFmpeg executable is unavailable.")
        if not media_path.is_file():
            raise FrameSamplingError("Source media file does not exist.")
        if end_sec <= start_sec:
            raise FrameSamplingError("Candidate end_sec must exceed start_sec.")

        eff_end = min(float(end_sec), float(start_sec) + cfg.max_candidate_duration_sec)
        scene_changes = _detect_scene_change_timestamps(
            media_path,
            max(0.0, float(start_sec)),
            eff_end,
            threshold=cfg.scene_change_threshold,
        )
        plan = plan_sampling_timestamps(
            start_sec=start_sec,
            end_sec=eff_end,
            media_duration_sec=media_duration_sec,
            evidence_timestamps=evidence_timestamps,
            cfg=cfg,
            scene_changes=scene_changes,
        )

        safe_dir = ensure_safe_contained_path(
            self.vision_cache_dir / run_id,
            self.vision_cache_dir,
            label="vision run frame directory",
        )
        safe_dir.mkdir(parents=True, exist_ok=True)
        qscale = _jpeg_quality_to_qscale(cfg.jpeg_quality)
        vf = f"scale='min({cfg.max_frame_width},iw)':'min({cfg.max_frame_height},ih)':force_original_aspect_ratio=decrease"

        frames: list[SampledFrame] = []
        total_bytes = 0
        try:
            for idx, (ts, reason, delta) in enumerate(plan):
                if cancel_event is not None and cancel_event.is_set():
                    raise OperationCancelledError("Frame extraction cancelled.")
                fid = str(uuid.uuid4())
                out_file = safe_dir / f"f{idx:02d}_{int(round(ts * 1000))}.jpg"
                cmd = [
                    self.ffmpeg_path,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-ss",
                    f"{ts:.3f}",
                    "-i",
                    str(media_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    vf,
                    "-q:v",
                    str(qscale),
                    "-f",
                    "image2",
                    str(out_file),
                ]
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    timeout=self.timeout_sec,
                    shell=False,
                    creationflags=_CREATE_NO_WINDOW,
                )
                if proc.returncode != 0 or not out_file.is_file():
                    continue
                raw = out_file.read_bytes()
                if not raw:
                    out_file.unlink(missing_ok=True)
                    continue
                if total_bytes + len(raw) > cfg.max_request_image_bytes:
                    out_file.unlink(missing_ok=True)
                    break
                w, h = _jpeg_dimensions(raw)
                if w <= 0 or h <= 0:
                    w, h = cfg.max_frame_width, cfg.max_frame_height
                sha = hashlib.sha256(raw).hexdigest()
                rel = out_file.resolve().relative_to(self.data_dir).as_posix()
                frames.append(
                    SampledFrame(
                        id=fid,
                        frame_index=len(frames),
                        timestamp_sec=ts,
                        sampling_reason=reason,  # type: ignore[arg-type]
                        abs_path=str(out_file.resolve()),
                        rel_path=rel,
                        width=w,
                        height=h,
                        size_bytes=len(raw),
                        sha256=sha,
                        scene_delta=delta,
                        cleaned_up=False,
                    )
                )
                total_bytes += len(raw)
        except Exception:
            shutil.rmtree(safe_dir, ignore_errors=True)
            raise

        return frames

    def cleanup_run_frames(self, run_id: str, frames: Sequence[SampledFrame] | None = None) -> None:
        """Delete temporary frame directory safely inside vision_cache_dir."""
        safe_dir = ensure_safe_contained_path(
            self.vision_cache_dir / run_id,
            self.vision_cache_dir,
            label="vision run frame directory",
        )
        shutil.rmtree(safe_dir, ignore_errors=True)
        if frames:
            for f in frames:
                f.cleaned_up = True
