"""Secure temporary media delivery abstraction for Meta Instagram Reels ingestion.

Why this exists:
- Meta's Reels API requires a publicly reachable HTTPS `video_url`; a local path like
  `D:\\Auto Clipper\\...\\clip.mp4` cannot be fetched by Meta servers.
- CutVera NEVER binds a public unauthenticated file server to 0.0.0.0, NEVER opens router
  port forwards, and NEVER exposes the full Media Library.

Supported modes (zero extra dependencies):
1. `disabled` (default): fails closed with `MEDIA_DELIVERY_NOT_CONFIGURED`.
2. `signed_https_origin`: operator-controlled HTTPS reverse proxy/tunnel routing ONLY
   `/api/publishing/media-staging/<256-bit-token>` to CutVera's loopback server.
   Only the SHA-256 hash of the token is stored in SQLite; GET/HEAD only + Range support.
3. `s3_compatible`: zero-dep AWS SigV4 PUT/presigned-GET/DELETE for user-configured object
   storage (Cloudflare R2, Backblaze B2, MinIO, AWS S3, Wasabi, etc.).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from app.config import AppConfig
from app.logging_setup import REDACTED
from app.publishing.schemas import PublishingProviderError
from app.storage.database import Database
from app.storage.paths import UnsafePathError, ensure_safe_contained_path


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _stream_sha256(path: Path, *, chunk_size: int = 1_048_576, cancel_event: threading.Event | None = None) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise PublishingProviderError("upload_cancelled", "Media delivery cancelled during SHA-256 check.")
            buf = fh.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _iter_file_chunks(
    path: Path,
    *,
    chunk_size: int = 1_048_576,
    cancel_event: threading.Event | None = None,
) -> Iterator[bytes]:
    """Bounded-memory generator yielding fixed-size file chunks (never calls read_bytes())."""
    with path.open("rb") as fh:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise PublishingProviderError("upload_cancelled", "Streaming upload cancelled by operator.")
            buf = fh.read(chunk_size)
            if not buf:
                break
            yield buf


@dataclass(frozen=True)
class StagedMediaDelivery:
    delivery_id: str
    delivery_mode: str
    public_url: str
    public_url_redacted: str
    expires_at_iso: str
    file_sha256: str
    file_size_bytes: int
    mime_type: str
    remote_object_key: str | None = None


class TemporaryMediaDeliveryProvider(ABC):
    mode: str

    @abstractmethod
    def is_configured(self) -> bool: ...

    @abstractmethod
    def get_diagnostics(self) -> dict[str, Any]: ...

    @abstractmethod
    def stage_media(
        self,
        *,
        publishing_job_id: str | None,
        media_asset_id: str,
        file_path: Path,
        local_rel_path: str,
        file_sha256: str,
        mime_type: str,
        ttl_sec: int,
    ) -> StagedMediaDelivery: ...

    @abstractmethod
    def cleanup(self, delivery_id: str) -> bool: ...


def _record_delivery_row(
    db: Database,
    *,
    delivery_id: str,
    publishing_job_id: str | None,
    media_asset_id: str,
    delivery_mode: str,
    local_rel_path: str,
    file_sha256: str,
    file_size_bytes: int,
    mime_type: str,
    signed_token_hash: str | None,
    remote_object_key: str | None,
    public_url_redacted: str,
    expires_at_iso: str,
) -> None:
    now = _utc_now().isoformat()
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO temporary_media_deliveries (
                id, publishing_job_id, media_asset_id, provider, delivery_mode,
                local_rel_path, file_sha256, file_size_bytes, mime_type,
                signed_token_hash, remote_object_key, public_url_redacted,
                status, expires_at, access_count, created_at
            ) VALUES (?, ?, ?, 'instagram', ?, ?, ?, ?, ?, ?, ?, ?, 'staged', ?, 0, ?);
            """,
            (
                delivery_id, publishing_job_id, media_asset_id, delivery_mode,
                local_rel_path, file_sha256, int(file_size_bytes), mime_type,
                signed_token_hash, remote_object_key, public_url_redacted,
                expires_at_iso, now,
            ),
        )


