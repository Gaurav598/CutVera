# Doctor Diagnostics Guide — CutVera

The `doctor` command validates your Windows environment, Python virtual environment, configuration, portable FFmpeg/FFprobe capabilities, storage permissions, disk space, loopback port, GPU/VRAM/RAM status, and optional local Ollama reachability — **without loading AI models or printing secrets**.

---

## Running Doctor

From `D:\Cutvera`:

```powershell
# Standard full diagnostics (includes real synthetic NVENC & libx264 encode probes)
.\.venv\Scripts\python.exe -m app doctor

# Machine-readable JSON output
.\.venv\Scripts\python.exe -m app doctor --json

# Fast check skipping synthetic encode probes
.\.venv\Scripts\python.exe -m app doctor --no-encode-probe

# Startup mode (used by launcher when port binding is validated separately)
.\.venv\Scripts\python.exe -m app doctor --startup
```

Or via HTTP while the server is running:

```text
GET http://127.0.0.1:8770/api/doctor
GET http://127.0.0.1:8770/api/doctor?probe_encoders=true
```

*(The HTTP endpoint sets `expose_paths=False` so local filesystem paths are omitted from API responses.)*

---

## Status Codes & Exit Codes

| Status | Meaning | Affects Exit Code? |
| --- | --- | --- |
| `OK` | Check passed | No |
| `WARNING` | Non-fatal degraded condition (e.g., NVENC unavailable with CPU fallback, low RAM warning, busy port) | No (`exit=0`) |
| `NOT CONFIGURED` | Optional or unconfigured component (e.g., Ollama offline/disabled, NVENC probe disabled) | No (`exit=0`) |
| `FAILED` | Required prerequisite failed (missing FFmpeg/FFprobe, missing `libass`, failed `libx264`, disk `< fail threshold`, bad storage permissions, missing required packages) | Yes (`exit=1`) |

Process exit codes:
- `0` — All required checks passed (warnings/optional `NOT CONFIGURED` are allowed).
- `1` — One or more required checks reported `FAILED`.
- `2` — Invalid/missing `config.toml` or CLI argument error.

---

## All 22 Checks Performed (Phase 3)

1. **OS and Python compatibility** — Expects Windows/supported OS and Python 3.12+.
2. **Python virtual environment** — Confirms running inside `.venv` (`WARNING` if global Python).
3. **Required Python dependencies** — Verifies `fastapi`, `uvicorn`, `pydantic` versions.
4. **Configuration validity** — Validates `config.toml` schema (loopback host, valid thresholds, absolute FFmpeg paths, `data_dir` containment, zero unknown keys).
5. **FFmpeg executable** — Checks configured absolute `ffmpeg_path` exists and runs `-version`.
6. **FFprobe executable** — Checks configured absolute `ffprobe_path` exists and runs `-version`.
7. **Subtitle filters (`libass`)** — Confirms both `ass` and `subtitles` filters are available (supports FFmpeg 7/8 3-flag and FFmpeg 9.1 2-flag output).
8. **NVENC hardware encoder** *(optional)* — Checks `h264_nvenc` is compiled in and runs a real 3-frame `256×256` synthetic encode outside the Git repo. Falls back cleanly to CPU `libx264` with `WARNING` if unavailable.
9. **CPU fallback encoder (`libx264`)** — Verifies `libx264` via real 3-frame `256×256` synthetic encode.
10. **Storage directory permissions** — Verifies read/write on all 7 managed dirs (`data`, `database`, `media/originals`, `cache/analysis`, `temp`, `logs`, `exports`).
11. **Disk free space** — Compares free GiB on the `data_dir` volume against `[limits].disk_warn_gb` (20 GiB) and `disk_fail_gb` (10 GiB).
12. **SQLite WAL database** — Verifies DB existence (`NOT CONFIGURED` before first init), WAL journal mode, migration version (`v2`), `PRAGMA integrity_check`, and `PRAGMA foreign_key_check`. Reports pending migrations distinctly from corruption.
13. **Analysis LRU cache** *(optional)* — Reports entry count, bytes used vs configured `max_bytes` (default `256 MiB`), and utilization %.
14. **Stale or interrupted jobs** *(optional)* — Counts jobs in `interrupted`, `validating`, `copying`, `probing`, or `running` (`WARNING` if `> 0`).
15. **Resource manager (`ComputeLease`)** *(optional)* — Reports live slot capacity/active/peak for `probe`, `transcode`, and `heavy_compute` (host concurrency only; no fake VRAM guarantees).
16. **Server loopback port** — Checks `127.0.0.1:8770` availability (or active self-listening inside `/api/doctor`).
17. **Local Ollama** *(optional)* — Read-only `GET /api/tags` check (2 s timeout, loads zero models). Offline Ollama reports `NOT CONFIGURED` and never fails startup.
18. **Speech & VAD Python packages** *(optional)* — Verifies installed versions of `faster-whisper`, `ctranslate2`, `onnxruntime`, `av`, and `numpy` (zero PyTorch required).
19. **Silero VAD v5.1.2 ONNX** *(optional)* — Checks `data/models/vad/silero_vad_v5.onnx` exists and passes SHA-256 verification (read-only; CPU ONNX).
20. **Whisper local models** *(optional)* — Reports installed pinned Whisper revisions under `data/models/whisper/` without loading weights.
21. **Whisper CUDA 12 / cuDNN 9 runtime** *(optional, shown when `ctranslate2` is installed)* — Registers venv-local NVIDIA DLL dirs strictly for this process, loads `cublas64_12.dll` and `cudnn64_9.dll`, and checks `ctranslate2.get_cuda_device_count()`. Falls back to `WARNING` (CPU INT8) if missing.
22. **GPU / VRAM and RAM status** *(optional)* — Runs `nvidia-smi` for GPU name/driver/VRAM/temp and reads Windows RAM via `GlobalMemoryStatusEx`. Warns if free RAM `< 2.0 GiB`.

---

## Common Troubleshooting on Windows

| Symptom | Fix |
| --- | --- |
| `CONFIG ERROR: Configuration file not found` | Copy `config.example.toml` to `config.toml` and set absolute FFmpeg paths. |
| `FFmpeg executable [FAILED]` | Confirm `D:\Tools\AutoClipper\ffmpeg\<version>\bin\ffmpeg.exe` exists and matches `[ffmpeg].ffmpeg_path` in `config.toml`. |
| `NVENC hardware encoder [WARNING]` | Update NVIDIA drivers or close apps holding all NVENC sessions. CPU `libx264` remains usable. |
| `Disk free space [FAILED]` | Keep `data_dir` on `D:` (larger free volume) and clear expired raw files. |
| `Server loopback port [WARNING]` | Stop any running CutVera instance or change `[server].port` in `config.toml`. |
| `npm.ps1 cannot be loaded` (PowerShell) | Use `npm.cmd` in future UI phases (PowerShell ExecutionPolicy blocks `npm.ps1` by default). |
| `Whisper CUDA 12 / cuDNN 9 runtime [WARNING]` | Install venv-local `nvidia-cublas-cu12` / `nvidia-cudnn-cu12` (never modify global `PATH`). CPU `int8` fallback remains active. |
| `RAM available < 2 GiB [WARNING]` | Close heavy browsers/apps before running later transcription/rendering phases on a 16 GB laptop. |
