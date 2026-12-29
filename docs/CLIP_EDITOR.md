# Non-Destructive Clip Editor — CutVera (Phase 6)

## Architecture
The editor (`EditorPage.tsx` + `app/workspace/editor_service.py`) focuses on repeatable short-form clipping adjustments without attempting to clone Premiere/Resolve.

## Non-Destructive Data Layers
- **Canonical transcript untouched:** Word edits are stored in `caption_overrides` (`transcript_word_id`, `original_text`, `override_text`, `hidden`). Phase 3 `transcript_words` rows are **never** mutated.
- **Edit draft (`clip_edit_drafts`):** Autosaves with `1.5 s` debounce plus explicit `Save Draft` / `Ctrl+S` and a 20-step local undo stack (`Ctrl+Z`).
- **Crop keyframes (`crop_keyframes`):** Normalized `[0..1]` keyframe rectangles stored separately and passed into `LayoutRequest.manual_keyframes` during rendering.
- **Append-only revisions:** Clicking **Create Render Revision** or **Render Preview** creates a new `render_revisions` record via Phase 5 `RenderPipeline.render_interval()` under `ComputeLease("transcode")` while preserving all earlier and approved revisions.

## Safe Pause-Snapping (`0.5 s` Cap)
`POST /api/editor/{work_item_id}/snap-preview` delegates directly to Phase 3 `app.transcription.pause_analysis.snap_boundary()` using `[pause].max_snap_sec = 0.5`. The UI shows both **Requested** and **Resolved** boundaries plus `start_reason`/`end_reason` and flags `review_required` when no safe pause exists within `0.5 s`.

## Video Preview & Revision Comparison
- HTML5 `<video>` streams directly from `/api/media/{media_asset_id}/stream` (HTTP `206 Partial Content` Range support) with trimmed-region playback stopping cleanly at `draft.end_sec`.
- Any two completed revisions under the same render spec can be compared side-by-side via `/api/renders/{revision_id}/stream`.
