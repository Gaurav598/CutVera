"""Unified SourceAcquisitionService facade coordinating all Phase 8 adapters & recovery."""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any

from app.acquisition.adapter_base import SourceAdapter
from app.acquisition.consolidation import consolidate_session_to_media
from app.acquisition.hls_dash_adapter import HlsDashAdapter
from app.acquisition.http_adapter import DirectHttpMediaAdapter
from app.acquisition.lan_ingest_adapter import LanSrtIngestAdapter
from app.acquisition.local_adapter import LocalFileAdapter
from app.acquisition.obs_adapter import ObsStudioAdapter
from app.acquisition.repository import AcquisitionRepository
from app.acquisition.schemas import (
    AcquisitionState,
    AdapterDiagnostics,
    AuthorizationBasis,
    AvailabilityCheckResult,
    CaptureTopology,
    SourceInspectionResult,
    SourceType,
    SourceValidationResult,
)
from app.acquisition.youtube_adapter import YouTubeReferenceAdapter, parse_youtube_video_id
from app.config import AppConfig
from app.services.media_ingest import MediaIngestService, MediaRepository
from app.services.resources import DiskSpaceGuard, ResourceManager
from app.services.runtime import probe_disk
from app.storage.database import Database


def infer_source_type(source_ref: str) -> SourceType:
    raw = str(source_ref or "").strip()
    low = raw.lower()
    if low.startswith("srt://"):
        return SourceType.LAN_SRT
    if low.startswith("ws://") or low.startswith("wss://"):
        return SourceType.OBS_CAPTURE
    if low.startswith("http://") or low.startswith("https://"):
        vid, _ = parse_youtube_video_id(raw)
        if vid is not None or "youtube.com" in low or "youtu.be" in low:
            return SourceType.YOUTUBE_REF
        path_only = low.split("?", 1)[0]
        if path_only.endswith(".m3u8"):
            return SourceType.HLS
        if path_only.endswith(".mpd"):
            return SourceType.DASH
        return SourceType.DIRECT_HTTP
    return SourceType.LOCAL_FILE


