"""Typed contracts, enums, compliance notices & Pydantic v2 schemas for Phase 8 source acquisition."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

MANIFEST_SCHEMA_VERSION = 1

YOUTUBE_COMPLIANCE_NOTICE = (
    "CutVera can inspect YouTube broadcast information, but a YouTube URL alone "
    "does not guarantee an officially supported media acquisition path. Connect OBS "
    "or import an authorized recording to process the actual video."
)

AUTHORIZATION_DISCLAIMER = (
    "Declaring an authorization basis records operator provenance only; it does not "
    "override platform terms, copyright law, or contractual restrictions."
)


class SourceType(str, Enum):
    LOCAL_FILE = "local_file"
    YOUTUBE_REF = "youtube_ref"
    DIRECT_HTTP = "direct_http"
    HLS = "hls"
    DASH = "dash"
    OBS_CAPTURE = "obs_capture"
    LAN_SRT = "lan_srt"


class YouTubeSourceState(str, Enum):
    LIVE_NOW = "LIVE_NOW"
    UPCOMING = "UPCOMING"
    ENDED_ARCHIVE_STATUS_UNKNOWN = "ENDED_ARCHIVE_STATUS_UNKNOWN"
    NOT_CURRENTLY_LIVE = "NOT_CURRENTLY_LIVE"
    PRIVATE_OR_AUTH_REQUIRED = "PRIVATE_OR_AUTH_REQUIRED"
    UNAVAILABLE = "UNAVAILABLE"
    METADATA_UNAVAILABLE = "METADATA_UNAVAILABLE"
    UNSUPPORTED = "UNSUPPORTED"


class AcquisitionState(str, Enum):
    VALIDATING = "VALIDATING"
    READY = "READY"
    WAITING_FOR_SOURCE = "WAITING_FOR_SOURCE"
    CAPTURING = "CAPTURING"
    RECONNECTING = "RECONNECTING"
    INTERRUPTED = "INTERRUPTED"
    FINALIZING = "FINALIZING"
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    FAILED = "FAILED"
    UNSUPPORTED = "UNSUPPORTED"


class SegmentStatus(str, Enum):
    WRITING = "writing"
    PARTIAL = "partial"
    FINALIZED = "finalized"
    CORRUPT = "corrupt"
    MISSING = "missing"
    RECOVERED = "recovered"


class AuthorizationBasis(str, Enum):
    UNSPECIFIED = "unspecified"
    CLIENT_PROVIDED_PERMISSION = "client_provided_permission"
    CREATOR_OWNED_RECORDING = "creator_owned_recording"
    LICENSED_MEDIA = "licensed_media"
    ORIGINAL_LOCAL_RECORDING = "original_local_recording"
    OTHER_AUTHORIZED_ACCESS = "other_authorized_access"


class CaptureTopology(str, Enum):
    LOCAL_FILE = "local_file"
    DIRECT_URL = "direct_url"
    SAME_PC_OBS = "same_pc_obs"
    TWO_PC_LAN_FOLDER = "two_pc_lan_folder"
    TWO_PC_LAN_SRT = "two_pc_lan_srt"


class SourceValidationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    valid: bool
    source_type: SourceType
    source_identifier: str = ""
    normalized_ref_redacted: str = ""
    error_code: str | None = None
    message: str = ""
    warnings: list[str] = Field(default_factory=list)
    acquirable: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class SourceInspectionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_type: SourceType
    source_identifier: str
    original_ref_redacted: str
    title: str = ""
    availability_state: str
    expected_format: str = ""
    expected_size_bytes: int | None = None
    supports_range: bool = False
    acquirable: bool = False
    explanation: str = ""
    alternatives: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class AvailabilityCheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_type: SourceType
    availability_state: str
    reachable: bool
    acquirable: bool
    resumable: bool = False
    http_status: int | None = None
    content_type: str | None = None
    content_length: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    message: str = ""


class AdapterDiagnostics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    adapter_id: str
    source_type: SourceType
    available: bool
    status: Literal["OK", "WARNING", "NOT CONFIGURED", "UNAVAILABLE"]
    summary: str
    capabilities: dict[str, Any] = Field(default_factory=dict)
    limitations: list[str] = Field(default_factory=list)


# ------------------------------------------------------------------
# REST API Request Schemas (strict extra="forbid")
# ------------------------------------------------------------------
class ValidateSourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_type: SourceType | None = None
    source_ref: str = Field(min_length=1, max_length=2048)


class InspectSourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_type: SourceType | None = None
    source_ref: str = Field(min_length=1, max_length=2048)
    client_id: str | None = Field(default=None, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)
    persist_reference: bool = False
    authorization_basis: AuthorizationBasis = AuthorizationBasis.UNSPECIFIED
    authorization_note: str = Field(default="", max_length=500)


class CreateAcquisitionSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_type: SourceType
    source_ref: str = Field(min_length=1, max_length=2048)
    title: str = Field(default="", max_length=200)
    client_id: str | None = Field(default=None, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)
    authorization_basis: AuthorizationBasis
    authorization_acknowledged: bool = False
    authorization_note: str = Field(default="", max_length=500)
    segment_duration_sec: int | None = Field(default=None, ge=5, le=1800)
    obs_profile_id: str | None = Field(default=None, max_length=64)
    capture_topology: CaptureTopology | None = None
    auto_start: bool = False
    max_duration_sec: int | None = Field(default=None, ge=5, le=43_200)
    enqueue_pipeline_on_complete: bool = False


class StartObsAcquisitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    obs_profile_id: str = Field(min_length=1, max_length=64)
    client_id: str | None = Field(default=None, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)
    title: str = Field(default="OBS Live Capture", max_length=200)
    authorization_basis: AuthorizationBasis = AuthorizationBasis.CREATOR_OWNED_RECORDING
    authorization_acknowledged: bool = False
    authorization_note: str = Field(default="", max_length=500)
    start_obs_recording: bool = False
    segment_duration_sec: int | None = Field(default=None, ge=5, le=1800)
    session_password: str | None = Field(default=None, max_length=256)
    auto_consolidate_on_stop: bool = False
    enqueue_pipeline_on_complete: bool = False
    unattended_policy_confirmed: bool = False


class ScanObsFolderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    obs_profile_id: str | None = Field(default=None, max_length=64)
    recording_dir: str | None = Field(default=None, max_length=512)
    probe_candidates: bool = True


class IngestExistingObsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    obs_profile_id: str | None = Field(default=None, max_length=64)
    recording_dir: str | None = Field(default=None, max_length=512)
    selected_filenames: list[str] | None = Field(default=None, max_length=200)
    title: str = Field(default="Existing OBS Recording Ingest", max_length=200)
    client_id: str | None = Field(default=None, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)
    authorization_basis: AuthorizationBasis = AuthorizationBasis.CREATOR_OWNED_RECORDING
    authorization_acknowledged: bool = False
    authorization_note: str = Field(default="", max_length=500)
    auto_consolidate: bool = False
    enqueue_pipeline_on_complete: bool = False
    unattended_policy_confirmed: bool = False


class ProcessSessionAIRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str | None = Field(default=None, max_length=64)
    rule_pack_id: str | None = Field(default=None, max_length=64)
    run_async: bool = True
    confirmed: bool = False


class RecoverAcquisitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resume_capture: bool = False
    run_async: bool = True


class ObsProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, max_length=64)
    name: str = Field(min_length=1, max_length=100)
    host: str = Field(default="127.0.0.1", min_length=1, max_length=128)
    port: int = Field(default=4455, ge=1024, le=65535)
    topology: Literal["same_pc", "two_pc_lan"] = "same_pc"
    allow_remote_lan: bool = False
    control_enabled: bool = False
    recording_dir: str = Field(default="", max_length=512)
    auto_split_hint_sec: int = Field(default=300, ge=5, le=1800)
    srt_enabled: bool = False
    srt_listen_host: str = Field(default="", max_length=128)
    srt_port: int = Field(default=9000, ge=1024, le=65535)


class TestObsConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    obs_profile_id: str | None = Field(default=None, max_length=64)
    host: str | None = Field(default=None, max_length=128)
    port: int | None = Field(default=None, ge=1024, le=65535)
    allow_remote_lan: bool = False
    session_password: str | None = Field(default=None, max_length=256)
