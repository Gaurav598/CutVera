"""Bounded LRU disk cache for small derived analysis metadata (never complete videos)."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app import __version__
from app.config import AppConfig
from app.storage.database import Database
from app.storage.paths import UnsafePathError, ensure_safe_contained_path, is_symlink_or_reparse_point


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def build_cache_key(
    *,
    file_sha256: str,
    operation: str,
    params: dict[str, Any] | None = None,
    pipeline_version: str = __version__,
) -> tuple[str, str]:
    """Build deterministic `(cache_key_sha256, params_fingerprint)` tuple."""
    canonical_params = json.dumps(
        params or {},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    params_fp = hashlib.sha256(canonical_params.encode("utf-8")).hexdigest()[:16]
    material = f"{file_sha256.lower()}|{operation}|{params_fp}|{pipeline_version}"
    cache_key = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return cache_key, params_fp


@dataclass(frozen=True)
class CacheStats:
    enabled: bool
    entries: int
    total_bytes: int
    max_bytes: int
    max_entry_bytes: int
    utilization_pct: float
    hits: int
    misses: int
    corrupt_evictions: int
    lru_evictions: int


@dataclass(frozen=True)
class CacheCleanupReport:
    dry_run: bool
    expired_candidates: list[str]
    orphan_candidates: list[str]
    reclaimable_bytes: int
    removed_count: int
    skipped_count: int
    expired_sizes: dict[str, int] = field(default_factory=dict)
    orphan_sizes: dict[str, int] = field(default_factory=dict)


class AnalysisCache:
    """Thread-safe bounded LRU analysis cache backed by SQLite metadata + atomic JSON files."""

    def __init__(
        self,
        db: Database,
        *,
        data_dir: Path,
        cache_dir: Path,
        enabled: bool = True,
        max_bytes: int = 268_435_456,
        max_entry_bytes: int = 16_777_216,
        pipeline_version: str = __version__,
    ) -> None:
        self.db = db
        self.data_dir = data_dir.resolve()
        self.cache_dir = cache_dir.resolve()
        self.enabled = bool(enabled)
        self.max_bytes = int(max_bytes)
        self.max_entry_bytes = int(max_entry_bytes)
        self.pipeline_version = pipeline_version
        self._lock = threading.RLock()
        self._hits = 0
        self._misses = 0
        self._corrupt_evictions = 0
        self._lru_evictions = 0

    @classmethod
    def from_config(
        cls,
        config: AppConfig,
        db: Database,
        base_dir: Path | None = None,
    ) -> "AnalysisCache":
        return cls(
            db=db,
            data_dir=config.resolved_data_dir(base_dir),
            cache_dir=config.resolved_analysis_cache_dir(base_dir),
            enabled=config.cache.enabled,
            max_bytes=config.cache.max_bytes,
            max_entry_bytes=config.cache.max_entry_bytes,
            pipeline_version=config.app.version,
        )

    def _entry_path(self, cache_key: str) -> Path:
        prefix = cache_key[:2]
        return ensure_safe_contained_path(
            self.cache_dir / prefix / f"{cache_key}.json",
            self.cache_dir,
            label="cache entry",
        )

    def get(
        self,
        *,
        file_sha256: str,
        operation: str,
        params: dict[str, Any] | None = None,
        pipeline_version: str | None = None,
    ) -> dict[str, Any] | None:
        """Return cached JSON payload or None on miss/corruption (never raises on bad cache)."""
        if not self.enabled:
            return None
        version = pipeline_version or self.pipeline_version
        cache_key, _ = build_cache_key(
            file_sha256=file_sha256,
            operation=operation,
            params=params,
            pipeline_version=version,
        )
        with self._lock:
            with self.db.read_connection() as conn:
                row = conn.execute(
                    "SELECT cache_key, rel_path, size_bytes FROM analysis_cache_meta WHERE cache_key = ?;",
                    (cache_key,),
                ).fetchone()
            if row is None:
                self._misses += 1
                return None

            rel_path = str(row["rel_path"])
            try:
                file_path = ensure_safe_contained_path(
                    self.data_dir / rel_path,
                    self.cache_dir,
                    label="cached artifact",
                )
            except UnsafePathError:
                self._drop_entry(cache_key, None, corrupt=True)
                self._misses += 1
                return None

            if not file_path.is_file() or is_symlink_or_reparse_point(file_path):
                self._drop_entry(cache_key, None, corrupt=True)
                self._misses += 1
                return None

            try:
                size = file_path.stat().st_size
                if size > self.max_entry_bytes or size != int(row["size_bytes"]):
                    self._drop_entry(cache_key, file_path, corrupt=True)
                    self._misses += 1
                    return None
                raw = file_path.read_bytes()
                wrapper = json.loads(raw.decode("utf-8"))
                if (
                    not isinstance(wrapper, dict)
                    or wrapper.get("cache_key") != cache_key
                    or "payload" not in wrapper
                    or not isinstance(wrapper["payload"], dict)
                ):
                    self._drop_entry(cache_key, file_path, corrupt=True)
                    self._misses += 1
                    return None
                expected_digest = wrapper.get("payload_sha256")
                canonical_payload = json.dumps(
                    wrapper["payload"], sort_keys=True, separators=(",", ":"), ensure_ascii=True
                )
                actual_digest = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()
                if expected_digest != actual_digest:
                    self._drop_entry(cache_key, file_path, corrupt=True)
                    self._misses += 1
                    return None
            except (OSError, UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError):
                self._drop_entry(cache_key, file_path, corrupt=True)
                self._misses += 1
                return None

            now_iso = _iso(_utc_now())
            with self.db.write_transaction() as conn:
                conn.execute(
                    "UPDATE analysis_cache_meta SET last_accessed_at = ? WHERE cache_key = ?;",
                    (now_iso, cache_key),
                )
            self._hits += 1
            return wrapper["payload"]

    def put(
        self,
        *,
        file_sha256: str,
        operation: str,
        payload: dict[str, Any],
        params: dict[str, Any] | None = None,
        pipeline_version: str | None = None,
    ) -> bool:
        """Atomically store a derived metadata dict and enforce LRU max_bytes."""
        if not self.enabled:
            return False
        version = pipeline_version or self.pipeline_version
        cache_key, params_fp = build_cache_key(
            file_sha256=file_sha256,
            operation=operation,
            params=params,
            pipeline_version=version,
        )
        canonical_payload = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        wrapper = {
            "cache_key": cache_key,
            "operation": operation,
            "pipeline_version": version,
            "payload_sha256": hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest(),
            "payload": payload,
        }
        encoded = json.dumps(wrapper, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        size_bytes = len(encoded)
        if size_bytes > self.max_entry_bytes:
            return False

        with self._lock:
            try:
                target = self._entry_path(cache_key)
                target.parent.mkdir(parents=True, exist_ok=True)
                part = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.part")
                part.write_bytes(encoded)
                os.replace(part, target)
            except (OSError, UnsafePathError):
                return False

            rel_path = target.relative_to(self.data_dir).as_posix()
            now_iso = _iso(_utc_now())
            with self.db.write_transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO analysis_cache_meta (
                        cache_key, operation, file_sha256, params_fingerprint,
                        pipeline_version, rel_path, size_bytes, created_at, last_accessed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        rel_path = excluded.rel_path,
                        size_bytes = excluded.size_bytes,
                        last_accessed_at = excluded.last_accessed_at;
                    """,
                    (
                        cache_key,
                        operation,
                        file_sha256.lower(),
                        params_fp,
                        version,
                        rel_path,
                        size_bytes,
                        now_iso,
                        now_iso,
                    ),
                )
            self._enforce_lru_limit()
            return True

    def invalidate(self, *, file_sha256: str | None = None, operation: str | None = None) -> int:
        """Delete cache entries matching optional file_sha256 and/or operation."""
        with self._lock:
            clauses: list[str] = []
            args: list[str] = []
            if file_sha256:
                clauses.append("file_sha256 = ?")
                args.append(file_sha256.lower())
            if operation:
                clauses.append("operation = ?")
                args.append(operation)
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            with self.db.read_connection() as conn:
                rows = conn.execute(
                    f"SELECT cache_key, rel_path FROM analysis_cache_meta{where};", args
                ).fetchall()
            for row in rows:
                p = self._safe_resolve_rel(str(row["rel_path"]))
                self._drop_entry(str(row["cache_key"]), p, corrupt=False)
            return len(rows)

    def _safe_resolve_rel(self, rel_path: str) -> Path | None:
        try:
            return ensure_safe_contained_path(
                self.data_dir / rel_path, self.cache_dir, label="cache entry"
            )
        except UnsafePathError:
            return None

    def _drop_entry(self, cache_key: str, file_path: Path | None, *, corrupt: bool) -> None:
        if file_path is not None:
            try:
                if file_path.is_file() and not is_symlink_or_reparse_point(file_path):
                    file_path.unlink(missing_ok=True)
            except OSError:
                pass
        with self.db.write_transaction() as conn:
            conn.execute("DELETE FROM analysis_cache_meta WHERE cache_key = ?;", (cache_key,))
        if corrupt:
            self._corrupt_evictions += 1

    def _enforce_lru_limit(self) -> int:
        evicted = 0
        while True:
            with self.db.read_connection() as conn:
                total = int(
                    conn.execute(
                        "SELECT COALESCE(SUM(size_bytes), 0) FROM analysis_cache_meta;"
                    ).fetchone()[0]
                )
                if total <= self.max_bytes:
                    break
                oldest = conn.execute(
                    "SELECT cache_key, rel_path FROM analysis_cache_meta ORDER BY last_accessed_at ASC, cache_key ASC LIMIT 1;"
                ).fetchone()
                if oldest is None:
                    break
            p = self._safe_resolve_rel(str(oldest["rel_path"]))
            self._drop_entry(str(oldest["cache_key"]), p, corrupt=False)
            self._lru_evictions += 1
            evicted += 1
        return evicted

    def stats(self) -> CacheStats:
        with self._lock:
            with self.db.read_connection() as conn:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM analysis_cache_meta;"
                ).fetchone()
            entries = int(row[0])
            total_bytes = int(row[1])
            util = round((total_bytes / self.max_bytes) * 100.0, 2) if self.max_bytes > 0 else 0.0
            return CacheStats(
                enabled=self.enabled,
                entries=entries,
                total_bytes=total_bytes,
                max_bytes=self.max_bytes,
                max_entry_bytes=self.max_entry_bytes,
                utilization_pct=util,
                hits=self._hits,
                misses=self._misses,
                corrupt_evictions=self._corrupt_evictions,
                lru_evictions=self._lru_evictions,
            )

    def cleanup(self, *, max_age_days: int = 30, dry_run: bool = True) -> CacheCleanupReport:
        """Identify (and optionally delete) expired cache records and orphan cache files."""
        cutoff = _iso(_utc_now() - timedelta(days=max(0, int(max_age_days))))
        expired_candidates: list[str] = []
        orphan_candidates: list[str] = []
        expired_sizes: dict[str, int] = {}
        orphan_sizes: dict[str, int] = {}
        reclaimable = 0
        removed = 0
        skipped = 0

        with self._lock:
            with self.db.read_connection() as conn:
                all_rows = conn.execute(
                    "SELECT cache_key, rel_path, size_bytes, last_accessed_at FROM analysis_cache_meta;"
                ).fetchall()
            tracked_paths: set[Path] = set()
            for row in all_rows:
                p = self._safe_resolve_rel(str(row["rel_path"]))
                if p is not None:
                    tracked_paths.add(p)
                if str(row["last_accessed_at"]) < cutoff:
                    rel = str(row["rel_path"])
                    sz = int(row["size_bytes"])
                    expired_candidates.append(rel)
                    expired_sizes[rel] = sz
                    reclaimable += sz
                    if not dry_run:
                        self._drop_entry(str(row["cache_key"]), p, corrupt=False)
                        removed += 1

            if self.cache_dir.is_dir() and not is_symlink_or_reparse_point(self.cache_dir):
                for root, dirnames, filenames in os.walk(self.cache_dir, followlinks=False):
                    root_path = Path(root)
                    dirnames[:] = [
                        d for d in dirnames if not is_symlink_or_reparse_point(root_path / d)
                    ]
                    for fname in filenames:
                        fp = root_path / fname
                        if is_symlink_or_reparse_point(fp):
                            skipped += 1
                            continue
                        try:
                            safe_fp = ensure_safe_contained_path(
                                fp, self.cache_dir, label="orphan cache file"
                            )
                        except UnsafePathError:
                            skipped += 1
                            continue
                        if safe_fp not in tracked_paths:
                            try:
                                sz = safe_fp.stat().st_size
                                rel = safe_fp.relative_to(self.data_dir).as_posix()
                                orphan_candidates.append(rel)
                                orphan_sizes[rel] = sz
                                reclaimable += sz
                                if not dry_run:
                                    safe_fp.unlink(missing_ok=True)
                                    removed += 1
                            except OSError:
                                skipped += 1

        return CacheCleanupReport(
            dry_run=dry_run,
            expired_candidates=expired_candidates,
            orphan_candidates=orphan_candidates,
            reclaimable_bytes=reclaimable,
            removed_count=removed,
            skipped_count=skipped,
            expired_sizes=expired_sizes,
            orphan_sizes=orphan_sizes,
        )
