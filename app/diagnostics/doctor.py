"""Doctor diagnostics covering Phase 1 & Phase 2 runtime, DB, cache, FFmpeg, and resource health."""

from __future__ import annotations

import importlib.metadata
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path

from app import __version__
from app.config import AppConfig
from app.schemas import CheckStatus, DoctorCheck, DoctorReport
from app.services.ffmpeg import (
    probe_binary_version,
    probe_compiled_encoders,
    probe_subtitle_filters,
    probe_synthetic_encode,
)
from app.services.resources import ResourceManager
from app.services.runtime import (
    check_directory_rw,
    check_port_available,
    probe_disk,
    probe_memory,
    probe_nvidia_gpu,
    probe_ollama,
)
from app.storage.cache import AnalysisCache
from app.storage.database import SCHEMA_VERSION, Database, DatabaseError
from app.rendering.face_detector import YUNET_MODEL_NAME, YUNET_SHA256
from app.transcription.models import list_models_status, probe_cuda_runtime
from app.transcription.vad import SILERO_VAD_V5_SHA256, SILERO_VAD_V5_TAG, verify_sha256

REQUIRED_PACKAGES = ("fastapi", "uvicorn", "pydantic")
OPTIONAL_ASR_PACKAGES = ("faster-whisper", "ctranslate2", "onnxruntime", "av", "numpy")
OPTIONAL_DEV_PACKAGES = ("pytest", "httpx")


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _summarize_report(checks: list[DoctorCheck]) -> DoctorReport:
    ok_count = sum(1 for c in checks if c.status == CheckStatus.OK)
    warn_count = sum(1 for c in checks if c.status == CheckStatus.WARNING)
    fail_count = sum(1 for c in checks if c.status == CheckStatus.FAILED)
    not_cfg_count = sum(1 for c in checks if c.status == CheckStatus.NOT_CONFIGURED)

    required_failed = any(c.required and c.status == CheckStatus.FAILED for c in checks)
    any_failed = fail_count > 0
    if required_failed:
        overall = CheckStatus.FAILED
        exit_code = 1
    elif any_failed or warn_count > 0:
        overall = CheckStatus.WARNING
        exit_code = 0
    else:
        overall = CheckStatus.OK
        exit_code = 0

    return DoctorReport(
        app_version=__version__,
        checked_at=datetime.now(timezone.utc),
        overall_status=overall,
        exit_code=exit_code,
        ok_count=ok_count,
        warning_count=warn_count,
        failed_count=fail_count,
        not_configured_count=not_cfg_count,
        checks=checks,
    )


