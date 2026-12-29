# Moment Detection & Audio Baseline Engine (`app/detection/`)

**Phase:** 4  
**Core Principle:** *A loud moment is not automatically a good clip. A good clip needs context, verifiable evidence, and an understandable moment.*

---

## 1. Two-Layer Architecture

- **L1 — Deterministic Evidence Engine (Authoritative, Always Available):** Consumes Phase 3 transcripts (`transcript_segments`, `transcript_words`), Silero VAD `v5.1.2` regions (`vad_regions`), streaming CPU acoustic features (`audio_features.py`), and pluggable JSON rule packs (`rules.py`). Produces reproducible runs, candidate windows, merge metadata, and explainable scores with **zero LLM or network dependency**.
- **L2 — Optional AI Advisory Engine (Disabled by Default):** See [`AI_ADVISORY.md`](AI_ADVISORY.md). May only annotate verified L1 evidence IDs; cannot invent quotes, timestamps, or evidence.

---

## 2. Streaming CPU Acoustic Features & Adaptive Baseline (`audio_features.py`)

- **Streaming & RAM-bounded:** Reads canonical `16 kHz` mono PCM16 WAV window-by-window via `wave.open` (sliding window buffer ~`16 KiB` RAM; never loads multi-hour recordings into memory).
- **Extracted Metrics:** Short-window RMS (`0.5 s` window, `0.25 s` hop), dBFS, peak amplitude, adjacent-window energy variation (`energy_delta_db`), VAD speech ratio per window, speech burst grouping (`min_anomaly_windows=2` rejects isolated single-window pops/clicks).
- **Adaptive Speech Baseline (`AdaptiveAudioBaseline`):**
  - Learns strictly from speech-dominant windows (`vad_speech_ratio >= 0.3` and `rms >= 0.005`), excluding long silences.
  - Warm-up period (`baseline_warmup_sec=10.0` default) collects initial history before emitting anomalies.
  - Uses robust **median + scaled MAD** (`max(1.5 dB, 1.4826 * MAD)`) and clamps updates so a single loud explosion/scream cannot permanently shift the baseline.
  - Thresholds: `delta_db >= 6.0` (capped at `30.0` for normalization) **and** `robust_z >= 2.0`.
  - Supports deterministic `state_snapshot()` and manual `reset()`.
- **Track Uncertainty Honesty:** `detection.track_is_mic_only` defaults to **`false`**. Mixed/unknown tracks label acoustic observations as `uncertain_mixed_track`, apply a scoring penalty, and never claim explosions/SFX prove a creator reaction or emotion.

---

## 3. Candidate Generation, Context Windows & Conservative Pause Snap (`candidates.py`)

1. **Seed Selection:** `transcript_event_cue`, `audio_intensity_anomaly`, `repeated_phrase_emphasis`, `speech_reaction_pattern`, and `speech_burst` seed candidates (lone `vocal_activity_change` does not spam candidates).
2. **Justified Merging:** Nearby/overlapping seeds merge **preserving every source evidence ID and original `merged_candidate_ids` + `reasons`**:
   - Overlapping evidence (`IoU >= 0.25` or `gap <= 0`).
   - Same category or supporting acoustic/burst event within `merge_window_sec + cooldown_sec` (`6.0 + 4.0 = 10.0 s`).
   - Below `min_separation_sec` (`2.0 s`) for multi-signal co-occurrence.
   - Distinct categories separated by `>= min_separation_sec` with low overlap remain **separate candidates**.
3. **Context Window Proposal:** `[event_start - pre_context_sec (12 s), event_end + post_context_sec (8 s)]`, clamped to `[min_candidate_duration_sec (5 s), max_candidate_duration_sec (60 s)]` and `[0, media_duration]`.
4. **Phase 3 Pause-Snap Safety Follow-Up:**
   - Default `[pause].max_snap_sec` tightened from `2.0 s` → **`0.5 s`**.
   - If no safe pause exists within `0.5 s`, the requested boundary is kept **unchanged** and flagged `snap_*_review_required = true` (forcing candidate `status = "review_required"`).
   - Both `requested_start_sec`/`requested_end_sec` and resolved `start_sec`/`end_sec` are persisted. No accepted automatic snap cuts inside a known word.
5. **Duplicate Suppression & Density Cap:** Overlapping final windows (`IoU >= 0.5`) collapse keeping the highest deterministic editorial score. Hourly density cap `max_candidates_per_hour = 30` floors short clips (`< 5 min`) at a 5-minute window (`ceil(max(duration, 300)/3600 * 30)` = up to `3` candidates) so short clips with 2 distinct moments aren't falsely truncated to 1 while long VODs follow the exact hourly cap.

---

## 4. Pipeline & CLI/API

`DetectionPipeline` runs inside Phase 2's durable job lifecycle (`VALIDATING → READY → RUNNING → COMPLETED/FAILED/CANCELLED`), caches compact acoustic features via `AnalysisCache` (`operation="audio_features"`), **never skips evidence reference integrity validation even on cache hits**, never reruns Whisper, and never overwrites historical `detection_runs`.

```powershell
python -m app detection run <media-id> --transcript-id <transcript-id> --rule-pack gta_vi
python -m app detection show <run-id>
python -m app candidates list <run-id>
python -m app candidates inspect <candidate-id>
python -m app candidates export <run-id> --out run.json
python -m app detection rules list
python -m app detection rules validate
python -m app detection evaluate synthetic_phase4_v1
```
