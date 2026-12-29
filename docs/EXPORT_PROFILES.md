# Export Profiles (`app/rendering/profiles.py`)

**Phase:** 5  
**Table:** `export_profiles` (SQLite Migration v4, seeded idempotently).

---

## 1. Built-In Platform Presets

| `profile_id` | Resolution | FPS | Target / Max Video (kbps) | x264 CRF | NVENC CQ | Audio (AAC) | Faststart |
| --- | --- | ---: | --- | ---: | ---: | --- | --- |
| `youtube_shorts` *(default)* | `1080×1920` | `30` | `8000 / 12000` | `20` | `22` | `192k / 48 kHz` | Yes |
| `instagram_reels` | `1080×1920` | `30` | `7000 / 10000` | `21` | `23` | `160k / 48 kHz` | Yes |
| `tiktok` | `1080×1920` | `30` | `6500 / 9500` | `21` | `23` | `160k / 48 kHz` | Yes |
| `vertical_generic` | `1080×1920` | `30` | `8000 / 12000` | `20` | `22` | `192k / 48 kHz` | Yes |
| `client_master` | `1080×1920` | `60` | `16000 / 24000` | `18` | `19` | `256k / 48 kHz` | Yes |

All presets output MP4 (`H.264`, `yuv420p`, `AAC`, `-movflags +faststart`).

## 2. Resource-Aware Encoding Policy

- Default encoder mode: `auto` → uses verified **`h264_nvenc`** (`preset=p4`, VBR CQ) with automatic fallback to **`libx264`** (`preset=medium`). Preview mode renders half-resolution (`540×960`) with `p1` / `ultrafast` and `+6` CQ/CRF offset.
- Actual `encoder_used` and `fallback_used` are recorded on every `render_revisions` row and manifest.
- Default concurrency limit: `1` active heavy transcode (`ComputeLease("transcode")`).

```powershell
python -m app export-profiles list
```
