# Incident Response Runbook — CutVera (`v0.15.0`)

**Scope:** Single-operator Windows 11 workstation (`127.0.0.1:8770`).  
**Golden Rules:** Never panic-delete source recordings (`data/media/originals/`, `data/captures/`), never print or paste `.env` values or OAuth tokens into tickets/chats, and stop CutVera before manual database file swaps.

---

## 1. Suspected OAuth Token / Secret Compromise
1. **Immediate Containment:**
   - Open CutVera **Publishing → Channels / Accounts** and click **Disconnect** on the affected YouTube connection (attempts Google `oauth2/revoke` and wipes DPAPI ciphertext locally) or Instagram connection (wipes DPAPI ciphertext locally).
   - For **Google/YouTube**, revoke app access in Google Account Security → Third-party access, and rotate `YOUTUBE_OAUTH_CLIENT_SECRET` in Google Cloud Console if the client secret may have leaked.
   - For **Meta/Instagram**, remove app permission in Instagram Settings → Website Permissions, and rotate `META_APP_SECRET` in the Meta Developer App Dashboard.
   - If `.env` was exposed, rotate `OBS_PASSWORD` / `OBS_WEBSOCKET_PASSWORD` and any optional API keys immediately.
2. **Audit:** Inspect `publishing_events`, `data_deletion_requests`, and redacted `data/logs/autoclipper.jsonl` (search by timestamp/job ID, never by secret value).
3. **Recovery:** Update `.env` locally (never commit), restart CutVera, verify `python -m app doctor`, and reconnect only after rotation completes.

## 2. Accidental or Unauthorized Public Upload
1. **Immediate Action:** Change visibility to **Private** (or remove the post) directly in **YouTube Studio** or the **Instagram App**. *(CutVera deletion does NOT delete remote posts on YouTube or Instagram.)*
2. **Contain Automation:** Disable any active project `publishing_policies` row and cancel queued/pending jobs in `/publishing`.
3. **Investigate:** Check `publishing_jobs.public_publish_confirmed`, `authorization_basis_confirmed`, and `publishing_events` for the job UUID. Confirm approval status on the linked `clip_work_items` record.

## 3. Temporary Media Delivery Leak (Instagram Staging URL)
1. **Immediate Action:** Call cleanup / cancel on active Instagram staging jobs or expire rows via cleanup; if using `s3_compatible`, verify the staged object is deleted in your bucket console and rotate bucket access keys if compromised. If using `signed_https_origin`, stop your HTTPS reverse proxy until rotated.
2. **Verify:** Confirm `GET /api/publishing/media-staging/{old_token}` returns `404`/`410`.

## 4. Corrupted SQLite Database or Failed Migration
1. Stop CutVera cleanly (`Ctrl+C` or close server console; confirm port `8770` is released).
2. Preserve the broken `autoclipper.sqlite3`, `-wal`, and `-shm` files under a quarantine folder (do **not** delete immediately).
3. Follow [`BACKUP_AND_RESTORE_OPERATIONS.md`](BACKUP_AND_RESTORE_OPERATIONS.md) to verify and restore the latest known-good backup into an **isolated** directory first, inspect integrity (`PRAGMA integrity_check`, `PRAGMA foreign_key_check`), then swap manually.

## 5. Active OBS Capture Interruption or Disk-Full Condition
1. **Never kill OBS automatically** and **never invoke `StopStream`** during recovery.
2. Check free disk space on `D:` (warnings at `<20 GiB`, hard halt at `<10 GiB`). Move finished exports/archives off-disk if needed — never delete in-progress `.mkv` segments.
3. Reconcile the session via **Source Acquisition → Scan / Recover** after disk headroom returns; CutVera marks interrupted sessions `recovery_required` without altering recorded segments.

## 6. Compromised Local Windows User Account / Malware
Because `127.0.0.1` loopback services share the OS user security boundary, assume any credential decryptable via DPAPI under that Windows profile may be compromised. Disconnect the machine from the network, rotate all external OAuth/API credentials from a clean device, run OS security remediation, and restore data from an offline verified backup.

## 7. User Data Deletion / YouTube Revocation Request (7-Day SLA)
1. Open **Settings & Health → Compliance & Hardening** (or call `POST /api/hardening/youtube-lifecycle/{connection_id}/request-deletion` with `purge_immediately=true`).
2. Verify a redacted audit row appears in `data_deletion_requests` and note the explicit disclosure that **remote videos on YouTube/Instagram remain on those platforms** until removed there.
3. Confirm completion within **7 calendar days** (immediate execution by default).
