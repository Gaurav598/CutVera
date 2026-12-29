# Pipeline Orchestration (`app/pipeline/`)

CutVera v0.7.0 orchestrates recorded-video production as one resumable, idempotent, single-user local DAG that composes existing Phase 2–6 services directly without duplicating processing logic.

## Module Layout

- `app/pipeline/stages.py` — 10-stage DAG (`STAGE_ORDER`), `STAGE_PROGRESS_MAP`, `STAGE_DEPENDENTS`, `PipelineRunStatus`, `compute_stage_fingerprints()`, and `invalidated_stages()`.
- `app/pipeline/policies.py` — Versioned immutable `ProcessingPolicy`, per-content-type presets, `build_policy_for_project()`, and honest `select_recommended_candidates()`.
- `app/pipeline/checkpoints.py` — `verify_checkpoint_valid()` verifying fingerprint match, DB row completeness, on-disk source SHA-256, and render output presence.
- `app/pipeline/repositories.py` — `PipelineRepository` managing `processing_policies`, `pipeline_runs`, `pipeline_stage_runs`, `pipeline_checkpoints`, `pipeline_run_media`, `pipeline_errors`, and `project_processing_summaries`.
- `app/pipeline/recovery.py` — `recover_interrupted_pipeline_runs()` run during FastAPI startup.
- `app/pipeline/orchestrator.py` — `RecordedVideoPipelineOrchestrator` coordinating single-media runs, batch runs, `retry_stage`, and cooperative `cancel_run`.
- `app/pipeline/schemas.py` — Strict Pydantic v2 (`extra="forbid"`) API request models.
- `app/api/pipeline_routes.py` — 10 loopback REST endpoints (`/api/pipeline/*` and `/api/projects/{id}/processing-summary`).

## Ten-Stage DAG

| Stage | Key | Progress | Backing Service | Pause / Gate |
| --- | --- | --- | --- | --- |
| A | `source_validation` | 8% | `MediaRepository` + `stream_sha256` + `DiskSpaceGuard` | Fails if source deleted or SHA-256 changed |
| B | `audio_selection` | 14% | `probe_audio_tracks` | Pauses `waiting_for_input` when `>1` audio streams exist |
| C | `transcription` | 42% | `TranscriptionPipeline` (faster-whisper + Silero VAD v5) | Reuses compatible existing transcripts |
| D | `moment_detection` | 58% | `DetectionPipeline` (L1 deterministic; AI disabled by default) | Never invokes cloud LLMs |
| E | `candidate_preparation` | 66% | `select_recommended_candidates` + `WorkspaceRepository` | Pauses `waiting_for_input` unless `render_selected=True` |
| F | `edit_render_prep` | 72% | `WorkspaceRepository` drafts + policy defaults | Preserves drafts/overrides |
| G | `rendering` | 86% | `RenderPipeline.render_interval` | Sequential execution via `ComputeLease` |
| H | `qa` | 92% | `RenderQA` | Distinguishes `PASS`, `WARNING`, `REVIEW_REQUIRED`, `FAILED` |
| I | `human_approval` | 96% | Explicit UI/API approval | **Hard gate**: never auto-approves |
| J | `delivery` | 100% | `DeliveryService.create_package` + `verify_package` | Only approved `PASS`/`WARNING` renders allowed |

## Dependency & Surgical Invalidation Graph

Fingerprints chain parent-to-child so changes only invalidate downstream work:

- **Caption style / brand / layout change** invalidates `edit_render_prep → delivery` only (`transcription`, `moment_detection`, and `candidate_preparation` remain valid).
- **Export profile / codec change** invalidates `rendering → delivery` only (`transcription`, `moment_detection`, `candidate_preparation`, and `edit_render_prep` remain valid).
- **Selected audio stream change** invalidates `audio_selection → delivery` (including `transcription`).
- **Source media SHA-256 change** invalidates `source_validation → delivery`.

## Distinct Run States

`pipeline_runs.status` is independent from `jobs.status`:

`queued`, `running`, `waiting_for_input`, `paused`, `completed`, `failed`, `cancelled`, `interrupted`.

Duplicate active (`queued` or `running`) runs for the same target return HTTP `409 Conflict` (`PipelineConflictError`).

## CLI & API

CLI commands (`python -m app pipeline ...`): `run`, `inspect`, `resume`, `cancel`, `retry-stage`, `history`, `summary`.

API endpoints (`10` routes, bringing the app total to `90` unique method-paths with `0` duplicates):
- `POST /api/pipeline/runs`, `GET /api/pipeline/runs`
- `GET /api/pipeline/runs/{run_id}`, `GET /api/pipeline/runs/{run_id}/stages`
- `POST /api/pipeline/runs/{run_id}/resume`, `POST /api/pipeline/runs/{run_id}/cancel`, `POST /api/pipeline/runs/{run_id}/retry-stage`
- `GET /api/projects/{project_id}/processing-summary`
- `GET /api/pipeline/policies`
- `POST /api/pipeline/evaluate-vod`
