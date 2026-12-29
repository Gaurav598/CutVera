"""External FFmpeg / FFprobe capability probes using explicit argv arrays only."""

from __future__ import annotations

import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CommandResult:
    ok: bool
    returncode: int | None
    stdout: str
    stderr: str
    error: str = ""


@dataclass(frozen=True)
class BinaryVersionInfo:
    configured: bool
    exists: bool
    path: str
    version_line: str = ""
    configuration: str = ""
    error: str = ""


@dataclass(frozen=True)
class EncodeProbeResult:
    encoder: str
    compiled_in: bool
    probe_attempted: bool
    probe_ok: bool
    detail: str = ""


@dataclass(frozen=True)
class FilterCapabilityInfo:
    ass_filter: bool
    subtitles_filter: bool
    detail: str = ""


_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# FFmpeg 7/8 prints 3 flag chars (TSC), whereas FFmpeg 9.1 prints 2 flag chars (TS).
_FILTER_NAME_RE = re.compile(r"^\s*[TSC\.]{2,3}\s+([a-zA-Z0-9_]+)\s+[AVN\|]+->", re.MULTILINE)
_ENCODER_NAME_RE = re.compile(r"^\s*[VAS][\.F][\.S][\.X][\.B][\.D]\s+([a-zA-Z0-9_]+)\s+", re.MULTILINE)


def run_argv(args: list[str], *, timeout_sec: int = 15) -> CommandResult:
    """Execute a subprocess safely with shell=False and bounded timeout."""
    if not args or not isinstance(args[0], str):
        return CommandResult(False, None, "", "", "Empty or invalid command arguments")
    try:
        completed = subprocess.run(
            args,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            creationflags=_CREATE_NO_WINDOW,
        )
        return CommandResult(
            ok=completed.returncode == 0,
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )
    except subprocess.TimeoutExpired:
        return CommandResult(False, None, "", "", f"Timed out after {timeout_sec}s")
    except OSError as exc:
        return CommandResult(False, None, "", "", f"{type(exc).__name__}: {exc}")


def _extract_version_and_config(output: str) -> tuple[str, str]:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    version_line = lines[0] if lines else ""
    configuration = ""
    for line in lines[1:]:
        if line.startswith("configuration:"):
            configuration = line.removeprefix("configuration:").strip()
            break
    return version_line, configuration


def probe_binary_version(exe_path: str, *, timeout_sec: int = 15) -> BinaryVersionInfo:
    """Check an explicitly configured FFmpeg or FFprobe executable path."""
    cleaned = (exe_path or "").strip()
    if not cleaned:
        return BinaryVersionInfo(configured=False, exists=False, path="")
    target = Path(cleaned)
    if not target.is_absolute():
        return BinaryVersionInfo(
            configured=True,
            exists=False,
            path=cleaned,
            error="Configured path must be absolute.",
        )
    if not target.is_file():
        return BinaryVersionInfo(
            configured=True,
            exists=False,
            path=str(target),
            error="Executable file not found at configured path.",
        )

    res = run_argv([str(target), "-version"], timeout_sec=timeout_sec)
    if not res.ok:
        return BinaryVersionInfo(
            configured=True,
            exists=True,
            path=str(target),
            error=res.error or (res.stderr.strip().splitlines()[-1] if res.stderr.strip() else "Non-zero exit"),
        )
    version_line, configuration = _extract_version_and_config(res.stdout)
    return BinaryVersionInfo(
        configured=True,
        exists=True,
        path=str(target),
        version_line=version_line,
        configuration=configuration,
    )


def probe_subtitle_filters(ffmpeg_path: str, *, timeout_sec: int = 15) -> FilterCapabilityInfo:
    """Verify libass subtitle filter availability (`ass` and `subtitles`)."""
    res = run_argv([ffmpeg_path, "-hide_banner", "-filters"], timeout_sec=timeout_sec)
    if not res.ok:
        return FilterCapabilityInfo(
            ass_filter=False,
            subtitles_filter=False,
            detail=res.error or "Failed to query FFmpeg filters.",
        )
    filters = set(_FILTER_NAME_RE.findall(res.stdout))
    has_ass = "ass" in filters
    has_subtitles = "subtitles" in filters
    detail = f"ass={'yes' if has_ass else 'no'}, subtitles={'yes' if has_subtitles else 'no'}"
    return FilterCapabilityInfo(ass_filter=has_ass, subtitles_filter=has_subtitles, detail=detail)


def probe_compiled_encoders(ffmpeg_path: str, *, timeout_sec: int = 15) -> set[str]:
    """Return the set of encoder names compiled into the FFmpeg binary."""
    res = run_argv([ffmpeg_path, "-hide_banner", "-encoders"], timeout_sec=timeout_sec)
    if not res.ok:
        return set()
    return set(_ENCODER_NAME_RE.findall(res.stdout))


def probe_synthetic_encode(
    ffmpeg_path: str,
    encoder: str,
    *,
    compiled_encoders: set[str] | None = None,
    extra_args: list[str] | None = None,
    timeout_sec: int = 15,
    temp_root: str = "",
) -> EncodeProbeResult:
    """Run a tiny real synthetic encode outside the Git repository to prove encoder viability."""
    encoders = compiled_encoders if compiled_encoders is not None else probe_compiled_encoders(
        ffmpeg_path, timeout_sec=timeout_sec
    )
    if encoder not in encoders:
        return EncodeProbeResult(
            encoder=encoder,
            compiled_in=False,
            probe_attempted=False,
            probe_ok=False,
            detail=f"{encoder} is not compiled into this FFmpeg build.",
        )

    temp_kwargs: dict[str, str] = {"prefix": "cutvera-probe-"}
    if temp_root:
        temp_kwargs["dir"] = temp_root

    try:
        with tempfile.TemporaryDirectory(**temp_kwargs) as tmpdir:
            out_file = Path(tmpdir) / f"probe_{encoder}.mp4"
            cmd = [
                ffmpeg_path,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=256x256:r=30:d=0.12",
                "-frames:v",
                "3",
                "-pix_fmt",
                "yuv420p",
                "-c:v",
                encoder,
            ]
            if extra_args:
                cmd.extend(extra_args)
            cmd.append(str(out_file))

            res = run_argv(cmd, timeout_sec=timeout_sec)
            if not res.ok:
                tail = (res.stderr or res.error).strip().splitlines()
                msg = tail[-1][:240] if tail else "Encode exited non-zero."
                return EncodeProbeResult(
                    encoder=encoder,
                    compiled_in=True,
                    probe_attempted=True,
                    probe_ok=False,
                    detail=msg,
                )
            if not out_file.is_file() or out_file.stat().st_size == 0:
                return EncodeProbeResult(
                    encoder=encoder,
                    compiled_in=True,
                    probe_attempted=True,
                    probe_ok=False,
                    detail="Encoder returned success but produced no output bytes.",
                )
            size_bytes = out_file.stat().st_size
            return EncodeProbeResult(
                encoder=encoder,
                compiled_in=True,
                probe_attempted=True,
                probe_ok=True,
                detail=f"Synthetic 3-frame 256x256 encode succeeded ({size_bytes} bytes).",
            )
    except OSError as exc:
        return EncodeProbeResult(
            encoder=encoder,
            compiled_in=True,
            probe_attempted=True,
            probe_ok=False,
            detail=f"Temporary probe error: {type(exc).__name__}: {exc}",
        )
