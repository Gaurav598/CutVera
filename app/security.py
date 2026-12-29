"""Loopback Host/Origin/CSRF validation, request-size limiting, and strict CSP headers."""

from __future__ import annotations

import logging
import re
import secrets
import uuid

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import AppConfig
from app.logging_setup import request_id_var

logger = logging.getLogger("autoclipper.security")

_API_CSP = b"default-src 'none'; frame-ancestors 'none'"
_SPA_CSP = (
    b"default-src 'self'; "
    b"script-src 'self'; "
    b"style-src 'self' 'unsafe-inline'; "
    b"img-src 'self' data: blob:; "
    b"media-src 'self' blob:; "
    b"font-src 'self'; "
    b"connect-src 'self'; "
    b"object-src 'none'; "
    b"base-uri 'self'; "
    b"form-action 'self'; "
    b"frame-ancestors 'none'"
)
_BASE_SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
)
_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_CHUNK_UPLOAD_RE = re.compile(r"^/api/uploads/[0-9a-fA-F-]{36}/chunks/\d+$")


def _get_header(scope: Scope, name: bytes) -> str | None:
    target = name.lower()
    for key, value in scope.get("headers", ()):
        if key.lower() == target:
            return value.decode("latin-1").strip()
    return None


def _get_cookie(scope: Scope, cookie_name: str) -> str | None:
    raw = _get_header(scope, b"cookie")
    if not raw:
        return None
    for part in raw.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip() == cookie_name:
            return v.strip()
    return None


