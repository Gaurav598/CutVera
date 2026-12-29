"""Strict Pydantic v2 (extra='forbid') schemas for Phase 11 multimodal visual intelligence."""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SAMPLING_CONFIG_VERSION = "frame_sampling_v1.0"
VISION_PROMPT_VERSION = "vision_prompt_v1.0"
TEXT_REASONING_PROMPT_VERSION = "text_reasoning_v1.0"


class SceneType(str, Enum):
    GAMEPLAY = "gameplay"
    INDOOR = "indoor"
    OUTDOOR = "outdoor"
    SPEAKER_INTERVIEW = "speaker_interview"
    PRESENTATION_SLIDES = "presentation_slides"
    SCREEN_CAPTURE = "screen_capture"
    REACTION_SCENE = "reaction_scene"
    SCENE_TRANSITION = "scene_transition"
    UNKNOWN = "unknown"


class VisualVerificationStatus(str, Enum):
    SUPPORTED = "SUPPORTED"
    PARTIALLY_SUPPORTED = "PARTIALLY_SUPPORTED"
    CONTRADICTED = "CONTRADICTED"
    INSUFFICIENT_VISUAL_EVIDENCE = "INSUFFICIENT_VISUAL_EVIDENCE"


class VisualRecommendation(str, Enum):
    VISUAL_SUPPORT_STRONG = "VISUAL_SUPPORT_STRONG"
    VISUAL_SUPPORT_PARTIAL = "VISUAL_SUPPORT_PARTIAL"
    NEEDS_VISUAL_REVIEW = "NEEDS_VISUAL_REVIEW"
    VISUAL_CONTRADICTION = "VISUAL_CONTRADICTION"
    INSUFFICIENT_FRAMES = "INSUFFICIENT_FRAMES"


