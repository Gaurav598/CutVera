"""Structured rotating logging with secret redaction and log-injection protection."""

from __future__ import annotations

import contextvars
import json
import logging
import logging.handlers
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import AppConfig

REDACTED = "[REDACTED]"
MAX_LOG_STRING_LEN = 2048
MAX_LOG_DEPTH = 6

# Correlation ID for HTTP requests and future jobs.
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

# Environment variable name hints that may hold secrets.
_SECRET_ENV_NAME_RE = re.compile(
    r"(API[_-]?KEY|SECRET|PASSWORD|PASSWD|TOKEN|PRIVATE[_-]?KEY|CREDENTIAL|COOKIE|AUTH)",
    re.IGNORECASE,
)

# Dictionary keys whose values must always be masked.
_SENSITIVE_KEY_RE = re.compile(
    r"^(authorization|cookie|set-cookie|x-api-key|x-csrf-token|api[_-]?key|"
    r"password|passwd|obs[_-]?password|secret|client[_-]?secret|"
    r"access[_-]?token|refresh[_-]?token|id[_-]?token|token|private[_-]?key|"
    r"credential|credentials)$",
    re.IGNORECASE,
)

# Common credential/token formats inside arbitrary strings.
_SECRET_VALUE_PATTERNS = (
    re.compile(r"\bAIza[0-9A-Za-z_\-]{16,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE),
    re.compile(r"\bBasic\s+[A-Za-z0-9+/=]{8,}", re.IGNORECASE),
    re.compile(
        r"(?i)\b(api[_-]?key|password|passwd|client[_-]?secret|access[_-]?token|"
        r"refresh[_-]?token|secret|authorization|x-api-key)\b"
        r"(\s*[:=]\s*)(['\"]?)([^\s'\",;}\]]{4,})\3"
    ),
)

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_STANDARD_RECORD_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)


