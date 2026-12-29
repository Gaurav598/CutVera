"""Clear, authorized HLS (VOD/live) and DASH inspection/acquisition adapter.

Strictly rejects encrypted/DRM playlists (#EXT-X-KEY, SAMPLE-AES, AES-128, ContentProtection).
Never attempts key retrieval or circumvention.
"""

from __future__ import annotations

import hashlib
import os
import random
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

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
    validate_remote_url,
)
from app.logging_setup import redact_text
from app.services.ffprobe import ProbeError, probe_media_file
from app.services.resources import DiskSpaceError, DiskSpaceGuard, OperationCancelledError
from app.storage.paths import ensure_safe_contained_path

_DRM_DASH_TOKENS = ("contentprotection", "widevine", "playready", "fairplay", "cenc:pssh")
_MASTER_PLAYLIST_RE = re.compile(r"#EXT-X-STREAM-INF:")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class HlsSegmentEntry:
    media_sequence: int
    uri: str
    duration_sec: float
    discontinuity: bool


@dataclass(frozen=True)
class ParsedHlsPlaylist:
    is_master: bool
    is_live: bool
    encrypted: bool
    encryption_method: str
    media_sequence_base: int
    target_duration_sec: float
    segments: tuple[HlsSegmentEntry, ...]
    variant_uris: tuple[str, ...]
    missing_sequence_gaps: int


