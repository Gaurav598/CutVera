"""Safe FFprobe JSON metadata probing service preserving rational frame rates."""

from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from app.logging_setup import redact_text
from app.services.resources import OperationCancelledError, ResourceManager

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ProbeError(RuntimeError):
    """Typed failure raised when FFprobe cannot validate or parse a media file."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class RationalRate:
    raw: str
    num: int
    den: int

    def as_float(self) -> float | None:
        return round(self.num / self.den, 6) if self.den > 0 else None


@dataclass(frozen=True)
class AudioStreamInfo:
    index: int
    codec: str
    sample_rate: int | None
    channels: int | None
    duration_sec: float | None


@dataclass(frozen=True)
class MediaProbeMetadata:
    container_format: str
    duration_sec: float | None
    video_stream_count: int
    video_codec: str
    width: int | None
    height: int | None
    pixel_format: str
    frame_rate: RationalRate | None
    avg_frame_rate: RationalRate | None
    is_vfr_suspected: bool
    audio_stream_count: int
    audio_streams: tuple[AudioStreamInfo, ...]
    video_duration_sec: float | None = None

    def to_cache_dict(self) -> dict[str, Any]:
        return {
            "container_format": self.container_format,
            "duration_sec": self.duration_sec,
            "video_stream_count": self.video_stream_count,
            "video_codec": self.video_codec,
            "width": self.width,
            "height": self.height,
            "pixel_format": self.pixel_format,
            "frame_rate_raw": self.frame_rate.raw if self.frame_rate else "",
            "frame_rate_num": self.frame_rate.num if self.frame_rate else None,
            "frame_rate_den": self.frame_rate.den if self.frame_rate else None,
            "avg_frame_rate_raw": self.avg_frame_rate.raw if self.avg_frame_rate else "",
            "is_vfr_suspected": self.is_vfr_suspected,
            "audio_stream_count": self.audio_stream_count,
            "audio_streams": [
                {
                    "index": s.index,
                    "codec": s.codec,
                    "sample_rate": s.sample_rate,
                    "channels": s.channels,
                    "duration_sec": s.duration_sec,
                }
                for s in self.audio_streams
            ],
            "video_duration_sec": self.video_duration_sec,
        }


def parse_rational_rate(raw: Any) -> RationalRate | None:
    """Parse FFprobe rational rate string (e.g. '30000/1001') without lossy rounding."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or text in {"0/0", "N/A"}:
        return None
    if "/" in text:
        parts = text.split("/", 1)
        try:
            num = int(parts[0])
            den = int(parts[1])
        except ValueError:
            return None
        if num < 0 or den <= 0:
            return None
        return RationalRate(raw=f"{num}/{den}", num=num, den=den)
    try:
        num = int(text)
    except ValueError:
        return None
    if num < 0:
        return None
    return RationalRate(raw=f"{num}/1", num=num, den=1)


def _parse_float(value: Any) -> float | None:
    if value is None or value == "N/A":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0.0 else None


def _parse_int(value: Any) -> int | None:
    if value is None or value == "N/A":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_ffprobe_json(payload: dict[str, Any], *, require_video: bool = True) -> MediaProbeMetadata:
    """Validate and extract typed metadata from FFprobe JSON output."""
    if not isinstance(payload, dict):
        raise ProbeError("probe_invalid_json", "FFprobe output was not a JSON object.")

    streams = payload.get("streams")
    fmt = payload.get("format")
    if not isinstance(streams, list) or not isinstance(fmt, dict):
        raise ProbeError("probe_invalid_json", "FFprobe output missing streams or format object.")

    video_streams = [
        s for s in streams
        if isinstance(s, dict) and s.get("codec_type") == "video"
        # Ignore embedded cover-art MJPEG/PNG attached pics when counting real video.
        and not (isinstance(s.get("disposition"), dict) and s["disposition"].get("attached_pic") == 1)
    ]
    audio_raw = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"]

    if require_video and len(video_streams) == 0:
        raise ProbeError("no_video_stream", "Media file does not contain a valid video stream.")

    container_format = str(fmt.get("format_name") or "").strip()
    fmt_duration = _parse_float(fmt.get("duration"))

    video_codec = ""
    width: int | None = None
    height: int | None = None
    pixel_format = ""
    r_rate: RationalRate | None = None
    avg_rate: RationalRate | None = None
    is_vfr = False
    video_duration: float | None = None

    if video_streams:
        vs = video_streams[0]
        video_codec = str(vs.get("codec_name") or "").strip()
        width = _parse_int(vs.get("width"))
        height = _parse_int(vs.get("height"))
        pixel_format = str(vs.get("pix_fmt") or "").strip()
        r_rate = parse_rational_rate(vs.get("r_frame_rate"))
        avg_rate = parse_rational_rate(vs.get("avg_frame_rate"))
        video_duration = _parse_float(vs.get("duration"))
        if r_rate and avg_rate and r_rate.num > 0 and avg_rate.num > 0:
            is_vfr = Fraction(r_rate.num, r_rate.den) != Fraction(avg_rate.num, avg_rate.den)

    audio_streams: list[AudioStreamInfo] = []
    for idx, aus in enumerate(audio_raw):
        audio_streams.append(
            AudioStreamInfo(
                index=_parse_int(aus.get("index")) if _parse_int(aus.get("index")) is not None else idx,
                codec=str(aus.get("codec_name") or "").strip(),
                sample_rate=_parse_int(aus.get("sample_rate")),
                channels=_parse_int(aus.get("channels")),
                duration_sec=_parse_float(aus.get("duration")),
            )
        )

    duration_sec = fmt_duration if fmt_duration is not None else video_duration

    return MediaProbeMetadata(
        container_format=container_format,
        duration_sec=duration_sec,
        video_stream_count=len(video_streams),
        video_codec=video_codec,
        width=width,
        height=height,
        pixel_format=pixel_format,
        frame_rate=r_rate,
        avg_frame_rate=avg_rate,
        is_vfr_suspected=is_vfr,
        audio_stream_count=len(audio_streams),
        audio_streams=tuple(audio_streams),
        video_duration_sec=video_duration,
    )


