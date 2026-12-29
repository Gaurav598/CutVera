"""Audio track discovery, explicit selection rules, and canonical mono 16 kHz WAV extraction."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.logging_setup import redact_text
from app.services.resources import DiskSpaceGuard, OperationCancelledError, ResourceManager

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CANONICAL_SAMPLE_RATE = 16000
CANONICAL_CHANNELS = 1


class AudioSelectionError(ValueError):
    """Raised when audio stream selection is missing, invalid, or ambiguous."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class AudioExtractionError(RuntimeError):
    """Raised when FFmpeg cannot extract the selected audio stream."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class AudioTrackInfo:
    stream_index: int  # Absolute FFmpeg stream index
    codec: str
    language: str
    title: str
    channels: int | None
    sample_rate: int | None
    duration_sec: float | None
    start_time_sec: float


@dataclass(frozen=True)
class ExtractedAudio:
    wav_path: Path
    source_stream_index: int
    source_start_time_sec: float
    sample_rate: int
    channels: int
    duration_sec: float
    size_bytes: int
    audio_sha256: str
    extraction_params: dict[str, object]


def probe_audio_tracks(
    ffprobe_path: str,
    media_path: Path,
    *,
    timeout_sec: int = 15,
    max_output_bytes: int = 1_048_576,
    resources: ResourceManager | None = None,
) -> list[AudioTrackInfo]:
    """Query FFprobe for all audio streams preserving absolute index, language, and title."""
    exe = (ffprobe_path or "").strip()
    if not exe or not Path(exe).is_absolute() or not Path(exe).is_file():
        raise AudioExtractionError("ffprobe_unavailable", "Configured ffprobe executable not found.")
    if not media_path.is_file():
        raise AudioExtractionError("source_not_found", "Managed media file does not exist.")

    cmd = [
        exe,
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-select_streams",
        "a",
        "-print_format",
        "json",
        "-show_streams",
        "--",
        str(media_path),
    ]

    def _run() -> list[AudioTrackInfo]:
        try:
            proc = subprocess.run(
                cmd,
                shell=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout_sec,
                creationflags=_CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired as exc:
            raise AudioExtractionError("ffprobe_timeout", f"Audio probe timed out after {timeout_sec}s.") from exc
        except OSError as exc:
            raise AudioExtractionError("ffprobe_launch_failed", f"FFprobe launch error: {type(exc).__name__}") from exc

        if proc.returncode != 0:
            err = redact_text(proc.stderr.decode("utf-8", errors="replace")).strip()
            raise AudioExtractionError("ffprobe_failed", err[:240] or f"Exit code {proc.returncode}")
        if len(proc.stdout) > max_output_bytes:
            raise AudioExtractionError("ffprobe_output_too_large", "Audio probe JSON exceeded size cap.")
        try:
            payload = json.loads(proc.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AudioExtractionError("probe_invalid_json", f"Invalid FFprobe JSON: {type(exc).__name__}") from exc

        tracks: list[AudioTrackInfo] = []
        for s in payload.get("streams") or []:
            if not isinstance(s, dict):
                continue
            tags = s.get("tags") if isinstance(s.get("tags"), dict) else {}
            try:
                idx = int(s["index"])
            except (KeyError, TypeError, ValueError):
                continue
            sr = _safe_int(s.get("sample_rate"))
            ch = _safe_int(s.get("channels"))
            dur = _safe_float(s.get("duration"))
            start = _safe_float(s.get("start_time")) or 0.0
            tracks.append(
                AudioTrackInfo(
                    stream_index=idx,
                    codec=str(s.get("codec_name") or "").strip(),
                    language=str(tags.get("language") or "").strip(),
                    title=str(tags.get("title") or tags.get("handler_name") or "").strip(),
                    channels=ch,
                    sample_rate=sr,
                    duration_sec=dur,
                    start_time_sec=max(0.0, start),
                )
            )
        return tracks

    if resources is not None:
        with resources.acquire("probe"):
            return _run()
    return _run()


def select_audio_track(
    tracks: list[AudioTrackInfo],
    requested_stream_index: int | None = None,
) -> AudioTrackInfo:
    """Enforce explicit audio-track selection rules.

    - 0 tracks -> error.
    - Exactly 1 valid track and no request -> auto-select.
    - Multiple tracks and no request -> raise ambiguous selection error (never guess track 0!).
    - Explicit index -> must match one of the available absolute stream indices.
    """
    if not tracks:
        raise AudioSelectionError("no_audio_stream", "Media file contains no audio streams to transcribe.")

    if requested_stream_index is not None:
        for t in tracks:
            if t.stream_index == requested_stream_index:
                return t
        available = ", ".join(str(t.stream_index) for t in tracks)
        raise AudioSelectionError(
            "invalid_audio_stream_index",
            f"Audio stream index {requested_stream_index} not found. Available indices: {available}.",
        )

    if len(tracks) == 1:
        return tracks[0]

    options = "; ".join(
        f"index={t.stream_index} ({t.codec or 'unknown'}, {t.channels or '?'}ch"
        + (f", lang={t.language}" if t.language else "")
        + (f", title={t.title}" if t.title else "")
        + ")"
        for t in tracks
    )
    raise AudioSelectionError(
        "ambiguous_audio_streams",
        f"Multiple audio streams exist; specify --audio-stream-index explicitly. Options: {options}",
    )


def extract_canonical_audio(
    *,
    ffmpeg_path: str,
    media_path: Path,
    track: AudioTrackInfo,
    temp_dir: Path,
    duration_sec: float | None = None,
    resources: ResourceManager | None = None,
    disk_guard: DiskSpaceGuard | None = None,
    timeout_sec: int = 300,
    on_progress: Callable[[float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> ExtractedAudio:
    """Extract one audio stream to canonical 16 kHz mono PCM16 WAV under data/temp/."""
    exe = (ffmpeg_path or "").strip()
    if not exe or not Path(exe).is_absolute() or not Path(exe).is_file():
        raise AudioExtractionError("ffmpeg_unavailable", "Configured FFmpeg executable not found.")
    if not media_path.is_file():
        raise AudioExtractionError("source_not_found", "Managed media file does not exist.")

    # Estimate uncompressed 16kHz mono PCM16 WAV size (~32 KB/s) for disk guard.
    est_bytes = int((duration_sec or track.duration_sec or 60.0) * CANONICAL_SAMPLE_RATE * 2) + 4096
    if disk_guard is not None:
        disk_guard.ensure_writable(required_bytes=est_bytes)

    temp_dir.mkdir(parents=True, exist_ok=True)
    stem = f"audio_{uuid.uuid4().hex}"
    part_wav = temp_dir / f"{stem}.wav.part"
    final_wav = temp_dir / f"{stem}.wav"
    params = {
        "stream_index": track.stream_index,
        "sample_rate": CANONICAL_SAMPLE_RATE,
        "channels": CANONICAL_CHANNELS,
        "sample_fmt": "pcm_s16le",
        "container": "wav",
    }

    cmd = [
        exe,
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
        str(media_path),
        "-map",
        f"0:{int(track.stream_index)}",
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        str(CANONICAL_CHANNELS),
        "-ar",
        str(CANONICAL_SAMPLE_RATE),
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        str(part_wav),
    ]

    expected_dur = duration_sec or track.duration_sec

    def _run() -> ExtractedAudio:
        if cancel_event is not None and cancel_event.is_set():
            raise OperationCancelledError("Cancelled before audio extraction.")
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
            raise AudioExtractionError("ffmpeg_launch_failed", f"FFmpeg launch error: {type(exc).__name__}") from exc

        stderr_tail: deque[str] = deque(maxlen=30)

        def _drain_err() -> None:
            assert proc.stderr is not None
            try:
                for line in proc.stderr:
                    stderr_tail.append(line.rstrip())
            finally:
                try:
                    proc.stderr.close()
                except OSError:
                    pass

        def _drain_out() -> None:
            assert proc.stdout is not None
            last = -1.0
            try:
                for line in proc.stdout:
                    text = line.strip()
                    if on_progress and expected_dur and expected_dur > 0 and text.startswith("out_time_us="):
                        try:
                            out_s = int(text.split("=", 1)[1]) / 1_000_000.0
                        except ValueError:
                            continue
                        pct = min(99.0, max(0.0, (out_s / expected_dur) * 100.0))
                        if pct - last >= 1.0:
                            last = pct
                            on_progress(round(pct, 2))
            finally:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

        t_err = threading.Thread(target=_drain_err, daemon=True)
        t_out = threading.Thread(target=_drain_out, daemon=True)
        t_err.start()
        t_out.start()

        deadline = time.monotonic() + max(5, int(timeout_sec))
        try:
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=3.0)
                    t_err.join(timeout=2)
                    t_out.join(timeout=2)
                    _unlink_quiet(part_wav)
                    raise OperationCancelledError("Audio extraction cancelled.")
                if time.monotonic() >= deadline:
                    proc.kill()
                    proc.wait(timeout=3.0)
                    t_err.join(timeout=2)
                    t_out.join(timeout=2)
                    _unlink_quiet(part_wav)
                    raise AudioExtractionError("ffmpeg_timeout", f"Audio extraction timed out after {timeout_sec}s.")
                time.sleep(0.05)
            rc = proc.wait(timeout=5)
            t_err.join(timeout=2)
            t_out.join(timeout=2)
        except (OperationCancelledError, AudioExtractionError):
            raise
        except Exception as exc:
            _unlink_quiet(part_wav)
            raise AudioExtractionError("audio_extract_error", f"{type(exc).__name__}") from exc

        if rc != 0 or not part_wav.is_file() or part_wav.stat().st_size <= 44:
            _unlink_quiet(part_wav)
            err = redact_text("\n".join(stderr_tail))[:240]
            raise AudioExtractionError("audio_extract_failed", err or f"FFmpeg exited {rc}.")

        os.replace(part_wav, final_wav)
        if on_progress is not None:
            on_progress(100.0)

        sha, size = _hash_file(final_wav)
        actual_dur = _wav_duration(final_wav)
        return ExtractedAudio(
            wav_path=final_wav,
            source_stream_index=track.stream_index,
            source_start_time_sec=track.start_time_sec,
            sample_rate=CANONICAL_SAMPLE_RATE,
            channels=CANONICAL_CHANNELS,
            duration_sec=actual_dur,
            size_bytes=size,
            audio_sha256=sha,
            extraction_params=params,
        )

    if resources is not None:
        with resources.acquire("probe", cancel_event=cancel_event):
            return _run()
    return _run()


def _hash_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1_048_576)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _wav_duration(path: Path) -> float:
    import wave

    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
    return round(frames / rate, 6) if rate > 0 else 0.0


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _safe_int(val) -> int | None:
    try:
        return int(val) if val is not None and val != "N/A" else None
    except (TypeError, ValueError):
        return None


def _safe_float(val) -> float | None:
    try:
        f = float(val) if val is not None and val != "N/A" else None
        return f if f is not None and f >= 0 else None
    except (TypeError, ValueError):
        return None
