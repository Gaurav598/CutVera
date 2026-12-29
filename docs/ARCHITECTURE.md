# System Architecture — CutVera

**Status:** Phase 7 Implemented (`v0.7.0` — Full Local Backend + SQLite WAL v6 (`44` tables) + Built React/TypeScript/Vite Workstation served same-origin by FastAPI on `127.0.0.1:8770`, CSRF + Strict CSP, Chunked Resumable Uploads, HTTP `206` Range Preview, Client/Project Workspaces, Non-Destructive Clip Editor, Approval & Delivery Packaging, Business Reports + **10-Stage Resumable Recorded-Video Pipeline (`app/pipeline/`)** with surgical invalidation, batch isolation, `90` unique routes; Phase 8+ planned)  
**Architecture Style:** **Local-First Modular Desktop Monolith** (single Python backend + static React/TypeScript UI served strictly on `127.0.0.1:8770`).  
**Design Principles:** Clear domain boundaries, zero unnecessary microservices (no Docker, Redis, Postgres, or cloud lock-in), recorded-video and live-stream ingestion isolated at the edge, durable SQLite job state, strict GPU/RAM mutual exclusion, explicit human-in-the-loop publishing.

---

## 1. High-Level Component Diagram

```mermaid
flowchart TD
    subgraph UI["A. Desktop / Local Web UI (127.0.0.1:8770)"]
        SPA["React + TypeScript SPA (built static assets)"]
    end

    subgraph API["B. Local Backend API (FastAPI)"]
        REST["REST Endpoints + Auth/CSRF Token"]
        SSE["SSE Event Stream (Job Progress, Live Meters)"]
        MEDIA["Allowlisted Byte-Range Media Server (HTTP 206)"]
    end

    subgraph INGEST["Ingestion Layer (Isolated Edges)"]
        VOD["E. Recorded-Video Pipeline (Local File + Optional yt-dlp)"]
        OBS["G. OBS WebSocket v5 Adapter (Replay Buffer + ROI + Meters)"]
        CHAT["Live Chat Collector (Read-Only YT/Twitch)"]
        LIVE["F. Live-Stream Orchestrator (Triggers + Pre/Post Buffer)"]
    end

    ENV["Canonical MediaEnvelope Contract"]

    subgraph CORE["Shared Downstream Processing Core (GPU-Leased Worker)"]
        PROC["D. Video/Audio Processing (FFmpeg Probe, Track 1/2 Split, Proxy)"]
        ASR["H. Transcription & Alignment (faster-whisper + Silero VAD)"]
        DETECT["I. Moment Detection & Ranking (L1 Deterministic + L2 Optional AI)"]
        REFRAME["J. Face Tracking & Reframing (YuNet + OBS ROI + Layout Engine)"]
        CAPT["K. Caption Engine (ASS/libass, Hinglish, Swear Mask)"]
        RENDER["L. FFmpeg Render Engine (NVENC/x264, -14 LUFS)"]
    end

    subgraph DATA["State & Storage"]
        DB["M. SQLite (WAL Mode): Projects, Jobs, Checkpoints, Clips, Logs"]
        FS["N. Local Media Storage (D:/.../data): raw, proxies, renders, cache"]
    end

    PUB["P. Export & Publishing Adapters (Disabled Default; Private-Only OAuth)"]
    DIAG["Q. Diagnostics & Observability (doctor, Structured Logs, GPU/Disk Guards)"]

    SPA <--> REST
    SPA <-- SSE
    SPA <-- MEDIA
    REST --> VOD
    REST --> LIVE
    OBS --> LIVE
    CHAT --> LIVE
    VOD --> ENV
    LIVE --> ENV
    ENV --> PROC --> ASR --> DETECT --> REFRAME --> CAPT --> RENDER
    CORE <--> DB
    CORE <--> FS
    MEDIA --> FS
    REST --> PUB
    DIAG -.monitors.-> CORE
    DIAG -.monitors.-> OBS
    DIAG -.monitors.-> FS
```

---

## 2. Domain-by-Domain Specification (A–Q)

