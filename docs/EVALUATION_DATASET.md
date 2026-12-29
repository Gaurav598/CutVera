# Evaluation Dataset Format & Metrics (`app/detection/evaluation.py`)

**Phase:** 4  
**Dataset Schema Version:** `1` (`EVAL_DATASET_VERSION = 1`)  
**Default Synthetic Fixture:** [`app/detection/datasets/synthetic_phase4_eval.json`](../app/detection/datasets/synthetic_phase4_eval.json)

---

## 1. Strict Provenance Rule

Every dataset explicitly carries `is_synthetic: bool` and `provenance: str`. Synthetic metrics verify **pipeline logic, anti-inflation rules, merging, and regression safety only** — they must **never** be presented as real-world detection accuracy on gaming VODs or Hinglish speech.

---

## 2. Dataset JSON Format

```json
{
  "dataset_id": "user_gaming_v1",
  "dataset_version": 1,
  "description": "User-owned manually labelled gaming/Hinglish recordings.",
  "is_synthetic": false,
  "provenance": "user_owned_recording",
  "cases": [
    {
      "case_id": "vod_001",
      "scenario": "hinglish_chase",
      "duration_sec": 300.0,
      "media_id": "<optional-uuid>",
      "transcript_id": "<optional-uuid>",
      "rule_pack": "gta_vi",
      "audio_track_kind": "mic_only",
      "detected_language": "hi",
      "labels": [
        {
          "interval_id": "gt_01",
          "start_sec": 42.0,
          "end_sec": 68.0,
          "label": "interesting | not_interesting | borderline | insufficient_evidence",
          "category": "dangerous_situation",
          "annotator": "anon_reviewer_1",
          "notes": "Clear police chase reaction with setup and escape."
        }
      ]
    }
  ]
}
```

*(Never commit copyrighted gameplay footage into Git; store only JSON manifests or external pointers.)*

---

## 3. Temporal Matching & Metrics

- **One-to-One Bipartite Matching (`match_intervals_one_to_one`):** Greedy match sorted by highest temporal IoU (`min_iou=0.2` or overlapping with `center_dist <= 2.0 s`). One ground-truth interval can match **at most one** prediction; additional overlapping predictions count as **duplicates** (`duplicate_predictions`), never extra true positives.
- **Reported Metrics:** `precision`, `recall`, `f1`, `false_positive_rate` (fraction of `not_interesting` windows overlapped by an accepted prediction), `false_negatives`, `duplicate_candidate_rate`, `candidates_per_hour`, `precision_at_1/3/5`, `mean_iou`, `brier_score` (score calibration when `>= 5` scored predictions), plus `candidate_level_summary` and per-case breakdowns.

---

## 4. All 13 Synthetic Scenarios (`synthetic_phase4_v1`)

1. `s01_loud_no_meaning` — High audio energy, no meaningful event (`not_interesting`)
2. `s02_quiet_meaningful` — Quiet meaningful verbal milestone (`interesting`)
3. `s03_strong_cue_context` — Strong cue with pre/post context & audio (`interesting`)
4. `s04_repeated_phrase` — Repeated phrase emphasis (`interesting`)
5. `s05_speech_no_reaction` — Normal routine speech (`not_interesting`)
6. `s06_game_audio_spike` — Mixed-track background/game SFX spike (`not_interesting`)
7. `s07_long_silence` — 60 s complete silence (`not_interesting`)
8. `s08_multiple_nearby_distinct` — Two distinct events inside 90 s (`interesting` × 2)
9. `s09_overlapping_evidence` — Multiple overlapping cues/audio for one event (`interesting` × 1)
10. `s10_duplicate_detections` — Rapid consecutive cues merged cleanly (`interesting` × 1)
11. `s11_missing_transcript_words` — Missing transcript + audio (`insufficient_evidence`)
12. `s12_low_confidence_asr` — Low word probability + `review_required` (`borderline`)
13. `s13_hinglish_mixed_script` — Roman Hinglish + Devanagari mixed script (`interesting`)

```powershell
python -m app detection evaluate synthetic_phase4_v1
```
