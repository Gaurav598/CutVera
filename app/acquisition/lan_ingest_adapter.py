"""Optional two-PC LAN SRT ingest adapter verified against installed portable FFmpeg 9.1 protocols."""

from __future__ import annotations

import hashlib
import ipaddress
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _stream_sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(1_048_576)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()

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
from app.logging_setup import redact_text
from app.services.ffprobe import ProbeError, probe_media_file
from app.services.resources import DiskSpaceError, DiskSpaceGuard
from app.storage.paths import ensure_safe_contained_path

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def check_ffmpeg_supports_srt(ffmpeg_path: str) -> bool:
    if not ffmpeg_path or not Path(ffmpeg_path).is_file():
        return False
    try:
        res = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-protocols"],
            capture_output=True, text=True, timeout=10, shell=False,
            creationflags=_CREATE_NO_WINDOW,
        )
        lines = [ln.strip().lower() for ln in res.stdout.splitlines()]
        return "srt" in lines
    except Exception:
        return False


def validate_srt_bind_host(bind_host: str) -> tuple[bool, str]:
    cleaned = str(bind_host or "").strip()
    if not cleaned:
        return False, "Configure an explicit loopback or private LAN interface IP (srt_bind_host)."
    if cleaned in {"0.0.0.0", "::", "*"}:
        return False, "Wildcard bind (0.0.0.0/::) is refused by security policy; pick an explicit LAN interface IP."
    try:
        ip_obj = ipaddress.ip_address(cleaned)
    except ValueError:
        return False, f"srt_bind_host must be an IPv4/IPv6 address, got {cleaned!r}."
    if not (ip_obj.is_loopback or ip_obj.is_private):
        return False, "SRT ingest bind IP must be loopback or private RFC1918 LAN only."
    return True, cleaned


