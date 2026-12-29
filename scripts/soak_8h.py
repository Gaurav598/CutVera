"""Turnkey continuous capture soak runner for CutVera (default: 8h = 28,800s).

Usage:
  # Operator 8-hour real OBS folder soak (run alongside OBS auto-split 300s MKV):
  .venv\\Scripts\\python.exe scripts/soak_8h.py --mode obs-dir --obs-dir "D:\\OBSRecordings" --duration-sec 28800 --segment-sec 300

  # Short synthetic multi-segment smoke test (clearly labeled SYNTHETIC):
  .venv\\Scripts\\python.exe scripts/soak_8h.py --mode synthetic --duration-sec 18 --segment-sec 5 --out-dir "D:\\Tools\\AutoClipper\\tmp\\soak_smoke"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT))

from app.acquisition.consolidation import consolidate_session_to_media
from app.acquisition.repository import AcquisitionRepository
from app.config import DEFAULT_CONFIG_PATH, load_config
from app.services.ffprobe import ProbeError, probe_media_file
from app.services.media_ingest import MediaIngestService
from app.services.resources import DiskSpaceGuard, ResourceManager
from app.services.runtime import probe_disk
from app.storage.cache import AnalysisCache
from app.storage.database import Database

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stream_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(1_048_576)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _sample_telemetry(target_dir: Path) -> dict[str, Any]:
    disk = probe_disk(target_dir)
    gpu_csv = ""
    try:
        gpu_csv = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total,utilization.gpu", "--format=csv,noheader,nounits"],
            text=True, timeout=5, creationflags=_CREATE_NO_WINDOW,
        ).strip()
    except Exception:
        pass
    mem_free_mb = None
    mem_total_mb = None
    cpu_pct = None
    proc_count = None
    try:
        ps = subprocess.check_output(
            [
                "powershell", "-NoProfile", "-Command",
                "$os=Get-CimInstance Win32_OperatingSystem; "
                "$cpu=(Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average; "
                "$pc=(Get-Process).Count; "
                "@{free=[math]::Round($os.FreePhysicalMemory/1024,1);total=[math]::Round($os.TotalVisibleMemorySize/1024,1);cpu=$cpu;procs=$pc}|ConvertTo-Json -Compress",
            ],
            text=True, timeout=10, creationflags=_CREATE_NO_WINDOW,
        ).strip()
        j = json.loads(ps)
        mem_free_mb = j.get("free")
        mem_total_mb = j.get("total")
        cpu_pct = j.get("cpu")
        proc_count = j.get("procs")
    except Exception:
        pass
    return {
        "timestamp": _utc_now(),
        "free_ram_mb": mem_free_mb,
        "total_ram_mb": mem_total_mb,
        "cpu_pct": cpu_pct,
        "process_count": proc_count,
        "gpu_vram_util_raw": gpu_csv,
        "disk_free_gb": disk.free_gb if disk else None,
        "disk_total_gb": disk.total_gb if disk else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="CutVera continuous capture soak runner.")
    ap.add_argument("--mode", choices=["synthetic", "obs-dir"], required=True)
    ap.add_argument("--obs-dir", default="")
    ap.add_argument("--duration-sec", type=int, default=28800)
    ap.add_argument("--segment-sec", type=int, default=300)
    ap.add_argument("--sample-interval-sec", type=float, default=15.0)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--consolidate", action="store_true")
    args = ap.parse_args()

    out_root = Path(args.out_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    data_dir = out_root / "data"
    cap_dir = data_dir / "captures"
    sid = str(uuid.uuid4())
    sess_dir = cap_dir / sid
    sess_dir.mkdir(parents=True, exist_ok=True)
    telemetry_path = out_root / "telemetry.jsonl"
    backup_path = out_root / "mid_soak_backup.sqlite3"
    summary_path = out_root / "soak_summary.json"

    base_cfg = load_config(DEFAULT_CONFIG_PATH)
    ff = base_cfg.ffmpeg.ffmpeg_path
    fp = base_cfg.ffmpeg.ffprobe_path

    db = Database(data_dir / "database" / "soak.sqlite3")
    db.initialize()
    repo = AcquisitionRepository(db)
    src = repo.create_source(
        source_type="obs_capture" if args.mode == "obs-dir" else "lan_srt",
        source_identifier=f"soak_{args.mode}",
        original_ref=args.obs_dir or "synthetic://lavfi_testsrc2",
        authorization_basis="original_local_recording",
    )
    repo.create_session(
        session_id=sid,
        source_id=src["id"],
        source_type="obs_capture" if args.mode == "obs-dir" else "lan_srt",
        source_ref=args.obs_dir or "synthetic://lavfi_testsrc2",
        capture_topology="same_pc_obs" if args.mode == "obs-dir" else "local_file",
        session_rel_dir=f"captures/{sid}",
        segment_duration_sec=args.segment_sec,
        status="CAPTURING",
    )
    repo.update_session(sid, started_at=_utc_now())

    started_wall = _utc_now()
    t0 = time.monotonic()
    stderr_tail: deque[str] = deque(maxlen=60)
    proc: subprocess.Popen[bytes] | None = None
    finalized: set[str] = set()
    obs_stability: dict[str, tuple[int, float]] = {}
    backup_done = False
    backup_ok = False
    samples = 0

    watch_dir = Path(args.obs_dir).resolve() if (args.mode == "obs-dir" and args.obs_dir) else sess_dir
    if args.mode == "obs-dir" and not args.obs_dir:
        raise SystemExit("--obs-dir is required when --mode obs-dir is used.")

    def _finalize_files(include_latest: bool) -> None:
        exts = {".mkv", ".mp4", ".mov", ".flv", ".ts"}
        files = (
            sorted([p for p in watch_dir.iterdir() if p.is_file() and p.suffix.lower() in exts and not p.name.endswith(".part")], key=lambda p: p.name)
            if args.mode == "obs-dir"
            else sorted(sess_dir.glob("segment_*.mkv"))
        )
        targets = files if include_latest else files[:-1]
        for f in targets:
            if f.name in finalized:
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            sz = st.st_size
            if sz <= 0:
                continue
            if args.mode == "obs-dir":
                prev = obs_stability.get(f.name)
                if not include_latest and (prev is None or prev[0] != sz or prev[1] != st.st_mtime):
                    obs_stability[f.name] = (sz, st.st_mtime)
                    continue
                seq = len(finalized) + 1
                dst_copy = sess_dir / f"segment_{seq:06d}{f.suffix.lower()}"
                if not dst_copy.exists():
                    import shutil
                    shutil.copy2(f, dst_copy)
                target_file = dst_copy
            else:
                seq = int(f.stem.split("_")[1])
                target_file = f
            sha = _stream_sha256(target_file)
            dur = 0.0
            v_codec = ""
            a_codec = ""
            a_count = 0
            ps = "valid"
            warn = ""
            try:
                pm = probe_media_file(fp, target_file, timeout_sec=15)
                dur = float(pm.duration_sec or 0.0)
                v_codec = pm.video_codec
                a_count = pm.audio_stream_count
                a_codec = pm.audio_streams[0].codec if pm.audio_streams else ""
            except ProbeError as exc:
                ps = "corrupt"
                warn = exc.message
            repo.upsert_segment(
                session_id=sid, sequence_number=seq, filename=target_file.name,
                rel_path=target_file.relative_to(data_dir).as_posix(),
                status="finalized" if ps == "valid" else "corrupt",
                capture_utc_end=_utc_now(),
                duration_sec=dur, size_bytes=sz, sha256=sha,
                probe_status=ps, video_codec=v_codec, audio_codec=a_codec, audio_stream_count=a_count,
                warning_message=warn, finalized_at=_utc_now() if ps == "valid" else None,
            )
            finalized.add(f.name)

    if args.mode == "synthetic":
        pattern = str(sess_dir / "segment_%06d.mkv")
        cmd = [
            ff, "-y", "-hide_banner", "-loglevel", "warning",
            "-re",
            "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=30:duration={args.duration_sec}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={args.duration_sec}",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "48000", "-ac", "2",
            "-f", "segment", "-segment_time", str(args.segment_sec),
            "-segment_start_number", "1", "-reset_timestamps", "1",
            pattern,
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, shell=False, creationflags=_CREATE_NO_WINDOW)
        import threading
        def _drain() -> None:
            assert proc and proc.stderr
            for line in iter(proc.stderr.readline, b""):
                s = line.decode("utf-8", errors="replace").strip()
                if s:
                    stderr_tail.append(s)
        threading.Thread(target=_drain, daemon=True).start()

    try:
        while True:
            elapsed = time.monotonic() - t0
            _finalize_files(include_latest=False)
            snap = _sample_telemetry(out_root)
            snap["elapsed_sec"] = round(elapsed, 2)
            snap["finalized_segments"] = len(finalized)
            with open(telemetry_path, "a", encoding="utf-8") as tf:
                tf.write(json.dumps(snap) + "\n")
            samples += 1

            # Mid-soak live SQLite WAL backup + isolated integrity verify!
            if not backup_done and elapsed >= max(3.0, args.duration_sec * 0.45):
                backup_done = True
                db.backup_to(backup_path)
                restored = Database(backup_path)
                backup_ok = restored.integrity_check().ok

            if proc is not None and proc.poll() is not None:
                break
            if elapsed >= args.duration_sec + (3.0 if args.mode == "obs-dir" else 15.0):
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=5)
                break
            time.sleep(min(args.sample_interval_sec, max(0.5, args.duration_sec / 4.0)))
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    _finalize_files(include_latest=True)
    repo.update_session(sid, status="COMPLETED" if finalized else "PARTIAL", ended_at=_utc_now())
    manifest = repo.export_manifest(sid) or {}

    consolidate_res = None
    if args.consolidate and len(finalized) >= 1:
        cfg_tmp = base_cfg.model_copy(
            update={
                "paths": base_cfg.paths.model_copy(
                    update={
                        "data_dir": str(data_dir),
                        "database_dir": str(data_dir / "database"),
                        "database_filename": "soak.sqlite3",
                        "media_originals_dir": str(data_dir / "media" / "originals"),
                        "analysis_cache_dir": str(data_dir / "cache" / "analysis"),
                        "captures_dir": str(cap_dir),
                        "temp_dir": str(data_dir / "temp"),
                        "logs_dir": str(data_dir / "logs"),
                        "exports_dir": str(data_dir / "exports"),
                    }
                )
            }
        )
        res_mgr = ResourceManager.from_config(cfg_tmp)
        cache = AnalysisCache.from_config(cfg_tmp, db, out_root)
        ingest = MediaIngestService.from_config(cfg_tmp, db, base_dir=out_root, resources=res_mgr, cache=cache)
        consolidate_res = consolidate_session_to_media(
            session_id=sid, acq_repo=repo, ingest_service=ingest, ffmpeg_path=ff,
            disk_guard=DiskSpaceGuard(data_dir, warn_gb=0.5, fail_gb=0.1), data_dir=data_dir, captures_dir=cap_dir,
        )

    summary = {
        "classification": "SYNTHETIC_MEDIA_INPUT" if args.mode == "synthetic" else "REAL_OBS_HARDWARE_CAPTURE",
        "intended_duration_sec": args.duration_sec,
        "segment_target_sec": args.segment_sec,
        "wall_elapsed_sec": round(time.monotonic() - t0, 2),
        "started_at": started_wall,
        "ended_at": _utc_now(),
        "telemetry_samples": samples,
        "mid_soak_backup_ok": backup_ok,
        "db_integrity_ok": db.integrity_check().ok,
        "totals": manifest.get("totals"),
        "consolidate_result": consolidate_res,
        "stderr_tail": list(stderr_tail)[-10:],
    }
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0 if (summary["db_integrity_ok"] and summary["mid_soak_backup_ok"] and len(finalized) > 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
