"""Tests for ComputeLease/ResourceManager, disk guard, bounded LRU cache, and safe retention."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from app.services.resources import (
    DiskSpaceError,
    DiskSpaceGuard,
    DiskStatus,
    OperationCancelledError,
    ResourceBusyError,
    ResourceManager,
)
from app.services.runtime import DiskInfo
from app.storage.cache import AnalysisCache
from app.storage.database import Database
from app.storage.retention import RetentionManager


def test_resource_manager_bounds_timeout_cancel_and_release() -> None:
    rm = ResourceManager(max_concurrent_probes=2, max_concurrent_transcodes=1, max_heavy_compute=1)

    # Exception releases lease cleanly.
    with pytest.raises(ValueError, match="boom"):
        with rm.acquire("transcode"):
            raise ValueError("boom")
    assert rm.snapshots()["transcode"].active == 0

    # Timeout while single transcode lease is held.
    holder_entered = threading.Event()
    release_holder = threading.Event()

    def hold() -> None:
        with rm.acquire("transcode"):
            holder_entered.set()
            release_holder.wait(timeout=3.0)

    t = threading.Thread(target=hold)
    t.start()
    assert holder_entered.wait(timeout=2.0)
    try:
        with pytest.raises(ResourceBusyError):
            with rm.acquire("transcode", timeout_sec=0.15):
                pass
        cancel_ev = threading.Event()
        cancel_ev.set()
        with pytest.raises(OperationCancelledError):
            with rm.acquire("transcode", timeout_sec=2.0, cancel_event=cancel_ev):
                pass
    finally:
        release_holder.set()
        t.join(timeout=3.0)
    assert rm.snapshots()["transcode"].peak == 1
    assert rm.snapshots()["transcode"].timeouts == 1


def test_disk_guard_warn_and_hard_stop(tmp_path: Path) -> None:
    guard = DiskSpaceGuard(tmp_path, warn_gb=20.0, fail_gb=10.0)
    with patch("app.services.resources.probe_disk", return_value=DiskInfo(total_gb=200.0, free_gb=15.0, target="D:")):
        warn_res = guard.check()
        assert warn_res.status == DiskStatus.WARNING
        assert warn_res.blocked is False

    with patch("app.services.resources.probe_disk", return_value=DiskInfo(total_gb=200.0, free_gb=8.5, target="D:")):
        stop_res = guard.check()
        assert stop_res.status == DiskStatus.HARD_STOP
        assert stop_res.blocked is True
        with pytest.raises(DiskSpaceError):
            guard.ensure_writable()


def test_cache_hit_miss_invalidation_lru_and_corruption(initialized_db: Database, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    cache_dir = data_dir / "cache" / "analysis"
    cache = AnalysisCache(
        initialized_db,
        data_dir=data_dir,
        cache_dir=cache_dir,
        max_bytes=700,
        max_entry_bytes=400,
        pipeline_version="0.2.0",
    )

    h1 = "a" * 64
    h2 = "b" * 64
    h3 = "c" * 64
    assert cache.get(file_sha256=h1, operation="probe") is None

    assert cache.put(file_sha256=h1, operation="probe", payload={"k": "x" * 120}) is True
    assert cache.get(file_sha256=h1, operation="probe") == {"k": "x" * 120}

    # Changing params or pipeline version must miss.
    assert cache.get(file_sha256=h1, operation="probe", params={"v": 2}) is None
    assert cache.get(file_sha256=h1, operation="probe", pipeline_version="9.9.9") is None

    time.sleep(0.02)
    assert cache.put(file_sha256=h2, operation="probe", payload={"k": "y" * 120}) is True
    # Touch h1 so h2 becomes oldest LRU.
    time.sleep(0.02)
    assert cache.get(file_sha256=h1, operation="probe") is not None
    time.sleep(0.02)
    assert cache.put(file_sha256=h3, operation="probe", payload={"k": "z" * 120}) is True

    stats = cache.stats()
    assert stats.total_bytes <= 700
    assert stats.lru_evictions >= 1

    # Corrupt a cached file on disk -> silent miss & eviction.
    for fp in cache_dir.rglob("*.json"):
        fp.write_text("{corrupt-json", encoding="utf-8")
        break
    assert cache.get(file_sha256=h3, operation="probe") is None
    assert cache.stats().corrupt_evictions >= 1


def test_retention_dry_run_and_protects_originals_and_exports(
    initialized_db: Database, tmp_path: Path
) -> None:
    data_dir = tmp_path / "data"
    temp_dir = data_dir / "temp"
    orig_dir = data_dir / "media" / "originals"
    exports_dir = data_dir / "exports"
    cache_dir = data_dir / "cache" / "analysis"
    for d in (temp_dir, orig_dir, exports_dir, cache_dir):
        d.mkdir(parents=True, exist_ok=True)

    old_temp = temp_dir / "stale.tmp"
    fresh_temp = temp_dir / "fresh.tmp"
    protected_orig = orig_dir / "keep.mp4"
    protected_export = exports_dir / "final.mp4"
    for f in (old_temp, fresh_temp, protected_orig, protected_export):
        f.write_bytes(b"1234567890")

    old_ts = time.time() - (5 * 86_400)
    os.utime(old_temp, (old_ts, old_ts))
    os.utime(protected_orig, (old_ts, old_ts))
    os.utime(protected_export, (old_ts, old_ts))

    cache = AnalysisCache(initialized_db, data_dir=data_dir, cache_dir=cache_dir)
    mgr = RetentionManager(
        data_dir=data_dir,
        temp_dir=temp_dir,
        protected_dirs=(orig_dir, exports_dir, data_dir / "database"),
        cache=cache,
        temp_retention_days=3,
        cache_retention_days=30,
    )

    dry = mgr.run(dry_run=True)
    assert dry.dry_run is True
    assert old_temp.exists()
    assert any(i.rel_path.endswith("stale.tmp") and i.action == "would_delete" for i in dry.items)

    applied = mgr.run(dry_run=False)
    assert applied.dry_run is False
    assert not old_temp.exists()
    assert fresh_temp.exists()
    assert protected_orig.exists()
    assert protected_export.exists()


def test_retention_reports_exact_expired_and_orphan_cache_sizes(
    initialized_db: Database, tmp_path: Path
) -> None:
    """Regression test for Phase 2 issue: cache RetentionItems must carry exact byte sizes."""
    data_dir = tmp_path / "data"
    temp_dir = data_dir / "temp"
    orig_dir = data_dir / "media" / "originals"
    exports_dir = data_dir / "exports"
    cache_dir = data_dir / "cache" / "analysis"
    for d in (temp_dir, orig_dir, exports_dir, cache_dir):
        d.mkdir(parents=True, exist_ok=True)

    cache = AnalysisCache(initialized_db, data_dir=data_dir, cache_dir=cache_dir)
    assert cache.put(file_sha256="d" * 64, operation="probe", payload={"msg": "hello" * 20}) is True
    expected_size = cache.stats().total_bytes
    assert expected_size > 0

    # Backdate last_accessed_at so the entry is expired.
    old_iso = "2020-01-01T00:00:00+00:00"
    with initialized_db.write_transaction() as conn:
        conn.execute("UPDATE analysis_cache_meta SET last_accessed_at = ?;", (old_iso,))

    # Also drop an orphan file in analysis_cache_dir.
    orphan = cache_dir / "orphan_meta.json"
    orphan.write_bytes(b'{"orphan": true}')
    orphan_size = orphan.stat().st_size

    mgr = RetentionManager(
        data_dir=data_dir,
        temp_dir=temp_dir,
        protected_dirs=(orig_dir, exports_dir, data_dir / "database"),
        cache=cache,
        temp_retention_days=3,
        cache_retention_days=30,
    )
    dry = mgr.run(dry_run=True)
    by_cat = {i.category: i for i in dry.items}
    assert by_cat["analysis_cache"].size_bytes == expected_size
    assert by_cat["analysis_cache_orphan"].size_bytes == orphan_size
    assert dry.reclaimable_bytes == expected_size + orphan_size
    assert orphan.exists()

    applied = mgr.run(dry_run=False)
    assert applied.reclaimed_bytes == expected_size + orphan_size
    assert not orphan.exists()
    assert cache.stats().entries == 0
