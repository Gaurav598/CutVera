"""Typed enums, rubrics, content-type profiles & strict Pydantic schemas for Phase 10 evaluation."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DatasetStatus(str, Enum):
    DRAFT = "DRAFT"
    ANNOTATING = "ANNOTATING"
    READY_FOR_EVALUATION = "READY_FOR_EVALUATION"
    EVALUATING = "EVALUATING"
    EVALUATED = "EVALUATED"
    ARCHIVED = "ARCHIVED"


FROZEN_DATASET_STATUSES = frozenset({DatasetStatus.EVALUATED.value, DatasetStatus.ARCHIVED.value})


class ImportanceLabel(str, Enum):
    EXCELLENT_MOMENT = "excellent_moment"
    GOOD_MOMENT = "good_moment"
    POTENTIAL_MOMENT = "potential_moment"
    CONTEXT_ONLY = "context_only"
    NOT_WORTH_CLIPPING = "not_worth_clipping"


POSITIVE_IMPORTANCE_LABELS = frozenset({
    ImportanceLabel.EXCELLENT_MOMENT.value,
    ImportanceLabel.GOOD_MOMENT.value,
})


class HumanDecision(str, Enum):
    ACCEPT = "ACCEPT"
    ACCEPT_WITH_EDIT = "ACCEPT_WITH_EDIT"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    REJECT = "REJECT"


EVENT_CATEGORIES: tuple[str, ...] = (
    "funny",
    "surprising",
    "emotional",
    "educational",
    "insightful",
    "gameplay_achievement",
    "unexpected_failure",
    "strong_reaction",
    "important_explanation",
    "debate_argument",
    "memorable_statement",
    "other",
)

REJECTION_REASONS: tuple[str, ...] = (
    "not_interesting",
    "incomplete_context",
    "weak_opening",
    "missing_reaction",
    "unnecessary_silence",
    "duplicate_moment",
    "poor_audio",
    "caption_errors",
    "incorrect_crop",
    "visual_obstruction",
    "incorrect_event_interpretation",
    "other",
)

# Independent quality rubric dimensions (NO invented weighted overall score!).
RUBRIC_DIMENSIONS: dict[str, tuple[str, ...]] = {
    "moment_quality": ("interest", "originality", "value", "emotional_impact", "entertainment_or_educational_value"),
    "context_quality": ("event_completeness", "preceding_context", "follow_up", "reaction_inclusion", "standalone_understanding"),
    "hook_quality": ("opening_strength", "immediate_context", "viewer_comprehension", "time_to_interesting_content"),
    "audio_quality": ("speech_clarity", "loudness_consistency", "noise", "audio_sync", "missing_speech"),
    "subtitle_quality": ("word_correctness", "timing_accuracy", "hinglish_roman_accuracy", "hindi_devanagari_correctness", "readability", "line_breaks"),
    "visual_quality": ("face_visibility", "subject_visibility", "gameplay_hud_preservation", "crop_correctness", "safe_margins", "caption_obstruction", "visual_composition"),
    "delivery_quality": ("export_compatibility", "correct_aspect_ratio", "av_integrity", "brand_correctness", "render_qa"),
}

DEFAULT_EVAL_PROFILES: tuple[dict[str, Any], ...] = (
    {
        "id": "profile_gaming",
        "content_type": "gaming",
        "display_name": "Gaming & Gameplay",
        "criteria": ["achievements", "fails", "reactions", "unexpected_events", "hud_preservation"],
        "notes": "Evaluates reaction completeness and HUD preservation; does not reward volume spikes alone.",
    },
    {
        "id": "profile_podcast",
        "content_type": "podcast",
        "display_name": "Podcasts",
        "criteria": ["memorable_statements", "interesting_discussions", "complete_qa", "speaker_context", "conversation_flow"],
        "notes": "Prioritizes coherent question/answer arcs and standalone ideas over loudness.",
    },
    {
        "id": "profile_interview",
        "content_type": "interview",
        "display_name": "Interviews",
        "criteria": ["memorable_statements", "complete_qa", "speaker_context", "insight_depth", "conversation_flow"],
        "notes": "Verifies full interviewer setup and guest payoff remain intact.",
    },
    {
        "id": "profile_educational",
        "content_type": "educational",
        "display_name": "Educational",
        "criteria": ["useful_explanations", "concept_completeness", "correct_terminology", "standalone_understanding", "educational_value"],
        "notes": "Measures technical accuracy and clarity without penalizing calm pacing.",
    },
    {
        "id": "profile_commentary",
        "content_type": "commentary",
        "display_name": "Commentary",
        "criteria": ["relevant_source_context", "commentary_quality", "argument_clarity", "original_interpretation"],
        "notes": "Checks setup-to-takeaway completeness.",
    },
    {
        "id": "profile_reaction",
        "content_type": "reaction",
        "display_name": "Reaction Videos",
        "criteria": ["relevant_source_context", "reaction_preservation", "timing_alignment", "original_event_interpretation"],
        "notes": "Requires both trigger context and genuine creator reaction.",
    },
    {
        "id": "profile_livestream_vod",
        "content_type": "livestream_vod",
        "display_name": "Recorded Livestreams",
        "criteria": ["context_completeness", "audio_separation", "chat_independent_understanding", "reaction_inclusion"],
        "notes": "Ensures clip stands alone without needing live chat history.",
    },
)


class CreateDatasetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_key: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=1000)
    content_type: str = Field(default="general", min_length=1, max_length=40)
    niche: str = Field(default="", max_length=80)
    primary_language: str = Field(default="en", min_length=1, max_length=32)
    script_profile: Literal["latin", "latin_hinglish", "devanagari", "mixed", "other"] = "latin"
    client_id: str | None = Field(default=None, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)
    is_synthetic: bool = False
    reviewer_name: str = Field(default="local_operator", min_length=1, max_length=80)


class UpdateDatasetStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: DatasetStatus


class AddDatasetMediaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    media_asset_id: str = Field(min_length=1, max_length=64)
    authorization_basis: str = Field(default="original_local_recording", min_length=1, max_length=64)
    notes: str = Field(default="", max_length=500)


class CreateGoldAnnotationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    media_asset_id: str = Field(min_length=1, max_length=64)
    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)
    event_category: str = Field(min_length=1, max_length=64)
    event_description: str = Field(default="", max_length=1000)
    context_before: str = Field(default="", max_length=1000)
    context_after: str = Field(default="", max_length=1000)
    value_reason: str = Field(default="", max_length=1000)
    opening_hook: str = Field(default="", max_length=500)
    reaction_required: bool = False
    expected_clip_start_sec: float | None = Field(default=None, ge=0.0)
    expected_clip_end_sec: float | None = Field(default=None, gt=0.0)
    content_type: str = Field(default="general", max_length=40)
    importance_label: ImportanceLabel = ImportanceLabel.GOOD_MOMENT
    reviewer_name: str = Field(default="local_operator", min_length=1, max_length=80)
    reviewer_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    notes: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def validate_bounds(self) -> "CreateGoldAnnotationRequest":
        if self.end_sec <= self.start_sec:
            raise ValueError("end_sec must be strictly greater than start_sec.")
        if self.expected_clip_start_sec is not None and self.expected_clip_end_sec is not None:
            if self.expected_clip_end_sec <= self.expected_clip_start_sec:
                raise ValueError("expected_clip_end_sec must be strictly greater than expected_clip_start_sec.")
        return self


class UpdateGoldAnnotationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_sec: float | None = Field(default=None, ge=0.0)
    end_sec: float | None = Field(default=None, gt=0.0)
    event_category: str | None = Field(default=None, max_length=64)
    event_description: str | None = Field(default=None, max_length=1000)
    context_before: str | None = Field(default=None, max_length=1000)
    context_after: str | None = Field(default=None, max_length=1000)
    value_reason: str | None = Field(default=None, max_length=1000)
    opening_hook: str | None = Field(default=None, max_length=500)
    reaction_required: bool | None = None
    expected_clip_start_sec: float | None = Field(default=None, ge=0.0)
    expected_clip_end_sec: float | None = Field(default=None, gt=0.0)
    importance_label: ImportanceLabel | None = None
    reviewer_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    notes: str | None = Field(default=None, max_length=1000)
    reviewer_name: str = Field(default="local_operator", min_length=1, max_length=80)


class SubmitCandidateReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str = Field(min_length=1, max_length=64)
    blind_mode: bool = False
    decision: HumanDecision
    rejection_reason: str = Field(default="", max_length=64)
    rejection_note: str = Field(default="", max_length=500)
    review_duration_sec: float | None = Field(default=None, ge=0.0, le=86400.0)
    reviewer_name: str = Field(default="local_operator", min_length=1, max_length=80)
    rubric_ratings: list[dict[str, Any]] = Field(default_factory=list, max_length=60)
    render_revision_id: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def validate_rejection_reason(self) -> "SubmitCandidateReviewRequest":
        if self.decision == HumanDecision.REJECT and self.rejection_reason and self.rejection_reason not in REJECTION_REASONS:
            raise ValueError(f"Unsupported rejection_reason: {self.rejection_reason!r}")
        return self


class TranscriptCorrectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transcription_id: str = Field(min_length=1, max_length=64)
    transcript_word_id: str | None = Field(default=None, max_length=64)
    original_text: str = Field(min_length=0, max_length=2000)
    corrected_text: str = Field(min_length=0, max_length=2000)
    original_start_sec: float | None = Field(default=None, ge=0.0)
    original_end_sec: float | None = Field(default=None, ge=0.0)
    corrected_start_sec: float | None = Field(default=None, ge=0.0)
    corrected_end_sec: float | None = Field(default=None, ge=0.0)
    original_script: str = Field(default="", max_length=40)
    corrected_script: str = Field(default="", max_length=40)
    reviewer_name: str = Field(default="local_operator", min_length=1, max_length=80)
    notes: str = Field(default="", max_length=500)


class RunBenchmarkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    detection_run_id: str | None = Field(default=None, max_length=64)
    iou_thresholds: list[float] = Field(default_factory=lambda: [0.15, 0.25, 0.4, 0.5], min_length=1, max_length=8)
    k_values: list[int] = Field(default_factory=lambda: [1, 3, 5, 10], min_length=1, max_length=6)
    min_gold_coverage_for_match: float = Field(default=0.5, gt=0.0, le=1.0)
    freeze_dataset: bool = True
    case_sensitive_wer: bool = False
    strip_punctuation_wer: bool = True