### A. Desktop Shell and User Experience
- **Responsibility:** One-click local launcher (`start-clipper.bat`), browser-opened dashboard (`http://127.0.0.1:8770`) with OBS/mic/chat status lamps, live hype meter, clip gallery with explainable score cards, trim/caption editor, doctor panel, and settings view. Optional Electron/Tauri shell deferred until native tray/hotkey integration is truly needed.
- **Interfaces:** HTTP JSON REST, SSE (`/api/events`), allowlisted media streaming (`/api/media/{media_id}`).
- **Data Contracts:** `UiSnapshot`, `ClipCardView`, `LiveStatusEvent`, `EditorPatch`.
- **Dependencies:** Built React + TypeScript + Vite static bundle served directly by FastAPI (no Node required at runtime).
- **Failure Handling:** Offline/disconnected SSE banner with exponential reconnect; optimistic edits reverted on API validation error; clear Hinglish/English error messages.
- **Test Strategy:** Component unit tests (Vitest) + Playwright smoke tests against mocked API and synthetic fixtures.

### B. Local Backend / API
- **Responsibility:** Exposes localhost-only (`127.0.0.1`) HTTP endpoints, enforces session token/CSRF header, validates request schemas, streams job progress via SSE, serves byte-range media.
- **Interfaces:** FastAPI routers (`/api/health`, `/api/doctor`, `/api/projects`, `/api/jobs`, `/api/clips`, `/api/live`, `/api/exports`, `/api/settings`).
- **Data Contracts:** Strict Pydantic v2 models (`reject extra fields` on mutations, bounded string/array lengths).
- **Dependencies:** FastAPI, Uvicorn, Pydantic v2.
- **Failure Handling:** Global exception handler returning structured error codes (no stack traces or secrets leaked to client); request timeouts; graceful shutdown signaling worker.
- **Test Strategy:** `pytest` + `httpx.AsyncClient` contract tests, CSRF/Host-header/traversal rejection tests.

### C. Media Ingestion and Source Validation
- **Responsibility:** Validate local paths (canonicalize, verify inside allowed directories or user-picked grant, reject traversal/symlink escapes), probe codec/duration/audio-tracks via `ffprobe`, verify disk headroom, and optionally validate remote URLs before passing to `yt-dlp`.
- **Interfaces:** `validate_local_source(path) -> SourceInfo`, `probe_media(path) -> MediaProbe`, `validate_remote_url(url) -> SafeUrl`.
- **Data Contracts:** `SourceInfo` (`id`, `path`, `sha256_head_tail`, `size_bytes`, `duration_sec`, `video_stream`, `audio_streams[]`, `has_isolated_mic_track`, `is_test`).
- **Dependencies:** `ffprobe`, Python `pathlib`/`ipaddress`.
- **Failure Handling:** Reject corrupt/truncated/0-byte/unsupported files with actionable reason codes; fail fast if free disk < configured threshold.
- **Test Strategy:** Unit tests with synthetic valid/corrupt/zero-byte/symlink/traversal/private-IP fixtures.

### D. Video / Audio Processing
- **Responsibility:** Common media transforms: extract 16 kHz mono PCM/WAV (preferring isolated mic track when present), compute RMS dB envelope, sample downscaled greyscale frames for HUD/motion detection, generate low-res preview proxies.
- **Interfaces:** `extract_audio(src, track_idx, out_wav)`, `compute_rms_envelope(wav, hop_sec)`, `sample_frames(src, timestamps, max_w)`, `detect_motion_changes(frames)`.
- **Data Contracts:** `AudioEnvelope` (`hop_sec`, `db_values[]`, `sample_rate`), `FrameSample`, `MotionEvent[]`.
- **Dependencies:** FFmpeg/FFprobe argument arrays, NumPy, optional OpenCV.
- **Failure Handling:** Bounded per-call subprocess timeouts; partial outputs written to `.part` files and atomically renamed on success; errors never cached.
- **Test Strategy:** Synthetic FFmpeg-generated tone/color-bar/silence video fixtures asserting duration, dB peaks, and track selection.

