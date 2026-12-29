"""CLI entry point for CutVera."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Sequence

from app.config import DEFAULT_APP_ROOT, AppConfig, ConfigError, ensure_runtime_dirs, load_config
from app.detection.evaluation import evaluate_dataset, load_eval_dataset
from app.detection.pipeline import DetectionPipeline
from app.detection.repository import DetectionRepository
from app.detection.rules import RulePackError, list_loaded_rule_packs, load_rule_pack
from app.rendering.layouts import LayoutRequest
from app.rendering.pipeline import RenderPipeline
from app.rendering.profiles import BrandProfileSchema, resolve_brand_logo_path
from app.rendering.repository import RenderRepository
from app.diagnostics.doctor import format_doctor_report, run_doctor
from app.acquisition.service import SourceAcquisitionService
from app.pipeline.orchestrator import PipelineConflictError, PipelineNotFoundError, RecordedVideoPipelineOrchestrator
from app.pipeline.repositories import PipelineRepository
from app.pipeline.stages import PipelineStage
from app.jobs.lifecycle import (
    InvalidJobTransitionError,
    JobNotFoundError,
    JobRepository,
    JobRetryNotAllowedError,
    JobStatus,
    LocalJobRunner,
)
from app.logging_setup import configure_logging
from app.services.media_ingest import MediaImportError, MediaIngestService, MediaRepository
from app.services.resources import DiskSpaceGuard, ResourceManager
from app.services.runtime import check_port_available
from app.storage.cache import AnalysisCache
from app.storage.database import Database, DatabaseError
from app.storage.paths import ensure_safe_contained_path
from app.storage.retention import RetentionManager
from app.transcription.audio import (
    AudioExtractionError,
    AudioSelectionError,
    extract_canonical_audio,
    probe_audio_tracks,
    select_audio_track,
)
from app.transcription.models import (
    ModelError,
    download_model,
    list_models_status,
)
from app.transcription.pipeline import TranscriptionPipeline
from app.transcription.repository import TranscriptionRepository
from app.transcription.vad import SILERO_VAD_V5_TAG, SileroVadV5, VadParams
from app.transcription.whisper_engine import TranscriptionSettings

logger = logging.getLogger("autoclipper.cli")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app",
        description="CutVera local-first backend, media ingestion, transcription, and diagnostics CLI.",
    )
    parser.add_argument("--config", default=None, help="Path to TOML configuration file.")
    sub = parser.add_subparsers(dest="command", required=True)

    # Doctor / Serve / Check
    p_doc = sub.add_parser("doctor", help="Run system, FFmpeg, DB, VAD, Whisper, and runtime checks.")
    p_doc.add_argument("--startup", action="store_true")
    p_doc.add_argument("--json", action="store_true")
    p_doc.add_argument("--no-encode-probe", action="store_true")

    p_serve = sub.add_parser("serve", help="Start the loopback-only FastAPI backend.")
    p_serve.add_argument("--port", type=int, default=None)

    sub.add_parser("check-config", help="Validate config.toml without starting the server.")

    # Database
    p_db = sub.add_parser("db", help="SQLite WAL database status, migrations, check, backup.")
    db_sub = p_db.add_subparsers(dest="db_command", required=True)
    db_sub.add_parser("status")
    db_sub.add_parser("migrations")
    db_sub.add_parser("check")
    p_bk = db_sub.add_parser("backup")
    p_bk.add_argument("destination")

    # Media
    p_media = sub.add_parser("media", help="Local media import, list, inspect, and audio tracks.")
    media_sub = p_media.add_subparsers(dest="media_command", required=True)
    p_imp = media_sub.add_parser("import")
    p_imp.add_argument("path")
    p_mlist = media_sub.add_parser("list")
    p_mlist.add_argument("--limit", type=int, default=50)
    p_minsp = media_sub.add_parser("inspect")
    p_minsp.add_argument("media_id")
    p_at = media_sub.add_parser("audio-tracks")
    p_at.add_argument("media_id")

    # Jobs
    p_jobs = sub.add_parser("jobs", help="Inspect, cancel, or retry durable jobs.")
    jobs_sub = p_jobs.add_subparsers(dest="jobs_command", required=True)
    p_jlist = jobs_sub.add_parser("list")
    p_jlist.add_argument("--status", default=None)
    p_jlist.add_argument("--limit", type=int, default=50)
    p_jhist = jobs_sub.add_parser("history")
    p_jhist.add_argument("job_id")
    p_jcan = jobs_sub.add_parser("cancel")
    p_jcan.add_argument("job_id")
    p_jret = jobs_sub.add_parser("retry")
    p_jret.add_argument("job_id")

    # Cache & Retention
    p_cache = sub.add_parser("cache", help="Bounded LRU analysis cache operations.")
    cache_sub = p_cache.add_subparsers(dest="cache_command", required=True)
    cache_sub.add_parser("stats")
    p_cc = cache_sub.add_parser("cleanup")
    p_cc.add_argument("--apply", action="store_true")

    p_ret = sub.add_parser("retention", help="Run safe temp/cache retention (dry-run default).")
    p_ret.add_argument("--apply", action="store_true")
    p_ret.add_argument("--json", action="store_true")

    # Models
    p_models = sub.add_parser("models", help="Manage pinned local Whisper models.")
    mod_sub = p_models.add_subparsers(dest="models_command", required=True)
    mod_sub.add_parser("list")
    mod_sub.add_parser("status")
    p_dl = mod_sub.add_parser("download")
    p_dl.add_argument("model")

    # Transcribe
    p_tr = sub.add_parser("transcribe", help="Transcribe an imported media asset locally.")
    p_tr.add_argument("media_id")
    p_tr.add_argument("--audio-stream-index", type=int, default=None)
    p_tr.add_argument("--model", default=None)
    p_tr.add_argument("--device", choices=["auto", "cuda", "cpu"], default=None)
    p_tr.add_argument("--language", default=None)
    p_tr.add_argument("--required-script", choices=["auto", "latin_hinglish", "english", "devanagari"], default=None)
    p_tr.add_argument("--no-vad", action="store_true")

    # Transcript inspect/export/validate
    p_tx = sub.add_parser("transcript", help="Show, export, or validate a persisted transcript.")
    tx_sub = p_tx.add_subparsers(dest="transcript_command", required=True)
    p_txs = tx_sub.add_parser("show")
    p_txs.add_argument("transcript_id")
    p_txe = tx_sub.add_parser("export")
    p_txe.add_argument("transcript_id")
    p_txe.add_argument("--out", default=None)
    p_txv = tx_sub.add_parser("validate")
    p_txv.add_argument("transcript_id")

    # VAD inspect
    p_vad = sub.add_parser("vad", help="Run Silero VAD v5 inspection on an imported media asset.")
    vad_sub = p_vad.add_subparsers(dest="vad_command", required=True)
    p_vi = vad_sub.add_parser("inspect")
    p_vi.add_argument("media_id")
    p_vi.add_argument("--audio-stream-index", type=int, default=None)

    # Detection (Phase 4)
    p_det = sub.add_parser("detection", help="Evidence-first moment detection, rule packs & evaluation.")
    det_sub = p_det.add_subparsers(dest="detection_command", required=True)
    p_drun = det_sub.add_parser("run")
    p_drun.add_argument("media_id")
    p_drun.add_argument("--transcript-id", required=True)
    p_drun.add_argument("--rule-pack", default=None)
    p_drun.add_argument("--track-kind", choices=["mic_only", "mixed", "unknown"], default=None)
    p_drun.add_argument("--no-audio", action="store_true")
    p_drun.add_argument("--enable-ai", action="store_true")
    p_dshow = det_sub.add_parser("show")
    p_dshow.add_argument("run_id")
    p_deval = det_sub.add_parser("evaluate")
    p_deval.add_argument("dataset_id")
    p_deval.add_argument("--min-iou", type=float, default=0.2)
    p_deval.add_argument("--score-cutoff", type=float, default=50.0)
    p_drules = det_sub.add_parser("rules")
    dr_sub = p_drules.add_subparsers(dest="rules_command", required=True)
    dr_sub.add_parser("list")
    p_rval = dr_sub.add_parser("validate")
    p_rval.add_argument("pack_id", nargs="?", default=None)

    # Candidates (Phase 4)
    p_cand = sub.add_parser("candidates", help="List, inspect, or export detected candidates.")
    cand_sub = p_cand.add_subparsers(dest="candidates_command", required=True)
    p_cl = cand_sub.add_parser("list")
    p_cl.add_argument("run_id")
    p_ci = cand_sub.add_parser("inspect")
    p_ci.add_argument("candidate_id")
    p_ce = cand_sub.add_parser("export")
    p_ce.add_argument("run_id")
    p_ce.add_argument("--out", default=None)

    # Brands (Phase 5)
    p_br = sub.add_parser("brands", help="Manage versioned client brand profiles.")
    br_sub = p_br.add_subparsers(dest="brands_command", required=True)
    br_sub.add_parser("list")
    p_brc = br_sub.add_parser("create")
    p_brc.add_argument("json_file")
    p_brv = br_sub.add_parser("validate")
    p_brv.add_argument("json_file")

    # Export profiles (Phase 5)
    p_ep = sub.add_parser("export-profiles", help="List reusable export profiles.")
    ep_sub = p_ep.add_subparsers(dest="export_profiles_command", required=True)
    ep_sub.add_parser("list")

    # Render (Phase 5)
    p_ren = sub.add_parser("render", help="Render clips, previews, QA, and revisions.")
    ren_sub = p_ren.add_subparsers(dest="render_command", required=True)
    p_rc = ren_sub.add_parser("candidate")
    p_rc.add_argument("candidate_id")
    p_rc.add_argument("--brand", default="apex_horizon")
    p_rc.add_argument("--export-profile", default=None)
    p_rc.add_argument("--layout", default=None)
    p_rc.add_argument("--encoder", choices=["auto", "h264_nvenc", "libx264"], default=None)
    p_rp = ren_sub.add_parser("preview")
    p_rp.add_argument("candidate_id")
    p_rp.add_argument("--brand", default="apex_horizon")
    p_rp.add_argument("--export-profile", default=None)
    p_rp.add_argument("--layout", default=None)
    p_rp.add_argument("--encoder", choices=["auto", "h264_nvenc", "libx264"], default=None)
    p_ri = ren_sub.add_parser("inspect")
    p_ri.add_argument("render_id")
    p_rq = ren_sub.add_parser("qa")
    p_rq.add_argument("render_id")
    p_rr = ren_sub.add_parser("revisions")
    p_rr.add_argument("render_id")
    p_rb = ren_sub.add_parser("batch")
    p_rb.add_argument("run_id")
    p_rb.add_argument("--brand", default="apex_horizon")
    p_rb.add_argument("--export-profile", default=None)
    p_rb.add_argument("--layout", default=None)
    p_rb.add_argument("--encoder", choices=["auto", "h264_nvenc", "libx264"], default=None)

    # Pipeline orchestration (Phase 7)
    p_pl = sub.add_parser("pipeline", help="Run, inspect, resume, cancel, retry, or summarize recorded-video pipelines.")
    pl_sub = p_pl.add_subparsers(dest="pipeline_command", required=True)
    p_pl_run = pl_sub.add_parser("run")
    p_pl_run.add_argument("--project", default=None, help="Project UUID (batch if --media omitted).")
    p_pl_run.add_argument("--media", default=None, help="Media asset UUID.")
    p_pl_run.add_argument("--audio-stream-index", type=int, default=None)
    p_pl_run.add_argument("--rule-pack", default=None)
    p_pl_run.add_argument("--model", default=None)
    p_pl_run.add_argument("--no-vad", action="store_true")
    p_pl_run.add_argument("--render-recommended", action="store_true")
    p_pl_insp = pl_sub.add_parser("inspect")
    p_pl_insp.add_argument("run_id")
    p_pl_res = pl_sub.add_parser("resume")
    p_pl_res.add_argument("run_id")
    p_pl_res.add_argument("--audio-stream-index", type=int, default=None)
    p_pl_res.add_argument("--work-item", action="append", default=[], help="Work item UUID to render/continue.")
    p_pl_res.add_argument("--render-selected", action="store_true")
    p_pl_can = pl_sub.add_parser("cancel")
    p_pl_can.add_argument("run_id")
    p_pl_rt = pl_sub.add_parser("retry-stage")
    p_pl_rt.add_argument("run_id")
    p_pl_rt.add_argument("stage", choices=[s.value for s in PipelineStage])
    p_pl_rt.add_argument("--render-selected", action="store_true")
    p_pl_hist = pl_sub.add_parser("history")
    p_pl_hist.add_argument("--project", default=None)
    p_pl_hist.add_argument("--status", default=None)
    p_pl_hist.add_argument("--limit", type=int, default=50)
    p_pl_sum = pl_sub.add_parser("summary")
    p_pl_sum.add_argument("project_id")

    # Source acquisition (Phase 8)
    p_acq = sub.add_parser("acquisition", help="Validate/inspect sources, OBS test, sessions, recovery & diagnostics.")
    acq_sub = p_acq.add_subparsers(dest="acquisition_command", required=True)
    p_av = acq_sub.add_parser("validate")
    p_av.add_argument("source_ref")
    p_ai = acq_sub.add_parser("inspect")
    p_ai.add_argument("source_ref")
    acq_sub.add_parser("sessions")
    p_ar = acq_sub.add_parser("recover")
    p_ar.add_argument("session_id")
    p_ao = acq_sub.add_parser("obs-test")
    p_ao.add_argument("--host", default="127.0.0.1")
    p_ao.add_argument("--port", type=int, default=4455)
    p_ao.add_argument("--allow-remote-lan", action="store_true")
    acq_sub.add_parser("diagnostics")
    return parser


def _load_runtime(config_path: str | None) -> tuple[AppConfig, Path, Database]:
    cfg = load_config(config_path)
    base_dir = Path(config_path).resolve().parent if config_path else DEFAULT_APP_ROOT
    ensure_runtime_dirs(cfg, base_dir)
    configure_logging(cfg, base_dir, console=False)
    db = Database.from_config(cfg, base_dir)
    return cfg, base_dir, db


def _cmd_check_config(config_path: str | None) -> int:
    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2
    print(f"Config OK: loopback={cfg.server.host}:{cfg.server.port}, data_dir={cfg.paths.data_dir}")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    base_dir = Path(args.config).resolve().parent if args.config else DEFAULT_APP_ROOT
    configure_logging(cfg, base_dir, console=False)
    report = run_doctor(
        cfg,
        base_dir=base_dir,
        server_self_listening=bool(args.startup),
        run_encode_probes=not bool(args.no_encode_probe),
        expose_paths=True,
    )
    logger.info("Doctor completed", extra={"overall": report.overall_status.value, "exit_code": report.exit_code})
    print(report.model_dump_json(indent=2) if args.json else format_doctor_report(report))
    return report.exit_code


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from app.api.main import create_app

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    if args.port is not None:
        if not (1024 <= args.port <= 65535):
            print("ERROR: --port must be between 1024 and 65535.", file=sys.stderr)
            return 2
        cfg = cfg.model_copy(update={"server": cfg.server.model_copy(update={"port": args.port})})

    base_dir = Path(args.config).resolve().parent if args.config else DEFAULT_APP_ROOT
    ensure_runtime_dirs(cfg, base_dir)
    configure_logging(cfg, base_dir, console=True)

    port_free, port_msg = check_port_available(cfg.server.host, cfg.server.port)
    if not port_free:
        logger.error("Cannot start server: loopback port busy", extra={"detail": port_msg})
        print(f"ERROR: {port_msg}", file=sys.stderr)
        return 1

    app = create_app(cfg, base_dir=base_dir, setup_logging=False)
    logger.info("Starting Uvicorn loopback server", extra={"host": cfg.server.host, "port": cfg.server.port})
    uvicorn.run(
        app,
        host=cfg.server.host,
        port=cfg.server.port,
        workers=1,
        access_log=False,
        log_level=cfg.logging.level.lower(),
    )
    return 0


def _cmd_db(args: argparse.Namespace) -> int:
    try:
        _cfg, _base, db = _load_runtime(args.config)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    if args.db_command == "status":
        print(json.dumps(asdict(db.status()), indent=2))
        return 0
    if args.db_command == "migrations":
        print(json.dumps(db.migration_history(), indent=2))
        return 0
    if args.db_command == "check":
        res = db.integrity_check()
        print(json.dumps(asdict(res), indent=2))
        return 0 if res.ok else 1
    if args.db_command == "backup":
        try:
            db.initialize()
            out = db.backup_to(Path(args.destination))
            print(f"Backup created successfully: {out}")
            return 0
        except DatabaseError as exc:
            print(f"BACKUP ERROR: {exc}", file=sys.stderr)
            return 1
    return 2


def _cmd_media(args: argparse.Namespace) -> int:
    try:
        cfg, base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    media_repo = MediaRepository(db)
    if args.media_command == "list":
        print(json.dumps([asdict(a) for a in media_repo.list_assets(limit=args.limit)], indent=2))
        return 0
    if args.media_command == "inspect":
        asset = media_repo.get_by_id(args.media_id)
        if asset is None:
            print(f"Media asset not found: {args.media_id}", file=sys.stderr)
            return 1
        print(json.dumps(asdict(asset), indent=2))
        return 0
    if args.media_command == "audio-tracks":
        asset = media_repo.get_by_id(args.media_id)
        if asset is None:
            print(f"Media asset not found: {args.media_id}", file=sys.stderr)
            return 1
        media_path = ensure_safe_contained_path(
            cfg.resolved_data_dir(base) / asset.managed_rel_path,
            cfg.resolved_media_originals_dir(base),
            label="managed media",
        )
        tracks = probe_audio_tracks(
            cfg.ffmpeg.ffprobe_path,
            media_path,
            timeout_sec=cfg.ffmpeg.probe_timeout_sec,
            max_output_bytes=cfg.ffmpeg.max_output_bytes,
        )
        print(json.dumps({"media_id": asset.id, "selection_required": len(tracks) > 1, "tracks": [asdict(t) for t in tracks]}, indent=2))
        return 0
    if args.media_command == "import":
        resources = ResourceManager.from_config(cfg)
        cache = AnalysisCache.from_config(cfg, db, base)
        service = MediaIngestService.from_config(cfg, db, base_dir=base, resources=resources, cache=cache)
        try:
            result = service.import_local_file(args.path)
        except MediaImportError as exc:
            print(f"IMPORT FAILED [{exc.code}]: {exc.message}", file=sys.stderr)
            return 1
        print(json.dumps({"duplicate": result.duplicate, "job_id": result.job.id, "job_status": result.job.status.value, "asset": asdict(result.asset)}, indent=2))
        return 0
    return 2


def _cmd_jobs(args: argparse.Namespace) -> int:
    try:
        cfg, _base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    repo = JobRepository(db, default_max_retries=cfg.limits.default_max_retries)
    if args.jobs_command == "list":
        status_filter = None
        if args.status:
            try:
                status_filter = JobStatus(args.status.strip().lower())
            except ValueError:
                print(f"Invalid job status: {args.status}", file=sys.stderr)
                return 2
        jobs = repo.list_jobs(status=status_filter, limit=args.limit)
        print(json.dumps([{**asdict(j), "status": j.status.value} for j in jobs], indent=2))
        return 0
    if args.jobs_command == "history":
        if repo.get_job(args.job_id) is None:
            print(f"Job not found: {args.job_id}", file=sys.stderr)
            return 1
        print(json.dumps([asdict(e) for e in repo.get_events(args.job_id)], indent=2))
        return 0
    if args.jobs_command == "cancel":
        runner = LocalJobRunner(repo, max_workers=cfg.limits.max_concurrent_jobs)
        try:
            job = runner.request_cancel(args.job_id, reason="cancelled_via_cli")
        except (JobNotFoundError, InvalidJobTransitionError) as exc:
            print(f"CANCEL ERROR: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({**asdict(job), "status": job.status.value}, indent=2))
        return 0
    if args.jobs_command == "retry":
        try:
            job = repo.retry_job(args.job_id, reason="retried_via_cli")
        except (JobNotFoundError, JobRetryNotAllowedError) as exc:
            print(f"RETRY ERROR: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({**asdict(job), "status": job.status.value}, indent=2))
        return 0
    return 2


def _cmd_cache(args: argparse.Namespace) -> int:
    try:
        cfg, base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    cache = AnalysisCache.from_config(cfg, db, base)
    if args.cache_command == "stats":
        print(json.dumps(asdict(cache.stats()), indent=2))
        return 0
    if args.cache_command == "cleanup":
        print(json.dumps(asdict(cache.cleanup(max_age_days=cfg.cache.retention_days, dry_run=not args.apply)), indent=2))
        return 0
    return 2


def _cmd_retention(args: argparse.Namespace) -> int:
    try:
        cfg, base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    cache = AnalysisCache.from_config(cfg, db, base)
    mgr = RetentionManager.from_config(cfg, cache, base)
    report = mgr.run(dry_run=not args.apply)
    if args.json:
        print(json.dumps(asdict(report), indent=2))
    else:
        mode = "DRY RUN" if report.dry_run else "APPLIED"
        print(f"Retention ({mode}) — reclaimable={report.reclaimable_bytes}B, reclaimed={report.reclaimed_bytes}B")
        print(f"Disk free: {report.disk_free_gb} GiB | Items: {len(report.items)} | Skipped: {len(report.skipped_items)}")
        print(report.protected_paths_note)
    return 0


def _cmd_models(args: argparse.Namespace) -> int:
    try:
        cfg, base, _db = _load_runtime(args.config)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2
    models_root = cfg.resolved_whisper_models_dir(base)
    if args.models_command in {"list", "status"}:
        statuses = list_models_status(models_root)
        print(json.dumps([asdict(s) for s in statuses], indent=2))
        return 0
    if args.models_command == "download":
        last_pct = {"val": -5}

        def _prog(fname: str, done: int, total: int) -> None:
            if total > 0:
                pct = int((done / total) * 100)
                if pct >= last_pct["val"] + 10 or done == total:
                    last_pct["val"] = pct
                    print(f"[{fname}] {pct}% ({done / (1024 * 1024):.1f}/{total / (1024 * 1024):.1f} MiB)", flush=True)

        try:
            st = download_model(
                models_root,
                args.model,
                disk_guard=DiskSpaceGuard.from_config(cfg, base),
                on_progress=_prog,
            )
        except (ModelError, Exception) as exc:
            print(f"DOWNLOAD ERROR: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(asdict(st), indent=2))
        return 0
    return 2


def _cmd_transcribe(args: argparse.Namespace) -> int:
    try:
        cfg, base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    cfg_t = cfg.transcription
    settings = TranscriptionSettings(
        model_name=(args.model or cfg_t.default_model).strip().lower(),
        device=args.device or cfg_t.device,
        cuda_compute_type=cfg_t.cuda_compute_type,
        cpu_compute_type=cfg_t.cpu_compute_type,
        language=args.language.strip().lower() if args.language else None,
        beam_size=cfg_t.beam_size,
        patience=cfg_t.patience,
        temperature=cfg_t.temperature,
        word_timestamps=cfg_t.word_timestamps,
        required_output_script=args.required_script or cfg_t.required_output_script,
        chunk_duration_sec=cfg_t.chunk_duration_sec,
        chunk_overlap_sec=cfg_t.chunk_overlap_sec,
        unload_after_job=cfg_t.unload_after_job,
        cpu_threads=cfg_t.cpu_threads,
    )
    pipeline = TranscriptionPipeline(config=cfg, db=db, base_dir=base)
    try:
        res = pipeline.run(
            args.media_id,
            audio_stream_index=args.audio_stream_index,
            settings=settings,
            vad_enabled=not bool(args.no_vad),
            on_progress=lambda stage, pct: print(f"[{pct:5.1f}%] {stage}", file=sys.stderr, flush=True),
        )
    except Exception as exc:
        print(f"TRANSCRIPTION ERROR: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "cache_hit": res.cache_hit,
                "resumed_chunks": res.resumed_chunks,
                "vad_region_count": res.vad_region_count,
                "job_id": res.job.id,
                "transcription": asdict(res.transcription),
            },
            indent=2,
        )
    )
    return 0


def _cmd_transcript(args: argparse.Namespace) -> int:
    try:
        _cfg, _base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    tx_repo = TranscriptionRepository(db)
    rec = tx_repo.get_by_id(args.transcript_id)
    if rec is None:
        print(f"Transcript not found: {args.transcript_id}", file=sys.stderr)
        return 1
    if args.transcript_command == "show":
        print(json.dumps(tx_repo.export_dict(rec.id), indent=2, ensure_ascii=False))
        return 0
    if args.transcript_command == "validate":
        print(
            json.dumps(
                {
                    "id": rec.id,
                    "status": rec.status,
                    "validation_status": rec.validation_status,
                    "issues": rec.validation_issues,
                    "script_flags": rec.script_flags,
                    "approved": rec.approved,
                },
                indent=2,
            )
        )
        return 0 if rec.validation_status == "ok" else 1
    if args.transcript_command == "export":
        payload = json.dumps(tx_repo.export_dict(rec.id), indent=2, ensure_ascii=False)
        if args.out:
            out_path = Path(args.out).resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(payload, encoding="utf-8")
            print(f"Exported transcript to {out_path}")
        else:
            print(payload)
        return 0
    return 2


def _cmd_vad(args: argparse.Namespace) -> int:
    try:
        cfg, base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.vad_command == "inspect":
        media_repo = MediaRepository(db)
        asset = media_repo.get_by_id(args.media_id)
        if asset is None:
            print(f"Media asset not found: {args.media_id}", file=sys.stderr)
            return 1
        media_path = ensure_safe_contained_path(
            cfg.resolved_data_dir(base) / asset.managed_rel_path,
            cfg.resolved_media_originals_dir(base),
            label="managed media",
        )
        try:
            tracks = probe_audio_tracks(cfg.ffmpeg.ffprobe_path, media_path)
            selected = select_audio_track(tracks, requested_stream_index=args.audio_stream_index)
            extracted = extract_canonical_audio(
                ffmpeg_path=cfg.ffmpeg.ffmpeg_path,
                media_path=media_path,
                track=selected,
                temp_dir=cfg.resolved_temp_dir(base),
                duration_sec=asset.duration_sec,
                disk_guard=DiskSpaceGuard.from_config(cfg, base),
            )
        except (AudioExtractionError, AudioSelectionError) as exc:
            print(f"VAD ERROR [{exc.code}]: {exc.message}", file=sys.stderr)
            return 1
        try:
            vad = SileroVadV5(cfg.resolved_vad_model_path(base))
            params = VadParams(
                threshold=cfg.vad.threshold,
                neg_threshold=cfg.vad.neg_threshold,
                min_speech_duration_ms=cfg.vad.min_speech_duration_ms,
                min_silence_duration_ms=cfg.vad.min_silence_duration_ms,
                speech_pad_ms=cfg.vad.speech_pad_ms,
                merge_gap_ms=cfg.vad.merge_gap_ms,
            )
            regions = vad.detect_wav(
                extracted.wav_path,
                params=params,
                timeline_offset_sec=extracted.source_start_time_sec,
            )
            print(
                json.dumps(
                    {
                        "media_id": asset.id,
                        "audio_stream_index": selected.stream_index,
                        "vad_model": SILERO_VAD_V5_TAG,
                        "duration_sec": extracted.duration_sec,
                        "region_count": len(regions),
                        "regions": [asdict(r) for r in regions],
                    },
                    indent=2,
                )
            )
            return 0
        finally:
            extracted.wav_path.unlink(missing_ok=True)
    return 2


def _cmd_detection(args: argparse.Namespace) -> int:
    try:
        cfg, base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    det_repo = DetectionRepository(db)
    if args.detection_command == "rules":
        if args.rules_command == "list":
            packs = list_loaded_rule_packs()
            print(
                json.dumps(
                    [
                        {
                            "pack_id": p.pack.pack_id,
                            "version": p.pack.version,
                            "content_type": p.pack.content_type,
                            "rule_count": len(p.pack.rules),
                            "sha256": p.sha256,
                            "description": p.pack.description,
                            "limitations": p.pack.limitations,
                        }
                        for p in packs
                    ],
                    indent=2,
                )
            )
            return 0
        if args.rules_command == "validate":
            try:
                targets = [load_rule_pack(args.pack_id)] if args.pack_id else list_loaded_rule_packs()
            except RulePackError as exc:
                print(f"RULE PACK INVALID: {exc}", file=sys.stderr)
                return 1
            print(
                json.dumps(
                    [
                        {
                            "pack_id": p.pack.pack_id,
                            "version": p.pack.version,
                            "valid": True,
                            "rule_count": len(p.pack.rules),
                            "sha256": p.sha256,
                        }
                        for p in targets
                    ],
                    indent=2,
                )
            )
            return 0
        return 2

    if args.detection_command == "run":
        pipeline = DetectionPipeline(config=cfg, db=db, base_dir=base)
        try:
            res = pipeline.run(
                args.media_id,
                transcript_id=args.transcript_id,
                rule_pack_id=args.rule_pack,
                extract_audio=not bool(args.no_audio),
                audio_track_kind=args.track_kind,
                enable_ai_advisory=True if args.enable_ai else None,
                on_progress=lambda stage, pct: print(f"[{pct:5.1f}%] {stage}", file=sys.stderr, flush=True),
            )
        except Exception as exc:
            print(f"DETECTION ERROR: {exc}", file=sys.stderr)
            return 1
        print(
            json.dumps(
                {
                    "run": asdict(res.run),
                    "job_id": res.job.id,
                    "audio_cache_hit": res.audio_cache_hit,
                    "evidence_count": res.evidence_count,
                    "candidate_count": res.candidate_count,
                },
                indent=2,
            )
        )
        return 0

    if args.detection_command == "show":
        run = det_repo.get_run(args.run_id)
        if run is None:
            print(f"Detection run not found: {args.run_id}", file=sys.stderr)
            return 1
        print(json.dumps(asdict(run), indent=2))
        return 0

    if args.detection_command == "evaluate":
        try:
            dataset = load_eval_dataset(args.dataset_id)
            summary = evaluate_dataset(
                dataset,
                cfg,
                min_iou=args.min_iou,
                score_cutoff=args.score_cutoff,
            )
        except Exception as exc:
            print(f"EVALUATION ERROR: {exc}", file=sys.stderr)
            return 1
        saved = det_repo.save_evaluation(
            dataset_id=summary.dataset_id,
            dataset_version=summary.dataset_version,
            fixture_provenance=summary.provenance,
            is_synthetic=summary.is_synthetic,
            metrics={
                "precision": summary.precision,
                "recall": summary.recall,
                "f1": summary.f1,
                "false_positive_rate": summary.false_positive_rate,
                "duplicate_candidate_rate": summary.duplicate_candidate_rate,
                "candidates_per_hour": summary.candidates_per_hour,
                "precision_at_1": summary.precision_at_1,
                "precision_at_3": summary.precision_at_3,
                "precision_at_5": summary.precision_at_5,
                "mean_iou": summary.mean_iou,
                "brier_score": summary.brier_score,
            },
            details={
                "candidate_level_summary": summary.candidate_level_summary,
                "case_results": summary.case_results,
            },
        )
        print(json.dumps({"evaluation_id": saved.get("id"), "summary": summary.to_dict()}, indent=2))
        return 0
    return 2


def _cmd_candidates(args: argparse.Namespace) -> int:
    try:
        _cfg, _base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    det_repo = DetectionRepository(db)
    if args.candidates_command == "list":
        if det_repo.get_run(args.run_id) is None:
            print(f"Detection run not found: {args.run_id}", file=sys.stderr)
            return 1
        print(json.dumps(det_repo.list_candidates(args.run_id, limit=200), indent=2, ensure_ascii=False))
        return 0
    if args.candidates_command == "inspect":
        cand = det_repo.get_candidate(args.candidate_id)
        if cand is None:
            print(f"Candidate not found: {args.candidate_id}", file=sys.stderr)
            return 1
        cand["evidence"] = det_repo.get_candidate_evidence(args.candidate_id)
        print(json.dumps(cand, indent=2, ensure_ascii=False))
        return 0
    if args.candidates_command == "export":
        try:
            payload = json.dumps(det_repo.export_run(args.run_id), indent=2, ensure_ascii=False)
        except KeyError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.out:
            out_path = Path(args.out).resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(payload, encoding="utf-8")
            print(f"Exported detection run to {out_path}")
        else:
            print(payload)
        return 0
    return 2


def _cmd_brands(args: argparse.Namespace) -> int:
    try:
        cfg, base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    repo = RenderRepository(db)
    repo.seed_defaults()
    if args.brands_command == "list":
        print(json.dumps(repo.list_brand_profiles(), indent=2))
        return 0
    if args.brands_command in {"validate", "create"}:
        try:
            raw = Path(args.json_file).read_text(encoding="utf-8-sig")
            brand = BrandProfileSchema.model_validate_json(raw)
            resolve_brand_logo_path(brand, cfg.resolved_brands_dir(base))
        except Exception as exc:
            print(f"BRAND INVALID: {exc}", file=sys.stderr)
            return 1
        if args.brands_command == "validate":
            print(json.dumps({"valid": True, "brand_id": brand.brand_id, "version": brand.version, "sha256": brand.sha256()}, indent=2))
            return 0
        try:
            saved = repo.save_brand_profile(brand)
        except Exception as exc:
            print(f"BRAND CREATE ERROR: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(saved, indent=2))
        return 0
    return 2


def _cmd_export_profiles(args: argparse.Namespace) -> int:
    try:
        _cfg, _base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    repo = RenderRepository(db)
    repo.seed_defaults()
    print(json.dumps(repo.list_export_profiles(), indent=2))
    return 0


def _cmd_render(args: argparse.Namespace) -> int:
    try:
        cfg, base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    repo = RenderRepository(db)
    repo.seed_defaults()

    if args.render_command == "inspect":
        rec = repo.get_revision(args.render_id)
        if rec is None:
            print(f"Render revision not found: {args.render_id}", file=sys.stderr)
            return 1
        print(json.dumps(rec, indent=2))
        return 0
    if args.render_command == "qa":
        rec = repo.get_qa_report(args.render_id)
        if rec is None:
            print(f"QA report not found: {args.render_id}", file=sys.stderr)
            return 1
        print(json.dumps(rec, indent=2))
        return 0 if rec["overall_status"] != "FAILED" else 1
    if args.render_command == "revisions":
        rec = repo.get_revision(args.render_id)
        if rec is None:
            print(f"Render revision not found: {args.render_id}", file=sys.stderr)
            return 1
        print(json.dumps(repo.list_revisions(rec["render_spec_id"]), indent=2))
        return 0

    pipeline = RenderPipeline(config=cfg, db=db, base_dir=base)
    l_req = LayoutRequest(mode=args.layout) if getattr(args, "layout", None) else None  # type: ignore[arg-type]
    try:
        if args.render_command in {"candidate", "preview"}:
            res = pipeline.render_candidate(
                args.candidate_id,
                brand_id=args.brand,
                export_profile_id=args.export_profile,
                layout_request=l_req,
                encoder=args.encoder,
                is_preview=(args.render_command == "preview"),
                on_progress=lambda stage, pct: print(f"[{pct:5.1f}%] {stage}", file=sys.stderr, flush=True),
            )
            print(
                json.dumps(
                    {
                        "render_spec_id": res.render_spec_id,
                        "revision_id": res.revision_id,
                        "revision_number": res.revision_number,
                        "encoder_used": res.encoder_used,
                        "fallback_used": res.fallback_used,
                        "output_path": str(res.output_path) if res.output_path else None,
                        "contact_sheet_path": str(res.contact_sheet_path) if res.contact_sheet_path else None,
                        "qa": res.qa_report.to_dict() if res.qa_report else None,
                    },
                    indent=2,
                )
            )
            return 0 if (res.qa_report and res.qa_report.overall_status.value != "FAILED") else 1
        if args.render_command == "batch":
            results = pipeline.render_batch(
                args.run_id,
                brand_id=args.brand,
                export_profile_id=args.export_profile,
                layout_request=l_req,
                encoder=args.encoder,
            )
            print(
                json.dumps(
                    [
                        {
                            "revision_id": r.revision_id,
                            "output_path": str(r.output_path) if r.output_path else None,
                            "qa_status": r.qa_report.overall_status.value if r.qa_report else None,
                        }
                        for r in results
                    ],
                    indent=2,
                )
            )
            return 0
    except Exception as exc:
        print(f"RENDER ERROR: {exc}", file=sys.stderr)
        return 1
    return 2


def _cmd_pipeline(args: argparse.Namespace) -> int:
    try:
        cfg, base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    repo = PipelineRepository(db)
    orch = RecordedVideoPipelineOrchestrator(config=cfg, db=db, base_dir=base)
    cmd = args.pipeline_command
    if cmd == "history":
        print(json.dumps(repo.list_runs(project_id=args.project, status=args.status, limit=args.limit), indent=2))
        return 0
    if cmd == "inspect":
        run = repo.get_run(args.run_id)
        if run is None:
            print(f"Pipeline run not found: {args.run_id}", file=sys.stderr)
            return 1
        print(json.dumps(run, indent=2))
        return 0
    if cmd == "summary":
        print(json.dumps(repo.refresh_project_summary(args.project_id), indent=2))
        return 0
    if cmd == "cancel":
        try:
            print(json.dumps(orch.cancel_run(args.run_id), indent=2))
            return 0
        except PipelineNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if cmd == "run":
        if not args.project and not args.media:
            print("ERROR: Specify --project and/or --media.", file=sys.stderr)
            return 2
        overrides = {}
        if args.rule_pack:
            overrides["rule_pack_id"] = args.rule_pack
        if args.model:
            overrides["whisper_model"] = args.model
        if args.no_vad:
            overrides["enable_vad"] = False
        try:
            if args.project and not args.media:
                created = orch.create_project_batch_run(project_id=args.project, policy_overrides=overrides)
            else:
                created = orch.create_media_run(
                    media_asset_id=args.media,
                    project_id=args.project,
                    audio_stream_index=args.audio_stream_index,
                    policy_overrides=overrides,
                )
            res = orch.execute_run(
                created["id"],
                render_selected=bool(args.render_recommended),
                on_stage=lambda stage, pct: print(f"[{pct:5.1f}%] {stage}", file=sys.stderr, flush=True),
            )
            print(json.dumps(res, indent=2))
            return 0 if res["status"] in {"completed", "waiting_for_input", "paused"} else 1
        except (PipelineConflictError, ValueError) as exc:
            print(f"PIPELINE ERROR: {exc}", file=sys.stderr)
            return 1
    if cmd == "resume":
        try:
            res = orch.execute_run(
                args.run_id,
                audio_stream_index=args.audio_stream_index,
                selected_work_item_ids=args.work_item,
                render_selected=bool(args.render_selected),
                on_stage=lambda stage, pct: print(f"[{pct:5.1f}%] {stage}", file=sys.stderr, flush=True),
            )
            print(json.dumps(res, indent=2))
            return 0 if res["status"] in {"completed", "waiting_for_input", "paused"} else 1
        except PipelineNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if cmd == "retry-stage":
        try:
            res = orch.retry_stage(
                args.run_id,
                PipelineStage(args.stage),
                render_selected=bool(args.render_selected),
            )
            print(json.dumps(res, indent=2))
            return 0 if res["status"] in {"completed", "waiting_for_input", "paused"} else 1
        except PipelineNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    return 2


def _cmd_acquisition(args: argparse.Namespace) -> int:
    try:
        cfg, base, db = _load_runtime(args.config)
        db.initialize()
    except (ConfigError, DatabaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    resources = ResourceManager.from_config(cfg)
    cache = AnalysisCache.from_config(cfg, db, base)
    ingest = MediaIngestService.from_config(cfg, db, base_dir=base, resources=resources, cache=cache)
    svc = SourceAcquisitionService(config=cfg, db=db, ingest_service=ingest, media_repo=MediaRepository(db), base_dir=base, resources=resources)
    cmd = args.acquisition_command
    if cmd == "validate":
        res = svc.validate_source(args.source_ref)
        print(json.dumps(res.model_dump(), indent=2))
        return 0 if res.valid else 1
    if cmd == "inspect":
        print(json.dumps(svc.inspect_source(args.source_ref), indent=2))
        return 0
    if cmd == "sessions":
        print(json.dumps(svc.repo.list_sessions(limit=50), indent=2))
        return 0
    if cmd == "recover":
        try:
            print(json.dumps(svc.recover_session(args.session_id), indent=2))
            return 0
        except KeyError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if cmd == "obs-test":
        res = svc.obs_adapter.test_connection(host=args.host, port=args.port, allow_remote_lan=bool(args.allow_remote_lan))
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if cmd == "diagnostics":
        print(json.dumps(svc.get_diagnostics(), indent=2))
        return 0
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    handlers = {
        "check-config": lambda: _cmd_check_config(args.config),
        "doctor": lambda: _cmd_doctor(args),
        "serve": lambda: _cmd_serve(args),
        "db": lambda: _cmd_db(args),
        "media": lambda: _cmd_media(args),
        "jobs": lambda: _cmd_jobs(args),
        "cache": lambda: _cmd_cache(args),
        "retention": lambda: _cmd_retention(args),
        "models": lambda: _cmd_models(args),
        "transcribe": lambda: _cmd_transcribe(args),
        "transcript": lambda: _cmd_transcript(args),
        "vad": lambda: _cmd_vad(args),
        "detection": lambda: _cmd_detection(args),
        "candidates": lambda: _cmd_candidates(args),
        "brands": lambda: _cmd_brands(args),
        "export-profiles": lambda: _cmd_export_profiles(args),
        "render": lambda: _cmd_render(args),
        "pipeline": lambda: _cmd_pipeline(args),
        "acquisition": lambda: _cmd_acquisition(args),
    }
    handler = handlers.get(args.command)
    if handler is None:
        parser.error(f"Unknown command: {args.command}")
        return 2
    return handler()