class SourceAcquisitionService:
    """Single facade for source inspection, authorization audit, capture sessions & crash recovery."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: Database,
        ingest_service: MediaIngestService,
        media_repo: MediaRepository,
        base_dir: Path | None = None,
        resources: ResourceManager | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.base_dir = base_dir
        self.data_dir = config.resolved_data_dir(base_dir)
        self.captures_dir = config.resolved_captures_dir(base_dir)
        self.captures_dir.mkdir(parents=True, exist_ok=True)
        self.ingest_service = ingest_service
        self.media_repo = media_repo
        self.resources = resources or ResourceManager.from_config(config)
        self.disk_guard = DiskSpaceGuard.from_config(config, base_dir)
        self.repo = AcquisitionRepository(db)

        acq = config.acquisition
        self.local_adapter = LocalFileAdapter(
            ingest_service=ingest_service, media_repo=media_repo, acq_repo=self.repo
        )
        self.youtube_adapter = YouTubeReferenceAdapter(
            acq_repo=self.repo, api_key_env=acq.youtube_api_key_env
        )
        self.http_adapter = DirectHttpMediaAdapter(
            acq_repo=self.repo,
            data_dir=self.data_dir,
            captures_dir=self.captures_dir,
            ffprobe_path=config.ffmpeg.ffprobe_path,
            disk_guard=self.disk_guard,
            allowed_ports=tuple(acq.allowed_remote_ports),
            connect_timeout_sec=acq.connect_timeout_sec,
            read_timeout_sec=acq.read_timeout_sec,
            max_retries=acq.max_retries,
            retry_base_delay_sec=acq.retry_base_delay_sec,
            retry_max_delay_sec=acq.retry_max_delay_sec,
            max_download_bytes=acq.max_download_bytes,
            emergency_reserve_gb=acq.emergency_reserve_gb,
            probe_timeout_sec=config.ffmpeg.probe_timeout_sec,
        )
        self.hls_adapter = HlsDashAdapter(
            acq_repo=self.repo,
            data_dir=self.data_dir,
            captures_dir=self.captures_dir,
            ffprobe_path=config.ffmpeg.ffprobe_path,
            disk_guard=self.disk_guard,
            allowed_ports=tuple(acq.allowed_remote_ports),
            connect_timeout_sec=acq.connect_timeout_sec,
            read_timeout_sec=acq.read_timeout_sec,
            max_retries=acq.max_retries,
            retry_base_delay_sec=acq.retry_base_delay_sec,
            retry_max_delay_sec=acq.retry_max_delay_sec,
            poll_interval_sec=acq.hls_poll_interval_sec,
            max_live_seconds=acq.hls_max_live_seconds,
            emergency_reserve_gb=acq.emergency_reserve_gb,
            probe_timeout_sec=config.ffmpeg.probe_timeout_sec,
        )
        self.obs_adapter = ObsStudioAdapter(
            acq_repo=self.repo,
            data_dir=self.data_dir,
            captures_dir=self.captures_dir,
            ffprobe_path=config.ffmpeg.ffprobe_path,
            disk_guard=self.disk_guard,
            password_env=acq.obs_password_env,
            allow_control_global=acq.obs_allow_control,
            poll_interval_sec=acq.obs_poll_interval_sec,
            stability_checks=acq.obs_stability_checks,
            emergency_reserve_gb=acq.emergency_reserve_gb,
            probe_timeout_sec=config.ffmpeg.probe_timeout_sec,
        )
        self.srt_adapter = LanSrtIngestAdapter(
            acq_repo=self.repo,
            data_dir=self.data_dir,
            captures_dir=self.captures_dir,
            ffmpeg_path=config.ffmpeg.ffmpeg_path,
            ffprobe_path=config.ffmpeg.ffprobe_path,
            disk_guard=self.disk_guard,
            srt_enabled=acq.srt_enabled,
            default_bind_host=acq.srt_bind_host,
            default_port=acq.srt_port,
            emergency_reserve_gb=acq.emergency_reserve_gb,
            probe_timeout_sec=config.ffmpeg.probe_timeout_sec,
        )
        self._adapters: dict[SourceType, SourceAdapter] = {
            SourceType.LOCAL_FILE: self.local_adapter,
            SourceType.YOUTUBE_REF: self.youtube_adapter,
            SourceType.DIRECT_HTTP: self.http_adapter,
            SourceType.HLS: self.hls_adapter,
            SourceType.DASH: self.hls_adapter,
            SourceType.OBS_CAPTURE: self.obs_adapter,
            SourceType.LAN_SRT: self.srt_adapter,
        }
        # In-memory raw source refs & cancel tokens (signed URLs never stored unredacted in SQLite).
        self._lock = threading.Lock()
        self._active_refs: dict[str, str] = {}
        self._cancel_events: dict[str, threading.Event] = {}

    def adapter_for(self, source_type: SourceType) -> SourceAdapter:
        return self._adapters[source_type]

    def validate_source(self, source_ref: str, *, source_type: SourceType | None = None, **kwargs: Any) -> SourceValidationResult:
        st = source_type or infer_source_type(source_ref)
        return self.adapter_for(st).validate_source(source_ref, **kwargs)

    def inspect_source(
        self,
        source_ref: str,
        *,
        source_type: SourceType | None = None,
        client_id: str | None = None,
        project_id: str | None = None,
        persist_reference: bool = False,
        authorization_basis: AuthorizationBasis = AuthorizationBasis.UNSPECIFIED,
        authorization_note: str = "",
    ) -> dict[str, Any]:
        st = source_type or infer_source_type(source_ref)
        insp: SourceInspectionResult = self.adapter_for(st).inspect_source(source_ref)
        out: dict[str, Any] = insp.model_dump()
        if persist_reference:
            src = self.repo.create_source(
                source_type=insp.source_type.value,
                source_identifier=insp.source_identifier or "unknown",
                original_ref=source_ref,
                title=insp.title,
                client_id=client_id,
                project_id=project_id,
                authorization_basis=authorization_basis.value,
                authorization_note=authorization_note,
                availability_state=insp.availability_state,
                expected_format=insp.expected_format,
                metadata=insp.metadata,
            )
            out["source_record"] = src
        return out

    def check_availability(self, source_ref: str, *, source_type: SourceType | None = None) -> AvailabilityCheckResult:
        st = source_type or infer_source_type(source_ref)
        return self.adapter_for(st).check_availability(source_ref)

    def create_session(
        self,
        *,
        source_type: SourceType,
        source_ref: str,
        title: str = "",
        client_id: str | None = None,
        project_id: str | None = None,
        authorization_basis: AuthorizationBasis,
        authorization_acknowledged: bool = False,
        authorization_note: str = "",
        segment_duration_sec: int | None = None,
        capture_topology: CaptureTopology | None = None,
    ) -> dict[str, Any]:
        if source_type != SourceType.YOUTUBE_REF and not authorization_acknowledged:
            raise ValueError("Explicit authorization acknowledgement is required before creating an acquisition session.")
        if authorization_basis == AuthorizationBasis.UNSPECIFIED and source_type != SourceType.YOUTUBE_REF:
            raise ValueError("Select a valid authorization basis before acquiring media.")

        adapter = self.adapter_for(source_type)
        val = adapter.validate_source(source_ref)
        if not val.valid:
            raise ValueError(f"{val.error_code}: {val.message}")

        self.disk_guard.ensure_writable(required_bytes=0)
        src = self.repo.create_source(
            source_type=source_type.value,
            source_identifier=val.source_identifier or "source",
            original_ref=source_ref,
            title=title or val.source_identifier,
            client_id=client_id,
            project_id=project_id,
            authorization_basis=authorization_basis.value,
            authorization_note=authorization_note,
            availability_state=AcquisitionState.READY.value if val.acquirable else AcquisitionState.UNSUPPORTED.value,
            metadata=val.metadata,
        )
        sess_id = str(uuid.uuid4())
        rel_dir = f"captures/{sess_id}"
        (self.captures_dir / sess_id).mkdir(parents=True, exist_ok=True)
        topo = capture_topology or (
            CaptureTopology.LOCAL_FILE if source_type == SourceType.LOCAL_FILE
            else CaptureTopology.SAME_PC_OBS if source_type == SourceType.OBS_CAPTURE
            else CaptureTopology.TWO_PC_LAN_SRT if source_type == SourceType.LAN_SRT
            else CaptureTopology.DIRECT_URL
        )
        session = self.repo.create_session(
            session_id=sess_id,
            source_id=src["id"],
            client_id=client_id,
            project_id=project_id,
            source_type=source_type.value,
            source_ref=source_ref,
            capture_topology=topo.value,
            session_rel_dir=rel_dir,
            segment_duration_sec=segment_duration_sec or self.config.acquisition.segment_duration_sec,
            container_format=self.config.acquisition.container_format,
            status=AcquisitionState.READY.value if val.acquirable else AcquisitionState.UNSUPPORTED.value,
        )
        self.repo.record_authorization(
            source_id=src["id"],
            session_id=sess_id,
            client_id=client_id,
            project_id=project_id,
            authorization_basis=authorization_basis.value,
            operator_note=authorization_note,
        )
        with self._lock:
            self._active_refs[sess_id] = source_ref
        return session

    def start_session_async(
        self,
        session_id: str,
        *,
        obs_profile: dict[str, Any] | None = None,
        start_obs_recording: bool = False,
        session_password: str | None = None,
        max_duration_sec: int | None = None,
        on_complete_callback: Any | None = None,
    ) -> dict[str, Any]:
        session = self.repo.get_session(session_id)
        if session is None:
            raise KeyError("Acquisition session not found.")
        st = SourceType(session["source_type"])
        adapter = self.adapter_for(st)
        ev = threading.Event()
        with self._lock:
            self._cancel_events[session_id] = ev
            raw_ref = self._active_refs.get(session_id, "")

        def _worker() -> None:
            try:
                adapter.start_acquisition(
                    session,
                    source_ref=raw_ref,
                    obs_profile=obs_profile,
                    start_obs_recording=start_obs_recording,
                    session_password=session_password,
                    max_duration_sec=max_duration_sec,
                    cancel_event=ev,
                    on_complete_callback=on_complete_callback,
                )
            finally:
                with self._lock:
                    self._cancel_events.pop(session_id, None)

        threading.Thread(target=_worker, name=f"ac-acq-{session_id[:8]}", daemon=True).start()
        return self.repo.get_session(session_id) or session

    def known_obs_filenames(self) -> set[str]:
        """Collect all previously imported OBS source filenames across sessions (idempotency)."""
        known: set[str] = set()
        for sess in self.repo.list_sessions(limit=200):
            if sess.get("source_type") != SourceType.OBS_CAPTURE.value:
                continue
            for seg in self.repo.list_segments(sess["id"]):
                pi = seg.get("probe_info") or {}
                fn = pi.get("obs_source_filename")
                if fn:
                    known.add(str(fn))
        return known

    def scan_existing_obs_recordings(
        self,
        *,
        recording_dir: str,
        probe_candidates: bool = True,
    ) -> dict[str, Any]:
        if not recording_dir or not recording_dir.strip():
            raise ValueError("Recording directory path is required.")
        return self.obs_adapter.preview_recording_directory(
            Path(recording_dir.strip()),
            known_filenames=self.known_obs_filenames(),
            probe_candidates=probe_candidates,
        )

    def ingest_existing_obs_recordings(
        self,
        *,
        obs_profile: dict[str, Any] | None,
        recording_dir: str,
        selected_filenames: list[str] | None,
        title: str,
        client_id: str | None,
        project_id: str | None,
        authorization_basis: AuthorizationBasis,
        authorization_acknowledged: bool,
        authorization_note: str,
        auto_consolidate: bool = False,
        pipeline_orchestrator: Any | None = None,
        enqueue_pipeline_on_complete: bool = False,
        unattended_policy_confirmed: bool = False,
    ) -> dict[str, Any]:
        if not recording_dir or not recording_dir.strip():
            raise ValueError("Recording directory path is required.")
        if enqueue_pipeline_on_complete and not unattended_policy_confirmed:
            raise ValueError("Explicit confirmation is required before enabling automatic AI pipeline handoff.")

        rec_path = Path(recording_dir.strip())
        known = self.known_obs_filenames()
        preview = self.obs_adapter.preview_recording_directory(
            rec_path, known_filenames=known, probe_candidates=True
        )
        if not preview.get("ok"):
            raise ValueError(str(preview.get("error") or "Recording directory unavailable."))

        eligible = {
            item["filename"]
            for item in preview["items"]
            if item["classification"] == "finalized_candidate"
        }
        if selected_filenames is not None:
            requested = {n.strip() for n in selected_filenames if n and n.strip()}
            targets = eligible & requested
        else:
            targets = eligible
        if not targets:
            raise ValueError("No new finalized, probe-verified recording segments matched your selection.")

        host = str((obs_profile or {}).get("host") or "127.0.0.1")
        port = int((obs_profile or {}).get("port") or 4455)
        topo = (
            CaptureTopology.TWO_PC_LAN_FOLDER
            if (obs_profile or {}).get("topology") == "two_pc_lan"
            else CaptureTopology.SAME_PC_OBS
        )
        sess = self.create_session(
            source_type=SourceType.OBS_CAPTURE,
            source_ref=host,
            title=title or "Existing OBS Recording Ingest",
            client_id=client_id,
            project_id=project_id,
            authorization_basis=authorization_basis,
            authorization_acknowledged=authorization_acknowledged,
            authorization_note=authorization_note,
            segment_duration_sec=int((obs_profile or {}).get("auto_split_hint_sec") or 300),
            capture_topology=topo,
        )
        sid = sess["id"]
        # Seed stability map after preview's double-stat + FFprobe validation, then re-verify inside import.
        stability_state: dict[str, tuple[int, float, int]] = {}
        imported_names: set[str] = set()
        imported = self.obs_adapter.scan_and_import_directory_once(
            session_id=sid,
            recording_dir=rec_path,
            stability_state=stability_state,
            imported_src_names=imported_names,
            allowed_filenames=targets,
            min_stability_hits=1,
        )
        self.repo.reconcile_session_totals(sid)
        final_status = AcquisitionState.COMPLETED.value if imported else AcquisitionState.PARTIAL.value
        self.repo.update_session(
            sid,
            status=final_status,
            started_at=sess.get("created_at"),
            ended_at=sess.get("created_at") if not imported else None,
            event_type="existing_obs_ingested",
            event_message=f"Ingested {len(imported)} finalized OBS segment(s) (originals untouched).",
        )
        if imported:
            from datetime import datetime, timezone
            self.repo.update_session(sid, ended_at=datetime.now(timezone.utc).isoformat())

        consolidation = None
        pipeline_run = None
        if auto_consolidate and imported:
            consolidation = self.consolidate_session(sid)
            media_id = consolidation.get("media_asset_id")
            if media_id and project_id:
                try:
                    from app.workspace.repository import WorkspaceRepository
                    WorkspaceRepository(self.db).attach_media(project_id, media_id)
                except Exception:
                    pass
            if enqueue_pipeline_on_complete and pipeline_orchestrator is not None and media_id:
                pipeline_run = self.hand_off_session_to_pipeline(
                    sid,
                    pipeline_orchestrator=pipeline_orchestrator,
                    project_id=project_id,
                    run_async=True,
                    confirmed=True,
                )

        return {
            "session": self.repo.get_session(sid),
            "imported_count": len(imported),
            "consolidation": consolidation,
            "pipeline_run": pipeline_run,
            "manifest": self.repo.export_manifest(sid),
        }

    def hand_off_session_to_pipeline(
        self,
        session_id: str,
        *,
        pipeline_orchestrator: Any,
        project_id: str | None = None,
        rule_pack_id: str | None = None,
        run_async: bool = True,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Hand a consolidated acquisition asset to the existing Phase 7 orchestrator (no auto-render)."""
        if not confirmed:
            raise ValueError("Explicit operator confirmation is required before submitting to the AI pipeline.")
        session = self.repo.get_session(session_id)
        if session is None:
            raise KeyError("Acquisition session not found.")
        media_id = session.get("media_asset_id")
        if not media_id:
            raise ValueError("Consolidate the recording into a Media Library asset before processing with AI.")
        eff_pid = project_id or session.get("project_id")
        if eff_pid:
            try:
                from app.workspace.repository import WorkspaceRepository
                WorkspaceRepository(self.db).attach_media(eff_pid, media_id)
            except Exception:
                pass
        overrides: dict[str, Any] = {"enable_ai_advisory": False}
        if rule_pack_id:
            overrides["rule_pack_id"] = rule_pack_id
        run = pipeline_orchestrator.create_media_run(
            media_asset_id=media_id,
            project_id=eff_pid,
            policy_overrides=overrides,
        )
        self.repo.append_event(
            session_id,
            "pipeline_handoff",
            f"Submitted media asset {media_id[:8]} to Phase 7 pipeline run {run['id'][:8]} (human approval preserved).",
        )
        if run_async:
            def _bg() -> None:
                try:
                    pipeline_orchestrator.execute_run(run["id"], render_selected=False)
                except Exception:
                    pass
            threading.Thread(target=_bg, name=f"ac-pipe-{run['id'][:8]}", daemon=True).start()
            return run
        return pipeline_orchestrator.execute_run(run["id"], render_selected=False)

    def start_session_sync(
        self,
        session_id: str,
        *,
        max_duration_sec: int | None = None,
    ) -> dict[str, Any]:
        session = self.repo.get_session(session_id)
        if session is None:
            raise KeyError("Acquisition session not found.")
        st = SourceType(session["source_type"])
        adapter = self.adapter_for(st)
        with self._lock:
            raw_ref = self._active_refs.get(session_id, "")
        return adapter.start_acquisition(session, source_ref=raw_ref, max_duration_sec=max_duration_sec)

    def stop_session(self, session_id: str) -> dict[str, Any]:
        session = self.repo.get_session(session_id)
        if session is None:
            raise KeyError("Acquisition session not found.")
        with self._lock:
            ev = self._cancel_events.get(session_id)
            if ev is not None:
                ev.set()
        return self.adapter_for(SourceType(session["source_type"])).request_stop(session_id)

    def recover_session(self, session_id: str, *, resume_capture: bool = False) -> dict[str, Any]:
        session = self.repo.get_session(session_id)
        if session is None:
            raise KeyError("Acquisition session not found.")
        self.repo.reconcile_session_totals(session_id)
        if resume_capture:
            return self.start_session_async(session_id)
        return self.adapter_for(SourceType(session["source_type"])).recover_acquisition(session)

    def consolidate_session(self, session_id: str) -> dict[str, Any]:
        return consolidate_session_to_media(
            session_id=session_id,
            acq_repo=self.repo,
            ingest_service=self.ingest_service,
            ffmpeg_path=self.config.ffmpeg.ffmpeg_path,
            disk_guard=self.disk_guard,
            data_dir=self.data_dir,
            captures_dir=self.captures_dir,
        )

    def get_diagnostics(self) -> dict[str, Any]:
        disk = probe_disk(self.captures_dir)
        adapters: list[AdapterDiagnostics] = [
            self.local_adapter.get_diagnostics(),
            self.youtube_adapter.get_diagnostics(),
            self.http_adapter.get_diagnostics(),
            self.hls_adapter.get_diagnostics(),
            self.obs_adapter.get_diagnostics(),
            self.srt_adapter.get_diagnostics(),
        ]
        return {
            "disk": {
                "volume": disk.target if disk else str(self.captures_dir),
                "free_gb": disk.free_gb if disk else None,
                "total_gb": disk.total_gb if disk else None,
                "warn_gb": self.config.limits.disk_warn_gb,
                "emergency_reserve_gb": self.config.acquisition.emergency_reserve_gb,
            },
            "segment_defaults": {
                "segment_duration_sec": self.config.acquisition.segment_duration_sec,
                "container_format": self.config.acquisition.container_format,
            },
            "operational": self.repo.get_operational_summary(),
            "adapters": [a.model_dump() for a in adapters],
        }