### E. Recorded-Video Pipeline
- **Responsibility:** Accepts a local file (or explicitly enabled `yt-dlp` VOD URL), creates a `Project`, runs full-file audio/VAD/transcription, triggers shared moment detection over the complete timeline, queues selected clips for reframing/captioning/rendering.
- **Interfaces:** `RecordedPipeline.submit(source, options) -> JobId`.
- **Data Contracts:** `RecordedIngestRequest`, `MediaEnvelope` (`mode="recorded"`).
- **Dependencies:** Domains C, D, H–N.
- **Failure Handling:** Checkpointed per stage (`probed` → `audio_extracted` → `transcribed` → `candidates_scored` → `rendered`); restart resumes from last completed checkpoint without re-decoding.
- **Test Strategy:** End-to-end test on 60–180 s synthetic video with speech tone + visual flash cues.

### F. Live-Stream Pipeline
- **Responsibility:** Continuously monitors live signal streams (OBS mic meters, read-only chat collector, manual hotkey events), applies configurable adaptive trigger rules (rolling speaking baseline, chat median multiplier, hype-word density, warm-up, lag offset, cooldown merge), requests Replay Buffer saves, slices `[moment - pre_event, moment + post_event]` into a `MediaEnvelope`, and submits downstream jobs.
- **Interfaces:** `LiveOrchestrator.start(config)`, `stop()`, `manual_clip_now(seconds)`, `on_signal(SignalEvent)`.
- **Data Contracts:** `SignalEvent` (`ts`, `kind: shout|chat_spike|hype_words|hotkey`, `metrics`, `confidence`), `MergedMoment`, `MediaEnvelope` (`mode="live"`).
- **Dependencies:** Domains G, Chat collector, D, M, N.
- **Failure Handling:** Game audio alone never triggers clips; Replay Buffer save race protected by unique filename watcher + wait timeout; live ingestion never blocks waiting for Whisper/LLM/render; backpressure drops excess low-priority signals before starving OBS.
- **Test Strategy:** Deterministic replay simulator feeding timestamped synthetic mic/chat/hotkey streams to verify merge windows, warm-up ignoring, and lag compensation.

