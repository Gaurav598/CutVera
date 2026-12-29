# Transcription Engine & Pause Analysis (`app/transcription/`)

**Phase:** 3  
**Backend:** `faster-whisper` (CTranslate2) with chunked execution, single-model enforcement, resumable checkpoints, and deterministic pause snapping.

---

## 1. End-to-End 12-Step Pipeline (`pipeline.py`)

1. **Validate media asset** — Confirms DB record exists and managed file resolves safely inside `data/media/originals/`.
2. **Audio track discovery & explicit selection** (`audio.py`) — Probes all audio streams with FFprobe (`-protocol_whitelist file,pipe`, `-select_streams a`).
   - `0` streams → error (`no_audio_stream`).
   - `1` stream → auto-select and record absolute `stream_index`.
   - `>1` streams without `--audio-stream-index` → error (`ambiguous_audio_streams`). Never assumes track `0` is the creator microphone.
3. **Lightweight cache lookup** — Queries `AnalysisCache` with operation `transcription_ref`, keying on media SHA-256, `stream_index`, canonical extraction params, `settings_fingerprint` (model name/revision/language/beam/patience/temperature/word_timestamps/script/chunk params), `vad_fingerprint`, and pipeline version. Stores only `{transcription_id, settings_fp, validation_status}` — relational SQLite tables own the transcript payloads. Corrupted cache entries behave as a cache miss.
4. **Acquire `ComputeLease("heavy_compute")`** — Prevents transcription from running concurrently with any other heavy compute job.
5. **Canonical audio extraction** — Uses portable FFmpeg to extract the selected stream to mono, 16 kHz, `pcm_s16le` WAV in `data/temp/` with disk-space check, progress callback, cooperative cancellation, `.part` atomic rename, and SHA-256 fingerprint. Originals are never modified.
6. **Silero VAD v5 (optional, enabled by default)** — Runs CPU ONNX Runtime pass preserving `source_start_time_sec` offsets and persists `vad_regions`.
7. **Chunked Whisper transcription** (`whisper_engine.py`) — Reads only `[start_sec, end_sec]` float32 windows from disk via `wave.open`, runs Whisper under `_ACTIVE_MODEL_LOCK` (single active model guaranteed), persists each completed chunk transactionally to `transcription_chunks`, and reuses verified chunks matching `settings_fingerprint` on resume.
8. **Overlap reconciliation** — Splits adjacent overlapping chunks at the overlap midpoint (`(next.start + cur.end) / 2`) and drops duplicate identical normalized tokens within `0.45 s` of the previous kept word. Re-indexes segments and words monotonically.
9. **Timing & Unicode script validation** (`validation.py`, `script_analysis.py`) — Validates finiteness, monotonicity, bounds, and script safeguards without mutating raw ASR text.
10. **Transactional persistence** — Writes `transcript_segments`, `transcript_words`, and final `transcriptions` status (`completed` or `review_required`) plus `transcription_attempts` row. Refuses completion if any planned chunk is missing.
11. **Model unload & lease release** — When `unload_after_job = true` (default), drops model reference, triggers `gc.collect()`, and releases `heavy_compute`.
12. **Temp cleanup** — Removes the extracted canonical WAV from `data/temp/` in a `finally` block (including on failure or cancellation).

---

## 2. Single-Model Enforcement & Fallback Policy

- **Process-wide mutex:** `_ACTIVE_MODEL_LOCK` ensures two Whisper instances can never coexist in memory (critical on 16 GB RAM / 8 GB VRAM laptops).
- **Load on demand:** Whisper is never imported or loaded at FastAPI startup or during `doctor`.
- **Device modes (`[transcription].device`):**
  - `auto` (default): Probes process-scoped CUDA 12 / cuDNN 9 DLLs and `ctranslate2.get_cuda_device_count()`. If CUDA fails at probe, load, **or** inference, logs a warning and falls back **once** to CPU `int8`. Records the actual `compute_device` and `compute_type` used in SQLite.
  - `cuda`: Strictly requires CUDA; fails cleanly if unavailable (no silent fallback).
  - `cpu`: Runs `int8` with configured `cpu_threads` (default `4`).
- **Offline model loading:** `WhisperModel(..., local_files_only=True)` guarantees no hidden runtime downloads from HuggingFace during jobs.

---

## 3. Pause Discovery & Safe Boundary Snapping (`pause_analysis.py`)

- `find_pause_gaps(duration_sec, words, segments, vad_regions, min_pause_sec=0.25)` computes silence gaps from merged busy intervals (`words` + `vad_regions`, falling back to `segments` only when `words` is empty). `min_pause_sec` is configurable (0.25 s is a reference default, not a universal truth).
- `snap_boundary(requested_sec, side="start"|"end", ..., max_snap_sec=2.0)`:
  - Never returns a timestamp strictly inside any known word interval.
  - Already at file start/end or already inside a valid pause → returns unchanged (`snapped=False`).
  - Applies a small cushion inside the chosen pause (`min(0.08s, pause.duration * 0.25)`): near pause end for clip starts, near pause start for clip ends.
  - If no safe pause lies within `max_snap_sec` → returns the original requested boundary (`snapped=False`, explicit `reason`).

---

## 4. Job Lifecycle & CLI Commands

```powershell
python -m app models list
python -m app models status
python -m app models download large-v3-turbo
python -m app media audio-tracks <media-id>
python -m app transcribe <media-id>
python -m app transcribe <media-id> --audio-stream-index 2 --model large-v3-turbo --device auto --required-script latin_hinglish
python -m app transcript show <transcript-id>
python -m app transcript validate <transcript-id>
python -m app transcript export <transcript-id> --out export.json
python -m app vad inspect <media-id>
```

Safe loopback API routes expose track inspection, transcription enqueueing (`202 Accepted` for already-installed pinned models only), listing, segments, words, and validation — never arbitrary file paths, raw FFmpeg flags, or unrestricted model downloads.
