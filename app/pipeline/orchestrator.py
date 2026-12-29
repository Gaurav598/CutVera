"""Phase 7 RecordedVideoPipelineOrchestrator (Stages A–J, resumable, idempotent, batch-isolated).

Composes existing Phase 2–6 services directly without duplicating processing logic.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from app.config import AppConfig
from app.detection.pipeline import DetectionPipeline
from app.detection.repository import DetectionRepository
from app.pipeline.checkpoints import verify_checkpoint_valid
from app.pipeline.policies import (
    ProcessingPolicy,
    build_policy_for_project,
    select_recommended_candidates,
)
from app.pipeline.repositories import PipelineRepository
from app.pipeline.stages import (
    PIPELINE_VERSION,
    STAGE_DEPENDENTS,
    STAGE_PROGRESS_MAP,
    PipelineRunStatus,
    PipelineStage,
    compute_stage_fingerprints,
    invalidated_stages,
)
from app.rendering.pipeline import RenderPipeline
from app.rendering.repository import RenderRepository
from app.services.media_ingest import MediaRepository, stream_sha256
from app.services.resources import DiskSpaceGuard, OperationCancelledError, ResourceManager
from app.storage.cache import AnalysisCache
from app.storage.database import Database
from app.storage.paths import ensure_safe_contained_path
from app.transcription.audio import probe_audio_tracks
from app.transcription.pipeline import TranscriptionPipeline
from app.transcription.repository import TranscriptionRepository
from app.transcription.whisper_engine import TranscriptionSettings
from app.workspace.deliveries import DeliveryService
from app.workspace.editor_service import EditorService
from app.workspace.repository import WorkspaceRepository


class PipelineConflictError(RuntimeError):
    """Raised when a duplicate active pipeline run already exists for the target."""


class PipelineNotFoundError(KeyError):
    """Raised when a pipeline run ID does not exist."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RecordedVideoPipelineOrchestrator:
    """Executes the full Client -> Project -> Media -> ... -> Delivery recorded-video pipeline."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: Database,
        base_dir: Path | None = None,
        resources: ResourceManager | None = None,
        cache: AnalysisCache | None = None,
        transcription_pipeline: TranscriptionPipeline | None = None,
        detection_pipeline: DetectionPipeline | None = None,
        render_pipeline: RenderPipeline | None = None,
        delivery_service: DeliveryService | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.base_dir = base_dir
        self.data_dir = config.resolved_data_dir(base_dir)
        self.originals_dir = config.resolved_media_originals_dir(base_dir)
        self.renders_dir = config.resolved_renders_dir(base_dir)
        self.resources = resources or ResourceManager.from_config(config)
        self.cache = cache or AnalysisCache.from_config(config, db, base_dir)
        self.disk_guard = DiskSpaceGuard.from_config(config, base_dir)

        self.media_repo = MediaRepository(db)
        self.tx_repo = TranscriptionRepository(db)
        self.det_repo = DetectionRepository(db)
        self.render_repo = RenderRepository(db)
        self.ws_repo = WorkspaceRepository(db)
        self.pipeline_repo = PipelineRepository(db)

        self.tx_pipeline = transcription_pipeline or TranscriptionPipeline(
            config=config, db=db, base_dir=base_dir, resources=self.resources, cache=self.cache
        )
        self.det_pipeline = detection_pipeline or DetectionPipeline(
            config=config, db=db, base_dir=base_dir, resources=self.resources, cache=self.cache
        )
        self.render_pipeline = render_pipeline or RenderPipeline(
            config=config, db=db, base_dir=base_dir, resources=self.resources
        )
        self.delivery_service = delivery_service or DeliveryService(
            config=config, db=db, base_dir=base_dir
        )
        self.editor_service = EditorService(
            config=config, db=db, base_dir=base_dir, resources=self.resources
        )

        self._lock = threading.Lock()
        self._cancel_tokens: dict[str, threading.Event] = {}

    def register_cancel_token(self, run_id: str) -> threading.Event:
        with self._lock:
            ev = self._cancel_tokens.get(run_id)
            if ev is None:
                ev = threading.Event()
                self._cancel_tokens[run_id] = ev
            return ev

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        run = self.pipeline_repo.get_run(run_id)
        if run is None:
            raise PipelineNotFoundError(f"Pipeline run not found: {run_id}")
        with self._lock:
            ev = self._cancel_tokens.get(run_id)
            if ev is not None:
                ev.set()
        if run["status"] in {"completed", "cancelled"}:
            return run
        return self.pipeline_repo.update_run(
            run_id,
            status=PipelineRunStatus.CANCELLED.value,
            error_code="cancelled",
            error_message="Pipeline run cancelled by user.",
            completed_at=_utc_now(),
        )

    def _build_policy_and_fps(
        self,
        *,
        project: dict[str, Any] | None,
        media_sha256: str,
        audio_stream_index: int | None,
        overrides: dict[str, Any] | None,
    ) -> tuple[ProcessingPolicy, dict[str, str], str]:
        defaults = {
            "required_output_script": self.config.transcription.required_output_script,
            "whisper_model": self.config.transcription.default_model,
            "enable_vad": self.config.vad.enabled,
            "export_profile_id": self.config.render.default_export_profile,
            "layout_mode": self.config.render.default_layout,
            "profanity_masking": self.config.captions.profanity_masking,
            "words_per_group": self.config.captions.words_per_group,
        }
        policy = build_policy_for_project(project=project, config_defaults=defaults, overrides=overrides)
        fps = compute_stage_fingerprints(
            media_sha256=media_sha256,
            selected_audio_stream_index=audio_stream_index,
            transcription_cfg={
                "model": policy.whisper_model,
                "language": policy.preferred_language,
                "script": policy.required_output_script,
                "vad": policy.enable_vad,
                "beam": self.config.transcription.beam_size,
            },
            detection_cfg={
                "rule_pack": policy.rule_pack_id,
                "scoring_v": self.config.scoring.scoring_version,
                "advisory": policy.enable_ai_advisory,
            },
            candidate_policy_cfg={
                "target": policy.target_clip_count,
                "min_dur": policy.min_duration_sec,
                "max_dur": policy.max_duration_sec,
                "min_score": policy.min_editorial_score,
                "min_conf": policy.min_confidence,
                "min_sep": policy.min_separation_sec,
                "cats": policy.allowed_categories,
            },
            edit_style_cfg={
                "brand_id": policy.brand_profile_id,
                "brand_version": policy.brand_profile_version,
                "layout": policy.layout_mode,
                "wpg": policy.words_per_group,
                "mask": policy.profanity_masking,
            },
            export_cfg={
                "export_profile_id": policy.export_profile_id,
                "encoder": self.config.render.encoder,
            },
        )
        cfg_fp = hashlib.sha256(json.dumps(fps, sort_keys=True).encode("utf-8")).hexdigest()[:24]
        return policy, fps, cfg_fp

    def create_media_run(
        self,
        *,
        media_asset_id: str,
        project_id: str | None = None,
        audio_stream_index: int | None = None,
        policy_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        existing = self.pipeline_repo.find_active_run(
            project_id=project_id, media_asset_id=media_asset_id, is_batch=False
        )
        if existing is not None:
            raise PipelineConflictError(f"Active pipeline run already exists: {existing['id']}")

        asset = self.media_repo.get_by_id(media_asset_id)
        if asset is None:
            raise ValueError(f"Media asset not found: {media_asset_id}")
        project = self.ws_repo.get_project(project_id) if project_id else None
        if project_id and project is None:
            raise ValueError(f"Project not found: {project_id}")

        policy, fps, cfg_fp = self._build_policy_and_fps(
            project=project,
            media_sha256=asset.sha256,
            audio_stream_index=audio_stream_index,
            overrides=policy_overrides,
        )
        policy_id = self.pipeline_repo.save_policy(policy)
        return self.pipeline_repo.create_run(
            project_id=project_id,
            client_id=project["client_id"] if project else None,
            media_asset_id=media_asset_id,
            media_sha256=asset.sha256,
            pipeline_version=PIPELINE_VERSION,
            policy_id=policy_id,
            config_fingerprint=cfg_fp,
            stage_fingerprints=fps,
            selected_audio_stream_index=audio_stream_index,
            is_batch=False,
        )

    def create_project_batch_run(
        self,
        *,
        project_id: str,
        policy_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        existing = self.pipeline_repo.find_active_run(
            project_id=project_id, media_asset_id=None, is_batch=True
        )
        if existing is not None:
            raise PipelineConflictError(f"Active batch run already exists for project: {existing['id']}")
        project = self.ws_repo.get_project(project_id)
        if project is None:
            raise ValueError(f"Project not found: {project_id}")
        media_ids = [str(m["id"]) for m in (project.get("media") or [])]
        if not media_ids:
            raise ValueError("Project has no attached source media to process.")

        policy, fps, cfg_fp = self._build_policy_and_fps(
            project=project,
            media_sha256="batch:" + ",".join(sorted(media_ids))[:56],
            audio_stream_index=None,
            overrides=policy_overrides,
        )
        policy_id = self.pipeline_repo.save_policy(policy)
        return self.pipeline_repo.create_run(
            project_id=project_id,
            client_id=project["client_id"],
            media_asset_id=None,
            media_sha256=None,
            pipeline_version=PIPELINE_VERSION,
            policy_id=policy_id,
            config_fingerprint=cfg_fp,
            stage_fingerprints=fps,
            is_batch=True,
            batch_media_ids=media_ids,
        )

    def execute_run(
        self,
        run_id: str,
        *,
        audio_stream_index: int | None = None,
        selected_work_item_ids: Sequence[str] = (),
        render_selected: bool = False,
        policy_overrides: dict[str, Any] | None = None,
        on_stage: Callable[[str, float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        run = self.pipeline_repo.get_run(run_id)
        if run is None:
            raise PipelineNotFoundError(f"Pipeline run not found: {run_id}")
        if run["is_batch"]:
            return self._execute_batch(run, render_selected=render_selected, cancel_event=cancel_event)
        return self._execute_single_media(
            run,
            override_audio_stream=audio_stream_index,
            selected_work_item_ids=selected_work_item_ids,
            render_selected=render_selected,
            policy_overrides=policy_overrides,
            on_stage=on_stage,
            cancel_event=cancel_event,
        )

    def retry_stage(
        self,
        run_id: str,
        stage: PipelineStage,
        *,
        render_selected: bool = False,
        selected_work_item_ids: Sequence[str] = (),
    ) -> dict[str, Any]:
        run = self.pipeline_repo.get_run(run_id)
        if run is None:
            raise PipelineNotFoundError(f"Pipeline run not found: {run_id}")
        to_clear = [stage, *STAGE_DEPENDENTS.get(stage, ())]
        self.pipeline_repo.invalidate_checkpoints(run_id, to_clear, media_asset_id=run["media_asset_id"])
        self.pipeline_repo.update_run(
            run_id,
            status=PipelineRunStatus.QUEUED.value,
            error_code=None,
            error_message=None,
            waiting_reason=None,
        )
        return self.execute_run(
            run_id,
            render_selected=render_selected,
            selected_work_item_ids=selected_work_item_ids,
        )

    def _find_compatible_transcript(self, media_id: str, stream_idx: int, policy: ProcessingPolicy) -> str | None:
        txs = self.tx_repo.list_transcriptions(media_asset_id=media_id, limit=25)
        for tx in txs:
            if (
                tx.audio_stream_index == stream_idx
                and tx.model_name == policy.whisper_model
                and tx.required_output_script == policy.required_output_script
                and tx.status in {"completed", "review_required", "approved"}
            ):
                return tx.id
        return None

    def _execute_batch(
        self,
        run: dict[str, Any],
        *,
        render_selected: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        run_id = run["id"]
        token = cancel_event or self.register_cancel_token(run_id)
        self.pipeline_repo.update_run(
            run_id, status=PipelineRunStatus.RUNNING.value, started_at=run["started_at"] or _utc_now(),
            error_code=None, error_message=None,
        )
        items = run.get("batch_items") or []
        completed = 0
        failed = 0
        waiting = 0
        pol_rec = self.pipeline_repo.get_policy(run["policy_id"]) if run.get("policy_id") else None
        batch_overrides = dict(pol_rec["policy"]) if pol_rec else None
        if batch_overrides is not None:
            batch_overrides.pop("policy_key", None)
            batch_overrides.pop("version", None)
        for idx, item in enumerate(items):
            if token.is_set():
                return self.pipeline_repo.update_run(run_id, status=PipelineRunStatus.CANCELLED.value, completed_at=_utc_now())
            mid = str(item["media_asset_id"])
            if item["status"] == "completed":
                completed += 1
                continue
            self.pipeline_repo.update_batch_item(run_id, mid, status="running", started_at=_utc_now())
            try:
                child = self.create_media_run(
                    media_asset_id=mid,
                    project_id=run["project_id"],
                    policy_overrides=batch_overrides,
                )
                res = self.execute_run(child["id"], render_selected=render_selected, cancel_event=token)
                st = res["status"]
                if st == "waiting_for_input":
                    waiting += 1
                    self.pipeline_repo.update_batch_item(
                        run_id, mid, status="waiting_for_input", current_stage=res["current_stage"],
                        transcription_id=res["transcription_id"], detection_run_id=res["detection_run_id"],
                    )
                elif st in {"completed", "paused"}:
                    completed += 1
                    self.pipeline_repo.update_batch_item(
                        run_id, mid, status="completed", current_stage=res["current_stage"],
                        transcription_id=res["transcription_id"], detection_run_id=res["detection_run_id"],
                        candidate_count=len(res.get("candidate_ids") or []), completed_at=_utc_now(),
                    )
                else:
                    failed += 1
                    self.pipeline_repo.update_batch_item(
                        run_id, mid, status="failed", current_stage=res["current_stage"],
                        error_code=res["error_code"], error_message=res["error_message"], completed_at=_utc_now(),
                    )
            except Exception as exc:
                failed += 1
                self.pipeline_repo.update_batch_item(
                    run_id, mid, status="failed", error_code=type(exc).__name__, error_message=str(exc), completed_at=_utc_now(),
                )
            pct = ((idx + 1) / max(1, len(items))) * 100.0
            self.pipeline_repo.update_run(run_id, progress=pct)

        if run["project_id"]:
            self.pipeline_repo.refresh_project_summary(run["project_id"])

        final_status = (
            PipelineRunStatus.WAITING_FOR_INPUT.value
            if waiting > 0 and failed == 0
            else (PipelineRunStatus.FAILED.value if failed == len(items) else PipelineRunStatus.COMPLETED.value)
        )
        return self.pipeline_repo.update_run(
            run_id,
            status=final_status,
            waiting_reason="batch_items_awaiting_input" if waiting > 0 else None,
            progress=100.0 if waiting == 0 else run["progress"],
            completed_at=_utc_now() if final_status in {"completed", "failed"} else None,
        )

    def _execute_single_media(
        self,
        run: dict[str, Any],
        *,
        override_audio_stream: int | None = None,
        selected_work_item_ids: Sequence[str] = (),
        render_selected: bool = False,
        policy_overrides: dict[str, Any] | None = None,
        on_stage: Callable[[str, float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        run_id = run["id"]
        media_id = str(run["media_asset_id"])
        project_id = run["project_id"]
        token = cancel_event or self.register_cancel_token(run_id)
        project = self.ws_repo.get_project(project_id) if project_id else None
        pol_rec = self.pipeline_repo.get_policy(run["policy_id"]) if run.get("policy_id") else None
        base_policy = ProcessingPolicy.model_validate(pol_rec["policy"]) if pol_rec else build_policy_for_project(project=project, config_defaults={})
        eff_overrides = base_policy.model_dump()
        if policy_overrides:
            for k, v in policy_overrides.items():
                if v is not None and k in ProcessingPolicy.model_fields:
                    eff_overrides[k] = v
        policy = ProcessingPolicy.model_validate(eff_overrides)
        policy_id_to_store = run.get("policy_id")
        if policy_overrides:
            policy_id_to_store = self.pipeline_repo.save_policy(policy)

        # Compute fresh fingerprints & surgically invalidate only changed downstream stages!
        eff_audio = override_audio_stream if override_audio_stream is not None else run["selected_audio_stream_index"]
        asset = self.media_repo.get_by_id(media_id)
        if asset is None:
            self.pipeline_repo.record_error(
                pipeline_run_id=run_id, media_asset_id=media_id,
                stage_name=PipelineStage.SOURCE_VALIDATION.value,
                error_code="media_missing", error_message="Source media record no longer exists.", recoverable=False,
            )
            return self.pipeline_repo.update_run(
                run_id, status=PipelineRunStatus.FAILED.value, current_stage=PipelineStage.SOURCE_VALIDATION.value,
                error_code="media_missing", error_message="Source media record no longer exists.",
            )

        _, next_fps, next_cfg_fp = self._build_policy_and_fps(
            project=project,
            media_sha256=asset.sha256,
            audio_stream_index=eff_audio,
            overrides=policy.model_dump(),
        )
        prev_fps = run.get("stage_fingerprints") or {}
        if prev_fps and prev_fps != next_fps:
            stale = invalidated_stages(prev_fps, next_fps)
            self.pipeline_repo.invalidate_checkpoints(run_id, stale, media_asset_id=media_id)
        self.pipeline_repo.update_run(
            run_id,
            status=PipelineRunStatus.RUNNING.value,
            started_at=run["started_at"] or _utc_now(),
            policy_id=policy_id_to_store,
            config_fingerprint=next_cfg_fp,
            stage_fingerprints=next_fps,
            selected_audio_stream_index=eff_audio,
            error_code=None,
            error_message=None,
            waiting_reason=None,
            waiting_payload={},
        )

        checkpoints = self.pipeline_repo.get_checkpoints(run_id, media_asset_id=media_id)

        def _check_cancel(stage: PipelineStage) -> None:
            if token.is_set():
                raise OperationCancelledError(f"Cancelled before/during stage '{stage.value}'.")

        def _cp_ok(st: PipelineStage) -> tuple[bool, dict[str, Any]]:
            cp = checkpoints.get(st.value)
            ok, _ = verify_checkpoint_valid(
                stage=st, checkpoint=cp, expected_fingerprint=next_fps[st.value],
                db=self.db, data_dir=self.data_dir, originals_dir=self.originals_dir, renders_dir=self.renders_dir,
            )
            return ok, (cp or {}).get("artifact_refs", {})

        def _fail(st: PipelineStage, code: str, msg: str, stage_run_id: str, t0: float, recoverable: bool = True) -> dict[str, Any]:
            self.pipeline_repo.finish_stage(stage_run_id=stage_run_id, status="failed", duration_sec=time.monotonic() - t0, progress=0.0, error_code=code, error_message=msg)
            self.pipeline_repo.record_error(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, error_code=code, error_message=msg, recoverable=recoverable)
            if project_id:
                self.pipeline_repo.refresh_project_summary(project_id)
            return self.pipeline_repo.update_run(
                run_id, status=PipelineRunStatus.FAILED.value, current_stage=st.value,
                error_code=code, error_message=msg,
            )

        def _mark_waiting(st: PipelineStage, reason: str, payload: dict[str, Any], stage_run_id: str, t0: float) -> dict[str, Any]:
            self.pipeline_repo.finish_stage(stage_run_id=stage_run_id, status="waiting_for_input", duration_sec=time.monotonic() - t0, progress=STAGE_PROGRESS_MAP[st])
            if project_id:
                self.pipeline_repo.refresh_project_summary(project_id)
            return self.pipeline_repo.update_run(
                run_id, status=PipelineRunStatus.WAITING_FOR_INPUT.value, current_stage=st.value,
                waiting_reason=reason, waiting_payload=payload, progress=STAGE_PROGRESS_MAP[st],
            )

        try:
            # --- Stage A: Source Validation ---
            st = PipelineStage.SOURCE_VALIDATION
            _check_cancel(st)
            ok, refs = _cp_ok(st)
            if not ok:
                t0 = time.monotonic()
                srid = self.pipeline_repo.start_stage(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, fingerprint=next_fps[st.value])
                self.pipeline_repo.update_run(run_id, current_stage=st.value)
                try:
                    src_path = ensure_safe_contained_path(self.data_dir / asset.managed_rel_path, self.originals_dir, label="source media")
                    if not src_path.is_file():
                        return _fail(st, "source_deleted", "Source media file is missing on disk.", srid, t0, recoverable=False)
                    actual_sha, _ = stream_sha256(src_path, cancel_event=token)
                    if actual_sha != asset.sha256:
                        return _fail(st, "source_hash_mismatch", "Source media content hash no longer matches DB record.", srid, t0, recoverable=False)
                    self.disk_guard.ensure_writable(required_bytes=50_000_000)
                except Exception as exc:
                    return _fail(st, type(exc).__name__, str(exc), srid, t0)
                refs = {"managed_rel_path": asset.managed_rel_path, "sha256": asset.sha256}
                self.pipeline_repo.save_checkpoint(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, fingerprint=next_fps[st.value], source_media_sha256=asset.sha256, artifact_refs=refs)
                self.pipeline_repo.finish_stage(stage_run_id=srid, status="completed", duration_sec=time.monotonic() - t0, artifact_refs=refs)
                self.pipeline_repo.update_run(run_id, progress=STAGE_PROGRESS_MAP[st])
                if on_stage:
                    on_stage(st.value, STAGE_PROGRESS_MAP[st])
                checkpoints = self.pipeline_repo.get_checkpoints(run_id, media_asset_id=media_id)

            # --- Stage B: Audio Selection ---
            st = PipelineStage.AUDIO_SELECTION
            _check_cancel(st)
            ok, refs = _cp_ok(st)
            if not ok:
                t0 = time.monotonic()
                srid = self.pipeline_repo.start_stage(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, fingerprint=next_fps[st.value])
                self.pipeline_repo.update_run(run_id, current_stage=st.value)
                src_path = ensure_safe_contained_path(self.data_dir / asset.managed_rel_path, self.originals_dir, label="source media")
                try:
                    tracks = probe_audio_tracks(
                        self.config.ffmpeg.ffprobe_path, src_path,
                        timeout_sec=self.config.ffmpeg.probe_timeout_sec,
                        max_output_bytes=self.config.ffmpeg.max_output_bytes,
                        resources=self.resources,
                    )
                except Exception as exc:
                    return _fail(st, "audio_probe_failed", str(exc), srid, t0)
                if not tracks:
                    return _fail(st, "no_audio_stream", "Video contains no usable audio stream for transcription.", srid, t0, recoverable=False)

                if eff_audio is not None:
                    if not any(t.stream_index == eff_audio for t in tracks):
                        return _fail(st, "invalid_audio_stream", f"Selected audio stream {eff_audio} does not exist.", srid, t0)
                    sel_idx = eff_audio
                    reason = "explicit_user_selection"
                elif len(tracks) == 1:
                    sel_idx = tracks[0].stream_index
                    reason = "single_audio_stream_auto_selected"
                else:
                    return _mark_waiting(
                        st,
                        "audio_track_selection_required",
                        {
                            "message": "Multiple audio streams found. Select the creator microphone or primary mix track to resume.",
                            "tracks": [
                                {"stream_index": t.stream_index, "codec": t.codec, "channels": t.channels, "language": t.language, "title": t.title}
                                for t in tracks
                            ],
                        },
                        srid,
                        t0,
                    )
                eff_audio = sel_idx
                # Recompute downstream fingerprints with locked stream index.
                _, next_fps, next_cfg_fp = self._build_policy_and_fps(
                    project=project, media_sha256=asset.sha256, audio_stream_index=eff_audio, overrides=policy.model_dump(),
                )
                refs = {"stream_index": sel_idx, "reason": reason}
                self.pipeline_repo.save_checkpoint(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, fingerprint=next_fps[st.value], source_media_sha256=asset.sha256, artifact_refs=refs)
                self.pipeline_repo.finish_stage(stage_run_id=srid, status="completed", duration_sec=time.monotonic() - t0, artifact_refs=refs)
                self.pipeline_repo.update_run(
                    run_id, selected_audio_stream_index=sel_idx, audio_selection_reason=reason,
                    stage_fingerprints=next_fps, config_fingerprint=next_cfg_fp, progress=STAGE_PROGRESS_MAP[st],
                )
                if on_stage:
                    on_stage(st.value, STAGE_PROGRESS_MAP[st])
                checkpoints = self.pipeline_repo.get_checkpoints(run_id, media_asset_id=media_id)
            else:
                eff_audio = int(refs["stream_index"])

            # --- Stage C: Transcription ---
            st = PipelineStage.TRANSCRIPTION
            _check_cancel(st)
            ok, refs = _cp_ok(st)
            if not ok:
                t0 = time.monotonic()
                srid = self.pipeline_repo.start_stage(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, fingerprint=next_fps[st.value])
                self.pipeline_repo.update_run(run_id, current_stage=st.value)
                reused_tx = self._find_compatible_transcript(media_id, int(eff_audio), policy)
                if reused_tx:
                    tx_id = reused_tx
                    tx_status = "reused_existing"
                else:
                    try:
                        settings = TranscriptionSettings(
                            model_name=policy.whisper_model,
                            device=self.config.transcription.device,
                            cuda_compute_type=self.config.transcription.cuda_compute_type,
                            cpu_compute_type=self.config.transcription.cpu_compute_type,
                            language=None if policy.preferred_language in {"auto", "hinglish"} else policy.preferred_language,
                            beam_size=self.config.transcription.beam_size,
                            patience=self.config.transcription.patience,
                            temperature=self.config.transcription.temperature,
                            word_timestamps=self.config.transcription.word_timestamps,
                            required_output_script=policy.required_output_script,
                            chunk_duration_sec=self.config.transcription.chunk_duration_sec,
                            chunk_overlap_sec=self.config.transcription.chunk_overlap_sec,
                            unload_after_job=self.config.transcription.unload_after_job,
                            cpu_threads=self.config.transcription.cpu_threads,
                        )
                        tx_res = self.tx_pipeline.run(
                            media_id, audio_stream_index=int(eff_audio), settings=settings,
                            vad_enabled=policy.enable_vad, cancel_event=token,
                        )
                        tx_id = tx_res.transcription.id
                        tx_status = "cache_hit" if tx_res.cache_hit else "completed"
                    except OperationCancelledError:
                        raise
                    except Exception as exc:
                        return _fail(st, type(exc).__name__, str(exc), srid, t0)
                refs = {"transcription_id": tx_id, "mode": tx_status}
                self.pipeline_repo.save_checkpoint(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, fingerprint=next_fps[st.value], source_media_sha256=asset.sha256, artifact_refs=refs)
                self.pipeline_repo.finish_stage(stage_run_id=srid, status="completed", duration_sec=time.monotonic() - t0, artifact_refs=refs)
                self.pipeline_repo.update_run(run_id, transcription_id=tx_id, progress=STAGE_PROGRESS_MAP[st])
                if on_stage:
                    on_stage(st.value, STAGE_PROGRESS_MAP[st])
                checkpoints = self.pipeline_repo.get_checkpoints(run_id, media_asset_id=media_id)
            else:
                tx_id = str(refs["transcription_id"])

            # --- Stage D: Moment Detection (Deterministic L1, AI disabled by default) ---
            st = PipelineStage.MOMENT_DETECTION
            _check_cancel(st)
            ok, refs = _cp_ok(st)
            if not ok:
                t0 = time.monotonic()
                srid = self.pipeline_repo.start_stage(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, fingerprint=next_fps[st.value])
                self.pipeline_repo.update_run(run_id, current_stage=st.value)
                try:
                    det_res = self.det_pipeline.run(
                        media_id,
                        transcript_id=tx_id,
                        rule_pack_id=policy.rule_pack_id,
                        extract_audio=True,
                        enable_ai_advisory=policy.enable_ai_advisory,
                        cancel_event=token,
                    )
                    det_id = det_res.run.id
                except OperationCancelledError:
                    raise
                except Exception as exc:
                    return _fail(st, type(exc).__name__, str(exc), srid, t0)
                refs = {"detection_run_id": det_id, "candidate_count": det_res.candidate_count}
                self.pipeline_repo.save_checkpoint(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, fingerprint=next_fps[st.value], source_media_sha256=asset.sha256, artifact_refs=refs)
                self.pipeline_repo.finish_stage(stage_run_id=srid, status="completed", duration_sec=time.monotonic() - t0, artifact_refs=refs)
                self.pipeline_repo.update_run(run_id, detection_run_id=det_id, progress=STAGE_PROGRESS_MAP[st])
                if on_stage:
                    on_stage(st.value, STAGE_PROGRESS_MAP[st])
                checkpoints = self.pipeline_repo.get_checkpoints(run_id, media_asset_id=media_id)
            else:
                det_id = str(refs["detection_run_id"])

            # --- Stage E: Candidate Preparation & Policy Selection (no auto-render!) ---
            st = PipelineStage.CANDIDATE_PREPARATION
            _check_cancel(st)
            ok, refs = _cp_ok(st)
            if not ok:
                t0 = time.monotonic()
                srid = self.pipeline_repo.start_stage(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, fingerprint=next_fps[st.value])
                self.pipeline_repo.update_run(run_id, current_stage=st.value)
                cands = self.det_repo.list_candidates(det_id, limit=200)
                rec = select_recommended_candidates(cands, policy)
                wi_ids: list[str] = []
                cand_ids: list[str] = []
                for c in cands:
                    cand_ids.append(str(c["id"]))
                    wi = self.ws_repo.create_or_get_work_item_from_candidate(str(c["id"]), project_id=project_id)
                    wi_ids.append(str(wi["id"]))
                refs = {
                    "candidate_ids": cand_ids,
                    "work_item_ids": wi_ids,
                    "recommended_candidate_ids": list(rec.recommended_ids),
                    "review_only_candidate_ids": list(rec.review_only_ids),
                }
                self.pipeline_repo.save_checkpoint(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, fingerprint=next_fps[st.value], source_media_sha256=asset.sha256, artifact_refs=refs)
                self.pipeline_repo.finish_stage(stage_run_id=srid, status="completed", duration_sec=time.monotonic() - t0, artifact_refs=refs)
                self.pipeline_repo.update_run(
                    run_id, candidate_ids=cand_ids, work_item_ids=wi_ids, progress=STAGE_PROGRESS_MAP[st],
                )
                if on_stage:
                    on_stage(st.value, STAGE_PROGRESS_MAP[st])
                checkpoints = self.pipeline_repo.get_checkpoints(run_id, media_asset_id=media_id)
            else:
                wi_ids = list(refs.get("work_item_ids") or [])

            # Check if rendering & QA checkpoints are already valid (resume after approval).
            r_ok, r_refs = _cp_ok(PipelineStage.RENDERING)
            q_ok, q_refs = _cp_ok(PipelineStage.QA)
            chosen_wis = (
                list(selected_work_item_ids)
                if selected_work_item_ids
                else (list(run.get("work_item_ids") or []) if r_ok else (wi_ids if render_selected else []))
            )
            if not r_ok and (not render_selected or not chosen_wis):
                if project_id:
                    self.pipeline_repo.refresh_project_summary(project_id)
                return self.pipeline_repo.update_run(
                    run_id,
                    status=PipelineRunStatus.WAITING_FOR_INPUT.value,
                    current_stage=PipelineStage.EDIT_RENDER_PREP.value,
                    waiting_reason="candidate_selection_required" if wi_ids else "no_candidates_detected",
                    waiting_payload={
                        "message": "Candidates prepared for human review. Select clips to edit/render and resume." if wi_ids else "No candidate moments passed detection; manual interval editing remains available.",
                        "work_item_ids": wi_ids,
                    },
                    progress=STAGE_PROGRESS_MAP[PipelineStage.CANDIDATE_PREPARATION],
                )

            if r_ok and q_ok and not render_selected:
                rev_ids = list(r_refs.get("render_revision_ids") or [])
                qa_ids = list(q_refs.get("qa_report_ids") or [])
            else:
                # --- Stage F: Edit & Render Preparation ---
                st = PipelineStage.EDIT_RENDER_PREP
                _check_cancel(st)
                t0 = time.monotonic()
                srid = self.pipeline_repo.start_stage(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, fingerprint=next_fps[st.value])
                self.pipeline_repo.update_run(run_id, current_stage=st.value)
                for wid in chosen_wis:
                    wi = self.ws_repo.get_work_item(wid)
                    if wi and wi.get("draft"):
                        d = wi["draft"]
                        patch: dict[str, Any] = {}
                        if not d.get("brand_id"):
                            patch["brand_id"] = policy.brand_profile_id
                            patch["brand_version"] = policy.brand_profile_version
                        if not d.get("export_profile_id"):
                            patch["export_profile_id"] = policy.export_profile_id
                        if patch:
                            self.ws_repo.save_draft(wid, patch)
                refs_f = {"prepared_work_item_ids": chosen_wis}
                self.pipeline_repo.save_checkpoint(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st.value, fingerprint=next_fps[st.value], source_media_sha256=asset.sha256, artifact_refs=refs_f)
                self.pipeline_repo.finish_stage(stage_run_id=srid, status="completed", duration_sec=time.monotonic() - t0, artifact_refs=refs_f)
                self.pipeline_repo.update_run(run_id, progress=STAGE_PROGRESS_MAP[st])

                # --- Stage G & H: Sequential Rendering & QA Verification ---
                st_r = PipelineStage.RENDERING
                _check_cancel(st_r)
                t0_r = time.monotonic()
                srid_r = self.pipeline_repo.start_stage(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st_r.value, fingerprint=next_fps[st_r.value])
                self.pipeline_repo.update_run(run_id, current_stage=st_r.value)
                rev_ids = []
                qa_ids = []
                for wid in chosen_wis:
                    _check_cancel(st_r)
                    wi = self.ws_repo.get_work_item(wid)
                    if wi is None or wi.get("draft") is None:
                        continue
                    d = wi["draft"]
                    if wi["status"] in {"candidate", "internal_review"}:
                        self.ws_repo.transition_work_item(wid, "editing", notes="Preparing pipeline render.")
                        wi["status"] = "editing"
                    if wi["status"] in {"shortlisted", "editing", "revision_requested"}:
                        self.ws_repo.transition_work_item(wid, "rendering", notes="Pipeline rendering started.")
                    try:
                        from app.rendering.layouts import CropKeyframe, LayoutRequest, NormalizedRect

                        def _opt_rect(raw: Any) -> NormalizedRect | None:
                            if not raw:
                                return None
                            r = NormalizedRect(x=float(raw["x"]), y=float(raw["y"]), w=float(raw["w"]), h=float(raw["h"]))
                            r.validate()
                            return r

                        kfs = tuple(
                            CropKeyframe(
                                timestamp_sec=float(k["timestamp_sec"]),
                                crop=NormalizedRect(x=float(k["x"]), y=float(k["y"]), w=float(k["w"]), h=float(k["h"])),
                            )
                            for k in (wi.get("crop_keyframes") or [])
                        )
                        layout_req = LayoutRequest(
                            mode=(d.get("layout_mode") or policy.layout_mode or "portrait_fit"),
                            split_ratio=float(d.get("split_ratio") or 0.5),
                            manual_crop=_opt_rect(d.get("manual_crop")),
                            facecam_roi=_opt_rect(d.get("facecam_roi")),
                            gameplay_roi=_opt_rect(d.get("gameplay_roi")),
                            manual_keyframes=kfs,
                        )
                        cap_ov = {str(o["transcript_word_id"]): str(o["override_text"]) for o in (wi.get("caption_overrides") or []) if not o["hidden"]}
                        hid_ids = {str(o["transcript_word_id"]) for o in (wi.get("caption_overrides") or []) if o["hidden"]}
                        res = self.render_pipeline.render_interval(
                            media_asset_id=media_id,
                            start_sec=float(d["start_sec"]),
                            end_sec=float(d["end_sec"]),
                            candidate_id=wi["candidate_id"],
                            detection_run_id=wi["detection_run_id"],
                            transcript_id=wi["transcript_id"],
                            brand_id=d["brand_id"] or policy.brand_profile_id,
                            brand_version=d["brand_version"],
                            export_profile_id=d["export_profile_id"] or policy.export_profile_id,
                            layout_request=layout_req,
                            enable_captions=bool(d["enable_captions"]),
                            enable_face_tracking=bool(d["enable_face_tracking"]),
                            fade_in_sec=float(d.get("fade_in_sec") or 0.0),
                            fade_out_sec=float(d.get("fade_out_sec") or 0.0),
                            existing_spec_id=wi["active_render_spec_id"],
                            caption_overrides=cap_ov,
                            hidden_word_ids=hid_ids,
                            words_per_group_override=int(d.get("words_per_group") or policy.words_per_group),
                            profanity_masking_override=bool(d.get("profanity_masking", policy.profanity_masking)),
                            cancel_event=token,
                        )
                        rev_ids.append(res.revision_id)
                        with self.db.write_transaction() as conn:
                            conn.execute(
                                "UPDATE clip_work_items SET active_render_spec_id = ?, active_revision_id = ?, updated_at = ? WHERE id = ?;",
                                (res.render_spec_id, res.revision_id, _utc_now(), wid),
                            )
                        qa_row = self.render_repo.get_qa_report(res.revision_id)
                        if qa_row:
                            qa_ids.append(str(qa_row["id"]))
                        if res.qa_report and res.qa_report.overall_status.value != "FAILED":
                            self.ws_repo.transition_work_item(
                                wid, "internal_review",
                                notes=f"Pipeline render rev #{res.revision_number} ({res.qa_report.overall_status.value}).",
                                revision_id=res.revision_id, actor="system",
                            )
                    except OperationCancelledError:
                        raise
                    except Exception as exc:
                        return _fail(st_r, type(exc).__name__, str(exc), srid_r, t0_r)

                refs_g = {"render_revision_ids": rev_ids}
                self.pipeline_repo.save_checkpoint(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st_r.value, fingerprint=next_fps[st_r.value], source_media_sha256=asset.sha256, artifact_refs=refs_g)
                self.pipeline_repo.finish_stage(stage_run_id=srid_r, status="completed", duration_sec=time.monotonic() - t0_r, artifact_refs=refs_g)

                st_qa = PipelineStage.QA
                t0_q = time.monotonic()
                srid_q = self.pipeline_repo.start_stage(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st_qa.value, fingerprint=next_fps[st_qa.value])
                refs_q = {"qa_report_ids": qa_ids}
                self.pipeline_repo.save_checkpoint(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st_qa.value, fingerprint=next_fps[st_qa.value], source_media_sha256=asset.sha256, artifact_refs=refs_q)
                self.pipeline_repo.finish_stage(stage_run_id=srid_q, status="completed", duration_sec=time.monotonic() - t0_q, artifact_refs=refs_q)

                self.pipeline_repo.update_run(
                    run_id, render_revision_ids=rev_ids, qa_report_ids=qa_ids, progress=STAGE_PROGRESS_MAP[st_qa],
                )

            # --- Stage I: Explicit Human Approval Gate (NEVER auto-approves!) ---
            st_i = PipelineStage.HUMAN_APPROVAL
            approved_wis: list[str] = []
            for wid in chosen_wis:
                wi = self.ws_repo.get_work_item(wid)
                if wi and wi["status"] in {"approved", "delivery_ready", "delivered"}:
                    approved_wis.append(wid)
            if not approved_wis:
                t0_i = time.monotonic()
                srid_i = self.pipeline_repo.start_stage(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st_i.value, fingerprint=next_fps[st_i.value])
                return _mark_waiting(
                    st_i,
                    "human_approval_required",
                    {
                        "message": "Renders and QA checks finished. Review and explicitly approve clips before creating a delivery package.",
                        "work_item_ids": chosen_wis,
                        "render_revision_ids": rev_ids,
                        "qa_report_ids": qa_ids,
                    },
                    srid_i,
                    t0_i,
                )

            # --- Stage J: Verified Delivery Packaging ---
            if project_id:
                st_j = PipelineStage.DELIVERY
                t0_j = time.monotonic()
                srid_j = self.pipeline_repo.start_stage(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st_j.value, fingerprint=next_fps[st_j.value])
                try:
                    pkg = self.delivery_service.create_package(
                        project_id=project_id, work_item_ids=approved_wis,
                        label=f"Pipeline Run {run_id[:8]}", create_zip=True,
                    )
                    ver = self.delivery_service.verify_package(pkg["id"])
                    if not ver["ok"]:
                        return _fail(st_j, "delivery_checksum_failed", "Delivery package checksum verification failed.", srid_j, t0_j)
                except Exception as exc:
                    return _fail(st_j, type(exc).__name__, str(exc), srid_j, t0_j)
                refs_j = {"delivery_package_id": pkg["id"], "verified": True}
                self.pipeline_repo.save_checkpoint(pipeline_run_id=run_id, media_asset_id=media_id, stage_name=st_j.value, fingerprint=next_fps[st_j.value], source_media_sha256=asset.sha256, artifact_refs=refs_j)
                self.pipeline_repo.finish_stage(stage_run_id=srid_j, status="completed", duration_sec=time.monotonic() - t0_j, artifact_refs=refs_j)
                self.pipeline_repo.refresh_project_summary(project_id)
                return self.pipeline_repo.update_run(
                    run_id, status=PipelineRunStatus.COMPLETED.value, current_stage=st_j.value,
                    delivery_package_id=pkg["id"], progress=100.0, completed_at=_utc_now(),
                )

            return self.pipeline_repo.update_run(
                run_id, status=PipelineRunStatus.COMPLETED.value, current_stage=st_i.value,
                progress=100.0, completed_at=_utc_now(),
            )

        except OperationCancelledError as exc:
            if project_id:
                self.pipeline_repo.refresh_project_summary(project_id)
            return self.pipeline_repo.update_run(
                run_id, status=PipelineRunStatus.CANCELLED.value,
                error_code="cancelled", error_message=str(exc), completed_at=_utc_now(),
            )
        finally:
            with self._lock:
                self._cancel_tokens.pop(run_id, None)
