# Operations Runbook — CutVera (`v0.15.0`)

Day-to-day operational checklist for running CutVera on a single commercial clipping workstation.

## 1. Starting & Stopping Cleanly
- **Start:** Double-click `start-clipper.bat` (or run `.\.venv\Scripts\python.exe -m app serve` from `D:\Cutvera\`).
- **Pre-flight Health:** `.\.venv\Scripts\python.exe -m app doctor` (verify `v0.15.0`, schema `v14`, FFmpeg `9.1`, disk headroom, and zero critical errors).
- **Dashboard:** `http://127.0.0.1:8770`. Never expose port `8770` to LAN/Internet.
- **Stop:** Press `Ctrl+C` in the server terminal so in-flight SQLite transactions finish and WAL checkpoints cleanly.

## 2. Routine Operational Checks
- **Settings & Health → Compliance & Hardening:** Inspect live zero-secret diagnostics (`system_health`, `processing_health`, `integration_health`, `recovery_health`).
- **Disk Space:** Maintain ≥ `20 GiB` free on `D:` (hard halt at `<10 GiB`). Run **Retention** dry-run preview before pruning caches/temp files; `media/originals/`, `captures/`, `exports/`, and `database/` are permanently protected.
- **Publishing Recovery:** Check `recovery_health.incomplete_uploads` and `expired_instagram_containers`. Resumable YouTube uploads reconcile offsets before sending bytes; expired Instagram containers require creating a fresh container (never auto-republished without human confirmation).
- **YouTube Data Lifecycle:** Periodically click **Run 30d/7d Lifecycle Cleanup** (or automate `POST /api/hardening/youtube-lifecycle/run-cleanup` locally). Re-verify authorized YouTube connections at least every 30 days; `non_authorized_public` records >30 days are purged automatically.
- **Analytics Sync Policies:** Default is **disabled**. Enable per account only when quota budget and OAuth scopes (`yt-analytics.readonly` for YT Analytics v2) are verified; minimum interval is `60 min`.

## 3. Upgrade Procedure
1. Create a verified backup via **Create Verified Backup** (or `python -m app db backup`).
2. Stop CutVera.
3. Apply application update and install pinned Python deps inside `.venv` (`pip install -r requirements.txt` — verify `tzdata` is installed).
4. Run `.\.venv\Scripts\python.exe -m app doctor` (applies additive SQLite migrations atomically).
5. Spot-check existing clients, media library, and publishing accounts before resuming active captures.

## 4. Common Failure Triage
| Symptom | Likely Cause | Action |
| --- | --- | --- |
| `MEDIA_DELIVERY_NOT_CONFIGURED` on Instagram Reels | `media_delivery_mode="disabled"` | Configure `signed_https_origin` or `s3_compatible` in `config.toml` + `.env` |
| `Nonexistent local time during DST spring-forward` | Scheduled wall time falls in DST gap | Shift scheduled time by +1 hour or supply explicit UTC offset |
| `403` calling `ornith-1.5:9b` | Model status `NEEDS_REVIEW` | Keep blocked for commercial use; use `qwen3.5:4b` / `qwen3-vl:4b` / `nanbeige` |
| `Cannot delete client while an active capture session is running` | OBS/SRT/HLS capture active | Stop capture cleanly in `/acquire` first, then retry deletion preview |
| `recovery_required` sessions after restart | Sudden power loss or crash | Open `/acquire`, reconcile segments, and verify FFprobe/SHA-256 manifest |