def _mark_delivery_status(db: Database, delivery_id: str, status: str, *, error: str | None = None) -> None:
    now = _utc_now().isoformat()
    cleaned_at = now if status in {"cleaned", "expired"} else None
    with db.write_transaction() as conn:
        conn.execute(
            """
            UPDATE temporary_media_deliveries
            SET status = ?, last_error = ?, cleaned_at = COALESCE(?, cleaned_at)
            WHERE id = ?;
            """,
            (status, error[:300] if error else None, cleaned_at, delivery_id),
        )


class DisabledMediaDeliveryProvider(TemporaryMediaDeliveryProvider):
    """Fail-closed default when operator has not configured public temporary media hosting."""

    mode = "disabled"

    def is_configured(self) -> bool:
        return False

    def get_diagnostics(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "configured": False,
            "status": "MEDIA_DELIVERY_NOT_CONFIGURED",
            "detail": (
                "Meta's Reels API requires a publicly reachable HTTPS video_url. "
                "Configure either signed_https_origin (INSTAGRAM_MEDIA_ORIGIN_BASE_URL) or "
                "s3_compatible object storage (INSTAGRAM_S3_*) in config.toml and .env."
            ),
            "exposes_local_filesystem": False,
        }

    def stage_media(self, **kwargs: Any) -> StagedMediaDelivery:
        raise PublishingProviderError(
            "MEDIA_DELIVERY_NOT_CONFIGURED",
            "Temporary HTTPS media delivery is not configured for Instagram Reels publishing.",
            retryable=False,
            recommended_action=(
                "Configure media_delivery_mode='signed_https_origin' or 's3_compatible' in config.toml "
                "and .env. See docs/INSTAGRAM_PUBLISHING_SETUP.md."
            ),
        )

    def cleanup(self, delivery_id: str) -> bool:
        return True