def run_doctor(
    config: AppConfig,
    *,
    base_dir: Path | None = None,
    server_self_listening: bool = False,
    run_encode_probes: bool = True,
    expose_paths: bool = True,
    resources: ResourceManager | None = None,
) -> DoctorReport:
    """Execute all diagnostics checks without loading AI models or exposing secrets."""
    checks: list[DoctorCheck] = []

    # 1. OS & Python compatibility
    py_ver = sys.version_info
    py_str = f"{py_ver.major}.{py_ver.minor}.{py_ver.micro}"
    os_str = f"{platform.system()} {platform.release()} ({platform.machine()})"
    if (py_ver.major, py_ver.minor) >= (3, 12):
        checks.append(
            DoctorCheck(
                id="os_python",
                name="OS and Python compatibility",
                status=CheckStatus.OK,
                summary=f"{os_str}, Python {py_str}.",
                details={"os": platform.system(), "python": py_str},
            )
        )
    elif (py_ver.major, py_ver.minor) >= (3, 10):
        checks.append(
            DoctorCheck(
                id="os_python",
                name="OS and Python compatibility",
                status=CheckStatus.WARNING,
                summary=f"{os_str}, Python {py_str} (Python 3.12+ recommended).",
                remediation="Recreate .venv using Python 3.12.",
                details={"os": platform.system(), "python": py_str},
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="os_python",
                name="OS and Python compatibility",
                status=CheckStatus.FAILED,
                summary=f"Unsupported Python {py_str} on {os_str}.",
                remediation="Install Python 3.12 and recreate .venv.",
                details={"os": platform.system(), "python": py_str},
            )
        )

    # 2. Active virtual environment
    in_venv = sys.prefix != sys.base_prefix
    checks.append(
        DoctorCheck(
            id="virtual_env",
            name="Python virtual environment",
            status=CheckStatus.OK if in_venv else CheckStatus.WARNING,
            required=False,
            summary="Running inside isolated virtual environment."
            if in_venv
            else "Running outside a virtual environment.",
            remediation=""
            if in_venv
            else "Invoke .venv\\Scripts\\python.exe -m app doctor.",
            details={"in_venv": in_venv},
        )
    )

    # 3. Required Python dependencies
    found_req: dict[str, str] = {}
    missing_req: list[str] = []
    for pkg in REQUIRED_PACKAGES:
        ver = _package_version(pkg)
        if ver:
            found_req[pkg] = ver
        else:
            missing_req.append(pkg)
    opt_versions = {pkg: _package_version(pkg) for pkg in OPTIONAL_DEV_PACKAGES}
    if missing_req:
        checks.append(
            DoctorCheck(
                id="python_deps",
                name="Required Python dependencies",
                status=CheckStatus.FAILED,
                summary=f"Missing required package(s): {', '.join(missing_req)}.",
                remediation="Run: .venv\\Scripts\\python.exe -m pip install -r requirements.txt",
                details={"installed": found_req, "missing": missing_req},
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="python_deps",
                name="Required Python dependencies",
                status=CheckStatus.OK,
                summary=", ".join(f"{k} {v}" for k, v in found_req.items()) + ".",
                details={"installed": found_req, "dev_tools": {k: v for k, v in opt_versions.items() if v}},
            )
        )

    # 4. Configuration validity
    checks.append(
        DoctorCheck(
            id="config",
            name="Configuration validity",
            status=CheckStatus.OK,
            summary=(
                f"Valid TOML config (loopback {config.server.host}:{config.server.port}, "
                f"max_concurrent_jobs={config.limits.max_concurrent_jobs})."
            ),
            details={
                "host": config.server.host,
                "port": config.server.port,
                "max_concurrent_jobs": config.limits.max_concurrent_jobs,
            },
        )
    )

    # 5. FFmpeg executable availability
    timeout = config.ffmpeg.probe_timeout_sec
    ff_info = probe_binary_version(config.ffmpeg.ffmpeg_path, timeout_sec=timeout)
    if not ff_info.configured:
        checks.append(
            DoctorCheck(
                id="ffmpeg",
                name="FFmpeg executable",
                status=CheckStatus.NOT_CONFIGURED,
                required=True,
                summary="ffmpeg_path is not configured.",
                remediation="Set [ffmpeg].ffmpeg_path in config.toml to your portable ffmpeg.exe.",
            )
        )
        ff_ok = False
    elif not ff_info.exists or ff_info.error:
        checks.append(
            DoctorCheck(
                id="ffmpeg",
                name="FFmpeg executable",
                status=CheckStatus.FAILED,
                required=True,
                summary=ff_info.error or "Configured FFmpeg executable not found.",
                remediation="Verify the portable FFmpeg release under D:\\Tools\\AutoClipper\\ffmpeg\\ and update config.toml.",
                details={"path": ff_info.path} if expose_paths else {},
            )
        )
        ff_ok = False
    else:
        checks.append(
            DoctorCheck(
                id="ffmpeg",
                name="FFmpeg executable",
                status=CheckStatus.OK,
                required=True,
                summary=ff_info.version_line or "FFmpeg executable verified.",
                details={"path": ff_info.path} if expose_paths else {},
            )
        )
        ff_ok = True

    # 6. FFprobe availability
    fp_info = probe_binary_version(config.ffmpeg.ffprobe_path, timeout_sec=timeout)
    if not fp_info.configured:
        checks.append(
            DoctorCheck(
                id="ffprobe",
                name="FFprobe executable",
                status=CheckStatus.NOT_CONFIGURED,
                required=True,
                summary="ffprobe_path is not configured.",
                remediation="Set [ffmpeg].ffprobe_path in config.toml to your portable ffprobe.exe.",
            )
        )
    elif not fp_info.exists or fp_info.error:
        checks.append(
            DoctorCheck(
                id="ffprobe",
                name="FFprobe executable",
                status=CheckStatus.FAILED,
                required=True,
                summary=fp_info.error or "Configured FFprobe executable not found.",
                remediation="Verify ffprobe.exe sits next to ffmpeg.exe and update config.toml.",
                details={"path": fp_info.path} if expose_paths else {},
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="ffprobe",
                name="FFprobe executable",
                status=CheckStatus.OK,
                required=True,
                summary=fp_info.version_line or "FFprobe executable verified.",
                details={"path": fp_info.path} if expose_paths else {},
            )
        )

    # 7, 8, 9. Subtitle filters, NVENC probe, CPU libx264 probe
    if not ff_ok:
        checks.append(
            DoctorCheck(
                id="subtitle_filters",
                name="Subtitle filters (libass)",
                status=CheckStatus.FAILED,
                required=True,
                summary="Cannot inspect subtitle filters because FFmpeg is unavailable.",
                remediation="Fix the FFmpeg executable check first.",
            )
        )
        checks.append(
            DoctorCheck(
                id="nvenc_encoder",
                name="NVENC hardware encoder",
                status=CheckStatus.NOT_CONFIGURED,
                required=False,
                summary="Skipped because FFmpeg is unavailable.",
                remediation="Fix the FFmpeg executable check first.",
            )
        )
        checks.append(
            DoctorCheck(
                id="cpu_encoder",
                name="CPU fallback encoder (libx264)",
                status=CheckStatus.FAILED,
                required=True,
                summary="Cannot verify libx264 because FFmpeg is unavailable.",
                remediation="Fix the FFmpeg executable check first.",
            )
        )
    else:
        sub_info = probe_subtitle_filters(ff_info.path, timeout_sec=timeout)
        sub_ok = sub_info.ass_filter and sub_info.subtitles_filter
        checks.append(
            DoctorCheck(
                id="subtitle_filters",
                name="Subtitle filters (libass)",
                status=CheckStatus.OK if sub_ok else CheckStatus.FAILED,
                required=True,
                summary=f"libass filters detected ({sub_info.detail})."
                if sub_ok
                else f"Required subtitle filters missing ({sub_info.detail}).",
                remediation=""
                if sub_ok
                else "Use an FFmpeg build compiled with --enable-libass (e.g., Gyan release essentials).",
                details={"ass": sub_info.ass_filter, "subtitles": sub_info.subtitles_filter},
            )
        )

        compiled = probe_compiled_encoders(ff_info.path, timeout_sec=timeout)
        temp_probe_root = ""  # Keep tiny probe files in OS temp dir (outside Git repo).

        if not config.ffmpeg.enable_nvenc_probe:
            checks.append(
                DoctorCheck(
                    id="nvenc_encoder",
                    name="NVENC hardware encoder",
                    status=CheckStatus.NOT_CONFIGURED,
                    required=False,
                    summary="NVENC probe disabled in config.toml.",
                    details={"compiled_in": "h264_nvenc" in compiled},
                )
            )
        elif run_encode_probes:
            nv_res = probe_synthetic_encode(
                ff_info.path,
                "h264_nvenc",
                compiled_encoders=compiled,
                timeout_sec=timeout,
                temp_root=temp_probe_root,
            )
            if nv_res.probe_ok:
                checks.append(
                    DoctorCheck(
                        id="nvenc_encoder",
                        name="NVENC hardware encoder",
                        status=CheckStatus.OK,
                        required=False,
                        summary=f"h264_nvenc usable. {nv_res.detail}",
                        details={"compiled_in": True, "probe_ok": True},
                    )
                )
            else:
                checks.append(
                    DoctorCheck(
                        id="nvenc_encoder",
                        name="NVENC hardware encoder",
                        status=CheckStatus.WARNING,
                        required=False,
                        summary=f"h264_nvenc unavailable; CPU fallback will be used. {nv_res.detail}",
                        remediation="Update NVIDIA drivers or verify GPU supports NVENC. CPU libx264 remains usable.",
                        details={"compiled_in": nv_res.compiled_in, "probe_ok": False},
                    )
                )
        else:
            compiled_nv = "h264_nvenc" in compiled
            checks.append(
                DoctorCheck(
                    id="nvenc_encoder",
                    name="NVENC hardware encoder",
                    status=CheckStatus.OK if compiled_nv else CheckStatus.WARNING,
                    required=False,
                    summary="h264_nvenc compiled in (synthetic encode probe skipped)."
                    if compiled_nv
                    else "h264_nvenc not compiled into this FFmpeg build.",
                    details={"compiled_in": compiled_nv, "probe_attempted": False},
                )
            )

        if run_encode_probes:
            cpu_res = probe_synthetic_encode(
                ff_info.path,
                "libx264",
                compiled_encoders=compiled,
                extra_args=["-preset", "ultrafast"],
                timeout_sec=timeout,
                temp_root=temp_probe_root,
            )
            checks.append(
                DoctorCheck(
                    id="cpu_encoder",
                    name="CPU fallback encoder (libx264)",
                    status=CheckStatus.OK if cpu_res.probe_ok else CheckStatus.FAILED,
                    required=True,
                    summary=f"libx264 usable. {cpu_res.detail}"
                    if cpu_res.probe_ok
                    else f"libx264 probe failed: {cpu_res.detail}",
                    remediation="" if cpu_res.probe_ok else "Install an FFmpeg build with --enable-libx264.",
                    details={"compiled_in": cpu_res.compiled_in, "probe_ok": cpu_res.probe_ok},
                )
            )
        else:
            compiled_x264 = "libx264" in compiled
            checks.append(
                DoctorCheck(
                    id="cpu_encoder",
                    name="CPU fallback encoder (libx264)",
                    status=CheckStatus.OK if compiled_x264 else CheckStatus.FAILED,
                    required=True,
                    summary="libx264 compiled in (synthetic encode probe skipped)."
                    if compiled_x264
                    else "libx264 is not compiled into this FFmpeg build.",
                    details={"compiled_in": compiled_x264, "probe_attempted": False},
                )
            )

    # 10. Storage directories & write/read permissions
    dirs = config.resolved_storage_dirs(base_dir)
    dir_failures: list[str] = []
    for key in ("data_dir", "database_dir", "media_originals_dir", "analysis_cache_dir", "temp_dir", "logs_dir", "exports_dir"):
        ok, msg = check_directory_rw(dirs[key])
        if not ok:
            dir_failures.append(f"{key}: {msg}")
    if not dir_failures:
        checks.append(
            DoctorCheck(
                id="storage_permissions",
                name="Storage directory permissions",
                status=CheckStatus.OK,
                summary="All managed data directories are writable and readable.",
                details={"data_dir": str(dirs["data_dir"])} if expose_paths else {},
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="storage_permissions",
                name="Storage directory permissions",
                status=CheckStatus.FAILED,
                summary="; ".join(dir_failures),
                remediation="Ensure your Windows user has write permissions to configured data directories.",
            )
        )

    # 11. Disk free-space status
    data_dir = dirs["data_dir"]
    disk = probe_disk(data_dir)
    if disk is None:
        checks.append(
            DoctorCheck(
                id="disk_space",
                name="Disk free space",
                status=CheckStatus.WARNING,
                required=False,
                summary="Could not determine free disk space.",
            )
        )
    elif disk.free_gb < config.limits.disk_fail_gb:
        checks.append(
            DoctorCheck(
                id="disk_space",
                name="Disk free space",
                status=CheckStatus.FAILED,
                required=True,
                summary=(
                    f"{disk.free_gb:.2f} GiB free on {disk.target} "
                    f"(below fail threshold {config.limits.disk_fail_gb:.1f} GiB)."
                ),
                remediation="Free disk space on the data_dir volume before processing or importing video.",
                details={"free_gb": disk.free_gb, "total_gb": disk.total_gb, "volume": disk.target},
            )
        )
    elif disk.free_gb < config.limits.disk_warn_gb:
        checks.append(
            DoctorCheck(
                id="disk_space",
                name="Disk free space",
                status=CheckStatus.WARNING,
                required=False,
                summary=(
                    f"{disk.free_gb:.2f} GiB free on {disk.target} "
                    f"(below warn threshold {config.limits.disk_warn_gb:.1f} GiB)."
                ),
                remediation="Run retention cleanup dry-run (`python -m app retention`) or free space.",
                details={"free_gb": disk.free_gb, "total_gb": disk.total_gb, "volume": disk.target},
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="disk_space",
                name="Disk free space",
                status=CheckStatus.OK,
                summary=f"{disk.free_gb:.2f} GiB free of {disk.total_gb:.2f} GiB on {disk.target}.",
                details={"free_gb": disk.free_gb, "total_gb": disk.total_gb, "volume": disk.target},
            )
        )

    # 12. SQLite WAL database health, migrations, integrity, stale jobs & analysis cache
    db = Database.from_config(config, base_dir)
    try:
        db_status = db.status()
        if not db_status.exists:
            checks.append(
                DoctorCheck(
                    id="database",
                    name="SQLite WAL database",
                    status=CheckStatus.NOT_CONFIGURED,
                    required=False,
                    summary="Database not initialized yet (will initialize on first server start or db/media command).",
                    details={"expected_version": SCHEMA_VERSION},
                )
            )
            checks.append(
                DoctorCheck(
                    id="analysis_cache",
                    name="Analysis LRU cache",
                    status=CheckStatus.NOT_CONFIGURED,
                    required=False,
                    summary=f"Initialized on demand (max {config.cache.max_bytes // (1024 * 1024)} MiB).",
                    details={"max_bytes": config.cache.max_bytes},
                )
            )
            checks.append(
                DoctorCheck(
                    id="stale_jobs",
                    name="Stale or interrupted jobs",
                    status=CheckStatus.OK,
                    required=False,
                    summary="No database initialized yet (0 stale jobs).",
                    details={"stale_count": 0},
                )
            )
        else:
            integ = db.integrity_check()
            wal_ok = db_status.journal_mode == "wal"
            ver_ok = db_status.schema_version == db_status.expected_version
            if not integ.ok:
                checks.append(
                    DoctorCheck(
                        id="database",
                        name="SQLite WAL database",
                        status=CheckStatus.FAILED,
                        required=True,
                        summary=(
                            f"mode={db_status.journal_mode}, schema=v{db_status.schema_version}/v{db_status.expected_version}, "
                            f"integrity_ok={integ.ok}, fk_violations={integ.foreign_key_violations}."
                        ),
                        remediation="Run `python -m app db check` and restore from backup if corrupted.",
                        details={
                            "journal_mode": db_status.journal_mode,
                            "schema_version": db_status.schema_version,
                            "expected_version": db_status.expected_version,
                            "integrity_ok": integ.ok,
                            "fk_violations": integ.foreign_key_violations,
                        },
                    )
                )
            elif not ver_ok:
                checks.append(
                    DoctorCheck(
                        id="database",
                        name="SQLite WAL database",
                        status=CheckStatus.FAILED,
                        required=True,
                        summary=(
                            f"Pending migration: schema=v{db_status.schema_version}/v{db_status.expected_version} "
                            f"(mode={db_status.journal_mode}, integrity_ok=True)."
                        ),
                        remediation="Start the backend or run a migrating CLI command (e.g., `python -m app transcribe` / `db migrations` check) to apply pending migrations.",
                        details={
                            "journal_mode": db_status.journal_mode,
                            "schema_version": db_status.schema_version,
                            "expected_version": db_status.expected_version,
                            "integrity_ok": True,
                            "fk_violations": integ.foreign_key_violations,
                        },
                    )
                )
            elif not wal_ok:
                checks.append(
                    DoctorCheck(
                        id="database",
                        name="SQLite WAL database",
                        status=CheckStatus.WARNING,
                        required=False,
                        summary=f"Journal mode is '{db_status.journal_mode}' (WAL expected), schema v{db_status.schema_version}, integrity OK.",
                        remediation="Run `python -m app db status` or restart to re-enable WAL mode.",
                        details={
                            "journal_mode": db_status.journal_mode,
                            "schema_version": db_status.schema_version,
                            "integrity_ok": True,
                        },
                    )
                )
            else:
                checks.append(
                    DoctorCheck(
                        id="database",
                        name="SQLite WAL database",
                        status=CheckStatus.OK,
                        required=True,
                        summary=(
                            f"WAL mode, schema v{db_status.schema_version}, integrity OK, "
                            f"{db_status.table_counts.get('media_assets', 0)} media asset(s), "
                            f"{db_status.table_counts.get('jobs', 0)} job(s)."
                        ),
                        details={
                            "journal_mode": db_status.journal_mode,
                            "schema_version": db_status.schema_version,
                            "integrity_ok": True,
                            "size_bytes": db_status.size_bytes,
                            "table_counts": db_status.table_counts,
                        },
                    )
                )

            cache = AnalysisCache.from_config(config, db, base_dir)
            cstats = cache.stats()
            cache_status = CheckStatus.OK if cstats.total_bytes <= cstats.max_bytes else CheckStatus.WARNING
            checks.append(
                DoctorCheck(
                    id="analysis_cache",
                    name="Analysis LRU cache",
                    status=cache_status,
                    required=False,
                    summary=(
                        f"{cstats.entries} entries, "
                        f"{cstats.total_bytes / (1024 * 1024):.2f} / {cstats.max_bytes / (1024 * 1024):.0f} MiB "
                        f"({cstats.utilization_pct:.1f}%)."
                    ),
                    details={
                        "enabled": cstats.enabled,
                        "entries": cstats.entries,
                        "total_bytes": cstats.total_bytes,
                        "max_bytes": cstats.max_bytes,
                    },
                )
            )

            stale = db_status.stale_interrupted_jobs
            checks.append(
                DoctorCheck(
                    id="stale_jobs",
                    name="Stale or interrupted jobs",
                    status=CheckStatus.WARNING if stale > 0 else CheckStatus.OK,
                    required=False,
                    summary=f"{stale} interrupted/active job(s) awaiting inspection."
                    if stale > 0
                    else "0 stale or interrupted jobs.",
                    remediation="Inspect with `python -m app jobs list --status interrupted`." if stale > 0 else "",
                    details={"stale_count": stale},
                )
            )
    except DatabaseError as exc:
        checks.append(
            DoctorCheck(
                id="database",
                name="SQLite WAL database",
                status=CheckStatus.FAILED,
                required=True,
                summary=f"Database error: {exc}",
                remediation="Inspect data/database/ permissions or run `python -m app db check`.",
            )
        )

    # 13. Resource manager status (concurrency slots only; zero fake VRAM guarantees)
    rm = resources or ResourceManager.from_config(config)
    snaps = rm.snapshots()
    checks.append(
        DoctorCheck(
            id="resource_manager",
            name="Resource manager (ComputeLease)",
            status=CheckStatus.OK,
            required=False,
            summary=(
                f"probe={snaps['probe'].active}/{snaps['probe'].capacity}, "
                f"transcode={snaps['transcode'].active}/{snaps['transcode'].capacity}, "
                f"heavy_compute={snaps['heavy_compute'].active}/{snaps['heavy_compute'].capacity}."
            ),
            details={
                k: {"capacity": v.capacity, "active": v.active, "peak": v.peak}
                for k, v in snaps.items()
            },
        )
    )

    # 14. Port availability
    if server_self_listening:
        checks.append(
            DoctorCheck(
                id="port_availability",
                name="Server loopback port",
                status=CheckStatus.OK,
                summary=f"{config.server.host}:{config.server.port} is actively serving this instance.",
                details={"host": config.server.host, "port": config.server.port},
            )
        )
    else:
        port_ok, port_msg = check_port_available(config.server.host, config.server.port)
        checks.append(
            DoctorCheck(
                id="port_availability",
                name="Server loopback port",
                status=CheckStatus.OK if port_ok else CheckStatus.WARNING,
                required=False,
                summary=port_msg,
                remediation=""
                if port_ok
                else "Stop the existing CutVera instance or change [server].port in config.toml.",
                details={"host": config.server.host, "port": config.server.port, "available": port_ok},
            )
        )

    # 15. Optional local Ollama availability (never fails application!)
    if not config.optional_ai.ollama_enabled:
        checks.append(
            DoctorCheck(
                id="ollama_optional",
                name="Local Ollama",
                status=CheckStatus.NOT_CONFIGURED,
                required=False,
                summary="Disabled in config.toml (not required for local baseline).",
            )
        )
    else:
        ol = probe_ollama(
            config.optional_ai.ollama_base_url,
            timeout_sec=config.optional_ai.ollama_timeout_sec,
        )
        if ol.reachable:
            checks.append(
                DoctorCheck(
                    id="ollama_optional",
                    name="Local Ollama",
                    status=CheckStatus.OK,
                    required=False,
                    summary=f"Reachable with {ol.model_count} local model(s) installed (no model loaded).",
                    details={"reachable": True, "model_count": ol.model_count, "models": list(ol.models)},
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    id="ollama_optional",
                    name="Local Ollama",
                    status=CheckStatus.NOT_CONFIGURED,
                    required=False,
                    summary=f"Optional Ollama service not reachable ({ol.error}). App works without it.",
                    remediation="Start Ollama only when testing optional local AI features in Phase 4.",
                    details={"reachable": False},
                )
            )

    # 16. Speech / VAD runtime status (read-only; loads ZERO AI models)
    asr_found = {pkg: _package_version(pkg) for pkg in OPTIONAL_ASR_PACKAGES}
    asr_present = {k: v for k, v in asr_found.items() if v}
    asr_missing = [k for k, v in asr_found.items() if not v]
    if asr_missing:
        checks.append(
            DoctorCheck(
                id="speech_packages",
                name="Speech & VAD Python packages",
                status=CheckStatus.NOT_CONFIGURED,
                required=False,
                summary=f"Missing optional speech package(s): {', '.join(asr_missing)}.",
                remediation="Install Phase 3 packages via requirements.txt.",
                details={"installed": asr_present, "missing": asr_missing},
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="speech_packages",
                name="Speech & VAD Python packages",
                status=CheckStatus.OK,
                required=False,
                summary=", ".join(f"{k} {v}" for k, v in asr_present.items()) + ".",
                details={"installed": asr_present},
            )
        )

    vad_path = config.resolved_vad_model_path(base_dir)
    if not vad_path.is_file():
        checks.append(
            DoctorCheck(
                id="silero_vad_model",
                name=f"Silero VAD {SILERO_VAD_V5_TAG} ONNX",
                status=CheckStatus.NOT_CONFIGURED,
                required=False,
                summary="Silero VAD v5 ONNX file not present in data/models/vad/.",
            )
        )
    elif verify_sha256(vad_path, SILERO_VAD_V5_SHA256):
        checks.append(
            DoctorCheck(
                id="silero_vad_model",
                name=f"Silero VAD {SILERO_VAD_V5_TAG} ONNX",
                status=CheckStatus.OK,
                required=False,
                summary=f"Verified SHA-256 ({vad_path.stat().st_size} bytes, CPU ONNX).",
                details={"size_bytes": vad_path.stat().st_size, "tag": SILERO_VAD_V5_TAG},
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="silero_vad_model",
                name=f"Silero VAD {SILERO_VAD_V5_TAG} ONNX",
                status=CheckStatus.WARNING,
                required=False,
                summary="Silero VAD v5 ONNX checksum mismatch.",
                remediation="Re-download verified Silero VAD v5.1.2 ONNX artifact.",
            )
        )

    whisper_statuses = list_models_status(config.resolved_whisper_models_dir(base_dir))
    installed_whisper = [m.name for m in whisper_statuses if m.installed]
    checks.append(
        DoctorCheck(
            id="whisper_models",
            name="Whisper local models",
            status=CheckStatus.OK if installed_whisper else CheckStatus.NOT_CONFIGURED,
            required=False,
            summary=(
                f"Installed: {', '.join(installed_whisper)} (none loaded)."
                if installed_whisper
                else "No Whisper models downloaded yet. Use: python -m app models download large-v3-turbo"
            ),
            details={"installed": installed_whisper},
        )
    )

    if "ctranslate2" in asr_present:
        cuda_rt = probe_cuda_runtime()
        checks.append(
            DoctorCheck(
                id="whisper_cuda_runtime",
                name="Whisper CUDA 12 / cuDNN 9 runtime",
                status=CheckStatus.OK if cuda_rt.available else CheckStatus.WARNING,
                required=False,
                summary=cuda_rt.detail
                if cuda_rt.available
                else f"CUDA unavailable ({cuda_rt.detail}); CPU INT8 fallback active.",
                details={
                    "available": cuda_rt.available,
                    "cuda_device_count": cuda_rt.cuda_device_count,
                    "cublas_found": cuda_rt.cublas_found,
                    "cudnn_found": cuda_rt.cudnn_found,
                },
            )
        )

    # 16b. YuNet ONNX face detector model check (read-only; loads zero models)
    face_path = config.resolved_face_model_path(base_dir)
    if not face_path.is_file():
        checks.append(
            DoctorCheck(
                id="yunet_face_model",
                name="YuNet ONNX face detector",
                status=CheckStatus.NOT_CONFIGURED,
                required=False,
                summary=f"{YUNET_MODEL_NAME} not present in data/models/face/.",
            )
        )
    elif verify_sha256(face_path, YUNET_SHA256):
        checks.append(
            DoctorCheck(
                id="yunet_face_model",
                name="YuNet ONNX face detector",
                status=CheckStatus.OK,
                required=False,
                summary=f"Verified SHA-256 ({face_path.stat().st_size} bytes, CPU ONNX).",
                details={"size_bytes": face_path.stat().st_size},
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="yunet_face_model",
                name="YuNet ONNX face detector",
                status=CheckStatus.WARNING,
                required=False,
                summary="YuNet ONNX checksum mismatch.",
                remediation="Re-download verified opencv/opencv_zoo YuNet 2023mar ONNX.",
            )
        )

    # 17. GPU / VRAM + host RAM telemetry
    gpu = probe_nvidia_gpu()
    mem = probe_memory()
    mem_details: dict[str, float] = {}
    mem_suffix = ""
    if mem is not None:
        mem_details = {"ram_total_gb": mem.total_gb, "ram_available_gb": mem.available_gb}
        mem_suffix = f" | RAM: {mem.available_gb:.2f} / {mem.total_gb:.2f} GiB free."
    if gpu.available:
        details = {
            "gpu_name": gpu.name,
            "driver": gpu.driver_version,
            "vram_total_mib": gpu.memory_total_mib,
            "vram_free_mib": gpu.memory_free_mib,
            "vram_used_mib": gpu.memory_used_mib,
            "temperature_c": gpu.temperature_c,
            **mem_details,
        }
        status = CheckStatus.WARNING if (mem and mem.available_gb < 2.0) else CheckStatus.OK
        remediation = (
            "Close unused desktop apps to free RAM before running heavier video/AI phases."
            if status == CheckStatus.WARNING
            else ""
        )
        checks.append(
            DoctorCheck(
                id="gpu_vram",
                name="GPU / VRAM and RAM status",
                status=status,
                required=False,
                summary=f"{gpu.name} (driver {gpu.driver_version}), VRAM {gpu.memory_free_mib}/{gpu.memory_total_mib} MiB free{mem_suffix}",
                remediation=remediation,
                details=details,
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="gpu_vram",
                name="GPU / VRAM and RAM status",
                status=CheckStatus.NOT_CONFIGURED,
                required=False,
                summary=f"NVIDIA GPU telemetry unavailable ({gpu.error}){mem_suffix}",
                remediation="Install/update NVIDIA drivers if you expect CUDA/NVENC acceleration.",
                details=mem_details,
            )
        )

    return _summarize_report(checks)


def format_doctor_report(report: DoctorReport) -> str:
    """Render a clean human-readable diagnostics report for Windows terminals."""
    lines = [
        f"CutVera Doctor v{report.app_version} — Overall: {report.overall_status.value}",
        "=" * 68,
    ]
    for check in report.checks:
        tag = f"[{check.status.value:<14}]"
        opt = " (optional)" if not check.required else ""
        lines.append(f"{tag} {check.name}{opt}")
        lines.append(f"                 {check.summary}")
        if check.remediation and check.status in {CheckStatus.FAILED, CheckStatus.WARNING}:
            lines.append(f"                 Fix: {check.remediation}")
    lines.append("-" * 68)
    lines.append(
        f"Summary: {report.ok_count} OK, {report.warning_count} WARNING, "
        f"{report.failed_count} FAILED, {report.not_configured_count} NOT CONFIGURED "
        f"(exit={report.exit_code})"
    )
    return "\n".join(lines)
