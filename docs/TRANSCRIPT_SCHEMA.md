# Transcript Data Contract & Schema (`schema_version = 1`, DB v2)

**Phase:** 3  
**Database Migration:** `PRAGMA user_version = 2` (`phase3_transcription_schema`)

---

## 1. Design Principles

- **Canonical Raw ASR Output:** Original transcript text is always stored verbatim. Non-Latin output (Devanagari, Arabic, mixed script) is never silently transliterated, translated, or rewritten into fabricated English.
- **No Invented Metadata:** If the model omits a word timestamp or probability, it is stored as SQL `NULL` (JSON `null`) and flagged honestly.
- **Review-Required Safeguards:** Timing anomalies (invalid bounds, out-of-order, past media duration tolerance) or script safeguard triggers set `status = 'review_required'` and `validation_status = 'review_required'`, while still preserving the record for human inspection.
- **Approval Protection:** Approved transcripts (`approved = 1`, `status = 'approved'`) cannot be overwritten by pipeline finalization (`TranscriptApprovalProtectedError`). Re-running creates a new version (`version + 1`).
- **No Media Blobs:** All transcript data is structured relational metadata; audio/video stays on disk outside SQLite.

---

## 2. SQLite Tables (Added in Migration v2)

| Table | Purpose | Key Constraints / Indexes |
| --- | --- | --- |
| `transcriptions` | Versioned transcript header & provenance | `UNIQUE(media_asset_id, audio_stream_index, version)`; FK `media_assets` CASCADE, `jobs` SET NULL |
| `transcription_chunks` | Per-chunk resumable checkpoints (`raw_json`) | `UNIQUE(transcription_id, chunk_index)`; stores `settings_fingerprint` |
| `transcript_segments` | Ordered segment rows | `UNIQUE(transcription_id, segment_index)`; `end_sec > start_sec` |
| `transcript_words` | Word-level timestamps & script flags | `UNIQUE(transcription_id, word_index)`; FK `transcript_segments` CASCADE; `CHECK` enforces strict bounds when `timing_status='valid'` while allowing `'invalid'`/`'missing'` rows to persist for review |
| `vad_regions` | Silero VAD v5 speech intervals | Indexed by `(media_asset_id, audio_stream_index, start_sec ASC)` |
| `transcription_attempts` | Audit log of execution attempts & fallbacks | Tracks `attempt_number`, device, compute type, status, duration, redacted error |

---

## 3. Core Entities & Fields

### `transcriptions`
- Identity & lifecycle: `id` (UUID), `media_asset_id`, `job_id`, `version`, `status` (`running | completed | review_required | failed | cancelled | interrupted | approved`), `approved` (`0/1`).
- Timeline provenance: `audio_stream_index` (absolute FFmpeg stream index), `audio_start_time_sec`, `source_duration_sec`.
- Language & script: `detected_language`, `language_probability` (`[0, 1]` or `NULL`), `forced_language`, `required_output_script` (`auto | latin_hinglish | english | devanagari`), `script_flags_json`.
- Validation: `validation_status` (`ok | review_required`), `validation_issues_json`.
- Reproducibility: `model_name`, `model_repo`, `model_revision` (40-char immutable commit SHA), `compute_device`, `compute_type`, `settings_fingerprint`, `processing_duration_sec`, `schema_version`, `created_at`, `completed_at`.

### `transcript_segments`
- `id`, `transcription_id`, `chunk_index`, `segment_index`, `start_sec`, `end_sec`, `text` (raw ASR), `avg_logprob` (nullable), `no_speech_prob` (`[0, 1]` nullable), `script_flags_json`.

### `transcript_words`
- `id`, `transcription_id`, `segment_id`, `word_index`, `text` (raw token text), `start_sec` (nullable), `end_sec` (nullable), `probability` (`[0, 1]` nullable), `timing_status` (`valid | invalid | missing`), `script_flags_json`.

---

## 4. Script Classification (`app/transcription/script_analysis.py`)

Each word, segment, and full transcript receives a `script_flags` object:

```json
{
  "dominant_script": "latin | devanagari | arabic | other | mixed | none",
  "counts": { "latin": 12, "devanagari": 0, "arabic": 0, "other": 0 },
  "has_latin": true,
  "has_devanagari": false,
  "has_arabic": false,
  "has_other": false,
  "is_mixed": false,
  "review_required": false,
  "flags": ["script_latin"]
}
```

Safeguard triggers:
- `required_output_script = "latin_hinglish"` + any Devanagari/Arabic/other alphabetic character → `review_required = true`.
- `required_output_script = "english"` + any non-Latin alphabetic character → `review_required = true`.
- `required_output_script = "auto"` + any Arabic-script character → `review_required = true` (`arabic_script_detected_review` or `unusual_arabic_script_mix`).

A future Phase 4+ transliteration/normalization module must implement the `TextNormalizer` ABC and store normalized candidates separately from canonical raw ASR text.

---

## 5. Timing Validation Rules (`app/transcription/validation.py`)

- All segment and word timestamps must be finite (`math.isfinite`).
- `start_sec >= 0.0` and `end_sec > start_sec`.
- `end_sec <= source_duration_sec + duration_tolerance_sec` (default tolerance `0.5 s`).
- Segments must have non-decreasing `start_sec`; words within a segment must have non-decreasing `start_sec`.
- Missing word timestamps (`start_sec` or `end_sec` is `NULL`) are counted explicitly and never fabricated.
- `finalize_transcription()` refuses completion if completed chunks in `transcription_chunks` are fewer than the planned chunk count.

---

## 6. Export Format (`python -m app transcript export`)

```json
{
  "transcription": { "...": "TranscriptionRecord fields" },
  "segments": [ { "...": "ordered by segment_index" } ],
  "words": [ { "...": "ordered by word_index" } ]
}
```

HTTP API endpoints mirror the same schema with pagination (`segments` limit max `1000`, `words` limit max `2000`):
- `GET /api/transcriptions`
- `GET /api/transcriptions/{transcript_id}`
- `GET /api/transcriptions/{transcript_id}/segments`
- `GET /api/transcriptions/{transcript_id}/words`
- `GET /api/transcriptions/{transcript_id}/validation`
