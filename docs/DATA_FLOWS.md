# Data Flows & State Lifecycles — CutVera

**Date:** 2026-12-28  
**Purpose:** Concrete data movement, canonical contracts, state transitions, and failure recovery paths across recorded, live, review, and export workflows.

---

## 1. Recorded-Video End-to-End Flow

```mermaid
flowchart LR
    A["User selects local MP4/MKV"] --> B["Source Validation & ffprobe"]
    B --> C["Disk-Space Gate & Project Row (SQLite)"]
    C --> D["Extract 16 kHz Mono Audio (prefer Track 2 mic if present)"]
    D --> E["Silero VAD + RMS Envelope (cached in analysis_cache)"]
    E --> F["faster-whisper Word Timings (GPU Lease -> release)"]
    F --> G["L1 Deterministic Evidence + GTA Event Pack"]
    G --> H{"Optional L2 AI Adapter Enabled?"}
    H -->|No| I["L1 Scoring + Dedup/Merge"]
    H -->|Yes| J["Local Ollama / Opt-In Cloud (Sequential Lease)"]
    J --> I
    I --> K["Pause Snap (>= 0.25 s) + ReframePlan (YuNet/HUD)"]
    K --> L["ASS Caption Build (Hinglish/Safe Area/Swear Mask)"]
    L --> M["FFmpeg Render (NVENC/x264, -14 LUFS) to .tmp.mp4"]
    M --> N["ffprobe Integrity Verify -> Atomic Rename -> Clip Ready"]
```

**Checkpoint Guarantee:** Each stage updates `job.stage` and writes its artifact path/JSON to disk atomically (`tmp` → `os.replace`) before advancing. A restart resumes at the first incomplete stage without re-running completed Whisper or audio extraction.

---

## 2. Live-Stream (OBS) Capture Flow

```mermaid
flowchart LR
    OBS["OBS Studio (WebSocket v5 :4455, Replay Buffer 90s)"] -->|InputVolumeMeters ~50ms| T1["Adaptive Shout Detector"]
    CHAT["Read-Only YT/Twitch Chat"] -->|messages| T2["Chat Spike + Hype-Word Bucketer"]
    KEY["Save Replay Hotkey / UI 'Clip it now'"] --> T3["Manual Trigger"]

    T1 --> MERGE["Signal Fusion & Cooldown Merge (configurable window)"]
    T2 --> MERGE
    T3 --> MERGE

    MERGE --> WAIT["Post-Event Reaction Delay (e.g. ~14 s)"]
    WAIT --> SAVE["OBS SaveReplayBuffer + File Arrival Watcher"]
    SAVE --> COPY["Copy MKV to data/raw/ (verify non-zero + track 1 & 2)"]
    COPY --> ENV["Emit MediaEnvelope (mode='live', obs_facecam_roi, trigger_evidence)"]
    ENV --> QUEUE["Durable SQLite Job Queue (Shared Core: Listen -> Detect -> Render)"]
```

**Isolation Guarantee:** If the downstream GPU queue falls behind, `COPY` + `ENV` still enqueue rapidly on disk (subject to the disk-space circuit breaker) so OBS and the live stream are never stalled.

---

## 3. Clip Review, Edit & Re-Render Flow

```mermaid
sequenceDiagram
    participant U as User (Browser 127.0.0.1:8770)
    participant API as FastAPI Backend
    participant DB as SQLite
    participant W as Render Worker
    participant FS as Disk Storage

    U->>API: GET /api/clips/{id}
    API->>DB: Load Clip + Transcript + ScoreBreakdown + EditState
    API-->>U: ClipDetail JSON
    U->>API: GET /api/media/{render_id} (Range: bytes=0-...)
    API->>FS: Stream allowlisted MP4 (HTTP 206)
    U->>API: PATCH /api/clips/{id} (trim, caption edits, style preset)
    API->>DB: Save non-destructive EditState (bump revision)
    U->>API: POST /api/clips/{id}/rerender
    API->>DB: Enqueue rerender job (idempotency_key=clip+rev)
    W->>FS: Rebuild ASS + FFmpeg render (reuses raw & transcript!)
    W->>DB: Mark job succeeded, swap active render_id
    API-->>U: SSE clip.updated event
```

