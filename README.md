<p align="center">
  <img src="docs/assets/cutvera-banner.jpg" alt="CutVera Studio — Local AI Video Studio" width="100%" />
</p>

# CutVera Studio (`v0.15.0`)

A local-first AI video clipping and content automation desktop workstation for turning recorded videos, VODs, and live streams (via OBS Studio) into reviewed, captioned, high-quality 9:16 vertical clips.

- **Local-first & loopback-only:** Runs strictly on `http://127.0.0.1:8770` with `X-CutVera-CSRF` protection, strict CSP, and zero mandatory paid APIs.
- **Backend:** Python `3.12`, FastAPI, SQLite WAL (`schema v14`, `85` tables), durable 10-stage resumable DAG (`A–J`), Windows DPAPI token vault (`win32_dpapi_v1`).
- **Media & AI:** External FFmpeg `9.1` (`libass`, `h264_nvenc`, `libx264`, `srt`), `faster-whisper` (`large-v3-turbo`), Silero VAD v5 ONNX, YuNet ONNX face tracking, optional loopback Ollama (`qwen3.5:4b`, `qwen3-vl:4b`, `nomic-embed-text:latest`).
- **Frontend:** React `19` + TypeScript + Vite (`frontend/`, Space Grey Pro UI, 18 lazy-loaded pages, code-split via `React.lazy()` + `ErrorBoundary`).
- **Workflows:** Non-destructive versioned EDL, 7 ASS caption styles (`Nirmala UI` Devanagari fallback), Roman Hinglish preview normalizer, HUD/subtitle-aware framing advisor, NLE export (`XMEML v4`, `FCPXML 1.9`, `SRT`, `VTT`), OBS WebSocket v5 + read-only live-chat spike scorer, and optional official YouTube Data API v3 / Instagram API with Instagram Login publishing.

## Quick Start (Windows 11)

```powershell
# 1. Create Python 3.12 venv and install dependencies
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt

# 2. Configure local files (never commit config.toml or .env)
Copy-Item config.example.toml config.toml
# Edit config.toml to point [ffmpeg].ffmpeg_path / ffprobe_path to your local FFmpeg binaries.
# Copy .env.example to .env only if enabling optional OBS / YouTube / Instagram integrations.

# 3. Build production frontend (Node is only needed at build time)
Set-Location frontend
npm.cmd install
npm.cmd run build
Set-Location ..

# 4. Run diagnostics and start CutVera Studio
.\.venv\Scripts\python.exe -m app doctor
.\start-clipper.bat
```

## Useful Commands

```powershell
# Run offline Python tests
.\.venv\Scripts\python.exe -m pytest -m "not live_model and not live_ollama and not live_render" -q

# Frontend checks
Set-Location frontend
npm.cmd run typecheck
npm.cmd run lint
npm.cmd test
npm.cmd run build

# CLI diagnostics, database & pipeline
.\.venv\Scripts\python.exe -m app check-config
.\.venv\Scripts\python.exe -m app db status
.\.venv\Scripts\python.exe -m app doctor
.\.venv\Scripts\python.exe -m app retention
```

## Documentation

Core architecture, setup, and operations guides live under [`docs/`](docs/):

- **Architecture & Data:** [`ARCHITECTURE.md`](docs/ARCHITECTURE.md), [`DATA_FLOWS.md`](docs/DATA_FLOWS.md), [`DATABASE_SCHEMA.md`](docs/DATABASE_SCHEMA.md), [`UI_ARCHITECTURE.md`](docs/UI_ARCHITECTURE.md)
- **Media, AI & Rendering:** [`FFMPEG_ENGINE.md`](docs/FFMPEG_ENGINE.md), [`TRANSCRIPTION_ENGINE.md`](docs/TRANSCRIPTION_ENGINE.md), [`MOMENT_DETECTION.md`](docs/MOMENT_DETECTION.md), [`CAPTION_ENGINE.md`](docs/CAPTION_ENGINE.md), [`VIDEO_RENDERING.md`](docs/VIDEO_RENDERING.md), [`RENDER_QA.md`](docs/RENDER_QA.md)
- **Acquisition & Publishing:** [`SOURCE_ACQUISITION.md`](docs/SOURCE_ACQUISITION.md), [`OBS_SETUP_GUIDE.md`](docs/OBS_SETUP_GUIDE.md), [`TWO_PC_SRT_GUIDE.md`](docs/TWO_PC_SRT_GUIDE.md), [`INSTAGRAM_PUBLISHING_SETUP.md`](docs/INSTAGRAM_PUBLISHING_SETUP.md)
- **Operations & Privacy:** [`DOCTOR.md`](docs/DOCTOR.md), [`OPERATIONS_RUNBOOK.md`](docs/OPERATIONS_RUNBOOK.md), [`BACKUP_AND_RESTORE_OPERATIONS.md`](docs/BACKUP_AND_RESTORE_OPERATIONS.md), [`INCIDENT_RESPONSE_RUNBOOK.md`](docs/INCIDENT_RESPONSE_RUNBOOK.md), [`PRIVACY_AND_DATA_HANDLING.md`](docs/PRIVACY_AND_DATA_HANDLING.md)

## Security & Git Hygiene

- `.env`, `config.toml`, `data/`, SQLite databases, `.venv/`, `node_modules/`, `frontend/dist/`, and video files are excluded by `.gitignore`.
- Preserved runtime compatibility names (`autoclipper.sqlite3`, `autoclipper.jsonl`, logger name `"autoclipper"`, DPAPI entropy `b"AutoClipper.YouTubeOAuth.v1"`, `AUTOCLIPPER_CONFIG`) remain unchanged to avoid breaking existing databases or encrypted tokens.

## Current Limitations / Pending External Setup

- Optional YouTube OAuth (`YOUTUBE_OAUTH_CLIENT_ID` / `YOUTUBE_OAUTH_CLIENT_SECRET`) and Meta Instagram Login (`META_APP_ID` / `META_APP_SECRET` / `META_INSTAGRAM_REDIRECT_URI`) credentials are not bundled and must be configured in `.env`.
- External FFmpeg binaries are user-installed and not committed to Git.
- Continuous 8-hour OBS capture soak (`scripts/soak_8h.py`), real Gaming/Hindi gold evaluation datasets, and signed installer packaging remain pending.
