"""Safe retention cleanup strictly limited to CutVera-owned temp and analysis cache."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.config import AppConfig
from app.services.runtime import probe_disk
from app.storage.cache import AnalysisCache
from app.storage.paths import UnsafePathError, ensure_safe_contained_path, is_symlink_or_reparse_point

logger = logging.getLogger("autoclipper.retention")


@dataclass(frozen=True)
class RetentionItem:
    category: str
    rel_path: str
    size_bytes: int
    age_days: float
    action: str  # "would_delete" | "deleted" | "skipped"
    reason: str = ""


@dataclass(frozen=True)
class RetentionReport:
    dry_run: bool
    temp_retention_days: int
    cache_retention_days: int
    disk_free_gb: float | None
    reclaimable_bytes: int
    reclaimed_bytes: int
    items: list[RetentionItem] = field(default_factory=list)
    skipped_items: list[str] = field(default_factory=list)
    protected_paths_note: str = (
        "Protected (never deleted): user source videos, imported media/originals, "
        "exports, database, approved clips, and projects."
    )


class RetentionManager:
    """Performs dry-run-by-default cleanup strictly on temp_dir and expired analysis cache."""

    def __init__(
        self,
        *,
        data_dir: Path,
        temp_dir: Path,
        protected_dirs: tuple[Path, ...],
        cache: AnalysisCache,
        temp_retention_days: int = 3,
        cache_retention_days: int = 30,
    ) -> None:
        self.data_dir = data_dir.resolve()
        self.temp_dir = temp_dir.resolve()
        self.protected_dirs = tuple(p.resolve() for p in protected_dirs)
        self.cache = cache
        self.temp_retention_days = max(0, int(temp_retention_days))
        self.cache_retention_days = max(0, int(cache_retention_days))

    @classmethod
    def from_config(
        cls,
        config: AppConfig,
        cache: AnalysisCache,
        base_dir: Path | None = None,
    ) -> "RetentionManager":
        protected = (
            config.resolved_media_originals_dir(base_dir),
            config.resolved_exports_dir(base_dir),
            config.resolved_database_dir(base_dir),
            config.resolved_captures_dir(base_dir),
        )
        return cls(
            data_dir=config.resolved_data_dir(base_dir),
            temp_dir=config.resolved_temp_dir(base_dir),
            protected_dirs=protected,
            cache=cache,
            temp_retention_days=config.limits.temp_retention_days,
            cache_retention_days=config.cache.retention_days,
        )

    def _is_protected(self, candidate: Path) -> bool:
        resolved = candidate.resolve()
        for protected in self.protected_dirs:
            try:
                resolved.relative_to(protected)
                return True
            except ValueError:
                continue
        return False

    def run(self, *, dry_run: bool = True) -> RetentionReport:
        """Scan temp_dir and analysis cache; never deletes outside those two owned roots."""
        now = time.time()
        items: list[RetentionItem] = []
        skipped: list[str] = []
        reclaimable = 0
        reclaimed = 0

        # Ensure temp_dir is strictly inside data_dir and not overlapping any protected directory.
        try:
            safe_temp_root = ensure_safe_contained_path(
                self.temp_dir, self.data_dir, label="temp_dir"
            )
        except UnsafePathError as exc:
            skipped.append(f"temp_dir refused: {exc}")
            safe_temp_root = None

        if safe_temp_root is not None and self._is_protected(safe_temp_root):
            skipped.append("temp_dir overlaps a protected directory; cleanup refused.")
            safe_temp_root = None

        if safe_temp_root is not None and safe_temp_root.is_dir():
            cutoff_sec = self.temp_retention_days * 86_400
            for root, dirnames, filenames in os.walk(safe_temp_root, followlinks=False):
                root_path = Path(root)
                safe_dirs: list[str] = []
                for d in dirnames:
                    dp = root_path / d
                    if is_symlink_or_reparse_point(dp):
                        skipped.append(f"skipped symlink/reparse dir: {d}")
                    else:
                        safe_dirs.append(d)
                dirnames[:] = safe_dirs

                for fname in filenames:
                    fp = root_path / fname
                    if is_symlink_or_reparse_point(fp):
                        skipped.append(f"skipped symlink/reparse file: {fname}")
                        continue
                    try:
                        resolved_fp = ensure_safe_contained_path(
                            fp, safe_temp_root, label="temp file"
                        )
                    except UnsafePathError:
                        skipped.append(f"skipped escaping path: {fname}")
                        continue
                    if self._is_protected(resolved_fp):
                        skipped.append(f"skipped protected path: {fname}")
                        continue
                    try:
                        st = resolved_fp.stat()
                        age_sec = max(0.0, now - st.st_mtime)
                        age_days = round(age_sec / 86_400, 2)
                        if age_sec < cutoff_sec:
                            continue
                        rel = resolved_fp.relative_to(self.data_dir).as_posix()
                        reclaimable += st.st_size
                        if dry_run:
                            items.append(
                                RetentionItem(
                                    category="temp",
                                    rel_path=rel,
                                    size_bytes=st.st_size,
                                    age_days=age_days,
                                    action="would_delete",
                                    reason=f"older than {self.temp_retention_days}d",
                                )
                            )
                        else:
                            resolved_fp.unlink(missing_ok=True)
                            reclaimed += st.st_size
                            items.append(
                                RetentionItem(
                                    category="temp",
                                    rel_path=rel,
                                    size_bytes=st.st_size,
                                    age_days=age_days,
                                    action="deleted",
                                    reason=f"older than {self.temp_retention_days}d",
                                )
                            )
                    except OSError as exc:
                        skipped.append(f"error inspecting {fname}: {type(exc).__name__}")

        cache_report = self.cache.cleanup(
            max_age_days=self.cache_retention_days, dry_run=dry_run
        )
        reclaimable += cache_report.reclaimable_bytes
        if not dry_run:
            reclaimed += cache_report.reclaimable_bytes
        for rel in cache_report.expired_candidates:
            items.append(
                RetentionItem(
                    category="analysis_cache",
                    rel_path=rel,
                    size_bytes=cache_report.expired_sizes.get(rel, 0),
                    age_days=float(self.cache_retention_days),
                    action="would_delete" if dry_run else "deleted",
                    reason=f"cache entry older than {self.cache_retention_days}d",
                )
            )
        for rel in cache_report.orphan_candidates:
            items.append(
                RetentionItem(
                    category="analysis_cache_orphan",
                    rel_path=rel,
                    size_bytes=cache_report.orphan_sizes.get(rel, 0),
                    age_days=0.0,
                    action="would_delete" if dry_run else "deleted",
                    reason="untracked file inside analysis cache directory",
                )
            )
        if cache_report.skipped_count:
            skipped.append(f"cache skipped {cache_report.skipped_count} unsafe/unreadable item(s)")

        disk = probe_disk(self.data_dir)
        logger.info(
            "Retention scan completed",
            extra={
                "dry_run": dry_run,
                "items": len(items),
                "reclaimable_bytes": reclaimable,
                "reclaimed_bytes": reclaimed,
                "skipped": len(skipped),
            },
        )
        return RetentionReport(
            dry_run=dry_run,
            temp_retention_days=self.temp_retention_days,
            cache_retention_days=self.cache_retention_days,
            disk_free_gb=disk.free_gb if disk else None,
            reclaimable_bytes=reclaimable,
            reclaimed_bytes=reclaimed,
            items=items,
            skipped_items=skipped,
        )
