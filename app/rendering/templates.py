"""Content-type composition & style template registry (Phase 13).

Templates define reusable vertical editing blueprints across clients without
hardcoding fictional example brands (e.g. apex_horizon, chaibyte_gaming).
A client brand kit overrides only the branding properties explicitly enabled.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from app.rendering.edl import (
    BrandingOverride,
    CaptionAnimationPreset,
    CaptionDensityPreset,
    CaptionStylePresetId,
    LayoutModeLiteral,
    MotionOverlayElement,
)
from app.rendering.profiles import BrandProfileSchema


@dataclass(frozen=True)
class ContentStyleTemplate:
    template_id: str
    display_name: str
    content_type: str
    description: str
    default_layout: LayoutModeLiteral
    blur_dim_brightness: float
    caption_style_preset: CaptionStylePresetId
    caption_animation_preset: CaptionAnimationPreset
    caption_density_preset: CaptionDensityPreset
    words_per_group: int
    latin_font: str
    devanagari_font: str
    font_size: int
    bold: bool
    primary_color: str
    highlight_color: str
    outline_color: str
    box_color: str
    box_enabled: bool
    box_opacity: float
    outline_width: float
    shadow_depth: float
    safe_margin_top_px: int
    safe_margin_bottom_px: int
    safe_margin_x_px: int
    watermark_top_pad_px: int
    default_audio_profile: str
    default_export_profile: str
    default_show_progress_bar: bool
    recommended_auto_zoom: bool
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ResolvedAppearance:
    template_id: str
    layout_mode: LayoutModeLiteral
    blur_dim_brightness: float
    latin_font: str
    devanagari_font: str
    font_size: int
    bold: bool
    primary_color: str
    highlight_color: str
    outline_color: str
    box_color: str
    box_enabled: bool
    box_opacity: float
    outline_width: float
    shadow_depth: float
    words_per_group: int
    watermark_tag: str
    watermark_top_pad_px: int
    audio_profile: str
    export_profile: str
    brand_applied_id: str | None


CONTENT_TEMPLATES: dict[str, ContentStyleTemplate] = {
    "gaming": ContentStyleTemplate(
        template_id="gaming",
        display_name="Gaming Vertical",
        content_type="gaming",
        description="High-clarity gameplay split or fit with punchy emphasis captions and optional progress indicator.",
        default_layout="stacked_split",
        blur_dim_brightness=-0.16,
        caption_style_preset="gaming_emphasis",
        caption_animation_preset="pop_active",
        caption_density_preset="punchy",
        words_per_group=2,
        latin_font="Arial",
        devanagari_font="Nirmala UI",
        font_size=70,
        bold=True,
        primary_color="#F8FAFC",
        highlight_color="#FACC15",
        outline_color="#000000",
        box_color="#0F172A",
        box_enabled=False,
        box_opacity=0.65,
        outline_width=5.0,
        shadow_depth=2.5,
        safe_margin_top_px=120,
        safe_margin_bottom_px=340,
        safe_margin_x_px=80,
        watermark_top_pad_px=56,
        default_audio_profile="broadcast_minus14",
        default_export_profile="youtube_shorts",
        default_show_progress_bar=True,
        recommended_auto_zoom=False,
        notes="Requires explicit facecam_roi for stacked_split/gaming_facecam; degrades safely to portrait_fit.",
    ),
    "podcast": ContentStyleTemplate(
        template_id="podcast",
        display_name="Podcast Clip",
        content_type="podcast",
        description="Refined speaker framing with legible conversational captions and subtle bottom progress bar.",
        default_layout="portrait_fill",
        blur_dim_brightness=-0.14,
        caption_style_preset="podcast_interview",
        caption_animation_preset="subtle_fade",
        caption_density_preset="balanced",
        words_per_group=3,
        latin_font="Arial",
        devanagari_font="Nirmala UI",
        font_size=62,
        bold=True,
        primary_color="#FFFFFF",
        highlight_color="#38BDF8",
        outline_color="#020617",
        box_color="#0F172A",
        box_enabled=True,
        box_opacity=0.58,
        outline_width=3.0,
        shadow_depth=1.5,
        safe_margin_top_px=120,
        safe_margin_bottom_px=320,
        safe_margin_x_px=90,
        watermark_top_pad_px=58,
        default_audio_profile="podcast_minus16",
        default_export_profile="youtube_shorts",
        default_show_progress_bar=True,
        recommended_auto_zoom=True,
        notes="Supports anonymous Track A / Track B selection and optional multi-face podcast split.",
    ),
    "interview": ContentStyleTemplate(
        template_id="interview",
        display_name="Interview / Two-Shot",
        content_type="interview",
        description="Preserves multi-person context on a dimmed blurred canvas with clean editorial subtitles.",
        default_layout="portrait_fit",
        blur_dim_brightness=-0.18,
        caption_style_preset="podcast_interview",
        caption_animation_preset="highlight_box",
        caption_density_preset="balanced",
        words_per_group=4,
        latin_font="Arial",
        devanagari_font="Nirmala UI",
        font_size=58,
        bold=True,
        primary_color="#F8FAFC",
        highlight_color="#60A5FA",
        outline_color="#020617",
        box_color="#020617",
        box_enabled=True,
        box_opacity=0.62,
        outline_width=2.5,
        shadow_depth=1.5,
        safe_margin_top_px=120,
        safe_margin_bottom_px=300,
        safe_margin_x_px=90,
        watermark_top_pad_px=58,
        default_audio_profile="podcast_minus16",
        default_export_profile="youtube_shorts",
        default_show_progress_bar=True,
        recommended_auto_zoom=False,
        notes="Avoids cropping away reaction speakers in two-shot frames.",
    ),
    "educational": ContentStyleTemplate(
        template_id="educational",
        display_name="Educational Explainer",
        content_type="educational",
        description="Full-context visual framing with steady high-legibility subtitle boxes and calm pacing.",
        default_layout="portrait_fit",
        blur_dim_brightness=-0.16,
        caption_style_preset="educational",
        caption_animation_preset="subtle_fade",
        caption_density_preset="balanced",
        words_per_group=5,
        latin_font="Arial",
        devanagari_font="Nirmala UI",
        font_size=54,
        bold=False,
        primary_color="#FFFFFF",
        highlight_color="#34D399",
        outline_color="#0F172A",
        box_color="#0F172A",
        box_enabled=True,
        box_opacity=0.72,
        outline_width=2.0,
        shadow_depth=1.0,
        safe_margin_top_px=120,
        safe_margin_bottom_px=300,
        safe_margin_x_px=92,
        watermark_top_pad_px=56,
        default_audio_profile="podcast_minus16",
        default_export_profile="youtube_shorts",
        default_show_progress_bar=True,
        recommended_auto_zoom=False,
        notes="Designed for slides, diagrams, or multi-sentence instructional explanations.",
    ),
    "commentary": ContentStyleTemplate(
        template_id="commentary",
        display_name="Creator Commentary",
        content_type="commentary",
        description="Subject-centered vertical crop with clean creator captions and restrained visual emphasis.",
        default_layout="portrait_fill",
        blur_dim_brightness=-0.12,
        caption_style_preset="clean_creator",
        caption_animation_preset="pop_active",
        caption_density_preset="balanced",
        words_per_group=3,
        latin_font="Arial",
        devanagari_font="Nirmala UI",
        font_size=64,
        bold=True,
        primary_color="#FFFFFF",
        highlight_color="#FBBF24",
        outline_color="#000000",
        box_color="#000000",
        box_enabled=False,
        box_opacity=0.0,
        outline_width=4.0,
        shadow_depth=2.0,
        safe_margin_top_px=120,
        safe_margin_bottom_px=330,
        safe_margin_x_px=84,
        watermark_top_pad_px=56,
        default_audio_profile="broadcast_minus14",
        default_export_profile="instagram_reels",
        default_show_progress_bar=False,
        recommended_auto_zoom=True,
        notes="Clean, minimal look suitable for talking-head commentary reels.",
    ),
    "reaction": ContentStyleTemplate(
        template_id="reaction",
        display_name="Reaction Clip",
        content_type="reaction",
        description="High-impact short-form vertical composition with bold word highlights and clear safe margins.",
        default_layout="portrait_fit",
        blur_dim_brightness=-0.18,
        caption_style_preset="bold_shortform",
        caption_animation_preset="pop_active",
        caption_density_preset="punchy",
        words_per_group=2,
        latin_font="Arial",
        devanagari_font="Nirmala UI",
        font_size=72,
        bold=True,
        primary_color="#FFFFFF",
        highlight_color="#FB7185",
        outline_color="#000000",
        box_color="#000000",
        box_enabled=False,
        box_opacity=0.0,
        outline_width=5.5,
        shadow_depth=3.0,
        safe_margin_top_px=120,
        safe_margin_bottom_px=350,
        safe_margin_x_px=80,
        watermark_top_pad_px=56,
        default_audio_profile="broadcast_minus14",
        default_export_profile="tiktok",
        default_show_progress_bar=True,
        recommended_auto_zoom=True,
        notes="Use portrait_fit when both source material and reaction face are visible.",
    ),
    "general_vertical": ContentStyleTemplate(
        template_id="general_vertical",
        display_name="General Vertical (Neutral)",
        content_type="general",
        description="Neutral client-agnostic vertical 9:16 blueprint preserving the full landscape frame by default.",
        default_layout="portrait_fit",
        blur_dim_brightness=-0.12,
        caption_style_preset="word_highlight",
        caption_animation_preset="pop_active",
        caption_density_preset="balanced",
        words_per_group=3,
        latin_font="Arial",
        devanagari_font="Nirmala UI",
        font_size=64,
        bold=True,
        primary_color="#FFFFFF",
        highlight_color="#FFD400",
        outline_color="#000000",
        box_color="#0F172A",
        box_enabled=False,
        box_opacity=0.0,
        outline_width=4.0,
        shadow_depth=2.0,
        safe_margin_top_px=120,
        safe_margin_bottom_px=340,
        safe_margin_x_px=80,
        watermark_top_pad_px=56,
        default_audio_profile="broadcast_minus14",
        default_export_profile="youtube_shorts",
        default_show_progress_bar=False,
        recommended_auto_zoom=False,
        notes="Safe default carrying zero client-specific brand identity.",
    ),
}


def get_template(template_id: str | None) -> ContentStyleTemplate:
    key = (template_id or "general_vertical").strip().lower()
    if key in CONTENT_TEMPLATES:
        return CONTENT_TEMPLATES[key]
    return CONTENT_TEMPLATES["general_vertical"]


def list_templates() -> list[dict[str, Any]]:
    return [t.to_dict() for t in CONTENT_TEMPLATES.values()]


def apply_brand_override_to_template(
    template: ContentStyleTemplate,
    brand: BrandProfileSchema | None,
    override: BrandingOverride | None = None,
) -> ResolvedAppearance:
    """Apply optional client brand properties onto a reusable template without coupling them."""
    eff_ov = override or BrandingOverride()
    primary = template.primary_color
    highlight = template.highlight_color
    outline = template.outline_color
    latin_font = template.latin_font
    devanagari_font = template.devanagari_font
    watermark = ""
    audio_profile = template.default_audio_profile
    export_profile = template.default_export_profile
    applied_id: str | None = None

    if brand is not None:
        applied_id = brand.brand_id
        if eff_ov.apply_colors:
            primary = brand.primary_color
            highlight = brand.highlight_color
            outline = brand.stroke_color
        if eff_ov.apply_fonts:
            latin_font = brand.caption_font
            devanagari_font = brand.caption_devanagari_font
        if eff_ov.apply_watermark:
            watermark = brand.brand_tag
        audio_profile = brand.default_audio_profile
        export_profile = brand.default_export_profile

    return ResolvedAppearance(
        template_id=template.template_id,
        layout_mode=template.default_layout,
        blur_dim_brightness=template.blur_dim_brightness,
        latin_font=latin_font,
        devanagari_font=devanagari_font,
        font_size=template.font_size,
        bold=template.bold,
        primary_color=primary,
        highlight_color=highlight,
        outline_color=outline,
        box_color=template.box_color,
        box_enabled=template.box_enabled,
        box_opacity=template.box_opacity,
        outline_width=template.outline_width,
        shadow_depth=template.shadow_depth,
        words_per_group=template.words_per_group,
        watermark_tag=watermark,
        watermark_top_pad_px=eff_ov.watermark_top_pad_px or template.watermark_top_pad_px,
        audio_profile=audio_profile,
        export_profile=export_profile,
        brand_applied_id=applied_id,
    )


def default_motion_overlays_for_template(
    template: ContentStyleTemplate,
    *,
    accent_color_hex: str | None = None,
) -> list[MotionOverlayElement]:
    """Return subtle default motion graphics for a template (e.g. slim progress indicator)."""
    if not template.default_show_progress_bar:
        return []
    return [
        MotionOverlayElement(
            id="tpl_progress_bar",
            element_type="progress_bar",
            start_sec=0.0,
            position="custom",
            x_norm=0.0,
            y_norm=0.985,
            w_norm=1.0,
            h_norm=0.006,
            accent_color_hex=accent_color_hex or template.highlight_color,
            bg_color_hex="#0F172A",
            opacity=0.88,
            animation_in="none",
            animation_out="none",
            anim_duration_sec=0.0,
            enabled=True,
        )
    ]
