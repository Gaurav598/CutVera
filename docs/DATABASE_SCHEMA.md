# SQLite WAL Database Schema & Migrations — CutVera

**Status:** Implemented through Phase 17 (`SCHEMA_VERSION = 14`, `85` tables)  
**Engine:** Python stdlib `sqlite3` (no PostgreSQL, Redis, or external DB server)  
**Default Path:** `data/database/autoclipper.sqlite3`

---

## 1. Durability & Concurrency Configuration

Every connection opened by `Database` (`app/storage/database.py`):
- Uses short-lived per-operation connections (never shares a connection across worker threads).
- Sets `PRAGMA foreign_keys = ON;`.
- Sets `PRAGMA busy_timeout = 5000;` (configurable via `[database].busy_timeout_ms`).
- Enables `PRAGMA journal_mode = WAL;` on initialization.
- Applies `PRAGMA synchronous = NORMAL;` (configurable to `FULL` for stricter power-loss durability).
- Runs writes inside explicit `BEGIN IMMEDIATE ... COMMIT` transactions with automatic `ROLLBACK` on exception.

---

## 2. Schema v1 (`initial_phase2_schema`)

### `media_assets`
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `TEXT` | `PRIMARY KEY` (UUID) |
| `original_filename` | `TEXT` | `NOT NULL` (metadata only; never used as disk path) |
| `managed_rel_path` | `TEXT` | `NOT NULL UNIQUE` (relative to `data_dir`, forward slashes) |
| `file_size_bytes` | `INTEGER` | `NOT NULL CHECK (>= 0)` |
| `sha256` | `TEXT` | `NOT NULL UNIQUE CHECK (length = 64)` (duplicate detection) |
| `container_format` | `TEXT` | `NOT NULL` |
| `duration_sec` | `REAL` | Nullable, `>= 0` |
| `width`, `height` | `INTEGER` | Nullable, `> 0` |
| `frame_rate_num`, `frame_rate_den` | `INTEGER` | Exact rational numerator/denominator (never rounded) |
| `frame_rate_raw`, `avg_frame_rate_raw` | `TEXT` | e.g., `"30000/1001"` |
| `is_vfr_suspected` | `INTEGER` | `0` or `1` (`r_frame_rate != avg_frame_rate`) |
| `video_codec`, `pixel_format` | `TEXT` | `NOT NULL` |
| `video_stream_count`, `audio_stream_count` | `INTEGER` | `>= 0` |
| `audio_streams_json` | `TEXT` | JSON array of `{index, codec, sample_rate, channels, duration_sec}` |
| `probe_status` | `TEXT` | Default `'probed'` |
| `created_at` | `TEXT` | UTC ISO-8601 |

### `jobs`
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `TEXT` | `PRIMARY KEY` (UUID) |
| `media_asset_id` | `TEXT` | Nullable FK → `media_assets(id)` `ON DELETE SET NULL` |
| `job_type` | `TEXT` | e.g., `media_import` |
| `status` | `TEXT` | `CHECK` restricted to the 10 valid lifecycle states |
| `progress` | `REAL` | `CHECK (0.0 <= progress <= 100.0)` |
| `created_at`, `updated_at` | `TEXT` | UTC ISO-8601 |
| `retry_count`, `max_retry_count` | `INTEGER` | `CHECK (retry_count >= 0 AND retry_count <= max_retry_count)` |
| `error_code`, `error_message` | `TEXT` | Nullable; `error_message` redacted before persistence |
| `idempotency_key` | `TEXT` | Nullable `UNIQUE` |
| `metadata_json` | `TEXT` | Redacted structured JSON |

