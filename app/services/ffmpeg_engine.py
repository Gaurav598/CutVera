"""Reusable, safe FFmpeg execution engine with progress, timeout, cancellation & fallback."""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from app.logging_setup import redact_text
from app.services.ffmpeg import probe_compiled_encoders, probe_synthetic_encode
from app.services.ffprobe import MediaProbeMetadata, ProbeError, probe_media_file
from app.services.resources import (
    DiskSpaceGuard,
    OperationCancelledError,
    ResourceManager,
)

logger = logging.getLogger("autoclipper.ffmpeg")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

VideoEncoderChoice = Literal["auto", "h264_nvenc", "libx264"]
ProgressCallback = Callable[[float], None]


@dataclass(frozen=True)
class TranscodeSpec:
    """Typed internal specification for basic H.264 transcoding (no raw CLI strings)."""

    input_path: Path
    output_path: Path
    encoder: VideoEncoderChoice = "auto"
    duration_limit_sec: float | None = None
    expected_duration_sec: float | None = None
    pixel_format: str = "yuv420p"
    preset: str = "veryfast"
    include_audio: bool = True
    verify_output: bool = True


@dataclass(frozen=True)
class SyntheticVideoSpec:
    """Typed internal specification for tiny synthetic lavfi test clips."""

    output_path: Path
    width: int = 320
    height: int = 240
    fps: int = 30
    duration_sec: float = 1.0
    color: str = "blue"
    include_audio_tone: bool = True
    encoder: VideoEncoderChoice = "libx264"
    verify_output: bool = True


@dataclass(frozen=True)
class FFmpegRunResult:
    ok: bool
    returncode: int | None
    duration_sec: float
    encoder_used: str
    fallback_used: bool
    output_path: Path | None
    output_size_bytes: int
    output_probe: MediaProbeMetadata | None = None
    cancelled: bool = False
    timed_out: bool = False
    error_code: str | None = None
    error_message: str | None = None
    stderr_tail: str = ""


