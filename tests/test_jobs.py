"""Tests for durable job state transitions, retries, cancellation, recovery, and idempotency."""

from __future__ import annotations

import threading

import pytest

from app.jobs.lifecycle import (
    InvalidJobTransitionError,
    JobRepository,
    JobRetryNotAllowedError,
    JobStatus,
    LocalJobRunner,
)
from app.storage.database import Database


def test_valid_lifecycle_and_event_history(initialized_db: Database) -> None:
    repo = JobRepository(initialized_db, default_max_retries=2)
    job, created = repo.create_job("media_import", idempotency_key="key-123")
    assert created is True
    assert job.status == JobStatus.QUEUED

    # Duplicate idempotency key returns existing job without duplicating rows.
    dup, dup_created = repo.create_job("media_import", idempotency_key="key-123")
    assert dup_created is False
    assert dup.id == job.id

    job = repo.transition(job.id, JobStatus.VALIDATING, event_type="val", progress=10.0)
    job = repo.transition(job.id, JobStatus.COPYING, event_type="copy", progress=140.0)  # clamped
    assert job.progress == 100.0
    job = repo.transition(job.id, JobStatus.PROBING, event_type="probe", progress=80.0)
    job = repo.transition(job.id, JobStatus.COMPLETED, event_type="done")
    assert job.status == JobStatus.COMPLETED
    assert job.progress == 100.0

    events = repo.get_events(job.id)
    assert [e.next_state for e in events] == [
        "queued",
        "validating",
        "copying",
        "probing",
        "completed",
    ]


def test_invalid_transition_rejected(initialized_db: Database) -> None:
    repo = JobRepository(initialized_db)
    job, _ = repo.create_job("media_import")
    with pytest.raises(InvalidJobTransitionError):
        repo.transition(job.id, JobStatus.COMPLETED, event_type="skip")


def test_retry_bounds_and_secret_redaction_in_errors(initialized_db: Database) -> None:
    repo = JobRepository(initialized_db, default_max_retries=1)
    job, _ = repo.create_job("media_import")

    failed = repo.transition(
        job.id,
        JobStatus.FAILED,
        event_type="fail",
        error_code="auth_err",
        error_message="failed using Bearer eyJhbGciOiJIUzI1NiJ9.secret.value",
    )
    assert "eyJhbGciOiJIUzI1NiJ9" not in (failed.error_message or "")

    retried = repo.retry_job(job.id)
    assert retried.status == JobStatus.QUEUED
    assert retried.retry_count == 1

    repo.transition(job.id, JobStatus.FAILED, event_type="fail2", error_code="err2")
    with pytest.raises(JobRetryNotAllowedError, match="limit reached"):
        repo.retry_job(job.id)


def test_interrupted_job_recovery(initialized_db: Database) -> None:
    repo = JobRepository(initialized_db)
    j_active, _ = repo.create_job("media_import")
    repo.transition(j_active.id, JobStatus.VALIDATING, event_type="s")
    repo.transition(j_active.id, JobStatus.COPYING, event_type="c")

    j_done, _ = repo.create_job("media_import")
    repo.transition(j_done.id, JobStatus.RUNNING, event_type="r")
    repo.transition(j_done.id, JobStatus.COMPLETED, event_type="d")

    recovered = repo.recover_interrupted_jobs()
    assert [j.id for j in recovered] == [j_active.id]
    assert repo.get_job(j_active.id).status == JobStatus.INTERRUPTED
    assert repo.get_job(j_done.id).status == JobStatus.COMPLETED
    events = repo.get_events(j_active.id)
    assert events[-1].event_type == "recovery_interrupted"


def test_cooperative_cancellation_via_runner(initialized_db: Database) -> None:
    repo = JobRepository(initialized_db)
    runner = LocalJobRunner(repo, max_workers=1)
    job, _ = repo.create_job("synthetic")
    repo.transition(job.id, JobStatus.RUNNING, event_type="started")

    seen_cancel = threading.Event()
    started = threading.Event()

    def task(cancel_ev: threading.Event) -> None:
        started.set()
        cancel_ev.wait(timeout=3.0)
        if cancel_ev.is_set():
            seen_cancel.set()

    future = runner.submit(job.id, task)
    assert started.wait(timeout=2.0)
    cancelled = runner.request_cancel(job.id, reason="user_cancelled")
    assert cancelled.status == JobStatus.CANCELLED
    future.result(timeout=3.0)
    assert seen_cancel.is_set()
    runner.shutdown()
