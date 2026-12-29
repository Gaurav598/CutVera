# Optional L2 AI Advisory Engine (`app/detection/advisory.py`)

**Phase:** 4  
**Default State:** **`enabled = false`, `provider = "disabled"`**  
**Cloud Fallback:** **None** (strictly forbidden; zero automatic cloud calls or paid SDKs)

---

## 1. Installed Local Ollama Audit (2026-12-28, Read-Only)

Queried `GET http://127.0.0.1:11434/api/tags` without loading any model:

| Installed Model | Size | Arch / Quant | Suitablility on RTX 4060 (8 GB VRAM, 15.31 GB RAM) |
| --- | ---: | --- | --- |
| **`nanbeige/Nanbeige4.3-3B:q4_k_m`** *(configured optional default)* | `2.6 GB` | `4.2B`, `Q4_K_M`, `llamacpp` | **Recommended optional local candidate** (fits cleanly sequentially with `keep_alive="0"`) |
| `ornith-1.5:9b` | `6.1 GB` | `9.0B`, `Q4_K_M`, `ggml` | Tight alongside OS + KV cache; risk of RAM spill |
| `inkling-2-mini:latest` | `17.71 GB` | `26.1B`, `IQ4_NL`, `llamacpp` | **Too large** for both 8 GB VRAM and 15.31 GB RAM — do not load |
| `nomic-embed-text:latest` | `0.26 GB` | `137M`, `F16`, `ggml` | Embeddings only (not suited for structured advisory JSON) |

No additional AI model was downloaded in Phase 4.

---

## 2. Hard Safety & Trust Boundaries

1. **Disabled by default & lazy:** Nothing connects to Ollama at application startup or during ordinary deterministic runs.
2. **Loopback-only URL validation:** `advisory.ollama_base_url` rejects non-loopback hosts in Pydantic config validation.
3. **Sequential `ComputeLease("heavy_compute")`:** Never runs concurrently with Whisper GPU inference. Requests pass `"keep_alive": "0"` so VRAM is released right after each call.
4. **Prompt-injection defense:** Spoken transcript text is treated as **untrusted data**, wrapped inside `<untrusted_transcript> ... </untrusted_transcript>` with closing-tag escaping (`[/tag]`), bounded by `max_prompt_chars = 6000` and `max_output_tokens = 600`.
5. **Strict Pydantic JSON validation:** Validates `AdvisoryResponseSchema`; **drops** any `supporting_evidence_ids` / `contradictory_evidence_ids` not present in the actual candidate's evidence ID set, and **drops** any `referenced_quotes` that are not verbatim case-insensitive substrings of the real transcript window. Rejected items are logged transparently inside `ai_advisory`.
6. **Non-authoritative storage:** Accepted advisory annotations are stored in `candidate_moments.ai_advisory_json` and optionally logged in `candidate_evidence` with `layer = "ai_interpretation"`, `quality_state = "unverified_advisory"`, `normalized_value = NULL`. They **never** modify L1 scores, timestamps, or canonical transcript text.
7. **Graceful L1 retention:** If Ollama is offline, times out (`timeout_sec=45.0`), returns invalid JSON, or fails schema validation, `AdvisoryResult(applied=False, error=...)` is recorded and the deterministic L1 result remains intact.

---

## 3. Provider-Neutral Interface

`AdvisoryProvider` (ABC) decouples orchestration from Ollama so explicit opt-in cloud adapters can be implemented cleanly in a future phase — strictly disabled unless explicitly enabled by the user.
