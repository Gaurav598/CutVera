# Pipeline Recovery & Checkpointing

Long VOD runs may be interrupted by crashes, power loss, manual cancellation, or changed configuration. CutVera protects work with verified stage checkpoints and startup recovery.

## Checkpoint Verification Rules

`verify_checkpoint_valid()` (`app/pipeline/checkpoints.py`) never trusts a database row alone:

| Stage | Verification Performed |
| --- | --- |
| `source_validation` | Contained path check, file exists on disk, live SHA-256 matches `source_media_sha256` |
| `audio_selection` | Non-null `stream_index` recorded |
| `transcription` | `transcriptions` row exists with status `completed`, `review_required`, or `approved` |
| `moment_detection` | `detection_runs` row exists with status `completed` |
| `candidate_preparation` | `work_item_ids` present |
| `edit_render_prep` | `prepared_work_item_ids` present |
| `rendering` | Every `render_revisions` row exists AND its contained MP4 output file exists on disk |
| `qa` | Every `render_qa_reports` row exists |
| `delivery` | `delivery_packages` row exists |

All checkpoints additionally require `verified = 1` AND an exact match against the current stage dependency fingerprint.

## Startup Recovery

When `create_app()` initializes, `recover_interrupted_pipeline_runs()`:
1. Finds every `pipeline_runs` row stuck in `queued` or `running`.
2. Evaluates checkpoints in DAG order (`A → J`) to find `last_verified_stage` and `next_safe_stage`.
3. Marks in-flight `pipeline_stage_runs` as `cancelled` (`process_interrupted`) and in-flight `pipeline_run_media` rows as `interrupted`.
4. Marks the parent run `interrupted` with `recovery_meta` persisted and a user-facing prompt to resume explicitly.

It never blindly restarts GPU-heavy work on boot.

## Retrying & Cancelling

- **Retry Stage (`retry_stage` / `POST /api/pipeline/runs/{id}/retry-stage`):** Clears checkpoints ONLY for the target stage and its downstream dependents (`STAGE_DEPENDENTS`), preserving upstream verified stages (for example, retrying `moment_detection` never reruns Whisper).
- **Cancellation (`cancel_run` / `POST /api/pipeline/runs/{id}/cancel`):** Signals a per-run cooperative `threading.Event` checked between stages and inside FFmpeg/Whisper calls, then records `cancelled`.
- **Deleted or Tampered Source:** Deleting a managed source file fails Stage A with `source_deleted`; replacing bytes fails checkpoint verification with `source_hash_changed` and Stage A with `source_hash_mismatch`.

## Redaction

All stage and pipeline error messages written to `pipeline_runs`, `pipeline_stage_runs`, `pipeline_run_media`, and `pipeline_errors` pass through `redact_text()` / `redact_value()`.
