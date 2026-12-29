"""Database tests: schema, repeatable migrations, WAL, foreign keys, rollback, concurrency, backup."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from pathlib import Path

import pytest

from app.storage.database import SCHEMA_VERSION, Database, DatabaseError


def test_schema_creation_wal_and_repeatable_migrations(tmp_path: Path) -> None:
    db = Database(tmp_path / "autoclipper.sqlite3")
    v1 = db.initialize()
    assert v1 == SCHEMA_VERSION

    # Repeatable re-init must not corrupt state or change version.
    v2 = db.initialize()
    assert v2 == SCHEMA_VERSION

    status = db.status()
    assert status.exists is True
    assert status.journal_mode == "wal"
    assert status.schema_version == SCHEMA_VERSION
    assert status.foreign_keys_enabled is True
    assert set(status.table_counts.keys()) == {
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
    }
    assert status.schema_version == SCHEMA_VERSION
    assert len(status.table_counts) == 85
    assert db.integrity_check().ok is True


def test_migration_v13_to_v14_preserves_existing_rows(tmp_path: Path) -> None:
    """Seed a Phase 16 (v13) DB and verify v13 -> v14 additive compliance/hardening tables preserve rows."""
    from app.storage.database import MIGRATIONS

    db_path = tmp_path / "v13.sqlite3"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    for ver, _name, sql in MIGRATIONS[:13]:
        if ver == 12:
            conn.execute("PRAGMA foreign_keys = OFF;")
        for stmt in sql.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)
        conn.execute(f"PRAGMA user_version = {ver};")
        if ver == 12:
            conn.execute("PRAGMA foreign_keys = ON;")
    now = "2026-12-29T00:00:00+00:00"
    conn.execute("INSERT INTO clients (id, display_name, created_at, updated_at) VALUES ('c-v13', 'P16 Client', ?, ?);", (now, now))
    conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION
    integ = db.integrity_check()
    assert integ.ok is True and integ.foreign_key_violations == 0
    with db.read_connection() as rconn:
        assert rconn.execute("SELECT COUNT(*) FROM clients WHERE id = 'c-v13';").fetchone()[0] == 1
        assert rconn.execute("SELECT COUNT(*) FROM youtube_api_data_lifecycle;").fetchone()[0] == 0
        assert rconn.execute("SELECT COUNT(*) FROM analytics_sync_policies;").fetchone()[0] == 0
        assert rconn.execute("SELECT COUNT(*) FROM data_deletion_requests;").fetchone()[0] == 0
        assert rconn.execute("SELECT COUNT(*) FROM backup_audit_log;").fetchone()[0] == 0


def test_migration_v12_to_v13_preserves_existing_rows(tmp_path: Path) -> None:
    """Seed a Phase 15 (v12) DB and verify v12 -> v13 additive campaign/analytics/report/notification tables preserve rows."""
    from app.storage.database import MIGRATIONS

    db_path = tmp_path / "v12.sqlite3"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    for ver, _name, sql in MIGRATIONS[:12]:
        if ver == 12:
            conn.execute("PRAGMA foreign_keys = OFF;")
        for stmt in sql.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)
        conn.execute(f"PRAGMA user_version = {ver};")
        if ver == 12:
            conn.execute("PRAGMA foreign_keys = ON;")
    now = "2026-12-29T00:00:00+00:00"
    conn.execute("INSERT INTO clients (id, display_name, created_at, updated_at) VALUES ('c-v12', 'P15 Client', ?, ?);", (now, now))
    conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION
    integ = db.integrity_check()
    assert integ.ok is True and integ.foreign_key_violations == 0
    with db.read_connection() as rconn:
        assert rconn.execute("SELECT COUNT(*) FROM clients WHERE id = 'c-v12';").fetchone()[0] == 1
        assert rconn.execute("SELECT COUNT(*) FROM publishing_campaigns;").fetchone()[0] == 0
        assert rconn.execute("SELECT COUNT(*) FROM analytics_snapshots;").fetchone()[0] == 0
        assert rconn.execute("SELECT COUNT(*) FROM user_notifications;").fetchone()[0] == 0


def test_migration_v11_to_v12_preserves_existing_youtube_rows(tmp_path: Path) -> None:
    """Seed a Phase 14 (v11) DB with populated YouTube rows and verify v11 -> v12 preserves all rows & FKs."""
    from app.storage.database import MIGRATIONS

    db_path = tmp_path / "v11.sqlite3"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    for ver, _name, sql in MIGRATIONS[:11]:
        for stmt in sql.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)
        conn.execute(f"PRAGMA user_version = {ver};")
    now = "2026-12-29T00:00:00+00:00"
    conn.execute("INSERT INTO clients (id, display_name, created_at, updated_at) VALUES ('c-yt', 'YT Client', ?, ?);", (now, now))
    conn.execute("INSERT INTO projects (id, client_id, name, created_at, updated_at) VALUES ('p-yt', 'c-yt', 'YT Proj', ?, ?);", (now, now))
    conn.execute(
        "INSERT INTO media_assets (id, original_filename, managed_rel_path, file_size_bytes, sha256, container_format, duration_sec, width, height, created_at) "
        "VALUES ('m-yt', 'yt.mp4', 'media/originals/yt.mp4', 100, ?, 'mp4', 10.0, 1080, 1920, ?);",
        ("a" * 64, now),
    )
    conn.execute(
        "INSERT INTO publishing_connections (id, provider, client_id, connection_label, cipher_scheme, token_ciphertext_b64, status, created_at, updated_at) "
        "VALUES ('cn-yt', 'youtube', 'c-yt', 'YT Conn', 'win32_dpapi_v1', 'CIPHER', 'connected', ?, ?);",
        (now, now),
    )
    conn.execute(
        "INSERT INTO publishing_channels (id, connection_id, provider, client_id, external_channel_id, official_title, local_alias, is_default, status, created_at, updated_at) "
        "VALUES ('ch-yt', 'cn-yt', 'youtube', 'c-yt', 'UC123', 'My YT', 'My YT', 1, 'active', ?, ?);",
        (now, now),
    )
    conn.execute(
        "INSERT INTO publishing_jobs (id, idempotency_key, provider, client_id, project_id, media_asset_id, channel_id, status, privacy_status, created_at, updated_at) "
        "VALUES ('j-yt', 'idem-yt', 'youtube', 'c-yt', 'p-yt', 'm-yt', 'ch-yt', 'uploaded', 'private', ?, ?);",
        (now, now),
    )
    conn.execute(
        "INSERT INTO publishing_upload_sessions (id, publishing_job_id, upload_uri_ciphertext_b64, chunk_size_bytes, next_byte_offset, total_bytes, file_sha256, status, created_at, updated_at) "
        "VALUES ('us-yt', 'j-yt', 'URICIPHER', 262144, 100, 100, ?, 'completed', ?, ?);",
        ("a" * 64, now, now),
    )
    conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION
    integ = db.integrity_check()
    assert integ.ok is True and integ.foreign_key_violations == 0
    with db.read_connection() as rconn:
        assert rconn.execute("SELECT auth_mode FROM publishing_connections WHERE id = 'cn-yt';").fetchone()[0] == "google_oauth_pkce"
        assert rconn.execute("SELECT status FROM publishing_jobs WHERE id = 'j-yt';").fetchone()[0] == "uploaded"
        assert rconn.execute("SELECT COUNT(*) FROM publishing_upload_sessions WHERE publishing_job_id = 'j-yt';").fetchone()[0] == 1
        assert rconn.execute("SELECT COUNT(*) FROM instagram_media_containers;").fetchone()[0] == 0
        assert rconn.execute("SELECT COUNT(*) FROM temporary_media_deliveries;").fetchone()[0] == 0


def test_migration_v10_to_v11_preserves_existing_rows(tmp_path: Path) -> None:
    """Seed a Phase 13 (v10) DB and verify v10 -> v11 additive publishing tables preserve rows."""
    from app.storage.database import MIGRATIONS

    db_path = tmp_path / "v10.sqlite3"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL;")
    for ver, _name, sql in MIGRATIONS[:10]:
        for stmt in sql.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)
        conn.execute(f"PRAGMA user_version = {ver};")
    conn.execute(
        "INSERT INTO clients (id, display_name, created_at, updated_at) "
        "VALUES ('client-v10', 'Existing P13 Client', '2026-12-29T00:00:00+00:00', '2026-12-29T00:00:00+00:00');"
    )
    conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION
    assert db.integrity_check().ok is True
    with db.read_connection() as rconn:
        assert rconn.execute("SELECT COUNT(*) FROM clients WHERE id = 'client-v10';").fetchone()[0] == 1
        assert rconn.execute("SELECT COUNT(*) FROM publishing_connections;").fetchone()[0] == 0
        assert rconn.execute("SELECT COUNT(*) FROM publishing_jobs;").fetchone()[0] == 0


def test_migration_v9_to_v10_preserves_existing_rows(tmp_path: Path) -> None:
    """Seed a Phase 11/12 (v9) DB and verify v9 -> v10 additive EDL columns preserve rows."""
    from app.storage.database import MIGRATIONS

    db_path = tmp_path / "v9.sqlite3"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL;")
    for ver, _name, sql in MIGRATIONS[:9]:
        for stmt in sql.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)
        conn.execute(f"PRAGMA user_version = {ver};")
    conn.execute(
        "INSERT INTO clients (id, display_name, created_at, updated_at) "
        "VALUES ('client-v9', 'Existing P12 Client', '2026-12-29T00:00:00+00:00', '2026-12-29T00:00:00+00:00');"
    )
    conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION
    assert db.integrity_check().ok is True
    with db.read_connection() as rconn:
        assert rconn.execute("SELECT COUNT(*) FROM clients WHERE id = 'client-v9';").fetchone()[0] == 1
        dcols = {str(r[1]) for r in rconn.execute("PRAGMA table_info(clip_edit_drafts);").fetchall()}
        scols = {str(r[1]) for r in rconn.execute("PRAGMA table_info(render_specs);").fetchall()}
    assert {"edl_version", "edl_json"} <= dcols
    assert {"edl_version", "edl_json"} <= scols


def test_migration_v8_to_v9_preserves_existing_rows(tmp_path: Path) -> None:
    """Seed a Phase 10 (v8) DB and verify v8 -> v9 upgrade preserves existing rows."""
    from app.storage.database import MIGRATIONS

    db_path = tmp_path / "v8.sqlite3"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL;")
    for ver, _name, sql in MIGRATIONS[:8]:
        for stmt in sql.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)
        conn.execute(f"PRAGMA user_version = {ver};")
    conn.execute(
        "INSERT INTO eval_datasets (id, dataset_key, version, name, created_at, updated_at) "
        "VALUES ('ds-v8', 'gaming_v8', 1, 'Existing P10 Dataset', '2026-12-29T00:00:00+00:00', '2026-12-29T00:00:00+00:00');"
    )
    conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION
    assert db.integrity_check().ok is True
    with db.read_connection() as rconn:
        assert rconn.execute("SELECT COUNT(*) FROM eval_datasets WHERE id = 'ds-v8';").fetchone()[0] == 1
        assert rconn.execute("SELECT COUNT(*) FROM visual_analysis_runs;").fetchone()[0] == 0
        assert rconn.execute("SELECT COUNT(*) FROM transcript_embeddings;").fetchone()[0] == 0


def test_migration_v7_to_v8_preserves_existing_rows(tmp_path: Path) -> None:
    """Seed a Phase 9 (v7) DB and verify v7 -> v8 upgrade preserves existing rows."""
    from app.storage.database import MIGRATIONS

    db_path = tmp_path / "v7.sqlite3"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL;")
    for ver, _name, sql in MIGRATIONS[:7]:
        for stmt in sql.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)
        conn.execute(f"PRAGMA user_version = {ver};")
    conn.execute(
        "INSERT INTO clients (id, display_name, created_at, updated_at) "
        "VALUES ('client-v7', 'Existing P9 Client', '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00');"
    )
    conn.execute(
        "INSERT INTO sources (id, source_type, source_identifier, original_ref_redacted, created_at, updated_at) "
        "VALUES ('src-v7', 'youtube_ref', 'dQw4w9WgXcQ', 'https://www.youtube.com/watch?v=dQw4w9WgXcQ', '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00');"
    )
    conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION
    assert db.integrity_check().ok is True
    with db.read_connection() as rconn:
        assert rconn.execute("SELECT COUNT(*) FROM clients WHERE id = 'client-v7';").fetchone()[0] == 1
        assert rconn.execute("SELECT COUNT(*) FROM sources WHERE id = 'src-v7';").fetchone()[0] == 1
        assert rconn.execute("SELECT COUNT(*) FROM eval_datasets;").fetchone()[0] == 0
        assert rconn.execute("SELECT COUNT(*) FROM model_registry_audit;").fetchone()[0] == 0


def test_migration_v6_to_v7_preserves_existing_rows(tmp_path: Path) -> None:
    """Seed a Phase 7 (v6) DB and verify v6 -> v7 upgrade preserves existing rows."""
    from app.storage.database import MIGRATIONS

    db_path = tmp_path / "v6.sqlite3"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL;")
    for ver, _name, sql in MIGRATIONS[:6]:
        for stmt in sql.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)
        conn.execute(f"PRAGMA user_version = {ver};")
    conn.execute(
        "INSERT INTO clients (id, display_name, created_at, updated_at) "
        "VALUES ('client-v6', 'Existing P7 Client', '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00');"
    )
    conn.execute(
        "INSERT INTO projects (id, client_id, name, created_at, updated_at) "
        "VALUES ('proj-v6', 'client-v6', 'Existing P7 Project', '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00');"
    )
    conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION
    assert db.integrity_check().ok is True
    with db.read_connection() as rconn:
        assert rconn.execute("SELECT COUNT(*) FROM clients WHERE id = 'client-v6';").fetchone()[0] == 1
        assert rconn.execute("SELECT COUNT(*) FROM projects WHERE id = 'proj-v6';").fetchone()[0] == 1
        assert rconn.execute("SELECT COUNT(*) FROM acquisition_sessions;").fetchone()[0] == 0
        assert rconn.execute("SELECT COUNT(*) FROM sources;").fetchone()[0] == 0


def test_migration_v5_to_v6_preserves_existing_rows(tmp_path: Path) -> None:
    """Seed a Phase 6 (v5) DB and verify v5 -> v6 upgrade preserves existing rows."""
    from app.storage.database import MIGRATIONS

    db_path = tmp_path / "v5.sqlite3"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL;")
    for ver, _name, sql in MIGRATIONS[:5]:
        for stmt in sql.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)
        conn.execute(f"PRAGMA user_version = {ver};")
    conn.execute(
        "INSERT INTO clients (id, display_name, created_at, updated_at) "
        "VALUES ('client-v5', 'Existing Client', '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00');"
    )
    conn.execute(
        "INSERT INTO projects (id, client_id, name, created_at, updated_at) "
        "VALUES ('proj-v5', 'client-v5', 'Existing Project', '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00');"
    )
    conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION
    assert db.integrity_check().ok is True
    with db.read_connection() as rconn:
        assert rconn.execute("SELECT COUNT(*) FROM clients WHERE id = 'client-v5';").fetchone()[0] == 1
        assert rconn.execute("SELECT COUNT(*) FROM projects WHERE id = 'proj-v5';").fetchone()[0] == 1
        assert rconn.execute("SELECT COUNT(*) FROM pipeline_runs;").fetchone()[0] == 0
        assert rconn.execute("SELECT COUNT(*) FROM project_processing_summaries;").fetchone()[0] == 0


def test_migration_v4_to_v5_preserves_existing_rows(tmp_path: Path) -> None:
    """Seed a Phase 5 (v4) DB and verify v4 -> v5 upgrade preserves existing rows."""
    from app.storage.database import MIGRATIONS

    db_path = tmp_path / "v4.sqlite3"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL;")
    for ver, _name, sql in MIGRATIONS[:4]:
        for stmt in sql.split(";"):
            s = stmt.strip()
            if s:
                conn.execute(s)
        conn.execute(f"PRAGMA user_version = {ver};")
    conn.execute(
        "INSERT INTO brand_profiles (id, brand_id, version, display_name, creator_handle, is_example, sha256, profile_json, created_at) "
        "VALUES ('b1@v1', 'b1', 1, 'Existing Brand', '@b1', 1, ?, '{}', '2026-12-28T00:00:00+00:00');",
        ("a" * 64,),
    )
    conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.integrity_check().ok is True
    with db.read_connection() as rconn:
        assert rconn.execute("SELECT COUNT(*) FROM brand_profiles WHERE id = 'b1@v1';").fetchone()[0] == 1
        assert rconn.execute("SELECT COUNT(*) FROM clients;").fetchone()[0] == 0
        assert rconn.execute("SELECT COUNT(*) FROM projects;").fetchone()[0] == 0


def test_migration_v3_to_v4_preserves_existing_rows(tmp_path: Path) -> None:
    """Seed a Phase 4 (v3) DB and verify v3 -> v4 upgrade preserves existing rows."""
    from app.storage.database import _MIGRATION_V1, _MIGRATION_V2, _MIGRATION_V3

    db_path = tmp_path / "legacy_v3.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(_MIGRATION_V1)
        conn.executescript(_MIGRATION_V2)
        conn.executescript(_MIGRATION_V3)
        conn.execute("PRAGMA user_version = 3;")
        conn.execute(
            """
            INSERT INTO media_assets (
                id, original_filename, managed_rel_path, file_size_bytes, sha256,
                container_format, duration_sec, width, height,
                frame_rate_num, frame_rate_den, frame_rate_raw, avg_frame_rate_raw,
                is_vfr_suspected, video_codec, pixel_format, video_stream_count,
                audio_stream_count, audio_streams_json, probe_status, created_at
            ) VALUES ('asset-v3', 'clip.mp4', 'media/originals/clip.mp4', 99, ?, 'mp4', 20.0, 1280, 720,
                      30, 1, '30/1', '30/1', 0, 'h264', 'yuv420p', 1, 1, '[]', 'valid', '2026-12-28T00:00:00+00:00');
            """,
            ("9" * 64,),
        )
        conn.commit()
    finally:
        conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION
    status = db.status()
    assert status.schema_version == SCHEMA_VERSION
    assert status.table_counts["media_assets"] == 1
    assert status.table_counts["render_specs"] == 0
    assert db.integrity_check().ok is True


def test_migration_v2_to_v3_preserves_existing_rows(tmp_path: Path) -> None:
    """Seed a Phase 3 (v2) DB and verify v2 -> v3 upgrade preserves media, jobs & transcripts."""
    from app.storage.database import _MIGRATION_V1, _MIGRATION_V2

    db_path = tmp_path / "legacy_v2.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(_MIGRATION_V1)
        conn.executescript(_MIGRATION_V2)
        conn.execute("PRAGMA user_version = 2;")
        conn.execute(
            """
            INSERT INTO media_assets (
                id, original_filename, managed_rel_path, file_size_bytes, sha256,
                container_format, duration_sec, width, height,
                frame_rate_num, frame_rate_den, frame_rate_raw, avg_frame_rate_raw,
                is_vfr_suspected, video_codec, pixel_format, video_stream_count,
                audio_stream_count, audio_streams_json, probe_status, created_at
            ) VALUES ('asset-v2', 'clip.mp4', 'media/originals/clip.mp4', 42, ?, 'mp4', 20.0, 640, 360,
                      30, 1, '30/1', '30/1', 0, 'h264', 'yuv420p', 1, 1, '[]', 'valid', '2026-12-28T00:00:00+00:00');
            """,
            ("e" * 64,),
        )
        conn.execute(
            """
            INSERT INTO transcriptions (
                id, media_asset_id, job_id, version, status, approved,
                audio_stream_index, audio_start_time_sec, source_duration_sec,
                detected_language, required_output_script, script_flags_json,
                validation_status, validation_issues_json,
                model_name, model_repo, model_revision, compute_device, compute_type,
                settings_fingerprint, processing_duration_sec, schema_version, created_at
            ) VALUES ('tx-v2', 'asset-v2', NULL, 1, 'completed', 0, 1, 0.0, 20.0, 'en', 'auto', '{}',
                      'ok', '[]', 'large-v3-turbo', 'mobiuslabsgmbh/faster-whisper-large-v3-turbo',
                      '0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf', 'cuda', 'int8_float16', 'fp', 2.0, 1,
                      '2026-12-28T00:00:00+00:00');
            """
        )
        conn.commit()
    finally:
        conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION
    status = db.status()
    assert status.schema_version == SCHEMA_VERSION
    assert status.table_counts["media_assets"] == 1
    assert status.table_counts["transcriptions"] == 1
    assert status.table_counts["detection_runs"] == 0
    assert status.table_counts["render_revisions"] == 0
    assert db.integrity_check().ok is True


def test_migration_v1_to_v2_preserves_existing_rows(tmp_path: Path) -> None:
    """Seed an exact Phase 2 (v1) DB and verify v1 -> v2 upgrade preserves rows cleanly."""
    from app.storage.database import _MIGRATION_V1

    db_path = tmp_path / "legacy_v1.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(_MIGRATION_V1)
        conn.execute("PRAGMA user_version = 1;")
        conn.execute(
            """
            INSERT INTO media_assets (
                id, original_filename, managed_rel_path, file_size_bytes, sha256,
                container_format, duration_sec, width, height,
                frame_rate_num, frame_rate_den, frame_rate_raw, avg_frame_rate_raw,
                is_vfr_suspected, video_codec, pixel_format, video_stream_count,
                audio_stream_count, audio_streams_json, probe_status, created_at
            ) VALUES ('asset-v1', 'old.mp4', 'media/originals/old.mp4', 42, ?, 'mp4', 5.0, 640, 360,
                      30, 1, '30/1', '30/1', 0, 'h264', 'yuv420p', 1, 1, '[]', 'valid', '2026-12-28T00:00:00+00:00');
            """,
            ("b" * 64,),
        )
        conn.execute(
            """
            INSERT INTO jobs (id, media_asset_id, job_type, status, progress, created_at, updated_at, retry_count, max_retry_count)
            VALUES ('job-v1', 'asset-v1', 'media_import', 'completed', 100.0, '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00', 0, 2);
            """
        )
        conn.commit()
    finally:
        conn.close()

    db = Database(db_path)
    assert db.initialize() == SCHEMA_VERSION
    assert db.initialize() == SCHEMA_VERSION  # idempotent
    status = db.status()
    assert status.schema_version == SCHEMA_VERSION
    assert status.table_counts["media_assets"] == 1
    assert status.table_counts["jobs"] == 1
    assert status.table_counts["transcriptions"] == 0
    assert status.table_counts["detection_runs"] == 0
    assert status.table_counts["render_revisions"] == 0
    assert db.integrity_check().ok is True


def test_foreign_keys_and_transaction_rollback(initialized_db: Database) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        with initialized_db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO job_events (job_id, timestamp, previous_state, next_state, event_type, metadata_json)
                VALUES ('nonexistent-job', '2026-12-28T00:00:00+00:00', NULL, 'queued', 'bad', '{}');
                """
            )

    # Multi-step rollback leaves zero partial rows.
    jid = str(uuid.uuid4())
    with pytest.raises(RuntimeError, match="forced"):
        with initialized_db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO jobs (id, media_asset_id, job_type, status, progress, created_at, updated_at, retry_count, max_retry_count)
                VALUES (?, NULL, 'media_import', 'queued', 0.0, '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00', 0, 2);
                """,
                (jid,),
            )
            raise RuntimeError("forced")

    with initialized_db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE id = ?;", (jid,)).fetchone()[0] == 0


def test_concurrent_reads_and_writes_under_wal(initialized_db: Database) -> None:
    errors: list[Exception] = []

    def writer(worker_idx: int) -> None:
        try:
            for i in range(10):
                with initialized_db.write_transaction() as conn:
                    conn.execute(
                        """
                        INSERT INTO jobs (id, media_asset_id, job_type, status, progress, created_at, updated_at, retry_count, max_retry_count)
                        VALUES (?, NULL, 'test', 'queued', ?, '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00', 0, 2);
                        """,
                        (f"{worker_idx}-{i}-{uuid.uuid4()}", float(i)),
                    )
        except Exception as exc:
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(15):
                with initialized_db.read_connection() as conn:
                    conn.execute("SELECT COUNT(*) FROM jobs;").fetchone()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(idx,)) for idx in range(3)]
    threads += [threading.Thread(target=reader) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    assert initialized_db.status().table_counts["jobs"] == 30
    assert initialized_db.integrity_check().ok is True


def test_online_backup_and_restore_consistency(initialized_db: Database, tmp_path: Path) -> None:
    with initialized_db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO jobs (id, media_asset_id, job_type, status, progress, created_at, updated_at, retry_count, max_retry_count)
            VALUES ('job-backup-1', NULL, 'media_import', 'queued', 0.0, '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00', 0, 2);
            """
        )

    backup_file = tmp_path / "backups" / "snap.sqlite3"
    result_path = initialized_db.backup_to(backup_file)
    assert result_path.is_file()

    restored = Database(result_path)
    assert restored.integrity_check().ok is True
    assert restored.status().table_counts["jobs"] == 1

    with pytest.raises(DatabaseError, match="differ"):
        initialized_db.backup_to(initialized_db.db_path)
