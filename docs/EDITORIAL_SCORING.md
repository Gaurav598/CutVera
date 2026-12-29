# Explainable Editorial Scoring (`app/detection/scoring.py`)

**Scoring Version:** `1.0.0`  
**Disclaimer:** `editorial_suitability_only_not_virality_or_predicted_views` — Scores measure editorial quality and suitability heuristics **only**. CutVera never promises views, virality, or automated approval/publishing.

---

## 1. Three Distinct Metrics

| Metric | Range | Meaning |
| --- | --- | --- |
| **Editorial Score** (`editorial_score`) | `0–100` | How promising the moment appears based on available L1 evidence |
| **Evidence Confidence** (`evidence_confidence`) | `0.0–1.0` | Reliability of the supporting observations (`verified` vs `mixed_track` vs `low_transcript_quality` + coverage + corroboration) |
| **Evidence Coverage** (`evidence_coverage`) | `0.0–1.0` | Fraction of configured scoring weight whose underlying modalities were actually available |

---

## 2. Dimensions & Validated Default Weights (`[scoring.weights]`)

Configured weights are validated by Pydantic to sum strictly to `1.0`:

| Dimension | Default Weight | Availability Condition | Aggregation & Rules |
| --- | ---: | --- | --- |
| `event_significance` | `0.28` | `transcript_available` | Diminishing aggregate of `transcript_event_cue`, `speech_reaction_pattern`, `repeated_phrase_emphasis` |
| `vocal_intensity` | `0.14` | `audio_available` | Diminishing aggregate of `audio_intensity_anomaly`; multiplied by `(1 - 0.35)` when track is `mixed`/`unknown` |
| `reaction_speech_dynamics` | `0.16` | `transcript_available or vad_available` | Diminishing aggregate of `speech_density_change`, `speech_burst`, `vocal_activity_change` |
| `context_completeness` | `0.16` | `transcript_available or vad_available` | Pre-context (`+0.35`), post-context (`+0.35`), duration fit (`+0.20` for `8–55 s`, `+0.10` for `>= 5 s`), `+0.25 * contextual_sequence` |
| `independent_corroboration` | `0.16` | Always computed | Counts **distinct** `INDEPENDENT_FAMILIES` (`0 -> 0.0`, `1 -> 0.22`, `2 -> 0.68`, `>= 3 -> 1.0`) |
| `transcript_reliability` | `0.10` | `transcript_available` | `0.45 * word_ts_ratio + 0.35 * mean_word_prob + 0.20 * validation_factor` (`1.0` if `ok`, else `0.65`) |

### Normalization When Modalities Are Unavailable
If a dimension is unavailable (e.g., no audio extracted), its weight is excluded from the denominator (`effective_weight = weight / available_weight_sum`), **never** treated as a positive signal, and `evidence_coverage` decreases accordingly. If `coverage < 0.5`, a `0.65×` `low_modality_coverage_penalty` applies.

---

## 3. Anti-Inflation & Honesty Safeguards

1. **Correlated-signal diminishing sum:** `primary + min(0.18, sum(others) * 0.15)` prevents multiple correlated hits inside one family (e.g., several cues or loudness + burst) from double-counting.
2. **Single weak cue cap (`<= 54.0`):** A lone weak rule match (e.g., `"oh man"`, `"bhai"`) with no corroboration cannot reach `strong` or `excellent`.
3. **Loud-moment-only cap (`<= 48.0`):** An acoustic energy spike with **zero** semantic cue, reaction pattern, or repeated phrase is capped at `48.0` (`audio_only_without_semantic_context_cap`).
4. **Low transcript penalty (`-25%`):** Applied when `validation_status != "ok"` or `mean_word_probability < 0.55`; also caps `confidence <= 0.55`.
5. **Mixed audio penalty (`-35%` on `vocal_intensity`):** Applied whenever `audio_track_kind != "mic_only"`.

---

## 4. Configurable Tier Thresholds (`[scoring.thresholds]`)

| Tier | Default Score Band |
| --- | --- |
| `excellent` | `>= 80.0` |
| `strong` | `65.0 – 79.99` |
| `moderate` | `45.0 – 64.99` |
| `weak` | `25.0 – 44.99` |
| `insufficient` | `< 25.0` |