def _read_bounded_stream(stream, limit_bytes: int, sink: list[bytes], overflow_flag: list[bool]) -> None:
    total = 0
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            if total + len(chunk) > limit_bytes:
                overflow_flag[0] = True
                keep = max(0, limit_bytes - total)
                if keep:
                    sink.append(chunk[:keep])
                break
            sink.append(chunk)
            total += len(chunk)
    finally:
        try:
            stream.close()
        except OSError:
            pass


def probe_media_file(
    ffprobe_path: str,
    target_path: Path,
    *,
    timeout_sec: int = 15,
    max_output_bytes: int = 1_048_576,
    require_video: bool = True,
    resources: ResourceManager | None = None,
    cancel_event: threading.Event | None = None,
) -> MediaProbeMetadata:
    """Safely probe a local media file with bounded timeout/output and argv-only execution."""
    exe = (ffprobe_path or "").strip()
    if not exe or not Path(exe).is_absolute() or not Path(exe).is_file():
        raise ProbeError("ffprobe_unavailable", "Configured ffprobe executable is missing or invalid.")
    if not target_path.is_file():
        raise ProbeError("source_not_found", "Media file does not exist.")

    cmd = [
        exe,
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "--",
        str(target_path),
    ]

    def _run() -> MediaProbeMetadata:
        if cancel_event is not None and cancel_event.is_set():
            raise OperationCancelledError("Probe cancelled before launch.")
        try:
            proc = subprocess.Popen(
                cmd,
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=_CREATE_NO_WINDOW,
            )
        except OSError as exc:
            raise ProbeError("ffprobe_launch_failed", f"Failed to run ffprobe: {type(exc).__name__}") from exc

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        out_overflow = [False]
        err_overflow = [False]

        t_out = threading.Thread(
            target=_read_bounded_stream,
            args=(proc.stdout, max_output_bytes, stdout_chunks, out_overflow),
            daemon=True,
        )
        t_err = threading.Thread(
            target=_read_bounded_stream,
            args=(proc.stderr, min(65_536, max_output_bytes), stderr_chunks, err_overflow),
            daemon=True,
        )
        t_out.start()
        t_err.start()

        try:
            returncode = proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.wait(timeout=3)
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            raise ProbeError("ffprobe_timeout", f"FFprobe timed out after {timeout_sec}s.") from exc

        t_out.join(timeout=2)
        t_err.join(timeout=2)

        if out_overflow[0]:
            raise ProbeError("ffprobe_output_too_large", "FFprobe JSON output exceeded maximum size.")

        if returncode != 0:
            err_text = redact_text(b"".join(stderr_chunks).decode("utf-8", errors="replace")).strip()
            tail = err_text.splitlines()[-1][:240] if err_text else f"Exit code {returncode}"
            raise ProbeError("ffprobe_failed", f"FFprobe failed: {tail}")

        try:
            raw_json = b"".join(stdout_chunks).decode("utf-8")
            payload = json.loads(raw_json)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProbeError("probe_invalid_json", f"Invalid FFprobe JSON output: {type(exc).__name__}") from exc

        return parse_ffprobe_json(payload, require_video=require_video)

    if resources is not None:
        with resources.acquire("probe", cancel_event=cancel_event):
            return _run()
    return _run()
