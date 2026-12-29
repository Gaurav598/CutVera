"""Versioned non-destructive Edit Decision List (EDL) schema for CutVera.

Unifies clip trim, framing/crop/zoom keyframes, anonymous face-track selection,
caption styling, motion-graphics overlays, restrained transitions, audio finishing,
branding overrides, and export profile into a single immutable-per-revision contract.
Original source media is never modified.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

EDL_VERSION = "1.0"

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")

CaptionStylePresetId = Literal[
    "clean_creator",
    "word_highlight",
    "gaming_emphasis",
    "podcast_interview",
    "educational",
    "minimal_editorial",
    "bold_shortform",
]

CaptionAnimationPreset = Literal[
    "none",
    "subtle_fade",
    "pop_active",
    "highlight_box",
    "karaoke_sweep",
]

CaptionDensityPreset = Literal["minimal", "balanced", "punchy"]

MotionElementType = Literal[
    "lower_third",
    "speaker_card",
    "topic_label",
    "callout",
    "watermark",
    "section_indicator",
    "shape_line",
    "progress_bar",
    "background_panel",
    "annotation",
]

MotionPosition = Literal[
    "top_left",
    "top_center",
    "top_right",
    "center",
    "bottom_left",
    "bottom_center",
    "bottom_right",
    "custom",
]

MotionAnimationType = Literal[
    "none",
    "fade",
    "slide_left",
    "slide_right",
    "slide_up",
    "slide_down",
    "scale",
]

EasingType = Literal["linear", "ease_in", "ease_out", "ease_in_out"]

TransitionType = Literal["hard_cut", "fade_black", "blur_in", "blur_out", "zoom_in", "zoom_out"]

LayoutModeLiteral = Literal[
    "portrait_fill",
    "portrait_fit",
    "stacked_split",
    "gaming_facecam",
    "speaker_focus",
    "manual_crop",
]


def _validate_opt_hex(val: str | None) -> str | None:
    if val is None or not val.strip():
        return None
    cleaned = val.strip()
    if not _HEX_COLOR_RE.fullmatch(cleaned):
        raise ValueError(f"Expected #RRGGBB hex color, got {val!r}")
    return cleaned.upper()


class NormalizedRectModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: float = Field(ge=0.0, lt=1.0)
    y: float = Field(ge=0.0, lt=1.0)
    w: float = Field(gt=0.0, le=1.0)
    h: float = Field(gt=0.0, le=1.0)

    @model_validator(mode="after")
    def validate_bounds(self) -> "NormalizedRectModel":
        if self.x + self.w > 1.0001 or self.y + self.h > 1.0001:
            raise ValueError("NormalizedRect extends beyond frame bounds [0, 1].")
        return self


class CropKeyframeModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp_sec: float = Field(ge=0.0)
    crop: NormalizedRectModel
    easing: EasingType = "ease_in_out"


class ZoomKeyframeModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp_sec: float = Field(ge=0.0)
    zoom_factor: float = Field(default=1.0, ge=1.0, le=1.5)
    focus_x_norm: float = Field(default=0.5, ge=0.0, le=1.0)
    focus_y_norm: float = Field(default=0.5, ge=0.0, le=1.0)
    easing: EasingType = "ease_in_out"
    source: Literal["manual", "auto_suggestion"] = "manual"


class SpeakerCaptionStyle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    primary_color: str | None = None
    highlight_color: str | None = None
    label_prefix: str = Field(default="", max_length=24)

    @field_validator("primary_color", "highlight_color")
    @classmethod
    def check_hex(cls, v: str | None) -> str | None:
        return _validate_opt_hex(v)


class CaptionStyleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    style_preset: CaptionStylePresetId = "word_highlight"
    animation_preset: CaptionAnimationPreset = "pop_active"
    density_preset: CaptionDensityPreset = "balanced"
    words_per_group: int | None = Field(default=None, ge=1, le=8)
    font_size: int | None = Field(default=None, ge=28, le=120)
    font_weight: Literal["regular", "bold"] | None = None
    latin_font: str | None = Field(default=None, min_length=1, max_length=64)
    devanagari_font: str | None = Field(default=None, min_length=1, max_length=64)
    primary_color: str | None = None
    highlight_color: str | None = None
    outline_color: str | None = None
    box_color: str | None = None
    box_enabled: bool | None = None
    box_opacity: float | None = Field(default=None, ge=0.0, le=1.0)
    outline_width: float | None = Field(default=None, ge=0.0, le=12.0)
    shadow_depth: float | None = Field(default=None, ge=0.0, le=10.0)
    position_y_margin_px: int | None = Field(default=None, ge=120, le=900)
    max_chars_per_line: int = Field(default=26, ge=8, le=48)
    max_lines: int = Field(default=2, ge=1, le=3)
    emphasis_keywords: list[str] = Field(default_factory=list, max_length=40)
    speaker_styles: dict[str, SpeakerCaptionStyle] = Field(default_factory=dict)
    preserve_punctuation: bool = True
    allow_emoji: bool = True
    profanity_masking: bool | None = None

    @field_validator("primary_color", "highlight_color", "outline_color", "box_color")
    @classmethod
    def check_hex(cls, v: str | None) -> str | None:
        return _validate_opt_hex(v)

    @field_validator("emphasis_keywords")
    @classmethod
    def clean_keywords(cls, vals: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in vals:
            k = str(raw or "").strip()[:40]
            kl = k.lower()
            if k and kl not in seen:
                seen.add(kl)
                out.append(k)
        return out


class MotionOverlayElement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    element_type: MotionElementType
    text: str = Field(default="", max_length=120)
    subtitle: str = Field(default="", max_length=120)
    start_sec: float = Field(default=0.0, ge=0.0)
    end_sec: float | None = Field(default=None, ge=0.0)
    position: MotionPosition = "bottom_left"
    x_norm: float = Field(default=0.08, ge=0.0, le=1.0)
    y_norm: float = Field(default=0.72, ge=0.0, le=1.0)
    w_norm: float = Field(default=0.84, gt=0.0, le=1.0)
    h_norm: float = Field(default=0.012, gt=0.0, le=0.5)
    color_hex: str | None = None
    accent_color_hex: str | None = None
    bg_color_hex: str | None = None
    opacity: float = Field(default=0.92, ge=0.05, le=1.0)
    font_size: int | None = Field(default=None, ge=16, le=96)
    animation_in: MotionAnimationType = "fade"
    animation_out: MotionAnimationType = "fade"
    anim_duration_sec: float = Field(default=0.3, ge=0.0, le=2.0)
    easing: EasingType = "ease_out"
    enabled: bool = True
    from_brand_kit: bool = False

    @field_validator("id")
    @classmethod
    def check_id(cls, v: str) -> str:
        if not _SAFE_ID_RE.fullmatch(v.strip()):
            raise ValueError(f"Invalid motion overlay id: {v!r}")
        return v.strip()

    @field_validator("color_hex", "accent_color_hex", "bg_color_hex")
    @classmethod
    def check_hex(cls, v: str | None) -> str | None:
        return _validate_opt_hex(v)

    @model_validator(mode="after")
    def check_times(self) -> "MotionOverlayElement":
        if self.end_sec is not None and self.end_sec <= self.start_sec:
            raise ValueError("Motion overlay end_sec must exceed start_sec.")
        return self


class EmphasisFreeze(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at_sec: float = Field(ge=0.0)
    duration_sec: float = Field(default=0.35, ge=0.15, le=1.0)


class TransitionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intro_transition: Literal["hard_cut", "fade_black", "blur_in", "zoom_in"] = "hard_cut"
    intro_duration_sec: float = Field(default=0.0, ge=0.0, le=1.5)
    outro_transition: Literal["hard_cut", "fade_black", "blur_out", "zoom_out"] = "hard_cut"
    outro_duration_sec: float = Field(default=0.0, ge=0.0, le=1.5)
    emphasis_freezes: list[EmphasisFreeze] = Field(default_factory=list, max_length=3)


class AudioPolishConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    normalize_loudness: bool = True
    target_lufs: float | None = Field(default=None, ge=-24.0, le=-10.0)
    true_peak_dbtp: float | None = Field(default=None, ge=-6.0, le=-0.1)
    gain_db: float = Field(default=0.0, ge=-12.0, le=12.0)
    voice_emphasis: bool = False
    silence_mode: Literal["preserve", "gentle_gate"] = "preserve"
    fade_in_sec: float = Field(default=0.0, ge=0.0, le=5.0)
    fade_out_sec: float = Field(default=0.0, ge=0.0, le=5.0)
    ambience_rel_path: str | None = Field(default=None, max_length=240)
    ambience_volume: float = Field(default=0.08, ge=0.01, le=0.35)

    @field_validator("ambience_rel_path")
    @classmethod
    def check_rel_path(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        cleaned = v.strip()
        if "\x00" in cleaned or cleaned.startswith(("/", "\\")) or ".." in cleaned.replace("\\", "/").split("/"):
            raise ValueError("ambience_rel_path must be a safe relative path without traversal.")
        return cleaned.replace("\\", "/")


class FramingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    layout_mode: LayoutModeLiteral = "portrait_fit"
    split_ratio: float = Field(default=0.62, ge=0.35, le=0.8)
    blur_sigma: int = Field(default=24, ge=4, le=60)
    blur_dim_brightness: float = Field(default=-0.12, ge=-0.5, le=0.1)
    border_px: int = Field(default=4, ge=0, le=16)
    manual_crop: NormalizedRectModel | None = None
    facecam_roi: NormalizedRectModel | None = None
    gameplay_roi: NormalizedRectModel | None = None
    exclusion_regions: list[NormalizedRectModel] = Field(default_factory=list, max_length=8)
    enable_face_tracking: bool = True
    selection_strategy: Literal["largest_face", "center_weighted", "manual_track", "keep_full_scene"] = "largest_face"
    manual_track_label: str | None = Field(default=None, max_length=16)
    manual_track_index: int | None = Field(default=None, ge=0, le=64)
    multi_face_split: bool = False
    auto_zoom_enabled: bool = False
    max_zoom_factor: float = Field(default=1.25, ge=1.0, le=1.5)
    prevent_excessive_upscale: bool = True
    crop_keyframes: list[CropKeyframeModel] = Field(default_factory=list, max_length=64)
    zoom_keyframes: list[ZoomKeyframeModel] = Field(default_factory=list, max_length=32)


class BrandingOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brand_id: str | None = Field(default=None, max_length=64)
    brand_version: int | None = Field(default=None, ge=1)
    apply_colors: bool = True
    apply_fonts: bool = True
    apply_watermark: bool = True
    watermark_top_pad_px: int = Field(default=56, ge=24, le=180)


class EditDecisionList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edl_version: Literal["1.0"] = EDL_VERSION
    template_id: str = Field(default="general_vertical", max_length=48)
    source_media_id: str | None = Field(default=None, max_length=64)
    source_sha256: str | None = Field(default=None, max_length=64)
    clip_start_sec: float = Field(default=0.0, ge=0.0)
    clip_end_sec: float | None = Field(default=None, gt=0.0)
    timeline_offset_sec: float = Field(default=0.0, ge=0.0)
    framing: FramingConfig = Field(default_factory=FramingConfig)
    captions: CaptionStyleConfig = Field(default_factory=CaptionStyleConfig)
    motion_overlays: list[MotionOverlayElement] = Field(default_factory=list, max_length=24)
    transitions: TransitionConfig = Field(default_factory=TransitionConfig)
    audio: AudioPolishConfig = Field(default_factory=AudioPolishConfig)
    branding: BrandingOverride = Field(default_factory=BrandingOverride)
    export_profile_id: str | None = Field(default=None, max_length=64)
    notes: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def check_clip_bounds(self) -> "EditDecisionList":
        if self.clip_end_sec is not None and self.clip_end_sec <= self.clip_start_sec:
            raise ValueError("clip_end_sec must exceed clip_start_sec.")
        return self

    def sha256(self) -> str:
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def track_label_to_index(label: str | None) -> int | None:
    """Parse an anonymous subject label (`Track A`, `Track B`, ...) into a 0-based index."""
    if not label:
        return None
    m = re.fullmatch(r"\s*Track\s+([A-Z])\s*", label, flags=re.IGNORECASE)
    if not m:
        return None
    return ord(m.group(1).upper()) - ord("A")


def track_index_to_label(index: int) -> str:
    """Format a 0-based track index into an anonymous display label (never biometric identity)."""
    idx = max(0, int(index))
    if idx < 26:
        return f"Track {chr(ord('A') + idx)}"
    return f"Track {idx + 1}"


def build_edl_from_legacy_draft(
    draft: dict[str, Any],
    *,
    crop_keyframes: list[dict[str, Any]] | None = None,
    media_asset_id: str | None = None,
) -> EditDecisionList:
    """Hydrate a strict EditDecisionList from an existing Phase 6 draft (plus optional stored edl_json)."""
    raw_edl = draft.get("edl")
    if isinstance(raw_edl, dict) and raw_edl:
        return EditDecisionList.model_validate(raw_edl)

    kfs: list[CropKeyframeModel] = []
    for k in crop_keyframes or []:
        kfs.append(
            CropKeyframeModel(
                timestamp_sec=float(k["timestamp_sec"]),
                crop=NormalizedRectModel(
                    x=float(k["x"]), y=float(k["y"]), w=float(k["w"]), h=float(k["h"])
                ),
            )
        )
    manual_crop = NormalizedRectModel.model_validate(draft["manual_crop"]) if draft.get("manual_crop") else None
    facecam_roi = NormalizedRectModel.model_validate(draft["facecam_roi"]) if draft.get("facecam_roi") else None
    gameplay_roi = NormalizedRectModel.model_validate(draft["gameplay_roi"]) if draft.get("gameplay_roi") else None

    return EditDecisionList(
        edl_version=EDL_VERSION,
        template_id="general_vertical",
        source_media_id=media_asset_id,
        clip_start_sec=float(draft.get("start_sec", 0.0)),
        clip_end_sec=float(draft["end_sec"]) if draft.get("end_sec") is not None else None,
        framing=FramingConfig(
            layout_mode=draft.get("layout_mode") or "portrait_fit",
            split_ratio=float(draft.get("split_ratio", 0.62)),
            manual_crop=manual_crop,
            facecam_roi=facecam_roi,
            gameplay_roi=gameplay_roi,
            enable_face_tracking=bool(draft.get("enable_face_tracking", True)),
            crop_keyframes=kfs,
        ),
        captions=CaptionStyleConfig(
            enabled=bool(draft.get("enable_captions", True)),
            words_per_group=int(draft.get("words_per_group", 3)),
            font_size=draft.get("caption_font_size"),
            primary_color=draft.get("caption_primary_color"),
            highlight_color=draft.get("caption_highlight_color"),
            profanity_masking=bool(draft.get("profanity_masking", False)),
        ),
        audio=AudioPolishConfig(
            fade_in_sec=float(draft.get("fade_in_sec", 0.0)),
            fade_out_sec=float(draft.get("fade_out_sec", 0.0)),
        ),
        branding=BrandingOverride(
            brand_id=draft.get("brand_id"),
            brand_version=draft.get("brand_version"),
        ),
        export_profile_id=draft.get("export_profile_id"),
    )
