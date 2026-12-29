"""Tests for doctor diagnostics formatting, exit codes, DB/cache checks, and optional Ollama."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from app.config import AppConfig, FFmpegSection, OptionalAISection, PathsSection
from app.diagnostics.doctor import format_doctor_report, run_doctor
from app.jobs.lifecycle import JobRepository, JobStatus
from app.schemas import CheckStatus
from app.services.ffmpeg import BinaryVersionInfo, EncodeProbeResult, FilterCapabilityInfo
from app.services.runtime import DiskInfo, GpuInfo, MemoryInfo, OllamaInfo
from app.storage.database import Database


def _cfg(tmp_path: Path, ffmpeg_path: str = "", ffprobe_path: str = "", ollama_enabled: bool = True) -> AppConfig:
    data = tmp_path / "data"
    return AppConfig(
        paths=PathsSection(
            data_dir=str(data),
            database_dir=str(data / "database"),
            media_originals_dir=str(data / "media" / "originals"),
            analysis_cache_dir=str(data / "cache" / "analysis"),
            temp_dir=str(data / "temp"),
            logs_dir=str(data / "logs"),
            exports_dir=str(data / "exports"),
            cache_dir=str(data / "cache"),
        ),
        ffmpeg=FFmpegSection(
            ffmpeg_path=ffmpeg_path,
            ffprobe_path=ffprobe_path,
            enable_nvenc_probe=True,
        ),
        optional_ai=OptionalAISection(ollama_enabled=ollama_enabled),
    )


def test_doctor_fails_cleanly_when_ffmpeg_missing(tmp_path: Path) -> None:
    missing_ff = str((tmp_path / "missing" / "ffmpeg.exe").resolve())
    missing_fp = str((tmp_path / "missing" / "ffprobe.exe").resolve())
    cfg = _cfg(tmp_path, missing_ff, missing_fp)

    with (
        patch("app.diagnostics.doctor.probe_ollama", return_value=OllamaInfo(reachable=False, error="ConnectionRefused")),
        patch("app.diagnostics.doctor.probe_nvidia_gpu", return_value=GpuInfo(available=False, error="missing")),
        patch("app.diagnostics.doctor.probe_disk", return_value=DiskInfo(total_gb=250.0, free_gb=120.0, target="D:")),
        patch("app.diagnostics.doctor.check_port_available", return_value=(True, "ok")),
    ):
        report = run_doctor(cfg, base_dir=tmp_path)

    assert report.overall_status == CheckStatus.FAILED
    assert report.exit_code == 1
    by_id = {c.id: c for c in report.checks}
    assert by_id["ffmpeg"].status == CheckStatus.FAILED
    assert by_id["ffprobe"].status == CheckStatus.FAILED
    assert by_id["subtitle_filters"].status == CheckStatus.FAILED
    assert by_id["cpu_encoder"].status == CheckStatus.FAILED
    assert by_id["ollama_optional"].status == CheckStatus.NOT_CONFIGURED
    assert by_id["resource_manager"].status == CheckStatus.OK
    rendered = format_doctor_report(report)
    assert "[FAILED" in rendered
    assert "Fix:" in rendered


def test_doctor_passes_when_optional_ollama_unavailable_and_nvenc_falls_back(tmp_path: Path) -> None:
    ff = str((tmp_path / "ffmpeg.exe").resolve())
    fp = str((tmp_path / "ffprobe.exe").resolve())
    cfg = _cfg(tmp_path, ff, fp, ollama_enabled=True)
    db = Database.from_config(cfg, tmp_path)
    db.initialize()

    with (
        patch(
            "app.diagnostics.doctor.probe_binary_version",
            side_effect=[
                BinaryVersionInfo(True, True, ff, "ffmpeg version 9.1-test"),
                BinaryVersionInfo(True, True, fp, "ffprobe version 9.1-test"),
            ],
        ),
        patch(
            "app.diagnostics.doctor.probe_subtitle_filters",
            return_value=FilterCapabilityInfo(True, True, "ass=yes, subtitles=yes"),
        ),
        patch("app.diagnostics.doctor.probe_compiled_encoders", return_value={"libx264"}),
        patch(
            "app.diagnostics.doctor.probe_synthetic_encode",
            side_effect=[
                EncodeProbeResult("h264_nvenc", False, False, False, "not compiled in"),
                EncodeProbeResult("libx264", True, True, True, "3 frames ok"),
            ],
        ),
        patch("app.diagnostics.doctor.probe_ollama", return_value=OllamaInfo(reachable=False, error="offline")),
        patch("app.diagnostics.doctor.probe_nvidia_gpu", return_value=GpuInfo(available=True, name="RTX 4060", driver_version="621.14", memory_total_mib=8188, memory_free_mib=8000, memory_used_mib=188)),
        patch("app.diagnostics.doctor.probe_memory", return_value=MemoryInfo(total_gb=15.31, available_gb=3.5)),
        patch("app.diagnostics.doctor.probe_disk", return_value=DiskInfo(total_gb=292.97, free_gb=239.0, target="D:")),
        patch("app.diagnostics.doctor.check_port_available", return_value=(True, "available")),
    ):
        report = run_doctor(cfg, base_dir=tmp_path, expose_paths=False)

    assert report.exit_code == 0
    assert report.overall_status == CheckStatus.WARNING  # NVENC warning only
    by_id = {c.id: c for c in report.checks}
    assert by_id["ffmpeg"].status == CheckStatus.OK
    assert by_id["ffmpeg"].details == {}
    assert by_id["database"].status == CheckStatus.OK
    assert by_id["analysis_cache"].status == CheckStatus.OK
    assert by_id["stale_jobs"].status == CheckStatus.OK
    assert by_id["nvenc_encoder"].status == CheckStatus.WARNING
    assert by_id["cpu_encoder"].status == CheckStatus.OK
    assert by_id["ollama_optional"].status == CheckStatus.NOT_CONFIGURED
    assert "speech_packages" in by_id
    assert by_id["silero_vad_model"].status == CheckStatus.NOT_CONFIGURED
    assert by_id["whisper_models"].status == CheckStatus.NOT_CONFIGURED


def test_doctor_warns_on_stale_interrupted_jobs(tmp_path: Path) -> None:
    ff = str((tmp_path / "ffmpeg.exe").resolve())
    fp = str((tmp_path / "ffprobe.exe").resolve())
    cfg = _cfg(tmp_path, ff, fp, ollama_enabled=False)
    db = Database.from_config(cfg, tmp_path)
    db.initialize()
    repo = JobRepository(db)
    job, _ = repo.create_job("media_import")
    repo.transition(job.id, JobStatus.VALIDATING, event_type="start")

    with (
        patch(
            "app.diagnostics.doctor.probe_binary_version",
            side_effect=[
                BinaryVersionInfo(True, True, ff, "ffmpeg version 9.1"),
                BinaryVersionInfo(True, True, fp, "ffprobe version 9.1"),
            ],
        ),
        patch("app.diagnostics.doctor.probe_subtitle_filters", return_value=FilterCapabilityInfo(True, True, "ok")),
        patch("app.diagnostics.doctor.probe_compiled_encoders", return_value={"libx264", "h264_nvenc"}),
        patch(
            "app.diagnostics.doctor.probe_synthetic_encode",
            side_effect=[
                EncodeProbeResult("h264_nvenc", True, True, True, "ok"),
                EncodeProbeResult("libx264", True, True, True, "ok"),
            ],
        ),
        patch("app.diagnostics.doctor.probe_disk", return_value=DiskInfo(total_gb=292.97, free_gb=200.0, target="D:")),
        patch("app.diagnostics.doctor.probe_nvidia_gpu", return_value=GpuInfo(available=False, error="n/a")),
        patch("app.diagnostics.doctor.check_port_available", return_value=(True, "available")),
    ):
        report = run_doctor(cfg, base_dir=tmp_path)

    assert report.exit_code == 0
    by_id = {c.id: c for c in report.checks}
    assert by_id["stale_jobs"].status == CheckStatus.WARNING
    assert by_id["stale_jobs"].details["stale_count"] == 1


def test_doctor_fails_on_low_disk_space(tmp_path: Path) -> None:
    ff = str((tmp_path / "ffmpeg.exe").resolve())
    fp = str((tmp_path / "ffprobe.exe").resolve())
    cfg = _cfg(tmp_path, ff, fp, ollama_enabled=False)

    with (
        patch(
            "app.diagnostics.doctor.probe_binary_version",
            side_effect=[
                BinaryVersionInfo(True, True, ff, "ffmpeg version 9.1"),
                BinaryVersionInfo(True, True, fp, "ffprobe version 9.1"),
            ],
        ),
        patch("app.diagnostics.doctor.probe_subtitle_filters", return_value=FilterCapabilityInfo(True, True, "ok")),
        patch("app.diagnostics.doctor.probe_compiled_encoders", return_value={"libx264", "h264_nvenc"}),
        patch(
            "app.diagnostics.doctor.probe_synthetic_encode",
            side_effect=[
                EncodeProbeResult("h264_nvenc", True, True, True, "ok"),
                EncodeProbeResult("libx264", True, True, True, "ok"),
            ],
        ),
        patch("app.diagnostics.doctor.probe_disk", return_value=DiskInfo(total_gb=292.97, free_gb=4.2, target="D:")),
        patch("app.diagnostics.doctor.probe_nvidia_gpu", return_value=GpuInfo(available=False, error="n/a")),
        patch("app.diagnostics.doctor.check_port_available", return_value=(True, "available")),
    ):
        report = run_doctor(cfg, base_dir=tmp_path)

    assert report.exit_code == 1
    assert any(c.id == "disk_space" and c.status == CheckStatus.FAILED for c in report.checks)
