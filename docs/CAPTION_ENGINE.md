# Animated Word-Level Caption Engine (`app/rendering/captions.py`)

**Phase:** 5  
**Renderer:** ASS v4+ burned in via FFmpeg 9.1 `libass` (`ass` filter).

---

## 1. Key Capabilities

- **Word-Level Synchronization:** Converts Phase 3 transcript word timestamps from original media timeline → clip-relative `[0, clip_duration]`.
- **No Fabricated Timings:** Words missing timestamps, non-finite, zero-length (`< 0.02 s`), or out-of-order are **excluded** from animated events and preserved in `excluded_review_text` with `review_required = True`. Subsequent words are never silently shifted.
- **Stable Grouping & Emphasis:** Default `3` words per group (configurable `1–8`, brand-overridable, breaks cleanly on terminal punctuation `. ! ? ।`). Fixed bottom-center anchor (`Alignment=2`) prevents jumping. Active spoken word highlights with `#RRGGBB -> &HAABBGGRR&` color + subtle pop (`\fscx108\fscy108\t(0,80,\fscx100\fscy100)`).
- **Unicode & Devanagari Support:** Detects Devanagari automatically via `script_analysis.classify_script()`, switches font to `Nirmala UI` (`C:\Windows\Fonts\Nirmala.ttc` verified on host), applies per-token `\fn` fallback inside mixed Roman Hinglish + Devanagari groups, and writes UTF-8 with BOM (`utf-8-sig`) so Windows `libass` shapes Devanagari cleanly. Canonical transcripts are never silently transliterated or modified.
- **Profanity Masking:** Optional word-boundary-safe masking (`damn` → `d***`) toggled per brand or globally.
- **Safe-Area Margins:** Defaults `MarginL=MarginR=80`, `MarginV=340` (`PlayRes 1080×1920`), top brand-tag safe margin `160 px`. Checks overlap against declared protected regions.

---

## 2. Security Controls

- `escape_ass_text()` strips all ASCII control characters (`0x00–0x1F`, `0x7F`) and replaces `\`, `{`, `}` (`⁄`, `(`, `)`) so **zero injected ASS override tags** (`{\pos`, `{\fn`, `\N`) can parse.
- `validate_font_allowlist()` restricts explicit font files to `[captions].font_allowlist_dirs` (default `['C:\\Windows\\Fonts']`).
- Subtitle files are written strictly to `data/temp/caps_<revision_id>.ass` and cleaned up in a `finally` block.
