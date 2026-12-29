"""Explicit durable job state machine backed by SQLite WAL transactions."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable

from app.logging_setup import redact_text, redact_value
from app.storage.database import Database


class JobStatus(str, Enum):
    QUEUED = "queued"
    VALIDATING = "validating"
    COPYING = "copying"
    PROBING = "probing"
    READY = "ready"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


ACTIVE_STATES: frozenset[JobStatus] = frozenset(
    {JobStatus.VALIDATING, JobStatus.COPYING, JobStatus.PROBING, JobStatus.RUNNING}
)

RETRYABLE_STATES: frozenset[JobStatus] = frozenset({JobStatus.FAILED, JobStatus.INTERRUPTED})

CANCELLABLE_STATES: frozenset[JobStatus] = frozenset(
    {
        JobStatus.QUEUED,
        JobStatus.VALIDATING,
        JobStatus.COPYING,
        JobStatus.PROBING,
        JobStatus.READY,
        JobStatus.RUNNING,
        JobStatus.INTERRUPTED,
    }
)

ALLOWED_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.QUEUED: frozenset(
        {JobStatus.VALIDATING, JobStatus.RUNNING, JobStatus.CANCELLED, JobStatus.FAILED}
    ),
    JobStatus.VALIDATING: frozenset(
        {
            JobStatus.COPYING,
            JobStatus.PROBING,
            JobStatus.READY,
            JobStatus.COMPLETED,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
            JobStatus.INTERRUPTED,
        }
    ),
    JobStatus.COPYING: frozenset(
        {JobStatus.PROBING, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.INTERRUPTED}
    ),
    JobStatus.PROBING: frozenset(
        {
            JobStatus.READY,
            JobStatus.COMPLETED,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
            JobStatus.INTERRUPTED,
        }
    ),
    JobStatus.READY: frozenset(
        {JobStatus.RUNNING, JobStatus.COMPLETED, JobStatus.CANCELLED, JobStatus.FAILED}
    ),
    JobStatus.RUNNING: frozenset(
        {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.INTERRUPTED}
    ),
    JobStatus.INTERRUPTED: frozenset({JobStatus.QUEUED, JobStatus.FAILED, JobStatus.CANCELLED}),
    JobStatus.FAILED: frozenset({JobStatus.QUEUED, JobStatus.CANCELLED}),
    JobStatus.CANCELLED: frozenset(),
    JobStatus.COMPLETED: frozenset(),
}


class InvalidJobTransitionError(ValueError):
    """Raised when an attempted job state transition is not permitted."""


class JobNotFoundError(KeyError):
    """Raised when a job ID does not exist."""


class JobRetryNotAllowedError(ValueError):
    """Raised when retrying a job violates state or max_retry_count limits."""


@dataclass(frozen=True)
class JobRecord:
    id: str
    media_asset_id: str | None
    job_type: str
    status: JobStatus
    progress: float
    created_at: str
    updated_at: str
    retry_count: int
    max_retry_count: int
    error_code: str | None
    error_message: str | None
    idempotency_key: str | None
    metadata: dict[str, Any]


@dataclass(frozen=True)
class JobEventRecord:
    id: int
    job_id: str
    timestamp: str
    previous_state: str | None
    next_state: str
    event_type: str
    metadata: dict[str, Any]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clamp_progress(value: float) -> float:
    return round(min(100.0, max(0.0, float(value))), 2)


def _safe_json(data: dict[str, Any] | None) -> str:
    if not data:
        return "{}"
    return json.dumps(redact_value(data), ensure_ascii=True, separators=(",", ":"))


def _row_to_job(row: sqlite3.Row) -> JobRecord:
    try:
        meta = json.loads(row["metadata_json"] or "{}")
    except (ValueError, TypeError):
        meta = {}
    return JobRecord(
        id=str(row["id"]),
        media_asset_id=str(row["media_asset_id"]) if row["media_asset_id"] is not None else None,
        job_type=str(row["job_type"]),
        status=JobStatus(str(row["status"])),
        progress=float(row["progress"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        retry_count=int(row["retry_count"]),
        max_retry_count=int(row["max_retry_count"]),
        error_code=str(row["error_code"]) if row["error_code"] is not None else None,
        error_message=str(row["error_message"]) if row["error_message"] is not None else None,
        idempotency_key=str(row["idempotency_key"]) if row["idempotency_key"] is not None else None,
        metadata=meta if isinstance(meta, dict) else {},
    )


def _row_to_event(row: sqlite3.Row) -> JobEventRecord:
    try:
        meta = json.loads(row["metadata_json"] or "{}")
    except (ValueError, TypeError):
        meta = {}
    return JobEventRecord(
        id=int(row["id"]),
        job_id=str(row["job_id"]),
        timestamp=str(row["timestamp"]),
        previous_state=str(row["previous_state"]) if row["previous_state"] is not None else None,
        next_state=str(row["next_state"]),
        event_type=str(row["event_type"]),
        metadata=meta if isinstance(meta, dict) else {},
    )


def is_transition_allowed(current: JobStatus, target: JobStatus) -> bool:
    return target in ALLOWED_TRANSITIONS.get(current, frozenset())


class JobRepository:
    """Transactional repository for jobs and immutable job_events audit history."""

    def __init__(self, db: Database, *, default_max_retries: int = 2) -> None:
        self.db = db
        self.default_max_retries = max(0, int(default_max_retries))

    def create_job(
        self,
        job_type: str,
        *,
        media_asset_id: str | None = None,
        idempotency_key: str | None = None,
        max_retry_count: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[JobRecord, bool]:
        """Create a queued job or return an existing job matching `idempotency_key`.

        Returns `(job_record, created)`.
        """
        max_retries = self.default_max_retries if max_retry_count is None else max(0, int(max_retry_count))
        job_id = str(uuid.uuid4())
        now = _utc_now()
        safe_meta = _safe_json(metadata)

        with self.db.write_transaction() as conn:
            if idempotency_key:
                existing = conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key = ?;",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    return _row_to_job(existing), False

            conn.execute(
                """
                INSERT INTO jobs (
                    id, media_asset_id, job_type, status, progress,
                    created_at, updated_at, retry_count, max_retry_count,
                    error_code, error_message, idempotency_key, metadata_json
                ) VALUES (?, ?, ?, ?, 0.0, ?, ?, 0, ?, NULL, NULL, ?, ?);
                """,
                (
                    job_id,
                    media_asset_id,
                    job_type,
                    JobStatus.QUEUED.value,
                    now,
                    now,
                    max_retries,
                    idempotency_key,
                    safe_meta,
                ),
            )
            conn.execute(
                """
                INSERT INTO job_events (job_id, timestamp, previous_state, next_state, event_type, metadata_json)
                VALUES (?, ?, NULL, ?, 'job_created', ?);
                """,
                (job_id, now, JobStatus.QUEUED.value, safe_meta),
            )
            created_row = conn.execute("SELECT * FROM jobs WHERE id = ?;", (job_id,)).fetchone()
        return _row_to_job(created_row), True

    def get_job(self, job_id: str) -> JobRecord | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?;", (job_id,)).fetchone()
        return _row_to_job(row) if row is not None else None

    def list_jobs(
        self,
        *,
        status: JobStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[JobRecord]:
        clamped_limit = min(200, max(1, int(limit)))
        clamped_offset = max(0, int(offset))
        with self.db.read_connection() as conn:
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY created_at DESC LIMIT ? OFFSET ?;",
                    (status.value, clamped_limit, clamped_offset),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ? OFFSET ?;",
                    (clamped_limit, clamped_offset),
                ).fetchall()
        return [_row_to_job(row) for row in rows]

    def get_events(self, job_id: str, *, limit: int = 200) -> list[JobEventRecord]:
        clamped_limit = min(500, max(1, int(limit)))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM job_events WHERE job_id = ? ORDER BY id ASC LIMIT ?;",
                (job_id, clamped_limit),
            ).fetchall()
        return [_row_to_event(row) for row in rows]

    def transition(
        self,
        job_id: str,
        next_state: JobStatus,
        *,
        event_type: str,
        progress: float | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        media_asset_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> JobRecord:
        """Atomically validate state transition, update job row, and append job_events row."""
        now = _utc_now()
        sanitized_err = redact_text(error_message) if error_message is not None else None
        safe_meta = _safe_json(metadata)

        with self.db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?;", (job_id,)).fetchone()
            if row is None:
                raise JobNotFoundError(f"Job not found: {job_id}")
            current_state = JobStatus(str(row["status"]))
            if not is_transition_allowed(current_state, next_state):
                raise InvalidJobTransitionError(
                    f"Transition {current_state.value} -> {next_state.value} is not allowed."
                )
            new_progress = _clamp_progress(progress) if progress is not None else float(row["progress"])
            if next_state == JobStatus.COMPLETED and progress is None:
                new_progress = 100.0
            asset_id = media_asset_id if media_asset_id is not None else row["media_asset_id"]
            conn.execute(
                """
                UPDATE jobs
                SET status = ?,
                    progress = ?,
                    updated_at = ?,
                    error_code = ?,
                    error_message = ?,
                    media_asset_id = ?
                WHERE id = ?;
                """,
                (
                    next_state.value,
                    new_progress,
                    now,
                    error_code,
                    sanitized_err,
                    asset_id,
                    job_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO job_events (job_id, timestamp, previous_state, next_state, event_type, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?);
                """,
                (job_id, now, current_state.value, next_state.value, event_type, safe_meta),
            )
            updated = conn.execute("SELECT * FROM jobs WHERE id = ?;", (job_id,)).fetchone()
        return _row_to_job(updated)

    def update_progress(
        self,
        job_id: str,
        progress: float,
        *,
        event_type: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> JobRecord:
        now = _utc_now()
        clamped = _clamp_progress(progress)
        with self.db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?;", (job_id,)).fetchone()
            if row is None:
                raise JobNotFoundError(f"Job not found: {job_id}")
            conn.execute(
                "UPDATE jobs SET progress = ?, updated_at = ? WHERE id = ?;",
                (clamped, now, job_id),
            )
            if event_type:
                conn.execute(
                    """
                    INSERT INTO job_events (job_id, timestamp, previous_state, next_state, event_type, metadata_json)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (
                        job_id,
                        now,
                        str(row["status"]),
                        str(row["status"]),
                        event_type,
                        _safe_json(metadata),
                    ),
                )
            updated = conn.execute("SELECT * FROM jobs WHERE id = ?;", (job_id,)).fetchone()
        return _row_to_job(updated)

    def retry_job(self, job_id: str, *, reason: str = "manual_retry") -> JobRecord:
        """Explicitly queue a failed/interrupted job when retry_count < max_retry_count."""
        now = _utc_now()
        with self.db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?;", (job_id,)).fetchone()
            if row is None:
                raise JobNotFoundError(f"Job not found: {job_id}")
            current = JobStatus(str(row["status"]))
            retry_count = int(row["retry_count"])
            max_retries = int(row["max_retry_count"])
            if current not in RETRYABLE_STATES:
                raise JobRetryNotAllowedError(
                    f"Job in state '{current.value}' cannot be retried."
                )
            if retry_count >= max_retries:
                raise JobRetryNotAllowedError(
                    f"Retry limit reached ({retry_count}/{max_retries})."
                )
            new_retry = retry_count + 1
            conn.execute(
                """
                UPDATE jobs
                SET status = ?,
                    progress = 0.0,
                    updated_at = ?,
                    retry_count = ?,
                    error_code = NULL,
                    error_message = NULL
                WHERE id = ?;
                """,
                (JobStatus.QUEUED.value, now, new_retry, job_id),
            )
            conn.execute(
                """
                INSERT INTO job_events (job_id, timestamp, previous_state, next_state, event_type, metadata_json)
                VALUES (?, ?, ?, ?, 'job_retried', ?);
                """,
                (
                    job_id,
                    now,
                    current.value,
                    JobStatus.QUEUED.value,
                    _safe_json({"reason": reason, "attempt": new_retry}),
                ),
            )
            updated = conn.execute("SELECT * FROM jobs WHERE id = ?;", (job_id,)).fetchone()
        return _row_to_job(updated)

    def recover_interrupted_jobs(self) -> list[JobRecord]:
        """Mark jobs left in active states during unexpected shutdown as 'interrupted'."""
        now = _utc_now()
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        active_vals = [s.value for s in ACTIVE_STATES]
        recovered_ids: list[str] = []

        with self.db.write_transaction() as conn:
            rows = conn.execute(
                f"SELECT id, status FROM jobs WHERE status IN ({placeholders});",
                active_vals,
            ).fetchall()
            for row in rows:
                job_id = str(row["id"])
                prev = str(row["status"])
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?,
                        updated_at = ?,
                        error_code = 'process_interrupted',
                        error_message = 'Job was active when the previous process exited unexpectedly.'
                    WHERE id = ?;
                    """,
                    (JobStatus.INTERRUPTED.value, now, job_id),
                )
                conn.execute(
                    """
                    INSERT INTO job_events (job_id, timestamp, previous_state, next_state, event_type, metadata_json)
                    VALUES (?, ?, ?, ?, 'recovery_interrupted', ?);
                    """,
                    (
                        job_id,
                        now,
                        prev,
                        JobStatus.INTERRUPTED.value,
                        _safe_json({"recovery_action": "marked_interrupted_no_auto_rerun"}),
                    ),
                )
                recovered_ids.append(job_id)

        results: list[JobRecord] = []
        for jid in recovered_ids:
            job = self.get_job(jid)
            if job is not None:
                results.append(job)
        return results


class LocalJobRunner:
    """Lightweight single-process runner with cooperative cancellation events."""

    def __init__(self, repo: JobRepository, *, max_workers: int = 1) -> None:
        self.repo = repo
        self._max_workers = max(1, int(max_workers))
        self._lock = threading.Lock()
        self._cancel_events: dict[str, threading.Event] = {}
        self._pool: ThreadPoolExecutor | None = None

    def register_cancel_token(self, job_id: str) -> threading.Event:
        with self._lock:
            ev = self._cancel_events.get(job_id)
            if ev is None:
                ev = threading.Event()
                self._cancel_events[job_id] = ev
            return ev

    def unregister_cancel_token(self, job_id: str) -> None:
        with self._lock:
            self._cancel_events.pop(job_id, None)

    def request_cancel(self, job_id: str, *, reason: str = "cancel_requested") -> JobRecord:
        """Signal cooperative cancellation and persist cancelled state if eligible."""
        with self._lock:
            ev = self._cancel_events.get(job_id)
            if ev is not None:
                ev.set()

        job = self.repo.get_job(job_id)
        if job is None:
            raise JobNotFoundError(f"Job not found: {job_id}")
        if job.status in {JobStatus.COMPLETED, JobStatus.CANCELLED, JobStatus.FAILED}:
            raise InvalidJobTransitionError(
                f"Job in terminal state '{job.status.value}' cannot be cancelled."
            )
        if job.status in CANCELLABLE_STATES:
            return self.repo.transition(
                job_id,
                JobStatus.CANCELLED,
                event_type="job_cancelled",
                error_code="cancelled",
                error_message=reason,
                metadata={"reason": reason},
            )
        raise InvalidJobTransitionError(f"Cannot cancel job in state '{job.status.value}'.")

    def submit(
        self,
        job_id: str,
        fn: Callable[[threading.Event], Any],
    ) -> Future[Any]:
        """Submit a task to the bounded local worker pool with guaranteed token cleanup."""
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix="cutvera-job",
                )
            pool = self._pool
        cancel_event = self.register_cancel_token(job_id)

        def _wrapped() -> Any:
            try:
                return fn(cancel_event)
            finally:
                self.unregister_cancel_token(job_id)

        return pool.submit(_wrapped)

    def shutdown(self, *, wait: bool = True) -> None:
        with self._lock:
            for ev in self._cancel_events.values():
                ev.set()
            pool = self._pool
            self._pool = None
        if pool is not None:
            pool.shutdown(wait=wait)
