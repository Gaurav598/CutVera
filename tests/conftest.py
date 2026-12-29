"""Shared pytest fixtures for Phase 1 & Phase 2 tests (temp dirs, synthetic data, no cloud)."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import (
    AppConfig,
    CacheSection,
    DatabaseSection,
    DEFAULT_CONFIG_PATH,
    FFmpegSection,
    LoggingSection,
    PathsSection,
    ServerSection,
    load_config,
)
from app.storage.database import Database


@pytest.fixture
def temp_app_dir(tmp_path: Path) -> Path:
    return tmp_path / "autoclipper_test"


@pytest.fixture
def sample_config(temp_app_dir: Path) -> AppConfig:
    data = temp_app_dir / "data"
    return AppConfig(
        server=ServerSection(host="127.0.0.1", port=8770, max_request_bytes=4096),
        paths=PathsSection(
            data_dir=str(data),
            database_dir=str(data / "database"),
            database_filename="test.sqlite3",
            media_originals_dir=str(data / "media" / "originals"),
            analysis_cache_dir=str(data / "cache" / "analysis"),
            temp_dir=str(data / "temp"),
            logs_dir=str(data / "logs"),
            exports_dir=str(data / "exports"),
            raw_dir=str(data / "raw"),
            renders_dir=str(data / "renders"),
            proxies_dir=str(data / "proxies"),
            cache_dir=str(data / "cache"),
        ),
        database=DatabaseSection(busy_timeout_ms=5000, synchronous="NORMAL"),
        cache=CacheSection(enabled=True, max_bytes=65_536, max_entry_bytes=32_768, retention_days=30),
        ffmpeg=FFmpegSection(ffmpeg_path="", ffprobe_path="", enable_nvenc_probe=False),
        logging=LoggingSection(level="DEBUG", json_file_enabled=True, log_filename="test.jsonl"),
    )


@pytest.fixture
def initialized_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "db" / "autoclipper.sqlite3", busy_timeout_ms=5000, synchronous="NORMAL")
    db.initialize()
    return db


@pytest.fixture
def real_ffmpeg_paths() -> tuple[str, str]:
    cfg = load_config(DEFAULT_CONFIG_PATH)
    return cfg.ffmpeg.ffmpeg_path, cfg.ffmpeg.ffprobe_path
