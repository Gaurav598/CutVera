"""SQLite WAL database layer with versioned migrations, integrity checks, and online backup."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from app.config import AppConfig

SCHEMA_VERSION = 14

_MIGRATION_V1 = """
CREATE TABLE IF NOT EXISTS media_assets (
    id TEXT PRIMARY KEY,
    original_filename TEXT NOT NULL,
    managed_rel_path TEXT NOT NULL UNIQUE,
    file_size_bytes INTEGER NOT NULL CHECK (file_size_bytes >= 0),
    sha256 TEXT NOT NULL UNIQUE CHECK (length(sha256) = 64),
    container_format TEXT NOT NULL DEFAULT '',
    duration_sec REAL CHECK (duration_sec IS NULL OR duration_sec >= 0.0),
    width INTEGER CHECK (width IS NULL OR width > 0),
    height INTEGER CHECK (height IS NULL OR height > 0),
    frame_rate_num INTEGER CHECK (frame_rate_num IS NULL OR frame_rate_num >= 0),
    frame_rate_den INTEGER CHECK (frame_rate_den IS NULL OR frame_rate_den > 0),
    frame_rate_raw TEXT NOT NULL DEFAULT '',
    avg_frame_rate_raw TEXT NOT NULL DEFAULT '',
    is_vfr_suspected INTEGER NOT NULL DEFAULT 0 CHECK (is_vfr_suspected IN (0, 1)),
    video_codec TEXT NOT NULL DEFAULT '',
    pixel_format TEXT NOT NULL DEFAULT '',
    video_stream_count INTEGER NOT NULL DEFAULT 0 CHECK (video_stream_count >= 0),
    audio_stream_count INTEGER NOT NULL DEFAULT 0 CHECK (audio_stream_count >= 0),
    audio_streams_json TEXT NOT NULL DEFAULT '[]',
    probe_status TEXT NOT NULL DEFAULT 'probed',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    media_asset_id TEXT REFERENCES media_assets(id) ON DELETE SET NULL,
    job_type TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN (
            'queued', 'validating', 'copying', 'probing', 'ready',
            'running', 'completed', 'failed', 'cancelled', 'interrupted'
        )
    ),
    progress REAL NOT NULL DEFAULT 0.0 CHECK (progress >= 0.0 AND progress <= 100.0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    max_retry_count INTEGER NOT NULL DEFAULT 2 CHECK (max_retry_count >= 0 AND retry_count <= max_retry_count),
    error_code TEXT,
    error_message TEXT,
    idempotency_key TEXT UNIQUE,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    timestamp TEXT NOT NULL,
    previous_state TEXT,
    next_state TEXT NOT NULL,
    event_type TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS analysis_cache_meta (
    cache_key TEXT PRIMARY KEY CHECK (length(cache_key) = 64),
    operation TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    params_fingerprint TEXT NOT NULL,
    pipeline_version TEXT NOT NULL,
    rel_path TEXT NOT NULL UNIQUE,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    created_at TEXT NOT NULL,
    last_accessed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_media_assets_created_at ON media_assets(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_media_asset_id ON jobs(media_asset_id);
CREATE INDEX IF NOT EXISTS idx_job_events_job_id_id ON job_events(job_id, id ASC);
CREATE INDEX IF NOT EXISTS idx_cache_lru ON analysis_cache_meta(last_accessed_at ASC);
CREATE INDEX IF NOT EXISTS idx_cache_file_op ON analysis_cache_meta(file_sha256, operation);
"""

_MIGRATION_V2 = """
CREATE TABLE IF NOT EXISTS transcriptions (
    id TEXT PRIMARY KEY,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
    job_id TEXT REFERENCES jobs(id) ON DELETE SET NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    status TEXT NOT NULL CHECK (
        status IN ('running', 'completed', 'review_required', 'failed', 'cancelled', 'interrupted', 'approved')
    ),
    approved INTEGER NOT NULL DEFAULT 0 CHECK (approved IN (0, 1)),
    audio_stream_index INTEGER NOT NULL CHECK (audio_stream_index >= 0),
    audio_start_time_sec REAL NOT NULL DEFAULT 0.0 CHECK (audio_start_time_sec >= 0.0),
    source_duration_sec REAL NOT NULL CHECK (source_duration_sec >= 0.0),
    detected_language TEXT NOT NULL DEFAULT '',
    language_probability REAL CHECK (language_probability IS NULL OR (language_probability >= 0.0 AND language_probability <= 1.0)),
    forced_language TEXT,
    required_output_script TEXT NOT NULL DEFAULT 'auto',
    script_flags_json TEXT NOT NULL DEFAULT '{}',
    validation_status TEXT NOT NULL DEFAULT 'ok' CHECK (validation_status IN ('ok', 'review_required')),
    validation_issues_json TEXT NOT NULL DEFAULT '[]',
    model_name TEXT NOT NULL,
    model_repo TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    compute_device TEXT NOT NULL,
    compute_type TEXT NOT NULL,
    settings_fingerprint TEXT NOT NULL,
    processing_duration_sec REAL NOT NULL DEFAULT 0.0 CHECK (processing_duration_sec >= 0.0),
    schema_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE(media_asset_id, audio_stream_index, version)
);

CREATE TABLE IF NOT EXISTS transcription_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transcription_id TEXT NOT NULL REFERENCES transcriptions(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL CHECK (chunk_index >= 0),
    start_sec REAL NOT NULL CHECK (start_sec >= 0.0),
    end_sec REAL NOT NULL CHECK (end_sec > start_sec),
    overlap_before_sec REAL NOT NULL DEFAULT 0.0 CHECK (overlap_before_sec >= 0.0),
    overlap_after_sec REAL NOT NULL DEFAULT 0.0 CHECK (overlap_after_sec >= 0.0),
    settings_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('completed', 'failed')),
    raw_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(transcription_id, chunk_index)
);

CREATE TABLE IF NOT EXISTS transcript_segments (
    id TEXT PRIMARY KEY,
    transcription_id TEXT NOT NULL REFERENCES transcriptions(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL CHECK (chunk_index >= 0),
    segment_index INTEGER NOT NULL CHECK (segment_index >= 0),
    start_sec REAL NOT NULL CHECK (start_sec >= 0.0),
    end_sec REAL NOT NULL CHECK (end_sec > start_sec),
    text TEXT NOT NULL,
    avg_logprob REAL,
    no_speech_prob REAL CHECK (no_speech_prob IS NULL OR (no_speech_prob >= 0.0 AND no_speech_prob <= 1.0)),
    script_flags_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(transcription_id, segment_index)
);

CREATE TABLE IF NOT EXISTS transcript_words (
    id TEXT PRIMARY KEY,
    transcription_id TEXT NOT NULL REFERENCES transcriptions(id) ON DELETE CASCADE,
    segment_id TEXT NOT NULL REFERENCES transcript_segments(id) ON DELETE CASCADE,
    word_index INTEGER NOT NULL CHECK (word_index >= 0),
    text TEXT NOT NULL,
    start_sec REAL,
    end_sec REAL,
    probability REAL CHECK (probability IS NULL OR (probability >= 0.0 AND probability <= 1.0)),
    timing_status TEXT NOT NULL DEFAULT 'valid' CHECK (timing_status IN ('valid', 'invalid', 'missing')),
    script_flags_json TEXT NOT NULL DEFAULT '{}',
    CHECK (
        timing_status != 'valid'
        OR (start_sec IS NOT NULL AND end_sec IS NOT NULL AND start_sec >= 0.0 AND end_sec > start_sec)
    ),
    UNIQUE(transcription_id, word_index)
);

CREATE TABLE IF NOT EXISTS vad_regions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
    audio_stream_index INTEGER NOT NULL CHECK (audio_stream_index >= 0),
    transcription_id TEXT REFERENCES transcriptions(id) ON DELETE SET NULL,
    start_sec REAL NOT NULL CHECK (start_sec >= 0.0),
    end_sec REAL NOT NULL CHECK (end_sec > start_sec),
    max_probability REAL CHECK (max_probability IS NULL OR (max_probability >= 0.0 AND max_probability <= 1.0)),
    vad_model TEXT NOT NULL,
    params_fingerprint TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transcription_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transcription_id TEXT NOT NULL REFERENCES transcriptions(id) ON DELETE CASCADE,
    job_id TEXT REFERENCES jobs(id) ON DELETE SET NULL,
    attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
    compute_device TEXT NOT NULL,
    compute_type TEXT NOT NULL,
    model_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('started', 'completed', 'failed', 'cancelled', 'interrupted')),
    error_code TEXT,
    error_message TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    processing_duration_sec REAL CHECK (processing_duration_sec IS NULL OR processing_duration_sec >= 0.0)
);

CREATE INDEX IF NOT EXISTS idx_transcriptions_media ON transcriptions(media_asset_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_transcriptions_status ON transcriptions(status);
CREATE INDEX IF NOT EXISTS idx_transcription_chunks_tx ON transcription_chunks(transcription_id, chunk_index ASC);
CREATE INDEX IF NOT EXISTS idx_transcript_segments_tx ON transcript_segments(transcription_id, segment_index ASC);
CREATE INDEX IF NOT EXISTS idx_transcript_words_tx ON transcript_words(transcription_id, word_index ASC);
CREATE INDEX IF NOT EXISTS idx_transcript_words_seg ON transcript_words(segment_id);
CREATE INDEX IF NOT EXISTS idx_vad_regions_media_stream ON vad_regions(media_asset_id, audio_stream_index, start_sec ASC);
CREATE INDEX IF NOT EXISTS idx_transcription_attempts_tx ON transcription_attempts(transcription_id, id ASC);
"""

_MIGRATION_V3 = """
CREATE TABLE IF NOT EXISTS event_rule_packs (
    id TEXT PRIMARY KEY,
    pack_id TEXT NOT NULL,
    version TEXT NOT NULL,
    content_type TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    definition_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(pack_id, version)
);

CREATE TABLE IF NOT EXISTS detection_runs (
    id TEXT PRIMARY KEY,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
    transcript_id TEXT NOT NULL REFERENCES transcriptions(id) ON DELETE CASCADE,
    job_id TEXT REFERENCES jobs(id) ON DELETE SET NULL,
    audio_stream_index INTEGER NOT NULL CHECK (audio_stream_index >= 0),
    rule_pack_id TEXT NOT NULL,
    rule_pack_version TEXT NOT NULL,
    scoring_version TEXT NOT NULL,
    evidence_schema_version INTEGER NOT NULL DEFAULT 1,
    config_fingerprint TEXT NOT NULL,
    transcript_fingerprint TEXT NOT NULL,
    media_sha256 TEXT NOT NULL CHECK (length(media_sha256) = 64),
    audio_track_kind TEXT NOT NULL CHECK (audio_track_kind IN ('mic_only', 'mixed', 'unknown')),
    ai_provider TEXT NOT NULL DEFAULT 'disabled',
    ai_model TEXT,
    ai_enabled INTEGER NOT NULL DEFAULT 0 CHECK (ai_enabled IN (0, 1)),
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed', 'cancelled', 'interrupted')),
    candidate_count INTEGER NOT NULL DEFAULT 0 CHECK (candidate_count >= 0),
    evidence_count INTEGER NOT NULL DEFAULT 0 CHECK (evidence_count >= 0),
    merged_count INTEGER NOT NULL DEFAULT 0 CHECK (merged_count >= 0),
    duration_sec REAL NOT NULL DEFAULT 0.0 CHECK (duration_sec >= 0.0),
    processing_duration_sec REAL NOT NULL DEFAULT 0.0 CHECK (processing_duration_sec >= 0.0),
    summary_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS candidate_evidence (
    id TEXT PRIMARY KEY,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
    detection_run_id TEXT NOT NULL REFERENCES detection_runs(id) ON DELETE CASCADE,
    evidence_type TEXT NOT NULL,
    source_modality TEXT NOT NULL,
    layer TEXT NOT NULL CHECK (layer IN ('raw_observation', 'derived_feature', 'ai_interpretation')),
    source_record_ids_json TEXT NOT NULL DEFAULT '[]',
    start_sec REAL NOT NULL CHECK (start_sec >= 0.0),
    end_sec REAL NOT NULL CHECK (end_sec >= start_sec),
    raw_measurement_json TEXT NOT NULL DEFAULT '{}',
    normalized_value REAL CHECK (normalized_value IS NULL OR (normalized_value >= 0.0 AND normalized_value <= 1.0)),
    detection_method TEXT NOT NULL,
    rule_id TEXT NOT NULL DEFAULT '',
    quality_state TEXT NOT NULL,
    score_contribution REAL CHECK (score_contribution IS NULL OR score_contribution >= 0.0),
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS candidate_moments (
    id TEXT PRIMARY KEY,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
    detection_run_id TEXT NOT NULL REFERENCES detection_runs(id) ON DELETE CASCADE,
    anchor_sec REAL NOT NULL CHECK (anchor_sec >= 0.0),
    requested_start_sec REAL NOT NULL CHECK (requested_start_sec >= 0.0),
    requested_end_sec REAL NOT NULL CHECK (requested_end_sec > requested_start_sec),
    start_sec REAL NOT NULL CHECK (start_sec >= 0.0),
    end_sec REAL NOT NULL CHECK (end_sec > start_sec),
    snap_start_review_required INTEGER NOT NULL DEFAULT 0 CHECK (snap_start_review_required IN (0, 1)),
    snap_end_review_required INTEGER NOT NULL DEFAULT 0 CHECK (snap_end_review_required IN (0, 1)),
    category TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    editorial_score REAL NOT NULL CHECK (editorial_score >= 0.0 AND editorial_score <= 100.0),
    score_tier TEXT NOT NULL CHECK (score_tier IN ('excellent', 'strong', 'moderate', 'weak', 'insufficient')),
    evidence_confidence REAL NOT NULL CHECK (evidence_confidence >= 0.0 AND evidence_confidence <= 1.0),
    evidence_coverage REAL NOT NULL CHECK (evidence_coverage >= 0.0 AND evidence_coverage <= 1.0),
    status TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed', 'review_required', 'approved', 'rejected', 'merged')),
    review_required INTEGER NOT NULL DEFAULT 0 CHECK (review_required IN (0, 1)),
    merge_info_json TEXT NOT NULL DEFAULT '{}',
    supporting_evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    ai_advisory_json TEXT NOT NULL DEFAULT '{}',
    rule_pack_version TEXT NOT NULL,
    pipeline_version TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS candidate_score_breakdowns (
    candidate_id TEXT PRIMARY KEY REFERENCES candidate_moments(id) ON DELETE CASCADE,
    scoring_version TEXT NOT NULL,
    total_score REAL NOT NULL CHECK (total_score >= 0.0 AND total_score <= 100.0),
    tier TEXT NOT NULL,
    confidence REAL NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
    coverage REAL NOT NULL CHECK (coverage >= 0.0 AND coverage <= 1.0),
    dimensions_json TEXT NOT NULL,
    penalties_json TEXT NOT NULL DEFAULT '[]',
    corroboration_groups_json TEXT NOT NULL DEFAULT '[]',
    explanation TEXT NOT NULL DEFAULT '',
    disclaimer TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS candidate_review_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id TEXT NOT NULL REFERENCES candidate_moments(id) ON DELETE CASCADE,
    timestamp TEXT NOT NULL,
    event_type TEXT NOT NULL,
    previous_status TEXT,
    next_status TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    notes TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS detection_evaluations (
    id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL,
    dataset_version INTEGER NOT NULL CHECK (dataset_version >= 1),
    detection_run_id TEXT REFERENCES detection_runs(id) ON DELETE SET NULL,
    fixture_provenance TEXT NOT NULL,
    is_synthetic INTEGER NOT NULL DEFAULT 1 CHECK (is_synthetic IN (0, 1)),
    metrics_json TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_detection_runs_media ON detection_runs(media_asset_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_detection_runs_tx ON detection_runs(transcript_id);
CREATE INDEX IF NOT EXISTS idx_candidate_evidence_run ON candidate_evidence(detection_run_id, start_sec ASC);
CREATE INDEX IF NOT EXISTS idx_candidate_moments_run ON candidate_moments(detection_run_id, editorial_score DESC);
CREATE INDEX IF NOT EXISTS idx_candidate_moments_media ON candidate_moments(media_asset_id, start_sec ASC);
CREATE INDEX IF NOT EXISTS idx_candidate_review_events_cand ON candidate_review_events(candidate_id, id ASC);
CREATE INDEX IF NOT EXISTS idx_detection_evals_dataset ON detection_evaluations(dataset_id, created_at DESC);
"""

_MIGRATION_V4 = """
CREATE TABLE IF NOT EXISTS brand_profiles (
    id TEXT PRIMARY KEY,
    brand_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    display_name TEXT NOT NULL,
    creator_handle TEXT NOT NULL DEFAULT '',
    is_example INTEGER NOT NULL DEFAULT 0 CHECK (is_example IN (0, 1)),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    profile_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(brand_id, version)
);

CREATE TABLE IF NOT EXISTS export_profiles (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    display_name TEXT NOT NULL,
    target_platform TEXT NOT NULL,
    width INTEGER NOT NULL CHECK (width > 0),
    height INTEGER NOT NULL CHECK (height > 0),
    fps INTEGER NOT NULL CHECK (fps IN (24, 25, 30, 50, 60)),
    profile_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(profile_id, version)
);

CREATE TABLE IF NOT EXISTS face_analysis_runs (
    id TEXT PRIMARY KEY,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
    start_sec REAL NOT NULL CHECK (start_sec >= 0.0),
    end_sec REAL NOT NULL CHECK (end_sec > start_sec),
    model_name TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    sample_fps REAL NOT NULL,
    sampled_frame_count INTEGER NOT NULL DEFAULT 0,
    scene_cuts_json TEXT NOT NULL DEFAULT '[]',
    processing_duration_sec REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS face_tracks (
    id TEXT PRIMARY KEY,
    face_analysis_run_id TEXT NOT NULL REFERENCES face_analysis_runs(id) ON DELETE CASCADE,
    track_index INTEGER NOT NULL CHECK (track_index >= 0),
    start_sec REAL NOT NULL CHECK (start_sec >= 0.0),
    end_sec REAL NOT NULL CHECK (end_sec >= start_sec),
    detection_count INTEGER NOT NULL DEFAULT 0,
    avg_confidence REAL NOT NULL CHECK (avg_confidence >= 0.0 AND avg_confidence <= 1.0),
    mean_area_norm REAL NOT NULL DEFAULT 0.0,
    center_distance_norm REAL NOT NULL DEFAULT 0.0,
    samples_json TEXT NOT NULL,
    UNIQUE(face_analysis_run_id, track_index)
);

CREATE TABLE IF NOT EXISTS render_specs (
    id TEXT PRIMARY KEY,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
    candidate_id TEXT REFERENCES candidate_moments(id) ON DELETE SET NULL,
    detection_run_id TEXT REFERENCES detection_runs(id) ON DELETE SET NULL,
    transcript_id TEXT REFERENCES transcriptions(id) ON DELETE SET NULL,
    brand_profile_id TEXT NOT NULL,
    brand_profile_version INTEGER NOT NULL,
    export_profile_id TEXT NOT NULL,
    export_profile_version INTEGER NOT NULL,
    layout_mode TEXT NOT NULL,
    start_sec REAL NOT NULL CHECK (start_sec >= 0.0),
    end_sec REAL NOT NULL CHECK (end_sec > start_sec),
    spec_json TEXT NOT NULL,
    spec_fingerprint TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS render_revisions (
    id TEXT PRIMARY KEY,
    render_spec_id TEXT NOT NULL REFERENCES render_specs(id) ON DELETE CASCADE,
    revision_number INTEGER NOT NULL CHECK (revision_number >= 1),
    job_id TEXT REFERENCES jobs(id) ON DELETE SET NULL,
    supersedes_revision_id TEXT REFERENCES render_revisions(id) ON DELETE SET NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'review_required', 'failed', 'cancelled', 'approved')),
    approved INTEGER NOT NULL DEFAULT 0 CHECK (approved IN (0, 1)),
    is_preview INTEGER NOT NULL DEFAULT 0 CHECK (is_preview IN (0, 1)),
    output_rel_path TEXT,
    contact_sheet_rel_path TEXT,
    output_size_bytes INTEGER NOT NULL DEFAULT 0 CHECK (output_size_bytes >= 0),
    encoder_used TEXT NOT NULL DEFAULT '',
    fallback_used INTEGER NOT NULL DEFAULT 0 CHECK (fallback_used IN (0, 1)),
    measured_lufs REAL,
    measured_true_peak REAL,
    loudness_action TEXT NOT NULL DEFAULT '',
    processing_duration_sec REAL NOT NULL DEFAULT 0.0,
    manifest_json TEXT NOT NULL DEFAULT '{}',
    error_code TEXT,
    error_message TEXT,
    render_engine_version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE(render_spec_id, revision_number)
);

CREATE TABLE IF NOT EXISTS render_qa_reports (
    id TEXT PRIMARY KEY,
    render_revision_id TEXT NOT NULL UNIQUE REFERENCES render_revisions(id) ON DELETE CASCADE,
    overall_status TEXT NOT NULL CHECK (overall_status IN ('PASS', 'WARNING', 'REVIEW_REQUIRED', 'FAILED')),
    technical_checks_json TEXT NOT NULL,
    visual_checks_json TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_brand_profiles_bid ON brand_profiles(brand_id, version DESC);
CREATE INDEX IF NOT EXISTS idx_export_profiles_pid ON export_profiles(profile_id, version DESC);
CREATE INDEX IF NOT EXISTS idx_face_runs_media ON face_analysis_runs(media_asset_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_render_specs_media ON render_specs(media_asset_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_render_specs_cand ON render_specs(candidate_id);
CREATE INDEX IF NOT EXISTS idx_render_revisions_spec ON render_revisions(render_spec_id, revision_number DESC);
CREATE INDEX IF NOT EXISTS idx_render_revisions_status ON render_revisions(status);
"""

_MIGRATION_V5 = """
CREATE TABLE IF NOT EXISTS clients (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    contact_person TEXT NOT NULL DEFAULT '',
    business_email TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    content_niche TEXT NOT NULL DEFAULT '',
    preferred_language TEXT NOT NULL DEFAULT 'auto',
    description TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    default_brand_id TEXT,
    default_brand_version INTEGER,
    default_export_profile_id TEXT,
    preferred_captions_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS client_notes (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    note_type TEXT NOT NULL DEFAULT 'general' CHECK (note_type IN ('general', 'feedback', 'brand', 'delivery')),
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS client_brand_assignments (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    brand_id TEXT NOT NULL,
    brand_version INTEGER NOT NULL CHECK (brand_version >= 1),
    is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE RESTRICT,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    content_type TEXT NOT NULL DEFAULT 'general',
    preferred_language TEXT NOT NULL DEFAULT 'auto',
    target_platforms_json TEXT NOT NULL DEFAULT '[]',
    requested_clip_count INTEGER NOT NULL DEFAULT 0 CHECK (requested_clip_count >= 0),
    target_min_duration_sec REAL NOT NULL DEFAULT 15.0 CHECK (target_min_duration_sec >= 1.0),
    target_max_duration_sec REAL NOT NULL DEFAULT 60.0 CHECK (target_max_duration_sec >= target_min_duration_sec),
    required_aspect_ratio TEXT NOT NULL DEFAULT '9:16',
    brand_profile_id TEXT,
    brand_profile_version INTEGER,
    export_profile_id TEXT,
    caption_prefs_json TEXT NOT NULL DEFAULT '{}',
    content_brief TEXT NOT NULL DEFAULT '',
    style_notes TEXT NOT NULL DEFAULT '',
    deadline_at TEXT,
    status TEXT NOT NULL DEFAULT 'planning' CHECK (
        status IN (
            'planning', 'awaiting_media', 'media_ready', 'processing', 'editing',
            'internal_review', 'client_review', 'revision_requested',
            'approved', 'delivery_ready', 'delivered', 'archived'
        )
    ),
    quoted_fee REAL CHECK (quoted_fee IS NULL OR quoted_fee >= 0.0),
    agreed_fee REAL CHECK (agreed_fee IS NULL OR agreed_fee >= 0.0),
    currency TEXT NOT NULL DEFAULT 'INR',
    payment_status TEXT NOT NULL DEFAULT 'unquoted' CHECK (
        payment_status IN ('unquoted', 'quoted', 'pending', 'partial', 'paid', 'waived')
    ),
    delivery_notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS project_media (
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE RESTRICT,
    role TEXT NOT NULL DEFAULT 'source' CHECK (role IN ('source', 'reference')),
    attached_at TEXT NOT NULL,
    PRIMARY KEY (project_id, media_asset_id)
);

CREATE TABLE IF NOT EXISTS clip_work_items (
    id TEXT PRIMARY KEY,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE RESTRICT,
    candidate_id TEXT REFERENCES candidate_moments(id) ON DELETE SET NULL,
    detection_run_id TEXT REFERENCES detection_runs(id) ON DELETE SET NULL,
    transcript_id TEXT REFERENCES transcriptions(id) ON DELETE SET NULL,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'candidate' CHECK (
        status IN (
            'candidate', 'shortlisted', 'editing', 'rendering', 'internal_review',
            'revision_requested', 'approved', 'delivery_ready', 'delivered', 'rejected'
        )
    ),
    rejection_reason TEXT NOT NULL DEFAULT '',
    requested_start_sec REAL NOT NULL CHECK (requested_start_sec >= 0.0),
    requested_end_sec REAL NOT NULL CHECK (requested_end_sec > requested_start_sec),
    resolved_start_sec REAL NOT NULL CHECK (resolved_start_sec >= 0.0),
    resolved_end_sec REAL NOT NULL CHECK (resolved_end_sec > resolved_start_sec),
    snap_review_required INTEGER NOT NULL DEFAULT 0 CHECK (snap_review_required IN (0, 1)),
    active_render_spec_id TEXT REFERENCES render_specs(id) ON DELETE SET NULL,
    active_revision_id TEXT REFERENCES render_revisions(id) ON DELETE SET NULL,
    editorial_notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS clip_edit_drafts (
    id TEXT PRIMARY KEY,
    work_item_id TEXT NOT NULL UNIQUE REFERENCES clip_work_items(id) ON DELETE CASCADE,
    start_sec REAL NOT NULL CHECK (start_sec >= 0.0),
    end_sec REAL NOT NULL CHECK (end_sec > start_sec),
    requested_start_sec REAL NOT NULL CHECK (requested_start_sec >= 0.0),
    requested_end_sec REAL NOT NULL CHECK (requested_end_sec > requested_start_sec),
    snap_review_required INTEGER NOT NULL DEFAULT 0 CHECK (snap_review_required IN (0, 1)),
    layout_mode TEXT NOT NULL DEFAULT 'portrait_fit',
    manual_crop_json TEXT,
    facecam_roi_json TEXT,
    gameplay_roi_json TEXT,
    split_ratio REAL NOT NULL DEFAULT 0.62,
    brand_id TEXT,
    brand_version INTEGER,
    export_profile_id TEXT,
    words_per_group INTEGER NOT NULL DEFAULT 3 CHECK (words_per_group BETWEEN 1 AND 8),
    profanity_masking INTEGER NOT NULL DEFAULT 0 CHECK (profanity_masking IN (0, 1)),
    caption_font_size INTEGER CHECK (caption_font_size IS NULL OR caption_font_size BETWEEN 28 AND 120),
    caption_highlight_color TEXT,
    caption_primary_color TEXT,
    fade_in_sec REAL NOT NULL DEFAULT 0.0 CHECK (fade_in_sec >= 0.0 AND fade_in_sec <= 5.0),
    fade_out_sec REAL NOT NULL DEFAULT 0.0 CHECK (fade_out_sec >= 0.0 AND fade_out_sec <= 5.0),
    enable_captions INTEGER NOT NULL DEFAULT 1 CHECK (enable_captions IN (0, 1)),
    enable_face_tracking INTEGER NOT NULL DEFAULT 1 CHECK (enable_face_tracking IN (0, 1)),
    draft_version INTEGER NOT NULL DEFAULT 1 CHECK (draft_version >= 1),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS caption_overrides (
    id TEXT PRIMARY KEY,
    work_item_id TEXT NOT NULL REFERENCES clip_work_items(id) ON DELETE CASCADE,
    transcript_word_id TEXT NOT NULL REFERENCES transcript_words(id) ON DELETE CASCADE,
    original_text TEXT NOT NULL,
    override_text TEXT NOT NULL,
    hidden INTEGER NOT NULL DEFAULT 0 CHECK (hidden IN (0, 1)),
    updated_at TEXT NOT NULL,
    UNIQUE(work_item_id, transcript_word_id)
);

CREATE TABLE IF NOT EXISTS crop_keyframes (
    id TEXT PRIMARY KEY,
    work_item_id TEXT NOT NULL REFERENCES clip_work_items(id) ON DELETE CASCADE,
    timestamp_sec REAL NOT NULL CHECK (timestamp_sec >= 0.0),
    x REAL NOT NULL CHECK (x >= 0.0 AND x < 1.0),
    y REAL NOT NULL CHECK (y >= 0.0 AND y < 1.0),
    w REAL NOT NULL CHECK (w > 0.0 AND w <= 1.0),
    h REAL NOT NULL CHECK (h > 0.0 AND h <= 1.0),
    created_at TEXT NOT NULL,
    UNIQUE(work_item_id, timestamp_sec)
);

CREATE TABLE IF NOT EXISTS review_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL CHECK (entity_type IN ('project', 'clip_work_item', 'render_revision', 'delivery')),
    entity_id TEXT NOT NULL,
    previous_status TEXT,
    next_status TEXT NOT NULL,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'user',
    revision_id TEXT,
    notes TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_packages (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE RESTRICT,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
    package_number INTEGER NOT NULL CHECK (package_number >= 1),
    label TEXT NOT NULL DEFAULT '',
    rel_dir TEXT NOT NULL UNIQUE,
    zip_rel_path TEXT,
    manifest_sha256 TEXT NOT NULL CHECK (length(manifest_sha256) = 64),
    item_count INTEGER NOT NULL CHECK (item_count >= 1),
    status TEXT NOT NULL DEFAULT 'created' CHECK (status IN ('created', 'verified', 'delivered')),
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    UNIQUE(project_id, package_number)
);

CREATE TABLE IF NOT EXISTS delivery_items (
    id TEXT PRIMARY KEY,
    package_id TEXT NOT NULL REFERENCES delivery_packages(id) ON DELETE CASCADE,
    work_item_id TEXT NOT NULL REFERENCES clip_work_items(id) ON DELETE RESTRICT,
    render_revision_id TEXT NOT NULL REFERENCES render_revisions(id) ON DELETE RESTRICT,
    clip_filename TEXT NOT NULL,
    output_sha256 TEXT NOT NULL CHECK (length(output_sha256) = 64),
    file_size_bytes INTEGER NOT NULL CHECK (file_size_bytes >= 0),
    brand_id TEXT NOT NULL,
    brand_version INTEGER NOT NULL,
    export_profile_id TEXT NOT NULL,
    export_profile_version INTEGER NOT NULL,
    qa_status TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS upload_sessions (
    id TEXT PRIMARY KEY,
    original_filename TEXT NOT NULL,
    extension TEXT NOT NULL,
    total_size_bytes INTEGER NOT NULL CHECK (total_size_bytes > 0),
    chunk_size_bytes INTEGER NOT NULL CHECK (chunk_size_bytes > 0),
    total_chunks INTEGER NOT NULL CHECK (total_chunks >= 1),
    received_chunks_json TEXT NOT NULL DEFAULT '[]',
    chunk_hashes_json TEXT NOT NULL DEFAULT '{}',
    expected_sha256 TEXT,
    staging_rel_path TEXT NOT NULL UNIQUE,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (
        status IN ('active', 'completing', 'completed', 'aborted', 'expired', 'failed')
    ),
    media_asset_id TEXT REFERENCES media_assets(id) ON DELETE SET NULL,
    error_code TEXT,
    error_message TEXT,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_clients_status ON clients(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_client_notes_client ON client_notes(client_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_projects_client ON projects(client_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_projects_status_deadline ON projects(status, deadline_at ASC);
CREATE INDEX IF NOT EXISTS idx_project_media_asset ON project_media(media_asset_id);
CREATE INDEX IF NOT EXISTS idx_work_items_project ON clip_work_items(project_id, status);
CREATE INDEX IF NOT EXISTS idx_work_items_candidate ON clip_work_items(candidate_id);
CREATE INDEX IF NOT EXISTS idx_work_items_status ON clip_work_items(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_caption_overrides_item ON caption_overrides(work_item_id);
CREATE INDEX IF NOT EXISTS idx_crop_keyframes_item ON crop_keyframes(work_item_id, timestamp_sec ASC);
CREATE INDEX IF NOT EXISTS idx_review_events_entity ON review_events(entity_type, entity_id, id ASC);
CREATE INDEX IF NOT EXISTS idx_delivery_packages_project ON delivery_packages(project_id, package_number DESC);
CREATE INDEX IF NOT EXISTS idx_delivery_items_pkg ON delivery_items(package_id);
CREATE INDEX IF NOT EXISTS idx_upload_sessions_status ON upload_sessions(status, expires_at ASC);
"""

_MIGRATION_V6 = """
CREATE TABLE IF NOT EXISTS processing_policies (
    id TEXT PRIMARY KEY,
    policy_key TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    content_type TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    policy_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(policy_key, version)
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id TEXT PRIMARY KEY,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    media_asset_id TEXT REFERENCES media_assets(id) ON DELETE SET NULL,
    media_sha256 TEXT,
    pipeline_version TEXT NOT NULL,
    policy_id TEXT REFERENCES processing_policies(id) ON DELETE SET NULL,
    config_fingerprint TEXT NOT NULL,
    stage_fingerprints_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL CHECK (
        status IN ('queued', 'running', 'waiting_for_input', 'paused', 'completed', 'failed', 'cancelled', 'interrupted')
    ),
    current_stage TEXT,
    waiting_reason TEXT,
    waiting_payload_json TEXT NOT NULL DEFAULT '{}',
    progress REAL NOT NULL DEFAULT 0.0 CHECK (progress >= 0.0 AND progress <= 100.0),
    selected_audio_stream_index INTEGER,
    audio_selection_reason TEXT,
    transcription_id TEXT REFERENCES transcriptions(id) ON DELETE SET NULL,
    detection_run_id TEXT REFERENCES detection_runs(id) ON DELETE SET NULL,
    candidate_ids_json TEXT NOT NULL DEFAULT '[]',
    work_item_ids_json TEXT NOT NULL DEFAULT '[]',
    render_revision_ids_json TEXT NOT NULL DEFAULT '[]',
    qa_report_ids_json TEXT NOT NULL DEFAULT '[]',
    delivery_package_id TEXT REFERENCES delivery_packages(id) ON DELETE SET NULL,
    error_code TEXT,
    error_message TEXT,
    recovery_meta_json TEXT NOT NULL DEFAULT '{}',
    is_batch INTEGER NOT NULL DEFAULT 0 CHECK (is_batch IN (0, 1)),
    started_at TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pipeline_stage_runs (
    id TEXT PRIMARY KEY,
    pipeline_run_id TEXT NOT NULL REFERENCES pipeline_runs(id) ON DELETE CASCADE,
    media_asset_id TEXT REFERENCES media_assets(id) ON DELETE SET NULL,
    stage_name TEXT NOT NULL,
    attempt_number INTEGER NOT NULL DEFAULT 1 CHECK (attempt_number >= 1),
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'running', 'waiting_for_input', 'completed', 'skipped', 'failed', 'cancelled', 'invalidated')
    ),
    fingerprint TEXT NOT NULL DEFAULT '',
    artifact_refs_json TEXT NOT NULL DEFAULT '{}',
    progress REAL NOT NULL DEFAULT 0.0 CHECK (progress >= 0.0 AND progress <= 100.0),
    duration_sec REAL NOT NULL DEFAULT 0.0 CHECK (duration_sec >= 0.0),
    error_code TEXT,
    error_message TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS pipeline_checkpoints (
    id TEXT PRIMARY KEY,
    pipeline_run_id TEXT NOT NULL REFERENCES pipeline_runs(id) ON DELETE CASCADE,
    media_asset_id TEXT REFERENCES media_assets(id) ON DELETE SET NULL,
    stage_name TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    source_media_sha256 TEXT,
    artifact_refs_json TEXT NOT NULL DEFAULT '{}',
    verified INTEGER NOT NULL DEFAULT 1 CHECK (verified IN (0, 1)),
    created_at TEXT NOT NULL,
    UNIQUE(pipeline_run_id, media_asset_id, stage_name)
);

CREATE TABLE IF NOT EXISTS pipeline_run_media (
    id TEXT PRIMARY KEY,
    pipeline_run_id TEXT NOT NULL REFERENCES pipeline_runs(id) ON DELETE CASCADE,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE RESTRICT,
    position INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (
        status IN ('queued', 'running', 'waiting_for_input', 'completed', 'failed', 'cancelled', 'interrupted')
    ),
    current_stage TEXT,
    selected_audio_stream_index INTEGER,
    transcription_id TEXT REFERENCES transcriptions(id) ON DELETE SET NULL,
    detection_run_id TEXT REFERENCES detection_runs(id) ON DELETE SET NULL,
    candidate_count INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    started_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(pipeline_run_id, media_asset_id)
);

CREATE TABLE IF NOT EXISTS pipeline_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pipeline_run_id TEXT NOT NULL REFERENCES pipeline_runs(id) ON DELETE CASCADE,
    media_asset_id TEXT REFERENCES media_assets(id) ON DELETE SET NULL,
    stage_name TEXT NOT NULL,
    error_code TEXT NOT NULL,
    error_message TEXT NOT NULL,
    recoverable INTEGER NOT NULL DEFAULT 1 CHECK (recoverable IN (0, 1)),
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS project_processing_summaries (
    project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    source_duration_sec REAL NOT NULL DEFAULT 0.0,
    candidates_detected INTEGER NOT NULL DEFAULT 0,
    candidates_shortlisted INTEGER NOT NULL DEFAULT 0,
    candidates_rendered INTEGER NOT NULL DEFAULT 0,
    candidates_approved INTEGER NOT NULL DEFAULT 0,
    candidates_rejected INTEGER NOT NULL DEFAULT 0,
    qa_warnings INTEGER NOT NULL DEFAULT 0,
    total_processing_sec REAL NOT NULL DEFAULT 0.0,
    total_render_sec REAL NOT NULL DEFAULT 0.0,
    delivered_clip_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pipeline_runs_project ON pipeline_runs(project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_media ON pipeline_runs(media_asset_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_status ON pipeline_runs(status);
CREATE INDEX IF NOT EXISTS idx_pipeline_stage_runs_run ON pipeline_stage_runs(pipeline_run_id, started_at ASC);
CREATE INDEX IF NOT EXISTS idx_pipeline_checkpoints_run ON pipeline_checkpoints(pipeline_run_id, stage_name);
CREATE INDEX IF NOT EXISTS idx_pipeline_run_media_run ON pipeline_run_media(pipeline_run_id, position ASC);
CREATE INDEX IF NOT EXISTS idx_pipeline_errors_run ON pipeline_errors(pipeline_run_id, id DESC);
"""

_MIGRATION_V7 = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    source_type TEXT NOT NULL CHECK (
        source_type IN ('local_file', 'youtube_ref', 'direct_http', 'hls', 'dash', 'obs_capture', 'lan_srt')
    ),
    source_identifier TEXT NOT NULL,
    original_ref_redacted TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    authorization_basis TEXT NOT NULL DEFAULT 'unspecified' CHECK (
        authorization_basis IN (
            'unspecified',
            'client_provided_permission',
            'creator_owned_recording',
            'licensed_media',
            'original_local_recording',
            'other_authorized_access'
        )
    ),
    authorization_declared_at TEXT,
    authorization_note TEXT NOT NULL DEFAULT '',
    availability_state TEXT NOT NULL DEFAULT 'METADATA_UNAVAILABLE',
    expected_format TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    last_checked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS acquisition_sessions (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE RESTRICT,
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    job_id TEXT REFERENCES jobs(id) ON DELETE SET NULL,
    source_type TEXT NOT NULL CHECK (
        source_type IN ('local_file', 'youtube_ref', 'direct_http', 'hls', 'dash', 'obs_capture', 'lan_srt')
    ),
    source_ref_redacted TEXT NOT NULL,
    capture_topology TEXT NOT NULL CHECK (
        capture_topology IN ('local_file', 'direct_url', 'same_pc_obs', 'two_pc_lan_folder', 'two_pc_lan_srt')
    ),
    status TEXT NOT NULL CHECK (
        status IN (
            'VALIDATING', 'READY', 'WAITING_FOR_SOURCE', 'CAPTURING', 'RECONNECTING',
            'INTERRUPTED', 'FINALIZING', 'COMPLETED', 'PARTIAL', 'RECOVERY_REQUIRED',
            'FAILED', 'UNSUPPORTED'
        )
    ),
    segment_duration_sec INTEGER NOT NULL DEFAULT 300 CHECK (segment_duration_sec >= 1),
    container_format TEXT NOT NULL DEFAULT 'mkv',
    total_segments INTEGER NOT NULL DEFAULT 0 CHECK (total_segments >= 0),
    total_bytes INTEGER NOT NULL DEFAULT 0 CHECK (total_bytes >= 0),
    total_duration_sec REAL NOT NULL DEFAULT 0.0 CHECK (total_duration_sec >= 0.0),
    reconnect_count INTEGER NOT NULL DEFAULT 0 CHECK (reconnect_count >= 0),
    interruption_count INTEGER NOT NULL DEFAULT 0 CHECK (interruption_count >= 0),
    timeline_gap_count INTEGER NOT NULL DEFAULT 0 CHECK (timeline_gap_count >= 0),
    overlap_count INTEGER NOT NULL DEFAULT 0 CHECK (overlap_count >= 0),
    session_rel_dir TEXT NOT NULL UNIQUE,
    media_asset_id TEXT REFERENCES media_assets(id) ON DELETE SET NULL,
    manifest_version INTEGER NOT NULL DEFAULT 1 CHECK (manifest_version >= 1),
    error_code TEXT,
    error_message TEXT,
    recovery_json TEXT NOT NULL DEFAULT '{}',
    source_timestamps_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT,
    ended_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS acquisition_segments (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES acquisition_sessions(id) ON DELETE CASCADE,
    sequence_number INTEGER NOT NULL CHECK (sequence_number >= 1),
    filename TEXT NOT NULL,
    rel_path TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (
        status IN ('writing', 'partial', 'finalized', 'corrupt', 'missing', 'recovered')
    ),
    media_pts_start REAL,
    media_pts_end REAL,
    time_base TEXT NOT NULL DEFAULT '',
    capture_utc_start TEXT,
    capture_utc_end TEXT,
    monotonic_start_sec REAL,
    monotonic_end_sec REAL,
    duration_sec REAL NOT NULL DEFAULT 0.0 CHECK (duration_sec >= 0.0),
    size_bytes INTEGER NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
    sha256 TEXT CHECK (sha256 IS NULL OR length(sha256) = 64),
    probe_status TEXT NOT NULL DEFAULT 'pending',
    probe_json TEXT NOT NULL DEFAULT '{}',
    video_codec TEXT NOT NULL DEFAULT '',
    audio_codec TEXT NOT NULL DEFAULT '',
    audio_stream_count INTEGER NOT NULL DEFAULT 0 CHECK (audio_stream_count >= 0),
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    gap_before_sec REAL NOT NULL DEFAULT 0.0 CHECK (gap_before_sec >= 0.0),
    overlap_before_sec REAL NOT NULL DEFAULT 0.0 CHECK (overlap_before_sec >= 0.0),
    discontinuity INTEGER NOT NULL DEFAULT 0 CHECK (discontinuity IN (0, 1)),
    warning_message TEXT NOT NULL DEFAULT '',
    finalized_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(session_id, sequence_number)
);

CREATE TABLE IF NOT EXISTS acquisition_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES acquisition_sessions(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    previous_state TEXT,
    next_state TEXT,
    message TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS obs_profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    host TEXT NOT NULL DEFAULT '127.0.0.1',
    port INTEGER NOT NULL DEFAULT 4455 CHECK (port BETWEEN 1024 AND 65535),
    topology TEXT NOT NULL DEFAULT 'same_pc' CHECK (topology IN ('same_pc', 'two_pc_lan')),
    allow_remote_lan INTEGER NOT NULL DEFAULT 0 CHECK (allow_remote_lan IN (0, 1)),
    control_enabled INTEGER NOT NULL DEFAULT 0 CHECK (control_enabled IN (0, 1)),
    recording_dir TEXT NOT NULL DEFAULT '',
    auto_split_hint_sec INTEGER NOT NULL DEFAULT 300 CHECK (auto_split_hint_sec >= 5),
    srt_enabled INTEGER NOT NULL DEFAULT 0 CHECK (srt_enabled IN (0, 1)),
    srt_listen_host TEXT NOT NULL DEFAULT '',
    srt_port INTEGER NOT NULL DEFAULT 9000 CHECK (srt_port BETWEEN 1024 AND 65535),
    last_version TEXT NOT NULL DEFAULT '',
    last_rpc_version INTEGER,
    capabilities_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_authorization_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    session_id TEXT REFERENCES acquisition_sessions(id) ON DELETE SET NULL,
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    authorization_basis TEXT NOT NULL,
    declaration_text TEXT NOT NULL,
    operator_note TEXT NOT NULL DEFAULT '',
    declared_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sources_project ON sources(project_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sources_type ON sources(source_type, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_acq_sessions_status ON acquisition_sessions(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_acq_sessions_project ON acquisition_sessions(project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_acq_segments_session ON acquisition_segments(session_id, sequence_number ASC);
CREATE INDEX IF NOT EXISTS idx_acq_events_session ON acquisition_events(session_id, id ASC);
CREATE INDEX IF NOT EXISTS idx_source_auth_source ON source_authorization_audit(source_id, id DESC);
"""

_MIGRATION_V8 = """
CREATE TABLE IF NOT EXISTS eval_datasets (
    id TEXT PRIMARY KEY,
    dataset_key TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    content_type TEXT NOT NULL DEFAULT 'general',
    niche TEXT NOT NULL DEFAULT '',
    primary_language TEXT NOT NULL DEFAULT 'en',
    script_profile TEXT NOT NULL DEFAULT 'latin' CHECK (
        script_profile IN ('latin', 'latin_hinglish', 'devanagari', 'mixed', 'other')
    ),
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'DRAFT' CHECK (
        status IN ('DRAFT', 'ANNOTATING', 'READY_FOR_EVALUATION', 'EVALUATING', 'EVALUATED', 'ARCHIVED')
    ),
    is_synthetic INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1)),
    reviewer_name TEXT NOT NULL DEFAULT 'local_operator',
    frozen_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(dataset_key, version)
);

CREATE TABLE IF NOT EXISTS eval_dataset_media (
    dataset_id TEXT NOT NULL REFERENCES eval_datasets(id) ON DELETE CASCADE,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE RESTRICT,
    source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
    authorization_basis TEXT NOT NULL DEFAULT 'original_local_recording',
    notes TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL,
    PRIMARY KEY(dataset_id, media_asset_id)
);

CREATE TABLE IF NOT EXISTS eval_gold_annotations (
    id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL REFERENCES eval_datasets(id) ON DELETE CASCADE,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE RESTRICT,
    annotation_version INTEGER NOT NULL DEFAULT 1 CHECK (annotation_version >= 1),
    supersedes_id TEXT REFERENCES eval_gold_annotations(id) ON DELETE SET NULL,
    start_sec REAL NOT NULL CHECK (start_sec >= 0.0),
    end_sec REAL NOT NULL CHECK (end_sec > start_sec),
    event_category TEXT NOT NULL,
    event_description TEXT NOT NULL DEFAULT '',
    context_before TEXT NOT NULL DEFAULT '',
    context_after TEXT NOT NULL DEFAULT '',
    value_reason TEXT NOT NULL DEFAULT '',
    opening_hook TEXT NOT NULL DEFAULT '',
    reaction_required INTEGER NOT NULL DEFAULT 0 CHECK (reaction_required IN (0, 1)),
    expected_clip_start_sec REAL CHECK (expected_clip_start_sec IS NULL OR expected_clip_start_sec >= 0.0),
    expected_clip_end_sec REAL CHECK (expected_clip_end_sec IS NULL OR expected_clip_end_sec > 0.0),
    content_type TEXT NOT NULL DEFAULT 'general',
    importance_label TEXT NOT NULL CHECK (
        importance_label IN ('excellent_moment', 'good_moment', 'potential_moment', 'context_only', 'not_worth_clipping')
    ),
    reviewer_name TEXT NOT NULL DEFAULT 'local_operator',
    reviewer_confidence REAL CHECK (reviewer_confidence IS NULL OR (reviewer_confidence >= 0.0 AND reviewer_confidence <= 1.0)),
    notes TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_annotation_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    annotation_id TEXT NOT NULL REFERENCES eval_gold_annotations(id) ON DELETE CASCADE,
    action TEXT NOT NULL CHECK (action IN ('created', 'updated', 'superseded', 'deactivated')),
    previous_json TEXT NOT NULL DEFAULT '{}',
    new_json TEXT NOT NULL DEFAULT '{}',
    actor TEXT NOT NULL DEFAULT 'local_operator',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_candidate_reviews (
    id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL REFERENCES eval_datasets(id) ON DELETE CASCADE,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE RESTRICT,
    candidate_id TEXT NOT NULL REFERENCES candidate_moments(id) ON DELETE RESTRICT,
    detection_run_id TEXT NOT NULL REFERENCES detection_runs(id) ON DELETE RESTRICT,
    transcript_id TEXT REFERENCES transcriptions(id) ON DELETE SET NULL,
    snapshot_json TEXT NOT NULL DEFAULT '{}',
    blind_mode INTEGER NOT NULL DEFAULT 0 CHECK (blind_mode IN (0, 1)),
    initial_human_decision TEXT CHECK (
        initial_human_decision IS NULL OR initial_human_decision IN ('ACCEPT', 'ACCEPT_WITH_EDIT', 'NEEDS_REVIEW', 'REJECT')
    ),
    decision TEXT NOT NULL CHECK (decision IN ('ACCEPT', 'ACCEPT_WITH_EDIT', 'NEEDS_REVIEW', 'REJECT')),
    rejection_reason TEXT NOT NULL DEFAULT '',
    rejection_note TEXT NOT NULL DEFAULT '',
    review_duration_sec REAL CHECK (review_duration_sec IS NULL OR review_duration_sec >= 0.0),
    reviewer_name TEXT NOT NULL DEFAULT 'local_operator',
    revealed_score_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(dataset_id, candidate_id, reviewer_name)
);

CREATE TABLE IF NOT EXISTS eval_rubric_ratings (
    id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL REFERENCES eval_datasets(id) ON DELETE CASCADE,
    candidate_review_id TEXT NOT NULL REFERENCES eval_candidate_reviews(id) ON DELETE CASCADE,
    render_revision_id TEXT REFERENCES render_revisions(id) ON DELETE SET NULL,
    dimension_group TEXT NOT NULL,
    dimension_key TEXT NOT NULL,
    rating INTEGER CHECK (rating IS NULL OR (rating >= 1 AND rating <= 5)),
    notes TEXT NOT NULL DEFAULT '',
    reviewer_name TEXT NOT NULL DEFAULT 'local_operator',
    created_at TEXT NOT NULL,
    UNIQUE(candidate_review_id, dimension_group, dimension_key)
);

CREATE TABLE IF NOT EXISTS eval_transcript_corrections (
    id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL REFERENCES eval_datasets(id) ON DELETE CASCADE,
    transcription_id TEXT NOT NULL REFERENCES transcriptions(id) ON DELETE RESTRICT,
    transcript_word_id TEXT REFERENCES transcript_words(id) ON DELETE SET NULL,
    original_text TEXT NOT NULL,
    corrected_text TEXT NOT NULL,
    original_start_sec REAL,
    original_end_sec REAL,
    corrected_start_sec REAL,
    corrected_end_sec REAL,
    original_script TEXT NOT NULL DEFAULT '',
    corrected_script TEXT NOT NULL DEFAULT '',
    reviewer_name TEXT NOT NULL DEFAULT 'local_operator',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_benchmark_runs (
    id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL REFERENCES eval_datasets(id) ON DELETE RESTRICT,
    dataset_version INTEGER NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'general',
    detection_run_id TEXT REFERENCES detection_runs(id) ON DELETE SET NULL,
    app_version TEXT NOT NULL,
    ruleset_version TEXT NOT NULL DEFAULT '',
    scoring_version TEXT NOT NULL DEFAULT '',
    transcription_model_revision TEXT NOT NULL DEFAULT '',
    ai_advisory_json TEXT NOT NULL DEFAULT '{}',
    config_snapshot_json TEXT NOT NULL DEFAULT '{}',
    hardware_json TEXT NOT NULL DEFAULT '{}',
    eval_params_json TEXT NOT NULL DEFAULT '{}',
    source_hashes_json TEXT NOT NULL DEFAULT '{}',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    is_synthetic INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1)),
    execution_sec REAL NOT NULL DEFAULT 0.0 CHECK (execution_sec >= 0.0),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_profiles (
    id TEXT PRIMARY KEY,
    content_type TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    criteria_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_registry_audit (
    id TEXT PRIMARY KEY,
    model_name TEXT NOT NULL UNIQUE,
    local_digest TEXT NOT NULL DEFAULT '',
    family TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL DEFAULT '',
    quantization TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
    installed_locally INTEGER NOT NULL DEFAULT 0 CHECK (installed_locally IN (0, 1)),
    repo_url TEXT NOT NULL DEFAULT '',
    license_spdx TEXT NOT NULL DEFAULT 'NEEDS_REVIEW',
    license_source_url TEXT NOT NULL DEFAULT '',
    commercial_use_status TEXT NOT NULL CHECK (
        commercial_use_status IN ('PERMISSIVE', 'PERMISSIVE_WITH_NOTICE', 'RESTRICTED', 'NEEDS_REVIEW')
    ),
    redistribution_status TEXT NOT NULL CHECK (
        redistribution_status IN ('ALLOWED_WITH_NOTICE', 'REVIEW_QUANT_WRAPPER', 'RESTRICTED', 'NEEDS_REVIEW')
    ),
    verification_status TEXT NOT NULL CHECK (
        verification_status IN ('VERIFIED_UPSTREAM', 'NEEDS_REVIEW', 'NOT_INSTALLED')
    ),
    notes TEXT NOT NULL DEFAULT '',
    verified_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_eval_datasets_status ON eval_datasets(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_eval_datasets_project ON eval_datasets(project_id);
CREATE INDEX IF NOT EXISTS idx_eval_gold_ds_media ON eval_gold_annotations(dataset_id, media_asset_id, is_active);
CREATE INDEX IF NOT EXISTS idx_eval_reviews_ds ON eval_candidate_reviews(dataset_id, decision);
CREATE INDEX IF NOT EXISTS idx_eval_rubric_review ON eval_rubric_ratings(candidate_review_id);
CREATE INDEX IF NOT EXISTS idx_eval_tx_corr_ds ON eval_transcript_corrections(dataset_id, transcription_id);
CREATE INDEX IF NOT EXISTS idx_eval_bench_ds ON eval_benchmark_runs(dataset_id, created_at DESC);
"""

_MIGRATION_V9 = """
CREATE TABLE IF NOT EXISTS visual_analysis_runs (
    id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL REFERENCES candidate_moments(id) ON DELETE CASCADE,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE RESTRICT,
    dataset_id TEXT REFERENCES eval_datasets(id) ON DELETE SET NULL,
    content_type TEXT NOT NULL DEFAULT 'general',
    prompt_version TEXT NOT NULL DEFAULT 'vision_prompt_v1.0',
    sampling_config_json TEXT NOT NULL DEFAULT '{}',
    model_name TEXT NOT NULL,
    model_digest TEXT NOT NULL DEFAULT '',
    model_tag TEXT NOT NULL DEFAULT '',
    quantization TEXT NOT NULL DEFAULT '',
    ollama_version TEXT NOT NULL DEFAULT '',
    generation_config_json TEXT NOT NULL DEFAULT '{}',
    input_transcript_hash TEXT NOT NULL DEFAULT '',
    input_frame_hashes_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL CHECK (
        status IN ('queued', 'running', 'completed', 'failed', 'cancelled', 'deferred_resource')
    ),
    verification_status TEXT NOT NULL CHECK (
        verification_status IN ('SUPPORTED', 'PARTIALLY_SUPPORTED', 'CONTRADICTED', 'INSUFFICIENT_VISUAL_EVIDENCE')
    ),
    recommendation TEXT NOT NULL CHECK (
        recommendation IN ('VISUAL_SUPPORT_STRONG', 'VISUAL_SUPPORT_PARTIAL', 'NEEDS_VISUAL_REVIEW', 'VISUAL_CONTRADICTION', 'INSUFFICIENT_FRAMES')
    ),
    visual_confidence TEXT NOT NULL CHECK (
        visual_confidence IN ('high', 'medium', 'low', 'insufficient')
    ),
    recommendation_reason TEXT NOT NULL DEFAULT '',
    scene_type TEXT NOT NULL DEFAULT 'unknown',
    reaction_visible INTEGER CHECK (reaction_visible IS NULL OR reaction_visible IN (0, 1)),
    context_needed TEXT NOT NULL DEFAULT 'unknown',
    structured_output_json TEXT NOT NULL DEFAULT '{}',
    raw_response_redacted TEXT NOT NULL DEFAULT '',
    parse_valid INTEGER NOT NULL DEFAULT 0 CHECK (parse_valid IN (0, 1)),
    schema_valid INTEGER NOT NULL DEFAULT 0 CHECK (schema_valid IN (0, 1)),
    error_code TEXT,
    error_message TEXT,
    inference_duration_sec REAL NOT NULL DEFAULT 0.0 CHECK (inference_duration_sec >= 0.0),
    load_duration_sec REAL NOT NULL DEFAULT 0.0 CHECK (load_duration_sec >= 0.0),
    prompt_eval_count INTEGER,
    eval_count INTEGER,
    peak_vram_mb REAL,
    peak_ram_used_mb REAL,
    is_synthetic INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1)),
    created_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS visual_sampled_frames (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES visual_analysis_runs(id) ON DELETE CASCADE,
    frame_index INTEGER NOT NULL CHECK (frame_index >= 0),
    timestamp_sec REAL NOT NULL CHECK (timestamp_sec >= 0.0),
    sampling_reason TEXT NOT NULL,
    rel_path TEXT NOT NULL DEFAULT '',
    width INTEGER NOT NULL CHECK (width >= 1),
    height INTEGER NOT NULL CHECK (height >= 1),
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    scene_delta REAL NOT NULL DEFAULT 0.0,
    cleaned_up INTEGER NOT NULL DEFAULT 0 CHECK (cleaned_up IN (0, 1)),
    created_at TEXT NOT NULL,
    UNIQUE(run_id, frame_index)
);

CREATE TABLE IF NOT EXISTS visual_evidence_claims (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES visual_analysis_runs(id) ON DELETE CASCADE,
    task_type TEXT NOT NULL,
    epistemic_layer TEXT NOT NULL CHECK (
        epistemic_layer IN ('directly_visible', 'reasonable_interpretation', 'uncertain_interpretation', 'not_observable')
    ),
    claim_text TEXT NOT NULL,
    supporting_frame_ids_json TEXT NOT NULL DEFAULT '[]',
    timestamps_json TEXT NOT NULL DEFAULT '[]',
    confidence_category TEXT NOT NULL CHECK (
        confidence_category IN ('high', 'medium', 'low', 'insufficient')
    ),
    explanation TEXT NOT NULL DEFAULT '',
    limitations TEXT NOT NULL DEFAULT '',
    verified_refs INTEGER NOT NULL DEFAULT 0 CHECK (verified_refs IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_comparison_runs (
    id TEXT PRIMARY KEY,
    comparison_kind TEXT NOT NULL CHECK (comparison_kind IN ('vision', 'text_reasoning')),
    candidate_id TEXT NOT NULL REFERENCES candidate_moments(id) ON DELETE CASCADE,
    dataset_id TEXT REFERENCES eval_datasets(id) ON DELETE SET NULL,
    content_type TEXT NOT NULL DEFAULT 'general',
    prompt_version TEXT NOT NULL,
    input_fingerprint TEXT NOT NULL,
    model_a_name TEXT NOT NULL,
    model_a_run_id TEXT REFERENCES visual_analysis_runs(id) ON DELETE SET NULL,
    model_b_name TEXT NOT NULL,
    model_b_run_id TEXT REFERENCES visual_analysis_runs(id) ON DELETE SET NULL,
    status TEXT NOT NULL CHECK (status IN ('completed', 'partial', 'failed', 'blocked', 'synthetic_only')),
    is_synthetic INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1)),
    identical_inputs_verified INTEGER NOT NULL DEFAULT 0 CHECK (identical_inputs_verified IN (0, 1)),
    metrics_json TEXT NOT NULL DEFAULT '{}',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transcript_embeddings (
    id TEXT PRIMARY KEY,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('candidate', 'segment')),
    source_id TEXT NOT NULL,
    model_name TEXT NOT NULL,
    model_digest TEXT NOT NULL DEFAULT '',
    dimensions INTEGER NOT NULL CHECK (dimensions >= 1),
    vector_json TEXT NOT NULL DEFAULT '[]',
    text_sha256 TEXT NOT NULL CHECK (length(text_sha256) = 64),
    created_at TEXT NOT NULL,
    UNIQUE(source_kind, source_id, model_name)
);

CREATE INDEX IF NOT EXISTS idx_visual_runs_candidate ON visual_analysis_runs(candidate_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_visual_runs_status ON visual_analysis_runs(status);
CREATE INDEX IF NOT EXISTS idx_visual_frames_run ON visual_sampled_frames(run_id, frame_index ASC);
CREATE INDEX IF NOT EXISTS idx_visual_claims_run ON visual_evidence_claims(run_id);
CREATE INDEX IF NOT EXISTS idx_model_cmp_candidate ON model_comparison_runs(candidate_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tx_embed_kind ON transcript_embeddings(source_kind, model_name);
"""

_MIGRATION_V10 = """
ALTER TABLE clip_edit_drafts ADD COLUMN edl_version TEXT NOT NULL DEFAULT '1.0';
ALTER TABLE clip_edit_drafts ADD COLUMN edl_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE render_specs ADD COLUMN edl_version TEXT NOT NULL DEFAULT '1.0';
ALTER TABLE render_specs ADD COLUMN edl_json TEXT NOT NULL DEFAULT '{}';
"""

_MIGRATION_V11 = """
CREATE TABLE IF NOT EXISTS publishing_connections (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL CHECK (provider IN ('youtube')),
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    connection_label TEXT NOT NULL DEFAULT '',
    account_subject TEXT NOT NULL DEFAULT '',
    account_hint TEXT NOT NULL DEFAULT '',
    granted_scopes_json TEXT NOT NULL DEFAULT '[]',
    cipher_scheme TEXT NOT NULL DEFAULT 'win32_dpapi_v1',
    token_ciphertext_b64 TEXT NOT NULL,
    access_token_expires_at TEXT,
    has_refresh_token INTEGER NOT NULL DEFAULT 0 CHECK (has_refresh_token IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'connected' CHECK (
        status IN ('connected', 'expired', 'revoked', 'error', 'disconnected')
    ),
    last_error_code TEXT,
    last_error_message TEXT,
    last_checked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publishing_channels (
    id TEXT PRIMARY KEY,
    connection_id TEXT NOT NULL REFERENCES publishing_connections(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('youtube')),
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    external_channel_id TEXT NOT NULL,
    official_title TEXT NOT NULL DEFAULT '',
    local_alias TEXT NOT NULL DEFAULT '',
    handle TEXT NOT NULL DEFAULT '',
    thumbnail_url TEXT NOT NULL DEFAULT '',
    subscriber_count INTEGER,
    video_count INTEGER,
    view_count INTEGER,
    is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'active' CHECK (
        status IN ('active', 'restricted', 'revoked', 'disconnected', 'error')
    ),
    allow_cross_client INTEGER NOT NULL DEFAULT 0 CHECK (allow_cross_client IN (0, 1)),
    permissions_json TEXT NOT NULL DEFAULT '{}',
    last_checked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(provider, external_channel_id)
);

CREATE TABLE IF NOT EXISTS publishing_metadata_templates (
    id TEXT PRIMARY KEY,
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'youtube' CHECK (provider IN ('youtube')),
    title_template TEXT NOT NULL DEFAULT '',
    description_template TEXT NOT NULL DEFAULT '',
    category_id TEXT NOT NULL DEFAULT '22',
    default_language TEXT NOT NULL DEFAULT 'en',
    tags_json TEXT NOT NULL DEFAULT '[]',
    default_privacy TEXT NOT NULL DEFAULT 'private' CHECK (default_privacy IN ('private', 'unlisted', 'public')),
    made_for_kids INTEGER NOT NULL DEFAULT 0 CHECK (made_for_kids IN (0, 1)),
    default_playlist_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publishing_jobs (
    id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL DEFAULT 'youtube' CHECK (provider IN ('youtube')),
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE RESTRICT,
    work_item_id TEXT REFERENCES clip_work_items(id) ON DELETE SET NULL,
    render_revision_id TEXT REFERENCES render_revisions(id) ON DELETE SET NULL,
    delivery_package_id TEXT REFERENCES delivery_packages(id) ON DELETE SET NULL,
    channel_id TEXT NOT NULL REFERENCES publishing_channels(id) ON DELETE RESTRICT,
    source_file_rel_path TEXT NOT NULL DEFAULT '',
    source_file_sha256 TEXT NOT NULL DEFAULT '',
    thumbnail_rel_path TEXT,
    caption_rel_path TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN (
            'pending', 'uploading', 'paused', 'uploaded', 'scheduled',
            'published', 'failed', 'cancelled', 'needs_attention'
        )
    ),
    privacy_status TEXT NOT NULL DEFAULT 'private' CHECK (privacy_status IN ('private', 'unlisted', 'public')),
    public_publish_confirmed INTEGER NOT NULL DEFAULT 0 CHECK (public_publish_confirmed IN (0, 1)),
    scheduled_publish_at TEXT,
    local_timezone TEXT NOT NULL DEFAULT 'UTC',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    validation_report_json TEXT NOT NULL DEFAULT '{}',
    external_video_id TEXT,
    external_video_url TEXT,
    progress REAL NOT NULL DEFAULT 0.0 CHECK (progress >= 0.0 AND progress <= 100.0),
    bytes_uploaded INTEGER NOT NULL DEFAULT 0 CHECK (bytes_uploaded >= 0),
    total_bytes INTEGER NOT NULL DEFAULT 0 CHECK (total_bytes >= 0),
    upload_speed_bps REAL,
    eta_sec REAL,
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    max_retry_count INTEGER NOT NULL DEFAULT 3 CHECK (max_retry_count >= 0),
    error_code TEXT,
    error_message TEXT,
    recommended_action TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    published_at TEXT
);

CREATE TABLE IF NOT EXISTS publishing_upload_sessions (
    id TEXT PRIMARY KEY,
    publishing_job_id TEXT NOT NULL UNIQUE REFERENCES publishing_jobs(id) ON DELETE CASCADE,
    cipher_scheme TEXT NOT NULL DEFAULT 'win32_dpapi_v1',
    upload_uri_ciphertext_b64 TEXT NOT NULL,
    chunk_size_bytes INTEGER NOT NULL CHECK (chunk_size_bytes >= 262144),
    next_byte_offset INTEGER NOT NULL DEFAULT 0 CHECK (next_byte_offset >= 0),
    total_bytes INTEGER NOT NULL CHECK (total_bytes > 0),
    file_sha256 TEXT NOT NULL CHECK (length(file_sha256) = 64),
    status TEXT NOT NULL DEFAULT 'active' CHECK (
        status IN ('active', 'paused', 'completed', 'expired', 'failed', 'cancelled')
    ),
    last_http_status INTEGER,
    reconciled_video_id TEXT,
    expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publishing_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL CHECK (entity_type IN ('connection', 'channel', 'job', 'upload_session', 'template', 'policy')),
    entity_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    previous_state TEXT,
    next_state TEXT,
    actor TEXT NOT NULL DEFAULT 'user',
    message TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publishing_policies (
    id TEXT PRIMARY KEY,
    project_id TEXT UNIQUE REFERENCES projects(id) ON DELETE CASCADE,
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    auto_queue_approved INTEGER NOT NULL DEFAULT 0 CHECK (auto_queue_approved IN (0, 1)),
    auto_suggest_metadata INTEGER NOT NULL DEFAULT 0 CHECK (auto_suggest_metadata IN (0, 1)),
    default_channel_id TEXT REFERENCES publishing_channels(id) ON DELETE SET NULL,
    default_template_id TEXT REFERENCES publishing_metadata_templates(id) ON DELETE SET NULL,
    default_privacy TEXT NOT NULL DEFAULT 'private' CHECK (default_privacy IN ('private', 'unlisted', 'public')),
    allow_scheduled_auto INTEGER NOT NULL DEFAULT 0 CHECK (allow_scheduled_auto IN (0, 1)),
    require_public_confirmation INTEGER NOT NULL DEFAULT 1 CHECK (require_public_confirmation IN (0, 1)),
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pub_conn_client ON publishing_connections(client_id, status);
CREATE INDEX IF NOT EXISTS idx_pub_chan_conn ON publishing_channels(connection_id, status);
CREATE INDEX IF NOT EXISTS idx_pub_chan_client ON publishing_channels(client_id, is_default DESC);
CREATE INDEX IF NOT EXISTS idx_pub_jobs_status_sched ON publishing_jobs(status, scheduled_publish_at ASC);
CREATE INDEX IF NOT EXISTS idx_pub_jobs_client ON publishing_jobs(client_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pub_jobs_channel ON publishing_jobs(channel_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pub_jobs_media ON publishing_jobs(media_asset_id);
CREATE INDEX IF NOT EXISTS idx_pub_events_entity ON publishing_events(entity_type, entity_id, id ASC);
"""

_MIGRATION_V12 = """
CREATE TABLE publishing_connections_v12 (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL CHECK (provider IN ('youtube', 'instagram')),
    auth_mode TEXT NOT NULL DEFAULT 'default',
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    connection_label TEXT NOT NULL DEFAULT '',
    account_subject TEXT NOT NULL DEFAULT '',
    account_hint TEXT NOT NULL DEFAULT '',
    granted_scopes_json TEXT NOT NULL DEFAULT '[]',
    cipher_scheme TEXT NOT NULL DEFAULT 'win32_dpapi_v1',
    token_ciphertext_b64 TEXT NOT NULL,
    access_token_expires_at TEXT,
    has_refresh_token INTEGER NOT NULL DEFAULT 0 CHECK (has_refresh_token IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'connected' CHECK (
        status IN ('connected', 'expired', 'revoked', 'error', 'disconnected')
    ),
    last_error_code TEXT,
    last_error_message TEXT,
    last_checked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO publishing_connections_v12 (
    id, provider, auth_mode, client_id, connection_label, account_subject, account_hint,
    granted_scopes_json, cipher_scheme, token_ciphertext_b64, access_token_expires_at,
    has_refresh_token, status, last_error_code, last_error_message, last_checked_at,
    created_at, updated_at
) SELECT
    id, provider, CASE WHEN provider = 'youtube' THEN 'google_oauth_pkce' ELSE 'default' END,
    client_id, connection_label, account_subject, account_hint,
    granted_scopes_json, cipher_scheme, token_ciphertext_b64, access_token_expires_at,
    has_refresh_token, status, last_error_code, last_error_message, last_checked_at,
    created_at, updated_at
FROM publishing_connections;
DROP TABLE publishing_connections;
ALTER TABLE publishing_connections_v12 RENAME TO publishing_connections;

CREATE TABLE publishing_channels_v12 (
    id TEXT PRIMARY KEY,
    connection_id TEXT NOT NULL REFERENCES publishing_connections(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('youtube', 'instagram')),
    auth_mode TEXT NOT NULL DEFAULT 'default',
    account_type TEXT NOT NULL DEFAULT '',
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    external_channel_id TEXT NOT NULL,
    official_title TEXT NOT NULL DEFAULT '',
    local_alias TEXT NOT NULL DEFAULT '',
    handle TEXT NOT NULL DEFAULT '',
    thumbnail_url TEXT NOT NULL DEFAULT '',
    subscriber_count INTEGER,
    video_count INTEGER,
    view_count INTEGER,
    is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'active' CHECK (
        status IN ('active', 'restricted', 'revoked', 'disconnected', 'error')
    ),
    allow_cross_client INTEGER NOT NULL DEFAULT 0 CHECK (allow_cross_client IN (0, 1)),
    permissions_json TEXT NOT NULL DEFAULT '{}',
    last_checked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(provider, external_channel_id)
);
INSERT INTO publishing_channels_v12 (
    id, connection_id, provider, auth_mode, account_type, client_id, external_channel_id,
    official_title, local_alias, handle, thumbnail_url, subscriber_count, video_count,
    view_count, is_default, status, allow_cross_client, permissions_json,
    last_checked_at, created_at, updated_at
) SELECT
    id, connection_id, provider, CASE WHEN provider = 'youtube' THEN 'google_oauth_pkce' ELSE 'default' END,
    '', client_id, external_channel_id, official_title, local_alias, handle, thumbnail_url,
    subscriber_count, video_count, view_count, is_default, status, allow_cross_client,
    permissions_json, last_checked_at, created_at, updated_at
FROM publishing_channels;
DROP TABLE publishing_channels;
ALTER TABLE publishing_channels_v12 RENAME TO publishing_channels;

CREATE TABLE publishing_metadata_templates_v12 (
    id TEXT PRIMARY KEY,
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'youtube' CHECK (provider IN ('youtube', 'instagram')),
    title_template TEXT NOT NULL DEFAULT '',
    description_template TEXT NOT NULL DEFAULT '',
    category_id TEXT NOT NULL DEFAULT '22',
    default_language TEXT NOT NULL DEFAULT 'en',
    tags_json TEXT NOT NULL DEFAULT '[]',
    default_privacy TEXT NOT NULL DEFAULT 'private' CHECK (default_privacy IN ('private', 'unlisted', 'public')),
    made_for_kids INTEGER NOT NULL DEFAULT 0 CHECK (made_for_kids IN (0, 1)),
    default_playlist_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO publishing_metadata_templates_v12 SELECT * FROM publishing_metadata_templates;
DROP TABLE publishing_metadata_templates;
ALTER TABLE publishing_metadata_templates_v12 RENAME TO publishing_metadata_templates;

CREATE TABLE publishing_jobs_v12 (
    id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL DEFAULT 'youtube' CHECK (provider IN ('youtube', 'instagram')),
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE RESTRICT,
    work_item_id TEXT REFERENCES clip_work_items(id) ON DELETE SET NULL,
    render_revision_id TEXT REFERENCES render_revisions(id) ON DELETE SET NULL,
    delivery_package_id TEXT REFERENCES delivery_packages(id) ON DELETE SET NULL,
    channel_id TEXT NOT NULL REFERENCES publishing_channels(id) ON DELETE RESTRICT,
    source_file_rel_path TEXT NOT NULL DEFAULT '',
    source_file_sha256 TEXT NOT NULL DEFAULT '',
    thumbnail_rel_path TEXT,
    caption_rel_path TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN (
            'pending', 'uploading', 'paused', 'uploaded', 'scheduled',
            'published', 'failed', 'cancelled', 'needs_attention',
            'validating_media', 'preparing_media_delivery', 'creating_container',
            'processing_container', 'ready_to_publish', 'awaiting_approval',
            'publishing', 'expired'
        )
    ),
    privacy_status TEXT NOT NULL DEFAULT 'private' CHECK (privacy_status IN ('private', 'unlisted', 'public')),
    public_publish_confirmed INTEGER NOT NULL DEFAULT 0 CHECK (public_publish_confirmed IN (0, 1)),
    scheduled_publish_at TEXT,
    local_timezone TEXT NOT NULL DEFAULT 'UTC',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    validation_report_json TEXT NOT NULL DEFAULT '{}',
    external_video_id TEXT,
    external_video_url TEXT,
    progress REAL NOT NULL DEFAULT 0.0 CHECK (progress >= 0.0 AND progress <= 100.0),
    bytes_uploaded INTEGER NOT NULL DEFAULT 0 CHECK (bytes_uploaded >= 0),
    total_bytes INTEGER NOT NULL DEFAULT 0 CHECK (total_bytes >= 0),
    upload_speed_bps REAL,
    eta_sec REAL,
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    max_retry_count INTEGER NOT NULL DEFAULT 3 CHECK (max_retry_count >= 0),
    error_code TEXT,
    error_message TEXT,
    recommended_action TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    published_at TEXT
);
INSERT INTO publishing_jobs_v12 SELECT * FROM publishing_jobs;
DROP TABLE publishing_jobs;
ALTER TABLE publishing_jobs_v12 RENAME TO publishing_jobs;

CREATE TABLE publishing_events_v12 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL CHECK (
        entity_type IN ('connection', 'channel', 'job', 'upload_session', 'template', 'policy', 'container', 'media_delivery')
    ),
    entity_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    previous_state TEXT,
    next_state TEXT,
    actor TEXT NOT NULL DEFAULT 'user',
    message TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
INSERT INTO publishing_events_v12 SELECT * FROM publishing_events;
DROP TABLE publishing_events;
ALTER TABLE publishing_events_v12 RENAME TO publishing_events;

CREATE TABLE IF NOT EXISTS publishing_account_capabilities (
    channel_id TEXT PRIMARY KEY REFERENCES publishing_channels(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('youtube', 'instagram')),
    auth_mode TEXT NOT NULL DEFAULT '',
    account_type TEXT NOT NULL DEFAULT '',
    api_version TEXT NOT NULL DEFAULT '',
    capabilities_json TEXT NOT NULL DEFAULT '{}',
    profile_json TEXT NOT NULL DEFAULT '{}',
    checked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS temporary_media_deliveries (
    id TEXT PRIMARY KEY,
    publishing_job_id TEXT REFERENCES publishing_jobs(id) ON DELETE SET NULL,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE RESTRICT,
    provider TEXT NOT NULL CHECK (provider IN ('youtube', 'instagram')),
    delivery_mode TEXT NOT NULL CHECK (delivery_mode IN ('signed_https_origin', 's3_compatible', 'external_https')),
    local_rel_path TEXT NOT NULL,
    file_sha256 TEXT NOT NULL CHECK (length(file_sha256) = 64),
    file_size_bytes INTEGER NOT NULL CHECK (file_size_bytes > 0),
    mime_type TEXT NOT NULL,
    signed_token_hash TEXT UNIQUE,
    remote_object_key TEXT,
    public_url_redacted TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'staged' CHECK (
        status IN ('staged', 'serving', 'consumed', 'cleaned', 'expired', 'failed')
    ),
    expires_at TEXT NOT NULL,
    access_count INTEGER NOT NULL DEFAULT 0 CHECK (access_count >= 0),
    last_error TEXT,
    created_at TEXT NOT NULL,
    cleaned_at TEXT
);

CREATE TABLE IF NOT EXISTS instagram_media_containers (
    id TEXT PRIMARY KEY,
    publishing_job_id TEXT NOT NULL UNIQUE REFERENCES publishing_jobs(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL REFERENCES publishing_channels(id) ON DELETE RESTRICT,
    auth_mode TEXT NOT NULL DEFAULT 'instagram_login',
    external_container_id TEXT NOT NULL,
    media_delivery_id TEXT REFERENCES temporary_media_deliveries(id) ON DELETE SET NULL,
    share_to_feed INTEGER NOT NULL DEFAULT 1 CHECK (share_to_feed IN (0, 1)),
    status_code TEXT NOT NULL DEFAULT 'IN_PROGRESS' CHECK (
        status_code IN ('CREATING', 'IN_PROGRESS', 'FINISHED', 'ERROR', 'EXPIRED', 'PUBLISHED')
    ),
    status_detail TEXT NOT NULL DEFAULT '',
    poll_count INTEGER NOT NULL DEFAULT 0 CHECK (poll_count >= 0),
    published_media_id TEXT,
    permalink TEXT,
    expires_at TEXT,
    last_polled_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pub_conn_client ON publishing_connections(client_id, status);
CREATE INDEX IF NOT EXISTS idx_pub_chan_conn ON publishing_channels(connection_id, status);
CREATE INDEX IF NOT EXISTS idx_pub_chan_client ON publishing_channels(client_id, is_default DESC);
CREATE INDEX IF NOT EXISTS idx_pub_jobs_status_sched ON publishing_jobs(status, scheduled_publish_at ASC);
CREATE INDEX IF NOT EXISTS idx_pub_jobs_client ON publishing_jobs(client_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pub_jobs_channel ON publishing_jobs(channel_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pub_jobs_media ON publishing_jobs(media_asset_id);
CREATE INDEX IF NOT EXISTS idx_pub_events_entity ON publishing_events(entity_type, entity_id, id ASC);
CREATE INDEX IF NOT EXISTS idx_tmp_deliv_status_exp ON temporary_media_deliveries(status, expires_at ASC);
CREATE INDEX IF NOT EXISTS idx_tmp_deliv_job ON temporary_media_deliveries(publishing_job_id);
CREATE INDEX IF NOT EXISTS idx_ig_cont_status ON instagram_media_containers(status_code, updated_at DESC);
"""

_MIGRATION_V13 = """
CREATE TABLE IF NOT EXISTS publishing_campaigns (
    id TEXT PRIMARY KEY,
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE RESTRICT,
    work_item_id TEXT REFERENCES clip_work_items(id) ON DELETE SET NULL,
    render_revision_id TEXT REFERENCES render_revisions(id) ON DELETE SET NULL,
    delivery_package_id TEXT REFERENCES delivery_packages(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    shared_description TEXT NOT NULL DEFAULT '',
    shared_hashtags_json TEXT NOT NULL DEFAULT '[]',
    language TEXT NOT NULL DEFAULT 'en',
    brand_profile_id TEXT,
    campaign_type TEXT NOT NULL DEFAULT 'clip_distribution',
    status TEXT NOT NULL DEFAULT 'draft' CHECK (
        status IN (
            'draft', 'scheduled', 'in_progress', 'partially_published',
            'published', 'failed', 'cancelled', 'needs_attention'
        )
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publishing_campaign_destinations (
    id TEXT PRIMARY KEY,
    campaign_id TEXT NOT NULL REFERENCES publishing_campaigns(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('youtube', 'instagram')),
    account_id TEXT NOT NULL REFERENCES publishing_channels(id) ON DELETE RESTRICT,
    publishing_job_id TEXT REFERENCES publishing_jobs(id) ON DELETE SET NULL,
    metadata_override_json TEXT NOT NULL DEFAULT '{}',
    scheduled_publish_at TEXT,
    local_timezone TEXT NOT NULL DEFAULT 'UTC',
    scheduling_mode TEXT NOT NULL DEFAULT 'immediate' CHECK (
        scheduling_mode IN ('immediate', 'native_provider', 'local_utc_scheduler')
    ),
    auto_publish_authorized INTEGER NOT NULL DEFAULT 0 CHECK (auto_publish_authorized IN (0, 1)),
    public_publish_confirmed INTEGER NOT NULL DEFAULT 0 CHECK (public_publish_confirmed IN (0, 1)),
    authorization_basis_confirmed INTEGER NOT NULL DEFAULT 0 CHECK (authorization_basis_confirmed IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN (
            'pending', 'scheduled', 'uploading', 'processing', 'ready_to_publish',
            'published', 'uploaded', 'failed', 'cancelled', 'needs_attention', 'expired'
        )
    ),
    error_summary TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS analytics_sync_runs (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL CHECK (provider IN ('youtube', 'instagram')),
    account_id TEXT NOT NULL REFERENCES publishing_channels(id) ON DELETE CASCADE,
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    scope_kind TEXT NOT NULL CHECK (scope_kind IN ('media', 'account', 'channel')),
    status TEXT NOT NULL CHECK (
        status IN ('running', 'completed', 'partial', 'failed', 'permission_missing', 'rate_limited')
    ),
    reporting_start TEXT,
    reporting_end TEXT,
    api_version TEXT NOT NULL DEFAULT '',
    metrics_retrieved INTEGER NOT NULL DEFAULT 0 CHECK (metrics_retrieved >= 0),
    metrics_unavailable INTEGER NOT NULL DEFAULT 0 CHECK (metrics_unavailable >= 0),
    error_code TEXT,
    error_message TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS analytics_snapshots (
    id TEXT PRIMARY KEY,
    sync_run_id TEXT REFERENCES analytics_sync_runs(id) ON DELETE SET NULL,
    provider TEXT NOT NULL CHECK (provider IN ('youtube', 'instagram')),
    account_id TEXT NOT NULL REFERENCES publishing_channels(id) ON DELETE CASCADE,
    remote_media_id TEXT,
    media_asset_id TEXT REFERENCES media_assets(id) ON DELETE SET NULL,
    campaign_id TEXT REFERENCES publishing_campaigns(id) ON DELETE SET NULL,
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    metric_name TEXT NOT NULL,
    metric_value REAL,
    metric_unit TEXT NOT NULL DEFAULT 'count',
    metric_definition_version TEXT NOT NULL DEFAULT '1.0',
    reporting_start TEXT,
    reporting_end TEXT,
    retrieved_at TEXT NOT NULL,
    data_freshness TEXT NOT NULL CHECK (
        data_freshness IN ('realtime_counter', 'delayed_48_72h', 'cached', 'unavailable')
    ),
    api_version TEXT NOT NULL DEFAULT '',
    source_endpoint TEXT NOT NULL DEFAULT '',
    availability_status TEXT NOT NULL CHECK (
        availability_status IN ('available', 'unavailable', 'permission_missing', 'unsupported')
    ),
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS client_report_records (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    reporting_start TEXT NOT NULL,
    reporting_end TEXT NOT NULL,
    platforms_json TEXT NOT NULL DEFAULT '[]',
    campaign_ids_json TEXT NOT NULL DEFAULT '[]',
    summary_json TEXT NOT NULL DEFAULT '{}',
    limitations_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_notifications (
    id TEXT PRIMARY KEY,
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info' CHECK (severity IN ('info', 'success', 'warning', 'error')),
    title TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    entity_type TEXT,
    entity_id TEXT,
    is_read INTEGER NOT NULL DEFAULT 0 CHECK (is_read IN (0, 1)),
    created_at TEXT NOT NULL,
    read_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_pub_camp_client ON publishing_campaigns(client_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pub_camp_status ON publishing_campaigns(status);
CREATE INDEX IF NOT EXISTS idx_pub_dest_camp ON publishing_campaign_destinations(campaign_id);
CREATE INDEX IF NOT EXISTS idx_pub_dest_sched ON publishing_campaign_destinations(scheduled_publish_at ASC, status);
CREATE INDEX IF NOT EXISTS idx_pub_dest_job ON publishing_campaign_destinations(publishing_job_id);
CREATE INDEX IF NOT EXISTS idx_an_sync_acct ON analytics_sync_runs(account_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_an_snap_acct_metric ON analytics_snapshots(account_id, metric_name, retrieved_at DESC);
CREATE INDEX IF NOT EXISTS idx_an_snap_client ON analytics_snapshots(client_id, retrieved_at DESC);
CREATE INDEX IF NOT EXISTS idx_an_snap_media ON analytics_snapshots(remote_media_id, metric_name);
CREATE INDEX IF NOT EXISTS idx_client_rep_client ON client_report_records(client_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_notif_read_time ON user_notifications(is_read, created_at DESC);
"""

_MIGRATION_V14 = """
CREATE TABLE IF NOT EXISTS youtube_api_data_lifecycle (
    id TEXT PRIMARY KEY,
    connection_id TEXT REFERENCES publishing_connections(id) ON DELETE SET NULL,
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    remote_resource_id TEXT NOT NULL,
    data_category TEXT NOT NULL CHECK (
        data_category IN (
            'authorized_statistics', 'authorized_analytics',
            'non_authorized_public', 'other_authorized'
        )
    ),
    last_verified_at TEXT NOT NULL,
    refresh_deadline_at TEXT NOT NULL,
    revocation_requested_at TEXT,
    deletion_deadline_at TEXT,
    remote_resource_exists INTEGER NOT NULL DEFAULT 1 CHECK (remote_resource_exists IN (0, 1)),
    deletion_status TEXT NOT NULL DEFAULT 'active' CHECK (
        deletion_status IN ('active', 'stale_refresh_due', 'deletion_pending', 'deleted')
    ),
    deleted_at TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(connection_id, remote_resource_id, data_category)
);

CREATE TABLE IF NOT EXISTS analytics_sync_policies (
    account_id TEXT PRIMARY KEY REFERENCES publishing_channels(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('youtube', 'instagram')),
    client_id TEXT REFERENCES clients(id) ON DELETE SET NULL,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    interval_minutes INTEGER NOT NULL DEFAULT 1440 CHECK (interval_minutes >= 60 AND interval_minutes <= 43200),
    daily_quota_budget INTEGER NOT NULL DEFAULT 100 CHECK (daily_quota_budget >= 1),
    quota_used_today INTEGER NOT NULL DEFAULT 0 CHECK (quota_used_today >= 0),
    quota_reset_date TEXT NOT NULL DEFAULT '',
    last_successful_sync_at TEXT,
    next_scheduled_sync_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    backoff_until TEXT,
    permission_status TEXT NOT NULL DEFAULT 'unknown',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS data_deletion_requests (
    id TEXT PRIMARY KEY,
    scope_type TEXT NOT NULL CHECK (scope_type IN ('youtube_connection', 'client', 'media_asset')),
    target_id TEXT NOT NULL,
    client_id TEXT,
    requested_by TEXT NOT NULL DEFAULT 'operator',
    status TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'partial', 'cancelled')),
    reason TEXT NOT NULL DEFAULT '',
    summary_json TEXT NOT NULL DEFAULT '{}',
    requested_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS backup_audit_log (
    id TEXT PRIMARY KEY,
    backup_dir TEXT NOT NULL,
    db_sha256 TEXT NOT NULL CHECK (length(db_sha256) = 64),
    db_size_bytes INTEGER NOT NULL CHECK (db_size_bytes >= 0),
    schema_version INTEGER NOT NULL,
    integrity_ok INTEGER NOT NULL CHECK (integrity_ok IN (0, 1)),
    fk_violations INTEGER NOT NULL CHECK (fk_violations >= 0),
    includes_plaintext_secrets INTEGER NOT NULL DEFAULT 0 CHECK (includes_plaintext_secrets = 0),
    status TEXT NOT NULL CHECK (status IN ('verified', 'failed')),
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_yt_life_status ON youtube_api_data_lifecycle(deletion_status, refresh_deadline_at ASC);
CREATE INDEX IF NOT EXISTS idx_yt_life_conn ON youtube_api_data_lifecycle(connection_id);
CREATE INDEX IF NOT EXISTS idx_an_pol_due ON analytics_sync_policies(enabled, next_scheduled_sync_at ASC);
CREATE INDEX IF NOT EXISTS idx_del_req_target ON data_deletion_requests(scope_type, target_id);
CREATE INDEX IF NOT EXISTS idx_backup_log_time ON backup_audit_log(created_at DESC);
"""

MIGRATIONS: tuple[tuple[int, str, str], ...] = (
    (1, "initial_phase2_schema", _MIGRATION_V1),
    (2, "phase3_transcription_schema", _MIGRATION_V2),
    (3, "phase4_detection_schema", _MIGRATION_V3),
    (4, "phase5_rendering_schema", _MIGRATION_V4),
    (5, "phase6_workspace_schema", _MIGRATION_V5),
    (6, "phase7_pipeline_schema", _MIGRATION_V6),
    (7, "phase8_source_acquisition_schema", _MIGRATION_V7),
    (8, "phase10_evaluation_schema", _MIGRATION_V8),
    (9, "phase11_vision_intelligence_schema", _MIGRATION_V9),
    (10, "phase13_editing_edl_schema", _MIGRATION_V10),
    (11, "phase14_publishing_schema", _MIGRATION_V11),
    (12, "phase15_instagram_publishing_schema", _MIGRATION_V12),
    (13, "phase16_unified_operations_analytics_schema", _MIGRATION_V13),
    (14, "phase17_hardening_compliance_schema", _MIGRATION_V14),
)

KNOWN_TABLES: tuple[str, ...] = (
    "media_assets",
    "jobs",
    "job_events",
    "analysis_cache_meta",
    "transcriptions",
    "transcription_chunks",
    "transcript_segments",
    "transcript_words",
    "vad_regions",
    "transcription_attempts",
    "event_rule_packs",
    "detection_runs",
    "candidate_evidence",
    "candidate_moments",
    "candidate_score_breakdowns",
    "candidate_review_events",
    "detection_evaluations",
    "brand_profiles",
    "export_profiles",
    "face_analysis_runs",
    "face_tracks",
    "render_specs",
    "render_revisions",
    "render_qa_reports",
    "clients",
    "client_notes",
    "client_brand_assignments",
    "projects",
    "project_media",
    "clip_work_items",
    "clip_edit_drafts",
    "caption_overrides",
    "crop_keyframes",
    "review_events",
    "delivery_packages",
    "delivery_items",
    "upload_sessions",
    "processing_policies",
    "pipeline_runs",
    "pipeline_stage_runs",
    "pipeline_checkpoints",
    "pipeline_run_media",
    "pipeline_errors",
    "project_processing_summaries",
    "sources",
    "acquisition_sessions",
    "acquisition_segments",
    "acquisition_events",
    "obs_profiles",
    "source_authorization_audit",
    "eval_datasets",
    "eval_dataset_media",
    "eval_gold_annotations",
    "eval_annotation_history",
    "eval_candidate_reviews",
    "eval_rubric_ratings",
    "eval_transcript_corrections",
    "eval_benchmark_runs",
    "eval_profiles",
    "model_registry_audit",
    "visual_analysis_runs",
    "visual_sampled_frames",
    "visual_evidence_claims",
    "model_comparison_runs",
    "transcript_embeddings",
    "publishing_connections",
    "publishing_channels",
    "publishing_metadata_templates",
    "publishing_jobs",
    "publishing_upload_sessions",
    "publishing_events",
    "publishing_policies",
    "publishing_account_capabilities",
    "temporary_media_deliveries",
    "instagram_media_containers",
    "publishing_campaigns",
    "publishing_campaign_destinations",
    "analytics_sync_runs",
    "analytics_snapshots",
    "client_report_records",
    "user_notifications",
    "youtube_api_data_lifecycle",
    "analytics_sync_policies",
    "data_deletion_requests",
    "backup_audit_log",
)


class DatabaseError(RuntimeError):
    """Raised when SQLite initialization, migration, or integrity verification fails."""


@dataclass(frozen=True)
class DatabaseStatus:
    exists: bool
    path: str
    journal_mode: str
    schema_version: int
    expected_version: int
    synchronous: str
    foreign_keys_enabled: bool
    size_bytes: int
    table_counts: dict[str, int]
    stale_interrupted_jobs: int


@dataclass(frozen=True)
class IntegrityCheckResult:
    ok: bool
    integrity_messages: tuple[str, ...]
    foreign_key_violations: int


class Database:
    """Thread-safe SQLite WAL manager opening short-lived per-operation connections."""

    def __init__(
        self,
        db_path: Path,
        *,
        busy_timeout_ms: int = 5000,
        synchronous: str = "NORMAL",
    ) -> None:
        self.db_path = db_path.resolve()
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.synchronous = synchronous.upper()
        if self.synchronous not in {"NORMAL", "FULL"}:
            raise ValueError(f"Unsupported SQLite synchronous mode: {synchronous!r}")

    @classmethod
    def from_config(cls, config: AppConfig, base_dir: Path | None = None) -> "Database":
        return cls(
            config.resolved_database_path(base_dir),
            busy_timeout_ms=config.database.busy_timeout_ms,
            synchronous=config.database.synchronous,
        )

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            uri = f"{self.db_path.as_uri()}?mode=ro"
            conn = sqlite3.connect(
                uri,
                uri=True,
                timeout=max(1.0, self.busy_timeout_ms / 1000.0),
                isolation_level=None,
            )
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=max(1.0, self.busy_timeout_ms / 1000.0),
                isolation_level=None,
            )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
        if not readonly:
            conn.execute(f"PRAGMA synchronous = {self.synchronous};")
        return conn

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect(readonly=True)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect(readonly=False)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK;")
                raise
            else:
                conn.execute("COMMIT;")
        finally:
            conn.close()

    def initialize(self) -> int:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect(readonly=False)
        try:
            mode = str(conn.execute("PRAGMA journal_mode = WAL;").fetchone()[0]).lower()
            if mode != "wal":
                raise DatabaseError(f"Expected SQLite WAL mode, got {mode!r}")

            current = int(conn.execute("PRAGMA user_version;").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise DatabaseError(
                    f"Database schema version {current} is newer than supported {SCHEMA_VERSION}."
                )

            for version, name, sql in MIGRATIONS:
                if version <= current:
                    continue
                needs_fk_off = version == 12
                try:
                    if needs_fk_off:
                        conn.execute("PRAGMA foreign_keys = OFF;")
                    conn.execute("BEGIN IMMEDIATE;")
                    for statement in _split_sql_statements(sql):
                        conn.execute(statement)
                    conn.execute(f"PRAGMA user_version = {int(version)};")
                    conn.execute("COMMIT;")
                    if needs_fk_off:
                        conn.execute("PRAGMA foreign_keys = ON;")
                        fk_bad = conn.execute("PRAGMA foreign_key_check;").fetchall()
                        if fk_bad:
                            raise DatabaseError(f"Foreign key violations after migration v{version}: {len(fk_bad)}")
                    current = version
                except Exception as exc:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                    if needs_fk_off:
                        conn.execute("PRAGMA foreign_keys = ON;")
                    raise DatabaseError(
                        f"Migration v{version} ({name}) failed: {type(exc).__name__}: {exc}"
                    ) from exc
            return current
        finally:
            conn.close()

    def migration_history(self) -> list[dict[str, object]]:
        current = 0
        if self.db_path.is_file():
            with self.read_connection() as conn:
                current = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        return [
            {"version": v, "name": name, "applied": v <= current}
            for v, name, _ in MIGRATIONS
        ]

    def integrity_check(self) -> IntegrityCheckResult:
        if not self.db_path.is_file():
            return IntegrityCheckResult(
                ok=False,
                integrity_messages=("Database file does not exist.",),
                foreign_key_violations=0,
            )
        with self.read_connection() as conn:
            rows = conn.execute("PRAGMA integrity_check;").fetchall()
            messages = tuple(str(row[0]) for row in rows)
            fk_rows = conn.execute("PRAGMA foreign_key_check;").fetchall()
        ok = messages == ("ok",) and len(fk_rows) == 0
        return IntegrityCheckResult(
            ok=ok,
            integrity_messages=messages,
            foreign_key_violations=len(fk_rows),
        )

    def status(self) -> DatabaseStatus:
        if not self.db_path.is_file():
            return DatabaseStatus(
                exists=False,
                path=str(self.db_path),
                journal_mode="missing",
                schema_version=0,
                expected_version=SCHEMA_VERSION,
                synchronous=self.synchronous,
                foreign_keys_enabled=False,
                size_bytes=0,
                table_counts={},
                stale_interrupted_jobs=0,
            )
        size_bytes = self.db_path.stat().st_size
        with self.read_connection() as conn:
            journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            schema_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
            fk_enabled = bool(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
            existing_tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
                ).fetchall()
            }
            counts: dict[str, int] = {}
            for table in KNOWN_TABLES:
                if table in existing_tables:
                    counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table};").fetchone()[0])
            stale = 0
            if "jobs" in existing_tables:
                stale = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM jobs WHERE status IN ('interrupted', 'validating', 'copying', 'probing', 'running');"
                    ).fetchone()[0]
                )
        return DatabaseStatus(
            exists=True,
            path=str(self.db_path),
            journal_mode=journal_mode,
            schema_version=schema_version,
            expected_version=SCHEMA_VERSION,
            synchronous=self.synchronous,
            foreign_keys_enabled=fk_enabled,
            size_bytes=size_bytes,
            table_counts=counts,
            stale_interrupted_jobs=stale,
        )

    def backup_to(self, destination: Path) -> Path:
        if not self.db_path.is_file():
            raise DatabaseError("Cannot back up a database that does not exist.")
        dest = destination.resolve()
        if dest == self.db_path:
            raise DatabaseError("Backup destination must differ from the active database path.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(f"{dest.name}.part")
        if part.exists():
            part.unlink()

        src_conn = self._connect(readonly=True)
        dst_conn: sqlite3.Connection | None = None
        try:
            dst_conn = sqlite3.connect(str(part), isolation_level=None)
            src_conn.backup(dst_conn)
            dst_conn.execute("PRAGMA journal_mode = DELETE;")
            dst_conn.close()
            dst_conn = None
            os.replace(part, dest)
            return dest
        except Exception as exc:
            if dst_conn is not None:
                dst_conn.close()
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            raise DatabaseError(f"Online backup failed: {type(exc).__name__}: {exc}") from exc
        finally:
            src_conn.close()


def _split_sql_statements(script: str) -> list[str]:
    statements: list[str] = []
    for chunk in script.split(";"):
        stmt = chunk.strip()
        if stmt:
            statements.append(stmt)
    return statements
