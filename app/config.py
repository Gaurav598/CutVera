"""Typed, validated TOML configuration loader with safe path resolution."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})

# Default application root: project root (parent of app/).
DEFAULT_APP_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = DEFAULT_APP_ROOT / "config.toml"


class ConfigError(ValueError):
    """Raised when configuration cannot be loaded or fails validation."""


class AppSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="CutVera", min_length=1, max_length=64)
    version: str = Field(default="0.15.0", min_length=1, max_length=32)
    environment: Literal["local", "test"] = "local"
    default_profile: str = Field(default="general", min_length=1, max_length=64)


class ServerSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = Field(default=8770, ge=1024, le=65535)
    max_request_bytes: int = Field(default=1_048_576, ge=1024, le=16_777_216)
    allowed_origins: list[str] = Field(default_factory=list)
    open_browser_on_launch: bool = True

    @field_validator("host")
    @classmethod
    def validate_loopback_only(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned not in LOOPBACK_HOSTS:
            raise ValueError(
                f"server.host must be loopback-only (127.0.0.1 or ::1), got {cleaned!r}"
            )
        return cleaned

    @field_validator("allowed_origins")
    @classmethod
    def validate_allowed_origins(cls, values: list[str]) -> list[str]:
        validated: list[str] = []
        for raw in values:
            origin = raw.strip().rstrip("/")
            if not origin or "*" in origin:
                raise ValueError(f"Wildcard or empty origin is forbidden: {raw!r}")
            parsed = urlparse(origin)
            if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
                "127.0.0.1",
                "localhost",
                "::1",
            }:
                raise ValueError(
                    f"allowed_origins entries must target loopback HTTP(S), got {raw!r}"
                )
            if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
                raise ValueError(f"allowed_origins entry must be bare origin, got {raw!r}")
            validated.append(origin)
        return validated


class PathsSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data_dir: str = "data"
    database_dir: str = "data/database"
    database_filename: str = "autoclipper.sqlite3"
    media_originals_dir: str = "data/media/originals"
    analysis_cache_dir: str = "data/cache/analysis"
    vision_cache_dir: str = "data/cache/vision"
    models_dir: str = "data/models"
    whisper_models_dir: str = "data/models/whisper"
    vad_models_dir: str = "data/models/vad"
    face_models_dir: str = "data/models/face"
    brands_dir: str = "data/brands"
    logs_dir: str = "data/logs"
    exports_dir: str = "data/exports"
    uploads_dir: str = "data/uploads"
    deliveries_dir: str = "data/deliveries"
    captures_dir: str = "data/captures"
    temp_dir: str = "data/temp"
    # Reserved paths for later phases (kept configurable inside data_dir).
    raw_dir: str = "data/raw"
    renders_dir: str = "data/renders"
    proxies_dir: str = "data/proxies"
    cache_dir: str = "data/cache"
    frontend_dist_dir: str = "frontend/dist"

    @field_validator(
        "data_dir",
        "database_dir",
        "media_originals_dir",
        "analysis_cache_dir",
        "vision_cache_dir",
        "models_dir",
        "whisper_models_dir",
        "vad_models_dir",
        "face_models_dir",
        "brands_dir",
        "logs_dir",
        "exports_dir",
        "uploads_dir",
        "deliveries_dir",
        "captures_dir",
        "raw_dir",
        "renders_dir",
        "proxies_dir",
        "cache_dir",
        "frontend_dist_dir",
    )
    @classmethod
    def non_empty_path(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Path setting must not be empty")
        if "\x00" in cleaned:
            raise ValueError("Path setting must not contain NUL bytes")
        return cleaned

    @field_validator("database_filename")
    @classmethod
    def validate_db_filename(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned or "\x00" in cleaned:
            raise ValueError(
                f"paths.database_filename must be a bare filename without separators: {value!r}"
            )
        return cleaned

    @field_validator("temp_dir")
    @classmethod
    def validate_temp_dir(cls, value: str) -> str:
        cleaned = value.strip()
        if "\x00" in cleaned:
            raise ValueError("temp_dir must not contain NUL bytes")
        return cleaned


class UploadSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_size_bytes: int = Field(default=4_194_304, ge=65_536, le=16_777_216)
    max_total_bytes: int = Field(default=10_737_418_240, ge=1_048_576, le=107_374_182_400)
    session_ttl_hours: int = Field(default=24, ge=1, le=168)


class DatabaseSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    busy_timeout_ms: int = Field(default=5000, ge=100, le=60_000)
    synchronous: Literal["NORMAL", "FULL"] = "NORMAL"


class ResourcesSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_concurrent_probes: int = Field(default=2, ge=1, le=8)
    max_concurrent_transcodes: int = Field(default=1, ge=1, le=2)
    max_heavy_compute: int = Field(default=1, ge=1, le=2)
    lease_timeout_sec: float = Field(default=30.0, ge=0.1, le=600.0)


class CacheSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    max_bytes: int = Field(default=268_435_456, ge=65_536, le=4_294_967_296)
    max_entry_bytes: int = Field(default=16_777_216, ge=1024, le=67_108_864)
    retention_days: int = Field(default=30, ge=1, le=365)

    @model_validator(mode="after")
    def validate_entry_size(self) -> "CacheSection":
        if self.max_entry_bytes > self.max_bytes:
            raise ValueError("cache.max_entry_bytes must not exceed cache.max_bytes")
        return self


class TranscriptionSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_model: Literal["large-v3-turbo", "medium"] = "large-v3-turbo"
    device: Literal["auto", "cuda", "cpu"] = "auto"
    cuda_compute_type: Literal["int8_float16", "float16", "int8"] = "int8_float16"
    cpu_compute_type: Literal["int8", "int8_float32", "float32"] = "int8"
    beam_size: int = Field(default=5, ge=1, le=10)
    patience: float = Field(default=1.0, gt=0.0, le=5.0)
    temperature: float = Field(default=0.0, ge=0.0, le=1.0)
    word_timestamps: bool = True
    required_output_script: Literal["auto", "latin_hinglish", "english", "devanagari"] = "auto"
    chunk_duration_sec: float = Field(default=300.0, ge=10.0, le=1800.0)
    chunk_overlap_sec: float = Field(default=5.0, ge=0.0, le=30.0)
    unload_after_job: bool = True
    cpu_threads: int = Field(default=4, ge=1, le=16)

    @model_validator(mode="after")
    def validate_chunk_overlap(self) -> "TranscriptionSection":
        if self.chunk_overlap_sec >= self.chunk_duration_sec / 2.0:
            raise ValueError(
                "transcription.chunk_overlap_sec must be strictly less than half of chunk_duration_sec"
            )
        return self


class VadSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    model_filename: str = "silero_vad_v5.onnx"
    sample_rate: Literal[16000] = 16000
    threshold: float = Field(default=0.5, gt=0.0, lt=1.0)
    neg_threshold: float = Field(default=0.35, gt=0.0, lt=1.0)
    min_speech_duration_ms: int = Field(default=250, ge=50, le=10_000)
    min_silence_duration_ms: int = Field(default=100, ge=20, le=10_000)
    speech_pad_ms: int = Field(default=30, ge=0, le=1000)
    merge_gap_ms: int = Field(default=150, ge=0, le=5000)

    @field_validator("model_filename")
    @classmethod
    def validate_model_filename(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned or "\x00" in cleaned:
            raise ValueError(f"vad.model_filename must be a bare filename: {value!r}")
        return cleaned

    @model_validator(mode="after")
    def validate_thresholds(self) -> "VadSection":
        if self.neg_threshold >= self.threshold:
            raise ValueError("vad.neg_threshold must be strictly less than vad.threshold")
        return self


class PauseSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_pause_sec: float = Field(default=0.25, gt=0.0, le=10.0)
    max_snap_sec: float = Field(default=0.5, gt=0.0, le=5.0)


class DetectionSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_rule_pack: str = Field(default="general", min_length=1, max_length=64)
    audio_window_sec: float = Field(default=0.5, ge=0.1, le=5.0)
    audio_hop_sec: float = Field(default=0.25, ge=0.05, le=2.5)
    baseline_warmup_sec: float = Field(default=10.0, ge=0.0, le=300.0)
    baseline_min_rms: float = Field(default=0.005, gt=0.0, lt=0.5)
    baseline_alpha: float = Field(default=0.08, gt=0.0, le=0.5)
    baseline_z_threshold: float = Field(default=2.0, ge=0.5, le=10.0)
    baseline_db_delta_min: float = Field(default=6.0, ge=1.0, le=40.0)
    baseline_db_delta_max: float = Field(default=30.0, ge=6.0, le=60.0)
    baseline_min_speech_ratio: float = Field(default=0.3, ge=0.05, le=1.0)
    speech_density_window_sec: float = Field(default=8.0, ge=2.0, le=60.0)
    speech_density_z_threshold: float = Field(default=1.8, ge=0.5, le=10.0)
    pre_context_sec: float = Field(default=12.0, ge=0.0, le=120.0)
    post_context_sec: float = Field(default=8.0, ge=0.0, le=120.0)
    min_candidate_duration_sec: float = Field(default=5.0, ge=1.0, le=120.0)
    max_candidate_duration_sec: float = Field(default=60.0, ge=5.0, le=300.0)
    merge_window_sec: float = Field(default=6.0, ge=0.0, le=60.0)
    cooldown_sec: float = Field(default=4.0, ge=0.0, le=60.0)
    min_separation_sec: float = Field(default=2.0, ge=0.0, le=60.0)
    max_candidates_per_hour: int = Field(default=30, ge=1, le=200)
    duplicate_iou_threshold: float = Field(default=0.5, gt=0.0, le=1.0)
    track_is_mic_only: bool = False

    @model_validator(mode="after")
    def validate_detection_bounds(self) -> "DetectionSection":
        if self.audio_hop_sec > self.audio_window_sec:
            raise ValueError("detection.audio_hop_sec must not exceed detection.audio_window_sec")
        if self.baseline_db_delta_max <= self.baseline_db_delta_min:
            raise ValueError("detection.baseline_db_delta_max must exceed baseline_db_delta_min")
        if self.max_candidate_duration_sec < self.min_candidate_duration_sec:
            raise ValueError(
                "detection.max_candidate_duration_sec must be >= min_candidate_duration_sec"
            )
        return self


class ScoringWeightsSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_significance: float = Field(default=0.28, ge=0.0, le=1.0)
    vocal_intensity: float = Field(default=0.14, ge=0.0, le=1.0)
    reaction_speech_dynamics: float = Field(default=0.16, ge=0.0, le=1.0)
    context_completeness: float = Field(default=0.16, ge=0.0, le=1.0)
    independent_corroboration: float = Field(default=0.16, ge=0.0, le=1.0)
    transcript_reliability: float = Field(default=0.10, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def validate_weight_sum(self) -> "ScoringWeightsSection":
        total = (
            self.event_significance
            + self.vocal_intensity
            + self.reaction_speech_dynamics
            + self.context_completeness
            + self.independent_corroboration
            + self.transcript_reliability
        )
        if abs(total - 1.0) > 1e-4:
            raise ValueError(f"scoring.weights must sum to 1.0 (got {total:.4f})")
        return self


class ScoringThresholdsSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    excellent: float = Field(default=80.0, ge=0.0, le=100.0)
    strong: float = Field(default=65.0, ge=0.0, le=100.0)
    moderate: float = Field(default=45.0, ge=0.0, le=100.0)
    weak: float = Field(default=25.0, ge=0.0, le=100.0)

    @model_validator(mode="after")
    def validate_order(self) -> "ScoringThresholdsSection":
        if not (self.weak < self.moderate < self.strong < self.excellent):
            raise ValueError("scoring.thresholds must satisfy weak < moderate < strong < excellent")
        return self


class ScoringSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scoring_version: str = "1.0.0"
    weights: ScoringWeightsSection = Field(default_factory=ScoringWeightsSection)
    thresholds: ScoringThresholdsSection = Field(default_factory=ScoringThresholdsSection)
    single_weak_cue_cap: float = Field(default=54.0, ge=10.0, le=100.0)
    mixed_audio_vocal_penalty: float = Field(default=0.35, ge=0.0, le=1.0)
    low_transcript_penalty: float = Field(default=0.25, ge=0.0, le=1.0)


class AdvisorySection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    provider: Literal["disabled", "ollama"] = "disabled"
    ollama_model: str = Field(default="nanbeige/Nanbeige4.3-3B:q4_k_m", min_length=1, max_length=128)
    ollama_base_url: str = "http://127.0.0.1:11434"
    timeout_sec: float = Field(default=45.0, ge=1.0, le=300.0)
    max_prompt_chars: int = Field(default=6000, ge=500, le=20_000)
    max_output_tokens: int = Field(default=600, ge=64, le=2048)
    max_candidates_per_run: int = Field(default=10, ge=1, le=100)
    keep_alive: str = Field(default="0", min_length=1, max_length=16)

    @field_validator("ollama_base_url")
    @classmethod
    def validate_advisory_loopback(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise ValueError("advisory.ollama_base_url must target loopback only")
        return cleaned


class FaceSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    model_filename: str = "face_detection_yunet_2023mar.onnx"
    sample_fps: float = Field(default=2.0, gt=0.2, le=15.0)
    max_sampled_frames: int = Field(default=180, ge=10, le=1200)
    confidence_threshold: float = Field(default=0.6, gt=0.1, lt=1.0)
    nms_threshold: float = Field(default=0.3, gt=0.05, lt=0.95)
    min_track_confidence: float = Field(default=0.5, gt=0.1, lt=1.0)
    selection_strategy: Literal["largest_face", "center_weighted", "manual_track", "keep_full_scene"] = "largest_face"
    smoothing_alpha: float = Field(default=0.25, gt=0.01, le=1.0)
    dead_zone_ratio: float = Field(default=0.03, ge=0.0, le=0.25)
    max_speed_norm_per_sec: float = Field(default=0.45, gt=0.05, le=5.0)
    hold_loss_sec: float = Field(default=1.0, ge=0.0, le=10.0)
    scene_cut_threshold: float = Field(default=28.0, ge=5.0, le=120.0)

    @field_validator("model_filename")
    @classmethod
    def validate_face_model_filename(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned or "\x00" in cleaned:
            raise ValueError(f"face.model_filename must be a bare filename: {value!r}")
        return cleaned


class CaptionSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    words_per_group: int = Field(default=3, ge=1, le=8)
    font_allowlist_dirs: list[str] = Field(default_factory=lambda: [r"C:\Windows\Fonts"])
    default_latin_font: str = "Arial"
    default_devanagari_font: str = "Nirmala UI"
    safe_margin_x_px: int = Field(default=80, ge=20, le=300)
    safe_margin_bottom_px: int = Field(default=340, ge=80, le=700)
    safe_margin_top_px: int = Field(default=160, ge=40, le=500)
    profanity_masking: bool = False
    profanity_terms: list[str] = Field(default_factory=list)


class RenderSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_export_profile: str = "youtube_shorts"
    default_layout: Literal[
        "portrait_fill",
        "portrait_fit",
        "stacked_split",
        "gaming_facecam",
        "speaker_focus",
        "manual_crop",
    ] = "portrait_fit"
    encoder: Literal["auto", "h264_nvenc", "libx264"] = "auto"
    nvenc_preset: str = "p4"
    x264_preset: str = "medium"
    target_lufs: float = Field(default=-14.0, ge=-30.0, le=-6.0)
    true_peak_dbtp: float = Field(default=-1.0, ge=-6.0, le=0.0)
    loudness_tolerance_lu: float = Field(default=2.0, ge=0.5, le=8.0)
    duration_tolerance_sec: float = Field(default=0.35, ge=0.05, le=2.0)
    max_output_bytes: int = Field(default=524_288_000, ge=1_048_576, le=4_294_967_296)
    generate_contact_sheet: bool = True


class FFmpegSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    probe_timeout_sec: int = Field(default=15, ge=2, le=120)
    exec_timeout_sec: int = Field(default=300, ge=5, le=7200)
    max_output_bytes: int = Field(default=1_048_576, ge=16_384, le=16_777_216)
    enable_nvenc_probe: bool = True

    @field_validator("ffmpeg_path", "ffprobe_path")
    @classmethod
    def validate_exe_path(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        if "\x00" in cleaned:
            raise ValueError("Executable path must not contain NUL bytes")
        candidate = Path(cleaned)
        if not candidate.is_absolute():
            raise ValueError(
                f"FFmpeg executable path must be absolute (or empty), got {cleaned!r}"
            )
        return str(candidate)


class LoggingSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: str = "INFO"
    json_file_enabled: bool = True
    log_filename: str = "autoclipper.jsonl"
    max_bytes: int = Field(default=5 * 1024 * 1024, ge=65_536, le=100 * 1024 * 1024)
    backup_count: int = Field(default=5, ge=1, le=20)

    @field_validator("level")
    @classmethod
    def validate_level(cls, value: str) -> str:
        upper = value.strip().upper()
        if upper not in VALID_LOG_LEVELS:
            raise ValueError(f"logging.level must be one of {sorted(VALID_LOG_LEVELS)}")
        return upper

    @field_validator("log_filename")
    @classmethod
    def validate_log_filename(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
            raise ValueError(
                f"logging.log_filename must be a bare filename without path separators: {value!r}"
            )
        return cleaned


class LimitsSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_concurrent_jobs: int = Field(default=1, ge=1, le=4)
    default_max_retries: int = Field(default=2, ge=0, le=10)
    disk_warn_gb: float = Field(default=20.0, gt=0.0, le=10_000.0)
    disk_fail_gb: float = Field(default=10.0, gt=0.0, le=10_000.0)
    raw_retention_days: int = Field(default=7, ge=1, le=365)
    temp_retention_days: int = Field(default=3, ge=1, le=90)

    @model_validator(mode="after")
    def validate_disk_thresholds(self) -> "LimitsSection":
        if self.disk_fail_gb >= self.disk_warn_gb:
            raise ValueError("limits.disk_fail_gb must be strictly less than limits.disk_warn_gb")
        return self


class AcquisitionSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    segment_duration_sec: int = Field(default=300, ge=5, le=1800)
    container_format: Literal["mkv", "ts"] = "mkv"
    max_retries: int = Field(default=3, ge=0, le=12)
    retry_base_delay_sec: float = Field(default=1.0, ge=0.05, le=30.0)
    retry_max_delay_sec: float = Field(default=30.0, ge=0.5, le=300.0)
    connect_timeout_sec: float = Field(default=10.0, ge=1.0, le=60.0)
    read_timeout_sec: float = Field(default=30.0, ge=2.0, le=300.0)
    max_download_bytes: int = Field(default=53_687_091_200, ge=1_048_576, le=549_755_813_888)
    emergency_reserve_gb: float = Field(default=12.0, ge=1.0, le=500.0)
    allowed_remote_ports: list[int] = Field(default_factory=lambda: [80, 443, 8000, 8080, 8443])
    allow_private_lan_obs: bool = False
    obs_default_host: str = Field(default="127.0.0.1", min_length=1, max_length=128)
    obs_default_port: int = Field(default=4455, ge=1024, le=65535)
    obs_allow_control: bool = False
    obs_poll_interval_sec: float = Field(default=2.0, ge=0.25, le=30.0)
    obs_stability_checks: int = Field(default=2, ge=1, le=10)
    srt_enabled: bool = False
    srt_bind_host: str = Field(default="", max_length=128)
    srt_port: int = Field(default=9000, ge=1024, le=65535)
    youtube_api_key_env: str = Field(default="YOUTUBE_API_KEY", min_length=1, max_length=64)
    obs_password_env: str = Field(default="OBS_WEBSOCKET_PASSWORD", min_length=1, max_length=64)
    hls_poll_interval_sec: float = Field(default=2.0, ge=0.5, le=30.0)
    hls_max_live_seconds: int = Field(default=36_000, ge=60, le=86_400)

    @field_validator("allowed_remote_ports")
    @classmethod
    def validate_ports(cls, ports: list[int]) -> list[int]:
        out: list[int] = []
        for p in ports:
            if not (1 <= int(p) <= 65535):
                raise ValueError(f"Invalid remote port: {p}")
            out.append(int(p))
        if not out:
            raise ValueError("allowed_remote_ports must not be empty")
        return out

    @field_validator("srt_bind_host")
    @classmethod
    def refuse_wildcard_srt_bind(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned in {"0.0.0.0", "::", "*"}:
            raise ValueError("acquisition.srt_bind_host must not bind to wildcard 0.0.0.0/::; specify an explicit loopback or LAN interface IP.")
        return cleaned


class VisionSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    default_model: str = Field(default="qwen3-vl:4b", min_length=1, max_length=128)
    comparison_model: str = Field(default="qwen3.5:4b", min_length=1, max_length=128)
    embedding_model: str = Field(default="nomic-embed-text:latest", min_length=1, max_length=128)
    ollama_base_url: str = "http://127.0.0.1:11434"
    max_frames: int = Field(default=10, ge=2, le=16)
    target_fps: float = Field(default=0.75, ge=0.1, le=2.0)
    max_frame_width: int = Field(default=768, ge=160, le=1280)
    max_frame_height: int = Field(default=768, ge=160, le=1280)
    jpeg_quality: int = Field(default=80, ge=40, le=95)
    max_request_image_bytes: int = Field(default=6_291_456, ge=65_536, le=20_971_520)
    max_candidate_duration_sec: float = Field(default=90.0, ge=5.0, le=300.0)
    scene_change_threshold: float = Field(default=22.0, ge=5.0, le=120.0)
    inference_timeout_sec: float = Field(default=120.0, ge=5.0, le=600.0)
    keep_alive: str = Field(default="0", min_length=1, max_length=16)
    retain_audit_frames: bool = True
    allow_experimental_models: bool = False
    num_ctx: int = Field(default=8192, ge=1024, le=16_384)
    num_predict: int = Field(default=1536, ge=128, le=4096)
    temperature: float = Field(default=0.1, ge=0.0, le=1.0)

    @field_validator("ollama_base_url")
    @classmethod
    def validate_vision_loopback(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise ValueError("vision.ollama_base_url must target loopback only")
        return cleaned


class OptionalAISection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ollama_enabled: bool = True
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_timeout_sec: float = Field(default=2.0, ge=0.2, le=15.0)

    @field_validator("ollama_base_url")
    @classmethod
    def validate_ollama_loopback(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise ValueError("optional_ai.ollama_base_url must target loopback only")
        return cleaned


def ensure_within_root(target: Path, root: Path, *, label: str = "path") -> Path:
    """Resolve `target` and verify it remains inside or equal to `root`."""
    resolved_root = root.resolve()
    resolved_target = target.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise ConfigError(
            f"Configured {label} ({resolved_target}) escapes data_dir ({resolved_root})."
        ) from exc
    return resolved_target


class PublishingSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    default_privacy: Literal["private", "unlisted", "public"] = "private"
    chunk_size_bytes: int = Field(default=8_388_608, ge=262_144, le=33_554_432)  # 8 MiB, Google 256 KiB multiple
    max_concurrent_uploads: int = Field(default=1, ge=1, le=2)
    upload_timeout_sec: float = Field(default=60.0, ge=5.0, le=300.0)
    scheduler_poll_sec: float = Field(default=15.0, ge=2.0, le=300.0)
    max_retries: int = Field(default=3, ge=0, le=8)
    retry_base_delay_sec: float = Field(default=2.0, ge=0.2, le=60.0)
    oauth_client_id_env: str = Field(default="YOUTUBE_OAUTH_CLIENT_ID", min_length=1, max_length=64)
    oauth_client_secret_env: str = Field(default="YOUTUBE_OAUTH_CLIENT_SECRET", min_length=1, max_length=64)
    api_quota_daily_limit: int = Field(default=10_000, ge=100, le=10_000_000)

    @field_validator("chunk_size_bytes")
    @classmethod
    def check_chunk_multiple(cls, v: int) -> int:
        if v % 262_144 != 0:
            raise ValueError("publishing.chunk_size_bytes must be a multiple of 262144 bytes (256 KiB).")
        return v


class InstagramSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    graph_api_version: str = Field(default="v22.0", min_length=2, max_length=16)
    app_id_env: str = Field(default="META_APP_ID", min_length=1, max_length=64)
    app_secret_env: str = Field(default="META_APP_SECRET", min_length=1, max_length=64)
    redirect_uri_env: str = Field(default="META_INSTAGRAM_REDIRECT_URI", min_length=1, max_length=64)
    media_delivery_mode: Literal["disabled", "signed_https_origin", "s3_compatible"] = "disabled"
    media_origin_base_url_env: str = Field(default="INSTAGRAM_MEDIA_ORIGIN_BASE_URL", min_length=1, max_length=64)
    staged_media_ttl_sec: int = Field(default=1800, ge=120, le=86_400)
    max_staged_bytes: int = Field(default=1_073_741_824, ge=1_048_576, le=2_147_483_648)
    container_poll_interval_sec: float = Field(default=3.0, ge=0.5, le=30.0)
    container_max_poll_attempts: int = Field(default=40, ge=1, le=200)
    share_to_feed_default: bool = True
    reels_spec_version: str = Field(default="2026.1", min_length=1, max_length=32)
    reels_min_duration_sec: float = Field(default=3.0, ge=1.0, le=60.0)
    reels_warn_duration_sec: float = Field(default=90.0, ge=15.0, le=900.0)
    reels_max_duration_sec: float = Field(default=900.0, ge=60.0, le=3600.0)
    reels_warn_file_size_bytes: int = Field(default=314_572_800, ge=1_048_576, le=2_147_483_648)
    reels_max_file_size_bytes: int = Field(default=1_073_741_824, ge=10_485_760, le=4_294_967_296)
    reels_min_fps: float = Field(default=23.0, ge=10.0, le=30.0)
    reels_max_fps: float = Field(default=60.0, ge=24.0, le=120.0)
    caption_max_chars: int = Field(default=2200, ge=100, le=4000)
    max_hashtags: int = Field(default=30, ge=1, le=30)


class AppConfig(BaseModel):
    """Top-level validated configuration object (contains zero secrets)."""

    model_config = ConfigDict(extra="forbid")

    app: AppSection = Field(default_factory=AppSection)
    server: ServerSection = Field(default_factory=ServerSection)
    paths: PathsSection = Field(default_factory=PathsSection)
    database: DatabaseSection = Field(default_factory=DatabaseSection)
    upload: UploadSection = Field(default_factory=UploadSection)
    resources: ResourcesSection = Field(default_factory=ResourcesSection)
    cache: CacheSection = Field(default_factory=CacheSection)
    transcription: TranscriptionSection = Field(default_factory=TranscriptionSection)
    vad: VadSection = Field(default_factory=VadSection)
    pause: PauseSection = Field(default_factory=PauseSection)
    detection: DetectionSection = Field(default_factory=DetectionSection)
    scoring: ScoringSection = Field(default_factory=ScoringSection)
    advisory: AdvisorySection = Field(default_factory=AdvisorySection)
    face: FaceSection = Field(default_factory=FaceSection)
    captions: CaptionSection = Field(default_factory=CaptionSection)
    render: RenderSection = Field(default_factory=RenderSection)
    ffmpeg: FFmpegSection = Field(default_factory=FFmpegSection)
    logging: LoggingSection = Field(default_factory=LoggingSection)
    limits: LimitsSection = Field(default_factory=LimitsSection)
    acquisition: AcquisitionSection = Field(default_factory=AcquisitionSection)
    vision: VisionSection = Field(default_factory=VisionSection)
    publishing: PublishingSection = Field(default_factory=PublishingSection)
    instagram: InstagramSection = Field(default_factory=InstagramSection)
    optional_ai: OptionalAISection = Field(default_factory=OptionalAISection)

    def resolve_path(self, raw_path: str, base_dir: Path | None = None) -> Path:
        root = (base_dir or DEFAULT_APP_ROOT).resolve()
        candidate = Path(raw_path)
        if candidate.is_absolute():
            return candidate.resolve()
        return (root / candidate).resolve()

    def _resolve_in_data_dir(
        self, raw_path: str, *, label: str, base_dir: Path | None = None
    ) -> Path:
        data_root = self.resolved_data_dir(base_dir)
        resolved = self.resolve_path(raw_path, base_dir)
        return ensure_within_root(resolved, data_root, label=label)

    def resolved_data_dir(self, base_dir: Path | None = None) -> Path:
        return self.resolve_path(self.paths.data_dir, base_dir)

    def resolved_database_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.database_dir, label="database_dir", base_dir=base_dir
        )

    def resolved_database_path(self, base_dir: Path | None = None) -> Path:
        db_dir = self.resolved_database_dir(base_dir)
        return ensure_within_root(
            db_dir / self.paths.database_filename, db_dir, label="database_filename"
        )

    def resolved_media_originals_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.media_originals_dir, label="media_originals_dir", base_dir=base_dir
        )

    def resolved_analysis_cache_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.analysis_cache_dir, label="analysis_cache_dir", base_dir=base_dir
        )

    def resolved_vision_cache_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.vision_cache_dir, label="vision_cache_dir", base_dir=base_dir
        )

    def resolved_models_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.models_dir, label="models_dir", base_dir=base_dir
        )

    def resolved_whisper_models_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.whisper_models_dir, label="whisper_models_dir", base_dir=base_dir
        )

    def resolved_vad_models_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.vad_models_dir, label="vad_models_dir", base_dir=base_dir
        )

    def resolved_vad_model_path(self, base_dir: Path | None = None) -> Path:
        vad_dir = self.resolved_vad_models_dir(base_dir)
        return ensure_within_root(
            vad_dir / self.vad.model_filename, vad_dir, label="vad.model_filename"
        )

    def resolved_face_models_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.face_models_dir, label="face_models_dir", base_dir=base_dir
        )

    def resolved_face_model_path(self, base_dir: Path | None = None) -> Path:
        face_dir = self.resolved_face_models_dir(base_dir)
        return ensure_within_root(
            face_dir / self.face.model_filename, face_dir, label="face.model_filename"
        )

    def resolved_brands_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.brands_dir, label="brands_dir", base_dir=base_dir
        )

    def resolved_renders_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.renders_dir, label="renders_dir", base_dir=base_dir
        )

    def resolved_temp_dir(self, base_dir: Path | None = None) -> Path:
        raw = self.paths.temp_dir or f"{self.paths.data_dir}/temp"
        return self._resolve_in_data_dir(raw, label="temp_dir", base_dir=base_dir)

    def resolved_logs_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(self.paths.logs_dir, label="logs_dir", base_dir=base_dir)

    def resolved_log_file(self, base_dir: Path | None = None) -> Path:
        return self.resolved_logs_dir(base_dir) / self.logging.log_filename

    def resolved_exports_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.exports_dir, label="exports_dir", base_dir=base_dir
        )

    def resolved_uploads_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.uploads_dir, label="uploads_dir", base_dir=base_dir
        )

    def resolved_deliveries_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.deliveries_dir, label="deliveries_dir", base_dir=base_dir
        )

    def resolved_captures_dir(self, base_dir: Path | None = None) -> Path:
        return self._resolve_in_data_dir(
            self.paths.captures_dir, label="captures_dir", base_dir=base_dir
        )

    def resolved_frontend_dist_dir(self, base_dir: Path | None = None) -> Path:
        return self.resolve_path(self.paths.frontend_dist_dir, base_dir)

    def resolved_storage_dirs(self, base_dir: Path | None = None) -> dict[str, Path]:
        return {
            "data_dir": self.resolved_data_dir(base_dir),
            "database_dir": self.resolved_database_dir(base_dir),
            "media_originals_dir": self.resolved_media_originals_dir(base_dir),
            "cache_dir": self._resolve_in_data_dir(
                self.paths.cache_dir, label="cache_dir", base_dir=base_dir
            ),
            "analysis_cache_dir": self.resolved_analysis_cache_dir(base_dir),
            "vision_cache_dir": self.resolved_vision_cache_dir(base_dir),
            "models_dir": self.resolved_models_dir(base_dir),
            "whisper_models_dir": self.resolved_whisper_models_dir(base_dir),
            "vad_models_dir": self.resolved_vad_models_dir(base_dir),
            "face_models_dir": self.resolved_face_models_dir(base_dir),
            "brands_dir": self.resolved_brands_dir(base_dir),
            "renders_dir": self.resolved_renders_dir(base_dir),
            "uploads_dir": self.resolved_uploads_dir(base_dir),
            "deliveries_dir": self.resolved_deliveries_dir(base_dir),
            "captures_dir": self.resolved_captures_dir(base_dir),
            "temp_dir": self.resolved_temp_dir(base_dir),
            "logs_dir": self.resolved_logs_dir(base_dir),
            "exports_dir": self.resolved_exports_dir(base_dir),
        }

    def allowed_host_header_values(self) -> frozenset[str]:
        port = self.server.port
        return frozenset(
            {
                f"127.0.0.1:{port}",
                f"localhost:{port}",
                f"[::1]:{port}",
                "127.0.0.1",
                "localhost",
                "[::1]",
            }
        )

    def allowed_origin_values(self) -> frozenset[str]:
        port = self.server.port
        defaults = {
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
            f"http://[::1]:{port}",
        }
        return frozenset(defaults | set(self.server.allowed_origins))


def resolve_config_path(config_path: str | Path | None = None) -> Path:
    if config_path is not None:
        return Path(config_path).resolve()
    env_override = os.environ.get("AUTOCLIPPER_CONFIG", "").strip()
    if env_override:
        return Path(env_override).resolve()
    return DEFAULT_CONFIG_PATH.resolve()


def load_local_env(env_path: Path | None = None, *, override: bool = False) -> list[str]:
    """Load simple KEY=VALUE entries from a local .env file into os.environ.

    - Zero external dependencies (no python-dotenv).
    - Never overwrites already-set OS environment variables unless override=True.
    - Returns loaded KEY NAMES only — never logs, prints, or returns secret values.
    """
    import re

    target = (env_path if env_path is not None else (DEFAULT_APP_ROOT / ".env")).resolve()
    if not target.is_file():
        return []
    key_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    loaded_keys: list[str] = []
    try:
        raw = target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        if "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        key = key.strip()
        if not key_re.fullmatch(key):
            continue
        val = val.strip()
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        if "\x00" in val or "\r" in val or "\n" in val:
            continue
        if override or key not in os.environ or not os.environ[key]:
            os.environ[key] = val
            loaded_keys.append(key)
    return loaded_keys


def load_config(config_path: str | Path | None = None) -> AppConfig:
    target = resolve_config_path(config_path)
    # Load sibling .env cleanly (zero-cost no-op when absent; never overrides OS env).
    load_local_env(target.parent / ".env", override=False)
    if not target.exists():
        raise ConfigError(
            f"Configuration file not found: {target.name}. "
            "Copy config.example.toml to config.toml and configure FFmpeg paths."
        )
    if not target.is_file():
        raise ConfigError(f"Configuration path is not a file: {target.name}")
    try:
        raw_bytes = target.read_bytes()
        parsed = tomllib.loads(raw_bytes.decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse configuration TOML: {type(exc).__name__}: {exc}") from exc

    try:
        return AppConfig.model_validate(parsed)
    except Exception as exc:
        raise ConfigError(f"Configuration validation failed: {exc}") from exc


def ensure_runtime_dirs(config: AppConfig, base_dir: Path | None = None) -> dict[str, Path]:
    dirs = config.resolved_storage_dirs(base_dir)
    for directory in dirs.values():
        directory.mkdir(parents=True, exist_ok=True)
    return dirs
