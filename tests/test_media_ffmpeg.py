"""Media ingestion, FFprobe parsing, and FFmpeg engine tests using synthetic FFmpeg 9.1 clips."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from app.jobs.lifecycle import JobRepository, JobStatus
from app.services.ffmpeg_engine import FFmpegEngine, SyntheticVideoSpec, TranscodeSpec
from app.services.ffprobe import ProbeError, parse_ffprobe_json, parse_rational_rate, probe_media_file
from app.services.media_ingest import MediaImportError, MediaIngestService, MediaRepository, stream_sha256
from app.services.resources import DiskSpaceGuard, ResourceManager
from app.storage.cache import AnalysisCache
from app.storage.database import Database
from app.storage.paths import UnsafePathError, validate_local_source_path


def test_parse_rational_frame_rate_preserves_exact_fraction() -> None:
    r = parse_rational_rate("30000/1001")
    assert r is not None
    assert r.num == 30000 and r.den == 1001 and r.raw == "30000/1001"
    assert parse_rational_rate("0/0") is None


def test_parse_ffprobe_json_rejects_missing_video_stream() -> None:
    audio_only = {
        "streams": [{"index": 0, "codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2}],
        "format": {"format_name": "mov,mp4", "duration": "1.0"},
    }
    with pytest.raises(ProbeError, match="no valid|does not contain"):
        parse_ffprobe_json(audio_only, require_video=True)


def test_reject_unc_and_directory_source_paths(tmp_path: Path) -> None:
    with pytest.raises(UnsafePathError, match="UNC"):
        validate_local_source_path(r"\\server\share\video.mp4")
    with pytest.raises(UnsafePathError, match="regular file"):
        validate_local_source_path(str(tmp_path))


def test_reject_symlink_source_if_supported(tmp_path: Path) -> None:
    target = tmp_path / "real.mp4"
    target.write_bytes(b"dummy")
    link = tmp_path / "link.mp4"
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("OS policy does not allow creating symlinks without elevation.")
    with pytest.raises(UnsafePathError, match="reparse|Symlink"):
        validate_local_source_path(str(link))


@pytest.mark.media
def test_ffprobe_invalid_executable_and_corrupt_file(real_ffmpeg_paths: tuple[str, str], tmp_path: Path) -> None:
    _, ffprobe = real_ffmpeg_paths
    dummy = tmp_path / "corrupt.mp4"
    dummy.write_bytes(b"not-a-valid-mp4-header")
    with pytest.raises(ProbeError) as exc1:
        probe_media_file(str(tmp_path / "missing_ffprobe.exe"), dummy)
    assert exc1.value.code == "ffprobe_unavailable"

    with pytest.raises(ProbeError) as exc2:
        probe_media_file(ffprobe, dummy)
    assert exc2.value.code == "ffprobe_failed"


@pytest.mark.media
def test_end_to_end_synthetic_import_dedup_and_rejections(
    real_ffmpeg_paths: tuple[str, str],
    initialized_db: Database,
    tmp_path: Path,
) -> None:
    ffmpeg, ffprobe = real_ffmpeg_paths
    data_dir = tmp_path / "data"
    originals_dir = data_dir / "media" / "originals"
    cache_dir = data_dir / "cache" / "analysis"
    src_dir = tmp_path / "user_videos"
    src_dir.mkdir(parents=True)

    engine = FFmpegEngine(ffmpeg_path=ffmpeg, ffprobe_path=ffprobe)
    sample_mp4 = src_dir / "sample clip (test).mp4"
    gen = engine.generate_synthetic(
        SyntheticVideoSpec(output_path=sample_mp4, width=320, height=240, fps=30, duration_sec=0.8)
    )
    assert gen.ok and gen.output_probe is not None
    orig_hash, orig_size = stream_sha256(sample_mp4)

    cache = AnalysisCache(initialized_db, data_dir=data_dir, cache_dir=cache_dir)
    media_repo = MediaRepository(initialized_db)
    job_repo = JobRepository(initialized_db)
    svc = MediaIngestService(
        db=initialized_db,
        media_repo=media_repo,
        job_repo=job_repo,
        data_dir=data_dir,
        originals_dir=originals_dir,
        ffprobe_path=ffprobe,
        disk_guard=DiskSpaceGuard(data_dir, warn_gb=20.0, fail_gb=0.01),
        resources=ResourceManager(),
        cache=cache,
    )

    # 1. Valid import leaves original untouched & stores relative managed path.
    res1 = svc.import_local_file(str(sample_mp4))
    assert res1.duplicate is False
    assert res1.job.status == JobStatus.COMPLETED
    assert res1.asset.sha256 == orig_hash
    assert res1.asset.original_filename == "sample clip (test).mp4"
    assert not Path(res1.asset.managed_rel_path).is_absolute()
    assert sample_mp4.is_file() and stream_sha256(sample_mp4) == (orig_hash, orig_size)
    assert cache.get(file_sha256=orig_hash, operation="ffprobe_metadata", params={"require_video": True}) is not None

    # 2. Duplicate hash import returns existing asset without duplicating files.
    res2 = svc.import_local_file(str(sample_mp4))
    assert res2.duplicate is True
    assert res2.asset.id == res1.asset.id
    assert len(list(originals_dir.iterdir())) == 1

    # 3. Empty file rejected.
    empty_mp4 = src_dir / "empty.mp4"
    empty_mp4.write_bytes(b"")
    with pytest.raises(MediaImportError) as e_empty:
        svc.import_local_file(str(empty_mp4))
    assert e_empty.value.code == "empty_file"

    # 4. Unsupported extension rejected.
    bad_ext = src_dir / "notes.txt"
    bad_ext.write_text("hello", encoding="utf-8")
    with pytest.raises(MediaImportError) as e_ext:
        svc.import_local_file(str(bad_ext))
    assert e_ext.value.code == "unsupported_extension"

    # 5. Corrupt MP4 rejected and leaves no staged copy in originals_dir.
    corrupt_mp4 = src_dir / "corrupt.mp4"
    corrupt_mp4.write_bytes(b"\x00\x00\x00\x20junkcorruptdata" * 10)
    with pytest.raises(MediaImportError) as e_corrupt:
        svc.import_local_file(str(corrupt_mp4))
    assert e_corrupt.value.code == "ffprobe_failed"
    assert len(list(originals_dir.iterdir())) == 1


@pytest.mark.media
def test_ffmpeg_engine_nvenc_fallback_timeout_and_cancellation(
    real_ffmpeg_paths: tuple[str, str],
    tmp_path: Path,
) -> None:
    ffmpeg, ffprobe = real_ffmpeg_paths
    engine = FFmpegEngine(ffmpeg_path=ffmpeg, ffprobe_path=ffprobe, resources=ResourceManager())

    # 1. Invalid binary error.
    bad_engine = FFmpegEngine(ffmpeg_path=str(tmp_path / "nope.exe"), ffprobe_path=ffprobe)
    assert bad_engine.generate_synthetic(SyntheticVideoSpec(output_path=tmp_path / "x.mp4")).error_code == "ffmpeg_unavailable"

    # 2. Progress callback + auto encoder + output probe verification.
    src = tmp_path / "src.mp4"
    progress_seen: list[float] = []
    gen = engine.generate_synthetic(
        SyntheticVideoSpec(output_path=src, width=256, height=256, fps=30, duration_sec=0.6, encoder="auto"),
        on_progress=progress_seen.append,
    )
    assert gen.ok and gen.output_probe is not None
    assert gen.encoder_used in {"h264_nvenc", "libx264"}
    assert 100.0 in progress_seen

    # 3. Transcode with CPU fallback simulation (invalid/uncompiled NVENC state).
    out_fb = tmp_path / "fb.mp4"
    engine._nvenc_cache = False
    tr = engine.transcode(TranscodeSpec(input_path=src, output_path=out_fb, encoder="auto", duration_limit_sec=0.4))
    assert tr.ok and tr.encoder_used == "libx264" and tr.fallback_used is True

    # 4. Cancellation terminates running FFmpeg process cleanly & removes .part output.
    cancel_ev = threading.Event()
    out_cancel = tmp_path / "cancelled.mp4"
    timer = threading.Timer(0.25, cancel_ev.set)
    timer.start()
    try:
        res_cancel = engine.generate_synthetic(
            SyntheticVideoSpec(output_path=out_cancel, width=640, height=480, fps=30, duration_sec=120.0, encoder="libx264"),
            cancel_event=cancel_ev,
            timeout_sec=20,
        )
    finally:
        timer.cancel()
    assert res_cancel.cancelled is True
    assert not out_cancel.exists()
    assert not out_cancel.with_name("cancelled.mp4.part").exists()

    # 5. Timeout terminates FFmpeg cleanly.
    out_to = tmp_path / "timedout.mp4"
    start = time.monotonic()
    res_to = engine.generate_synthetic(
        SyntheticVideoSpec(output_path=out_to, width=640, height=480, fps=30, duration_sec=120.0, encoder="libx264"),
        timeout_sec=1,
    )
    assert res_to.timed_out is True
    assert time.monotonic() - start < 10.0
    assert not out_to.exists()
