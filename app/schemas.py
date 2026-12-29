"""Shared typed API and diagnostics schemas (Pydantic v2)."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class CheckStatus(str, Enum):
    OK = "OK"
    WARNING = "WARNING"
    FAILED = "FAILED"
    NOT_CONFIGURED = "NOT CONFIGURED"


class DoctorCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    status: CheckStatus
    required: bool = True
    summary: str
    remediation: str = ""
    details: dict[str, Any] = Field(default_factory=dict)


class DoctorReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app_version: str
    checked_at: datetime
    overall_status: CheckStatus
    exit_code: int
    ok_count: int
    warning_count: int
    failed_count: int
    not_configured_count: int
    checks: list[DoctorCheck]


class RootInfoResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app: str
    version: str
    phase: str
    status: str
    health_endpoint: str
    doctor_endpoint: str


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app: str = "cutvera"
    status: str = "ok"
    version: str
    timestamp: datetime
    uptime_sec: float


class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error: str
    message: str
    request_id: str | None = None


class AudioStreamResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    codec: str
    sample_rate: int | None = None
    channels: int | None = None
    duration_sec: float | None = None


class MediaAssetResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    original_filename: str
    managed_rel_path: str
    file_size_bytes: int
    sha256: str
    container_format: str
    duration_sec: float | None = None
    width: int | None = None
    height: int | None = None
    frame_rate_num: int | None = None
    frame_rate_den: int | None = None
    frame_rate_raw: str
    avg_frame_rate_raw: str
    is_vfr_suspected: bool
    video_codec: str
    pixel_format: str
    video_stream_count: int
    audio_stream_count: int
    audio_streams: list[AudioStreamResponse]
    probe_status: str
    created_at: str


class MediaListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[MediaAssetResponse]
    limit: int
    offset: int


class JobResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    media_asset_id: str | None = None
    job_type: str
    status: str
    progress: float
    created_at: str
    updated_at: str
    retry_count: int
    max_retry_count: int
    error_code: str | None = None
    error_message: str | None = None
    idempotency_key: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class JobListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[JobResponse]
    limit: int
    offset: int


class JobEventResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    job_id: str
    timestamp: str
    previous_state: str | None = None
    next_state: str
    event_type: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class JobEventListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str
    items: list[JobEventResponse]
    limit: int


class AudioTrackResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stream_index: int
    codec: str
    language: str
    title: str
    channels: int | None = None
    sample_rate: int | None = None
    duration_sec: float | None = None
    start_time_sec: float


class AudioTrackListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    media_id: str
    selection_required: bool
    items: list[AudioTrackResponse]


class CreateTranscriptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audio_stream_index: int | None = Field(default=None, ge=0, le=64)
    model_name: str | None = Field(default=None, max_length=32)
    language: str | None = Field(default=None, max_length=16)
    required_output_script: str | None = Field(default=None, max_length=32)
    vad_enabled: bool | None = None


class TranscriptionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    media_asset_id: str
    job_id: str | None = None
    version: int
    status: str
    approved: bool
    audio_stream_index: int
    audio_start_time_sec: float
    source_duration_sec: float
    detected_language: str
    language_probability: float | None = None
    forced_language: str | None = None
    required_output_script: str
    script_flags: dict[str, Any] = Field(default_factory=dict)
    validation_status: str
    validation_issues: list[str] = Field(default_factory=list)
    model_name: str
    model_repo: str
    model_revision: str
    compute_device: str
    compute_type: str
    settings_fingerprint: str
    processing_duration_sec: float
    schema_version: int
    created_at: str
    completed_at: str | None = None


class TranscriptionListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[TranscriptionResponse]
    limit: int
    offset: int


class TranscriptSegmentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    transcription_id: str
    chunk_index: int
    segment_index: int
    start_sec: float
    end_sec: float
    text: str
    avg_logprob: float | None = None
    no_speech_prob: float | None = None
    script_flags: dict[str, Any] = Field(default_factory=dict)


class TranscriptSegmentListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transcription_id: str
    items: list[TranscriptSegmentResponse]
    limit: int
    offset: int


class TranscriptWordResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    transcription_id: str
    segment_id: str
    word_index: int
    text: str
    start_sec: float | None = None
    end_sec: float | None = None
    probability: float | None = None
    timing_status: str
    script_flags: dict[str, Any] = Field(default_factory=dict)


class TranscriptWordListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transcription_id: str
    items: list[TranscriptWordResponse]
    limit: int
    offset: int


class TranscriptValidationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transcription_id: str
    status: str
    validation_status: str
    issues: list[str]
    script_flags: dict[str, Any]
    approved: bool


class CreateDetectionRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transcript_id: str = Field(min_length=1, max_length=64)
    rule_pack_id: str | None = Field(default=None, max_length=64)
    extract_audio: bool = True
    audio_track_kind: str | None = Field(default=None, max_length=16)
    enable_ai_advisory: bool = False


class DetectionRunResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    media_asset_id: str
    transcript_id: str
    job_id: str | None = None
    audio_stream_index: int
    rule_pack_id: str
    rule_pack_version: str
    scoring_version: str
    evidence_schema_version: int
    config_fingerprint: str
    transcript_fingerprint: str
    media_sha256: str
    audio_track_kind: str
    ai_provider: str
    ai_model: str | None = None
    ai_enabled: bool
    status: str
    candidate_count: int
    evidence_count: int
    merged_count: int
    duration_sec: float
    processing_duration_sec: float
    summary: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    completed_at: str | None = None


class DetectionRunListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[DetectionRunResponse]
    limit: int
    offset: int


class CandidateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    media_asset_id: str
    detection_run_id: str
    anchor_sec: float
    requested_start_sec: float
    requested_end_sec: float
    start_sec: float
    end_sec: float
    snap_start_review_required: bool
    snap_end_review_required: bool
    category: str
    title: str
    description: str
    editorial_score: float
    score_tier: str
    evidence_confidence: float
    evidence_coverage: float
    status: str
    review_required: bool
    merge_info: dict[str, Any] = Field(default_factory=dict)
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    ai_advisory: dict[str, Any] = Field(default_factory=dict)
    rule_pack_version: str
    pipeline_version: str
    created_at: str
    score_breakdown: dict[str, Any] | None = None
    review_events: list[dict[str, Any]] | None = None


class CandidateListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    items: list[CandidateResponse]
    limit: int
    offset: int


class EvidenceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    media_asset_id: str
    detection_run_id: str
    evidence_type: str
    source_modality: str
    layer: str
    source_record_ids: list[str]
    start_sec: float
    end_sec: float
    raw_measurement: dict[str, Any]
    normalized_value: float | None = None
    detection_method: str
    rule_id: str
    quality_state: str
    score_contribution: float | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class CandidateEvidenceListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str
    items: list[EvidenceResponse]


class EvaluationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    dataset_id: str
    dataset_version: int
    detection_run_id: str | None = None
    fixture_provenance: str
    is_synthetic: bool
    metrics: dict[str, Any]
    details: dict[str, Any]
    created_at: str


class BrandProfileResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    brand_id: str
    version: int
    display_name: str
    creator_handle: str
    is_example: bool
    sha256: str
    profile: dict[str, Any]
    created_at: str


class BrandProfileListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[BrandProfileResponse]


class ExportProfileResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    profile_id: str
    version: int
    display_name: str
    target_platform: str
    width: int
    height: int
    fps: int
    profile: dict[str, Any]
    created_at: str


class ExportProfileListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ExportProfileResponse]


class CreateRenderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brand_id: str = Field(default="apex_horizon", max_length=64)
    export_profile_id: str | None = Field(default=None, max_length=64)
    layout_mode: str | None = Field(default=None, max_length=32)
    encoder: str | None = Field(default=None, max_length=16)
    is_preview: bool = False


class RenderRevisionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    render_spec_id: str
    revision_number: int
    job_id: str | None = None
    supersedes_revision_id: str | None = None
    status: str
    approved: bool
    is_preview: bool
    output_rel_path: str | None = None
    contact_sheet_rel_path: str | None = None
    output_size_bytes: int
    encoder_used: str
    fallback_used: bool
    measured_lufs: float | None = None
    measured_true_peak: float | None = None
    loudness_action: str
    processing_duration_sec: float
    manifest: dict[str, Any] = Field(default_factory=dict)
    error_code: str | None = None
    error_message: str | None = None
    render_engine_version: str
    created_at: str
    completed_at: str | None = None
    spec: dict[str, Any] | None = None


class RenderRevisionListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    render_spec_id: str
    items: list[RenderRevisionResponse]


class RenderQAResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    render_revision_id: str
    overall_status: str
    technical_checks: list[dict[str, Any]]
    visual_checks: list[dict[str, Any]]
    summary: str
    created_at: str
