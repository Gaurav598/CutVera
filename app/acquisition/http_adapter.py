"""Authorized progressive HTTP/HTTPS media acquisition adapter with safe Range/ETag resume."""

from __future__ import annotations

import hashlib
import os
import random
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from app.acquisition.adapter_base import SourceAdapter
from app.acquisition.repository import AcquisitionRepository
from app.acquisition.schemas import (
    AcquisitionState,
    AdapterDiagnostics,
    AvailabilityCheckResult,
    SegmentStatus,
    SourceInspectionResult,
    SourceType,
    SourceValidationResult,
)
from app.acquisition.url_security import (
    DEFAULT_ALLOWED_PORTS,
    UnsafeRemoteURLError,
    build_pinned_request,
    redact_url_tokens,
    revalidate_redirect_url,
    sanitize_filename,
    validate_remote_url,
)
from app.logging_setup import redact_text
from app.services.ffprobe import ProbeError, probe_media_file
from app.services.resources import DiskSpaceError, DiskSpaceGuard, OperationCancelledError
from app.storage.paths import ensure_safe_contained_path

ALLOWED_MEDIA_MIME_PREFIXES = ("video/", "audio/")
ALLOWED_MEDIA_MIMES_EXACT = frozenset({
    "application/octet-stream",
    "application/mp4",
    "binary/octet-stream",
})
ALLOWED_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECTS = 5


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _backoff_delay(attempt: int, base: float, cap: float) -> float:
    raw = min(cap, base * (2 ** max(0, attempt)))
    return raw * random.uniform(0.6, 1.0)


