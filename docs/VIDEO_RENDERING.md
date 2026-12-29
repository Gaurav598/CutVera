# Video Rendering Engine & Audio Processing

**Phase:** 5  
**Modules:** [`ffmpeg_builder.py`](../app/rendering/ffmpeg_builder.py), [`audio.py`](../app/rendering/audio.py), [`pipeline.py`](../app/rendering/pipeline.py)

---

## 1. Non-Destructive Revision Flow

1. Validates source media (`data/media/originals/`), brand profile version, export profile version, and optional logo asset path.
2. Allocates a durable `render_specs` row + append-only `render_revisions` row (`revision_number + 1`, `supersedes_revision_id`). **Original media and approved exports are never modified or overwritten.**
3. Checks disk headroom via `DiskSpaceGuard` (`20/10 GiB` policy).
4. Optional YuNet ONNX CPU face detection & scene cuts (`portrait_fill` / `speaker_focus`) — never runs concurrently with Whisper.
5. Plans composition geometry (`layouts.py`).
6. Builds animated ASS captions (`captions.py`).
7. Measures loudness (`loudnorm=print_format=json`, pass 1) and builds audio chain (`audio.py`).
8. Builds typed FFmpeg `filter_complex` + argv array (`shell=False`, **zero raw user filter strings**).
9. Executes under `ComputeLease("transcode")` (1 active heavy render default), writes to `.mp4.part`, verifies via FFprobe, atomically promotes to `data/renders/<spec_id>/rev_<NNN>_<tag>.mp4`.
10. Runs automated `RenderQAReport` (`qa.py`) + optional `2×2` PNG contact sheet, records full manifest & QA in SQLite, cleans up temp ASS / `.part` files in `finally`.

---

## 2. Audio Output Chain (`audio.py`)

- Default targets (configurable per brand/export): **Integrated `-14.0 LUFS`**, **True Peak `-1.0 dBTP`**, `48 kHz`, AAC (`160–256 kbps`).
- Audio profiles: `broadcast_minus14` (`-14 / -1.0`), `podcast_minus16` (`-16 / -1.5`), `quiet_preserve` (`-18 / -1.5`).
- Two-pass linear `loudnorm` applied when valid pass-1 metrics are measured.
- **Near-Silence Guard:** Audio measuring `< -60.0 LUFS` skips aggressive amplification (`loudness_action = "skipped_near_silence"`).
- **Music Policy:** Background music is **never** added automatically and only mixes when explicitly supplied by the user (`amix=inputs=2:duration=first`).

---

## 3. CLI & API Controls

```powershell
python -m app render candidate <candidate-id> --brand apex_horizon --export-profile youtube_shorts --layout portrait_fit
python -m app render preview <candidate-id> --brand chaibyte_gaming
python -m app render inspect <revision-id>
python -m app render qa <revision-id>
python -m app render revisions <revision-id>
python -m app render batch <detection-run-id> --brand apex_horizon
```

Loopback API routes: `POST /api/candidates/{candidate_id}/renders`, `GET /api/renders/{revision_id}`, `/qa`, `/revisions`. Raw FFmpeg filter strings are strictly forbidden (`extra="forbid"`).
