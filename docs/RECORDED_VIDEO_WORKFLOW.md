# Recorded-Video Production Workflow

CutVera's recorded-video workflow moves paid client work through strict human-controlled stages on one local Windows workstation:

`Client → Project → Media Import → Audio Selection → Transcription + VAD → L1 Moment Detection → Candidate Ranking → Human Selection → Editing → Rendering → QA → Human Approval → Verified Delivery`

## Step-by-Step Operation

1. **Create Client & Project:** Assign a default client brand kit (`BrandProfile@vN`) and export profile. Create a project inheriting those defaults (or explicitly overriding them).
2. **Import Media:** Upload via the chunked browser uploader (`Media Library`) or import locally via `python -m app media import "<path>"`. Attach the asset to the project.
3. **Start Pipeline (`Process Project`):**
   - Single-stream videos auto-select the sole audio track (recording `single_audio_stream_auto_selected`).
   - Multi-stream videos pause at `waiting_for_input` (`audio_track_selection_required`). Choose the creator microphone or primary mix track in Project Detail (or CLI `--audio-stream-index`) and resume.
4. **Automatic Analysis (Stages C–E):** Runs local `faster-whisper` (`large-v3-turbo` CUDA when available, CPU INT8 fallback) + Silero VAD v5 ONNX CPU + deterministic L1 evidence detection (no cloud APIs, AI advisory disabled by default). Populates project `clip_work_items` without duplicating candidates and pauses at `candidate_selection_required` (never auto-renders).
5. **Select, Edit & Render (Stages F–H):** Pick candidates in Project Detail or open them in the Editor to adjust start/end boundaries (pause-snapping), layout, manual crops/keyframes, caption overrides, profanity masking, brand kit, or export preset. Render jobs run sequentially and produce a `RenderQAReport` (`PASS`, `WARNING`, `REVIEW_REQUIRED`, or `FAILED`) and a `2×2` contact sheet.
6. **Human Approval Gate (Stage I):** A high editorial score **never** approves a clip. Reviewers must explicitly approve a specific render revision (or request revisions / reject / reopen in editor).
7. **Verified Delivery (Stage J):** Packaging creates an immutable folder + optional ZIP with SHA-256 manifest, client/project association, brand version, export profile version, and render revision metadata. `DeliveryService` strictly refuses clips that are not approved or whose QA status is `REVIEW_REQUIRED` / `FAILED`.
8. **Project Completion:** A project is never marked `delivered` simply because a render finished; workflow transitions require verified delivery packages.

## Verified Scope vs. Out of Scope

- **Implemented:** Recorded-file ingestion, local transcription/VAD, L1 detection, non-destructive editing, 9:16 rendering, QA, approvals, verified ZIP/folder delivery, and batch isolation.
- **Not Implemented (Later Phases):** OBS live capture, Replay Buffer, live YouTube chat/audio triggers, YouTube OAuth, automatic public publishing, cloud rendering, multi-tenant SaaS auth, or external client portals.