class LoopbackSecurityMiddleware:
    """ASGI middleware enforcing loopback Host/Origin, CSRF, body caps, req IDs, and CSP."""

    def __init__(
        self,
        app: ASGIApp,
        config: AppConfig,
        *,
        csrf_token: str | None = None,
        allow_testserver: bool = False,
    ) -> None:
        self.app = app
        self.allowed_hosts = set(config.allowed_host_header_values())
        if allow_testserver:
            self.allowed_hosts.add("testserver")
        self.allowed_origins = set(config.allowed_origin_values())
        if allow_testserver:
            self.allowed_origins.add("http://testserver")
        self.max_request_bytes = config.server.max_request_bytes
        self.max_chunk_bytes = config.upload.chunk_size_bytes + 65_536
        self.csrf_token = csrf_token or secrets.token_urlsafe(32)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        req_id = uuid.uuid4().hex[:12]
        token = request_id_var.set(req_id)
        path = str(scope.get("path", ""))
        method = str(scope.get("method", "GET")).upper()
        is_api = path.startswith("/api/")

        try:
            host = _get_header(scope, b"host")
            if not host or host.lower() not in {h.lower() for h in self.allowed_hosts}:
                logger.warning("Rejected request with disallowed Host header", extra={"host": host or ""})
                await self._send_error(
                    scope, send, status_code=400, error="invalid_host",
                    message="Host header is not permitted for loopback-only service.", req_id=req_id,
                )
                return

            origin = _get_header(scope, b"origin")
            if origin is not None:
                normalized_origin = origin.rstrip("/")
                if normalized_origin not in self.allowed_origins:
                    logger.warning("Rejected request with disallowed Origin header", extra={"origin": normalized_origin})
                    await self._send_error(
                        scope, send, status_code=403, error="invalid_origin",
                        message="Origin header is not permitted for loopback-only service.", req_id=req_id,
                    )
                    return

            # Enforce CSRF token on browser-originated state-changing requests.
            sec_fetch_site = _get_header(scope, b"sec-fetch-site")
            csrf_cookie = _get_cookie(scope, "ac_csrf")
            if method in _STATE_CHANGING_METHODS and (
                origin is not None or sec_fetch_site is not None or csrf_cookie is not None
            ):
                supplied_csrf = _get_header(scope, b"x-cutvera-csrf") or ""
                if not supplied_csrf or not secrets.compare_digest(supplied_csrf, self.csrf_token):
                    logger.warning("Rejected mutating request with missing/invalid CSRF token")
                    await self._send_error(
                        scope, send, status_code=403, error="csrf_failed",
                        message="Missing or invalid CSRF protection token.", req_id=req_id,
                    )
                    return

            # Allow bounded streaming chunks only on the dedicated upload chunk route.
            is_chunk_put = method == "PUT" and bool(_CHUNK_UPLOAD_RE.fullmatch(path))
            limit = self.max_chunk_bytes if is_chunk_put else self.max_request_bytes

            content_length_raw = _get_header(scope, b"content-length")
            if content_length_raw is not None:
                try:
                    content_length = int(content_length_raw)
                except ValueError:
                    await self._send_error(
                        scope, send, status_code=400, error="invalid_content_length",
                        message="Malformed Content-Length header.", req_id=req_id,
                    )
                    return
                if content_length < 0 or content_length > limit:
                    await self._send_error(
                        scope, send, status_code=413, error="payload_too_large",
                        message="Request body exceeds configured maximum size.", req_id=req_id,
                    )
                    return

            bytes_seen = 0

            async def bounded_receive() -> Message:
                nonlocal bytes_seen
                message = await receive()
                if message["type"] == "http.request":
                    body = message.get("body", b"")
                    bytes_seen += len(body)
                    if bytes_seen > limit:
                        raise _BodyTooLargeError()
                return message

            async def send_with_headers(message: Message) -> None:
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", ()))
                    existing_keys = {k.lower() for k, _ in headers}
                    for k, v in _BASE_SECURITY_HEADERS:
                        if k not in existing_keys:
                            headers.append((k, v))
                    if b"cache-control" not in existing_keys and is_api:
                        headers.append((b"cache-control", b"no-store"))
                    csp = _API_CSP if is_api else _SPA_CSP
                    if b"content-security-policy" not in existing_keys:
                        headers.append((b"content-security-policy", csp))
                    headers.append((b"x-request-id", req_id.encode("ascii")))
                    message = dict(message, headers=headers)
                await send(message)

            try:
                await self.app(scope, bounded_receive, send_with_headers)
            except _BodyTooLargeError:
                await self._send_error(
                    scope, send, status_code=413, error="payload_too_large",
                    message="Request body exceeds configured maximum size.", req_id=req_id,
                )
        finally:
            request_id_var.reset(token)

    @staticmethod
    async def _send_error(
        scope: Scope,
        send: Send,
        *,
        status_code: int,
        error: str,
        message: str,
        req_id: str,
    ) -> None:
        response = JSONResponse(
            status_code=status_code,
            content={"error": error, "message": message, "request_id": req_id},
        )
        for key, value in _BASE_SECURITY_HEADERS:
            response.headers[key.decode("ascii")] = value.decode("ascii")
        response.headers["cache-control"] = "no-store"
        response.headers["content-security-policy"] = _API_CSP.decode("ascii")
        response.headers["x-request-id"] = req_id
        await response(scope, _noop_receive, send)


class _BodyTooLargeError(Exception):
    """Internal control-flow signal raised when streamed body exceeds cap."""


async def _noop_receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


def register_exception_handlers(app: ASGIApp) -> None:
    """Attach safe exception handlers that never leak tracebacks, paths, or secrets."""
    from fastapi import FastAPI, HTTPException
    from fastapi.exceptions import RequestValidationError

    assert isinstance(app, FastAPI)

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        req_id = request_id_var.get("-")
        detail = exc.detail if isinstance(exc.detail, str) else "Request rejected."
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": f"http_{exc.status_code}", "message": detail, "request_id": req_id},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        req_id = request_id_var.get("-")
        return JSONResponse(
            status_code=422,
            content={
                "error": "validation_error",
                "message": "Invalid request parameters.",
                "request_id": req_id,
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        req_id = request_id_var.get("-")
        logger.error("Unhandled API exception", exc_info=exc)
        return JSONResponse(
            status_code=500,
            content={
                "error": "internal_error",
                "message": "An unexpected internal error occurred.",
                "request_id": req_id,
            },
        )
