# Automated Render QA & Visual Verification (`app/rendering/qa.py`)

**Phase:** 5  
**Principle:** Never claim a render is client-ready solely because FFmpeg returned exit code `0`.

---

## 1. QA Status Levels

| Status | Meaning |
| --- | --- |
| `PASS` | All technical & visual automated checks passed (still recommend spot-check before client delivery) |
| `WARNING` | Playable deliverable with minor drift (e.g. near-silence output, loudness outside tolerance, partial dark scene) |
| `REVIEW_REQUIRED` | Ambiguous framing/tracking, degraded layout, excluded caption words, missing brand logo, or `>= 85%` black frames — human inspection mandatory |
| `FAILED` | Unreadable/empty/missing output, wrong resolution/aspect ratio, missing video/audio stream, caption exceeding duration, or crop out of source bounds |

---

## 2. Checks Executed on Every Render

**Technical Checks:** `output_exists`, `file_size` (`<= 500 MiB` default), `ffprobe_readable`, `container` (`mp4`), `resolution`, `aspect_ratio` (`±0.02`), `frame_rate` (`±1 fps`), `duration` (`±0.35 s`), `video_stream`, `audio_stream`, `loudness` (real FFmpeg pass-1 EBU R128/loudnorm measurement vs target `±2.0 LU`).

**Visual / Composition Checks:** `crop_bounds`, `black_frames` (`blackdetect=d=0.5:pix_th=0.10`), `layout_and_tracking`, `caption_safe_margins`, `caption_protected_overlap`, `caption_timing_bounds`, `caption_excluded_words`, `brand_logo`.

**Contact Sheet Artifact:** Generates a lightweight `2×2` PNG thumbnail grid (`rev_<NNN>_contact.png`, zero OCR) alongside each render when `generate_contact_sheet = true`.