class FFmpegEngine:
    """Executes typed FFmpeg operations without shell interpolation."""

    def __init__(
        self,
        *,
        ffmpeg_path: str,
        ffprobe_path: str,
        resources: ResourceManager | None = None,
        disk_guard: DiskSpaceGuard | None = None,
        exec_timeout_sec: int = 300,
        probe_timeout_sec: int = 15,
        max_output_bytes: int = 1_048_576,
    ) -> None:
        self.ffmpeg_path = (ffmpeg_path or "").strip()
        self.ffprobe_path = (ffprobe_path or "").strip()
        self.resources = resources
        self.disk_guard = disk_guard
        self.exec_timeout_sec = max(1, int(exec_timeout_sec))
        self.probe_timeout_sec = max(2, int(probe_timeout_sec))
        self.max_output_bytes = max(16_384, int(max_output_bytes))
        self._nvenc_cache: bool | None = None
        self._cache_lock = threading.Lock()

    def _validate_binary(self) -> tuple[bool, str]:
        if not self.ffmpeg_path:
            return False, "ffmpeg_path is not configured."
        target = Path(self.ffmpeg_path)
        if not target.is_absolute() or not target.is_file():
            return False, "Configured FFmpeg executable does not exist."
        return True, ""

    def select_encoder(self, requested: VideoEncoderChoice, *, force_reprobe: bool = False) -> tuple[str, bool]:
        """Resolve encoder choice with safe CPU libx264 fallback if NVENC is unavailable."""
        if requested == "libx264":
            return "libx264", False

        with self._cache_lock:
            if force_reprobe or self._nvenc_cache is None:
                compiled = probe_compiled_encoders(self.ffmpeg_path, timeout_sec=self.probe_timeout_sec)
                if "h264_nvenc" not in compiled:
                    self._nvenc_cache = False
                else:
                    res = probe_synthetic_encode(
                        self.ffmpeg_path,
                        "h264_nvenc",
                        compiled_encoders=compiled,
                        timeout_sec=self.probe_timeout_sec,
                    )
                    self._nvenc_cache = res.probe_ok
            nvenc_ok = self._nvenc_cache

        if nvenc_ok:
            return "h264_nvenc", False
        # Fallback cleanly to CPU libx264 for both 'auto' and unavailable 'h264_nvenc'.
        return "libx264", True

    def transcode(
        self,
        spec: TranscodeSpec,
        *,
        on_progress: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        timeout_sec: int | None = None,
        required_bytes: int = 0,
    ) -> FFmpegRunResult:
        """Transcode a local file safely to `.part`, optionally probe, then atomically rename."""
        valid, err = self._validate_binary()
        if not valid:
            return FFmpegRunResult(
                ok=False,
                returncode=None,
                duration_sec=0.0,
                encoder_used="",
                fallback_used=False,
                output_path=None,
                output_size_bytes=0,
                error_code="ffmpeg_unavailable",
                error_message=err,
            )
        if not spec.input_path.is_file():
            return FFmpegRunResult(
                ok=False,
                returncode=None,
                duration_sec=0.0,
                encoder_used="",
                fallback_used=False,
                output_path=None,
                output_size_bytes=0,
                error_code="input_not_found",
                error_message="Input media file does not exist.",
            )

        encoder, fallback_used = self.select_encoder(spec.encoder)
        part_path = spec.output_path.with_name(f"{spec.output_path.name}.part")
        cmd = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-progress",
            "pipe:1",
            "-nostats",
            "-y",
            "-protocol_whitelist",
            "file,pipe",
            "-i",
            str(spec.input_path),
        ]
        if spec.duration_limit_sec is not None:
            cmd.extend(["-t", f"{max(0.1, float(spec.duration_limit_sec)):.3f}"])
        cmd.extend(["-pix_fmt", spec.pixel_format, "-c:v", encoder])
        if encoder == "libx264":
            cmd.extend(["-preset", spec.preset])
        if spec.include_audio:
            cmd.extend(["-c:a", "aac"])
        else:
            cmd.append("-an")
        cmd.extend(["-f", "mp4", str(part_path)])

        expected_dur = spec.duration_limit_sec or spec.expected_duration_sec
        return self._execute(
            cmd=cmd,
            part_path=part_path,
            final_path=spec.output_path,
            encoder_used=encoder,
            fallback_used=fallback_used,
            expected_duration_sec=expected_dur,
            verify_output=spec.verify_output,
            on_progress=on_progress,
            cancel_event=cancel_event,
            timeout_sec=timeout_sec,
            required_bytes=required_bytes,
        )

    def generate_synthetic(
        self,
        spec: SyntheticVideoSpec,
        *,
        on_progress: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        timeout_sec: int | None = None,
    ) -> FFmpegRunResult:
        """Generate a synthetic test video via internal lavfi parameters (zero untrusted inputs)."""
        valid, err = self._validate_binary()
        if not valid:
            return FFmpegRunResult(
                ok=False,
                returncode=None,
                duration_sec=0.0,
                encoder_used="",
                fallback_used=False,
                output_path=None,
                output_size_bytes=0,
                error_code="ffmpeg_unavailable",
                error_message=err,
            )

        encoder, fallback_used = self.select_encoder(spec.encoder)
        part_path = spec.output_path.with_name(f"{spec.output_path.name}.part")
        dur = max(0.1, float(spec.duration_sec))
        cmd = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-progress",
            "pipe:1",
            "-nostats",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={spec.color}:s={int(spec.width)}x{int(spec.height)}:r={int(spec.fps)}:d={dur:.3f}",
        ]
        if spec.include_audio_tone:
            cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:duration={dur:.3f}"])
        cmd.extend(["-pix_fmt", "yuv420p", "-c:v", encoder])
        if encoder == "libx264":
            cmd.extend(["-preset", "ultrafast"])
        if spec.include_audio_tone:
            cmd.extend(["-c:a", "aac", "-shortest"])
        cmd.extend(["-f", "mp4", str(part_path)])

        return self._execute(
            cmd=cmd,
            part_path=part_path,
            final_path=spec.output_path,
            encoder_used=encoder,
            fallback_used=fallback_used,
            expected_duration_sec=dur,
            verify_output=spec.verify_output,
            on_progress=on_progress,
            cancel_event=cancel_event,
            timeout_sec=timeout_sec,
            required_bytes=0,
        )

    def _execute(
        self,
        *,
        cmd: list[str],
        part_path: Path,
        final_path: Path,
        encoder_used: str,
        fallback_used: bool,
        expected_duration_sec: float | None,
        verify_output: bool,
        on_progress: ProgressCallback | None,
        cancel_event: threading.Event | None,
        timeout_sec: int | None,
        required_bytes: int,
    ) -> FFmpegRunResult:
        started = time.monotonic()
        limit_timeout = self.exec_timeout_sec if timeout_sec is None else max(1, int(timeout_sec))

        if self.disk_guard is not None:
            self.disk_guard.ensure_writable(required_bytes=required_bytes)

        def _cleanup_part() -> None:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass

        def _run_locked() -> FFmpegRunResult:
            if cancel_event is not None and cancel_event.is_set():
                return FFmpegRunResult(
                    ok=False,
                    returncode=None,
                    duration_sec=0.0,
                    encoder_used=encoder_used,
                    fallback_used=fallback_used,
                    output_path=None,
                    output_size_bytes=0,
                    cancelled=True,
                    error_code="cancelled",
                    error_message="FFmpeg operation cancelled before start.",
                )

            final_path.parent.mkdir(parents=True, exist_ok=True)
            _cleanup_part()

            try:
                proc = subprocess.Popen(
                    cmd,
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=_CREATE_NO_WINDOW,
                )
            except OSError as exc:
                return FFmpegRunResult(
                    ok=False,
                    returncode=None,
                    duration_sec=round(time.monotonic() - started, 3),
                    encoder_used=encoder_used,
                    fallback_used=fallback_used,
                    output_path=None,
                    output_size_bytes=0,
                    error_code="ffmpeg_launch_failed",
                    error_message=f"Failed to start FFmpeg: {type(exc).__name__}",
                )

            stderr_lines: deque[str] = deque(maxlen=40)
            stderr_bytes = [0]
            max_err = min(65_536, self.max_output_bytes)

            def _drain_stderr() -> None:
                assert proc.stderr is not None
                try:
                    for line in proc.stderr:
                        if stderr_bytes[0] < max_err:
                            stderr_lines.append(line.rstrip())
                            stderr_bytes[0] += len(line)
                finally:
                    try:
                        proc.stderr.close()
                    except OSError:
                        pass

            def _drain_progress() -> None:
                assert proc.stdout is not None
                last_pct = -1.0
                try:
                    for line in proc.stdout:
                        text = line.strip()
                        if (
                            on_progress is not None
                            and expected_duration_sec
                            and expected_duration_sec > 0
                            and text.startswith("out_time_us=")
                        ):
                            raw_us = text.split("=", 1)[1]
                            try:
                                out_sec = int(raw_us) / 1_000_000.0
                            except ValueError:
                                continue
                            pct = min(99.0, max(0.0, (out_sec / expected_duration_sec) * 100.0))
                            if pct - last_pct >= 0.5:
                                last_pct = pct
                                on_progress(round(pct, 2))
                finally:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass

            t_err = threading.Thread(target=_drain_stderr, daemon=True)
            t_out = threading.Thread(target=_drain_progress, daemon=True)
            t_err.start()
            t_out.start()

            cancelled = False
            timed_out = False
            deadline = time.monotonic() + limit_timeout

            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    _terminate_process(proc)
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    _terminate_process(proc)
                    break
                time.sleep(0.05)

            returncode = proc.wait(timeout=5)
            t_err.join(timeout=2)
            t_out.join(timeout=2)

            elapsed = round(time.monotonic() - started, 3)
            stderr_tail = redact_text("\n".join(stderr_lines))[:2048]

            if cancelled:
                _cleanup_part()
                return FFmpegRunResult(
                    ok=False,
                    returncode=returncode,
                    duration_sec=elapsed,
                    encoder_used=encoder_used,
                    fallback_used=fallback_used,
                    output_path=None,
                    output_size_bytes=0,
                    cancelled=True,
                    error_code="cancelled",
                    error_message="FFmpeg process cancelled cleanly.",
                    stderr_tail=stderr_tail,
                )

            if timed_out:
                _cleanup_part()
                return FFmpegRunResult(
                    ok=False,
                    returncode=returncode,
                    duration_sec=elapsed,
                    encoder_used=encoder_used,
                    fallback_used=fallback_used,
                    output_path=None,
                    output_size_bytes=0,
                    timed_out=True,
                    error_code="ffmpeg_timeout",
                    error_message=f"FFmpeg timed out after {limit_timeout}s.",
                    stderr_tail=stderr_tail,
                )

            if returncode != 0:
                _cleanup_part()
                return FFmpegRunResult(
                    ok=False,
                    returncode=returncode,
                    duration_sec=elapsed,
                    encoder_used=encoder_used,
                    fallback_used=fallback_used,
                    output_path=None,
                    output_size_bytes=0,
                    error_code="ffmpeg_failed",
                    error_message=stderr_tail.splitlines()[-1][:240]
                    if stderr_tail
                    else f"FFmpeg exited with code {returncode}.",
                    stderr_tail=stderr_tail,
                )

            if not part_path.is_file() or part_path.stat().st_size == 0:
                _cleanup_part()
                return FFmpegRunResult(
                    ok=False,
                    returncode=returncode,
                    duration_sec=elapsed,
                    encoder_used=encoder_used,
                    fallback_used=fallback_used,
                    output_path=None,
                    output_size_bytes=0,
                    error_code="ffmpeg_empty_output",
                    error_message="FFmpeg finished without producing a non-empty output file.",
                    stderr_tail=stderr_tail,
                )

            output_probe: MediaProbeMetadata | None = None
            if verify_output:
                try:
                    output_probe = probe_media_file(
                        self.ffprobe_path,
                        part_path,
                        timeout_sec=self.probe_timeout_sec,
                        max_output_bytes=self.max_output_bytes,
                        require_video=True,
                        resources=None,
                    )
                except ProbeError as exc:
                    _cleanup_part()
                    return FFmpegRunResult(
                        ok=False,
                        returncode=returncode,
                        duration_sec=elapsed,
                        encoder_used=encoder_used,
                        fallback_used=fallback_used,
                        output_path=None,
                        output_size_bytes=0,
                        error_code=f"output_verify_{exc.code}",
                        error_message=exc.message,
                        stderr_tail=stderr_tail,
                    )

            size_bytes = part_path.stat().st_size
            os.replace(part_path, final_path)
            if on_progress is not None:
                on_progress(100.0)
            logger.info(
                "FFmpeg execution succeeded",
                extra={
                    "encoder": encoder_used,
                    "fallback_used": fallback_used,
                    "duration_sec": elapsed,
                    "output_bytes": size_bytes,
                },
            )
            return FFmpegRunResult(
                ok=True,
                returncode=returncode,
                duration_sec=elapsed,
                encoder_used=encoder_used,
                fallback_used=fallback_used,
                output_path=final_path,
                output_size_bytes=size_bytes,
                output_probe=output_probe,
                stderr_tail=stderr_tail,
            )

        if self.resources is not None:
            try:
                with self.resources.acquire("transcode", cancel_event=cancel_event):
                    return _run_locked()
            except OperationCancelledError:
                return FFmpegRunResult(
                    ok=False,
                    returncode=None,
                    duration_sec=round(time.monotonic() - started, 3),
                    encoder_used=encoder_used,
                    fallback_used=fallback_used,
                    output_path=None,
                    output_size_bytes=0,
                    cancelled=True,
                    error_code="cancelled",
                    error_message="Cancelled while waiting for transcode lease.",
                )
        return _run_locked()


def _terminate_process(proc: subprocess.Popen) -> None:
    """Terminate a running FFmpeg child process safely on Windows and POSIX."""
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
