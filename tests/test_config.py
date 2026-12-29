"""Tests for typed TOML configuration validation and safe path containment."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import AppConfig, ConfigError, ensure_runtime_dirs, load_config


def test_load_example_config_is_valid() -> None:
    example = Path(__file__).resolve().parent.parent / "config.example.toml"
    cfg = load_config(example)
    assert cfg.server.host == "127.0.0.1"
    assert cfg.server.port == 8770
    assert cfg.limits.max_concurrent_jobs == 1
    assert cfg.cache.max_bytes == 268_435_456


def test_missing_config_raises_clear_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "does_not_exist.toml")


def test_invalid_toml_raises_config_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[server\nhost = 123", encoding="utf-8")
    with pytest.raises(ConfigError, match="Failed to parse"):
        load_config(bad)


def test_unknown_config_key_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "extra.toml"
    bad.write_text('[server]\nhost = "127.0.0.1"\nunexpected_flag = true\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="validation failed"):
        load_config(bad)


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "::", "*", "192.168.1.10", "example.com"])
def test_non_loopback_host_rejected(bad_host: str) -> None:
    with pytest.raises(ValidationError, match="loopback-only"):
        AppConfig.model_validate({"server": {"host": bad_host}})


def test_ipv6_loopback_allowed() -> None:
    cfg = AppConfig.model_validate({"server": {"host": "::1", "port": 8775}})
    assert cfg.server.host == "::1"
    assert "http://[::1]:8775" in cfg.allowed_origin_values()


@pytest.mark.parametrize("bad_origin", ["*", "http://evil.example", "http://127.0.0.1:5173/path"])
def test_invalid_allowed_origin_rejected(bad_origin: str) -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"server": {"allowed_origins": [bad_origin]}})


def test_relative_ffmpeg_path_rejected() -> None:
    with pytest.raises(ValidationError, match="absolute"):
        AppConfig.model_validate({"ffmpeg": {"ffmpeg_path": "bin/ffmpeg.exe"}})


def test_disk_thresholds_must_be_ordered() -> None:
    with pytest.raises(ValidationError, match="strictly less"):
        AppConfig.model_validate({"limits": {"disk_warn_gb": 10.0, "disk_fail_gb": 10.0}})


def test_log_filename_traversal_rejected() -> None:
    with pytest.raises(ValidationError, match="bare filename"):
        AppConfig.model_validate({"logging": {"log_filename": "../escape.log"}})


def test_db_filename_traversal_rejected() -> None:
    with pytest.raises(ValidationError, match="bare filename"):
        AppConfig.model_validate({"paths": {"database_filename": "../evil.sqlite3"}})


def test_cache_entry_must_not_exceed_max_bytes() -> None:
    with pytest.raises(ValidationError, match="must not exceed"):
        AppConfig.model_validate({"cache": {"max_bytes": 65_536, "max_entry_bytes": 131_072}})


def test_non_loopback_ollama_url_rejected() -> None:
    with pytest.raises(ValidationError, match="loopback only"):
        AppConfig.model_validate({"optional_ai": {"ollama_base_url": "http://10.0.0.5:11434"}})


def test_relative_paths_resolve_against_base_dir(tmp_path: Path) -> None:
    cfg = AppConfig()
    dirs = ensure_runtime_dirs(cfg, base_dir=tmp_path)
    assert dirs["data_dir"] == (tmp_path / "data").resolve()
    assert dirs["database_dir"] == (tmp_path / "data" / "database").resolve()
    assert dirs["media_originals_dir"] == (tmp_path / "data" / "media" / "originals").resolve()
    assert dirs["analysis_cache_dir"] == (tmp_path / "data" / "cache" / "analysis").resolve()
    assert dirs["temp_dir"] == (tmp_path / "data" / "temp").resolve()
    assert dirs["logs_dir"] == (tmp_path / "data" / "logs").resolve()
    assert cfg.resolved_database_path(tmp_path) == (
        tmp_path / "data" / "database" / "autoclipper.sqlite3"
    ).resolve()


def test_runtime_subdir_escaping_data_dir_rejected(tmp_path: Path) -> None:
    cfg = AppConfig.model_validate({"paths": {"data_dir": "data", "temp_dir": "outside_temp"}})
    with pytest.raises(ConfigError, match="escapes data_dir"):
        cfg.resolved_temp_dir(tmp_path)


def test_utf8_bom_config_loads_cleanly(tmp_path: Path) -> None:
    bom_cfg = tmp_path / "bom.toml"
    bom_cfg.write_bytes(b'\xef\xbb\xbf[server]\nhost = "127.0.0.1"\nport = 8770\n')
    cfg = load_config(bom_cfg)
    assert cfg.server.port == 8770


def test_phase3_transcription_vad_pause_validation(tmp_path: Path) -> None:
    cfg = AppConfig()
    assert cfg.transcription.default_model == "large-v3-turbo"
    assert cfg.transcription.unload_after_job is True
    assert cfg.pause.min_pause_sec == 0.25
    assert cfg.resolved_whisper_models_dir(tmp_path) == (tmp_path / "data" / "models" / "whisper").resolve()
    assert cfg.resolved_vad_model_path(tmp_path) == (
        tmp_path / "data" / "models" / "vad" / "silero_vad_v5.onnx"
    ).resolve()

    with pytest.raises(ValidationError, match="strictly less"):
        AppConfig.model_validate({"vad": {"threshold": 0.5, "neg_threshold": 0.5}})

    with pytest.raises(ValidationError, match="strictly less"):
        AppConfig.model_validate({"transcription": {"chunk_duration_sec": 60.0, "chunk_overlap_sec": 30.0}})

    bad_models = AppConfig.model_validate({"paths": {"data_dir": "data", "models_dir": "outside_models"}})
    with pytest.raises(ConfigError, match="escapes data_dir"):
        bad_models.resolved_models_dir(tmp_path)

    with pytest.raises(ValidationError, match="bare filename"):
        AppConfig.model_validate({"vad": {"model_filename": "../evil.onnx"}})


def test_phase4_detection_scoring_advisory_and_pause_defaults() -> None:
    cfg = AppConfig()
    assert cfg.pause.max_snap_sec == 0.5
    assert cfg.detection.track_is_mic_only is False
    assert cfg.advisory.enabled is False
    assert cfg.advisory.provider == "disabled"
    assert cfg.advisory.keep_alive == "0"

    with pytest.raises(ValidationError, match="sum to 1.0"):
        AppConfig.model_validate({"scoring": {"weights": {"event_significance": 0.9}}})

    with pytest.raises(ValidationError, match="weak < moderate < strong < excellent"):
        AppConfig.model_validate({"scoring": {"thresholds": {"weak": 60.0, "moderate": 50.0}}})

    with pytest.raises(ValidationError, match="loopback only"):
        AppConfig.model_validate({"advisory": {"ollama_base_url": "https://api.example.com"}})

    with pytest.raises(ValidationError, match="must not exceed"):
        AppConfig.model_validate({"detection": {"audio_window_sec": 0.25, "audio_hop_sec": 0.5}})