class SignedHttpsOriginDeliveryProvider(TemporaryMediaDeliveryProvider):
    """Serves a single staged asset via `/api/publishing/media-staging/<token>` behind user's HTTPS proxy."""

    mode = "signed_https_origin"

    def __init__(
        self,
        *,
        db: Database,
        data_dir: Path,
        origin_base_url: str,
        max_staged_bytes: int,
        allow_loopback_http_for_test: bool = False,
    ) -> None:
        self.db = db
        self.data_dir = data_dir.resolve()
        self.origin_base_url = origin_base_url.strip().rstrip("/")
        self.max_staged_bytes = int(max_staged_bytes)
        self.allow_loopback_http_for_test = allow_loopback_http_for_test

    def _validate_origin(self) -> tuple[bool, str]:
        if not self.origin_base_url:
            return False, "INSTAGRAM_MEDIA_ORIGIN_BASE_URL is empty."
        parsed = urlparse(self.origin_base_url)
        if not parsed.hostname:
            return False, "INSTAGRAM_MEDIA_ORIGIN_BASE_URL must include a hostname."
        if parsed.scheme == "https":
            return True, "ok"
        if self.allow_loopback_http_for_test and parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}:
            return True, "loopback_test"
        return False, "INSTAGRAM_MEDIA_ORIGIN_BASE_URL must use https:// (never expose plain HTTP publicly)."

    def is_configured(self) -> bool:
        ok, _ = self._validate_origin()
        return ok

    def get_diagnostics(self) -> dict[str, Any]:
        ok, reason = self._validate_origin()
        return {
            "mode": self.mode,
            "configured": ok,
            "status": "READY" if ok else "INVALID_CONFIGURATION",
            "detail": (
                f"Stages single approved file behind {self.origin_base_url}/api/publishing/media-staging/[REDACTED] (GET/HEAD + Range only)."
                if ok
                else reason
            ),
            "max_staged_bytes": self.max_staged_bytes,
            "exposes_local_filesystem": False,
            "binds_public_interface": False,
        }

    def stage_media(
        self,
        *,
        publishing_job_id: str | None,
        media_asset_id: str,
        file_path: Path,
        local_rel_path: str,
        file_sha256: str,
        mime_type: str,
        ttl_sec: int,
    ) -> StagedMediaDelivery:
        ok, reason = self._validate_origin()
        if not ok:
            raise PublishingProviderError("MEDIA_DELIVERY_NOT_CONFIGURED", reason)
        if not file_path.is_file() or file_path.name.endswith(".part"):
            raise PublishingProviderError("media_not_finalized", "Refusing to stage missing or .part file.")
        try:
            contained = ensure_safe_contained_path(file_path, self.data_dir, label="staged media")
        except UnsafePathError as exc:
            raise PublishingProviderError("unsafe_media_path", "Refusing to stage file outside managed data directory.") from exc
        size = contained.stat().st_size
        if size <= 0 or size > self.max_staged_bytes:
            raise PublishingProviderError(
                "staged_size_limit",
                f"File size ({size} bytes) exceeds configured staging limit ({self.max_staged_bytes} bytes).",
            )
        if mime_type not in {"video/mp4", "video/quicktime"}:
            raise PublishingProviderError("unsupported_mime", f"Unsupported Reels MIME type: {mime_type}")

        token = secrets.token_urlsafe(32)
        token_hash = _hash_token(token)
        did = str(uuid.uuid4())
        exp_iso = (datetime.now(timezone.utc) + timedelta(seconds=max(120, int(ttl_sec)))).isoformat()
        pub_url = f"{self.origin_base_url}/api/publishing/media-staging/{token}"
        redacted_url = f"{self.origin_base_url}/api/publishing/media-staging/{REDACTED}"
        _record_delivery_row(
            self.db,
            delivery_id=did,
            publishing_job_id=publishing_job_id,
            media_asset_id=media_asset_id,
            delivery_mode=self.mode,
            local_rel_path=local_rel_path,
            file_sha256=file_sha256,
            file_size_bytes=size,
            mime_type=mime_type,
            signed_token_hash=token_hash,
            remote_object_key=None,
            public_url_redacted=redacted_url,
            expires_at_iso=exp_iso,
        )
        return StagedMediaDelivery(
            delivery_id=did,
            delivery_mode=self.mode,
            public_url=pub_url,
            public_url_redacted=redacted_url,
            expires_at_iso=exp_iso,
            file_sha256=file_sha256,
            file_size_bytes=size,
            mime_type=mime_type,
        )

    def resolve_and_verify_token(self, raw_token: str) -> tuple[Path, dict[str, Any]]:
        """Validate bearer token hash, expiry, containment, size & SHA-256 before serving bytes."""
        if not raw_token or len(raw_token) < 20 or "/" in raw_token or "\\" in raw_token or ".." in raw_token:
            raise KeyError("Invalid staging token.")
        tok_hash = _hash_token(raw_token)
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM temporary_media_deliveries WHERE signed_token_hash = ?;",
                (tok_hash,),
            ).fetchone()
        if row is None:
            raise KeyError("Staging link not found.")
        rec = dict(row)
        if rec["status"] in {"cleaned", "expired", "consumed", "failed"}:
            raise PermissionError(f"Staging link is {rec['status']}.")
        exp = datetime.fromisoformat(str(rec["expires_at"]).replace("Z", "+00:00"))
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if _utc_now() >= exp:
            _mark_delivery_status(self.db, str(rec["id"]), "expired", error="TTL expired.")
            raise PermissionError("Staging link expired.")
        target = ensure_safe_contained_path(
            self.data_dir / str(rec["local_rel_path"]), self.data_dir, label="staged media"
        )
        if not target.is_file():
            _mark_delivery_status(self.db, str(rec["id"]), "failed", error="Underlying file missing.")
            raise FileNotFoundError("Staged file missing.")
        if target.stat().st_size != int(rec["file_size_bytes"]):
            _mark_delivery_status(self.db, str(rec["id"]), "failed", error="File size changed.")
            raise PermissionError("Staged file size mismatch.")
        actual_sha = _stream_sha256(target)
        if not hmac.compare_digest(actual_sha.lower(), str(rec["file_sha256"]).lower()):
            _mark_delivery_status(self.db, str(rec["id"]), "failed", error="File SHA-256 mismatch.")
            raise PermissionError("Staged file hash mismatch.")
        with self.db.write_transaction() as conn:
            conn.execute(
                "UPDATE temporary_media_deliveries SET status = 'serving', access_count = access_count + 1 WHERE id = ?;",
                (rec["id"],),
            )
        return target, rec

    def cleanup(self, delivery_id: str) -> bool:
        # Nullify signed_token_hash? Keep row audit record, mark 'cleaned' so future fetches return 410!
        _mark_delivery_status(self.db, delivery_id, "cleaned")
        return True


