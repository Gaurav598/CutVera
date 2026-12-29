"""Secure chunked, resumable, streaming browser upload sessions integrated with MediaIngestService."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.config import AppConfig
from app.services.media_ingest import SUPPORTED_EXTENSIONS, MediaImportError, MediaImportResult, MediaIngestService
from app.services.resources import DiskSpaceError, DiskSpaceGuard
from app.storage.database import Database
from app.storage.paths import ensure_safe_contained_path

_SAFE_BASENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class UploadError(RuntimeError):
    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _sanitize_filename(raw: str) -> tuple[str, str]:
    base = Path(str(raw or "").replace("\\", "/")).name.strip()
    if not base or "\x00" in base or base in {".", ".."}:
        raise UploadError("invalid_filename", "Uploaded filename is invalid.")
    ext = Path(base).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise UploadError(
            "unsupported_extension",
            f"Unsupported extension '{ext or '(none)'}'. Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}.",
        )
    safe_stem = _SAFE_BASENAME_RE.sub("_", Path(base).stem).strip(" .")[:120] or "upload"
    return f"{safe_stem}{ext}", ext


class UploadService:
    """Manages bounded streaming chunk uploads without exposing server filesystem paths."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: Database,
        ingest_service: MediaIngestService,
        base_dir: Path | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.ingest = ingest_service
        self.data_dir = config.resolved_data_dir(base_dir)
        self.uploads_dir = config.resolved_uploads_dir(base_dir)
        self.disk_guard = DiskSpaceGuard.from_config(config, base_dir)
        self.default_chunk_size = config.upload.chunk_size_bytes
        self.max_total_bytes = config.upload.max_total_bytes
        self.ttl_hours = config.upload.session_ttl_hours

    def cleanup_expired_sessions(self) -> int:
        """Mark expired active sessions and remove only CutVera-owned staging directories."""
        now_iso = _utc_now_dt().isoformat()
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT id, staging_rel_path FROM upload_sessions WHERE status IN ('active', 'failed') AND expires_at < ?;",
                (now_iso,),
            ).fetchall()
        cleaned = 0
        for row in rows:
            sid = str(row["id"])
            self._remove_staging_dir(str(row["staging_rel_path"]))
            with self.db.write_transaction() as conn:
                conn.execute(
                    "UPDATE upload_sessions SET status = 'expired', updated_at = ? WHERE id = ? AND status IN ('active', 'failed');",
                    (_utc_now_dt().isoformat(), sid),
                )
            cleaned += 1
        return cleaned

    def create_session(
        self,
        *,
        filename: str,
        total_size_bytes: int,
        chunk_size_bytes: int | None = None,
        expected_sha256: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        safe_name, ext = _sanitize_filename(filename)
        total = int(total_size_bytes)
        if total <= 0:
            raise UploadError("empty_file", "Upload size must be greater than zero.")
        if total > self.max_total_bytes:
            raise UploadError(
                "file_too_large",
                f"Upload exceeds configured maximum ({self.max_total_bytes} bytes).",
                status_code=413,
            )
        chunk_size = int(chunk_size_bytes or self.default_chunk_size)
        if chunk_size < 65_536 or chunk_size > self.default_chunk_size:
            raise UploadError(
                "invalid_chunk_size",
                f"Chunk size must be between 65536 and {self.default_chunk_size} bytes.",
            )
        norm_sha: str | None = None
        if expected_sha256:
            if not _SHA256_RE.fullmatch(expected_sha256.strip()):
                raise UploadError("invalid_sha256", "expected_sha256 must be 64 hex characters.")
            norm_sha = expected_sha256.strip().lower()

        if project_id:
            with self.db.read_connection() as conn:
                if conn.execute("SELECT id FROM projects WHERE id = ?;", (project_id,)).fetchone() is None:
                    raise UploadError("project_not_found", "Referenced project not found.", status_code=404)

        try:
            self.disk_guard.ensure_writable(required_bytes=total)
        except DiskSpaceError as exc:
            raise UploadError("insufficient_disk_space", str(exc), status_code=507) from exc

        sid = str(uuid.uuid4())
        total_chunks = max(1, math.ceil(total / chunk_size))
        staging_dir = ensure_safe_contained_path(
            self.uploads_dir / sid, self.uploads_dir, label="upload staging dir"
        )
        staging_dir.mkdir(parents=True, exist_ok=True)
        rel_dir = staging_dir.relative_to(self.data_dir).as_posix()
        now = _utc_now_dt()
        expires = now + timedelta(hours=self.ttl_hours)

        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO upload_sessions (
                    id, original_filename, extension, total_size_bytes, chunk_size_bytes,
                    total_chunks, received_chunks_json, chunk_hashes_json, expected_sha256,
                    staging_rel_path, project_id, status, expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, '[]', '{}', ?, ?, ?, 'active', ?, ?, ?);
                """,
                (
                    sid, safe_name, ext, total, chunk_size, total_chunks,
                    norm_sha, rel_dir, project_id, expires.isoformat(),
                    now.isoformat(), now.isoformat(),
                ),
            )
        return self.get_session(sid) or {}

    def get_session(self, upload_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM upload_sessions WHERE id = ?;", (upload_id,)).fetchone()
        if row is None:
            return None
        received = json.loads(row["received_chunks_json"] or "[]")
        hashes = json.loads(row["chunk_hashes_json"] or "{}")
        return {
            "id": str(row["id"]),
            "original_filename": str(row["original_filename"]),
            "extension": str(row["extension"]),
            "total_size_bytes": int(row["total_size_bytes"]),
            "chunk_size_bytes": int(row["chunk_size_bytes"]),
            "total_chunks": int(row["total_chunks"]),
            "received_chunks": sorted(int(i) for i in received),
            "received_count": len(received),
            "expected_sha256": row["expected_sha256"],
            "project_id": row["project_id"],
            "status": str(row["status"]),
            "media_asset_id": row["media_asset_id"],
            "error_code": row["error_code"],
            "error_message": row["error_message"],
            "expires_at": str(row["expires_at"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "_chunk_hashes": hashes,
            "_staging_rel_path": str(row["staging_rel_path"]),
        }

    def public_session(self, upload_id: str) -> dict[str, Any] | None:
        sess = self.get_session(upload_id)
        if sess is None:
            return None
        return {k: v for k, v in sess.items() if not k.startswith("_")}

    def write_chunk(
        self,
        *,
        upload_id: str,
        index: int,
        data_bytes: bytes,
        chunk_sha256: str | None = None,
    ) -> dict[str, Any]:
        sess = self.get_session(upload_id)
        if sess is None:
            raise UploadError("not_found", "Upload session not found.", status_code=404)
        if sess["status"] != "active":
            raise UploadError("invalid_state", f"Upload session is '{sess['status']}', not active.", status_code=409)
        if datetime.fromisoformat(sess["expires_at"]) < _utc_now_dt():
            self._remove_staging_dir(sess["_staging_rel_path"])
            self._set_status(upload_id, "expired", "session_expired", "Upload session expired.")
            raise UploadError("session_expired", "Upload session has expired.", status_code=410)

        total_chunks = int(sess["total_chunks"])
        chunk_size = int(sess["chunk_size_bytes"])
        total_size = int(sess["total_size_bytes"])
        if index < 0 or index >= total_chunks:
            raise UploadError("invalid_chunk_index", f"Chunk index must be in [0, {total_chunks - 1}].")

        expected_len = (
            total_size - (index * chunk_size)
            if index == total_chunks - 1
            else chunk_size
        )
        if len(data_bytes) != expected_len:
            raise UploadError(
                "invalid_chunk_length",
                f"Chunk {index} expected {expected_len} bytes, got {len(data_bytes)}.",
            )

        digest = hashlib.sha256(data_bytes).hexdigest()
        if chunk_sha256:
            cleaned = chunk_sha256.strip().lower()
            if not _SHA256_RE.fullmatch(cleaned) or cleaned != digest:
                raise UploadError("chunk_checksum_mismatch", f"Chunk {index} SHA-256 verification failed.")

        staging_dir = ensure_safe_contained_path(
            self.data_dir / sess["_staging_rel_path"], self.uploads_dir, label="upload staging dir"
        )
        staging_dir.mkdir(parents=True, exist_ok=True)
        final_chunk = ensure_safe_contained_path(
            staging_dir / f"chunk_{index:06d}.bin", staging_dir, label="upload chunk"
        )
        part_chunk = ensure_safe_contained_path(
            staging_dir / f"chunk_{index:06d}.bin.part", staging_dir, label="upload chunk part"
        )
        with part_chunk.open("wb") as fh:
            fh.write(data_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(part_chunk, final_chunk)

        received = set(int(i) for i in sess["received_chunks"])
        received.add(index)
        hashes = dict(sess["_chunk_hashes"])
        hashes[str(index)] = digest
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE upload_sessions
                SET received_chunks_json = ?, chunk_hashes_json = ?, updated_at = ?
                WHERE id = ? AND status = 'active';
                """,
                (
                    json.dumps(sorted(received)),
                    json.dumps(hashes, separators=(",", ":")),
                    _utc_now_dt().isoformat(),
                    upload_id,
                ),
            )
        return self.public_session(upload_id) or {}

    def complete_session(self, upload_id: str) -> tuple[dict[str, Any], MediaImportResult]:
        sess = self.get_session(upload_id)
        if sess is None:
            raise UploadError("not_found", "Upload session not found.", status_code=404)
        if sess["status"] != "active":
            raise UploadError("invalid_state", f"Upload session is '{sess['status']}', not active.", status_code=409)

        total_chunks = int(sess["total_chunks"])
        received = set(sess["received_chunks"])
        missing = [i for i in range(total_chunks) if i not in received]
        if missing:
            raise UploadError(
                "missing_chunks",
                f"Upload incomplete; missing {len(missing)} chunk(s).",
                status_code=409,
            )

        self._set_status(upload_id, "completing", None, None)
        staging_dir = ensure_safe_contained_path(
            self.data_dir / sess["_staging_rel_path"], self.uploads_dir, label="upload staging dir"
        )
        assembled = ensure_safe_contained_path(
            staging_dir / sess["original_filename"], staging_dir, label="assembled upload"
        )
        assembled_part = ensure_safe_contained_path(
            staging_dir / f"{sess['original_filename']}.part", staging_dir, label="assembled part"
        )
        try:
            self.disk_guard.ensure_writable(required_bytes=int(sess["total_size_bytes"]))
            full_digest = hashlib.sha256()
            written = 0
            hashes = sess["_chunk_hashes"]
            with assembled_part.open("wb") as out_fh:
                for i in range(total_chunks):
                    c_path = ensure_safe_contained_path(
                        staging_dir / f"chunk_{i:06d}.bin", staging_dir, label="chunk"
                    )
                    if not c_path.is_file():
                        raise UploadError("missing_chunk_file", f"Chunk file {i} missing on disk.", status_code=500)
                    c_hash = hashlib.sha256()
                    with c_path.open("rb") as in_fh:
                        while True:
                            buf = in_fh.read(1_048_576)
                            if not buf:
                                break
                            out_fh.write(buf)
                            c_hash.update(buf)
                            full_digest.update(buf)
                            written += len(buf)
                    if str(i) in hashes and c_hash.hexdigest() != hashes[str(i)]:
                        raise UploadError("chunk_corrupted", f"Chunk {i} failed integrity re-check.", status_code=422)
                out_fh.flush()
                os.fsync(out_fh.fileno())

            if written != int(sess["total_size_bytes"]):
                raise UploadError("size_mismatch", "Assembled upload size does not match declared total.", status_code=422)
            actual_sha = full_digest.hexdigest()
            if sess["expected_sha256"] and actual_sha != sess["expected_sha256"]:
                raise UploadError("sha256_mismatch", "Assembled file SHA-256 did not match expected_sha256.", status_code=422)

            os.replace(assembled_part, assembled)
            res = self.ingest.import_local_file(str(assembled))

            with self.db.write_transaction() as conn:
                conn.execute(
                    """
                    UPDATE upload_sessions
                    SET status = 'completed', media_asset_id = ?, error_code = NULL, error_message = NULL, updated_at = ?
                    WHERE id = ?;
                    """,
                    (res.asset.id, _utc_now_dt().isoformat(), upload_id),
                )
                if sess["project_id"]:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO project_media (project_id, media_asset_id, role, attached_at)
                        VALUES (?, ?, 'source', ?);
                        """,
                        (sess["project_id"], res.asset.id, _utc_now_dt().isoformat()),
                    )
            self._remove_staging_dir(sess["_staging_rel_path"])
            return self.public_session(upload_id) or {}, res
        except UploadError as exc:
            self._set_status(upload_id, "failed", exc.code, exc.message)
            self._remove_staging_dir(sess["_staging_rel_path"])
            raise
        except MediaImportError as exc:
            self._set_status(upload_id, "failed", exc.code, exc.message)
            self._remove_staging_dir(sess["_staging_rel_path"])
            raise UploadError(exc.code, exc.message, status_code=422) from exc
        except DiskSpaceError as exc:
            self._set_status(upload_id, "failed", "insufficient_disk_space", str(exc))
            self._remove_staging_dir(sess["_staging_rel_path"])
            raise UploadError("insufficient_disk_space", str(exc), status_code=507) from exc
        except Exception as exc:
            self._set_status(upload_id, "failed", type(exc).__name__, "Upload assembly failed.")
            self._remove_staging_dir(sess["_staging_rel_path"])
            raise UploadError("upload_assembly_failed", "Upload assembly failed.", status_code=500) from exc

    def abort_session(self, upload_id: str) -> dict[str, Any]:
        sess = self.get_session(upload_id)
        if sess is None:
            raise UploadError("not_found", "Upload session not found.", status_code=404)
        if sess["status"] == "completed":
            raise UploadError("already_completed", "Completed uploads cannot be aborted.", status_code=409)
        self._remove_staging_dir(sess["_staging_rel_path"])
        self._set_status(upload_id, "aborted", "aborted_by_user", "Upload session aborted.")
        return self.public_session(upload_id) or {}

    def _set_status(self, upload_id: str, status: str, code: str | None, message: str | None) -> None:
        with self.db.write_transaction() as conn:
            conn.execute(
                "UPDATE upload_sessions SET status = ?, error_code = ?, error_message = ?, updated_at = ? WHERE id = ?;",
                (status, code, message, _utc_now_dt().isoformat(), upload_id),
            )

    def _remove_staging_dir(self, rel_path: str) -> None:
        try:
            target = ensure_safe_contained_path(
                self.data_dir / rel_path, self.uploads_dir, label="upload cleanup"
            )
            if target.exists() and target != self.uploads_dir.resolve():
                shutil.rmtree(target, ignore_errors=True)
        except Exception:
            pass
