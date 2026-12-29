"""Versioned, isolated Client Brand Profiles & Platform Export Profiles.

Example profiles use strictly fictional names — zero personal user handles and zero
assets copied from reference repositories.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.storage.paths import UnsafePathError, ensure_safe_contained_path

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,48}$")


class BrandProfileSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brand_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,48}$")
    version: int = Field(default=1, ge=1)
    display_name: str = Field(min_length=1, max_length=80)
    creator_handle: str = Field(default="", max_length=64)
    primary_color: str = "#FFFFFF"
    secondary_color: str = "#111827"
    highlight_color: str = "#FFD400"
    stroke_color: str = "#000000"
    caption_font: str = Field(default="Arial", min_length=1, max_length=64)
    caption_devanagari_font: str = Field(default="Nirmala UI", min_length=1, max_length=64)
    caption_font_size: int = Field(default=66, ge=28, le=120)
    caption_bold: bool = True
    stroke_width: float = Field(default=4.0, ge=0.0, le=12.0)
    shadow_depth: float = Field(default=2.0, ge=0.0, le=10.0)
    logo_rel_path: str | None = None
    logo_placement: Literal["top_left", "top_right", "bottom_left", "bottom_right"] = "top_right"
    logo_scale_ratio: float = Field(default=0.14, ge=0.04, le=0.35)
    logo_license: str = ""
    logo_attribution: str = ""
    brand_tag: str = Field(default="", max_length=48)
    default_layout: Literal[
        "portrait_fill", "portrait_fit", "stacked_split", "gaming_facecam", "speaker_focus", "manual_crop"
    ] = "portrait_fit"
    default_aspect_ratio: Literal["9:16", "4:5", "1:1"] = "9:16"
    words_per_group: int = Field(default=3, ge=1, le=8)
    profanity_masking: bool = False
    default_audio_profile: Literal["broadcast_minus14", "podcast_minus16", "quiet_preserve"] = "broadcast_minus14"
    default_export_profile: str = "youtube_shorts"
    is_example: bool = False

    @field_validator("primary_color", "secondary_color", "highlight_color", "stroke_color")
    @classmethod
    def validate_hex_color(cls, value: str) -> str:
        if not _HEX_COLOR_RE.fullmatch(value.strip()):
            raise ValueError(f"Expected #RRGGBB hex color, got {value!r}")
        return value.strip().upper()

    @field_validator("logo_rel_path")
    @classmethod
    def validate_logo_rel(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        cleaned = value.strip()
        if "\x00" in cleaned or cleaned.startswith(("/", "\\")) or ".." in Path(cleaned).parts:
            raise ValueError(f"logo_rel_path must be a safe relative path inside brands_dir: {value!r}")
        return cleaned.replace("\\", "/")

    def sha256(self) -> str:
        canonical = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ExportProfileSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,48}$")
    version: int = Field(default=1, ge=1)
    display_name: str = Field(min_length=1, max_length=80)
    target_platform: str = Field(min_length=1, max_length=48)
    width: int = Field(default=1080, ge=360, le=2160)
    height: int = Field(default=1920, ge=640, le=3840)
    fps: Literal[24, 25, 30, 50, 60] = 30
    video_codec: Literal["h264"] = "h264"
    pixel_format: Literal["yuv420p"] = "yuv420p"
    target_video_bitrate_kbps: int = Field(default=8000, ge=1000, le=40_000)
    max_video_bitrate_kbps: int = Field(default=12_000, ge=1500, le=60_000)
    crf_x264: int = Field(default=20, ge=14, le=32)
    nvenc_cq: int = Field(default=22, ge=14, le=36)
    audio_bitrate_kbps: int = Field(default=192, ge=64, le=384)
    audio_sample_rate: Literal[44100, 48000] = 48000
    faststart: bool = True
    avoid_upscaling: bool = True


DEFAULT_EXAMPLE_BRANDS: tuple[BrandProfileSchema, ...] = (
    BrandProfileSchema(
        brand_id="apex_horizon",
        version=1,
        display_name="Apex Horizon Studio (Example)",
        creator_handle="@apexhorizon_example",
        primary_color="#FFFFFF",
        secondary_color="#0F172A",
        highlight_color="#38BDF8",
        stroke_color="#020617",
        caption_font="Arial",
        caption_devanagari_font="Nirmala UI",
        caption_font_size=64,
        brand_tag="@apexhorizon_example",
        default_layout="portrait_fit",
        words_per_group=3,
        profanity_masking=False,
        default_audio_profile="broadcast_minus14",
        default_export_profile="youtube_shorts",
        is_example=True,
    ),
    BrandProfileSchema(
        brand_id="chaibyte_gaming",
        version=1,
        display_name="ChaiByte Gaming (Example)",
        creator_handle="@chaibyte_example",
        primary_color="#F8FAFC",
        secondary_color="#1E1B4B",
        highlight_color="#FACC15",
        stroke_color="#000000",
        caption_font="Arial",
        caption_devanagari_font="Nirmala UI",
        caption_font_size=70,
        brand_tag="@chaibyte_example",
        default_layout="stacked_split",
        words_per_group=2,
        profanity_masking=True,
        default_audio_profile="broadcast_minus14",
        default_export_profile="instagram_reels",
        is_example=True,
    ),
)

DEFAULT_EXPORT_PROFILES: dict[str, ExportProfileSchema] = {
    "youtube_shorts": ExportProfileSchema(
        profile_id="youtube_shorts",
        display_name="YouTube Shorts (1080x1920 @ 30fps)",
        target_platform="youtube_shorts",
        width=1080, height=1920, fps=30,
        target_video_bitrate_kbps=8000, max_video_bitrate_kbps=12_000,
        crf_x264=20, nvenc_cq=22, audio_bitrate_kbps=192,
    ),
    "instagram_reels": ExportProfileSchema(
        profile_id="instagram_reels",
        display_name="Instagram Reels (1080x1920 @ 30fps)",
        target_platform="instagram_reels",
        width=1080, height=1920, fps=30,
        target_video_bitrate_kbps=7000, max_video_bitrate_kbps=10_000,
        crf_x264=21, nvenc_cq=23, audio_bitrate_kbps=160,
    ),
    "tiktok": ExportProfileSchema(
        profile_id="tiktok",
        display_name="TikTok Vertical (1080x1920 @ 30fps)",
        target_platform="tiktok",
        width=1080, height=1920, fps=30,
        target_video_bitrate_kbps=6500, max_video_bitrate_kbps=9500,
        crf_x264=21, nvenc_cq=23, audio_bitrate_kbps=160,
    ),
    "vertical_generic": ExportProfileSchema(
        profile_id="vertical_generic",
        display_name="Generic Vertical 9:16 (1080x1920 @ 30fps)",
        target_platform="generic_vertical",
        width=1080, height=1920, fps=30,
        target_video_bitrate_kbps=8000, max_video_bitrate_kbps=12_000,
        crf_x264=20, nvenc_cq=22, audio_bitrate_kbps=192,
    ),
    "client_master": ExportProfileSchema(
        profile_id="client_master",
        display_name="High-Quality Client Master (1080x1920 @ 60fps)",
        target_platform="client_master",
        width=1080, height=1920, fps=60,
        target_video_bitrate_kbps=16_000, max_video_bitrate_kbps=24_000,
        crf_x264=18, nvenc_cq=19, audio_bitrate_kbps=256,
        avoid_upscaling=False,
    ),
}


def resolve_brand_logo_path(brand: BrandProfileSchema, brands_dir: Path) -> Path | None:
    """Safely validate & resolve a brand logo asset inside `brands_dir` (rejects traversal/symlinks)."""
    if not brand.logo_rel_path:
        return None
    try:
        resolved = ensure_safe_contained_path(
            brands_dir.resolve() / brand.logo_rel_path,
            brands_dir.resolve(),
            label="brand logo",
        )
    except UnsafePathError:
        raise
    if not resolved.is_file():
        return None
    if resolved.suffix.lower() not in {".png", ".webp", ".jpg", ".jpeg"}:
        raise ValueError(f"Unsupported logo extension: {resolved.suffix}")
    return resolved


def get_export_profile(profile_id: str) -> ExportProfileSchema:
    key = (profile_id or "").strip().lower()
    if key not in DEFAULT_EXPORT_PROFILES:
        valid = ", ".join(sorted(DEFAULT_EXPORT_PROFILES))
        raise KeyError(f"Unknown export profile '{profile_id}'. Valid: {valid}.")
    return DEFAULT_EXPORT_PROFILES[key]


def resolve_audio_targets(audio_profile: str, default_lufs: float = -14.0, default_tp: float = -1.0) -> tuple[float, float]:
    if audio_profile == "podcast_minus16":
        return -16.0, -1.5
    if audio_profile == "quiet_preserve":
        return -18.0, -1.5
    return default_lufs, default_tp
