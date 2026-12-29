# Batch Processing

Projects with multiple attached source videos can be executed as a single durable batch pipeline run (`is_batch = 1`), tracked per asset in `pipeline_run_media`.

## Design & Hardware Safety

- **Sequential heavy work:** On the target 16 GB RAM / RTX 4060 Laptop GPU (8 GB VRAM) machine, batch execution processes one media asset at a time through Whisper, L1 detection, and FFmpeg rendering via the shared `ResourceManager` (`ComputeLease`). Multiple Whisper models or heavy Ollama inference never run concurrently.
- **Policy propagation:** Child per-media runs inherit the parent batch run's resolved `ProcessingPolicy` overrides cleanly (rule pack, Whisper model, VAD flag, language, brand/export settings).
- **Per-media failure isolation:** If one asset fails (for example, corrupt media, deleted source, or transcription exception), its `pipeline_run_media` row records `status = 'failed'` with a redacted error code/message, and the batch runner continues processing remaining healthy assets.
- **Ambiguous audio handling:** Assets with multiple audio tracks pause individually with `waiting_for_input` while other assets continue; parent status reports `waiting_for_input` if any items await user selection and none failed outright, `failed` only if every item failed, or `completed` once healthy items finish.
- **Duplicate prevention:** `find_active_run()` blocks starting two concurrent batch runs for the same project (`409 Conflict`). Stage E creates clip work items idempotently (`create_or_get_work_item_from_candidate`).
- **Cooperative cancellation:** Cancelling the parent batch run sets the shared `threading.Event` and stops before starting the next asset.
- **Startup recovery:** In-flight `pipeline_run_media` rows are marked `interrupted` alongside the parent batch run on restart.
