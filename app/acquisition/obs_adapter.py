"""OBS Studio adapter: WS v5 health/capability/control + finalized recording-directory monitor."""

from __future__ import annotations

import hashlib
import os
import random
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.acquisition.adapter_base import SourceAdapter
from app.acquisition.obs_ws import ObsWebSocketClient, ObsWebSocketError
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
from app.acquisition.url_security import UnsafeRemoteURLError, validate_obs_endpoint
from app.logging_setup import redact_text
from app.services.ffprobe import ProbeError, probe_media_file
from app.services.resources import DiskSpaceError, DiskSpaceGuard
from app.storage.paths import ensure_safe_contained_path, is_symlink_or_reparse_point

_VIDEO_EXTS = frozenset({".mkv", ".mp4", ".mov", ".flv", ".ts", ".m4v", ".webm"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_obs_password_env(password_env: str = "OBS_WEBSOCKET_PASSWORD") -> tuple[str, str | None]:
    """Read OBS WebSocket password from env without logging/returning it elsewhere.

    Checks canonical `password_env` (default `OBS_WEBSOCKET_PASSWORD`) first, then
    falls back to `OBS_PASSWORD` so existing local `.env` files work without rewriting.
    Returns `(secret_value, matched_key_name)`.
    """
    primary = os.environ.get(password_env, "").strip()
    if primary:
        return primary, password_env
    if password_env == "OBS_WEBSOCKET_PASSWORD":
        legacy = os.environ.get("OBS_PASSWORD", "").strip()
        if legacy:
            return legacy, "OBS_PASSWORD"
    return "", None


def probe_obs_environment(*, default_port: int = 4455, password_env: str = "OBS_WEBSOCKET_PASSWORD") -> dict[str, Any]:
    """Read-only OBS installation, WebSocket config & recording-dir probe (NEVER reads or logs passwords)."""
    import json
    import socket
    import subprocess

    exe_path: Path | None = None
    for cand in (
        Path(r"D:\OBS\obs-studio\bin\64bit\obs64.exe"),
        Path(r"C:\Program Files\obs-studio\bin\64bit\obs64.exe"),
        Path(r"D:\Program Files\obs-studio\bin\64bit\obs64.exe"),
        Path(r"C:\Program Files (x86)\obs-studio\bin\64bit\obs64.exe"),
    ):
        if cand.is_file():
            exe_path = cand
            break

    obs_version = ""
    if exe_path is None and os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\OBS Studio") as key:
                root_dir = Path(str(winreg.QueryValueEx(key, "")[0]))
                p = root_dir / "bin" / "64bit" / "obs64.exe"
                if p.is_file():
                    exe_path = p
        except Exception:
            pass
    if exe_path is not None and os.name == "nt":
        try:
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", f"(Get-Item '{exe_path}').VersionInfo.ProductVersion"],
                text=True, timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).strip()
            obs_version = out
        except Exception:
            pass

    running = False
    if os.name == "nt":
        try:
            out = subprocess.check_output(
                ["tasklist", "/FI", "IMAGENAME eq obs64.exe", "/NH"],
                text=True, timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            running = "obs64.exe" in out.lower()
        except Exception:
            pass

    ws_enabled: bool | None = None
    ws_port = int(default_port)
    auth_required: bool | None = None
    appdata = os.environ.get("APPDATA", "")
    ws_cfg_path = Path(appdata) / "obs-studio" / "plugin_config" / "obs-websocket" / "config.json" if appdata else None
    if ws_cfg_path and ws_cfg_path.is_file():
        try:
            cfg_j = json.loads(ws_cfg_path.read_text(encoding="utf-8-sig"))
            ws_enabled = bool(cfg_j.get("server_enabled"))
            if cfg_j.get("server_port"):
                ws_port = int(cfg_j["server_port"])
            auth_required = bool(cfg_j.get("auth_required"))
            # Intentionally DO NOT read or retain server_password!
        except Exception:
            pass

    port_open = False
    try:
        with socket.create_connection(("127.0.0.1", ws_port), timeout=0.6):
            port_open = True
    except OSError:
        port_open = False

    rec_dir = ""
    rec_dir_exists = False
    if appdata:
        prof_dir = Path(appdata) / "obs-studio" / "basic" / "profiles"
        if prof_dir.is_dir():
            for ini in sorted(prof_dir.rglob("basic.ini")):
                try:
                    for line in ini.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
                        if line.startswith("FilePath="):
                            rec_dir = line.split("=", 1)[1].strip().replace("\\\\", "\\")
                            rec_dir_exists = bool(rec_dir) and Path(rec_dir).is_dir()
                            break
                except OSError:
                    continue
                if rec_dir:
                    break

    major_ver = None
    if obs_version:
        try:
            major_ver = int(obs_version.split(".")[0])
        except ValueError:
            pass

    return {
        "installed": exe_path is not None,
        "executable_path": str(exe_path) if exe_path else "",
        "version": obs_version,
        "ws_v5_compatible": (major_ver >= 28) if major_ver is not None else None,
        "running": running,
        "websocket_server_enabled": ws_enabled,
        "websocket_port": ws_port,
        "websocket_port_open": port_open,
        "auth_required": auth_required,
        "env_password_set": bool(_read_obs_password_env(password_env)[0]),
        "recording_dir": rec_dir,
        "recording_dir_exists": rec_dir_exists,
    }


def _stream_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(1_048_576)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


class ObsStudioAdapter(SourceAdapter):
    """Connects to OBS WS v5 (monitoring-only default) and imports finalized split recording segments."""

    source_type = SourceType.OBS_CAPTURE

    def __init__(
        self,
        *,
        acq_repo: AcquisitionRepository,
        data_dir: Path,
        captures_dir: Path,
        ffprobe_path: str,
        disk_guard: DiskSpaceGuard,
        password_env: str = "OBS_WEBSOCKET_PASSWORD",
        allow_control_global: bool = False,
        poll_interval_sec: float = 2.0,
        stability_checks: int = 2,
        emergency_reserve_gb: float = 12.0,
        probe_timeout_sec: int = 15,
    ) -> None:
        self.acq_repo = acq_repo
        self.data_dir = data_dir.resolve()
        self.captures_dir = captures_dir.resolve()
        self.ffprobe_path = ffprobe_path
        self.disk_guard = disk_guard
        self.password_env = password_env
        self.allow_control_global = bool(allow_control_global)
        self.poll_interval_sec = max(0.2, float(poll_interval_sec))
        self.stability_checks = max(1, int(stability_checks))
        self.emergency_reserve_gb = float(emergency_reserve_gb)
        self.probe_timeout_sec = int(probe_timeout_sec)
        # Session-only credential cache in memory (never written to SQLite/disk/logs).
        self._session_passwords: dict[str, str] = {}
        self._stop_events: dict[str, threading.Event] = {}
        self._live_status: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def get_live_status(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            st = self._live_status.get(session_id)
            return dict(st) if st is not None else None

    def preview_recording_directory(
        self,
        recording_dir: Path,
        *,
        known_filenames: set[str] | None = None,
        probe_candidates: bool = True,
        min_stable_age_sec: float = 3.0,
    ) -> dict[str, Any]:
        """Strictly read-only scan of an OBS recording folder to classify finalized vs active files.

        Never copies, moves, renames, or modifies source files.
        """
        target = recording_dir.resolve()
        if not target.exists() or not target.is_dir():
            return {
                "ok": False,
                "error": f"Recording directory does not exist: {target}",
                "recording_dir": str(target),
                "items": [],
                "finalized_count": 0,
                "active_or_unsettled_count": 0,
                "already_imported_count": 0,
                "total_finalized_bytes": 0,
                "compatible_for_concat": False,
                "compatibility_note": "Directory missing.",
            }
        known = known_filenames or set()
        now_ts = time.time()
        raw_entries: list[Path] = []
        for entry in sorted(target.iterdir(), key=lambda p: p.name):
            if not entry.is_file() or is_symlink_or_reparse_point(entry):
                continue
            if entry.suffix.lower() not in _VIDEO_EXTS and not entry.name.lower().endswith(".part"):
                continue
            raw_entries.append(entry)

        # First snapshot for quick double-stat stability check when multiple files exist.
        snap1: dict[str, tuple[int, float]] = {}
        for p in raw_entries:
            try:
                st = p.stat()
                snap1[p.name] = (st.st_size, st.st_mtime)
            except OSError:
                continue
        if any(not p.name.lower().endswith(".part") for p in raw_entries):
            time.sleep(0.2)

        items: list[dict[str, Any]] = []
        valid_codecs: list[tuple[str, str, int]] = []
        total_fin_bytes = 0
        fin_cnt = 0
        act_cnt = 0
        dup_cnt = 0

        for entry in raw_entries:
            if entry.name not in snap1:
                continue
            sz1, mt1 = snap1[entry.name]
            try:
                st2 = entry.stat()
            except OSError:
                continue
            sz2, mt2 = st2.st_size, st2.st_mtime
            age_sec = max(0.0, now_ts - mt2)
            growing = (sz2 != sz1) or (mt2 != mt1)
            is_part = entry.name.lower().endswith(".part")

            readable = False
            if not is_part and sz2 > 0 and not growing:
                try:
                    with open(entry, "rb") as fh:
                        fh.read(64)
                    readable = True
                except OSError:
                    readable = False

            if entry.name in known:
                state = "already_imported"
                reason = "Previously registered in an acquisition session."
                dup_cnt += 1
            elif is_part:
                state = "active_or_unsettled"
                reason = "Temporary .part file (still downloading or writing)."
                act_cnt += 1
            elif sz2 <= 0 or growing or age_sec < min_stable_age_sec or not readable:
                state = "active_or_unsettled"
                reason = (
                    "Empty file." if sz2 <= 0
                    else "File size/mtime changed during scan." if growing
                    else f"Modified {age_sec:.1f}s ago (< {min_stable_age_sec:.0f}s stability window)." if age_sec < min_stable_age_sec
                    else "File locked by writer process."
                )
                act_cnt += 1
            else:
                state = "finalized_candidate"
                reason = "Stable, readable, and closed."

            dur = None
            v_codec = ""
            a_codec = ""
            a_count = 0
            probe_status = "skipped"
            probe_warn = ""
            if state == "finalized_candidate" and probe_candidates and self.ffprobe_path and Path(self.ffprobe_path).is_file():
                try:
                    pm = probe_media_file(self.ffprobe_path, entry, timeout_sec=self.probe_timeout_sec)
                    dur = round(float(pm.duration_sec or 0.0), 3)
                    v_codec = pm.video_codec
                    a_count = pm.audio_stream_count
                    a_codec = pm.audio_streams[0].codec if pm.audio_streams else ""
                    probe_status = "valid"
                    valid_codecs.append((v_codec, a_codec, a_count))
                except ProbeError as exc:
                    probe_status = "corrupt"
                    probe_warn = exc.message
                    state = "invalid"
                    reason = f"FFprobe rejected file: {exc.message}"
                    act_cnt += 1

            if state == "finalized_candidate":
                fin_cnt += 1
                total_fin_bytes += sz2

            items.append(
                {
                    "filename": entry.name,
                    "size_bytes": sz2,
                    "modified_at": datetime.fromtimestamp(mt2, tz=timezone.utc).isoformat(),
                    "age_sec": round(age_sec, 1),
                    "classification": state,
                    "reason": reason,
                    "probe_status": probe_status,
                    "probe_warning": probe_warn,
                    "duration_sec": dur,
                    "video_codec": v_codec,
                    "audio_codec": a_codec,
                    "audio_stream_count": a_count,
                }
            )

        if not valid_codecs:
            compat = fin_cnt > 0 and not probe_candidates
            compat_note = "Probe skipped; compatibility unchecked." if compat else "No probe-verified finalized segments detected."
        else:
            c0 = valid_codecs[0]
            all_match = all(c == c0 for c in valid_codecs[1:])
            compat = all_match
            compat_note = (
                f"All {len(valid_codecs)} finalized segment(s) share compatible codecs ({c0[0]}/{c0[1]}, {c0[2]} audio stream(s))."
                if all_match
                else "Codec/audio-stream mismatch across finalized segments; inspect before consolidating."
            )

        return {
            "ok": True,
            "recording_dir": str(target),
            "items": items,
            "finalized_count": fin_cnt,
            "active_or_unsettled_count": act_cnt,
            "already_imported_count": dup_cnt,
            "total_finalized_bytes": total_fin_bytes,
            "compatible_for_concat": compat,
            "compatibility_note": compat_note,
        }

    def set_session_password(self, profile_id: str, password: str) -> None:
        with self._lock:
            self._session_passwords[profile_id] = password

    def get_password(self, profile_id: str | None = None, explicit: str | None = None) -> str:
        if explicit:
            return explicit
        if profile_id:
            with self._lock:
                if profile_id in self._session_passwords:
                    return self._session_passwords[profile_id]
        pw, _ = _read_obs_password_env(self.password_env)
        return pw

    def test_connection(
        self,
        *,
        host: str,
        port: int,
        allow_remote_lan: bool = False,
        password: str = "",
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            safe_host, safe_port = validate_obs_endpoint(host, port, allow_remote_lan=allow_remote_lan)
        except UnsafeRemoteURLError as exc:
            return {"ok": False, "error_code": exc.code, "message": exc.message}
        pw = password or self.get_password(profile_id)
        try:
            with ObsWebSocketClient(safe_host, safe_port, password=pw, timeout_sec=5.0) as ws:
                caps = ws.get_version()
                rec = ws.get_record_status()
                stream = ws.get_stream_status()
        except ObsWebSocketError as exc:
            return {"ok": False, "error_code": exc.code, "message": exc.message}
        cap_dict = {
            "obs_version": caps.obs_version,
            "obs_websocket_version": caps.obs_websocket_version,
            "rpc_version": caps.rpc_version,
            "supports_split_record_file": caps.supports_split_record_file,
            "platform": caps.platform,
        }
        if profile_id:
            self.acq_repo.update_obs_capabilities(
                profile_id, version=caps.obs_version, rpc_version=caps.rpc_version, capabilities=cap_dict
            )
        return {
            "ok": True,
            "host": safe_host,
            "port": safe_port,
            "capabilities": cap_dict,
            "record_status": {
                "output_active": bool(rec.get("outputActive")),
                "output_paused": bool(rec.get("outputPaused")),
                "output_duration_ms": rec.get("outputDuration"),
                "output_bytes": rec.get("outputBytes"),
            },
            "stream_status": {
                "output_active": bool(stream.get("outputActive")),
                "output_duration_ms": stream.get("outputDuration"),
            },
            "control_mode": "enabled" if self.allow_control_global else "monitoring_only",
        }

    def scan_and_import_directory_once(
        self,
        *,
        session_id: str,
        recording_dir: Path,
        stability_state: dict[str, tuple[int, float, int]],
        imported_src_names: set[str],
        allowed_filenames: set[str] | None = None,
        min_stability_hits: int | None = None,
    ) -> list[dict[str, Any]]:
        """Scan OBS recording directory; import ONLY files whose size stabilized across checks."""
        if not recording_dir.is_dir():
            return []
        session = self.acq_repo.get_session(session_id)
        if session is None:
            return []
        sess_dir = ensure_safe_contained_path(
            self.data_dir / session["session_rel_dir"], self.captures_dir, label="capture session"
        )
        sess_dir.mkdir(parents=True, exist_ok=True)
        imported: list[dict[str, Any]] = []

        for entry in sorted(recording_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_file() or is_symlink_or_reparse_point(entry):
                continue
            if entry.suffix.lower() not in _VIDEO_EXTS:
                continue
            if entry.name.endswith(".part") or entry.name in imported_src_names:
                continue
            if allowed_filenames is not None and entry.name not in allowed_filenames:
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if st.st_size <= 0:
                continue

            req_hits = max(1, int(min_stability_hits)) if min_stability_hits is not None else self.stability_checks
            prev = stability_state.get(entry.name)
            if prev is None or prev[0] != st.st_size or prev[1] != st.st_mtime:
                stability_state[entry.name] = (st.st_size, st.st_mtime, 1)
                if req_hits > 1:
                    continue
            else:
                hits = prev[2] + 1
                stability_state[entry.name] = (st.st_size, st.st_mtime, hits)
                if hits < req_hits:
                    continue

            # Disk guard before copying finalized segment.
            chk = self.disk_guard.check(required_bytes=st.st_size)
            if chk.free_gb < self.emergency_reserve_gb:
                raise DiskSpaceError(
                    f"Stopped OBS import: free disk {chk.free_gb:.2f} GiB below emergency reserve {self.emergency_reserve_gb:.1f} GiB.",
                    result=chk,
                )

            # Confirm writer closed by attempting exclusive/read open & FFprobe validation.
            try:
                with open(entry, "rb") as test_fh:
                    test_fh.read(64)
            except OSError:
                continue

            seq = self.acq_repo.next_sequence_number(session_id)
            fname = f"segment_{seq:06d}{entry.suffix.lower()}"
            part_dst = sess_dir / f"{fname}.part"
            final_dst = sess_dir / fname
            rel_dst = final_dst.relative_to(self.data_dir).as_posix()

            try:
                shutil.copy2(entry, part_dst)
                digest = _stream_sha256(part_dst)
                if self.acq_repo.has_segment_sha256(session_id, digest):
                    part_dst.unlink(missing_ok=True)
                    imported_src_names.add(entry.name)
                    continue
                os.replace(part_dst, final_dst)
            except OSError as exc:
                part_dst.unlink(missing_ok=True)
                self.acq_repo.append_event(session_id, "obs_copy_failed", f"Copy failed for {entry.name}: {redact_text(type(exc).__name__)}")
                continue

            probe_status = "valid"
            dur = 0.0
            v_codec = ""
            a_codec = ""
            a_count = 0
            warn_msg = ""
            if self.ffprobe_path and Path(self.ffprobe_path).is_file():
                try:
                    pm = probe_media_file(self.ffprobe_path, final_dst, timeout_sec=self.probe_timeout_sec)
                    dur = float(pm.duration_sec or 0.0)
                    v_codec = pm.video_codec
                    a_count = pm.audio_stream_count
                    a_codec = pm.audio_streams[0].codec if pm.audio_streams else ""
                except ProbeError as exc:
                    probe_status = "corrupt"
                    warn_msg = exc.message

            seg_rec = self.acq_repo.upsert_segment(
                session_id=session_id,
                sequence_number=seq,
                filename=fname,
                rel_path=rel_dst,
                status=SegmentStatus.FINALIZED.value if probe_status == "valid" else SegmentStatus.CORRUPT.value,
                capture_utc_start=datetime.fromtimestamp(st.st_ctime, tz=timezone.utc).isoformat(),
                capture_utc_end=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                duration_sec=dur,
                size_bytes=final_dst.stat().st_size,
                sha256=digest,
                probe_status=probe_status,
                probe_info={"obs_source_filename": entry.name},
                video_codec=v_codec,
                audio_codec=a_codec,
                audio_stream_count=a_count,
                warning_message=warn_msg,
                finalized_at=_utc_now() if probe_status == "valid" else None,
            )
            imported_src_names.add(entry.name)
            imported.append(seg_rec)
            self.acq_repo.append_event(session_id, "obs_segment_imported", f"Finalized OBS segment {fname} ({dur:.1f}s).")
        return imported

    def validate_source(self, source_ref: str, **kwargs: Any) -> SourceValidationResult:
        raw_ref = str(source_ref or "").strip()
        if raw_ref.lower().startswith(("ws://", "wss://")):
            from urllib.parse import urlparse
            parsed = urlparse(raw_ref)
            raw_host = parsed.hostname or ""
            raw_port = parsed.port or int(kwargs.get("port") or 4455)
        else:
            raw_host = raw_ref
            raw_port = int(kwargs.get("port") or 4455)
        host = str(kwargs.get("host") or raw_host or "127.0.0.1")
        port = raw_port
        allow_lan = bool(kwargs.get("allow_remote_lan", False))
        try:
            safe_host, safe_port = validate_obs_endpoint(host, port, allow_remote_lan=allow_lan)
        except UnsafeRemoteURLError as exc:
            return SourceValidationResult(
                valid=False, source_type=self.source_type, error_code=exc.code, message=exc.message, acquirable=False
            )
        return SourceValidationResult(
            valid=True,
            source_type=self.source_type,
            source_identifier=f"{safe_host}:{safe_port}",
            normalized_ref_redacted=f"ws://{safe_host}:{safe_port}",
            acquirable=True,
            message="OBS endpoint validated (authentication required; monitoring-only default).",
        )

    def inspect_source(self, source_ref: str, **kwargs: Any) -> SourceInspectionResult:
        res = self.test_connection(
            host=str(kwargs.get("host") or source_ref or "127.0.0.1"),
            port=int(kwargs.get("port") or 4455),
            allow_remote_lan=bool(kwargs.get("allow_remote_lan", False)),
            password=str(kwargs.get("password") or ""),
            profile_id=kwargs.get("profile_id"),
        )
        return SourceInspectionResult(
            source_type=self.source_type,
            source_identifier=str(source_ref),
            original_ref_redacted=str(source_ref),
            title="OBS Studio Capture",
            availability_state=AcquisitionState.READY.value if res.get("ok") else AcquisitionState.WAITING_FOR_SOURCE.value,
            expected_format="mkv",
            acquirable=bool(res.get("ok")),
            explanation="Connected to OBS WebSocket v5." if res.get("ok") else str(res.get("message", "OBS unreachable.")),
            metadata=res,
        )

    def check_availability(self, source_ref: str, **kwargs: Any) -> AvailabilityCheckResult:
        insp = self.inspect_source(source_ref, **kwargs)
        return AvailabilityCheckResult(
            source_type=self.source_type,
            availability_state=insp.availability_state,
            reachable=insp.acquirable,
            acquirable=insp.acquirable,
            resumable=True,
            message=insp.explanation,
        )

    def prepare_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.acq_repo.update_session(
            session["id"], status=AcquisitionState.READY.value, event_type="prepared", event_message="OBS capture session ready."
        )

    def start_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        session_id = session["id"]
        profile = kwargs.get("obs_profile") or {}
        host = str(profile.get("host") or "127.0.0.1")
        port = int(profile.get("port") or 4455)
        allow_lan = bool(profile.get("allow_remote_lan", False))
        control_ok = self.allow_control_global and bool(profile.get("control_enabled", False))
        start_rec = bool(kwargs.get("start_obs_recording", False))
        rec_dir_raw = str(profile.get("recording_dir") or "").strip()
        rec_dir = Path(rec_dir_raw) if rec_dir_raw else None
        pw = self.get_password(profile.get("id"), kwargs.get("session_password"))
        on_complete_cb = kwargs.get("on_complete_callback")

        stop_ev = kwargs.get("cancel_event") or threading.Event()
        with self._lock:
            self._stop_events[session_id] = stop_ev
            self._live_status[session_id] = {
                "obs_connection_state": "connecting",
                "record_active": False,
                "record_paused": False,
                "record_duration_ms": 0,
                "record_bytes": 0,
                "stream_active": False,
                "control_mode": "enabled" if control_ok else "monitoring_only",
                "recording_dir": str(rec_dir) if rec_dir else "",
                "last_checked_at": _utc_now(),
            }

        try:
            safe_host, safe_port = validate_obs_endpoint(host, port, allow_remote_lan=allow_lan)
        except UnsafeRemoteURLError as exc:
            return self.acq_repo.update_session(
                session_id, status=AcquisitionState.FAILED.value, error_code=exc.code, error_message=exc.message, ended_at=_utc_now()
            )

        if start_rec and not control_ok:
            return self.acq_repo.update_session(
                session_id,
                status=AcquisitionState.FAILED.value,
                error_code="obs_control_disabled",
                error_message="OBS recording control is disabled (monitoring-only default). Enable control in config.toml and the OBS profile.",
                ended_at=_utc_now(),
            )

        self.acq_repo.update_session(
            session_id, status=AcquisitionState.CAPTURING.value,
            started_at=session.get("started_at") or _utc_now(),
            event_type="obs_started", event_message=f"Monitoring OBS at {safe_host}:{safe_port} (control={'on' if control_ok else 'off'}).",
        )

        # Optional explicit StartRecord (never touches user broadcast stream!).
        if start_rec and control_ok:
            try:
                with ObsWebSocketClient(safe_host, safe_port, password=pw, timeout_sec=5.0) as ws:
                    ws.start_record()
            except ObsWebSocketError as exc:
                return self.acq_repo.update_session(
                    session_id, status=AcquisitionState.FAILED.value, error_code=exc.code, error_message=exc.message, ended_at=_utc_now()
                )

        stability_state: dict[str, tuple[int, float, int]] = {}
        imported_names: set[str] = {
            str(s.get("probe_info", {}).get("obs_source_filename", ""))
            for s in self.acq_repo.list_segments(session_id)
            if s.get("probe_info", {}).get("obs_source_filename")
        }
        reconnects = int(session.get("reconnect_count") or 0)
        ws_backoff = 0
        try:
            while not stop_ev.is_set():
                if rec_dir is not None:
                    self.scan_and_import_directory_once(
                        session_id=session_id,
                        recording_dir=rec_dir,
                        stability_state=stability_state,
                        imported_src_names=imported_names,
                    )
                try:
                    with ObsWebSocketClient(safe_host, safe_port, password=pw, timeout_sec=3.0) as ws:
                        rec_st = ws.get_record_status()
                        str_st = ws.get_stream_status()
                    with self._lock:
                        self._live_status[session_id] = {
                            "obs_connection_state": "connected",
                            "record_active": bool(rec_st.get("outputActive")),
                            "record_paused": bool(rec_st.get("outputPaused")),
                            "record_duration_ms": int(rec_st.get("outputDuration") or 0),
                            "record_bytes": int(rec_st.get("outputBytes") or 0),
                            "stream_active": bool(str_st.get("outputActive")),
                            "control_mode": "enabled" if control_ok else "monitoring_only",
                            "recording_dir": str(rec_dir) if rec_dir else "",
                            "last_checked_at": _utc_now(),
                        }
                    ws_backoff = 0
                except ObsWebSocketError:
                    ws_backoff += 1
                    reconnects += 1
                    with self._lock:
                        prev_ls = self._live_status.get(session_id, {})
                        self._live_status[session_id] = {
                            **prev_ls,
                            "obs_connection_state": "reconnecting",
                            "last_checked_at": _utc_now(),
                        }
                    self.acq_repo.update_session(
                        session_id, status=AcquisitionState.RECONNECTING.value,
                        reconnect_count=reconnects,
                        event_type="obs_reconnect", event_message=f"OBS WS unreachable; backoff attempt {ws_backoff}.",
                    )
                    stop_ev.wait(min(30.0, 1.0 * (2 ** min(5, ws_backoff - 1))) * random.uniform(0.6, 1.0))
                    continue
                stop_ev.wait(self.poll_interval_sec)

            # Graceful stop: NEVER calls StopStream! Only stops recording if user explicitly enabled control AND started it.
            if start_rec and control_ok:
                try:
                    with ObsWebSocketClient(safe_host, safe_port, password=pw, timeout_sec=5.0) as ws:
                        ws.stop_record()
                except ObsWebSocketError:
                    pass
            if rec_dir is not None:
                # Final sweep to import finalized file after stop.
                self.scan_and_import_directory_once(
                    session_id=session_id, recording_dir=rec_dir,
                    stability_state=stability_state, imported_src_names=imported_names,
                )
            cur = self.acq_repo.get_session(session_id) or {}
            st = AcquisitionState.COMPLETED.value if int(cur.get("total_segments") or 0) > 0 else AcquisitionState.PARTIAL.value
            final_sess = self.acq_repo.update_session(
                session_id, status=st, ended_at=_utc_now(), event_type="obs_stopped",
                event_message="OBS session stopped gracefully (broadcast stream untouched).",
            )
            if callable(on_complete_cb) and st == AcquisitionState.COMPLETED.value:
                try:
                    on_complete_cb(final_sess)
                except Exception as cb_exc:
                    self.acq_repo.append_event(
                        session_id, "auto_handoff_failed", f"Post-capture handoff failed: {redact_text(type(cb_exc).__name__)}"
                    )
            return final_sess
        except DiskSpaceError as exc:
            return self.acq_repo.update_session(session_id, status=AcquisitionState.PARTIAL.value, error_code="disk_space_guard", error_message=str(exc), ended_at=_utc_now())
        finally:
            with self._lock:
                self._stop_events.pop(session_id, None)
                if session_id in self._live_status:
                    self._live_status[session_id]["obs_connection_state"] = "disconnected"
                    self._live_status[session_id]["record_active"] = False
                    self._live_status[session_id]["last_checked_at"] = _utc_now()

    def get_acquisition_status(self, session_id: str) -> dict[str, Any]:
        return self.acq_repo.get_session(session_id) or {}

    def request_stop(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            ev = self._stop_events.get(session_id)
            if ev is not None:
                ev.set()
        return self.acq_repo.update_session(
            session_id, status=AcquisitionState.FINALIZING.value, event_type="stop_requested", event_message="Graceful OBS stop requested (broadcast stream will remain running)."
        )

    def recover_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.acq_repo.update_session(
            session["id"], status=AcquisitionState.RECOVERY_REQUIRED.value,
            event_type="obs_recovery_checked", event_message="Reconciled finalized OBS segments; verify recording folder before resuming.",
        )

    def finalize_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.acq_repo.reconcile_session_totals(session["id"])
        return self.acq_repo.get_session(session["id"]) or {}

    def get_diagnostics(self) -> AdapterDiagnostics:
        pw_val, _ = _read_obs_password_env(self.password_env)
        has_env_pw = bool(pw_val)
        env = probe_obs_environment(password_env=self.password_env)
        if env["websocket_server_enabled"] and env["websocket_port_open"] and has_env_pw:
            status = "OK"
        elif env["installed"] and env["websocket_server_enabled"] is False:
            status = "NOT CONFIGURED"
        elif env["installed"]:
            status = "WARNING" if not has_env_pw else "OK"
        else:
            status = "NOT CONFIGURED"
        return AdapterDiagnostics(
            adapter_id="obs_studio",
            source_type=self.source_type,
            available=bool(env["installed"]),
            status=status,
            summary="OBS WebSocket v5 client (zero extra deps) + finalized recording-directory monitor.",
            capabilities={
                "websocket_v5": True,
                "split_record_runtime_gate": "obsWebSocketVersion >= 5.5.0",
                "monitoring_only_default": not self.allow_control_global,
                "obs_allow_control_global": self.allow_control_global,
                "never_stops_broadcast_stream": True,
                **env,
            },
            limitations=[
                "Passwords are never read from OBS config or stored in SQLite; set OBS_WEBSOCKET_PASSWORD in KEY=VALUE env format or provide per-session.",
                "Keep authentication enabled and bind OBS WebSocket strictly to localhost (127.0.0.1).",
            ],
        )
