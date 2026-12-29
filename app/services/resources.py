"""Resource coordination (ComputeLease) and disk-space circuit breaker."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal

from app.config import AppConfig
from app.services.runtime import probe_disk

ResourceKind = Literal["probe", "transcode", "heavy_compute"]


class DiskStatus(str, Enum):
    OK = "OK"
    WARNING = "WARNING"
    HARD_STOP = "HARD_STOP"


class DiskSpaceError(RuntimeError):
    """Raised when free disk space drops below the hard-stop threshold."""

    def __init__(self, message: str, *, result: "DiskCheckResult") -> None:
        super().__init__(message)
        self.result = result


class ResourceBusyError(TimeoutError):
    """Raised when a resource lease cannot be acquired before timeout."""


class OperationCancelledError(RuntimeError):
    """Raised when a cooperative cancellation event triggers."""


@dataclass(frozen=True)
class DiskCheckResult:
    status: DiskStatus
    blocked: bool
    volume: str
    total_gb: float
    free_gb: float
    required_gb: float
    projected_free_gb: float
    warn_gb: float
    fail_gb: float
    message: str


class DiskSpaceGuard:
    """Enforces warn (<20 GiB) and hard-stop (<10 GiB) thresholds without deleting user files."""

    def __init__(
        self,
        target_dir: Path,
        *,
        warn_gb: float = 20.0,
        fail_gb: float = 10.0,
    ) -> None:
        self.target_dir = target_dir.resolve()
        self.warn_gb = float(warn_gb)
        self.fail_gb = float(fail_gb)

    @classmethod
    def from_config(cls, config: AppConfig, base_dir: Path | None = None) -> "DiskSpaceGuard":
        return cls(
            config.resolved_data_dir(base_dir),
            warn_gb=config.limits.disk_warn_gb,
            fail_gb=config.limits.disk_fail_gb,
        )

    def check(self, required_bytes: int = 0) -> DiskCheckResult:
        req_bytes = max(0, int(required_bytes))
        gib = 1024**3
        req_gb = round(req_bytes / gib, 4)
        disk = probe_disk(self.target_dir)
        if disk is None:
            return DiskCheckResult(
                status=DiskStatus.WARNING,
                blocked=False,
                volume=str(self.target_dir),
                total_gb=0.0,
                free_gb=0.0,
                required_gb=req_gb,
                projected_free_gb=0.0,
                warn_gb=self.warn_gb,
                fail_gb=self.fail_gb,
                message="Could not determine available disk space.",
            )

        projected = round(disk.free_gb - req_gb, 2)
        if disk.free_gb < self.fail_gb or projected < self.fail_gb:
            return DiskCheckResult(
                status=DiskStatus.HARD_STOP,
                blocked=True,
                volume=disk.target,
                total_gb=disk.total_gb,
                free_gb=disk.free_gb,
                required_gb=req_gb,
                projected_free_gb=projected,
                warn_gb=self.warn_gb,
                fail_gb=self.fail_gb,
                message=(
                    f"Blocked by disk guard on {disk.target}: {disk.free_gb:.2f} GiB free, "
                    f"{req_gb:.2f} GiB required (projected {projected:.2f} GiB < "
                    f"hard-stop {self.fail_gb:.1f} GiB)."
                ),
            )
        if disk.free_gb < self.warn_gb or projected < self.warn_gb:
            return DiskCheckResult(
                status=DiskStatus.WARNING,
                blocked=False,
                volume=disk.target,
                total_gb=disk.total_gb,
                free_gb=disk.free_gb,
                required_gb=req_gb,
                projected_free_gb=projected,
                warn_gb=self.warn_gb,
                fail_gb=self.fail_gb,
                message=(
                    f"Low disk warning on {disk.target}: {disk.free_gb:.2f} GiB free, "
                    f"{req_gb:.2f} GiB required (warning threshold {self.warn_gb:.1f} GiB)."
                ),
            )
        return DiskCheckResult(
            status=DiskStatus.OK,
            blocked=False,
            volume=disk.target,
            total_gb=disk.total_gb,
            free_gb=disk.free_gb,
            required_gb=req_gb,
            projected_free_gb=projected,
            warn_gb=self.warn_gb,
            fail_gb=self.fail_gb,
            message=f"{disk.free_gb:.2f} GiB free on {disk.target} ({req_gb:.2f} GiB required).",
        )

    def ensure_writable(self, required_bytes: int = 0) -> DiskCheckResult:
        res = self.check(required_bytes=required_bytes)
        if res.blocked:
            raise DiskSpaceError(res.message, result=res)
        return res


@dataclass(frozen=True)
class PoolSnapshot:
    kind: ResourceKind
    capacity: int
    active: int
    peak: int
    acquisitions: int
    timeouts: int


class ResourceManager:
    """Bounded concurrency leases for probes, transcodes, and future heavy compute.

    Guarantees release on exceptions and avoids deadlocks under cancellation.
    Does NOT claim guaranteed GPU VRAM availability.
    """

    def __init__(
        self,
        *,
        max_concurrent_probes: int = 2,
        max_concurrent_transcodes: int = 1,
        max_heavy_compute: int = 1,
        default_timeout_sec: float = 30.0,
    ) -> None:
        self._limits: dict[ResourceKind, int] = {
            "probe": max(1, int(max_concurrent_probes)),
            "transcode": max(1, int(max_concurrent_transcodes)),
            "heavy_compute": max(1, int(max_heavy_compute)),
        }
        self._semaphores: dict[ResourceKind, threading.BoundedSemaphore] = {
            kind: threading.BoundedSemaphore(cap) for kind, cap in self._limits.items()
        }
        self._default_timeout_sec = float(default_timeout_sec)
        self._lock = threading.Lock()
        self._active: dict[ResourceKind, int] = {kind: 0 for kind in self._limits}
        self._peak: dict[ResourceKind, int] = {kind: 0 for kind in self._limits}
        self._acquisitions: dict[ResourceKind, int] = {kind: 0 for kind in self._limits}
        self._timeouts: dict[ResourceKind, int] = {kind: 0 for kind in self._limits}

    @classmethod
    def from_config(cls, config: AppConfig) -> "ResourceManager":
        return cls(
            max_concurrent_probes=config.resources.max_concurrent_probes,
            max_concurrent_transcodes=config.resources.max_concurrent_transcodes,
            max_heavy_compute=config.resources.max_heavy_compute,
            default_timeout_sec=config.resources.lease_timeout_sec,
        )

    @contextmanager
    def acquire(
        self,
        kind: ResourceKind,
        *,
        timeout_sec: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[None]:
        if kind not in self._semaphores:
            raise ValueError(f"Unknown resource lease kind: {kind!r}")
        sem = self._semaphores[kind]
        timeout = self._default_timeout_sec if timeout_sec is None else max(0.0, float(timeout_sec))
        deadline = time.monotonic() + timeout
        acquired = False

        while not acquired:
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelledError(f"Cancelled while waiting for {kind} lease.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._lock:
                    self._timeouts[kind] += 1
                raise ResourceBusyError(
                    f"Resource '{kind}' is busy (limit={self._limits[kind]}); timed out after {timeout:.2f}s."
                )
            wait_slice = min(0.05, remaining) if cancel_event is not None else remaining
            acquired = sem.acquire(blocking=True, timeout=wait_slice)

        with self._lock:
            self._active[kind] += 1
            self._acquisitions[kind] += 1
            if self._active[kind] > self._peak[kind]:
                self._peak[kind] = self._active[kind]
        try:
            yield
        finally:
            with self._lock:
                self._active[kind] -= 1
            sem.release()

    def snapshots(self) -> dict[ResourceKind, PoolSnapshot]:
        with self._lock:
            return {
                kind: PoolSnapshot(
                    kind=kind,
                    capacity=self._limits[kind],
                    active=self._active[kind],
                    peak=self._peak[kind],
                    acquisitions=self._acquisitions[kind],
                    timeouts=self._timeouts[kind],
                )
                for kind in self._limits
            }
