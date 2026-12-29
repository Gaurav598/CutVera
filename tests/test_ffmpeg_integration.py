"""Integration checks against the configured portable FFmpeg/FFprobe binaries."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import DEFAULT_CONFIG_PATH, load_config
from app.services.ffmpeg import (
    _FILTER_NAME_RE,
    probe_binary_version,
    probe_compiled_encoders,
    probe_subtitle_filters,
    probe_synthetic_encode,
)


def test_filter_parser_handles_ffmpeg_8_and_9_formats() -> None:
    sample_old = " ... ass               V->V       Render ASS\n TSC subtitles         V->V       Render text\n"
    sample_v9 = " .. ass               V->V       Render ASS\n .. subtitles         V->V       Render text\n"
    assert {"ass", "subtitles"}.issubset(set(_FILTER_NAME_RE.findall(sample_old)))
    assert {"ass", "subtitles"}.issubset(set(_FILTER_NAME_RE.findall(sample_v9)))


@pytest.mark.media
def test_portable_ffmpeg_and_ffprobe_capabilities() -> None:
    cfg = load_config(DEFAULT_CONFIG_PATH)
    ff = probe_binary_version(cfg.ffmpeg.ffmpeg_path, timeout_sec=cfg.ffmpeg.probe_timeout_sec)
    fp = probe_binary_version(cfg.ffmpeg.ffprobe_path, timeout_sec=cfg.ffmpeg.probe_timeout_sec)
    assert ff.exists and ff.version_line, f"FFmpeg missing or unreadable: {ff.error}"
    assert fp.exists and fp.version_line, f"FFprobe missing or unreadable: {fp.error}"

    subs = probe_subtitle_filters(ff.path, timeout_sec=cfg.ffmpeg.probe_timeout_sec)
    assert subs.ass_filter, "FFmpeg missing 'ass' filter"
    assert subs.subtitles_filter, "FFmpeg missing 'subtitles' filter (libass)"

    encoders = probe_compiled_encoders(ff.path, timeout_sec=cfg.ffmpeg.probe_timeout_sec)
    x264 = probe_synthetic_encode(
        ff.path,
        "libx264",
        compiled_encoders=encoders,
        extra_args=["-preset", "ultrafast"],
        timeout_sec=cfg.ffmpeg.probe_timeout_sec,
    )
    assert x264.probe_ok, f"CPU libx264 synthetic encode failed: {x264.detail}"

    if "h264_nvenc" in encoders and cfg.ffmpeg.enable_nvenc_probe:
        nv = probe_synthetic_encode(
            ff.path,
            "h264_nvenc",
            compiled_encoders=encoders,
            timeout_sec=cfg.ffmpeg.probe_timeout_sec,
        )
        assert nv.probe_attempted is True
