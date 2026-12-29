# Source Acquisition Layer (`app/acquisition/`, v0.8.0)

CutVera's Phase 8 acquisition layer places all source inputs behind one extensible `SourceAdapter` contract (`validate_source`, `inspect_source`, `check_availability`, `prepare_acquisition`, `start_acquisition`, `get_acquisition_status`, `request_stop`, `recover_acquisition`, `finalize_acquisition`, `get_diagnostics`) and one facade (`SourceAcquisitionService`).

## Implemented Adapters

| Adapter | Source Type(s) | Status | Key Constraints & Capabilities |
| --- | --- | --- | --- |
| `LocalFileAdapter` | `local_file` | Ready | Delegates directly to Phase 2 `MediaIngestService` (zero duplication). Rejects UNC/network/reparse paths. |
| `YouTubeReferenceAdapter` | `youtube_ref` | Metadata Only | Parses video IDs locally; optional read-only YouTube Data API v3 `videos.list` (`part=snippet,liveStreamingDetails`) via `YOUTUBE_API_KEY`. Zero scraping, zero cookies, zero downloading. |
| `DirectHttpMediaAdapter` | `direct_http` | Ready | `httpx` streaming into `.part` with `ETag`/`Last-Modified`/`Range` HTTP `206` safe resume, `416` stale restart, `401`/`403` expiry detection, `Content-Length` check, MIME validation, redirect SSRF hop checks, bounded retries/backoff + jitter. |
| `HlsDashAdapter` | `hls`, `dash` | HLS Ready / DASH Inspect Only | Clear HLS VOD/live playlist capture with `#EXT-X-MEDIA-SEQUENCE` gap tracking, `#EXT-X-DISCONTINUITY`, SHA-256 dedup, and `401`/`403` expiry stops. Rejects `#EXT-X-KEY != NONE` and DASH `ContentProtection`/DRM. Clear DASH automated capture remains disabled pending live test footage. |
| `ObsStudioAdapter` | `obs_capture` | Ready (Mock-Verified) | Zero-dependency RFC 6455 OBS WebSocket v5 client (SHA-256 auth, `GetVersion`, `GetRecordStatus`, `GetStreamStatus`, `StartRecord`/`StopRecord`, `SplitRecordFile` gated on `>= 5.5.0`) + finalized recording-directory monitor. Monitoring-only by default; never calls `StopStream`. |
| `LanSrtIngestAdapter` | `lan_srt` | Gated (Disabled Default) | Verified installed FFmpeg `9.1` supports `srt` input/output. Requires explicit `srt_enabled=true` and non-wildcard loopback/private LAN `srt_bind_host` (refuses `0.0.0.0`). Stream-copies into `segment_%06d.mkv`. |

## Segmented Capture & Authoritative SQLite Manifest

- **Default target segment duration:** `300 s` (5 min), crash-recoverable `mkv` container, isolated session directories under `data/captures/<session_id>/` (`RetentionManager` hard-protects `data/captures/`).
- **Primary source of truth:** SQLite WAL v7 (`sources`, `acquisition_sessions`, `acquisition_segments`, `acquisition_events`, `obs_profiles`, `source_authorization_audit`). Exportable JSON manifest via `GET /api/acquisition/sessions/{id}/manifest`.
- **Consolidation:** `consolidate_session_to_media()` checks codec/audio-stream compatibility, performs `DiskSpaceGuard` preflight, runs lossless `-c copy -f matroska` `ffconcat` remux into `consolidated.mkv`, hands off to `MediaIngestService`, and preserves original segment files.
- **Timeline honesty:** Tracks PTS/DTS when available plus UTC wall-clock & monotonic timings; explicitly records gaps, overlaps, resets, and missing HLS sequence entries without fabricating footage.

## Security Controls

- `url_security.py`: Permits `http`/`https` only for remote URLs; blocks `file://`, embedded credentials, disallowed ports, DNS-resolved loopback/RFC1918/link-local/cloud-metadata (`169.254.169.254`)/multicast/reserved/IPv4-mapped IPv6 addresses; revalidates every redirect hop (`follow_redirects=False`).
- `redact_url_tokens()` + `logging_setup.redact_text()` scrub signed query parameters (`token`, `sig`, `signature`, `x-amz-signature`, `hdnts`, `hdnea`, `expires`, `key`, `auth`, etc.).
- OBS WebSocket passwords live strictly in `OBS_WEBSOCKET_PASSWORD` env var or session memory — never written to SQLite or logs.
- Every non-YouTube acquisition session requires explicit client/project authorization basis + operator acknowledgement recorded in `source_authorization_audit`.

## YouTube Compliance Notice

> CutVera can inspect YouTube broadcast information, but a YouTube URL alone does not guarantee an officially supported media acquisition path. Connect OBS or import an authorized recording to process the actual video.

## Phase 9 Handoff

Phase 8 establishes and unit/mock/CDP-verifies the architecture (including a **synthetic** 8-hour `96 × 300 s` manifest simulation). Real **8-hour continuous capture soak testing**, real OBS hardware/network validation, and real authorized HLS/SRT live verification belong to **Phase 9**.