class LanSrtIngestAdapter(SourceAdapter):
    """Stream-copy segmented SRT listener using FFmpeg 9.1 (disabled until explicitly configured)."""

    source_type = SourceType.LAN_SRT

    def __init__(
        self,
        *,
        acq_repo: AcquisitionRepository,
        data_dir: Path,
        captures_dir: Path,
        ffmpeg_path: str,
        ffprobe_path: str,
        disk_guard: DiskSpaceGuard,
        srt_enabled: bool = False,
        default_bind_host: str = "",
        default_port: int = 9000,
        emergency_reserve_gb: float = 12.0,
        probe_timeout_sec: int = 15,
    ) -> None:
        self.acq_repo = acq_repo
        self.data_dir = data_dir.resolve()
        self.captures_dir = captures_dir.resolve()
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self.disk_guard = disk_guard
        self.srt_enabled = bool(srt_enabled)
        self.default_bind_host = default_bind_host
        self.default_port = int(default_port)
        self.emergency_reserve_gb = float(emergency_reserve_gb)
        self.probe_timeout_sec = int(probe_timeout_sec)
        self._srt_supported_cache: bool | None = None
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self._stops: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def srt_supported(self) -> bool:
        if self._srt_supported_cache is None:
            self._srt_supported_cache = check_ffmpeg_supports_srt(self.ffmpeg_path)
        return self._srt_supported_cache

    def validate_source(self, source_ref: str, **kwargs: Any) -> SourceValidationResult:
        if not self.srt_supported():
            return SourceValidationResult(
                valid=False, source_type=self.source_type, error_code="srt_not_in_ffmpeg",
                message="Installed FFmpeg build does not include SRT protocol support. Use OBS recording-directory/shared-folder mode instead.",
                acquirable=False,
            )
        if not self.srt_enabled:
            return SourceValidationResult(
                valid=False, source_type=self.source_type, error_code="srt_disabled",
                message="LAN SRT ingest is disabled by default. Enable [acquisition].srt_enabled with an explicit LAN bind IP.",
                acquirable=False,
            )
        host = str(kwargs.get("bind_host") or self.default_bind_host or source_ref).strip()
        ok, detail = validate_srt_bind_host(host)
        if not ok:
            return SourceValidationResult(
                valid=False, source_type=self.source_type, error_code="invalid_srt_bind", message=detail, acquirable=False
            )
        port = int(kwargs.get("port") or self.default_port)
        return SourceValidationResult(
            valid=True, source_type=self.source_type, source_identifier=f"{detail}:{port}",
            normalized_ref_redacted=f"srt://{detail}:{port}?mode=listener",
            acquirable=True,
            message="SRT listener validated (stream copy -> segmented MKV).",
        )

    def inspect_source(self, source_ref: str, **kwargs: Any) -> SourceInspectionResult:
        val = self.validate_source(source_ref, **kwargs)
        return SourceInspectionResult(
            source_type=self.source_type, source_identifier=val.source_identifier,
            original_ref_redacted=val.normalized_ref_redacted, title="Two-PC LAN SRT Ingest",
            availability_state=AcquisitionState.READY.value if val.valid else AcquisitionState.UNSUPPORTED.value,
            expected_format="mkv", acquirable=val.valid, explanation=val.message,
            alternatives=["Use OBS recording-directory monitoring (same-PC or shared LAN folder) when SRT is not configured."],
        )

    def check_availability(self, source_ref: str, **kwargs: Any) -> AvailabilityCheckResult:
        val = self.validate_source(source_ref, **kwargs)
        return AvailabilityCheckResult(
            source_type=self.source_type,
            availability_state=AcquisitionState.READY.value if val.valid else AcquisitionState.UNSUPPORTED.value,
            reachable=val.valid, acquirable=val.valid, resumable=True, message=val.message,
        )

    def prepare_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.acq_repo.update_session(
            session["id"], status=AcquisitionState.READY.value, event_type="prepared", event_message="SRT LAN ingest ready."
        )

    def start_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        session_id = session["id"]
        bind_host = str(kwargs.get("bind_host") or self.default_bind_host)
        port = int(kwargs.get("port") or self.default_port)
        val = self.validate_source(bind_host, bind_host=bind_host, port=port)
        if not val.valid:
            return self.acq_repo.update_session(
                session_id, status=AcquisitionState.UNSUPPORTED.value,
                error_code=val.error_code, error_message=val.message, ended_at=_utc_now(),
            )
        sess_dir = ensure_safe_contained_path(
            self.data_dir / session["session_rel_dir"], self.captures_dir, label="capture session"
        )
        sess_dir.mkdir(parents=True, exist_ok=True)
        seg_dur = max(5, int(session.get("segment_duration_sec") or 300))
        pattern = str(sess_dir / "segment_%06d.mkv")
        srt_url = f"srt://{bind_host}:{port}?mode=listener&transtype=live"
        cmd = [
            self.ffmpeg_path, "-hide_banner", "-loglevel", "warning",
            "-protocol_whitelist", "srt,udp,tcp,file",
            "-i", srt_url,
            "-map", "0", "-c", "copy",
            "-f", "segment", "-segment_time", str(seg_dur),
            "-segment_start_number", str(self.acq_repo.next_sequence_number(session_id)),
            "-reset_timestamps", "1",
            pattern,
        ]
        stop_ev = kwargs.get("cancel_event") or threading.Event()
        with self._lock:
            self._stops[session_id] = stop_ev
        self.acq_repo.update_session(
            session_id, status=AcquisitionState.WAITING_FOR_SOURCE.value,
            started_at=session.get("started_at") or _utc_now(),
            event_type="srt_listening", event_message=f"Listening on {val.normalized_ref_redacted}.",
        )
        stderr_tail: deque[str] = deque(maxlen=80)

        def _drain_stderr(pipe: Any) -> None:
            try:
                for raw_line in iter(pipe.readline, b""):
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if line:
                        stderr_tail.append(redact_text(line))
            except Exception:
                pass

        finalized_names: set[str] = set()

        def _finalize_ready_segments(*, include_latest: bool) -> None:
            files = sorted(sess_dir.glob("segment_*.mkv"))
            targets = files if include_latest else files[:-1]
            for f in targets:
                if f.name in finalized_names:
                    continue
                try:
                    sz = f.stat().st_size
                except OSError:
                    continue
                if sz <= 0:
                    continue
                try:
                    seq = int(f.stem.split("_")[1])
                except (IndexError, ValueError):
                    continue
                digest = _stream_sha256_file(f)
                dur = 0.0
                v_codec = ""
                a_codec = ""
                a_count = 0
                ps = "valid"
                warn = ""
                if self.ffprobe_path and Path(self.ffprobe_path).is_file():
                    try:
                        pm = probe_media_file(self.ffprobe_path, f, timeout_sec=self.probe_timeout_sec)
                        dur = float(pm.duration_sec or 0.0)
                        v_codec = pm.video_codec
                        a_count = pm.audio_stream_count
                        a_codec = pm.audio_streams[0].codec if pm.audio_streams else ""
                    except ProbeError as exc:
                        ps = "corrupt"
                        warn = exc.message
                self.acq_repo.upsert_segment(
                    session_id=session_id,
                    sequence_number=seq,
                    filename=f.name,
                    rel_path=f.relative_to(self.data_dir).as_posix(),
                    status=SegmentStatus.FINALIZED.value if ps == "valid" else SegmentStatus.CORRUPT.value,
                    capture_utc_end=_utc_now(),
                    duration_sec=dur,
                    size_bytes=sz,
                    sha256=digest,
                    probe_status=ps,
                    video_codec=v_codec,
                    audio_codec=a_codec,
                    audio_stream_count=a_count,
                    warning_message=warn,
                    finalized_at=_utc_now() if ps == "valid" else None,
                )
                finalized_names.add(f.name)

        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                shell=False, creationflags=_CREATE_NO_WINDOW,
            )
            drain_t = threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True)
            drain_t.start()
            with self._lock:
                self._procs[session_id] = proc
            last_scan = 0.0
            while proc.poll() is None and not stop_ev.is_set():
                chk = self.disk_guard.check(required_bytes=0)
                if chk.free_gb < self.emergency_reserve_gb:
                    proc.terminate()
                    raise DiskSpaceError(f"SRT stopped: disk free {chk.free_gb:.2f} GiB below reserve.", result=chk)
                if time.monotonic() - last_scan >= 5.0:
                    last_scan = time.monotonic()
                    _finalize_ready_segments(include_latest=False)
                stop_ev.wait(1.0)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            drain_t.join(timeout=2.0)
        except DiskSpaceError as exc:
            _finalize_ready_segments(include_latest=True)
            return self.acq_repo.update_session(
                session_id, status=AcquisitionState.PARTIAL.value, error_code="disk_space_guard", error_message=str(exc), ended_at=_utc_now()
            )
        except Exception as exc:
            _finalize_ready_segments(include_latest=True)
            return self.acq_repo.update_session(
                session_id, status=AcquisitionState.FAILED.value, error_code="srt_launch_failed", error_message=redact_text(str(exc)), ended_at=_utc_now()
            )
        finally:
            with self._lock:
                self._procs.pop(session_id, None)
                self._stops.pop(session_id, None)

        _finalize_ready_segments(include_latest=True)
        cur = self.acq_repo.get_session(session_id) or {}
        st = AcquisitionState.COMPLETED.value if int(cur.get("total_segments") or 0) > 0 else AcquisitionState.PARTIAL.value
        return self.acq_repo.update_session(
            session_id, status=st, ended_at=_utc_now(),
            event_type="srt_finished",
            event_message=(" | ".join(list(stderr_tail)[-3:]))[:400] if stderr_tail else "SRT listener finished.",
        )

    def get_acquisition_status(self, session_id: str) -> dict[str, Any]:
        return self.acq_repo.get_session(session_id) or {}

    def request_stop(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            ev = self._stops.get(session_id)
            proc = self._procs.get(session_id)
            if ev is not None:
                ev.set()
            if proc is not None and proc.poll() is None:
                proc.terminate()
        return self.acq_repo.get_session(session_id) or {}

    def recover_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.acq_repo.get_session(session["id"]) or {}

    def finalize_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.acq_repo.reconcile_session_totals(session["id"])
        return self.acq_repo.get_session(session["id"]) or {}

    def get_diagnostics(self) -> AdapterDiagnostics:
        has_srt = self.srt_supported()
        if not has_srt:
            st, msg = "UNAVAILABLE", "Portable FFmpeg build lacks SRT protocol support."
        elif not self.srt_enabled:
            st, msg = "NOT CONFIGURED", "FFmpeg 9.1 supports SRT, but LAN SRT ingest is disabled by default (use explicit bind IP)."
        else:
            ok, detail = validate_srt_bind_host(self.default_bind_host)
            st = "OK" if ok else "WARNING"
            msg = f"SRT listener configured on {detail}:{self.default_port}." if ok else detail
        return AdapterDiagnostics(
            adapter_id="lan_srt",
            source_type=self.source_type,
            available=has_srt,
            status=st,  # type: ignore[arg-type]
            summary=msg,
            capabilities={"ffmpeg_srt_protocol": has_srt, "srt_enabled": self.srt_enabled, "wildcard_bind_refused": True},
            limitations=["Alternative: OBS recording-directory / shared LAN folder mode requires zero open listener ports."],
        )