### G. OBS Integration
- **Responsibility:** Isolated `obsws-python` WebSocket v5 client (`port 4455`, password strictly from `.env`). Reads `InputVolumeMeters`, queries facecam scene-item bounds `[x, y, w, h]`, discovers audio track mappings, calls `SaveReplayBuffer`, monitors Replay Buffer state and auto-restarts it if stopped during a live session (logging every event).
- **Interfaces:** `ObsAdapter.connect()`, `get_status()`, `list_inputs()`, `get_facecam_roi()`, `save_replay()`, `ensure_replay_buffer()`.
- **Data Contracts:** `ObsStatus`, `AudioInputInfo`, `SceneItemRoi`.
- **Dependencies:** `obsws-python` (lazy-imported only when live mode is enabled).
- **Failure Handling:** Exponential backoff reconnect (capped, non-spammy — avoids PDF guide's 13,123 retry storm); read-only safety so clipper never alters stream bitrate/scenes/start-stop streaming.
- **Test Strategy:** Mock WebSocket server testing auth failure, disconnect/reconnect, Replay Buffer stop auto-restart, and ROI parsing.

### H. Transcription and Alignment
- **Responsibility:** Word-level speech transcription using `faster-whisper` (CTranslate2) with Silero VAD gating, language voting/locking (`en`, `hi`, `auto`), Hinglish Roman-script conversion + Arabic-script rejection safeguard, and pause-snapping helper (snaps clip edges to nearest ≥0.25 s pause so words are never chopped).
- **Interfaces:** `Transcriber.transcribe(audio_path, track_kind, opts) -> Transcript`, `snap_bounds(start, end, transcript, min_pause_sec)`.
- **Data Contracts:** `Transcript` (`language`, `script_mode`, `model_id`, `segments[]`, `words[{start, end, text, prob}]`), `WordSpan`.
- **Dependencies:** `faster-whisper`, Silero VAD ONNX, `ComputeLease`, transcript disk cache.
- **Failure Handling:** GPU OOM gracefully unloads and retries once on CPU `int8` (or fails cleanly with diagnostic hint); empty/silent audio returns empty transcript rather than crashing.
- **Test Strategy:** Synthetic speech/silence WAV fixtures, cache hit/miss tests, Hinglish romanization & Arabic-script rejection tests, pause-snap boundary tests.

### I. AI Moment Detection and Ranking
- **Responsibility:** Two-layer hybrid detector:
  - **Layer 1 (Deterministic, always on):** Immutable `Evidence` records (`audio_spike`, `video_motion`, `video_scene_change`, `transcript`, `chat`, `hotkey`), pluggable event-cue taxonomy (GTA pack v1, word-boundary regexes, zero pixel-object-recognition claims), anti-inflation scoring, overlap/duplicate suppression.
  - **Layer 2 (Optional AI Adapter, cloud disabled by default):** `AIProvider` interface supporting `disabled`, `ollama` (local `127.0.0.1:11434`), and opt-in cloud (`gemini`, `openai`, `anthropic`). Handles second-pass context ranking, speaker tagging (streamer vs friend vs game NPC), locked game-name titles, tags, mood, and Hinglish caption polish. Bounded retries & monotonic `ReviewBudget` deadline guard.
- **Interfaces:** `EventPack.extract_evidence(ctx)`, `MomentDetector.detect(evidence, config) -> CandidateClip[]`, `AIProvider.enrich(candidate, audio_or_text, budget)`.
- **Data Contracts:** `Evidence` (with `verified: bool`, `provenance`), `ScoreBreakdown` (`components`, `total_0_100`, `display_1_10`, `disclaimer="editorial_suitability_only"`), `CandidateClip`.
- **Dependencies:** Pure Python core (zero heavy ML imports); optional HTTP client for Ollama/cloud adapters; `ComputeLease` when using local Ollama.
- **Failure Handling:** AI failure/rate-limit never destroys L1 candidates or silently overwrites captions with broken text — marks enrichment `pending_retry` with configurable backoff (e.g., 3/6/12/20/30 min optional queue or manual retry).
- **Test Strategy:** Labeled synthetic evaluation suite reporting TP/FP/FN, Precision, Recall, Complete-Event rate, Duplicate rate, and anti-inflation assertions.

### J. Face Tracking and Intelligent Reframing
- **Responsibility:** Determines optimal 9:16 framing plan per clip: `stacked_split` (gameplay top, facecam bottom — OBS ROI preferred, never leaking facecam inside gameplay half), `fill` (facecam-free gameplay crop with HUD check), or `fit` (full 16:9 over blurred background when persistent side HUD/minimap or subtitles would be clipped). Uses YuNet ONNX at low stride (2–5 fps) with smoothing.
- **Interfaces:** `Reframer.plan(source_info, clip_range, obs_roi?, mode) -> ReframePlan`.
- **Data Contracts:** `ReframePlan` (`layout: stacked_split|fill|fit`, `gameplay_crop`, `facecam_crop?`, `hud_detected: bool`, `smoothing_keys?`, `confidence`).
- **Dependencies:** YuNet ONNX (`MIT`, SHA-256 verified), OpenCV headless (or FFmpeg raw frames).
- **Failure Handling:** If no face found or detector unavailable, gracefully falls back to `fit` (safe HUD-preserving layout) and flags warning on clip card.
- **Test Strategy:** Synthetic 16:9 frames with corner box (simulated facecam), static edge bars (simulated HUD), and clean center content asserting expected layout & zero facecam bleed.

### K. Caption and Subtitle Engine
- **Responsibility:** Produces stylized, word-synced ASS (`libass`) subtitles (default 2–3 words, single line, fixed anchor so lines never jump, active word highlight, safe-area margins for Shorts/Reels/TikTok, swear-word masking, optional game tag + creator handle). Filters out excluded speaker lines (NPC dialogue) when speaker labels exist.
- **Interfaces:** `CaptionEngine.build_ass(words, clip_start, clip_end, style_preset, opts) -> Path`.
- **Data Contracts:** `CaptionStylePreset` (JSON/TOML preset: font, size, colors, safe margins, outline, animation mode), `CaptionLine`.
- **Dependencies:** Pure Python + SIL OFL fonts bundled with license notices + FFmpeg `libass`.
- **Failure Handling:** Validates non-overlapping event timestamps; escapes ASS special characters (`{`, `}`, `\`); strips unsupported control chars.
- **Test Strategy:** Snapshot tests for ASS timestamps, non-overlap invariant, safe-area margins, Hinglish text, swear masking, and special-char escaping.

### L. FFmpeg Rendering Engine
- **Responsibility:** Compiles `ReframePlan` + `ASS` + audio track mix + `-14 LUFS` EBU R128 loudness normalization into `1080×1920 @ 30fps` H.264 + AAC MP4. Probes `h264_nvenc` via real 2-frame encode at startup; falls back to `libx264`. Handles FFmpeg 7 vs 8 `-filter_complex_script` / `-/filter_complex` compatibility. Uses argument arrays ONLY (never shell strings).
- **Interfaces:** `Renderer.probe_encoders()`, `Renderer.render_clip(job) -> RenderArtifact`.
- **Data Contracts:** `RenderSpec`, `RenderArtifact` (`mp4_path`, `sha256`, `duration_sec`, `width`, `height`, `fps`, `encoder_used`, `lufs_measured`, `bytes`).
- **Dependencies:** External FFmpeg/FFprobe binaries, `ComputeLease` (when NVENC active).
- **Failure Handling:** Render to `.tmp.mp4`, validate with `ffprobe` (duration, video+audio streams, non-zero size) before atomic rename to final path; bounded timeout & stderr tail capture.
- **Test Strategy:** Real FFmpeg integration tests (once FFmpeg is installed in Phase 1) validating resolution, codecs, A/V sync duration, non-black frame check, and measured LUFS tolerance.

### M. Project / Job State Management
- **Responsibility:** Single-file SQLite database (WAL mode, foreign keys on, schema migrations) storing Projects, Sources, Jobs, JobCheckpoints, Transcripts (JSON refs or text), Candidates, Clips, ReviewEdits, LiveSessions, UploadLedger, and DiagnosticEvents. Atomic transitions (`queued` → `running` → `succeeded` | `failed` | `cancelled` | `paused`). Single-worker queue with `ComputeLease` preventing concurrent VRAM contention.
- **Interfaces:** `JobRepository`, `ComputeLease` context manager, `JobRunner`.
- **Data Contracts:** `JobRecord` (`id`, `kind`, `status`, `stage`, `progress_0_1`, `attempt`, `max_attempts`, `idempotency_key`, `checkpoint_json`, `error_code`, `error_message`).
- **Dependencies:** Python stdlib `sqlite3`.
- **Failure Handling:** On app restart, any `running` job safely transitions back to `queued` (or `paused` if it would incur cloud API cost); idempotency keys prevent duplicate clips or uploads on retry.
- **Test Strategy:** Unit tests covering crash-recovery reset, idempotent duplicate submit, cancellation mid-stage, concurrent read/write under WAL.

### N. Local Media Storage and Cache
- **Responsibility:** Manages disk layout under configurable `data_dir` (default `D:\Cutvera\data\` on `D:`, ~213 GiB free). Enforces: **never store video/audio blobs in SQLite**. Provides bounded LRU `analysis_cache` (raw VAD/RMS/motion measurements, 256 MB cap, atomic temp-rename writes) and configurable raw-media retention sweep (e.g., 7 days default) + disk-space circuit breaker (warn `<20 GB`, halt `<10 GB`).
- **Interfaces:** `StorageManager.resolve(category, id)`, `check_free_space()`, `sweep_expired()`, `AnalysisCache.get/put()`.
- **Data Contracts:** `StorageQuota`, `CacheEntryKey` (`file_sig`, `params_hash`, `schema_version`).
- **Dependencies:** Python `pathlib`, `shutil`, `hashlib`.
- **Failure Handling:** Atomic writes (`tmp` → `os.replace`); corrupt cache entries treated as silent misses; retention sweep never deletes approved/exported final clips.
- **Test Strategy:** Temp-dir tests for LRU eviction, atomic overwrite safety, corrupt-JSON miss handling, retention safety (protects approved clips), and disk-threshold blocking.

### O. Clip Review / Editor
- **Responsibility:** Interactive UI + API endpoints for human editorial review: play clip (byte-range streaming), trim start/end, edit caption words (keeping word timings intact), switch caption style/layout preset, trigger targeted re-render, toggle approve/reject, copy title/tags, export MP4/JSON/SRT.
- **Interfaces:** `PATCH /api/clips/{id}`, `POST /api/clips/{id}/rerender`, `POST /api/clips/{id}/decision`, `GET /api/clips/{id}/export`.
- **Data Contracts:** `ClipEditState` (versioned non-destructive edits referencing source range + caption overrides), `ReviewDecision` (`approved|rejected|pending`).
- **Dependencies:** Domains B, K, L, M, N.
- **Failure Handling:** Non-destructive edits preserve original AI/Whisper output for instant undo/reset; re-render creates versioned output before replacing preview link.
- **Test Strategy:** Round-trip API tests verifying edit persistence, re-render trigger with edited text, and export integrity.

### P. Export and Publishing Adapters
- **Responsibility:** Local export (MP4 + sidecar metadata JSON + SRT + optional NLE timeline XML later). Optional publishing adapters (`PublishingAdapter` interface) **disabled by default**. Phase 10 YouTube Data API v3 adapter strictly enforces: human approval (`approved == true` AND explicit action), **hardcoded `privacyStatus = "private"`** for automated queues, idempotent upload ledger, configurable bandwidth cap & daily limit, explicit `invalid_grant` 7-day Testing-mode expiry banner.
- **Interfaces:** `Exporter.export_local(clip_id, format)`, `Publisher.dry_run(clip_id)`, `Publisher.upload_private(clip_id, confirm_token)`.
- **Data Contracts:** `ExportBundle`, `PublishAttempt` (`idempotency_key`, `remote_id`, `privacy_status`, `status`).
- **Dependencies:** Optional `google-api-python-client` / `google-auth-oauthlib` (lazy-imported only in Phase 10).
- **Failure Handling:** Refuses to upload `is_test=true` clips or unapproved clips; dry-run default; never retries blind POST without checking ledger/remote state.
- **Test Strategy:** Unit tests asserting test-clip block, unapproved block, private-only enforcement, idempotent double-upload block, and dry-run zero-network guarantee.

### Q. Diagnostics and Observability
- **Responsibility:** `doctor` CLI + `/api/doctor` endpoint checking Python venv, FFmpeg/FFprobe & `libass`/`h264_nvenc`, GPU VRAM/driver, RAM free, disk free on `data_dir`, Ollama reachability & installed models, OBS WebSocket/firewall/Replay Buffer, and `.env` presence (never printing secret values!). Rotating structured JSON logs with secret redaction filter.
- **Interfaces:** `python -m autoclipper doctor`, `GET /api/doctor`, `GET /api/logs/tail`.
- **Data Contracts:** `DoctorCheck` (`name`, `status: ok|warn|fail`, `summary`, `fix_hint`).
- **Dependencies:** Stdlib `logging` (rotating file handler + redacting formatter).
- **Failure Handling:** Diagnostics must remain runnable even when optional deps (FFmpeg, OBS, Ollama) are missing or broken.
- **Test Strategy:** Secret-redaction filter tests (canary API keys/tokens never appear in output); simulated missing-FFmpeg/low-disk/unreachable-OBS checks.

---

## 3. Directory Structure (`D:\Cutvera\`)

### Implemented in Phases 1–2
```text
D:\Cutvera\
├── README.md
├── pyproject.toml             # Package metadata, pinned deps & pytest config
├── requirements.txt           # Minimal pinned runtime deps (fastapi, uvicorn, pydantic)
├── requirements-dev.txt       # Adds pytest, httpx
├── config.example.toml        # Documented non-secret defaults template
├── config.toml                # Active local config (portable FFmpeg 9.1 paths)
├── .env.example               # Placeholder-only secrets template
├── start-clipper.bat          # One-click foreground Windows launcher
├── start-clipper.ps1          # PowerShell foreground launcher
├── docs/                      # Architecture, audit, DB, media, jobs, FFmpeg & doctor docs
├── app/
│   ├── __init__.py            # Package version (0.2.0)
│   ├── __main__.py            # `python -m app` entry point
│   ├── cli.py                 # doctor, serve, check-config, db, media, jobs, cache, retention
│   ├── config.py              # Typed Pydantic v2 TOML loader (UTF-8 BOM safe) & data_dir containment
│   ├── schemas.py             # Shared typed API/doctor/media/job schemas
│   ├── logging_setup.py       # Rotating JSONL + console logger with redaction & CRLF guard
│   ├── security.py            # Loopback Host/Origin middleware, body cap, headers, error masking
│   ├── launcher.py            # Duplicate-instance guard, startup doctor, browser wait-helper
│   ├── api/
│   │   ├── main.py            # FastAPI app factory (DB init + interrupted-job recovery)
│   │   └── routes.py          # /, /api/health, /api/doctor, /api/media*, /api/jobs*
│   ├── diagnostics/
│   │   └── doctor.py          # 18 system/FFmpeg/DB/cache/resource/GPU/optional-Ollama checks
│   ├── storage/
│   │   ├── paths.py           # UNC/network, symlink, Windows reparse-point & containment guards
│   │   ├── database.py        # SQLite WAL, BEGIN IMMEDIATE, migrations, integrity, online backup
│   │   ├── cache.py           # Bounded 256 MiB LRU derived-metadata cache
│   │   └── retention.py       # Dry-run-default safe cleanup (temp & expired cache only)
│   ├── jobs/
│   │   └── lifecycle.py       # 10-state machine, atomic job_events, retries, cancel, recovery
│   └── services/
│       ├── ffmpeg.py          # Argv-only FFmpeg/FFprobe & synthetic NVENC/x264 probes
│       ├── ffprobe.py         # Bounded JSON probe preserving rational frame rates & VFR flag
│       ├── ffmpeg_engine.py   # Typed runner: progress, cancel, timeout, .part promote, CPU fallback
│       ├── media_ingest.py    # Local stream-hash/copy/dedup/probe importer (original untouched)
│       ├── resources.py       # DiskSpaceGuard (20/10 GiB) & ComputeLease/ResourceManager
│       └── runtime.py         # Win32 RAM, disk, port, nvidia-smi, optional Ollama probes
├── tests/                     # 65 automated unit, API, DB, job, cache, retention & media tests
├── .venv/                     # Git-ignored Python 3.12 virtual environment
└── data/                      # Git-ignored runtime storage
    ├── database/              # autoclipper.sqlite3 (WAL metadata only)
    ├── media/originals/       # UUID-named imported originals (protected)
    ├── cache/analysis/        # Bounded LRU derived JSON cache
    ├── temp/                  # CutVera scratch files
    ├── logs/                  # Rotating autoclipper.jsonl
    └── exports/               # Final exports (protected)
```

### Planned Additions (Phases 3–10)
- `app/transcription/` (`faster-whisper`, Silero VAD v5, Hinglish, pause snap) — Phase 3
- `app/detection/` (pure-Python `Evidence`, GTA event pack, optional Ollama/cloud adapter) — Phase 4
- `app/reframing/`, `app/captions/` (ASS/`libass`), `app/render/` — Phase 5
- `ui/` (React + TypeScript + Vite SPA built into `app/web/`) — Phase 6
- `app/ingest/` (`recorded.py`, `obs.py`, `chat.py`, `live.py`) — Phases 7–8
- `app/export/` (local bundles + optional private-only YouTube OAuth adapter) — Phase 10

---

## 4. Key Architectural Invariants

1. **No video/audio blobs in SQLite** — paths + hashes + metadata only.
2. **One GPU owner at a time** — enforced by `ComputeLease` (critical for 8 GB RTX 4060 / 15.31 GB RAM).
3. **No shell interpolation** — every FFmpeg/FFprobe/`yt-dlp` call uses explicit argv arrays.
4. **Local-only by default** — cloud AI and publishing adapters require explicit opt-in configuration.
5. **Recorded & live stay decoupled at ingestion** — both emit identical `MediaEnvelope` objects into one shared processing core.
6. **Human always owns publishing** — automated upload (if enabled in Phase 10) is strictly `private` and requires prior approval policy.
7. **Editorial scores ≠ virality promises** — UI and API explicitly label scores as quality/suitability heuristics with evidence breakdowns.
