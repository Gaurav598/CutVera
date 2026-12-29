# Media Storage, Cache, Disk Guards & Retention — CutVera

**Status:** Implemented in Phase 2  
**Default Data Root:** `D:\Cutvera\data\` (configurable via `[paths].data_dir`; all managed subdirectories are validated to remain strictly inside `data_dir`).

---

## 1. Managed Directory Layout

```text
data/
├── database/
│   └── autoclipper.sqlite3    # SQLite WAL metadata ONLY (zero media blobs)
├── media/
│   └── originals/             # UUID-named imported originals (never auto-deleted)
├── cache/
│   └── analysis/              # Bounded 256 MiB LRU derived JSON metadata
├── temp/                      # CutVera-owned transient scratch files
├── logs/
│   └── autoclipper.jsonl      # Rotating secret-redacting JSONL logs
└── exports/                   # Final exported outputs (never auto-deleted)
```

- All database paths stored in `media_assets.managed_rel_path` and `analysis_cache_meta.rel_path` are **relative to `data_dir`** (forward slashes) — zero dependence on the process working directory.
- Video, audio, and large binary media are **never** stored in SQLite.

---

## 2. Local Media Ingestion Rules

Supported extensions (validated **alongside** FFprobe container/video-stream checks — extensions are never trusted alone):
`.mp4`, `.mkv`, `.mov`, `.webm`, `.m4v`, `.avi`

Pipeline steps (`python -m app media import "<path>"`):
1. Validate source path: reject empty/NUL strings, UNC/network paths (`\\server\share`, mapped remote drives), directories, symlinks, and Windows reparse points/junctions.
2. Check extension and non-zero file size.
3. Run `DiskSpaceGuard.ensure_writable(required_bytes=source_size)`.
4. Stream-compute source SHA-256 in **1 MiB** chunks (never loads full video into RAM).
5. Check duplicate content by SHA-256 in SQLite; if already imported and intact, complete the job referencing the existing `media_asset_id` without re-copying.
6. Stream-copy to `data/media/originals/<uuid>.<ext>.part` with cooperative cancellation and progress updates (`fsync` before promote).
7. Verify copied byte count and SHA-256 match the source, then atomically `os.replace` to `<uuid>.<ext>`.
8. Probe with FFprobe (`require_video=True`). If corrupt or lacking a real video stream, delete the staged managed copy immediately and fail the job.
9. Persist `media_assets` metadata row, cache FFprobe JSON in `AnalysisCache`, and mark job `completed`.
10. **Original source file is never moved, modified, or deleted.**

No HTTP endpoint accepts arbitrary local filesystem paths or URLs.

---

## 3. Bounded LRU Analysis Cache

- **Default cap:** `256 MiB` (`[cache].max_bytes = 268435456`), max single entry `16 MiB` (`[cache].max_entry_bytes = 16777216`).
- **Stores small derived JSON only** (FFprobe metadata, future analysis/transcript summaries) — never full videos.
- **Deterministic key:** `SHA-256(file_sha256 | operation | params_fingerprint | pipeline_version)`.
- **Integrity:** Each wrapper JSON embeds `cache_key` and `payload_sha256`; mismatches, truncation, size drift, or bad JSON trigger silent eviction + cache miss (never breaking the caller).
- **Eviction:** Thread-safe SQLite-tracked LRU (`last_accessed_at ASC`), atomic `.part` → `os.replace` writes.

```powershell
.\.venv\Scripts\python.exe -m app cache stats
.\.venv\Scripts\python.exe -m app cache cleanup          # dry-run (default)
.\.venv\Scripts\python.exe -m app cache cleanup --apply  # delete expired/orphan cache items
```

---

## 4. Disk-Space Protection

Configured under `[limits]`:
- **Warning (`< 20.0 GiB` free):** Reports `WARNING` status with free/required/projected space (never blocks).
- **Hard stop (`< 10.0 GiB` free or projected free `< 10.0 GiB`):** Blocks new imports and expensive FFmpeg operations cleanly (`DiskSpaceError`), preserving existing data.
- Never auto-deletes originals, exports, projects, or approved clips to free space.

---

## 5. Safe Retention & Cleanup

`RetentionManager` (`python -m app retention`) defaults to **dry-run**:
- **Eligible:** files older than `temp_retention_days` (default `3`) strictly inside `data/temp/`, and expired/orphan items inside `data/cache/analysis/`.
- **Protected (hard refusal):** `media/originals/`, `exports/`, `database/`, user source videos, approved clips, and projects.
- Refuses symlinks and Windows reparse points (`FILE_ATTRIBUTE_REPARSE_POINT`).

```powershell
.\.venv\Scripts\python.exe -m app retention          # dry-run (default)
.\.venv\Scripts\python.exe -m app retention --apply  # delete eligible temp/cache items only
```
