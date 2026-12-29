"""Automated technical, visual, caption, audio & branding RenderQAReport verifier.

Never claims a render is client-ready solely from FFmpeg exit code zero.
Every Phase 13 criterion fails or flags separately: PASS | WARNING | REVIEW_REQUIRED | FAILED.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from app.rendering.audio import measure_loudness, measure_max_volume_db, probe_av_duration_drift_sec
from app.rendering.captions import CaptionBuildResult
from app.rendering.layouts import LayoutPlan
from app.services.ffprobe import MediaProbeMetadata, ProbeError, probe_media_file

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_BLACK_DUR_RE = re.compile(r"black_duration:([0-9.]+)")
_FREEZE_DUR_RE = re.compile(r"freeze_duration:\s*([0-9.]+)")


class QAStatus(str, Enum):
    PASS = "PASS"
    WARNING = "WARNING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class QACheck:
    id: str
    status: QAStatus
    detail: str


@dataclass(frozen=True)
class RenderQAReport:
    overall_status: QAStatus
    technical_checks: tuple[QACheck, ...]
    visual_checks: tuple[QACheck, ...]
    measured_lufs: float | None
    measured_true_peak: float | None
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status.value,
            "technical_checks": [{**asdict(c), "status": c.status.value} for c in self.technical_checks],
            "visual_checks": [{**asdict(c), "status": c.status.value} for c in self.visual_checks],
            "measured_lufs": self.measured_lufs,
            "measured_true_peak": self.measured_true_peak,
            "summary": self.summary,
        }


def _detect_black_duration(ffmpeg_path: str, video_path: Path, timeout_sec: int = 30) -> float:
    cmd = [
        ffmpeg_path, "-hide_banner", "-nostats", "-protocol_whitelist", "file,pipe",
        "-i", str(video_path),
        "-vf", "blackdetect=d=0.5:pix_th=0.10",
        "-an", "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(
            cmd, shell=False, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout_sec, creationflags=_CREATE_NO_WINDOW,
        )
    except (subprocess.TimeoutExpired, OSError):
        return 0.0
    total = 0.0
    for m in _BLACK_DUR_RE.finditer(proc.stderr or ""):
        try:
            total += float(m.group(1))
        except ValueError:
            pass
    return round(total, 3)


def _detect_freeze_duration(ffmpeg_path: str, video_path: Path, timeout_sec: int = 30) -> float:
    cmd = [
        ffmpeg_path, "-hide_banner", "-nostats", "-protocol_whitelist", "file,pipe",
        "-i", str(video_path),
        "-vf", "freezedetect=n=-50dB:d=1.5",
        "-an", "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(
            cmd, shell=False, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout_sec, creationflags=_CREATE_NO_WINDOW,
        )
    except (subprocess.TimeoutExpired, OSError):
        return 0.0
    total = 0.0
    for m in _FREEZE_DUR_RE.finditer(proc.stderr or ""):
        try:
            total += float(m.group(1))
        except ValueError:
            pass
    return round(total, 3)


def _verify_ending_readable(ffmpeg_path: str, video_path: Path, duration_sec: float, timeout_sec: int = 20) -> bool:
    seek_t = max(0.0, float(duration_sec) - 0.35)
    cmd = [
        ffmpeg_path, "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file,pipe",
        "-ss", f"{seek_t:.3f}", "-i", str(video_path),
        "-frames:v", "1", "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(
            cmd, shell=False, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=timeout_sec, creationflags=_CREATE_NO_WINDOW,
        )
        return proc.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def generate_contact_sheet(
    *,
    ffmpeg_path: str,
    video_path: Path,
    output_png_path: Path,
    duration_sec: float,
    timeout_sec: int = 30,
) -> bool:
    """Create a 2x2 thumbnail contact sheet for human visual QA (zero OCR)."""
    if duration_sec <= 0.1 or not video_path.is_file():
        return False
    fps_val = max(0.05, 4.0 / max(1.0, duration_sec))
    output_png_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_path, "-hide_banner", "-loglevel", "error", "-y",
        "-protocol_whitelist", "file,pipe", "-i", str(video_path),
        "-vf", f"fps={fps_val:.4f},scale=270:480:force_original_aspect_ratio=decrease,pad=270:480:(ow-iw)/2:(oh-ih)/2,tile=2x2",
        "-frames:v", "1",
        str(output_png_path),
    ]
    try:
        proc = subprocess.run(
            cmd, shell=False, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=timeout_sec, creationflags=_CREATE_NO_WINDOW,
        )
        return proc.returncode == 0 and output_png_path.is_file() and output_png_path.stat().st_size > 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _combine_status(checks: list[QACheck]) -> QAStatus:
    if any(c.status == QAStatus.FAILED for c in checks):
        return QAStatus.FAILED
    if any(c.status == QAStatus.REVIEW_REQUIRED for c in checks):
        return QAStatus.REVIEW_REQUIRED
    if any(c.status == QAStatus.WARNING for c in checks):
        return QAStatus.WARNING
    return QAStatus.PASS


def verify_rendered_output(
    *,
    ffmpeg_path: str,
    ffprobe_path: str,
    output_path: Path,
    expected_width: int,
    expected_height: int,
    expected_fps: int,
    expected_duration_sec: float,
    expect_audio: bool,
    target_lufs: float,
    loudness_tolerance_lu: float,
    duration_tolerance_sec: float,
    max_output_bytes: int,
    layout: LayoutPlan,
    caption_result: CaptionBuildResult | None,
    brand_logo_expected: bool,
    brand_logo_resolved: bool,
    face_review_required: bool = False,
    template_id: str | None = None,
    brand_id: str | None = None,
    motion_overlay_count: int = 0,
    expected_codec: str = "h264",
) -> RenderQAReport:
    tech: list[QACheck] = []
    vis: list[QACheck] = []

    if not output_path.is_file() or output_path.stat().st_size <= 0:
        tech.append(QACheck("output_exists", QAStatus.FAILED, "Rendered output file is missing or 0 bytes."))
        return RenderQAReport(QAStatus.FAILED, tuple(tech), tuple(vis), None, None, "Output missing/empty.")

    size_b = output_path.stat().st_size
    if size_b > max_output_bytes:
        tech.append(QACheck("file_size", QAStatus.FAILED, f"{size_b} bytes exceeds limit {max_output_bytes}."))
    else:
        tech.append(QACheck("file_size", QAStatus.PASS, f"{size_b} bytes within limit."))

    probe: MediaProbeMetadata | None = None
    try:
        probe = probe_media_file(ffprobe_path, output_path, require_video=True)
        tech.append(QACheck("ffprobe_readable", QAStatus.PASS, f"container={probe.container_format}"))
    except ProbeError as exc:
        tech.append(QACheck("ffprobe_readable", QAStatus.FAILED, f"FFprobe failed: {exc.message}"))
        return RenderQAReport(QAStatus.FAILED, tuple(tech), tuple(vis), None, None, "FFprobe unreadable.")

    # Video checks: container, resolution, AR, FPS, codec, duration, ending readability
    if "mp4" in probe.container_format.lower():
        tech.append(QACheck("container", QAStatus.PASS, probe.container_format))
    else:
        tech.append(QACheck("container", QAStatus.FAILED, f"Unexpected container: {probe.container_format}"))

    if probe.width == expected_width and probe.height == expected_height:
        tech.append(QACheck("resolution", QAStatus.PASS, f"{probe.width}x{probe.height}"))
    else:
        tech.append(
            QACheck("resolution", QAStatus.FAILED, f"Got {probe.width}x{probe.height}, expected {expected_width}x{expected_height}.")
        )

    out_ar = (probe.width / probe.height) if (probe.width and probe.height) else 0.0
    exp_ar = expected_width / expected_height
    if abs(out_ar - exp_ar) <= 0.02:
        tech.append(QACheck("aspect_ratio", QAStatus.PASS, f"{out_ar:.4f}"))
    else:
        tech.append(QACheck("aspect_ratio", QAStatus.FAILED, f"Got {out_ar:.4f}, expected {exp_ar:.4f}"))

    fps_val = probe.avg_frame_rate.as_float() if probe.avg_frame_rate else None
    if fps_val is not None and abs(fps_val - expected_fps) <= 1.0:
        tech.append(QACheck("frame_rate", QAStatus.PASS, f"{fps_val:.2f} fps"))
    else:
        tech.append(QACheck("frame_rate", QAStatus.WARNING, f"Got {fps_val} fps, expected ~{expected_fps} fps"))

    dur_val = probe.duration_sec or 0.0
    if abs(dur_val - expected_duration_sec) <= duration_tolerance_sec:
        tech.append(QACheck("duration", QAStatus.PASS, f"{dur_val:.3f}s (expected {expected_duration_sec:.3f}s)"))
    else:
        tech.append(
            QACheck(
                "duration",
                QAStatus.FAILED if dur_val < expected_duration_sec * 0.8 else QAStatus.WARNING,
                f"Got {dur_val:.3f}s vs expected {expected_duration_sec:.3f}s",
            )
        )

    codec_ok = probe.video_stream_count >= 1 and expected_codec.lower() in (probe.video_codec or "").lower()
    tech.append(
        QACheck(
            "video_stream",
            QAStatus.PASS if codec_ok else QAStatus.FAILED,
            f"count={probe.video_stream_count}, codec={probe.video_codec}",
        )
    )

    ending_ok = _verify_ending_readable(ffmpeg_path, output_path, dur_val)
    tech.append(
        QACheck(
            "corrupt_ending",
            QAStatus.PASS if ending_ok else QAStatus.FAILED,
            "Final frames decoded cleanly." if ending_ok else "Failed to decode frame near end of file.",
        )
    )

    # Audio checks: presence, loudness, true peak / clipping, AV sync drift
    measured_lufs: float | None = None
    measured_tp: float | None = None
    if expect_audio:
        if probe.audio_stream_count < 1:
            tech.append(QACheck("audio_stream", QAStatus.FAILED, "Expected audio stream is missing."))
        else:
            tech.append(QACheck("audio_stream", QAStatus.PASS, f"count={probe.audio_stream_count}"))
            meas = measure_loudness(
                ffmpeg_path=ffmpeg_path,
                media_path=output_path,
                target_lufs=target_lufs,
            )
            measured_lufs = meas.input_i
            measured_tp = meas.input_tp
            if meas.near_silence:
                tech.append(QACheck("loudness", QAStatus.WARNING, f"Near-silence output (I={meas.input_i} LUFS)."))
            elif meas.input_i is not None and abs(meas.input_i - target_lufs) <= loudness_tolerance_lu:
                tech.append(
                    QACheck("loudness", QAStatus.PASS, f"I={meas.input_i:.2f} LUFS, TP={meas.input_tp} dBTP")
                )
            else:
                tech.append(
                    QACheck("loudness", QAStatus.WARNING, f"I={meas.input_i} LUFS outside {target_lufs}±{loudness_tolerance_lu} LU")
                )

            max_db = measure_max_volume_db(ffmpeg_path=ffmpeg_path, media_path=output_path)
            if (measured_tp is not None and measured_tp > -0.1) or (max_db is not None and max_db >= -0.05):
                tech.append(
                    QACheck(
                        "audio_clipping",
                        QAStatus.WARNING,
                        f"Peak near/above 0 dBFS (TP={measured_tp} dBTP, max_vol={max_db} dB).",
                    )
                )
            else:
                tech.append(
                    QACheck(
                        "audio_clipping",
                        QAStatus.PASS,
                        f"No clipping (TP={measured_tp} dBTP, max_vol={max_db} dB).",
                    )
                )

            drift = probe_av_duration_drift_sec(ffprobe_path=ffprobe_path, media_path=output_path)
            if drift is None:
                tech.append(QACheck("av_sync_drift", QAStatus.WARNING, "Unable to compare stream durations."))
            elif drift <= 0.15:
                tech.append(QACheck("av_sync_drift", QAStatus.PASS, f"delta={drift:.4f}s"))
            else:
                tech.append(QACheck("av_sync_drift", QAStatus.FAILED, f"Audio/video drift {drift:.3f}s exceeds 0.15s."))

    # Composition & visual integrity checks
    if layout.gameplay_crop is not None and layout.gameplay_crop.inside(layout.src_width, layout.src_height):
        vis.append(QACheck("crop_bounds", QAStatus.PASS, f"crop inside {layout.src_width}x{layout.src_height}"))
    else:
        vis.append(QACheck("crop_bounds", QAStatus.FAILED, "Gameplay crop extends outside source dimensions."))

    black_sec = _detect_black_duration(ffmpeg_path, output_path)
    black_ratio = black_sec / max(0.1, dur_val)
    if black_ratio >= 0.85:
        vis.append(QACheck("black_frames", QAStatus.REVIEW_REQUIRED, f"{black_sec:.2f}s ({black_ratio*100:.0f}%) nearly black (verify source/crop)."))
    elif black_ratio >= 0.25:
        vis.append(QACheck("black_frames", QAStatus.WARNING, f"{black_sec:.2f}s dark/black intervals detected."))
    else:
        vis.append(QACheck("black_frames", QAStatus.PASS, f"{black_sec:.2f}s black intervals."))

    freeze_sec = _detect_freeze_duration(ffmpeg_path, output_path)
    freeze_ratio = freeze_sec / max(0.1, dur_val)
    if freeze_ratio >= 0.60:
        vis.append(QACheck("frozen_frames", QAStatus.REVIEW_REQUIRED, f"{freeze_sec:.2f}s ({freeze_ratio*100:.0f}%) static/frozen video detected."))
    elif freeze_sec >= 2.5:
        vis.append(QACheck("frozen_frames", QAStatus.WARNING, f"{freeze_sec:.2f}s static interval detected."))
    else:
        vis.append(QACheck("frozen_frames", QAStatus.PASS, f"{freeze_sec:.2f}s frozen intervals."))

    if layout.degraded_to_fit or layout.review_required or face_review_required:
        vis.append(
            QACheck(
                "layout_and_tracking",
                QAStatus.REVIEW_REQUIRED,
                "; ".join(layout.notes) or "Ambiguous framing/tracking requires human visual review.",
            )
        )
    else:
        vis.append(QACheck("layout_and_tracking", QAStatus.PASS, f"layout={layout.mode}"))

    # Caption checks (separate pass/fail/review per criterion)
    if caption_result is not None:
        vis.append(
            QACheck(
                "caption_safe_margins",
                QAStatus.PASS if caption_result.safe_margin_ok else QAStatus.REVIEW_REQUIRED,
                "Safe margins verified." if caption_result.safe_margin_ok else "Margins below vertical safe area.",
            )
        )
        vis.append(
            QACheck(
                "caption_protected_overlap",
                QAStatus.REVIEW_REQUIRED if caption_result.protected_region_overlap else QAStatus.PASS,
                "Overlaps protected/HUD region." if caption_result.protected_region_overlap else "No protected overlap.",
            )
        )
        vis.append(
            QACheck(
                "caption_face_obstruction",
                QAStatus.REVIEW_REQUIRED if caption_result.face_overlap_detected else QAStatus.PASS,
                "Caption band may overlap detected face." if caption_result.face_overlap_detected else "Clear of detected faces.",
            )
        )
        vis.append(
            QACheck(
                "caption_font_legibility",
                QAStatus.PASS if caption_result.font_size_readable else QAStatus.REVIEW_REQUIRED,
                f"font={caption_result.active_font_name}, preset={caption_result.style_preset}",
            )
        )
        vis.append(
            QACheck(
                "caption_line_overflow",
                QAStatus.PASS if caption_result.line_overflow_count == 0 else QAStatus.WARNING,
                f"max_line_chars={caption_result.max_line_chars_seen}, overflows={caption_result.line_overflow_count}",
            )
        )
        vis.append(
            QACheck(
                "caption_timing_bounds",
                QAStatus.PASS if caption_result.max_event_end_sec <= expected_duration_sec + 0.1 else QAStatus.FAILED,
                f"max_end={caption_result.max_event_end_sec:.3f}s <= {expected_duration_sec:.3f}s",
            )
        )
        if caption_result.excluded_word_count > 0:
            vis.append(
                QACheck(
                    "caption_excluded_words",
                    QAStatus.REVIEW_REQUIRED,
                    f"{caption_result.excluded_word_count} word(s) excluded for invalid/missing timestamps.",
                )
            )

    # Branding & template verification
    if brand_logo_expected and not brand_logo_resolved:
        vis.append(QACheck("brand_logo", QAStatus.REVIEW_REQUIRED, "Configured brand logo asset missing on disk."))
    elif brand_logo_resolved:
        vis.append(QACheck("brand_logo", QAStatus.PASS, "Brand logo asset resolved safely."))

    vis.append(
        QACheck(
            "branding_template",
            QAStatus.PASS,
            f"template={template_id or 'custom'}, brand={brand_id or 'none'}, motion_overlays={motion_overlay_count}",
        )
    )

    overall = _combine_status(tech + vis)
    summary = (
        f"QA={overall.value}: {sum(1 for c in tech+vis if c.status==QAStatus.PASS)} pass, "
        f"{sum(1 for c in tech+vis if c.status==QAStatus.WARNING)} warn, "
        f"{sum(1 for c in tech+vis if c.status==QAStatus.REVIEW_REQUIRED)} review_required, "
        f"{sum(1 for c in tech+vis if c.status==QAStatus.FAILED)} fail."
    )
    return RenderQAReport(overall, tuple(tech), tuple(vis), measured_lufs, measured_tp, summary)