### `job_events`
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` |
| `job_id` | `TEXT` | `NOT NULL` FK → `jobs(id)` `ON DELETE CASCADE` |
| `timestamp` | `TEXT` | UTC ISO-8601 |
| `previous_state`, `next_state` | `TEXT` | Transition audit trail |
| `event_type` | `TEXT` | e.g., `job_created`, `copy_started`, `recovery_interrupted` |
| `metadata_json` | `TEXT` | Redacted structured JSON |

### `analysis_cache_meta`
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `cache_key` | `TEXT` | `PRIMARY KEY CHECK (length = 64)` |
| `operation`, `file_sha256`, `params_fingerprint`, `pipeline_version` | `TEXT` | `NOT NULL` |
| `rel_path` | `TEXT` | `NOT NULL UNIQUE` (relative to `data_dir`) |
| `size_bytes` | `INTEGER` | `NOT NULL CHECK (>= 0)` |
| `created_at`, `last_accessed_at` | `TEXT` | UTC ISO-8601 (LRU index on `last_accessed_at ASC`) |

Indexes: `idx_media_assets_created_at`, `idx_jobs_status`, `idx_jobs_created_at`, `idx_jobs_media_asset_id`, `idx_job_events_job_id_id`, `idx_cache_lru`, `idx_cache_file_op`.

---

## 3. Migrations, Integrity & Safe Backups

- **Versioning:** Tracked via `PRAGMA user_version`. Each migration runs inside a single `BEGIN IMMEDIATE ... COMMIT` transaction and rolls back on failure. Re-running `initialize()` on an already-migrated DB is idempotent.
- **Integrity:** `PRAGMA integrity_check;` + `PRAGMA foreign_key_check;`.
- **Online Backup:** Uses `sqlite3.Connection.backup()` writing to `.part`, converting backup journal mode to standalone `DELETE` for portability, then atomically `os.replace` to destination. **Never copy an active WAL `.sqlite3` file directly.**

```powershell
.\.venv\Scripts\python.exe -m app db status
.\.venv\Scripts\python.exe -m app db migrations
.\.venv\Scripts\python.exe -m app db check
.\.venv\Scripts\python.exe -m app db backup "D:\Backups\autoclipper-snap.sqlite3"
```

---

## 4. Schema v2 (`phase3_transcription_schema`)

Added in Phase 3 (see [`TRANSCRIPT_SCHEMA.md`](TRANSCRIPT_SCHEMA.md) for full fields): `transcriptions`, `transcription_chunks`, `transcript_segments`, `transcript_words`, `vad_regions`, `transcription_attempts`.

---

## 5. Schema v3 (`phase4_detection_schema`)

Additive Phase 4 migration (preserves v1 and v2 tables/rows completely; live `v2 -> v3` upgrade verified):

| Table | Purpose | Key Constraints / Indexes |
| --- | --- | --- |
| `event_rule_packs` | Versioned rule-pack JSON & SHA-256 | `UNIQUE(pack_id, version)` |
| `detection_runs` | Append-only detection run provenance & fingerprints | Never overwrites historical runs; records `config_fingerprint`, `transcript_fingerprint`, `media_sha256`, `audio_track_kind`, AI metadata |
| `candidate_evidence` | Verifiable L1 evidence + non-authoritative L2 annotations | `CHECK (layer IN ('raw_observation', 'derived_feature', 'ai_interpretation'))` — forbids storing editorial recommendations as evidence |
| `candidate_moments` | Proposed windows, requested vs resolved snap bounds, scores | Stores `requested_start_sec`/`end_sec`, `start_sec`/`end_sec`, `snap_*_review_required`, `merge_info_json`, `ai_advisory_json` |
| `candidate_score_breakdowns` | Detailed 6-dimension breakdown, penalties & disclaimer | `candidate_id` PK FK CASCADE |
| `candidate_review_events` | Audit trail for candidate creation/review actions | `candidate_id` FK CASCADE |
| `detection_evaluations` | Saved temporal evaluation metrics & synthetic/real provenance | Stores `is_synthetic`, `fixture_provenance`, `metrics_json`, `details_json` |

Indexes added in v3: `idx_detection_runs_media`, `idx_detection_runs_tx`, `idx_candidate_evidence_run`, `idx_candidate_moments_run`, `idx_candidate_moments_media`, `idx_candidate_review_events_cand`, `idx_detection_evals_dataset`.

---

## 6. Schema v4 (`phase5_rendering_schema`)

Additive Phase 5 migration (preserves v1–v3 tables/rows completely; live `v3 -> v4` upgrade verified):

| Table | Purpose | Key Constraints / Indexes |
| --- | --- | --- |
| `brand_profiles` | Versioned client brand kits (2 fictional examples seeded) | `UNIQUE(brand_id, version)`, `length(sha256) = 64` |
| `export_profiles` | Versioned vertical export presets (5 defaults seeded) | `UNIQUE(profile_id, version)`, `fps IN (24,25,30,50,60)` |
| `face_analysis_runs` | YuNet ONNX CPU detection runs & scene cuts | FK → `media_assets(id)` CASCADE |
| `face_tracks` | Temporal face tracks & normalized sample boxes | `UNIQUE(face_analysis_run_id, track_index)` |
| `render_specs` | Immutable render configuration & fingerprint | FKs to media/candidate/detection/transcript; brand & export version IDs |
| `render_revisions` | Append-only render attempts, paths, loudness & approval | `UNIQUE(render_spec_id, revision_number)`, status `CHECK`, approved revisions protected |
| `render_qa_reports` | Technical + visual `RenderQAReport` JSON per revision | `UNIQUE(render_revision_id)`, `overall_status IN ('PASS','WARNING','REVIEW_REQUIRED','FAILED')` |

Indexes added in v4: `idx_brand_profiles_bid`, `idx_export_profiles_pid`, `idx_face_runs_media`, `idx_render_specs_media`, `idx_render_specs_cand`, `idx_render_revisions_spec`, `idx_render_revisions_status`.

---

## 7. Schema v5 (`phase6_workspace_schema`)

Additive Phase 6 migration (preserves v1–v4 tables/rows completely; `v4 -> v5` upgrade tested):

| Table | Purpose | Key Constraints |
| --- | --- | --- |
| `clients` | Local client roster & brand/export defaults | `status IN ('active','archived')` |
| `client_notes` | Local offline client feedback log | FK → `clients(id)` CASCADE |
| `client_brand_assignments` | Versioned client brand history | FK → `clients(id)` CASCADE |
| `projects` | Client projects, targets, deadlines, fee records | 12-state `CHECK`, FK → `clients(id)` RESTRICT |
| `project_media` | Project ↔ media links | `PRIMARY KEY(project_id, media_asset_id)` |
| `clip_work_items` | Review/edit/approval lifecycle items | 10-state `CHECK`, FKs to project/client/media/candidate/render |
| `clip_edit_drafts` | Autosaved non-destructive edit state | `UNIQUE(work_item_id)` |
| `caption_overrides` | Per-word display/hide overrides | `UNIQUE(work_item_id, transcript_word_id)` — canonical transcript untouched |
| `crop_keyframes` | Normalized `[0..1]` manual crop keyframes | `UNIQUE(work_item_id, timestamp_sec)` |
| `review_events` | Immutable workflow audit trail | `entity_type IN ('project','clip_work_item','render_revision','delivery')` |
| `delivery_packages` | Immutable local delivery manifests & ZIP refs | `UNIQUE(project_id, package_number)` |
| `delivery_items` | Delivered clip SHA-256 & brand/export version ledger | FK → `delivery_packages(id)` CASCADE |
| `upload_sessions` | Resumable chunked browser upload state | 6-state `CHECK`, TTL expiry |

---

## 8. Schema v6 (`phase7_pipeline_schema`)

Additive Phase 7 migration (`44` tables total; preserves v1–v5 rows completely; `v5 -> v6` upgrade tested & applied to prod DB):

| Table | Purpose | Key Constraints |
| --- | --- | --- |
| `processing_policies` | Versioned immutable per-run policy snapshots | `UNIQUE(policy_key, version)`, `length(sha256) = 64` |
| `pipeline_runs` | End-to-end 10-stage DAG run state & lineage | 8-state `CHECK`, `progress` in `[0, 100]` |
| `pipeline_stage_runs` | Per-stage attempt history, duration & artifact refs | 8-state `CHECK`, FK → `pipeline_runs(id)` CASCADE |
| `pipeline_checkpoints` | Verified resume checkpoints per stage/media | `UNIQUE(pipeline_run_id, media_asset_id, stage_name)` |
| `pipeline_run_media` | Per-media batch execution & failure isolation | `UNIQUE(pipeline_run_id, media_asset_id)` |
| `pipeline_errors` | Redacted pipeline error ledger | FK → `pipeline_runs(id)` CASCADE |
| `project_processing_summaries` | Real persisted per-project KPI cache | `PRIMARY KEY(project_id)` CASCADE |

---

## 9. Schema v7 (`phase8_source_acquisition_schema`)

Additive Phase 8 migration (`50` tables total; preserves v1–v6 rows completely; `v6 -> v7` upgrade tested & applied to prod DB):

| Table | Purpose | Key Constraints |
| --- | --- | --- |
| `sources` | Canonical source references & metadata | 7 `source_type` CHECK values, `authorization_basis` CHECK |
| `acquisition_sessions` | Segmented capture sessions & manifest header | 12-state `status` CHECK, 5-topology CHECK |
| `acquisition_segments` | Per-segment manifest rows, PTS/UTC/monotonic, SHA-256 | `UNIQUE(session_id, sequence_number)`, 6-state CHECK |
| `acquisition_events` | Immutable timeline/interruption/recovery audit | FK → `acquisition_sessions(id)` CASCADE |
| `obs_profiles` | Non-secret OBS WS v5 & folder/SRT settings | Zero password columns stored |
| `source_authorization_audit` | Operator authorization provenance declarations | FK → `sources(id)` CASCADE |

---

## 10. Schema v8 (`phase10_evaluation_schema`)

Additive Phase 10 migration (`60` tables total; preserves v1–v7 rows completely; `v7 -> v8` upgrade tested & applied to prod DB):

| Table | Purpose | Key Constraints |
| --- | --- | --- |
| `eval_datasets` | Versioned evaluation datasets & lifecycle state | `UNIQUE(dataset_key, version)`, 6-state CHECK, 5 `script_profile` values |
| `eval_dataset_media` | Non-destructive media membership refs | `PRIMARY KEY(dataset_id, media_asset_id)`, `length(source_sha256) = 64` |
| `eval_gold_annotations` | Human ground-truth moments & expected clip windows | `end_sec > start_sec`, 5 `importance_label` values, `supersedes_id` |
| `eval_annotation_history` | Immutable edit/supersede audit log | 4-action CHECK, FK → `eval_gold_annotations(id)` CASCADE |
| `eval_candidate_reviews` | Blinded/unblinded human reviews + snapshots | `UNIQUE(dataset_id, candidate_id, reviewer_name)`, 4-decision CHECK |
| `eval_rubric_ratings` | Independent 1–5/N/A rubric ratings (no weighted total) | `UNIQUE(candidate_review_id, dimension_group, dimension_key)`, `rating` in `[1, 5]` |
| `eval_transcript_corrections` | Human ASR corrections preserving raw transcript | FK → `transcriptions(id)` RESTRICT |
| `eval_benchmark_runs` | Immutable reproducible benchmark runs & hashes | `is_synthetic` flag, full config/hardware/metrics JSON snapshots |
| `eval_profiles` | Seeded 7 content-type evaluation profiles | `UNIQUE(content_type)` |
| `model_registry_audit` | Authoritative upstream license & local presence audit | `UNIQUE(model_name)`, verified SPDX & commercial/redistribution enums |

---

## 11. Schema v9 (`phase11_vision_intelligence_schema`)

Additive Phase 11 migration (`65` tables total; preserves v1–v8 rows completely; `v8 -> v9` upgrade tested & applied to prod DB):

| Table | Purpose | Key Constraints |
| --- | --- | --- |
| `visual_analysis_runs` | Per-candidate visual run metadata, model digest, verification, recommendation, timings & VRAM/RAM | 6-state `status`, 4-state `verification_status`, 5-state `recommendation`, `is_synthetic` |
| `visual_sampled_frames` | Exact timestamped JPEG frame audit records & SHA-256 | `UNIQUE(run_id, frame_index)`, `length(sha256) = 64`, `cleaned_up` |
| `visual_evidence_claims` | Epistemic claims citing verified frame IDs & timestamps | 4-value `epistemic_layer` CHECK, `verified_refs` |
| `model_comparison_runs` | Controlled side-by-side vision/text comparison (`qwen3-vl:4b` vs `qwen3.5:4b`, `nanbeige` vs `ornith`) | `comparison_kind` CHECK, `identical_inputs_verified`, `is_synthetic` |
| `transcript_embeddings` | `nomic-embed-text:latest` vectors for advisory semantic retrieval | `UNIQUE(source_kind, source_id, model_name)`, `length(text_sha256) = 64` |

---

## 12. Schema v10 (`phase13_editing_edl_schema`)

Additive Phase 13 migration (`65` tables unchanged; preserves 100% of v1–v9 rows; `v9 -> v10` tested & applied live after online backup):

- `clip_edit_drafts`: added `edl_version TEXT NOT NULL DEFAULT '1.0'`, `edl_json TEXT NOT NULL DEFAULT '{}'`
- `render_specs`: added `edl_version TEXT NOT NULL DEFAULT '1.0'`, `edl_json TEXT NOT NULL DEFAULT '{}'`

---

## 13. Schema v11 (`phase14_youtube_publishing_schema`)

Additive Phase 14 migration (`72` tables total; preserves 100% of v1–v10 rows; `v10 -> v11` tested & applied live after online backup `backup_pre_v11.sqlite3`):

| Table | Purpose | Key Constraints |
| --- | --- | --- |
| `publishing_connections` | OAuth provider connections w/ DPAPI-encrypted token bundle (`token_ciphertext_b64` strictly omitted from public APIs) | `cipher_scheme`, `status` CHECK, FK → `clients(id)` SET NULL |
| `publishing_channels` | Multi-channel records per account, local alias, default flag, cross-client isolation, cached stats | `UNIQUE(provider, external_channel_id)`, FK → `publishing_connections(id)` CASCADE |
| `publishing_metadata_templates` | Reusable Unicode/Hindi/emoji metadata templates | FK → `clients(id)` SET NULL |
| `publishing_jobs` | Durable publishing queue, idempotency key, metadata JSON, validation snapshot, progress/speed/ETA, UTC schedule | `UNIQUE(idempotency_key)`, 9-state `status` CHECK, `privacy_status` CHECK |
| `publishing_upload_sessions` | DPAPI-encrypted resumable upload URI + chunk byte offset for crash recovery & reconciliation | `UNIQUE(publishing_job_id)`, FK → `publishing_jobs(id)` CASCADE |
| `publishing_events` | Immutable audit log for OAuth, channel, upload, error & privacy events | Indexed `(entity_type, entity_id)` |
| `publishing_policies` | Per-project human-approval-gated automation policy (always defaults to `private`, never bypasses approval) | `UNIQUE(project_id)`, FK → `projects(id)` CASCADE |

---

## 14. Schema v12 (`phase15_instagram_publishing_schema`)

Additive/provider-widening Phase 15 migration (`75` tables total; safe `PRAGMA foreign_keys = OFF` recreation of 5 provider-generic publishing tables preserving 100% of YouTube rows + `PRAGMA foreign_key_check` verification; live backup `backup_pre_v12.sqlite3`):

- Widened `provider IN ('youtube', 'instagram')` across `publishing_connections`, `publishing_channels`, `publishing_metadata_templates`, `publishing_jobs`.
- Added `auth_mode` on `publishing_connections` & `publishing_channels`, and `account_type` on `publishing_channels`.
- Widened `publishing_jobs.status` with Instagram Reels stages (`validating_media`, `preparing_media_delivery`, `creating_container`, `processing_container`, `ready_to_publish`, `awaiting_approval`, `publishing`, `expired`).
- Widened `publishing_events.entity_type` with `'container'` and `'media_delivery'`.
- Added 3 tables: `publishing_account_capabilities`, `temporary_media_deliveries` (`signed_token_hash` only — never raw bearer tokens), and `instagram_media_containers` (durable container ID, status, poll count, published media ID, permalink).

---

## 15. Schema v13 (`phase16_unified_operations_analytics_schema`)

Additive Phase 16 migration (`81` tables total; preserves 100% of v1–v12 rows; live backup `backup_pre_v13.sqlite3`):

| Table | Purpose | Key Constraints |
| --- | --- | --- |
| `publishing_campaigns` | Cross-platform distribution intent header (1 approved clip → N destinations) | 8-state rollup `status` incl. `partially_published` |
| `publishing_campaign_destinations` | Per-destination metadata override, schedule, scheduling mode & state | FK → `publishing_campaigns(id)` CASCADE, `publishing_channels(id)` RESTRICT |
| `analytics_sync_runs` | Audit log for YouTube/Instagram analytics sync jobs | `status` CHECK (`completed`, `partial`, `failed`, `permission_missing`, `rate_limited`) |
| `analytics_snapshots` | Append-only native metric snapshots (nullable `metric_value`, freshness, API version) | `availability_status` CHECK (`available`, `unavailable`, `permission_missing`, `unsupported`) |
| `client_report_records` | Client-isolated persisted reporting snapshots & limitation notes | FK → `clients(id)` CASCADE |
| `user_notifications` | Persistent local in-app operational alerts w/ read/unread state | `severity` CHECK (`info`, `success`, `warning`, `error`) |

---

## 16. Schema v14 (`phase17_hardening_compliance_schema`)

Additive Phase 17 migration (`85` tables total; preserves 100% of v1–v13 rows; live backup `backup_pre_v14.sqlite3`):

| Table | Purpose | Key Constraints |
| --- | --- | --- |
| `youtube_api_data_lifecycle` | YouTube API Section III.E 30-day refresh/purge & 7-day deletion SLA tracker | `UNIQUE(connection_id, remote_resource_id, data_category)`, 4 `data_category` & 4 `deletion_status` CHECK values |
| `analytics_sync_policies` | Opt-in per-account quota/backoff analytics sync settings (`enabled=0` default) | `account_id` PK FK → `publishing_channels(id)` CASCADE, `interval_minutes` in `[60, 43200]` |
| `data_deletion_requests` | Redacted compliance audit log for YouTube/client/media deletion requests | `scope_type` CHECK (`youtube_connection`, `client`, `media_asset`), 4-state `status` CHECK |
| `backup_audit_log` | Immutable online backup verification ledger | `length(db_sha256) = 64`, `CHECK (includes_plaintext_secrets = 0)`, `status` CHECK (`verified`, `failed`) |
