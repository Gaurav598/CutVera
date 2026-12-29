# FFprobe Metadata & FFmpeg Execution Engine — CutVera

**Status:** Implemented in Phase 2 (`app/services/ffprobe.py`, `app/services/ffmpeg_engine.py`, `app/services/resources.py`)  
**External Binary:** Portable Gyan FFmpeg 9.1 (`D:\Tools\AutoClipper\ffmpeg\9.1\bin\`), invoked strictly as external argv-only subprocesses (`shell=False`).

---

## 1. FFprobe Metadata Service

Command shape:
```text
ffprobe -v error -protocol_whitelist file,pipe -print_format json -show_format -show_streams -- <local_file>
```

Safety & correctness guarantees:
- Argument array only (`shell=False`), `stdin=DEVNULL`, `CREATE_NO_WINDOW` on Windows.
- Protocol whitelist restricted to `file,pipe` (no arbitrary network/remote protocol access).
- Bounded timeout (`probe_timeout_sec`, default `15 s`) and bounded stdout/stderr readers (`max_output_bytes`, default `1 MiB`).
- **Exact rational frame rates:** Preserves `r_frame_rate` and `avg_frame_rate` as integer numerator/denominator strings (e.g., `30000/1001`) instead of lossy float rounding. Flags `is_vfr_suspected=True` when they differ.
- Excludes embedded cover-art streams (`disposition.attached_pic == 1`) when counting real video streams.
- Raises typed `ProbeError` (`ffprobe_unavailable`, `no_video_stream`, `ffprobe_timeout`, `ffprobe_output_too_large`, `ffprobe_failed`, `probe_invalid_json`).

---

## 2. Typed FFmpeg Execution Engine

- Operations are built strictly from typed internal specs (`TranscodeSpec`, `SyntheticVideoSpec`) — **no raw command strings** are accepted from UI or user input.
- Writes to `<output>.part`, validates file existence & non-zero size, runs FFprobe verification when `verify_output=True`, and atomically promotes with `os.replace`. Removes `.part` on failure, timeout, or cancellation.
- **Progress parsing:** Reads `-progress pipe:1 -nostats` (`out_time_us=...`) and emits bounded `0.0–100.0` callbacks.
- **Cancellation & timeouts:** Polls `cancel_event` and deadline; terminates FFmpeg cleanly (`proc.terminate()` → 2 s wait → `proc.kill()`), leaving no orphaned process or partial file.
- **Bounded redacted stderr:** Keeps a bounded tail buffer (`deque(maxlen=40)`, capped bytes) passed through `redact_text()`.
- **Encoder selection & CPU fallback:** `encoder="auto"` probes `h264_nvenc` once using a real 3-frame synthetic encode; if unavailable or failing, falls back automatically to CPU `libx264` and records `fallback_used=True`.

*(9:16 vertical layouts, ASS captions, and `-14 LUFS` rendering templates are intentionally deferred to Phase 5.)*

---

## 3. Resource Manager (`ComputeLease`)

Coordinates concurrency across host operations without fake VRAM guarantees:
- `probe`: default max `2` concurrent operations.
- `transcode`: default max `1` heavy FFmpeg transcode.
- `heavy_compute`: default max `1` future AI/Whisper/vision lease.
- Supports cooperative `cancel_event` polling, acquisition timeout (`ResourceBusyError`), and guaranteed release on exceptions (`finally`).
