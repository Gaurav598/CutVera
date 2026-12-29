"""Pydantic v2 request/response schemas for Phase 6 workspace APIs."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class CreateClientRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=120)
    contact_person: str = Field(default="", max_length=120)
    business_email: str = Field(default="", max_length=160)
    phone: str = Field(default="", max_length=48)
    content_niche: str = Field(default="", max_length=120)
    preferred_language: str = Field(default="auto", max_length=32)
    description: str = Field(default="", max_length=1000)
    notes: str = Field(default="", max_length=2000)
    default_brand_id: str | None = Field(default=None, max_length=64)
    default_brand_version: int | None = Field(default=None, ge=1)
    default_export_profile_id: str | None = Field(default=None, max_length=64)
    preferred_captions: dict[str, Any] = Field(default_factory=dict)


class UpdateClientRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    contact_person: str | None = Field(default=None, max_length=120)
    business_email: str | None = Field(default=None, max_length=160)
    phone: str | None = Field(default=None, max_length=48)
    content_niche: str | None = Field(default=None, max_length=120)
    preferred_language: str | None = Field(default=None, max_length=32)
    description: str | None = Field(default=None, max_length=1000)
    notes: str | None = Field(default=None, max_length=2000)
    default_brand_id: str | None = Field(default=None, max_length=64)
    default_brand_version: int | None = Field(default=None, ge=1)
    default_export_profile_id: str | None = Field(default=None, max_length=64)
    preferred_captions: dict[str, Any] | None = None


class ClientNoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note_type: Literal["general", "feedback", "brand", "delivery"] = "general"
    content: str = Field(min_length=1, max_length=2000)


class AssignBrandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brand_id: str = Field(min_length=1, max_length=64)
    brand_version: int | None = Field(default=None, ge=1)
    is_default: bool = True
    notes: str = Field(default="", max_length=500)


class CreateProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=2000)
    content_type: str = Field(default="general", max_length=64)
    preferred_language: str | None = Field(default=None, max_length=32)
    target_platforms: list[str] = Field(default_factory=list, max_length=10)
    requested_clip_count: int = Field(default=0, ge=0, le=500)
    target_min_duration_sec: float = Field(default=15.0, ge=1.0, le=300.0)
    target_max_duration_sec: float = Field(default=60.0, ge=1.0, le=600.0)
    required_aspect_ratio: Literal["9:16", "4:5", "1:1"] = "9:16"
    brand_profile_id: str | None = Field(default=None, max_length=64)
    brand_profile_version: int | None = Field(default=None, ge=1)
    export_profile_id: str | None = Field(default=None, max_length=64)
    caption_prefs: dict[str, Any] = Field(default_factory=dict)
    content_brief: str = Field(default="", max_length=4000)
    style_notes: str = Field(default="", max_length=2000)
    deadline_at: str | None = Field(default=None, max_length=64)
    quoted_fee: float | None = Field(default=None, ge=0.0, le=100_000_000.0)
    agreed_fee: float | None = Field(default=None, ge=0.0, le=100_000_000.0)
    currency: str = Field(default="INR", min_length=3, max_length=8)
    payment_status: Literal["unquoted", "quoted", "pending", "partial", "paid", "waived"] = "unquoted"
    delivery_notes: str = Field(default="", max_length=2000)


class UpdateProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=2000)
    content_type: str | None = Field(default=None, max_length=64)
    preferred_language: str | None = Field(default=None, max_length=32)
    target_platforms: list[str] | None = Field(default=None, max_length=10)
    requested_clip_count: int | None = Field(default=None, ge=0, le=500)
    target_min_duration_sec: float | None = Field(default=None, ge=1.0, le=300.0)
    target_max_duration_sec: float | None = Field(default=None, ge=1.0, le=600.0)
    required_aspect_ratio: Literal["9:16", "4:5", "1:1"] | None = None
    brand_profile_id: str | None = Field(default=None, max_length=64)
    brand_profile_version: int | None = Field(default=None, ge=1)
    export_profile_id: str | None = Field(default=None, max_length=64)
    caption_prefs: dict[str, Any] | None = None
    content_brief: str | None = Field(default=None, max_length=4000)
    style_notes: str | None = Field(default=None, max_length=2000)
    deadline_at: str | None = Field(default=None, max_length=64)
    quoted_fee: float | None = Field(default=None, ge=0.0, le=100_000_000.0)
    agreed_fee: float | None = Field(default=None, ge=0.0, le=100_000_000.0)
    currency: str | None = Field(default=None, min_length=3, max_length=8)
    payment_status: Literal["unquoted", "quoted", "pending", "partial", "paid", "waived"] | None = None
    delivery_notes: str | None = Field(default=None, max_length=2000)


class TransitionStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str = Field(min_length=1, max_length=48)
    notes: str = Field(default="", max_length=1000)
    rejection_reason: str = Field(default="", max_length=500)
    actor: Literal["user", "external_client_recorded"] = "user"
    revision_id: str | None = Field(default=None, max_length=64)


class AttachMediaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    media_asset_id: str = Field(min_length=1, max_length=64)
    role: Literal["source", "reference"] = "source"


class CreateUploadSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=240)
    total_size_bytes: int = Field(gt=0)
    chunk_size_bytes: int | None = Field(default=None, ge=65_536, le=16_777_216)
    expected_sha256: str | None = Field(default=None, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)


class CreateWorkItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str = Field(min_length=1, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)


class BatchWorkItemActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_ids: list[str] = Field(min_length=1, max_length=50)
    action: Literal["shortlist", "reject"]
    project_id: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="", max_length=500)


class AssignWorkItemProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=64)


class RectPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: float = Field(ge=0.0, lt=1.0)
    y: float = Field(ge=0.0, lt=1.0)
    w: float = Field(gt=0.0, le=1.0)
    h: float = Field(gt=0.0, le=1.0)


class SaveDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_sec: float | None = Field(default=None, ge=0.0)
    end_sec: float | None = Field(default=None, gt=0.0)
    requested_start_sec: float | None = Field(default=None, ge=0.0)
    requested_end_sec: float | None = Field(default=None, gt=0.0)
    snap_review_required: bool | None = None
    layout_mode: Literal[
        "portrait_fill", "portrait_fit", "stacked_split", "gaming_facecam", "speaker_focus", "manual_crop"
    ] | None = None
    manual_crop: RectPayload | None = None
    facecam_roi: RectPayload | None = None
    gameplay_roi: RectPayload | None = None
    split_ratio: float | None = Field(default=None, ge=0.35, le=0.8)
    brand_id: str | None = Field(default=None, max_length=64)
    brand_version: int | None = Field(default=None, ge=1)
    export_profile_id: str | None = Field(default=None, max_length=64)
    words_per_group: int | None = Field(default=None, ge=1, le=8)
    profanity_masking: bool | None = None
    caption_font_size: int | None = Field(default=None, ge=28, le=120)
    caption_highlight_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    caption_primary_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    fade_in_sec: float | None = Field(default=None, ge=0.0, le=5.0)
    fade_out_sec: float | None = Field(default=None, ge=0.0, le=5.0)
    enable_captions: bool | None = None
    enable_face_tracking: bool | None = None
    edl: dict[str, Any] | None = None


class SnapPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requested_start_sec: float = Field(ge=0.0)
    requested_end_sec: float = Field(gt=0.0)


class CaptionOverrideItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transcript_word_id: str = Field(min_length=1, max_length=64)
    override_text: str = Field(max_length=120)
    hidden: bool = False


class SaveCaptionOverridesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[CaptionOverrideItem] = Field(min_length=1, max_length=200)


class CropKeyframeItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp_sec: float = Field(ge=0.0)
    x: float = Field(ge=0.0, lt=1.0)
    y: float = Field(ge=0.0, lt=1.0)
    w: float = Field(gt=0.0, le=1.0)
    h: float = Field(gt=0.0, le=1.0)


class SaveCropKeyframesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keyframes: list[CropKeyframeItem] = Field(max_length=64)


class EditorRenderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_preview: bool = False
    encoder: Literal["auto", "h264_nvenc", "libx264"] | None = None


class CreateBrandProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brand_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,48}$")
    display_name: str = Field(min_length=1, max_length=80)
    creator_handle: str = Field(default="", max_length=64)
    primary_color: str = Field(default="#FFFFFF", pattern=r"^#[0-9a-fA-F]{6}$")
    secondary_color: str = Field(default="#0F172A", pattern=r"^#[0-9a-fA-F]{6}$")
    highlight_color: str = Field(default="#FFD400", pattern=r"^#[0-9a-fA-F]{6}$")
    stroke_color: str = Field(default="#000000", pattern=r"^#[0-9a-fA-F]{6}$")
    caption_font: str = Field(default="Arial", min_length=1, max_length=64)
    caption_devanagari_font: str = Field(default="Nirmala UI", min_length=1, max_length=64)
    caption_font_size: int = Field(default=64, ge=28, le=120)
    caption_bold: bool = True
    brand_tag: str = Field(default="", max_length=48)
    default_layout: Literal[
        "portrait_fill", "portrait_fit", "stacked_split", "gaming_facecam", "speaker_focus", "manual_crop"
    ] = "portrait_fit"
    words_per_group: int = Field(default=3, ge=1, le=8)
    profanity_masking: bool = False
    default_audio_profile: Literal["broadcast_minus14", "podcast_minus16", "quiet_preserve"] = "broadcast_minus14"
    default_export_profile: str = Field(default="youtube_shorts", max_length=64)

    @field_validator("display_name")
    @classmethod
    def strip_name(cls, v: str) -> str:
        return v.strip()


class CreateDeliveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=64)
    work_item_ids: list[str] = Field(min_length=1, max_length=100)
    label: str = Field(default="", max_length=120)
    notes: str = Field(default="", max_length=1000)
    create_zip: bool = True


class MarkDeliveredRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notes: str = Field(default="", max_length=1000)
