"""Local-only media ingestion service (streaming hash/copy, dedup, FFprobe, SQLite)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import __version__
from app.config import AppConfig
from app.jobs.lifecycle import JobRecord, JobRepository, JobStatus
from app.services.ffprobe import MediaProbeMetadata, ProbeError, probe_media_file
from app.services.resources import DiskSpaceError, DiskSpaceGuard, OperationCancelledError, ResourceManager
from app.storage.cache import AnalysisCache
from app.storage.database import Database
from app.storage.paths import UnsafePathError, ensure_safe_contained_path, validate_local_source_path

SUPPORTED_EXTENSIONS = frozenset({".mp4", ".mkv", ".mov", ".webm", ".m4v", ".avi"})
HASH_CHUNK_BYTES = 1_048_576  # 1 MiB streaming buffer (safe on 16 GB RAM host).


class MediaImportError(RuntimeError):
    """Typed failure raised when a local media file fails validation or import."""

    def __init__(self, code: str, message: str, *, job_id: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.job_id = job_id


@dataclass(frozen=True)
class MediaAssetRecord:
    id: str
    original_filename: str
    managed_rel_path: str
    file_size_bytes: int
    sha256: str
    container_format: str
    duration_sec: float | None
    width: int | None
    height: int | None
    frame_rate_num: int | None
    frame_rate_den: int | None
    frame_rate_raw: str
    avg_frame_rate_raw: str
    is_vfr_suspected: bool
    video_codec: str
    pixel_format: str
    video_stream_count: int
    audio_stream_count: int
    audio_streams: list[dict[str, Any]]
    probe_status: str
    created_at: str


@dataclass(frozen=True)
class MediaImportResult:
    asset: MediaAssetRecord
    job: JobRecord
    duplicate: bool


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_asset(row: sqlite3.Row) -> MediaAssetRecord:
    try:
        audio = json.loads(row["audio_streams_json"] or "[]")
    except (ValueError, TypeError):
        audio = []
    return MediaAssetRecord(
        id=str(row["id"]),
        original_filename=str(row["original_filename"]),
        managed_rel_path=str(row["managed_rel_path"]),
        file_size_bytes=int(row["file_size_bytes"]),
        sha256=str(row["sha256"]),
        container_format=str(row["container_format"]),
        duration_sec=float(row["duration_sec"]) if row["duration_sec"] is not None else None,
        width=int(row["width"]) if row["width"] is not None else None,
        height=int(row["height"]) if row["height"] is not None else None,
        frame_rate_num=int(row["frame_rate_num"]) if row["frame_rate_num"] is not None else None,
        frame_rate_den=int(row["frame_rate_den"]) if row["frame_rate_den"] is not None else None,
        frame_rate_raw=str(row["frame_rate_raw"]),
        avg_frame_rate_raw=str(row["avg_frame_rate_raw"]),
        is_vfr_suspected=bool(row["is_vfr_suspected"]),
        video_codec=str(row["video_codec"]),
        pixel_format=str(row["pixel_format"]),
        video_stream_count=int(row["video_stream_count"]),
        audio_stream_count=int(row["audio_stream_count"]),
        audio_streams=audio if isinstance(audio, list) else [],
        probe_status=str(row["probe_status"]),
        created_at=str(row["created_at"]),
    )


def stream_sha256(path: Path, *, cancel_event: threading.Event | None = None) -> tuple[str, int]:
    """Compute SHA-256 and exact byte count using bounded 1 MiB streaming chunks."""
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelledError("Cancelled during source hashing.")
            chunk = fh.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


class MediaRepository:
    """Read/write repository for `media_assets` (metadata and relative managed paths only)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def get_by_id(self, media_id: str) -> MediaAssetRecord | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM media_assets WHERE id = ?;", (media_id,)).fetchone()
        return _row_to_asset(row) if row is not None else None

    def get_by_sha256(self, sha256: str) -> MediaAssetRecord | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM media_assets WHERE sha256 = ?;", (sha256.lower(),)
            ).fetchone()
        return _row_to_asset(row) if row is not None else None

    def list_assets(self, *, limit: int = 50, offset: int = 0) -> list[MediaAssetRecord]:
        clamped_limit = min(200, max(1, int(limit)))
        clamped_offset = max(0, int(offset))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM media_assets ORDER BY created_at DESC LIMIT ? OFFSET ?;",
                (clamped_limit, clamped_offset),
            ).fetchall()
        return [_row_to_asset(row) for row in rows]

    def insert_asset(
        self,
        *,
        asset_id: str,
        original_filename: str,
        managed_rel_path: str,
        file_size_bytes: int,
        sha256: str,
        probe: MediaProbeMetadata,
    ) -> MediaAssetRecord:
        now = _utc_now()
        audio_json = json.dumps(
            [
                {
                    "index": s.index,
                    "codec": s.codec,
                    "sample_rate": s.sample_rate,
                    "channels": s.channels,
                    "duration_sec": s.duration_sec,
                }
                for s in probe.audio_streams
            ],
            separators=(",", ":"),
            ensure_ascii=True,
        )
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO media_assets (
                    id, original_filename, managed_rel_path, file_size_bytes, sha256,
                    container_format, duration_sec, width, height,
                    frame_rate_num, frame_rate_den, frame_rate_raw, avg_frame_rate_raw,
                    is_vfr_suspected, video_codec, pixel_format,
                    video_stream_count, audio_stream_count, audio_streams_json,
                    probe_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'probed', ?);
                """,
                (
                    asset_id,
                    original_filename,
                    managed_rel_path,
                    int(file_size_bytes),
                    sha256.lower(),
                    probe.container_format,
                    probe.duration_sec,
                    probe.width,
                    probe.height,
                    probe.frame_rate.num if probe.frame_rate else None,
                    probe.frame_rate.den if probe.frame_rate else None,
                    probe.frame_rate.raw if probe.frame_rate else "",
                    probe.avg_frame_rate.raw if probe.avg_frame_rate else "",
                    1 if probe.is_vfr_suspected else 0,
                    probe.video_codec,
                    probe.pixel_format,
                    probe.video_stream_count,
                    probe.audio_stream_count,
                    audio_json,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM media_assets WHERE id = ?;", (asset_id,)).fetchone()
        return _row_to_asset(row)


class MediaIngestService:
    """Reusable local file importer ready for CLI now and native file picker later."""

    def __init__(
        self,
        *,
        db: Database,
        media_repo: MediaRepository,
        job_repo: JobRepository,
        data_dir: Path,
        originals_dir: Path,
        ffprobe_path: str,
        disk_guard: DiskSpaceGuard,
        resources: ResourceManager | None = None,
        cache: AnalysisCache | None = None,
        probe_timeout_sec: int = 15,
        max_output_bytes: int = 1_048_576,
        pipeline_version: str = __version__,
    ) -> None:
        self.db = db
        self.media_repo = media_repo
        self.job_repo = job_repo
        self.data_dir = data_dir.resolve()
        self.originals_dir = originals_dir.resolve()
        self.ffprobe_path = ffprobe_path
        self.disk_guard = disk_guard
        self.resources = resources
        self.cache = cache
        self.probe_timeout_sec = probe_timeout_sec
        self.max_output_bytes = max_output_bytes
        self.pipeline_version = pipeline_version

    @classmethod
    def from_config(
        cls,
        config: AppConfig,
        db: Database,
        *,
        base_dir: Path | None = None,
        resources: ResourceManager | None = None,
        cache: AnalysisCache | None = None,
    ) -> "MediaIngestService":
        return cls(
            db=db,
            media_repo=MediaRepository(db),
            job_repo=JobRepository(db, default_max_retries=config.limits.default_max_retries),
            data_dir=config.resolved_data_dir(base_dir),
            originals_dir=config.resolved_media_originals_dir(base_dir),
            ffprobe_path=config.ffmpeg.ffprobe_path,
            disk_guard=DiskSpaceGuard.from_config(config, base_dir),
            resources=resources,
            cache=cache,
            probe_timeout_sec=config.ffmpeg.probe_timeout_sec,
            max_output_bytes=config.ffmpeg.max_output_bytes,
            pipeline_version=config.app.version,
        )

    def import_local_file(
        self,
        raw_source_path: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> MediaImportResult:
        """Validate, hash, deduplicate, atomically copy, FFprobe, and persist a local video."""
        # Create durable job first (without storing raw full path if sensitive; store basename only).
        display_name = Path(raw_source_path).name if raw_source_path else "unknown"
        job, _ = self.job_repo.create_job(
            "media_import",
            metadata={"original_filename": display_name},
        )
        part_path: Path | None = None
        final_path: Path | None = None
        promoted_final = False

        try:
            job = self.job_repo.transition(
                job.id, JobStatus.VALIDATING, event_type="validation_started", progress=5.0
            )
            source = validate_local_source_path(raw_source_path)
            ext = source.suffix.lower()
            if ext not in SUPPORTED_EXTENSIONS:
                raise MediaImportError(
                    "unsupported_extension",
                    f"Unsupported video extension '{ext or '(none)'}'. Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}.",
                )
            source_size = source.stat().st_size
            if source_size <= 0:
                raise MediaImportError("empty_file", "Source file is empty (0 bytes).")

            # Disk guard check before any hashing/copy work.
            self.disk_guard.ensure_writable(required_bytes=source_size)

            src_sha256, verified_read_size = stream_sha256(source, cancel_event=cancel_event)
            if verified_read_size <= 0 or verified_read_size != source_size:
                raise MediaImportError("source_changed", "Source file size changed while reading.")

            # Duplicate check via verified SHA-256 content hash.
            existing = self.media_repo.get_by_sha256(src_sha256)
            if existing is not None:
                try:
                    existing_path = ensure_safe_contained_path(
                        self.data_dir / existing.managed_rel_path,
                        self.originals_dir,
                        label="existing managed media",
                    )
                    if existing_path.is_file() and existing_path.stat().st_size == verified_read_size:
                        job = self.job_repo.transition(
                            job.id,
                            JobStatus.COMPLETED,
                            event_type="duplicate_detected",
                            progress=100.0,
                            media_asset_id=existing.id,
                            metadata={"sha256": src_sha256, "duplicate_of": existing.id},
                        )
                        return MediaImportResult(asset=existing, job=job, duplicate=True)
                except UnsafePathError:
                    pass

            # Prepare managed UUID destination strictly inside media_originals_dir.
            asset_id = str(uuid.uuid4())
            self.originals_dir.mkdir(parents=True, exist_ok=True)
            final_path = ensure_safe_contained_path(
                self.originals_dir / f"{asset_id}{ext}",
                self.originals_dir,
                label="managed media destination",
            )
            part_path = ensure_safe_contained_path(
                self.originals_dir / f"{asset_id}{ext}.part",
                self.originals_dir,
                label="managed temp destination",
            )

            job = self.job_repo.transition(
                job.id,
                JobStatus.COPYING,
                event_type="copy_started",
                progress=15.0,
                metadata={"size_bytes": source_size},
            )
            copied_digest, copied_size = _stream_copy_with_hash(
                source,
                part_path,
                expected_size=source_size,
                cancel_event=cancel_event,
                on_progress=lambda pct: self.job_repo.update_progress(job.id, 15.0 + pct * 0.55),
            )
            if copied_size != source_size or copied_digest != src_sha256:
                raise MediaImportError(
                    "copy_verification_failed",
                    "Copied file size or SHA-256 hash did not match source.",
                )

            os.replace(part_path, final_path)
            part_path = None
            promoted_final = True

            job = self.job_repo.transition(
                job.id, JobStatus.PROBING, event_type="probe_started", progress=75.0
            )
            probe = probe_media_file(
                self.ffprobe_path,
                final_path,
                timeout_sec=self.probe_timeout_sec,
                max_output_bytes=self.max_output_bytes,
                require_video=True,
                resources=self.resources,
                cancel_event=cancel_event,
            )

            managed_rel = final_path.relative_to(self.data_dir).as_posix()
            asset = self.media_repo.insert_asset(
                asset_id=asset_id,
                original_filename=source.name,
                managed_rel_path=managed_rel,
                file_size_bytes=copied_size,
                sha256=copied_digest,
                probe=probe,
            )

            if self.cache is not None:
                self.cache.put(
                    file_sha256=copied_digest,
                    operation="ffprobe_metadata",
                    payload=probe.to_cache_dict(),
                    params={"require_video": True},
                    pipeline_version=self.pipeline_version,
                )

            job = self.job_repo.transition(
                job.id,
                JobStatus.COMPLETED,
                event_type="import_completed",
                progress=100.0,
                media_asset_id=asset.id,
                metadata={"sha256": asset.sha256, "duration_sec": asset.duration_sec},
            )
            return MediaImportResult(asset=asset, job=job, duplicate=False)

        except OperationCancelledError as exc:
            _safe_unlink(part_path)
            if promoted_final:
                _safe_unlink(final_path)
            self.job_repo.transition(
                job.id,
                JobStatus.CANCELLED,
                event_type="import_cancelled",
                error_code="cancelled",
                error_message=str(exc),
            )
            raise MediaImportError("cancelled", str(exc), job_id=job.id) from exc
        except DiskSpaceError as exc:
            _safe_unlink(part_path)
            if promoted_final:
                _safe_unlink(final_path)
            self.job_repo.transition(
                job.id,
                JobStatus.FAILED,
                event_type="import_failed",
                error_code="insufficient_disk_space",
                error_message=str(exc),
            )
            raise MediaImportError("insufficient_disk_space", str(exc), job_id=job.id) from exc
        except (UnsafePathError, ProbeError, MediaImportError) as exc:
            _safe_unlink(part_path)
            if promoted_final:
                _safe_unlink(final_path)
            code = getattr(exc, "code", "unsafe_source_path")
            msg = getattr(exc, "message", str(exc))
            self.job_repo.transition(
                job.id,
                JobStatus.FAILED,
                event_type="import_failed",
                error_code=code,
                error_message=msg,
            )
            raise MediaImportError(code, msg, job_id=job.id) from exc
        except Exception as exc:
            _safe_unlink(part_path)
            if promoted_final:
                _safe_unlink(final_path)
            msg = f"Unexpected import failure: {type(exc).__name__}"
            self.job_repo.transition(
                job.id,
                JobStatus.FAILED,
                event_type="import_failed",
                error_code="import_internal_error",
                error_message=msg,
            )
            raise MediaImportError("import_internal_error", msg, job_id=job.id) from exc


def _stream_copy_with_hash(
    src: Path,
    dst_part: Path,
    *,
    expected_size: int,
    cancel_event: threading.Event | None = None,
    on_progress=None,
) -> tuple[str, int]:
    digest = hashlib.sha256()
    copied = 0
    last_reported = -5.0
    try:
        with src.open("rb") as reader, dst_part.open("wb") as writer:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise OperationCancelledError("Cancelled during media copy.")
                chunk = reader.read(HASH_CHUNK_BYTES)
                if not chunk:
                    break
                writer.write(chunk)
                digest.update(chunk)
                copied += len(chunk)
                if on_progress is not None and expected_size > 0:
                    pct = min(100.0, (copied / expected_size) * 100.0)
                    if pct - last_reported >= 5.0 or copied == expected_size:
                        last_reported = pct
                        on_progress(pct)
            writer.flush()
            os.fsync(writer.fileno())
    except Exception:
        _safe_unlink(dst_part)
        raise
    return digest.hexdigest(), copied


def _safe_unlink(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.is_file() and not path.is_symlink():
            path.unlink(missing_ok=True)
    except OSError:
        pass