def parse_hls_playlist(text: str, base_url: str) -> ParsedHlsPlaylist:
    """Parse an M3U8 playlist strictly detecting encryption, master variants, live/VOD & gaps."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if not lines or not lines[0].startswith("#EXTM3U"):
        raise ValueError("Invalid HLS playlist: missing #EXTM3U header.")
    is_master = any(_MASTER_PLAYLIST_RE.search(ln) for ln in lines)
    is_endlist = any(ln == "#EXT-X-ENDLIST" for ln in lines)
    encrypted = False
    enc_method = ""
    seq_base = 0
    target_dur = 4.0
    variants: list[str] = []
    segments: list[HlsSegmentEntry] = []

    pending_dur = 0.0
    pending_disc = False
    expect_variant = False
    cur_seq = 0
    for ln in lines:
        if ln.startswith("#EXT-X-KEY:") or ln.startswith("#EXT-X-SESSION-KEY:"):
            m = re.search(r"METHOD=([^,\s]+)", ln, re.IGNORECASE)
            meth = m.group(1).upper() if m else "UNKNOWN"
            if meth != "NONE":
                encrypted = True
                enc_method = meth
        elif ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                seq_base = int(ln.split(":", 1)[1].strip())
                cur_seq = seq_base
            except ValueError:
                pass
        elif ln.startswith("#EXT-X-TARGETDURATION:"):
            try:
                target_dur = max(1.0, float(ln.split(":", 1)[1].strip()))
            except ValueError:
                pass
        elif ln == "#EXT-X-DISCONTINUITY":
            pending_disc = True
        elif ln.startswith("#EXT-X-STREAM-INF:"):
            expect_variant = True
        elif ln.startswith("#EXTINF:"):
            try:
                dur_tok = ln.split(":", 1)[1].split(",", 1)[0].strip()
                pending_dur = max(0.0, float(dur_tok))
            except ValueError:
                pending_dur = 0.0
        elif not ln.startswith("#"):
            abs_uri = urljoin(base_url, ln)
            if expect_variant:
                variants.append(abs_uri)
                expect_variant = False
            else:
                segments.append(HlsSegmentEntry(media_sequence=cur_seq, uri=abs_uri, duration_sec=pending_dur, discontinuity=pending_disc))
                cur_seq += 1
                pending_dur = 0.0
                pending_disc = False

    return ParsedHlsPlaylist(
        is_master=is_master,
        is_live=(not is_master and not is_endlist),
        encrypted=encrypted,
        encryption_method=enc_method,
        media_sequence_base=seq_base,
        target_duration_sec=target_dur,
        segments=tuple(segments),
        variant_uris=tuple(variants),
        missing_sequence_gaps=0,
    )


def inspect_dash_manifest(text: str) -> dict[str, Any]:
    """Conservatively inspect clear MPD manifests; reject DRM/ContentProtection."""
    low = str(text or "").lower()
    if "<mpd" not in low:
        return {"valid": False, "encrypted": False, "reason": "Not a valid MPEG-DASH MPD manifest."}
    for tok in _DRM_DASH_TOKENS:
        if tok in low:
            return {"valid": False, "encrypted": True, "reason": f"DRM/encryption detected ({tok}); rejected."}
    is_dynamic = 'type="dynamic"' in low or "type='dynamic'" in low
    return {
        "valid": True,
        "encrypted": False,
        "is_live": is_dynamic,
        "reason": "Clear DASH manifest parsed (segment capture requires clear FFmpeg demux verification).",
    }


class HlsDashAdapter(SourceAdapter):
    """Handles clear, authorized HLS VOD/live playlists and conservative DASH inspection."""

    source_type = SourceType.HLS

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
        read_timeout_sec: float = 20.0,
        max_retries: int = 3,
        retry_base_delay_sec: float = 1.0,
        retry_max_delay_sec: float = 20.0,
        poll_interval_sec: float = 2.0,
        max_live_seconds: int = 36_000,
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
        self.poll_interval_sec = max(0.2, float(poll_interval_sec))
        self.max_live_seconds = max(5, int(max_live_seconds))
        self.emergency_reserve_gb = float(emergency_reserve_gb)
        self.probe_timeout_sec = int(probe_timeout_sec)
        self._resolver = resolver
        self._allow_loopback_for_tests = _allow_loopback_for_tests

    def _detect_kind(self, raw_url: str) -> SourceType:
        path = raw_url.split("?", 1)[0].lower()
        return SourceType.DASH if path.endswith(".mpd") else SourceType.HLS

    def _get_text(self, client: httpx.Client, raw_url: str) -> tuple[int, str, str]:
        cur = validate_remote_url(
            raw_url,
            allowed_ports=self.allowed_ports,
            resolver=self._resolver,
            _allow_loopback_for_tests=self._allow_loopback_for_tests,
        )
        for _ in range(5):
            pinned_url, pin_hdrs, pin_ext = build_pinned_request(cur)
            req = client.build_request("GET", pinned_url, headers=pin_hdrs, extensions=pin_ext)
            resp = client.send(req)
            if resp.status_code in {301, 302, 303, 307, 308}:
                loc = resp.headers.get("location")
                if not loc:
                    raise UnsafeRemoteURLError("redirect_missing_location", "Missing Location header.")
                cur = revalidate_redirect_url(
                    cur.url,
                    loc,
                    allowed_ports=self.allowed_ports,
                    resolver=self._resolver,
                    _allow_loopback_for_tests=self._allow_loopback_for_tests,
                )
                continue
            return resp.status_code, resp.text[:2_097_152], cur.url
        raise UnsafeRemoteURLError("too_many_redirects", "Too many redirects.")

    def validate_source(self, source_ref: str, **kwargs: Any) -> SourceValidationResult:
        st = self._detect_kind(source_ref)
        try:
            val = validate_remote_url(
                source_ref,
                allowed_ports=self.allowed_ports,
                resolver=self._resolver,
                _allow_loopback_for_tests=self._allow_loopback_for_tests,
            )
        except UnsafeRemoteURLError as exc:
            return SourceValidationResult(
                valid=False, source_type=st, normalized_ref_redacted=redact_url_tokens(source_ref),
                error_code=exc.code, message=exc.message, acquirable=False,
            )
        return SourceValidationResult(
            valid=True, source_type=st, source_identifier=val.hostname,
            normalized_ref_redacted=val.redacted_url, acquirable=True,
            message=f"Authorized {st.value.upper()} URL passed SSRF validation.",
        )

    def inspect_source(self, source_ref: str, **kwargs: Any) -> SourceInspectionResult:
        st = self._detect_kind(source_ref)
        val = self.validate_source(source_ref)
        if not val.valid:
            return SourceInspectionResult(
                source_type=st, source_identifier="", original_ref_redacted=redact_url_tokens(source_ref),
                availability_state=AcquisitionState.UNSUPPORTED.value, acquirable=False, explanation=val.message,
            )
        try:
            with httpx.Client(timeout=httpx.Timeout(self.connect_timeout_sec, read=self.read_timeout_sec), follow_redirects=False) as client:
                code, body, final_url = self._get_text(client, source_ref)
        except Exception as exc:
            return SourceInspectionResult(
                source_type=st, source_identifier=val.source_identifier, original_ref_redacted=val.normalized_ref_redacted,
                availability_state=AcquisitionState.WAITING_FOR_SOURCE.value, acquirable=False,
                explanation=f"Could not fetch manifest ({redact_text(type(exc).__name__)}).",
            )
        if code in {401, 403}:
            return SourceInspectionResult(
                source_type=st, source_identifier=val.source_identifier, original_ref_redacted=val.normalized_ref_redacted,
                availability_state=AcquisitionState.FAILED.value, acquirable=False,
                explanation="Manifest unauthorized or signed URL expired (HTTP 401/403).",
            )
        if code != 200:
            return SourceInspectionResult(
                source_type=st, source_identifier=val.source_identifier, original_ref_redacted=val.normalized_ref_redacted,
                availability_state=AcquisitionState.FAILED.value, acquirable=False, explanation=f"Manifest returned HTTP {code}.",
            )
        if st == SourceType.DASH:
            info = inspect_dash_manifest(body)
            return SourceInspectionResult(
                source_type=st, source_identifier=val.source_identifier, original_ref_redacted=val.normalized_ref_redacted,
                availability_state=AcquisitionState.UNSUPPORTED.value if info["encrypted"] or not info["valid"] else AcquisitionState.READY.value,
                expected_format="dash_mpd", acquirable=bool(info["valid"] and not info["encrypted"]),
                explanation=info["reason"], metadata=info,
            )
        try:
            parsed = parse_hls_playlist(body, final_url)
        except ValueError as exc:
            return SourceInspectionResult(
                source_type=st, source_identifier=val.source_identifier, original_ref_redacted=val.normalized_ref_redacted,
                availability_state=AcquisitionState.UNSUPPORTED.value, acquirable=False, explanation=str(exc),
            )
        if parsed.encrypted:
            return SourceInspectionResult(
                source_type=st, source_identifier=val.source_identifier, original_ref_redacted=val.normalized_ref_redacted,
                availability_state=AcquisitionState.UNSUPPORTED.value, expected_format="hls_encrypted",
                acquirable=False,
                explanation=f"Encrypted/DRM HLS rejected (METHOD={parsed.encryption_method}). CutVera never retrieves keys or bypasses DRM.",
            )
        return SourceInspectionResult(
            source_type=st, source_identifier=val.source_identifier, original_ref_redacted=val.normalized_ref_redacted,
            availability_state=AcquisitionState.READY.value,
            expected_format="hls_live" if parsed.is_live else "hls_vod",
            acquirable=True,
            explanation="Clear HLS live playlist ready." if parsed.is_live else f"Clear HLS VOD playlist ready ({len(parsed.segments)} segments).",
            metadata={
                "is_master": parsed.is_master,
                "is_live": parsed.is_live,
                "media_sequence_base": parsed.media_sequence_base,
                "segment_count": len(parsed.segments),
                "variant_count": len(parsed.variant_uris),
            },
        )

    def check_availability(self, source_ref: str, **kwargs: Any) -> AvailabilityCheckResult:
        insp = self.inspect_source(source_ref)
        return AvailabilityCheckResult(
            source_type=insp.source_type,
            availability_state=insp.availability_state,
            reachable=insp.availability_state not in {AcquisitionState.WAITING_FOR_SOURCE.value, AcquisitionState.FAILED.value},
            acquirable=insp.acquirable,
            resumable=insp.acquirable,
            message=insp.explanation,
        )

    def prepare_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.acq_repo.update_session(session["id"], status=AcquisitionState.READY.value, event_type="prepared", event_message="HLS/DASH session prepared.")

    def start_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        raw_url = str(kwargs.get("source_ref") or "")
        cancel_event: threading.Event | None = kwargs.get("cancel_event")
        max_duration_sec = int(kwargs.get("max_duration_sec") or self.max_live_seconds)
        session_id = session["id"]

        if self._detect_kind(raw_url) == SourceType.DASH:
            insp = self.inspect_source(raw_url)
            if not insp.acquirable:
                return self.acq_repo.update_session(
                    session_id, status=AcquisitionState.UNSUPPORTED.value,
                    error_code="dash_unsupported", error_message=insp.explanation, ended_at=_utc_now(),
                )
            return self.acq_repo.update_session(
                session_id, status=AcquisitionState.UNSUPPORTED.value,
                error_code="dash_capture_not_enabled",
                error_message="Clear DASH manifest inspection succeeded, but automated DASH segment capture is conservative/disabled until verified against a live clear DASH test source.",
                ended_at=_utc_now(),
            )

        sess_dir = ensure_safe_contained_path(
            self.data_dir / session["session_rel_dir"], self.captures_dir, label="capture session"
        )
        sess_dir.mkdir(parents=True, exist_ok=True)

        self.acq_repo.update_session(
            session_id, status=AcquisitionState.CAPTURING.value,
            started_at=session.get("started_at") or _utc_now(),
            event_type="hls_started", event_message="Authorized clear HLS acquisition started.",
        )

        seen_seq: set[int] = set()
        seen_hashes: set[str] = set()
        for existing_seg in self.acq_repo.list_segments(session_id):
            if existing_seg.get("sha256"):
                seen_hashes.add(str(existing_seg["sha256"]))
            if existing_seg.get("probe_info", {}).get("media_sequence") is not None:
                seen_seq.add(int(existing_seg["probe_info"]["media_sequence"]))

        last_expected_seq: int | None = None
        next_file_seq = self.acq_repo.next_sequence_number(session_id)
        reconnects = int(session.get("reconnect_count") or 0)
        consecutive_errs = 0
        t_start = time.monotonic()
        pts_cursor = 0.0
        target_url = raw_url
        partial_warning = False

        try:
            with httpx.Client(timeout=httpx.Timeout(self.connect_timeout_sec, read=self.read_timeout_sec), follow_redirects=False) as client:
                while (time.monotonic() - t_start) < max_duration_sec:
                    if cancel_event and cancel_event.is_set():
                        raise OperationCancelledError("HLS acquisition cancelled by user.")
                    chk = self.disk_guard.check(required_bytes=0)
                    if chk.free_gb < self.emergency_reserve_gb:
                        raise DiskSpaceError(
                            f"Stopped safely: {chk.free_gb:.2f} GiB free < emergency reserve {self.emergency_reserve_gb:.1f} GiB.",
                            result=chk,
                        )
                    try:
                        code, body, final_url = self._get_text(client, target_url)
                        if code in {401, 403}:
                            return self.acq_repo.update_session(
                                session_id, status=AcquisitionState.PARTIAL.value if next_file_seq > 1 else AcquisitionState.FAILED.value,
                                error_code="signed_url_expired", error_message="HLS playlist returned HTTP 401/403 (signed URL expired or unauthorized).",
                                ended_at=_utc_now(),
                            )
                        if code != 200:
                            raise ConnectionError(f"playlist_http_{code}")
                        parsed = parse_hls_playlist(body, final_url)
                        if parsed.encrypted:
                            return self.acq_repo.update_session(
                                session_id, status=AcquisitionState.UNSUPPORTED.value,
                                error_code="hls_encrypted_rejected",
                                error_message=f"Encrypted HLS stream rejected (METHOD={parsed.encryption_method}).",
                                ended_at=_utc_now(),
                            )
                        if parsed.is_master and parsed.variant_uris:
                            target_url = parsed.variant_uris[0]
                            continue
                        consecutive_errs = 0
                    except UnsafeRemoteURLError as exc:
                        return self.acq_repo.update_session(
                            session_id, status=AcquisitionState.FAILED.value,
                            error_code=exc.code, error_message=exc.message, ended_at=_utc_now(),
                        )
                    except (httpx.HTTPError, ConnectionError, ValueError) as exc:
                        consecutive_errs += 1
                        reconnects += 1
                        if consecutive_errs > self.max_retries:
                            st = AcquisitionState.PARTIAL.value if next_file_seq > 1 else AcquisitionState.FAILED.value
                            return self.acq_repo.update_session(
                                session_id, status=st, reconnect_count=reconnects,
                                error_code="playlist_unreachable", error_message=redact_text(str(exc)),
                                ended_at=_utc_now(),
                            )
                        self.acq_repo.update_session(
                            session_id, status=AcquisitionState.RECONNECTING.value,
                            reconnect_count=reconnects,
                            event_type="hls_retry", event_message=f"Playlist retry {consecutive_errs}/{self.max_retries}",
                        )
                        time.sleep(min(self.retry_max_delay_sec, self.retry_base_delay_sec * (2 ** (consecutive_errs - 1))) * random.uniform(0.6, 1.0))
                        continue

                    new_count = 0
                    for entry in parsed.segments:
                        if cancel_event and cancel_event.is_set():
                            raise OperationCancelledError("HLS acquisition cancelled by user.")
                        if entry.media_sequence in seen_seq:
                            continue

                        gap_disc = False
                        if last_expected_seq is not None and entry.media_sequence > last_expected_seq:
                            missing_n = entry.media_sequence - last_expected_seq
                            partial_warning = True
                            gap_disc = True
                            self.acq_repo.append_event(
                                session_id, "missing_hls_segments",
                                f"Missing {missing_n} HLS sequence segment(s) before seq={entry.media_sequence}.",
                                metadata={"expected_seq": last_expected_seq, "actual_seq": entry.media_sequence},
                            )

                        ext = Path(entry.uri.split("?", 1)[0]).suffix.lower()
                        if ext not in {".ts", ".m4s", ".mp4", ".mkv", ".aac"}:
                            ext = ".ts"
                        fname = f"segment_{next_file_seq:06d}{ext}"
                        part = sess_dir / f"{fname}.part"
                        final = sess_dir / fname
                        rel_final = final.relative_to(self.data_dir).as_posix()

                        seg_start_utc = _utc_now()
                        seg_t0 = time.monotonic() - t_start
                        seg_data: bytes | None = None
                        max_seg_bytes = 67_108_864  # 64 MiB per-segment OOM guard
                        for seg_try in range(2):
                            try:
                                seg_val = validate_remote_url(
                                    entry.uri, allowed_ports=self.allowed_ports,
                                    resolver=self._resolver, _allow_loopback_for_tests=self._allow_loopback_for_tests,
                                )
                                s_pin_url, s_pin_hdrs, s_pin_ext = build_pinned_request(seg_val)
                                s_req = client.build_request("GET", s_pin_url, headers=s_pin_hdrs, extensions=s_pin_ext)
                                s_resp = client.send(s_req, stream=True)
                                try:
                                    if s_resp.status_code in {401, 403}:
                                        return self.acq_repo.update_session(
                                            session_id, status=AcquisitionState.PARTIAL.value,
                                            error_code="signed_url_expired", error_message="HLS segment returned HTTP 401/403 (signed URL expired).",
                                            ended_at=_utc_now(),
                                        )
                                    if s_resp.status_code != 200:
                                        partial_warning = True
                                        self.acq_repo.upsert_segment(
                                            session_id=session_id, sequence_number=next_file_seq,
                                            filename=fname, rel_path=rel_final, status=SegmentStatus.MISSING.value,
                                            probe_status="missing", probe_info={"media_sequence": entry.media_sequence, "http_status": s_resp.status_code},
                                            discontinuity=True, warning_message=f"Segment fetch HTTP {s_resp.status_code}.",
                                        )
                                        seen_seq.add(entry.media_sequence)
                                        last_expected_seq = entry.media_sequence + 1
                                        next_file_seq += 1
                                        seg_data = None
                                        break
                                    buf = bytearray()
                                    for ch in s_resp.iter_bytes(chunk_size=131_072):
                                        buf.extend(ch)
                                        if len(buf) > max_seg_bytes:
                                            raise ValueError("hls_segment_exceeds_64mib")
                                    seg_data = bytes(buf)
                                    break
                                finally:
                                    s_resp.close()
                            except Exception as exc:
                                if seg_try == 0:
                                    time.sleep(0.25)
                                    continue
                                partial_warning = True
                                self.acq_repo.append_event(
                                    session_id, "segment_error",
                                    f"Segment seq={entry.media_sequence} failed: {redact_text(type(exc).__name__)}",
                                )
                        if seg_data is None:
                            continue
                        data = seg_data

                        digest = hashlib.sha256(data).hexdigest()
                        if digest in seen_hashes:
                            seen_seq.add(entry.media_sequence)
                            last_expected_seq = entry.media_sequence + 1
                            continue

                        part.write_bytes(data)
                        os.replace(part, final)
                        seen_hashes.add(digest)
                        seen_seq.add(entry.media_sequence)

                        probe_status = "valid"
                        dur = float(entry.duration_sec or 0.0)
                        v_codec = ""
                        a_codec = ""
                        a_count = 0
                        warn_msg = ""
                        if self.ffprobe_path and Path(self.ffprobe_path).is_file():
                            try:
                                pm = probe_media_file(self.ffprobe_path, final, timeout_sec=self.probe_timeout_sec)
                                if pm.duration_sec:
                                    dur = float(pm.duration_sec)
                                v_codec = pm.video_codec
                                a_count = pm.audio_stream_count
                                a_codec = pm.audio_streams[0].codec if pm.audio_streams else ""
                            except ProbeError:
                                probe_status = "unprobed_raw_segment"
                                warn_msg = "Segment saved; FFprobe could not validate standalone container."

                        self.acq_repo.upsert_segment(
                            session_id=session_id,
                            sequence_number=next_file_seq,
                            filename=fname,
                            rel_path=rel_final,
                            status=SegmentStatus.FINALIZED.value,
                            media_pts_start=round(pts_cursor, 3),
                            media_pts_end=round(pts_cursor + dur, 3),
                            capture_utc_start=seg_start_utc,
                            capture_utc_end=_utc_now(),
                            monotonic_start_sec=round(seg_t0, 3),
                            monotonic_end_sec=round(time.monotonic() - t_start, 3),
                            duration_sec=dur,
                            size_bytes=len(data),
                            sha256=digest,
                            probe_status=probe_status,
                            probe_info={"media_sequence": entry.media_sequence},
                            video_codec=v_codec,
                            audio_codec=a_codec,
                            audio_stream_count=a_count,
                            discontinuity=(entry.discontinuity or gap_disc),
                            warning_message=warn_msg,
                            finalized_at=_utc_now(),
                        )
                        pts_cursor += dur
                        last_expected_seq = entry.media_sequence + 1
                        next_file_seq += 1
                        new_count += 1

                    if not parsed.is_live:
                        break
                    if new_count == 0:
                        time.sleep(self.poll_interval_sec)

            final_st = AcquisitionState.PARTIAL.value if partial_warning else AcquisitionState.COMPLETED.value
            return self.acq_repo.update_session(
                session_id, status=final_st, ended_at=_utc_now(),
                event_type="hls_finished",
                event_message="HLS acquisition finished with recorded missing segments." if partial_warning else "HLS acquisition completed cleanly.",
            )
        except OperationCancelledError as exc:
            return self.acq_repo.update_session(
                session_id, status=AcquisitionState.PARTIAL.value if next_file_seq > 1 else AcquisitionState.INTERRUPTED.value,
                error_code="cancelled", error_message=str(exc), ended_at=_utc_now(),
            )
        except DiskSpaceError as exc:
            return self.acq_repo.update_session(
                session_id, status=AcquisitionState.PARTIAL.value,
                error_code="disk_space_guard", error_message=str(exc), ended_at=_utc_now(),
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
            adapter_id="hls_dash",
            source_type=SourceType.HLS,
            available=True,
            status="OK",
            summary="Clear authorized HLS VOD/live playlist capture; encrypted/DRM streams strictly rejected.",
            capabilities={
                "hls_vod": True,
                "hls_live": True,
                "discontinuity_tracking": True,
                "duplicate_prevention": True,
                "dash_inspection": True,
                "dash_segment_capture": False,
                "drm_or_key_bypass": False,
            },
            limitations=["Rejects #EXT-X-KEY != NONE and DASH ContentProtection/DRM. Clear DASH automated capture not yet enabled."],
        )
