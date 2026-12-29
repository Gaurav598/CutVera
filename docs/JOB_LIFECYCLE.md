# Durable Job Lifecycle & Recovery — CutVera

**Status:** Implemented in Phase 2, extended with `transcription` (Phase 3), `detection` (Phase 4), `render` (Phase 5), Phase 6 strict project (`12`-state) & clip work item (`10`-state) workflows, and **Phase 7 durable `pipeline_runs` (`8`-state DAG)** (`app/jobs/lifecycle.py`, `app/workspace/transitions.py`, `app/pipeline/stages.py` — see [`PIPELINE_ORCHESTRATION.md`](PIPELINE_ORCHESTRATION.md) and [`PIPELINE_RECOVERY.md`](PIPELINE_RECOVERY.md)).

---

## 1. States & Central Transition Table

| State | Allowed Next States | Category |
| --- | --- | --- |
| `queued` | `validating`, `running`, `cancelled`, `failed` | Pending |
| `validating` | `copying`, `probing`, `ready`, `completed`, `failed`, `cancelled`, `interrupted` | Active |
| `copying` | `probing`, `failed`, `cancelled`, `interrupted` | Active |
| `probing` | `ready`, `completed`, `failed`, `cancelled`, `interrupted` | Active |
| `ready` | `running`, `completed`, `cancelled`, `failed` | Waiting |
| `running` | `completed`, `failed`, `cancelled`, `interrupted` | Active |
| `interrupted` | `queued`, `failed`, `cancelled` | Recoverable |
| `failed` | `queued`, `cancelled` *(retry requires `retry_count < max_retry_count`)* | Retryable / Error |
| `cancelled` | *(none)* | Terminal |
| `completed` | *(none)* | Terminal |

- Every transition validates against `ALLOWED_TRANSITIONS`, clamps `progress` to `[0.0, 100.0]`, redacts `error_message`, updates `jobs`, and appends a `job_events` row **inside one SQLite transaction**.
- Invalid transitions raise `InvalidJobTransitionError` (HTTP `409 Conflict` on API actions).

---

## 2. Idempotency, Retries & Cancellation

- **Idempotency keys:** Passing `idempotency_key` to `create_job()` returns the existing job row instead of creating a duplicate. Retrying an import never duplicates the underlying `media_assets` row because ingestion deduplicates by verified SHA-256.
- **Retry bounds:** `retry_job()` is permitted only from `failed` or `interrupted` when `retry_count < max_retry_count` (default `2`), incrementing `retry_count` and logging `job_retried`.
- **Cooperative cancellation:** `LocalJobRunner` maintains a per-job `threading.Event`. Cancellation signals active workers (including terminating active FFmpeg subprocesses) and persists `cancelled`.

---

## 3. Restart Recovery Rules

On API startup (`create_app()`):
1. `recover_interrupted_jobs()` scans for jobs left in active states (`validating`, `copying`, `probing`, `running`).
2. Each such job is atomically marked **`interrupted`** with `error_code = 'process_interrupted'`.
3. A `recovery_interrupted` audit event is appended.
4. Interrupted jobs are **never** blindly re-run automatically; users inspect and retry or cancel them explicitly via CLI or API.

---

## 4. CLI & API Controls

```powershell
.\.venv\Scripts\python.exe -m app jobs list --status interrupted
.\.venv\Scripts\python.exe -m app jobs history <job-uuid>
.\.venv\Scripts\python.exe -m app jobs retry <job-uuid>
.\.venv\Scripts\python.exe -m app jobs cancel <job-uuid>
```

HTTP endpoints (loopback-only `127.0.0.1:8770`):
- `GET /api/jobs` (`status`, `limit`, `offset`)
- `GET /api/jobs/{job_id}`
- `GET /api/jobs/{job_id}/events`
- `POST /api/jobs/{job_id}/cancel`
- `POST /api/jobs/{job_id}/retry`