def collect_secret_values(extra_secrets: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Collect active secret values from environment (never returned or logged directly)."""
    values: list[str] = []
    for key, val in os.environ.items():
        if val and len(val) >= 6 and _SECRET_ENV_NAME_RE.search(key):
            values.append(val)
    for item in extra_secrets:
        if item and len(item) >= 4:
            values.append(item)
    # Longest first prevents partial prefix masking.
    return tuple(sorted(set(values), key=len, reverse=True))


def sanitize_single_line(text: str) -> str:
    """Prevent multiline or ANSI control-sequence log forging in console output."""
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    cleaned = cleaned.replace("\r\n", "\\n").replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)
    return cleaned


def _bound_string(text: str) -> str:
    if len(text) > MAX_LOG_STRING_LEN:
        return text[:MAX_LOG_STRING_LEN] + "...[truncated]"
    return text


def redact_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Redact known env secrets and common credential/header patterns from a string."""
    result = str(text)
    for secret in collect_secret_values(extra_secrets):
        if secret in result:
            result = result.replace(secret, REDACTED)

    # Redact token-prefix and Authorization scheme values FIRST so
    # `Authorization: Bearer <token>` never masks only the word "Bearer".
    for pattern in _SECRET_VALUE_PATTERNS[:-1]:
        if pattern.pattern.startswith(r"\bBearer"):
            result = pattern.sub(f"Bearer {REDACTED}", result)
        elif pattern.pattern.startswith(r"\bBasic"):
            result = pattern.sub(f"Basic {REDACTED}", result)
        else:
            result = pattern.sub(REDACTED, result)

    # Then handle key=value / key: value preserving the key name.
    kv_pattern = _SECRET_VALUE_PATTERNS[-1]

    def _mask_kv(match: re.Match[str]) -> str:
        val = match.group(4)
        if val.lower() in {"bearer", "basic"}:
            return match.group(0)
        return f"{match.group(1)}{match.group(2)}{REDACTED}"

    result = kv_pattern.sub(_mask_kv, result)

    # Redact signed URL query parameters (HLS/CDN/S3/GCS tokens).
    result = re.sub(
        r"(?i)([?&](?:token|sig|signature|x-amz-signature|x-amz-credential|"
        r"x-amz-security-token|x-goog-signature|x-goog-credential|hdnts|hdnea|"
        r"expires|policy|key-pair-id|api[_-]?key|key|auth|secret|password|"
        r"passwd|pass|session)=)([^&\s'\"<>]+)",
        rf"\1{REDACTED}",
        result,
    )

    # Redact temporary Instagram media-staging bearer path tokens.
    result = re.sub(
        r"(/api/publishing/media-staging/)([A-Za-z0-9_\-]{12,})",
        rf"\1{REDACTED}",
        result,
    )

    return _bound_string(result)


def redact_value(value: Any, extra_secrets: tuple[str, ...] = (), _depth: int = 0) -> Any:
    """Recursively redact sensitive keys/values inside structured log payloads."""
    if _depth >= MAX_LOG_DEPTH:
        return "[max_depth]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return sanitize_single_line(redact_text(value, extra_secrets))
    if isinstance(value, Path):
        return sanitize_single_line(redact_text(str(value), extra_secrets))
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in list(value.items())[:50]:
            key_str = sanitize_single_line(redact_text(str(k), extra_secrets))
            if _SENSITIVE_KEY_RE.match(key_str):
                sanitized[key_str] = REDACTED
            else:
                sanitized[key_str] = redact_value(v, extra_secrets, _depth + 1)
        return sanitized
    if isinstance(value, (list, tuple, set)):
        return [redact_value(item, extra_secrets, _depth + 1) for item in list(value)[:50]]
    return sanitize_single_line(redact_text(repr(value), extra_secrets))


class JsonLogFormatter(logging.Formatter):
    """Structured single-line JSONL formatter with mandatory secret redaction."""

    def __init__(self, extra_secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._extra_secrets = extra_secrets

    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat()
        raw_message = record.getMessage()
        payload: dict[str, Any] = {
            "timestamp": timestamp,
            "level": record.levelname,
            "logger": record.name,
            "request_id": request_id_var.get("-"),
            "message": sanitize_single_line(redact_text(raw_message, self._extra_secrets)),
        }
        extras = {
            k: v
            for k, v in record.__dict__.items()
            if k not in _STANDARD_RECORD_ATTRS and not k.startswith("_")
        }
        if extras:
            payload["extra"] = redact_value(extras, self._extra_secrets)
        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
            payload["exception"] = sanitize_single_line(redact_text(exc_text, self._extra_secrets))
        return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


class ConsoleLogFormatter(logging.Formatter):
    """Compact single-line development console formatter with redaction."""

    def __init__(self, extra_secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._extra_secrets = extra_secrets

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        req_id = request_id_var.get("-")
        msg = sanitize_single_line(redact_text(record.getMessage(), self._extra_secrets))
        line = f"{ts} | {record.levelname:<7} | req={req_id} | {record.name} | {msg}"
        if record.exc_info:
            exc_text = sanitize_single_line(
                redact_text(self.formatException(record.exc_info), self._extra_secrets)
            )
            line = f"{line} | exc={exc_text}"
        return line


def configure_logging(
    config: AppConfig,
    base_dir: Path | None = None,
    *,
    console: bool = True,
    extra_secrets: tuple[str, ...] = (),
) -> logging.Logger:
    """Configure the `autoclipper` logger hierarchy with rotating JSONL + console handlers."""
    logger = logging.getLogger("autoclipper")
    logger.setLevel(getattr(logging, config.logging.level, logging.INFO))
    logger.propagate = False

    # Close existing handlers cleanly to prevent leaked file handles on Windows.
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    if config.logging.json_file_enabled:
        log_path = config.resolved_log_file(base_dir)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            filename=str(log_path),
            maxBytes=config.logging.max_bytes,
            backupCount=config.logging.backup_count,
            encoding="utf-8",
            delay=True,
        )
        file_handler.setFormatter(JsonLogFormatter(extra_secrets=extra_secrets))
        logger.addHandler(file_handler)

    if console:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(ConsoleLogFormatter(extra_secrets=extra_secrets))
        logger.addHandler(console_handler)

    return logger