---

## 4. Job State Machine (Implemented in Phase 2; Extended through Phase 7 with `transcription`, `detection`, `render`, Phase 6 workspace workflows & Phase 7 10-stage resumable `pipeline_runs` — see [`JOB_LIFECYCLE.md`](JOB_LIFECYCLE.md), [`PIPELINE_ORCHESTRATION.md`](PIPELINE_ORCHESTRATION.md), [`RECORDED_VIDEO_WORKFLOW.md`](RECORDED_VIDEO_WORKFLOW.md), [`PIPELINE_RECOVERY.md`](PIPELINE_RECOVERY.md), [`BATCH_PROCESSING.md`](BATCH_PROCESSING.md))

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> validating
    queued --> running
    queued --> cancelled
    queued --> failed
    validating --> copying
    validating --> probing
    validating --> completed
    validating --> failed
    validating --> cancelled
    validating --> interrupted
    copying --> probing
    copying --> failed
    copying --> cancelled
    copying --> interrupted
    probing --> ready
    probing --> completed
    probing --> failed
    probing --> cancelled
    probing --> interrupted
    ready --> running
    ready --> completed
    ready --> failed
    ready --> cancelled
    running --> completed
    running --> failed
    running --> cancelled
    running --> interrupted
    interrupted --> queued: Explicit retry
    interrupted --> cancelled
    interrupted --> failed
    failed --> queued: Retry (retry_count < max_retry_count)
    failed --> cancelled
```

---

## 5. Canonical Data Contracts (Summary)

### 5.1 `MediaEnvelope` (Boundary Between Ingestion & Shared Core)
```json
{
  "envelope_id": "env_01J...",
  "mode": "recorded | live",
  "source_path": "D:/Cutvera/data/raw/replay_20261228.mkv",
  "source_sha256_sig": "head-tail-size-hash",
  "duration_sec": 89.4,
  "audio_tracks": { "mix_index": 0, "mic_index": 1 },
  "obs_facecam_roi": { "x": 1480, "y": 720, "w": 420, "h": 340 },
  "focus_window": { "anchor_sec": 74.0, "pre_sec": 38.0, "post_sec": 14.0 },
  "trigger_evidence": [],
  "game_profile": "gta-vi",
  "is_test": false
}
```

### 5.2 `ScoreBreakdown` (Explainable, Non-Virality Guarantee)
```json
{
  "score_0_100": 72,
  "display_1_10": 7.2,
  "confidence_0_1": 0.68,
  "meaning": "editorial_quality_and_suitability_only",
  "components": {
    "transcript_cue": 0.45,
    "audio_corroboration": 0.25,
    "chat_corroboration": 0.20,
    "motion_corroboration": 0.10
  },
  "provenance": ["transcript", "audio_spike", "chat"],
  "explanation": "Spoken crash cue coincided with +14.2 dB voice delta and 2.8x chat bucket spike.",
  "limitations": ["No pixel-level game object recognition performed."]
}
```

---

## 6. Disk Layout & Retention Policy (Implemented in Phase 2 — see [`MEDIA_STORAGE.md`](MEDIA_STORAGE.md))

```text
D:\Cutvera\data\
├── database/
│   └── autoclipper.sqlite3  # SQLite WAL metadata ONLY (zero media blobs)
├── media/
│   └── originals/           # UUID-named imported originals (NEVER auto-deleted)
├── cache/
│   └── analysis/            # LRU-bounded 256 MiB derived JSON metadata cache
├── temp/                    # CutVera scratch files (3-day default retention)
├── exports/                 # Final exported outputs (NEVER auto-deleted)
└── logs/                    # Rotating redacted JSONL logs
```

**Disk Circuit Breaker (`DiskSpaceGuard`):**
- Free disk `< 20.0 GiB` (or projected free `< 20.0 GiB`): Emit `WARNING` status in `doctor`, import, and API.
- Free disk `< 10.0 GiB` (or projected free `< 10.0 GiB`): **Hard-stop** new media imports and expensive FFmpeg operations without deleting user files.