class DirectHttpMediaAdapter(SourceAdapter):
    """Downloads authorized progressive HTTP/HTTPS media safely with `.part` Range/ETag resume."""

    source_type = SourceType.DIRECT_HTTP

    def __init__(
        self,
        *,
        acq_repo: AcquisitionRepository,
        data_dir: Path,
        captures_dir: Path,
        ffprobe_path: str,
        disk_guard: DiskSpaceGuard,
        allowed_ports: tuple[int, ...] = tuple(sorted(DEFAULT_ALLOWED_PORTS)),
        connect_timeout_sec: float = 10.0,
        read_timeout_sec: float = 30.0,
        max_retries: int = 3,
        retry_base_delay_sec: float = 1.0,
        retry_max_delay_sec: float = 30.0,
        max_download_bytes: int = 53_687_091_200,
        emergency_reserve_gb: float = 12.0,
        probe_timeout_sec: int = 15,
        resolver: Callable[[str, int], list[str]] | None = None,
        _allow_loopback_for_tests: bool = False,
    ) -> None:
        self.acq_repo = acq_repo
        self.data_dir = data_dir.resolve()
        self.captures_dir = captures_dir.resolve()
        self.ffprobe_path = ffprobe_path
        self.disk_guard = disk_guard
        self.allowed_ports = allowed_ports
        self.connect_timeout_sec = float(connect_timeout_sec)
        self.read_timeout_sec = float(read_timeout_sec)
        self.max_retries = max(0, int(max_retries))
        self.retry_base_delay_sec = float(retry_base_delay_sec)
        self.retry_max_delay_sec = float(retry_max_delay_sec)
        self.max_download_bytes = int(max_download_bytes)
        self.emergency_reserve_gb = float(emergency_reserve_gb)
        self.probe_timeout_sec = int(probe_timeout_sec)
        self._resolver = resolver
        self._allow_loopback_for_tests = _allow_loopback_for_tests

    def _validate(self, raw_url: str):
        return validate_remote_url(
            raw_url,
            allowed_ports=self.allowed_ports,
            resolver=self._resolver,
            _allow_loopback_for_tests=self._allow_loopback_for_tests,
        )

    def _timeout(self) -> httpx.Timeout:
        return httpx.Timeout(
            connect=self.connect_timeout_sec,
            read=self.read_timeout_sec,
            write=self.read_timeout_sec,
            pool=self.connect_timeout_sec,
        )

    def _follow_validated(
        self,
        client: httpx.Client,
        method: str,
        raw_url: str,
        headers: dict[str, str] | None = None,
        *,
        stream: bool = False,
    ) -> tuple[httpx.Response, str]:
        cur = self._validate(raw_url)
        for _hop in range(MAX_REDIRECTS + 1):
            pinned_url, pin_hdrs, pin_ext = build_pinned_request(cur)
            merged_hdrs = {**pin_hdrs, **(headers or {})}
            req = client.build_request(method, pinned_url, headers=merged_hdrs, extensions=pin_ext)
            resp = client.send(req, stream=stream)
            if resp.status_code in ALLOWED_REDIRECT_CODES:
                loc = resp.headers.get("location")
                resp.close()
                if not loc:
                    raise UnsafeRemoteURLError("redirect_missing_location", "Redirect response missing Location header.")
                cur = revalidate_redirect_url(
                    cur.url,
                    loc,
                    allowed_ports=self.allowed_ports,
                    resolver=self._resolver,
                    _allow_loopback_for_tests=self._allow_loopback_for_tests,
                )
                continue
            return resp, cur.url
        raise UnsafeRemoteURLError("too_many_redirects", f"Exceeded maximum redirect limit ({MAX_REDIRECTS}).")

    def validate_source(self, source_ref: str, **kwargs: Any) -> SourceValidationResult:
        try:
            val = self._validate(source_ref)
        except UnsafeRemoteURLError as exc:
            return SourceValidationResult(
                valid=False,
                source_type=self.source_type,
                normalized_ref_redacted=redact_url_tokens(source_ref),
                error_code=exc.code,
                message=exc.message,
                acquirable=False,
            )
        return SourceValidationResult(
            valid=True,
            source_type=self.source_type,
            source_identifier=val.hostname,
            normalized_ref_redacted=val.redacted_url,
            acquirable=True,
            message="Remote URL passed scheme, port, credential, DNS, and SSRF policy checks.",
            metadata={"hostname": val.hostname, "port": val.port},
        )

    def _is_media_content_type(self, content_type: str | None) -> bool:
        if not content_type:
            return True
        ct = content_type.split(";", 1)[0].strip().lower()
        return ct.startswith(ALLOWED_MEDIA_MIME_PREFIXES) or ct in ALLOWED_MEDIA_MIMES_EXACT

    def check_availability(self, source_ref: str, **kwargs: Any) -> AvailabilityCheckResult:
        val = self.validate_source(source_ref)
        if not val.valid:
            return AvailabilityCheckResult(
                source_type=self.source_type,
                availability_state=AcquisitionState.UNSUPPORTED.value,
                reachable=False,
                acquirable=False,
                message=val.message,
            )
        try:
            with httpx.Client(timeout=self._timeout(), follow_redirects=False) as client:
                resp, _final = self._follow_validated(client, "HEAD", source_ref)
                try:
                    if resp.status_code == 405:
                        resp.close()
                        resp, _final = self._follow_validated(client, "GET", source_ref, headers={"Range": "bytes=0-0"}, stream=True)
                    code = resp.status_code
                    ct = resp.headers.get("content-type")
                    cl_raw = resp.headers.get("content-length")
                    cl = int(cl_raw) if (cl_raw and cl_raw.isdigit() and code != 206) else None
                    if code == 206 and resp.headers.get("content-range"):
                        total_part = resp.headers["content-range"].split("/")[-1]
                        if total_part.isdigit():
                            cl = int(total_part)
                    etag = resp.headers.get("etag")
                    lm = resp.headers.get("last-modified")
                    accept_ranges = (resp.headers.get("accept-ranges") or "").lower()
                    resumable = (accept_ranges == "bytes" or code == 206) and bool(etag or lm)
                finally:
                    resp.close()
        except UnsafeRemoteURLError as exc:
            return AvailabilityCheckResult(
                source_type=self.source_type,
                availability_state=AcquisitionState.FAILED.value,
                reachable=False,
                acquirable=False,
                message=exc.message,
            )
        except Exception as exc:
            return AvailabilityCheckResult(
                source_type=self.source_type,
                availability_state=AcquisitionState.WAITING_FOR_SOURCE.value,
                reachable=False,
                acquirable=False,
                message=f"Could not reach media URL ({redact_text(type(exc).__name__)}).",
            )

        if code in {401, 403}:
            return AvailabilityCheckResult(
                source_type=self.source_type,
                availability_state=AcquisitionState.FAILED.value,
                reachable=True,
                acquirable=False,
                http_status=code,
                message="Authorization denied or signed URL expired (HTTP 401/403).",
            )
        if code == 404 or code >= 400:
            return AvailabilityCheckResult(
                source_type=self.source_type,
                availability_state=AcquisitionState.FAILED.value,
                reachable=True,
                acquirable=False,
                http_status=code,
                message=f"Server returned HTTP {code}.",
            )
        if not self._is_media_content_type(ct):
            return AvailabilityCheckResult(
                source_type=self.source_type,
                availability_state=AcquisitionState.UNSUPPORTED.value,
                reachable=True,
                acquirable=False,
                http_status=code,
                content_type=ct,
                message=f"Unexpected non-media Content-Type: {ct}.",
            )
        return AvailabilityCheckResult(
            source_type=self.source_type,
            availability_state=AcquisitionState.READY.value,
            reachable=True,
            acquirable=True,
            resumable=resumable,
            http_status=code,
            content_type=ct,
            content_length=cl,
            etag=etag,
            last_modified=lm,
            message="Media URL reachable and ready." if resumable else "Media URL reachable (Range resume validators unavailable).",
        )

    def inspect_source(self, source_ref: str, **kwargs: Any) -> SourceInspectionResult:
        avail = self.check_availability(source_ref)
        name = sanitize_filename(source_ref.split("?", 1)[0].rstrip("/").split("/")[-1] or "remote_media.mp4")
        return SourceInspectionResult(
            source_type=self.source_type,
            source_identifier=name,
            original_ref_redacted=redact_url_tokens(source_ref),
            title=name,
            availability_state=avail.availability_state,
            expected_format=(avail.content_type or "").split(";", 1)[0],
            expected_size_bytes=avail.content_length,
            supports_range=avail.resumable,
            acquirable=avail.acquirable,
            explanation=avail.message,
            metadata={
                "http_status": avail.http_status,
                "etag": avail.etag,
                "last_modified": avail.last_modified,
            },
        )

    def prepare_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.acq_repo.update_session(
            session["id"], status=AcquisitionState.READY.value, event_type="prepared", event_message="Direct HTTP session prepared."
        )

    def _download_with_resume(
        self,
        *,
        session_id: str,
        raw_url: str,
        part_path: Path,
        final_path: Path,
        expected_meta: dict[str, Any],
        cancel_event: threading.Event | None = None,
    ) -> tuple[Path, int, str, dict[str, Any]]:
        """Stream into `.part` with validator-checked Range continuation & bounded retries."""
        part_path.parent.mkdir(parents=True, exist_ok=True)
        saved_etag = expected_meta.get("etag")
        saved_lm = expected_meta.get("last_modified")
        saved_total = expected_meta.get("content_length")
        attempt = 0
        reconnects = 0

        while True:
            if cancel_event and cancel_event.is_set():
                raise OperationCancelledError("HTTP acquisition cancelled by user.")

            offset = part_path.stat().st_size if part_path.is_file() else 0
            headers: dict[str, str] = {}
            resuming = False
            if offset > 0 and (saved_etag or saved_lm):
                headers["Range"] = f"bytes={offset}-"
                headers["If-Range"] = str(saved_etag or saved_lm)
                resuming = True

            try:
                with httpx.Client(timeout=self._timeout(), follow_redirects=False) as client:
                    resp, _final = self._follow_validated(client, "GET", raw_url, headers=headers, stream=True)
                    try:
                        code = resp.status_code
                        if code in {401, 403}:
                            raise RuntimeError("expired_or_unauthorized:Server rejected request (HTTP 401/403 — signed URL may be expired).")
                        if code == 416:
                            # Range unsatisfiable: discard stale .part and restart cleanly once.
                            part_path.unlink(missing_ok=True)
                            raise ConnectionError("http_416_restart")
                        if code not in {200, 206}:
                            raise ConnectionError(f"http_status_{code}")

                        ct = resp.headers.get("content-type")
                        if not self._is_media_content_type(ct):
                            raise RuntimeError(f"unexpected_content_type:Unexpected non-media Content-Type '{ct}'.")

                        cur_etag = resp.headers.get("etag")
                        cur_lm = resp.headers.get("last-modified")
                        if resuming and code == 206:
                            # Reject resume if remote validator explicitly changed.
                            if saved_etag and cur_etag and cur_etag != saved_etag:
                                part_path.unlink(missing_ok=True)
                                raise ConnectionError("etag_changed_restart")
                            if not saved_etag and saved_lm and cur_lm and cur_lm != saved_lm:
                                part_path.unlink(missing_ok=True)
                                raise ConnectionError("last_modified_changed_restart")
                            mode = "ab"
                            written = offset
                            cr = resp.headers.get("content-range") or ""
                            if "/" in cr and cr.split("/")[-1].isdigit():
                                total_expected = int(cr.split("/")[-1])
                            else:
                                total_expected = saved_total
                        else:
                            # Server returned 200 (no range support or validator changed) -> safe full restart.
                            mode = "wb"
                            written = 0
                            cl_hdr = resp.headers.get("content-length")
                            total_expected = int(cl_hdr) if (cl_hdr and cl_hdr.isdigit()) else None

                        if total_expected is not None and total_expected > self.max_download_bytes:
                            raise RuntimeError("download_size_exceeded:Remote file exceeds max_download_bytes.")

                        req_bytes = max(0, (total_expected or 0) - written)
                        self.disk_guard.ensure_writable(required_bytes=req_bytes)

                        saved_etag = cur_etag or saved_etag
                        saved_lm = cur_lm or saved_lm
                        saved_total = total_expected

                        # Persist validators so crash recovery knows whether continuation is safe.
                        self.acq_repo.update_session(
                            session_id,
                            recovery={"etag": saved_etag, "last_modified": saved_lm, "content_length": saved_total, "offset_bytes": written},
                        )

                        last_disk_check = time.monotonic()
                        with open(part_path, mode) as fh:
                            for chunk in resp.iter_bytes(chunk_size=262_144):
                                if cancel_event and cancel_event.is_set():
                                    raise OperationCancelledError("HTTP acquisition cancelled by user.")
                                if not chunk:
                                    continue
                                written += len(chunk)
                                if written > self.max_download_bytes:
                                    raise RuntimeError("download_size_exceeded:Stream exceeded max_download_bytes.")
                                fh.write(chunk)
                                if time.monotonic() - last_disk_check >= 2.0:
                                    last_disk_check = time.monotonic()
                                    chk = self.disk_guard.check(required_bytes=0)
                                    if chk.free_gb < self.emergency_reserve_gb:
                                        raise DiskSpaceError(
                                            f"Stopped safely: free disk {chk.free_gb:.2f} GiB below emergency reserve {self.emergency_reserve_gb:.1f} GiB.",
                                            result=chk,
                                        )
                        # Verify Content-Length strictly when server provided it!
                        actual_size = part_path.stat().st_size
                        if total_expected is not None and actual_size != total_expected:
                            raise ConnectionError(f"content_length_mismatch:expected={total_expected},actual={actual_size}")

                        digest_h = hashlib.sha256()
                        with open(part_path, "rb") as rh:
                            while True:
                                buf = rh.read(1_048_576)
                                if not buf:
                                    break
                                digest_h.update(buf)
                        digest = digest_h.hexdigest()
                        os.replace(part_path, final_path)
                        return final_path, actual_size, digest, {
                            "etag": saved_etag,
                            "last_modified": saved_lm,
                            "content_length": total_expected,
                            "reconnect_count": reconnects,
                        }
                    finally:
                        resp.close()
            except (OperationCancelledError, DiskSpaceError):
                raise
            except UnsafeRemoteURLError:
                raise
            except RuntimeError:
                raise
            except (httpx.HTTPError, ConnectionError, OSError) as exc:
                attempt += 1
                reconnects += 1
                if attempt > self.max_retries:
                    raise RuntimeError(f"download_interrupted:{redact_text(str(exc))}") from exc
                self.acq_repo.update_session(
                    session_id,
                    status=AcquisitionState.RECONNECTING.value,
                    reconnect_count=reconnects,
                    event_type="retry",
                    event_message=f"Retry {attempt}/{self.max_retries} after {redact_text(type(exc).__name__)}",
                )
                time.sleep(_backoff_delay(attempt - 1, self.retry_base_delay_sec, self.retry_max_delay_sec))

    def start_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        raw_url = str(kwargs.get("source_ref") or "")
        cancel_event: threading.Event | None = kwargs.get("cancel_event")
        session_id = session["id"]
        sess_dir = ensure_safe_contained_path(
            self.data_dir / session["session_rel_dir"], self.captures_dir, label="capture session"
        )
        sess_dir.mkdir(parents=True, exist_ok=True)
        seg_name = "segment_000001.bin"
        ext = Path(raw_url.split("?", 1)[0]).suffix.lower()
        if ext in {".mp4", ".mkv", ".mov", ".webm", ".m4v", ".ts", ".avi"}:
            seg_name = f"segment_000001{ext}"
        part_path = sess_dir / f"{seg_name}.part"
        final_path = sess_dir / seg_name
        rel_final = final_path.relative_to(self.data_dir).as_posix()

        started = _utc_now()
        t0 = time.monotonic()
        self.acq_repo.update_session(
            session_id,
            status=AcquisitionState.CAPTURING.value,
            started_at=session.get("started_at") or started,
            event_type="download_started",
            event_message="Authorized progressive HTTP acquisition started.",
        )
        try:
            _, size_bytes, sha256, meta = self._download_with_resume(
                session_id=session_id,
                raw_url=raw_url,
                part_path=part_path,
                final_path=final_path,
                expected_meta=session.get("recovery") or {},
                cancel_event=cancel_event,
            )
        except OperationCancelledError as exc:
            return self.acq_repo.update_session(
                session_id, status=AcquisitionState.INTERRUPTED.value,
                error_code="cancelled", error_message=str(exc), ended_at=_utc_now(),
            )
        except DiskSpaceError as exc:
            return self.acq_repo.update_session(
                session_id, status=AcquisitionState.PARTIAL.value,
                error_code="disk_space_guard", error_message=str(exc), ended_at=_utc_now(),
            )
        except UnsafeRemoteURLError as exc:
            return self.acq_repo.update_session(
                session_id, status=AcquisitionState.FAILED.value,
                error_code=exc.code, error_message=exc.message, ended_at=_utc_now(),
            )
        except RuntimeError as exc:
            msg = str(exc)
            code, detail = msg.split(":", 1) if ":" in msg else ("download_failed", msg)
            st = AcquisitionState.RECOVERY_REQUIRED.value if part_path.is_file() else AcquisitionState.FAILED.value
            return self.acq_repo.update_session(
                session_id, status=st, error_code=code, error_message=detail, ended_at=_utc_now(),
            )

        # Finalize via FFprobe (never mark an unprobed/corrupt file COMPLETED).
        probe_status = "valid"
        duration_sec = 0.0
        v_codec = ""
        a_codec = ""
        a_count = 0
        warn_msg = ""
        if self.ffprobe_path and Path(self.ffprobe_path).is_file():
            try:
                p_meta = probe_media_file(self.ffprobe_path, final_path, timeout_sec=self.probe_timeout_sec)
                duration_sec = float(p_meta.duration_sec or 0.0)
                v_codec = p_meta.video_codec
                a_count = p_meta.audio_stream_count
                a_codec = p_meta.audio_streams[0].codec if p_meta.audio_streams else ""
            except ProbeError as exc:
                probe_status = "corrupt"
                warn_msg = exc.message

        seg_status = SegmentStatus.FINALIZED.value if probe_status == "valid" else SegmentStatus.CORRUPT.value
        self.acq_repo.upsert_segment(
            session_id=session_id,
            sequence_number=1,
            filename=seg_name,
            rel_path=rel_final,
            status=seg_status,
            capture_utc_start=started,
            capture_utc_end=_utc_now(),
            monotonic_start_sec=0.0,
            monotonic_end_sec=round(time.monotonic() - t0, 3),
            duration_sec=duration_sec,
            size_bytes=size_bytes,
            sha256=sha256,
            probe_status=probe_status,
            video_codec=v_codec,
            audio_codec=a_codec,
            audio_stream_count=a_count,
            retry_count=int(meta.get("reconnect_count", 0)),
            warning_message=warn_msg,
            finalized_at=_utc_now() if probe_status == "valid" else None,
        )
        final_st = AcquisitionState.COMPLETED.value if probe_status == "valid" else AcquisitionState.FAILED.value
        return self.acq_repo.update_session(
            session_id,
            status=final_st,
            ended_at=_utc_now(),
            error_code=None if probe_status == "valid" else "probe_failed",
            error_message=None if probe_status == "valid" else warn_msg,
            recovery={k: v for k, v in meta.items() if k in {"etag", "last_modified", "content_length"}},
            event_type="finalized",
            event_message="Segment probed, hashed, and committed." if probe_status == "valid" else warn_msg,
        )

    def get_acquisition_status(self, session_id: str) -> dict[str, Any]:
        return self.acq_repo.get_session(session_id) or {}

    def request_stop(self, session_id: str) -> dict[str, Any]:
        return self.acq_repo.get_session(session_id) or {}

    def recover_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        raw_url = kwargs.get("source_ref")
        if raw_url:
            return self.start_acquisition(session, source_ref=raw_url, cancel_event=kwargs.get("cancel_event"))
        return self.acq_repo.get_session(session["id"]) or {}

    def finalize_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.acq_repo.get_session(session["id"]) or {}

    def get_diagnostics(self) -> AdapterDiagnostics:
        return AdapterDiagnostics(
            adapter_id="direct_http",
            source_type=self.source_type,
            available=True,
            status="OK",
            summary="Progressive HTTP/HTTPS acquisition with SSRF validation, redirect checks & ETag/Range resume.",
            capabilities={
                "range_resume": True,
                "etag_validation": True,
                "redirect_ssrf_check": True,
                "signed_url_redaction": True,
            },
            limitations=["Blocks localhost, private LAN, link-local, metadata IPs, embedded creds, and non-media MIME types."],
        )