class ConfidenceCategory(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INSUFFICIENT = "insufficient"


class EpistemicLayer(str, Enum):
    DIRECTLY_VISIBLE = "directly_visible"
    REASONABLE_INTERPRETATION = "reasonable_interpretation"
    UNCERTAIN_INTERPRETATION = "uncertain_interpretation"
    NOT_OBSERVABLE = "not_observable"


class AnalysisTaskType(str, Enum):
    SCENE_UNDERSTANDING = "scene_understanding"
    EVENT_VERIFICATION = "event_verification"
    REACTION_ANALYSIS = "reaction_analysis"
    GAMEPLAY_CONTEXT = "gameplay_context"
    EDITORIAL_QUALITY = "editorial_quality"


class SamplingConfig(BaseModel):
    """Versioned, bounded evidence-guided frame-sampling configuration."""

    model_config = ConfigDict(extra="forbid")

    version: str = SAMPLING_CONFIG_VERSION
    max_frames: int = Field(default=10, ge=2, le=16)
    target_fps: float = Field(default=0.75, ge=0.1, le=2.0)
    max_frame_width: int = Field(default=768, ge=160, le=1280)
    max_frame_height: int = Field(default=768, ge=160, le=1280)
    jpeg_quality: int = Field(default=80, ge=40, le=95)
    max_request_image_bytes: int = Field(default=6_291_456, ge=65_536, le=20_971_520)
    max_candidate_duration_sec: float = Field(default=90.0, ge=5.0, le=300.0)
    pre_context_offset_sec: float = Field(default=2.0, ge=0.0, le=15.0)
    post_context_offset_sec: float = Field(default=2.0, ge=0.0, le=15.0)
    scene_change_threshold: float = Field(default=22.0, ge=5.0, le=120.0)
    retain_audit_frames: bool = True


class SampledFrame(BaseModel):
    """Exact timestamped frame extracted from a candidate window (no silent approximation)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    frame_index: int = Field(ge=0)
    timestamp_sec: float = Field(ge=0.0)
    sampling_reason: Literal[
        "candidate_start",
        "pre_event_context",
        "event_interval",
        "peak_event",
        "post_event_reaction",
        "candidate_end",
        "scene_change",
    ]
    abs_path: str = ""
    rel_path: str = ""
    width: int = Field(ge=1)
    height: int = Field(ge=1)
    size_bytes: int = Field(ge=1)
    sha256: str = Field(min_length=64, max_length=64)
    scene_delta: float = Field(default=0.0, ge=0.0)
    cleaned_up: bool = False


class VisualClaimItem(BaseModel):
    """Individual structured visual claim grounded in frame IDs & timestamps."""

    model_config = ConfigDict(extra="forbid")

    task_type: AnalysisTaskType
    epistemic_layer: EpistemicLayer
    claim: str = Field(min_length=1, max_length=500)
    supporting_frame_ids: list[str] = Field(default_factory=list, max_length=16)
    relevant_timestamps_sec: list[float] = Field(default_factory=list, max_length=16)
    confidence_category: ConfidenceCategory
    explanation: str = Field(default="", max_length=600)
    limitations: str = Field(default="", max_length=400)


class SceneUnderstandingResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    primary_scene_type: SceneType = SceneType.UNKNOWN
    secondary_scene_types: list[SceneType] = Field(default_factory=list, max_length=4)
    summary: str = Field(default="", max_length=600)
    confidence_category: ConfidenceCategory = ConfidenceCategory.INSUFFICIENT


class EventVerificationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: VisualVerificationStatus = VisualVerificationStatus.INSUFFICIENT_VISUAL_EVIDENCE
    basis_explanation: str = Field(default="", max_length=800)
    supporting_frame_ids: list[str] = Field(default_factory=list, max_length=16)
    relevant_timestamps_sec: list[float] = Field(default_factory=list, max_length=16)
    confidence_category: ConfidenceCategory = ConfidenceCategory.INSUFFICIENT
    standalone_understandable: bool | None = None
    misleading_or_incomplete: bool | None = None


class ReactionAnalysisResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_visible: bool | None = None
    visible_reaction_present: bool | None = None
    reaction_within_window: bool | None = None
    more_context_needed: Literal["none", "preceding", "following", "both", "unknown"] = "unknown"
    explanation: str = Field(default="", max_length=500)


class GameplayContextResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gameplay_present: bool = False
    character_visible: bool | None = None
    relevant_action_visible: bool | None = None
    hud_preservation_note: str = Field(default="", max_length=300)
    important_ui_visible: bool | None = None
    facecam_relevant: bool | None = None
    explanation: str = Field(default="", max_length=500)


class EditorialQualityResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_out_of_frame: bool | None = None
    important_content_cropped: bool | None = None
    excessive_obstruction: bool | None = None
    unclear_subject: bool | None = None
    important_text_unreadable: bool | None = None
    facecam_missing_when_required: bool | None = None
    caption_obstruction_risk: Literal["none", "low", "medium", "high", "unknown"] = "unknown"
    vertical_edit_suitability: Literal["suitable", "needs_reframing", "poor", "unknown"] = "unknown"
    suggested_editor_notes: list[str] = Field(default_factory=list, max_length=8)


class VisualAnalysisOutput(BaseModel):
    """Strict structured JSON schema enforced on local VLM outputs (zero silent extras)."""

    model_config = ConfigDict(extra="forbid")

    scene_understanding: SceneUnderstandingResult
    event_verification: EventVerificationResult
    reaction_analysis: ReactionAnalysisResult
    gameplay_context: GameplayContextResult | None = None
    editorial_quality: EditorialQualityResult
    claims: list[VisualClaimItem] = Field(default_factory=list, max_length=24)
    overall_limitations: str = Field(default="", max_length=600)


class TextReasoningOutput(BaseModel):
    """Strict structured output for optional sequential text-reasoning model comparisons."""

    model_config = ConfigDict(extra="forbid")

    context_summary: str = Field(min_length=1, max_length=600)
    editorial_angle: str = Field(default="", max_length=400)
    standalone_clarity: Literal["clear", "partial", "unclear", "insufficient"] = "insufficient"
    context_gaps: list[str] = Field(default_factory=list, max_length=8)
    supports_candidate: Literal["yes", "partial", "no", "insufficient"] = "insufficient"
    referenced_evidence_ids: list[str] = Field(default_factory=list, max_length=16)
    limitations: str = Field(default="", max_length=400)


# --- API Request Models ---


class AnalyzeCandidateVisualRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_name: str | None = Field(default=None, min_length=1, max_length=128)
    content_type: str | None = Field(default=None, min_length=1, max_length=40)
    dataset_id: str | None = Field(default=None, max_length=64)
    allow_experimental: bool = False
    max_frames: int | None = Field(default=None, ge=2, le=16)
    retain_audit_frames: bool | None = None
    is_synthetic: bool = False


class CompareVisionModelsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_a: str = Field(default="qwen3-vl:4b", min_length=1, max_length=128)
    model_b: str = Field(default="qwen3.5:4b", min_length=1, max_length=128)
    content_type: str | None = Field(default=None, min_length=1, max_length=40)
    dataset_id: str | None = Field(default=None, max_length=64)
    allow_experimental: bool = False
    max_frames: int | None = Field(default=None, ge=2, le=16)
    is_synthetic: bool = False

    @model_validator(mode="after")
    def distinct_models(self) -> "CompareVisionModelsRequest":
        if self.model_a.strip() == self.model_b.strip():
            raise ValueError("model_a and model_b must be distinct models for comparison.")
        return self


class CompareTextModelsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_a: str = Field(default="nanbeige/Nanbeige4.3-3B:q4_k_m", min_length=1, max_length=128)
    model_b: str = Field(default="ornith-1.5:9b", min_length=1, max_length=128)
    dataset_id: str | None = Field(default=None, max_length=64)
    allow_experimental: bool = False
    is_synthetic: bool = False

    @model_validator(mode="after")
    def distinct_models(self) -> "CompareTextModelsRequest":
        if self.model_a.strip() == self.model_b.strip():
            raise ValueError("model_a and model_b must be distinct models for comparison.")
        return self


class ComputeEmbeddingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_kind: Literal["candidate", "segment"] = "candidate"
    source_ids: list[str] = Field(min_length=1, max_length=64)


class SimilaritySearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query_text: str = Field(min_length=1, max_length=2000)
    source_kind: Literal["candidate", "segment"] = "candidate"
    top_k: int = Field(default=5, ge=1, le=25)
    min_cosine: float = Field(default=0.2, ge=-1.0, le=1.0)
