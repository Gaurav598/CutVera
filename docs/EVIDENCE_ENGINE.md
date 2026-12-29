# Evidence Engine & Provenance Contract (`app/detection/evidence.py`)

**Phase:** 4  
**Schema Version:** `EVIDENCE_SCHEMA_VERSION = 1`  
**Table:** `candidate_evidence` (SQLite Migration v3)

---

## 1. Epistemic Layer Separation

CutVera enforces an explicit distinction between observations, derived features, optional AI interpretations, and final editorial recommendations:

| Layer (`EvidenceLayer`) | Stored In | Authoritative? | Purpose |
| --- | --- | --- | --- |
| `raw_observation` | `candidate_evidence` | Yes (L1) | Direct acoustic anomalies and matched transcript rule cues |
| `derived_feature` | `candidate_evidence` | Yes (L1) | VAD transitions, speech density/bursts, repeated phrases, context checks, corroboration meta-records |
| `ai_interpretation` | `candidate_evidence` | **No** (L2) | Optional advisory LLM summary (`quality_state='unverified_advisory'`, `normalized_value=NULL`) |
| `editorial_recommendation` | `candidate_moments` | Proposal only | Rejected by `make_evidence()` & SQLite `CHECK` constraint so recommendations never masquerade as evidence |

---

## 2. All 9 Implemented Evidence Types

| `evidence_type` | Modality | Layer | Correlation Group | Independent Family | Description |
| --- | --- | --- | --- | --- | --- |
| `audio_intensity_anomaly` | `audio_signal` | `raw_observation` | `audio_loudness` | `acoustic_energy` | Sustained relative RMS dBFS spike above rolling speech baseline (never emotion proof) |
| `vocal_activity_change` | `vad` | `derived_feature` | `speech_activity` | `speech_activity` | Silero VAD silence (`>= 2.0 s`) followed by sustained speech (`>= 1.2 s`) |
| `speech_density_change` | `transcript` | `derived_feature` | `speech_tempo` | `speech_dynamics` | Rolling word-rate spike (`robust_z >= 1.8`, `>= 10` words) |
| `speech_burst` | `transcript` | `derived_feature` | `speech_tempo` | `speech_dynamics` | Rapid burst (`>= 7` words within `<= 2.5 s`, `>= 3.6 wps`) |
| `speech_reaction_pattern` | `multi_modal` / `transcript` | `derived_feature` | `transcript_reaction` | `semantic_transcript` | Cue paired with nearby acoustic/burst shift or explicit emphatic punctuation |
| `transcript_event_cue` | `transcript` | `raw_observation` | `transcript_cue` | `semantic_transcript` | Boundary-safe match against a validated rule pack (`general` or `gta_vi`) |
| `repeated_phrase_emphasis` | `transcript` | `derived_feature` | `transcript_emphasis` | `semantic_emphasis` | Non-stopword token repeated `>= 3` times within `12 s` |
| `contextual_sequence` | `transcript` / `vad` | `derived_feature` | `context_structure` | `context` | Pre-anchor setup + post-anchor continuation present inside candidate window |
| `independent_corroboration` | `multi_modal` | `derived_feature` | `corroboration_meta` | *(meta)* | Records count & list of `>= 2` distinct independent evidence families |

*(No fabricated evidence categories exist for visual gameplay recognition, emotion detection, chat spikes, or speaker diarization.)*

---

## 3. Quality / Reliability States (`QualityState`)

- `verified`: Clean deterministic observation on verified transcript or `mic_only` track.
- `uncertain_mixed_track`: Acoustic or VAD observation derived from a mixed game+mic or unknown track (never assumed to be creator microphone only).
- `low_transcript_quality`: Derived from a transcript with validation issues or mean word probability `< 0.55`.
- `script_review_required`: Derived from transcript segments flagged by Phase 3 Unicode script safeguards (e.g., Devanagari/Arabic under `latin_hinglish`).
- `missing_data`: Modality absent.
- `unverified_advisory`: Optional L2 AI interpretation (never contributes to L1 editorial score).

---

## 4. Required Fields & Validation

Every `EvidenceRecord` preserves: UUID `id`, `media_asset_id`, `detection_run_id`, `evidence_type`, `source_modality`, `layer`, `source_record_ids`, `start_sec >= 0`, `end_sec >= start_sec` (original media timeline), `raw_measurement` JSON, `normalized_value` (`[0, 1]` or `NULL`), `detection_method`, `rule_id`, `quality_state`, optional `score_contribution`, `metadata`, `created_at` (UTC ISO-8601), and `schema_version`.
