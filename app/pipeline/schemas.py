"""Typed Pydantic schemas for Phase 7 Pipeline APIs and human VOD labeling."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class CreatePipelineRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str | None = Field(default=None, max_length=64)
    media_asset_id: str | None = Field(default=None, max_length=64)
    audio_stream_index: int | None = Field(default=None, ge=0, le=64)
    rule_pack_id: str | None = Field(default=None, max_length=64)
    whisper_model: str | None = Field(default=None, max_length=32)
    enable_vad: bool | None = None
    enable_ai_advisory: bool = False
    render_recommended: bool = False
    run_async: bool = True
    policy_overrides: dict[str, Any] = Field(default_factory=dict)


class ResumePipelineRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audio_stream_index: int | None = Field(default=None, ge=0, le=64)
    selected_work_item_ids: list[str] = Field(default_factory=list, max_length=100)
    render_selected: bool = False
    run_async: bool = True


class RetryStageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: Literal[
        "source_validation",
        "audio_selection",
        "transcription",
        "moment_detection",
        "candidate_preparation",
        "edit_render_prep",
        "rendering",
        "qa",
        "human_approval",
        "delivery",
    ]
    run_async: bool = True


class VodHumanLabelItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: Literal[
        "good_moment",
        "bad_moment",
        "borderline_moment",
        "missing_important_moment",
        "false_positive",
        "incorrect_crop",
        "incorrect_caption",
        "bad_edit_boundary",
        "unusable_audio",
        "good_client_ready_clip",
    ]
    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)
    candidate_id: str | None = Field(default=None, max_length=64)
    render_revision_id: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="", max_length=500)


class RecordVodEvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_id: str = Field(min_length=1, max_length=80)
    detection_run_id: str | None = Field(default=None, max_length=64)
    is_synthetic: bool = True
    fixture_provenance: str = Field(default="synthetic_vod_eval", max_length=120)
    labels: list[VodHumanLabelItem] = Field(min_length=1, max_length=500)
    iou_threshold: float = Field(default=0.3, gt=0.0, le=1.0)
