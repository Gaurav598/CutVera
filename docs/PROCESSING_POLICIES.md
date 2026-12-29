# Processing Policies & Honest Candidate Selection

CutVera avoids one-size-fits-all thresholds by snapshotting a versioned, immutable `ProcessingPolicy` per pipeline run (`processing_policies` table).

## Content-Type Presets (`CONTENT_TYPE_PRESETS`)

| Content Type | Default Rule Pack | Min / Max Duration (s) | Min Editorial Score | Min Confidence |
| --- | --- | --- | --- | --- |
| `general` | `general` | 12.0 / 60.0 | 45.0 | 0.35 |
| `gaming` | `gta_vi` | 10.0 / 55.0 | 50.0 | 0.35 |
| `podcast` | `general` | 20.0 / 90.0 | 48.0 | 0.45 |
| `interview` | `general` | 20.0 / 90.0 | 48.0 | 0.45 |
| `commentary` | `general` | 15.0 / 65.0 | 46.0 | 0.40 |

## Resolution Rules

`build_policy_for_project()` resolves configuration in this order without mutating stored client or project rows:
1. Content-type preset defaults.
2. Application configuration defaults (`config.toml`).
3. Explicit project settings (preferred language, clip count target, duration bounds, brand kit + version, export profile, content brief).
4. Optional per-run API/CLI overrides.

`enable_ai_advisory` defaults to `False` and is never turned on implicitly. Each policy is deduplicated by `(policy_key, sha256)` and assigned an incrementing immutable version (`project_<id>@vN`).

## Honest Recommendation Selection

`select_recommended_candidates()` partitions detected candidates into `recommended_ids` and `review_only_ids`:
- Ranks by `(editorial_score, evidence_confidence)`.
- Enforces `target_clip_count`, `min_editorial_score`, `min_confidence`, `[min_duration_sec, max_duration_sec]`, optional `allowed_categories`, and `min_separation_sec` anti-crowding.
- **Never inflates scores** or lowers thresholds merely to satisfy `target_clip_count`.
- Lower-ranked or filtered candidates remain accessible in `Clip Review` for manual editorial selection.
