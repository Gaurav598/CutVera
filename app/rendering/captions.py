"""Professional word-synchronized ASS/libass caption engine with 7 presets & safety checks.

- Converts original media timestamps -> clip-relative [0, duration] without fabricating timing.
- Supports 7 editorial caption style presets, keyword emphasis, background boxes, and
  optional speaker-specific styling when real speaker metadata is supplied.
- Supports Roman Latin, Roman-script Hinglish, Devanagari fallback (Nirmala UI), and emoji.
- Strictly neutralizes ASS control characters to prevent subtitle tag injection.
- Never silently transliterates or mutates canonical transcripts.
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from app.config import CaptionSection
from app.rendering.edl import (
    CaptionAnimationPreset,
    CaptionDensityPreset,
    CaptionStyleConfig,
    CaptionStylePresetId,
    SpeakerCaptionStyle,
)
from app.transcription.script_analysis import classify_script

_EMOJI_STRIP_RE = re.compile(
    r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\u200d\ufe0f]+",
    flags=re.UNICODE,
)


@dataclass(frozen=True)
class CaptionWordInput:
    text: str
    start_sec: float | None
    end_sec: float | None
    display_override: str | None = None  # Human edit override (never alters canonical transcript).
    speaker_label: str | None = None  # Optional verified speaker tag (never fabricated).


@dataclass(frozen=True)
class CaptionStylePresetSpec:
    preset_id: CaptionStylePresetId
    display_name: str
    description: str
    words_per_group: int
    font_size: int
    bold: bool
    primary_color_hex: str
    highlight_color_hex: str
    outline_color_hex: str
    back_color_hex: str
    box_enabled: bool
    box_opacity: float
    outline_width: float
    shadow_depth: float
    pop_scale_pct: int
    animation_preset: CaptionAnimationPreset
    density_preset: CaptionDensityPreset
    max_chars_per_line: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


CAPTION_STYLE_PRESETS: dict[CaptionStylePresetId, CaptionStylePresetSpec] = {
    "clean_creator": CaptionStylePresetSpec(
        preset_id="clean_creator",
        display_name="Clean Creator",
        description="Crisp white creator typography with restrained yellow active-word emphasis.",
        words_per_group=3,
        font_size=64,
        bold=True,
        primary_color_hex="#FFFFFF",
        highlight_color_hex="#FBBF24",
        outline_color_hex="#000000",
        back_color_hex="#000000",
        box_enabled=False,
        box_opacity=0.0,
        outline_width=4.0,
        shadow_depth=2.0,
        pop_scale_pct=106,
        animation_preset="pop_active",
        density_preset="balanced",
        max_chars_per_line=24,
    ),
    "word_highlight": CaptionStylePresetSpec(
        preset_id="word_highlight",
        display_name="Word Highlight",
        description="Classic vertical active-word highlight synced directly to word timestamps.",
        words_per_group=3,
        font_size=66,
        bold=True,
        primary_color_hex="#FFFFFF",
        highlight_color_hex="#FFD400",
        outline_color_hex="#000000",
        back_color_hex="#000000",
        box_enabled=False,
        box_opacity=0.0,
        outline_width=4.0,
        shadow_depth=2.0,
        pop_scale_pct=108,
        animation_preset="pop_active",
        density_preset="balanced",
        max_chars_per_line=24,
    ),
    "gaming_emphasis": CaptionStylePresetSpec(
        preset_id="gaming_emphasis",
        display_name="Gaming Emphasis",
        description="High-contrast punchy captions designed to stay readable over fast gameplay.",
        words_per_group=2,
        font_size=70,
        bold=True,
        primary_color_hex="#F8FAFC",
        highlight_color_hex="#FACC15",
        outline_color_hex="#000000",
        back_color_hex="#0F172A",
        box_enabled=False,
        box_opacity=0.0,
        outline_width=5.2,
        shadow_depth=2.5,
        pop_scale_pct=112,
        animation_preset="pop_active",
        density_preset="punchy",
        max_chars_per_line=20,
    ),
    "podcast_interview": CaptionStylePresetSpec(
        preset_id="podcast_interview",
        display_name="Podcast / Interview",
        description="Translucent dark backing box with calm cyan active-word emphasis for conversation.",
        words_per_group=4,
        font_size=60,
        bold=True,
        primary_color_hex="#FFFFFF",
        highlight_color_hex="#38BDF8",
        outline_color_hex="#020617",
        back_color_hex="#0F172A",
        box_enabled=True,
        box_opacity=0.62,
        outline_width=2.8,
        shadow_depth=1.0,
        pop_scale_pct=103,
        animation_preset="subtle_fade",
        density_preset="balanced",
        max_chars_per_line=28,
    ),
    "educational": CaptionStylePresetSpec(
        preset_id="educational",
        display_name="Educational Subtitles",
        description="Steady dark-boxed subtitles optimized for clarity and multi-sentence explanations.",
        words_per_group=5,
        font_size=54,
        bold=False,
        primary_color_hex="#FFFFFF",
        highlight_color_hex="#34D399",
        outline_color_hex="#0F172A",
        back_color_hex="#0F172A",
        box_enabled=True,
        box_opacity=0.72,
        outline_width=2.0,
        shadow_depth=1.0,
        pop_scale_pct=100,
        animation_preset="subtle_fade",
        density_preset="balanced",
        max_chars_per_line=32,
    ),
    "minimal_editorial": CaptionStylePresetSpec(
        preset_id="minimal_editorial",
        display_name="Minimal Editorial",
        description="Understated refined subtitles with minimal motion for documentary or calm formats.",
        words_per_group=4,
        font_size=52,
        bold=False,
        primary_color_hex="#F8FAFC",
        highlight_color_hex="#E2E8F0",
        outline_color_hex="#020617",
        back_color_hex="#020617",
        box_enabled=False,
        box_opacity=0.0,
        outline_width=2.2,
        shadow_depth=1.2,
        pop_scale_pct=100,
        animation_preset="none",
        density_preset="minimal",
        max_chars_per_line=30,
    ),
    "bold_shortform": CaptionStylePresetSpec(
        preset_id="bold_shortform",
        display_name="Bold Short-Form",
        description="Heavy-stroke high-impact two-word phrasing for energetic commentary or reactions.",
        words_per_group=2,
        font_size=74,
        bold=True,
        primary_color_hex="#FFFFFF",
        highlight_color_hex="#FB7185",
        outline_color_hex="#000000",
        back_color_hex="#000000",
        box_enabled=False,
        box_opacity=0.0,
        outline_width=5.5,
        shadow_depth=3.0,
        pop_scale_pct=114,
        animation_preset="pop_active",
        density_preset="punchy",
        max_chars_per_line=18,
    ),
}


def list_caption_style_presets() -> list[dict[str, Any]]:
    return [p.to_dict() for p in CAPTION_STYLE_PRESETS.values()]


def get_caption_style_preset(preset_id: str | None) -> CaptionStylePresetSpec:
    key = (preset_id or "word_highlight").strip().lower()
    if key in CAPTION_STYLE_PRESETS:
        return CAPTION_STYLE_PRESETS[key]  # type: ignore[index]
    return CAPTION_STYLE_PRESETS["word_highlight"]


@dataclass(frozen=True)
class CaptionStyle:
    latin_font: str = "Arial"
    devanagari_font: str = "Nirmala UI"
    font_size: int = 66
    bold: bool = True
    primary_color_hex: str = "#FFFFFF"
    highlight_color_hex: str = "#FFD400"
    outline_color_hex: str = "#000000"
    back_color_hex: str = "#000000"
    outline_width: float = 4.0
    shadow_depth: float = 2.0
    margin_l: int = 80
    margin_r: int = 80
    margin_v: int = 340
    alignment: int = 2  # bottom-center fixed anchor (stable multi-line positioning)
    pop_scale_pct: int = 108
    # Phase 13 additive options (defaults preserve exact Phase 5 behavior):
    style_preset: CaptionStylePresetId = "word_highlight"
    animation_preset: CaptionAnimationPreset = "pop_active"
    density_preset: CaptionDensityPreset = "balanced"
    box_enabled: bool = False
    box_opacity: float = 0.62
    max_chars_per_line: int = 26
    max_lines: int = 2
    emphasis_keywords: tuple[str, ...] = ()
    speaker_styles: Mapping[str, SpeakerCaptionStyle] | None = None
    preserve_punctuation: bool = True
    allow_emoji: bool = True
    brand_tag_margin_top_px: int | None = None


@dataclass(frozen=True)
class CaptionBuildResult:
    ass_path: Path | None
    event_count: int
    group_count: int
    excluded_word_count: int
    excluded_review_text: tuple[str, ...]
    uses_devanagari: bool
    max_event_end_sec: float
    safe_margin_ok: bool
    protected_region_overlap: bool
    review_required: bool
    warnings: tuple[str, ...]
    # Phase 13 diagnostics (defaulted for backwards compatibility):
    style_preset: str = "word_highlight"
    animation_preset: str = "pop_active"
    density_preset: str = "balanced"
    box_enabled: bool = False
    line_overflow_count: int = 0
    max_line_chars_seen: int = 0
    face_overlap_detected: bool = False
    font_size_readable: bool = True
    keyword_emphasis_count: int = 0
    speaker_styled_count: int = 0
    active_font_name: str = "Arial"
    caption_band_norm: tuple[float, float, float, float] = (0.08, 0.72, 0.84, 0.14)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "ass_path": str(self.ass_path) if self.ass_path else None}


def resolve_caption_style(
    *,
    cfg: CaptionStyleConfig,
    caption_section: CaptionSection,
    latin_font: str,
    devanagari_font: str,
    base_primary_hex: str,
    base_highlight_hex: str,
    base_outline_hex: str,
    brand_tag_margin_top_px: int | None = None,
    is_preview: bool = False,
) -> tuple[CaptionStyle, int]:
    """Combine a caption preset, appearance base colors/fonts, and explicit EDL overrides."""
    preset = get_caption_style_preset(cfg.style_preset)
    density_wpg = {"minimal": max(preset.words_per_group, 4), "balanced": preset.words_per_group, "punchy": min(preset.words_per_group, 2)}
    wpg = cfg.words_per_group if cfg.words_per_group is not None else density_wpg.get(cfg.density_preset, preset.words_per_group)
    wpg = max(1, min(8, int(wpg)))

    full_fs = cfg.font_size if cfg.font_size is not None else preset.font_size
    eff_fs = max(28, full_fs // 2) if is_preview else full_fs
    bold = (cfg.font_weight == "bold") if cfg.font_weight is not None else preset.bold
    margin_v_full = cfg.position_y_margin_px if cfg.position_y_margin_px is not None else caption_section.safe_margin_bottom_px
    margin_v = max(110, margin_v_full // 2) if is_preview else margin_v_full

    style = CaptionStyle(
        latin_font=cfg.latin_font or latin_font,
        devanagari_font=cfg.devanagari_font or devanagari_font,
        font_size=eff_fs,
        bold=bold,
        primary_color_hex=cfg.primary_color or base_primary_hex or preset.primary_color_hex,
        highlight_color_hex=cfg.highlight_color or base_highlight_hex or preset.highlight_color_hex,
        outline_color_hex=cfg.outline_color or base_outline_hex or preset.outline_color_hex,
        back_color_hex=cfg.box_color or preset.back_color_hex,
        outline_width=cfg.outline_width if cfg.outline_width is not None else preset.outline_width,
        shadow_depth=cfg.shadow_depth if cfg.shadow_depth is not None else preset.shadow_depth,
        margin_l=caption_section.safe_margin_x_px,
        margin_r=caption_section.safe_margin_x_px,
        margin_v=margin_v,
        pop_scale_pct=preset.pop_scale_pct,
        style_preset=preset.preset_id,
        animation_preset=cfg.animation_preset or preset.animation_preset,
        density_preset=cfg.density_preset or preset.density_preset,
        box_enabled=cfg.box_enabled if cfg.box_enabled is not None else preset.box_enabled,
        box_opacity=cfg.box_opacity if cfg.box_opacity is not None else preset.box_opacity,
        max_chars_per_line=cfg.max_chars_per_line or preset.max_chars_per_line,
        max_lines=cfg.max_lines,
        emphasis_keywords=tuple(cfg.emphasis_keywords),
        speaker_styles=cfg.speaker_styles or None,
        preserve_punctuation=cfg.preserve_punctuation,
        allow_emoji=cfg.allow_emoji,
        brand_tag_margin_top_px=brand_tag_margin_top_px,
    )
    return style, wpg


def hex_to_ass_color(hex_rgb: str, *, alpha: int = 0) -> str:
    """Convert `#RRGGBB` to ASS `&HAABBGGRR&` color notation (alpha 0=opaque, 255=transparent)."""
    cleaned = (hex_rgb or "#FFFFFF").strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", cleaned):
        cleaned = "FFFFFF"
    rr = cleaned[0:2].upper()
    gg = cleaned[2:4].upper()
    bb = cleaned[4:6].upper()
    aa = f"{max(0, min(255, int(alpha))):02X}"
    return f"&H{aa}{bb}{gg}{rr}&"


def escape_ass_text(raw: str) -> str:
    """Neutralize ASS override tags, braces, backslashes, and control newlines."""
    text = str(raw or "")
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    text = text.replace("\\", "⁄").replace("{", "(").replace("}", ")")
    return re.sub(r"\s+", " ", text).strip()


def mask_profanity(text: str, terms: Sequence[str]) -> str:
    """Apply word-boundary-safe profanity masking without altering non-matching words."""
    out = text
    for term in terms:
        cleaned = str(term or "").strip()
        if not cleaned or len(cleaned) < 2:
            continue
        pattern = re.compile(rf"(?<!\w){re.escape(cleaned)}(?!\w)", flags=re.IGNORECASE | re.UNICODE)

        def _mask(match: re.Match[str]) -> str:
            w = match.group(0)
            return w[0] + ("*" * max(2, len(w) - 1))

        out = pattern.sub(_mask, out)
    return out


def validate_font_allowlist(font_dirs: Sequence[str], candidate_font_path: Path | None) -> bool:
    """Ensure any explicit font file path stays inside configured allowlisted directories."""
    if candidate_font_path is None:
        return True
    resolved = candidate_font_path.resolve()
    for d in font_dirs:
        root = Path(d).resolve()
        try:
            resolved.relative_to(root)
            return resolved.is_file()
        except ValueError:
            continue
    return False


def _fmt_ass_time(sec: float) -> str:
    total_cs = max(0, int(round(sec * 100.0)))
    cs = total_cs % 100
    total_s = total_cs // 100
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _wrap_tokens(tokens: Sequence[str], max_chars_per_line: int) -> list[list[int]]:
    """Greedily wrap token indices into balanced visual lines without breaking words."""
    lines: list[list[int]] = []
    cur: list[int] = []
    cur_len = 0
    for idx, tok in enumerate(tokens):
        add_len = len(tok) + (1 if cur else 0)
        if cur and cur_len + add_len > max_chars_per_line:
            lines.append(cur)
            cur = [idx]
            cur_len = len(tok)
        else:
            cur.append(idx)
            cur_len += add_len
    if cur:
        lines.append(cur)
    return lines


def _is_emphasis_keyword(token: str, keyword_set: set[str]) -> bool:
    if not keyword_set:
        return False
    stripped = re.sub(r"[^\w\u0900-\u097F]+", "", token.lower())
    return bool(stripped and stripped in keyword_set)


def _rects_overlap_norm(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return not ((ax + aw) <= bx or (bx + bw) <= ax or (ay + ah) <= by or (by + bh) <= ay)


def build_ass_captions(
    *,
    words: Sequence[CaptionWordInput],
    clip_start_sec: float,
    clip_end_sec: float,
    out_width: int,
    out_height: int,
    output_ass_path: Path,
    style: CaptionStyle,
    caption_cfg: CaptionSection,
    protected_regions_norm: Sequence[tuple[float, float, float, float]] = (),
    face_boxes_norm: Sequence[tuple[float, float, float, float]] = (),
    brand_tag: str = "",
    extra_ass_styles: Sequence[str] = (),
    extra_ass_events: Sequence[str] = (),
) -> CaptionBuildResult:
    """Group, wrap, validate, escape & write an animated ASS subtitle file (+ optional motion events)."""
    clip_dur = max(0.1, float(clip_end_sec) - float(clip_start_sec))
    words_per_group = max(1, min(8, int(caption_cfg.words_per_group)))
    warnings: list[str] = []

    valid_words: list[tuple[str, float, float, str | None]] = []
    excluded_texts: list[str] = []
    uses_devanagari = False

    for w in words:
        raw_disp = w.display_override if w.display_override is not None else w.text
        if not style.allow_emoji:
            raw_disp = _EMOJI_STRIP_RE.sub("", raw_disp)
        if not style.preserve_punctuation:
            raw_disp = re.sub(r"[,;:]+$", "", raw_disp)
        cleaned = escape_ass_text(raw_disp)
        if not cleaned:
            continue
        if caption_cfg.profanity_masking and caption_cfg.profanity_terms:
            cleaned = mask_profanity(cleaned, caption_cfg.profanity_terms)
        if w.start_sec is None or w.end_sec is None:
            excluded_texts.append(cleaned)
            continue
        if not (math.isfinite(w.start_sec) and math.isfinite(w.end_sec)):
            excluded_texts.append(cleaned)
            continue
        rel_s = float(w.start_sec) - float(clip_start_sec)
        rel_e = float(w.end_sec) - float(clip_start_sec)
        if rel_e <= 0.0 or rel_s >= clip_dur:
            continue
        rel_s_c = max(0.0, rel_s)
        rel_e_c = min(clip_dur, rel_e)
        if rel_e_c - rel_s_c < 0.02:
            excluded_texts.append(cleaned)
            continue
        if valid_words and rel_s_c + 1e-4 < valid_words[-1][1]:
            excluded_texts.append(cleaned)
            warnings.append(f"Excluded out-of-order word '{cleaned[:24]}'.")
            continue
        sc = classify_script(cleaned)
        if sc.has_devanagari:
            uses_devanagari = True
        valid_words.append((cleaned, round(rel_s_c, 3), round(rel_e_c, 3), w.speaker_label))

    # Group words into stable display chunks (break on terminal punctuation or speaker change).
    groups: list[list[tuple[str, float, float, str | None]]] = []
    cur: list[tuple[str, float, float, str | None]] = []
    for item in valid_words:
        if cur and item[3] and cur[-1][3] and item[3] != cur[-1][3]:
            groups.append(cur)
            cur = []
        cur.append(item)
        ends_sent = item[0].endswith((".", "!", "?", "।"))
        if len(cur) >= words_per_group or (ends_sent and len(cur) >= 1):
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)

    active_font = style.devanagari_font if uses_devanagari else style.latin_font
    primary_ass = hex_to_ass_color(style.primary_color_hex)
    highlight_ass = hex_to_ass_color(style.highlight_color_hex)
    outline_ass = hex_to_ass_color(style.outline_color_hex)

    # BorderStyle=3 renders a clean opaque/translucent box behind caption text via OutlineColour.
    border_style = 3 if style.box_enabled else 1
    if style.box_enabled:
        box_alpha = int(round((1.0 - max(0.05, min(1.0, style.box_opacity))) * 255))
        box_ass = hex_to_ass_color(style.back_color_hex, alpha=box_alpha)
        style_outline_ass = box_ass
        style_back_ass = box_ass
        eff_outline = max(6.0, style.font_size * 0.14)
        eff_shadow = 0.0
    else:
        style_outline_ass = outline_ass
        style_back_ass = hex_to_ass_color(style.back_color_hex, alpha=0x80)
        eff_outline = style.outline_width
        eff_shadow = style.shadow_depth

    bold_flag = -1 if style.bold else 0
    margin_l = max(caption_cfg.safe_margin_x_px, int(style.margin_l))
    margin_r = max(caption_cfg.safe_margin_x_px, int(style.margin_r))
    # Preserve preview scaling safely while enforcing full-res vertical safe floor.
    min_bottom_floor = 110 if out_height <= 1000 else 220
    margin_v = max(min_bottom_floor, int(style.margin_v))
    safe_ok = margin_l >= (40 if out_width <= 600 else 60) and margin_r >= (40 if out_width <= 600 else 60) and margin_v >= min_bottom_floor

    # Readability floor prevents tiny illegible subtitles.
    min_readable_fs = 24 if out_height <= 1000 else 40
    font_readable = style.font_size >= min_readable_fs
    if not font_readable:
        warnings.append(f"Caption font size {style.font_size}px below readability floor {min_readable_fs}px.")

    # Compute normalized caption band for protected/face obstruction checks.
    est_band_h = min(0.45, (style.font_size * (style.max_lines + 0.5)) / max(1, out_height))
    band_bot = 1.0 - (margin_v / max(1, out_height))
    band_top = max(0.0, band_bot - est_band_h)
    band_x = margin_l / max(1, out_width)
    band_w = max(0.1, 1.0 - (margin_l + margin_r) / max(1, out_width))
    caption_band = (round(band_x, 4), round(band_top, 4), round(band_w, 4), round(max(0.02, band_bot - band_top), 4))

    protected_overlap = False
    for px, py, pw, ph in protected_regions_norm:
        if _rects_overlap_norm(caption_band, (px, py, pw, ph)):
            protected_overlap = True
            warnings.append("Caption band overlaps a configured protected/HUD region.")
            break

    face_overlap = False
    for fx, fy, fw, fh in face_boxes_norm:
        if _rects_overlap_norm(caption_band, (fx, fy, fw, fh)):
            face_overlap = True
            warnings.append("Caption band may overlap a detected face region; review framing or raise margin.")
            break

    brand_top = (
        max(24, int(style.brand_tag_margin_top_px))
        if style.brand_tag_margin_top_px is not None
        else caption_cfg.safe_margin_top_px
    )
    if out_height <= 1000 and style.brand_tag_margin_top_px is not None:
        brand_top = max(20, brand_top // 2)
    brand_fs = 18 if out_height <= 1000 else 30

    header = [
        "[Script Info]",
        "Title: CutVera Captions",
        "ScriptType: v4.00+",
        f"PlayResX: {int(out_width)}",
        f"PlayResY: {int(out_height)}",
        "WrapStyle: 2",  # manual deterministic line-wrapping below avoids ragged overflow
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{escape_ass_text(active_font)},{int(style.font_size)},{primary_ass},{highlight_ass},"
        f"{style_outline_ass},{style_back_ass},{bold_flag},0,0,0,100,100,0,0,{border_style},{eff_outline:.1f},"
        f"{eff_shadow:.1f},{int(style.alignment)},{margin_l},{margin_r},{margin_v},1",
        f"Style: BrandTag,{escape_ass_text(style.latin_font)},{brand_fs},{primary_ass},{highlight_ass},"
        f"{outline_ass},{hex_to_ass_color('#000000', alpha=0x90)},-1,0,0,0,100,100,1,0,1,2.2,1.0,8,60,60,{brand_top},1",
    ]
    header.extend(extra_ass_styles)
    header.extend(
        [
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )

    events: list[str] = list(extra_ass_events)
    max_end = 0.0
    pop = max(100, min(120, int(style.pop_scale_pct)))
    keyword_set = {k.lower() for k in style.emphasis_keywords if k.strip()}
    anim = style.animation_preset
    line_overflow_count = 0
    max_line_chars_seen = 0
    keyword_emphasis_count = 0
    speaker_styled_count = 0

    if brand_tag.strip():
        safe_tag = escape_ass_text(brand_tag)[:48]
        events.append(
            f"Dialogue: 2,0:00:00.00,{_fmt_ass_time(clip_dur)},BrandTag,,0,0,0,,{safe_tag}"
        )

    for grp in groups:
        tokens = [g[0] for g in grp]
        lines = _wrap_tokens(tokens, max(8, int(style.max_chars_per_line)))
        for ln in lines:
            line_chars = sum(len(tokens[i]) for i in ln) + max(0, len(ln) - 1)
            max_line_chars_seen = max(max_line_chars_seen, line_chars)
        if len(lines) > style.max_lines or any(
            sum(len(tokens[i]) for i in ln) + max(0, len(ln) - 1) > style.max_chars_per_line * 1.15
            for ln in lines
        ):
            line_overflow_count += 1

        grp_speaker = grp[0][3]
        spk_style = (
            style.speaker_styles.get(grp_speaker)
            if (grp_speaker and style.speaker_styles)
            else None
        )
        eff_grp_primary_ass = hex_to_ass_color(spk_style.primary_color) if (spk_style and spk_style.primary_color) else primary_ass
        eff_grp_highlight_ass = hex_to_ass_color(spk_style.highlight_color) if (spk_style and spk_style.highlight_color) else highlight_ass
        if spk_style is not None:
            speaker_styled_count += 1
        spk_prefix = (
            f"{escape_ass_text(spk_style.label_prefix)}: "
            if (spk_style and spk_style.label_prefix.strip())
            else ""
        )

        # Karaoke sweep emits one smooth event per group rather than per-word slices.
        if anim == "karaoke_sweep":
            grp_s = grp[0][1]
            grp_e = min(clip_dur, max(grp_s + 0.05, grp[-1][2]))
            max_end = max(max_end, grp_e)
            line_strs: list[str] = []
            for ln in lines:
                tok_parts: list[str] = []
                for idx in ln:
                    tok, w_s, w_e, _sp = grp[idx]
                    dur_cs = max(2, int(round((w_e - w_s) * 100)))
                    tok_script = classify_script(tok)
                    tok_font = style.devanagari_font if tok_script.has_devanagari else active_font
                    f_tag = f"\\fn{escape_ass_text(tok_font)}" if (uses_devanagari and tok_font != active_font) else ""
                    kw = _is_emphasis_keyword(tok, keyword_set)
                    if kw:
                        keyword_emphasis_count += 1
                    col = f"\\1c{eff_grp_highlight_ass}" if kw else ""
                    tok_parts.append(f"{{\\kf{dur_cs}{f_tag}{col}}}{tok}")
                line_strs.append(" ".join(tok_parts))
            full_text = f"{spk_prefix}" + "\\N".join(line_strs)
            events.append(
                f"Dialogue: 1,{_fmt_ass_time(grp_s)},{_fmt_ass_time(grp_e)},Default,,0,0,0,,{{\\fad(30,30)\\1c{highlight_ass}\\2c{primary_ass}}}{full_text}"
            )
            continue

        # Standard active-word synchronized slices across group duration.
        for active_idx, (_wtext, w_s, w_e, _sp) in enumerate(grp):
            slice_s = w_s
            if active_idx + 1 < len(grp):
                slice_e = max(slice_s + 0.02, min(clip_dur, grp[active_idx + 1][1]))
            else:
                slice_e = min(clip_dur, max(slice_s + 0.02, w_e))
            if slice_e <= slice_s:
                continue
            max_end = max(max_end, slice_e)

            line_strs = []
            for ln in lines:
                parts: list[str] = []
                for j in ln:
                    tok = tokens[j]
                    tok_script = classify_script(tok)
                    tok_font = style.devanagari_font if tok_script.has_devanagari else active_font
                    font_prefix = f"\\fn{escape_ass_text(tok_font)}" if (uses_devanagari and tok_font != active_font) else ""
                    kw = _is_emphasis_keyword(tok, keyword_set)
                    if kw and active_idx == 0:
                        keyword_emphasis_count += 1

                    if j == active_idx:
                        if anim == "pop_active" and pop > 100:
                            parts.append(
                                f"{{\\c{eff_grp_highlight_ass}\\fscx{pop}\\fscy{pop}\\t(0,85,\\fscx100\\fscy100){font_prefix}}}{tok}{{\\r}}"
                            )
                        elif anim == "highlight_box":
                            parts.append(
                                f"{{\\c{eff_grp_highlight_ass}\\b1{font_prefix}}}{tok}{{\\r}}"
                            )
                        elif anim == "none":
                            parts.append(f"{{\\c{eff_grp_highlight_ass}{font_prefix}}}{tok}{{\\r}}")
                        else:  # subtle_fade
                            parts.append(f"{{\\c{eff_grp_highlight_ass}{font_prefix}}}{tok}{{\\r}}")
                    elif kw:
                        parts.append(f"{{\\c{eff_grp_highlight_ass}\\b1{font_prefix}}}{tok}{{\\r}}")
                    elif font_prefix or spk_style is not None:
                        parts.append(f"{{\\c{eff_grp_primary_ass}{font_prefix}}}{tok}{{\\r}}")
                    else:
                        parts.append(tok)
                line_strs.append(" ".join(parts))

            fade_tag = "{\\fad(60,0)}" if (anim == "subtle_fade" and active_idx == 0) else ""
            body = f"{spk_prefix}" + "\\N".join(line_strs)
            events.append(
                f"Dialogue: 1,{_fmt_ass_time(slice_s)},{_fmt_ass_time(slice_e)},Default,,0,0,0,,{fade_tag}{body}"
            )

    if line_overflow_count > 0:
        warnings.append(f"{line_overflow_count} caption group(s) exceeded line limit ({style.max_lines}x{style.max_chars_per_line}).")

    output_ass_path.parent.mkdir(parents=True, exist_ok=True)
    output_ass_path.write_text("\n".join(header + events) + "\n", encoding="utf-8-sig")

    if excluded_texts:
        warnings.append(f"{len(excluded_texts)} word(s) excluded due to missing/invalid timestamps.")
    review_req = (
        bool(excluded_texts)
        or protected_overlap
        or face_overlap
        or not safe_ok
        or not font_readable
        or line_overflow_count > 0
    )
    return CaptionBuildResult(
        ass_path=output_ass_path,
        event_count=len(events),
        group_count=len(groups),
        excluded_word_count=len(excluded_texts),
        excluded_review_text=tuple(excluded_texts[:30]),
        uses_devanagari=uses_devanagari,
        max_event_end_sec=round(max_end, 4),
        safe_margin_ok=safe_ok,
        protected_region_overlap=protected_overlap,
        review_required=review_req,
        warnings=tuple(warnings),
        style_preset=style.style_preset,
        animation_preset=style.animation_preset,
        density_preset=style.density_preset,
        box_enabled=style.box_enabled,
        line_overflow_count=line_overflow_count,
        max_line_chars_seen=max_line_chars_seen,
        face_overlap_detected=face_overlap,
        font_size_readable=font_readable,
        keyword_emphasis_count=keyword_emphasis_count,
        speaker_styled_count=speaker_styled_count,
        active_font_name=active_font,
        caption_band_norm=caption_band,
    )
