"""Predictable FFmpeg audio loudness measurement, voice polish, clipping & sync verification.

- Default target: -14.0 LUFS, -1.0 dBTP (configurable per template/brand/export).
- Never aggressively amplifies near-silent audio (< -60 LUFS).
- Never adds background music or ambience automatically (explicit opt-in only).
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_JSON_BLOCK_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)
_MAX_VOL_RE = re.compile(r"max_volume:\s*(-?[0-9.]+|-inf)\s*dB")


@dataclass(frozen=True)
class LoudnessMeasurement:
    input_i: float | None  # LUFS
    input_tp: float | None  # dBTP
    input_lra: float | None
    input_thresh: float | None
    target_offset: float | None
    near_silence: bool
    raw_ok: bool
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _safe_float_inf(val: Any) -> float | None:
    try:
        f = float(val)
        return None if (f == float("-inf") or f == float("inf") or f != f) else round(f, 3)
    except (TypeError, ValueError):
        return None


def measure_loudness(
    *,
    ffmpeg_path: str,
    media_path: Path,
    start_sec: float = 0.0,
    duration_sec: float | None = None,
    audio_stream_index: int | None = None,
    target_lufs: float = -14.0,
    true_peak_dbtp: float = -1.0,
    timeout_sec: int = 60,
) -> LoudnessMeasurement:
    """Measure integrated loudness & true peak using FFmpeg loudnorm pass 1 (JSON output)."""
    cmd = [ffmpeg_path, "-hide_banner", "-nostats"]
    if start_sec > 0.0:
        cmd.extend(["-ss", f"{start_sec:.3f}"])
    cmd.extend(["-protocol_whitelist", "file,pipe", "-i", str(media_path)])
    if duration_sec is not None and duration_sec > 0.0:
        cmd.extend(["-t", f"{duration_sec:.3f}"])
    if audio_stream_index is not None:
        cmd.extend(["-map", f"0:{int(audio_stream_index)}"])
    else:
        cmd.extend(["-map", "0:a:0?"])
    cmd.extend(
        [
            "-vn",
            "-af",
            f"loudnorm=I={target_lufs:.1f}:TP={true_peak_dbtp:.1f}:LRA=11:print_format=json",
            "-f",
            "null",
            "-",
        ]
    )
    try:
        proc = subprocess.run(
            cmd,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return LoudnessMeasurement(None, None, None, None, None, False, False, type(exc).__name__)

    match = _JSON_BLOCK_RE.search(proc.stderr or "")
    if not match:
        return LoudnessMeasurement(None, None, None, None, None, True, False, "no_audio_or_loudnorm_json")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return LoudnessMeasurement(None, None, None, None, None, False, False, "invalid_loudnorm_json")

    inp_i = _safe_float_inf(data.get("input_i"))
    inp_tp = _safe_float_inf(data.get("input_tp"))
    inp_lra = _safe_float_inf(data.get("input_lra"))
    inp_th = _safe_float_inf(data.get("input_thresh"))
    offset = _safe_float_inf(data.get("target_offset"))
    near_silence = inp_i is None or inp_i < -60.0
    return LoudnessMeasurement(inp_i, inp_tp, inp_lra, inp_th, offset, near_silence, True)


def measure_max_volume_db(
    *,
    ffmpeg_path: str,
    media_path: Path,
    timeout_sec: int = 30,
) -> float | None:
    """Inspect peak sample amplitude via FFmpeg volumedetect for clipping QA."""
    cmd = [
        ffmpeg_path, "-hide_banner", "-nostats", "-protocol_whitelist", "file,pipe",
        "-i", str(media_path), "-vn", "-af", "volumedetect", "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(
            cmd, shell=False, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout_sec, creationflags=_CREATE_NO_WINDOW,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    m = _MAX_VOL_RE.search(proc.stderr or "")
    if not m or m.group(1) == "-inf":
        return None
    try:
        return round(float(m.group(1)), 2)
    except ValueError:
        return None


def probe_av_duration_drift_sec(
    *,
    ffprobe_path: str,
    media_path: Path,
    timeout_sec: int = 20,
) -> float | None:
    """Measure absolute duration difference between video and audio streams (seconds)."""
    cmd = [
        ffprobe_path, "-v", "error", "-show_entries", "stream=codec_type,duration",
        "-of", "json", str(media_path),
    ]
    try:
        proc = subprocess.run(
            cmd, shell=False, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout_sec, creationflags=_CREATE_NO_WINDOW,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout or "{}")
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
        return None
    v_dur: float | None = None
    a_dur: float | None = None
    for s in data.get("streams", []):
        ct = s.get("codec_type")
        try:
            d = float(s.get("duration"))
        except (TypeError, ValueError):
            continue
        if ct == "video" and v_dur is None:
            v_dur = d
        elif ct == "audio" and a_dur is None:
            a_dur = d
    if v_dur is None or a_dur is None:
        return None
    return round(abs(v_dur - a_dur), 4)


def build_audio_filter_chain(
    *,
    measurement: LoudnessMeasurement | None,
    sample_rate: int = 48000,
    target_lufs: float = -14.0,
    true_peak_dbtp: float = -1.0,
    duration_sec: float | None = None,
    fade_in_sec: float = 0.0,
    fade_out_sec: float = 0.0,
    gain_db: float = 0.0,
    voice_emphasis: bool = False,
    silence_mode: str = "preserve",
    normalize_loudness: bool = True,
) -> tuple[str, str]:
    """Return `(ffmpeg_audio_filter_chain, loudness_action)` safely handling silence & polish."""
    parts: list[str] = [f"aresample={int(sample_rate)}"]
    action = "preserved_no_measurement"

    # Opt-in gentle voice clarity EQ (never harsh, disabled by default).
    if voice_emphasis:
        parts.append("highpass=f=80,equalizer=f=3000:t=q:w=1.2:g=1.8")

    # Opt-in gentle silence attenuation (never aggressively cuts speech).
    if silence_mode == "gentle_gate":
        parts.append("agate=threshold=0.008:ratio=2.0:attack=20:release=250")

    # Opt-in manual gain trim before limiter/loudnorm.
    clamped_gain = max(-12.0, min(12.0, float(gain_db)))
    if abs(clamped_gain) >= 0.05:
        parts.append(f"volume={clamped_gain:.2f}dB")

    if not normalize_loudness:
        action = "normalization_disabled"
    elif measurement is not None and measurement.raw_ok:
        if measurement.near_silence:
            action = "skipped_near_silence"
        elif (
            measurement.input_i is not None
            and measurement.input_tp is not None
            and measurement.input_lra is not None
            and measurement.input_thresh is not None
            and measurement.target_offset is not None
        ):
            parts.append(
                f"loudnorm=I={target_lufs:.1f}:TP={true_peak_dbtp:.1f}:LRA=11:"
                f"measured_I={measurement.input_i:.2f}:measured_TP={measurement.input_tp:.2f}:"
                f"measured_LRA={measurement.input_lra:.2f}:measured_thresh={measurement.input_thresh:.2f}:"
                f"offset={measurement.target_offset:.2f}:linear=true"
            )
            action = "two_pass_loudnorm_linear"
        else:
            parts.append(f"loudnorm=I={target_lufs:.1f}:TP={true_peak_dbtp:.1f}:LRA=11")
            action = "single_pass_loudnorm"

    if fade_in_sec > 0.0:
        parts.append(f"afade=t=in:st=0:d={fade_in_sec:.3f}")
    if fade_out_sec > 0.0 and duration_sec is not None and duration_sec > fade_out_sec:
        parts.append(f"afade=t=out:st={(duration_sec - fade_out_sec):.3f}:d={fade_out_sec:.3f}")

    return ",".join(parts), action
