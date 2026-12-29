# Privacy & Data Handling Policy — Technical Implementation (`v0.15.0`)

> **Notice:** Technical engineering documentation only. Legal review is required before publishing customer-facing privacy commitments.

## Local-First Processing
All media ingestion, transcription (`faster-whisper`), VAD (`Silero`), moment detection, face tracking (`YuNet`), local visual analysis (`Ollama`), editing, rendering (`FFmpeg`), and QA execute **100% locally** on your workstation with zero mandatory cloud AI uploads.

## External Data Egress (Opt-In Only)
Data leaves the machine **only** when the operator explicitly configures and invokes:
1. **YouTube Data API v3 / Analytics API v2** (OAuth 2.0 PKCE) — metadata, videos, read-only stats/reports.
2. **Meta Instagram API with Instagram Login** — Reels `video_url`, captions, container polling, Insights.
3. **Temporary HTTPS Media Delivery** (`signed_https_origin` or `s3_compatible`) — stages *only* the explicitly approved video with short TTL and idempotent deletion.
4. **Optional OBS/YouTube Reference Metadata** (`YOUTUBE_API_KEY`) — metadata-only `videos.list`.

## Client Privacy Deletion Controls
- `GET /api/hardening/clients/{client_id}/deletion-preview` enumerates projects, media refs, deliveries, accounts, schedules, and active captures.
- `POST /api/hardening/clients/{client_id}/delete` requires `confirmed=true`, blocks if a capture session is active, deletes API snapshots/reports/notifications, disconnects OAuth credentials, scrubs client PII fields while preserving FK audit integrity, and **never** silently deletes source recordings on disk.
- Deleting local CutVera records does **not** delete already-published content on YouTube or Instagram.
