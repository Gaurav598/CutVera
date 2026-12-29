# Backup & Restore Operations Guide — CutVera (`v0.15.0`)

**Never copy an active WAL-mode `autoclipper.sqlite3` file directly via File Explorer while CutVera is running.** Always use CutVera's SQLite online backup API (`BackupRestoreService` or `python -m app db backup`).

---

## 1. What Is Included vs Excluded in a Verified Backup Bundle
Each bundle (`autoclipper_backup_<UTC>_<id>/`) created by `POST /api/hardening/backups/create` contains:
- `autoclipper.sqlite3` — consistent standalone snapshot (`DELETE` journal mode via `sqlite3.Connection.backup()`).
- `backup_manifest.json` — `app_version`, `schema_version`, UTC timestamp, `db_sha256`, `db_size_bytes`, `integrity_ok`, `fk_violations`, `includes_plaintext_secrets: false`, and DPAPI portability warning.
- `config_snapshot_no_secrets.json` — validated `AppConfig` (contains env var **names** only, **zero** secret values).
- `media_manifest.json` — metadata & SHA-256 inventory of `media_assets` (external media bytes are **not** duplicated inside DB backup bundles).

**Excluded deliberately:**
- `.env` and plaintext OAuth tokens / API keys (keep separately in an encrypted password manager or offline secret vault).
- Raw source recordings (`data/media/originals/`, `data/captures/`) — back up independently to external/NAS storage and verify SHA-256 against `media_manifest.json`.
- Regenerable caches (`data/cache/`, `data/temp/`) and downloaded model weights.

> [!WARNING]
> **Windows DPAPI Non-Portability:** OAuth tokens inside `publishing_connections` and upload URIs inside `publishing_upload_sessions` are encrypted with `win32_dpapi_v1` bound to the **current Windows user profile**. Restoring onto a different Windows user or a new PC preserves all business/client/project/history records, but **you must reconnect YouTube and Instagram OAuth**.

---

## 2. Creating & Verifying a Backup
**Via UI:** Open **Settings & Health → Compliance & Hardening → Create Verified Backup**.  
**Via API:**
```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8770/api/hardening/backups/create -ContentType "application/json" -Body '{"notes":"Pre-upgrade snapshot"}'
```
**Via CLI (DB snapshot only):**
```powershell
.\.venv\Scripts\python.exe -m app db backup "D:\Backups\autoclipper-snap.sqlite3"
```
**Verify any bundle (recomputes SHA-256, checks schema compatibility, runs `PRAGMA integrity_check` & `foreign_key_check`):**
```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8770/api/hardening/backups/verify -ContentType "application/json" -Body '{"bundle_dir":"D:\\Backups\\autoclipper_backup_..."}'
```
Tampering with a single byte of `autoclipper.sqlite3` fails `sha256_match` and blocks isolated restore.

---

## 3. Isolated Restore Drill & Production Cutover
CutVera **refuses** to overwrite the live production database automatically.

1. Run isolated restore (requires `"confirmed": true`):
   ```powershell
   Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8770/api/hardening/backups/restore-isolated -ContentType "application/json" -Body '{"bundle_dir":"D:\\Backups\\autoclipper_backup_...","isolated_target_dir":"D:\\RestoreTest\\run1","confirmed":true}'
   ```
2. Verify response reports `post_restore_integrity_ok: true`, `post_restore_fk_violations: 0`, and `production_db_modified: false`.
3. **Production cutover (manual, operator-supervised):**
   - Stop CutVera cleanly (`Ctrl+C`).
   - Move existing `data/database/autoclipper.sqlite3`, `-wal`, and `-shm` into a rollback folder (e.g., `rollback_<date>/`).
   - Copy verified `D:\RestoreTest\run1\autoclipper.sqlite3` into `data/database/autoclipper.sqlite3`.
   - Start CutVera and verify `.\.venv\Scripts\python.exe -m app doctor` passes cleanly.
   - If moved to a new Windows user/machine, re-create `.env` and reconnect YouTube/Instagram OAuth accounts.

## 4. Recommended Backup Cadence
- **Before every upgrade / schema migration:** Mandatory (already practiced for `v10→v11`, `v11→v12`, `v12→v13`, `v13→v14` in `D:\Tools\AutoClipper\tmp\`).
- **Active commercial agency use:** Daily DB backup to a separate physical/cloud-encrypted drive + weekly media archive verification.
- **Restore drill:** Run an isolated restore test at least quarterly.