def _sigv4_sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_signing_key(secret_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _sigv4_sign(f"AWS4{secret_key}".encode("utf-8"), date_stamp)
    k_region = _sigv4_sign(k_date, region)
    k_service = _sigv4_sign(k_region, service)
    return _sigv4_sign(k_service, "aws4_request")


class S3CompatibleMediaDeliveryProvider(TemporaryMediaDeliveryProvider):
    """Zero-dependency AWS SigV4 S3-compatible temporary uploader (R2, B2, S3, MinIO, Wasabi)."""

    mode = "s3_compatible"

    def __init__(
        self,
        *,
        db: Database,
        data_dir: Path,
        endpoint: str,
        bucket: str,
        region: str,
        access_key_id: str,
        secret_access_key: str,
        public_base_url: str = "",
        max_staged_bytes: int = 1_073_741_824,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.db = db
        self.data_dir = data_dir.resolve()
        self.endpoint = endpoint.strip().rstrip("/")
        self.bucket = bucket.strip()
        self.region = (region or "auto").strip()
        self.access_key_id = access_key_id.strip()
        self.secret_access_key = secret_access_key.strip()
        self.public_base_url = public_base_url.strip().rstrip("/")
        self.max_staged_bytes = int(max_staged_bytes)
        self._client = http_client

    def is_configured(self) -> bool:
        if not (self.endpoint and self.bucket and self.access_key_id and self.secret_access_key):
            return False
        parsed = urlparse(self.endpoint)
        return parsed.scheme == "https" and bool(parsed.hostname)

    def get_diagnostics(self) -> dict[str, Any]:
        ok = self.is_configured()
        return {
            "mode": self.mode,
            "configured": ok,
            "status": "READY" if ok else "INVALID_CONFIGURATION",
            "detail": (
                f"Configured S3-compatible HTTPS bucket '{self.bucket}' (region={self.region}). Secrets are never exposed."
                if ok
                else "Set INSTAGRAM_S3_ENDPOINT (https://), INSTAGRAM_S3_BUCKET, INSTAGRAM_S3_ACCESS_KEY_ID, and INSTAGRAM_S3_SECRET_ACCESS_KEY in .env."
            ),
            "max_staged_bytes": self.max_staged_bytes,
            "exposes_local_filesystem": False,
        }

    def _presign_get(self, object_key: str, ttl_sec: int) -> str:
        parsed = urlparse(self.endpoint)
        host = parsed.netloc
        now = _utc_now()
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        canonical_uri = f"/{quote(self.bucket, safe='')}/{quote(object_key, safe='/')}"
        credential = f"{self.access_key_id}/{date_stamp}/{self.region}/s3/aws4_request"
        params = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": credential,
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(min(604800, max(120, int(ttl_sec)))),
            "X-Amz-SignedHeaders": "host",
        }
        canonical_qs = "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in sorted(params.items()))
        canonical_req = f"GET\n{canonical_uri}\n{canonical_qs}\nhost:{host}\n\nhost\nUNSIGNED-PAYLOAD"
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{hashlib.sha256(canonical_req.encode('utf-8')).hexdigest()}"
        sig_key = _sigv4_signing_key(self.secret_access_key, date_stamp, self.region)
        sig = hmac.new(sig_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{self.endpoint}{canonical_uri}?{canonical_qs}&X-Amz-Signature={sig}"

    def _signed_request(
        self,
        method: str,
        object_key: str,
        *,
        payload_sha256: str,
        body: bytes | Iterator[bytes] | None = None,
        content_length: int | None = None,
        content_type: str | None = None,
        timeout_sec: float = 120.0,
    ) -> httpx.Response:
        parsed = urlparse(self.endpoint)
        host = parsed.netloc
        now = _utc_now()
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        canonical_uri = f"/{quote(self.bucket, safe='')}/{quote(object_key, safe='/')}"
        headers_to_sign = {
            "host": host,
            "x-amz-content-sha256": payload_sha256,
            "x-amz-date": amz_date,
        }
        if content_type:
            headers_to_sign["content-type"] = content_type
        signed_headers = ";".join(sorted(headers_to_sign.keys()))
        canonical_headers = "".join(f"{k}:{headers_to_sign[k]}\n" for k in sorted(headers_to_sign.keys()))
        canonical_req = f"{method}\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_sha256}"
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{hashlib.sha256(canonical_req.encode('utf-8')).hexdigest()}"
        sig_key = _sigv4_signing_key(self.secret_access_key, date_stamp, self.region)
        sig = hmac.new(sig_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        auth = f"AWS4-HMAC-SHA256 Credential={self.access_key_id}/{scope}, SignedHeaders={signed_headers}, Signature={sig}"
        req_headers = {
            "Authorization": auth,
            "x-amz-content-sha256": payload_sha256,
            "x-amz-date": amz_date,
        }
        if content_type:
            req_headers["Content-Type"] = content_type
        if content_length is not None:
            req_headers["Content-Length"] = str(int(content_length))
        url = f"{self.endpoint}{canonical_uri}"
        if self._client is not None:
            return self._client.request(method, url, headers=req_headers, content=body, timeout=timeout_sec)
        with httpx.Client(timeout=timeout_sec, follow_redirects=False) as client:
            return client.request(method, url, headers=req_headers, content=body)

    def stage_media(
        self,
        *,
        publishing_job_id: str | None,
        media_asset_id: str,
        file_path: Path,
        local_rel_path: str,
        file_sha256: str,
        mime_type: str,
        ttl_sec: int,
        chunk_size_bytes: int = 1_048_576,
        max_retries: int = 2,
        cancel_event: threading.Event | None = None,
    ) -> StagedMediaDelivery:
        """Stream approved file via bounded-memory chunks + exact Content-Length + SigV4 (zero read_bytes())."""
        if not self.is_configured():
            raise PublishingProviderError("MEDIA_DELIVERY_NOT_CONFIGURED", "S3-compatible delivery is not fully configured.")
        if not file_path.is_file() or file_path.name.endswith(".part"):
            raise PublishingProviderError("media_not_finalized", "Refusing to upload missing or .part file.")
        size = file_path.stat().st_size
        if size <= 0 or size > self.max_staged_bytes:
            raise PublishingProviderError("staged_size_limit", f"File exceeds configured staging limit ({self.max_staged_bytes} bytes).")

        # Streaming SHA-256 pre-pass (1 MiB chunks) verifying integrity before uploading!
        actual_sha = _stream_sha256(file_path, chunk_size=chunk_size_bytes, cancel_event=cancel_event)
        if file_sha256 and not hmac.compare_digest(actual_sha.lower(), file_sha256.lower()):
            raise PublishingProviderError(
                "file_hash_mismatch",
                "Source file SHA-256 changed before S3 staging; aborting upload.",
            )

        did = str(uuid.uuid4())
        ext = file_path.suffix.lower() if file_path.suffix.lower() in {".mp4", ".mov"} else ".mp4"
        obj_key = f"cutvera-reels-staging/{did}{ext}"

        last_err: PublishingProviderError | None = None
        resp: httpx.Response | None = None
        for attempt in range(max(1, int(max_retries) + 1)):
            if cancel_event is not None and cancel_event.is_set():
                raise PublishingProviderError("upload_cancelled", "S3 staging cancelled by operator.")
            try:
                stream = _iter_file_chunks(file_path, chunk_size=chunk_size_bytes, cancel_event=cancel_event)
                resp = self._signed_request(
                    "PUT",
                    obj_key,
                    payload_sha256=actual_sha,
                    body=stream,
                    content_length=size,
                    content_type=mime_type,
                )
            except PublishingProviderError as exc:
                if exc.code == "upload_cancelled":
                    self._best_effort_delete(obj_key)
                    raise
                last_err = exc
                resp = None
            except httpx.TimeoutException as exc:
                last_err = PublishingProviderError(
                    "s3_upload_timeout",
                    f"S3-compatible streaming upload timed out ({type(exc).__name__}).",
                    retryable=True,
                )
                resp = None
            except httpx.HTTPError as exc:
                last_err = PublishingProviderError(
                    "s3_network_error",
                    f"S3-compatible streaming upload network error ({type(exc).__name__}).",
                    retryable=True,
                )
                resp = None

            if resp is not None:
                if resp.status_code in {200, 201, 204}:
                    break
                if resp.status_code == 411 or resp.status_code == 501:
                    self._best_effort_delete(obj_key)
                    raise PublishingProviderError(
                        "streaming_unsupported",
                        f"Configured S3 endpoint rejected streaming PUT (HTTP {resp.status_code}). Refusing whole-file memory buffering.",
                        retryable=False,
                    )
                last_err = PublishingProviderError(
                    "s3_upload_failed",
                    f"S3-compatible staging upload returned HTTP {resp.status_code}.",
                    http_status=resp.status_code,
                    retryable=resp.status_code >= 500 or resp.status_code == 429,
                    recommended_action="Check S3 bucket credentials, permissions, and endpoint configuration.",
                )
                if not last_err.retryable:
                    self._best_effort_delete(obj_key)
                    raise last_err
            if attempt < max_retries:
                time.sleep(min(2.0, 0.25 * (2 ** attempt)))

        if resp is None or resp.status_code not in {200, 201, 204}:
            self._best_effort_delete(obj_key)
            raise last_err or PublishingProviderError("s3_upload_failed", "S3-compatible staging failed after retries.")

        if self.public_base_url:
            pub_url = f"{self.public_base_url}/{quote(obj_key, safe='/')}"
            redacted_url = pub_url
        else:
            pub_url = self._presign_get(obj_key, ttl_sec)
            redacted_url = f"{self.endpoint}/{self.bucket}/{obj_key}?X-Amz-Signature={REDACTED}"
        exp_iso = (datetime.now(timezone.utc) + timedelta(seconds=max(120, int(ttl_sec)))).isoformat()
        _record_delivery_row(
            self.db,
            delivery_id=did,
            publishing_job_id=publishing_job_id,
            media_asset_id=media_asset_id,
            delivery_mode=self.mode,
            local_rel_path=local_rel_path,
            file_sha256=actual_sha,
            file_size_bytes=size,
            mime_type=mime_type,
            signed_token_hash=None,
            remote_object_key=obj_key,
            public_url_redacted=redacted_url,
            expires_at_iso=exp_iso,
        )
        return StagedMediaDelivery(
            delivery_id=did,
            delivery_mode=self.mode,
            public_url=pub_url,
            public_url_redacted=redacted_url,
            expires_at_iso=exp_iso,
            file_sha256=actual_sha,
            file_size_bytes=size,
            mime_type=mime_type,
            remote_object_key=obj_key,
        )

    def _best_effort_delete(self, obj_key: str) -> None:
        try:
            empty_sha = hashlib.sha256(b"").hexdigest()
            self._signed_request("DELETE", obj_key, payload_sha256=empty_sha)
        except Exception:
            pass

    def cleanup(self, delivery_id: str) -> bool:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT remote_object_key, status FROM temporary_media_deliveries WHERE id = ?;", (delivery_id,)).fetchone()
        if row is None:
            return True
        if str(row["status"]) == "cleaned":
            return True
        obj_key = row["remote_object_key"]
        if obj_key and self.is_configured():
            try:
                empty_sha = hashlib.sha256(b"").hexdigest()
                resp = self._signed_request("DELETE", str(obj_key), payload_sha256=empty_sha)
                if resp.status_code not in {200, 204, 404}:
                    _mark_delivery_status(self.db, delivery_id, "failed", error=f"DELETE HTTP {resp.status_code}")
                    return False
            except Exception as exc:
                _mark_delivery_status(self.db, delivery_id, "failed", error=type(exc).__name__)
                return False
        _mark_delivery_status(self.db, delivery_id, "cleaned")
        return True


def get_media_delivery_operational_summary(db: Database) -> dict[str, Any]:
    """Operational diagnostics across temporary media deliveries (no raw bearer tokens returned)."""
    now = _utc_now()
    soon = (now + timedelta(minutes=5)).isoformat()
    now_iso = now.isoformat()
    with db.read_connection() as conn:
        active = int(conn.execute("SELECT COUNT(*) FROM temporary_media_deliveries WHERE status IN ('staged', 'serving');").fetchone()[0])
        active_bytes = int(conn.execute("SELECT COALESCE(SUM(file_size_bytes), 0) FROM temporary_media_deliveries WHERE status IN ('staged', 'serving');").fetchone()[0])
        expiring_soon = int(conn.execute("SELECT COUNT(*) FROM temporary_media_deliveries WHERE status IN ('staged', 'serving') AND expires_at <= ? AND expires_at > ?;", (soon, now_iso)).fetchone()[0])
        expired = int(conn.execute("SELECT COUNT(*) FROM temporary_media_deliveries WHERE status = 'expired' OR (status IN ('staged', 'serving') AND expires_at <= ?);", (now_iso,)).fetchone()[0])
        failed = int(conn.execute("SELECT COUNT(*) FROM temporary_media_deliveries WHERE status = 'failed';").fetchone()[0])
        cleaned = int(conn.execute("SELECT COUNT(*) FROM temporary_media_deliveries WHERE status = 'cleaned';").fetchone()[0])
        last_ok_row = conn.execute("SELECT MAX(created_at) FROM temporary_media_deliveries WHERE status IN ('staged', 'serving', 'consumed', 'cleaned');").fetchone()
    return {
        "active_staged_files": active,
        "active_storage_bytes": active_bytes,
        "expiring_soon_count": expiring_soon,
        "expired_count": expired,
        "failed_count": failed,
        "cleaned_count": cleaned,
        "last_successful_stage_at": last_ok_row[0] if last_ok_row else None,
        "retention_policy": "Delete/invalidate immediately after container FINISHED/ERROR/EXPIRED/CANCELLED/PUBLISHED or TTL expiry.",
    }


def build_media_delivery_provider(config: AppConfig, db: Database, base_dir: Path | None = None) -> TemporaryMediaDeliveryProvider:
    ig = config.instagram
    data_dir = config.resolved_data_dir(base_dir)
    if ig.media_delivery_mode == "signed_https_origin":
        return SignedHttpsOriginDeliveryProvider(
            db=db,
            data_dir=data_dir,
            origin_base_url=os.environ.get(ig.media_origin_base_url_env, ""),
            max_staged_bytes=ig.max_staged_bytes,
        )
    if ig.media_delivery_mode == "s3_compatible":
        return S3CompatibleMediaDeliveryProvider(
            db=db,
            data_dir=data_dir,
            endpoint=os.environ.get("INSTAGRAM_S3_ENDPOINT", ""),
            bucket=os.environ.get("INSTAGRAM_S3_BUCKET", ""),
            region=os.environ.get("INSTAGRAM_S3_REGION", "auto"),
            access_key_id=os.environ.get("INSTAGRAM_S3_ACCESS_KEY_ID", ""),
            secret_access_key=os.environ.get("INSTAGRAM_S3_SECRET_ACCESS_KEY", ""),
            public_base_url=os.environ.get("INSTAGRAM_S3_PUBLIC_BASE_URL", ""),
            max_staged_bytes=ig.max_staged_bytes,
        )
    return DisabledMediaDeliveryProvider()
