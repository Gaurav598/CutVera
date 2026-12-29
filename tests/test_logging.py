"""Tests for secret redaction, CRLF log-injection protection, and log rotation."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from app.config import AppConfig, LoggingSection, PathsSection
from app.logging_setup import (
    REDACTED,
    configure_logging,
    redact_text,
    redact_value,
    request_id_var,
    sanitize_single_line,
)


def test_redact_common_token_and_header_patterns() -> None:
    raw = (
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.supersecret.sig "
        "alt_auth=Basic dXNlcjpwYXNzMTIzNDU= "
        "google=AIzaSyDUMMY1234567890abcdef "
        "openai=sk-projDUMMY1234567890abcdef "
        "password='mySuperSecretPassword!'"
    )
    cleaned = redact_text(raw)
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert "supersecret" not in cleaned
    assert "dXNlcjpwYXNzMTIzNDU=" not in cleaned
    assert "AIzaSyDUMMY1234567890abcdef" not in cleaned
    assert "sk-projDUMMY1234567890abcdef" not in cleaned
    assert "mySuperSecretPassword!" not in cleaned
    assert "Bearer [REDACTED]" in cleaned
    assert "Basic [REDACTED]" in cleaned
    assert REDACTED in cleaned


def test_redact_env_secret_exact_value(monkeypatch: pytest.MonkeyPatch) -> None:
    canary = "ObsPassCanary987654"
    monkeypatch.setenv("OBS_PASSWORD", canary)
    cleaned = redact_text(f"connecting with {canary} failed")
    assert canary not in cleaned
    assert REDACTED in cleaned


def test_redact_structured_dict_keys() -> None:
    payload = {
        "user": "local",
        "api_key": "never-show-this",
        "nested": {"Authorization": "Bearer abcdefgh123456", "safe": 42},
    }
    redacted = redact_value(payload)
    assert redacted["user"] == "local"
    assert redacted["api_key"] == REDACTED
    assert redacted["nested"]["Authorization"] == REDACTED
    assert redacted["nested"]["safe"] == 42


def test_sanitize_prevents_multiline_and_ansi_log_forging() -> None:
    forged = "ok\n2026-12-28 | ERROR | forged entry\r\n\x1b[31mred\x1b[0m"
    clean = sanitize_single_line(forged)
    assert "\n" not in clean
    assert "\r" not in clean
    assert "\x1b" not in clean
    assert "\\n2026-12-28" in clean


def test_rotating_jsonl_file_output_and_correlation_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary = "SyntheticApiKeyValue12345"
    monkeypatch.setenv("GEMINI_API_KEY", canary)
    cfg = AppConfig(
        paths=PathsSection(data_dir=str(tmp_path / "data"), logs_dir=str(tmp_path / "data" / "logs")),
        logging=LoggingSection(
            level="INFO",
            json_file_enabled=True,
            log_filename="rotate.jsonl",
            max_bytes=65_536,
            backup_count=2,
        ),
    )
    logger = configure_logging(cfg, console=False)
    token = request_id_var.set("req-abc123")
    try:
        logger.info(
            "Diagnostic event\nFORGED_LINE with %s",
            canary,
            extra={"password": "secret-field", "note": "hello\nworld"},
        )
    finally:
        request_id_var.reset(token)
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()

    log_file = tmp_path / "data" / "logs" / "rotate.jsonl"
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["request_id"] == "req-abc123"
    assert canary not in lines[0]
    assert "secret-field" not in lines[0]
    assert record["extra"]["password"] == REDACTED
    assert "\n" not in record["message"]
