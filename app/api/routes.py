"""Safe Phase 3 FastAPI routes (diagnostics, media/jobs, audio tracks & transcriptions).

No route accepts arbitrary local filesystem paths, raw FFmpeg commands, or unrestricted downloads.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query, Request

from app import __version__
from app.detection.pipeline import DetectionPipeline
from app.detection.repository import DetectionRunRecord
from app.detection.rules import RulePackError, list_rule_pack_files, load_rule_pack
from app.rendering.layouts import LayoutRequest
from app.rendering.pipeline import RenderPipeline
from app.rendering.profiles import DEFAULT_EXPORT_PROFILES
from app.diagnostics.doctor import run_doctor
from app.jobs.lifecycle import (
    InvalidJobTransitionError,
    JobEventRecord,
    JobNotFoundError,
    JobRecord,
    JobRetryNotAllowedError,
    JobStatus,
)
from app.schemas import (
    AudioStreamResponse,
    AudioTrackListResponse,
    AudioTrackResponse,
    BrandProfileListResponse,
    BrandProfileResponse,
    CandidateEvidenceListResponse,
    CandidateListResponse,
    CandidateResponse,
    CreateDetectionRunRequest,
    CreateRenderRequest,
    CreateTranscriptionRequest,
    DetectionRunListResponse,
    DetectionRunResponse,
    DoctorReport,
    EvaluationResponse,
    EvidenceResponse,
    ExportProfileListResponse,
    ExportProfileResponse,
    HealthResponse,
    RenderQAResponse,
    RenderRevisionListResponse,
    RenderRevisionResponse,
    JobEventListResponse,
    JobEventResponse,
    JobListResponse,
    JobResponse,
    MediaAssetResponse,
    MediaListResponse,
    RootInfoResponse,
    TranscriptionListResponse,
    TranscriptionResponse,
    TranscriptSegmentListResponse,
    TranscriptSegmentResponse,
    TranscriptValidationResponse,
    TranscriptWordListResponse,
    TranscriptWordResponse,
)
from app.services.media_ingest import MediaAssetRecord
from app.storage.paths import UnsafePathError, ensure_safe_contained_path
from app.transcription.audio import (
    AudioExtractionError,
    AudioSelectionError,
    probe_audio_tracks,
    select_audio_track,
)
from app.transcription.models import MODEL_REGISTRY, inspect_model_status
from app.transcription.pipeline import TranscriptionPipeline
from app.transcription.repository import TranscriptionRecord
from app.transcription.whisper_engine import TranscriptionSettings

router = APIRouter()
VALID_SCRIPTS = frozenset({"auto", "latin_hinglish", "english", "devanagari"})


def _validate_uuid(raw_id: str, *, label: str) -> str:
    try:
        return str(uuid.UUID(raw_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid {label} identifier.") from exc


def _asset_to_response(asset: MediaAssetRecord) -> MediaAssetResponse:
    return MediaAssetResponse(
        id=asset.id,
        original_filename=asset.original_filename,
        managed_rel_path=asset.managed_rel_path,
        file_size_bytes=asset.file_size_bytes,
        sha256=asset.sha256,
        container_format=asset.container_format,
        duration_sec=asset.duration_sec,
        width=asset.width,
        height=asset.height,
        frame_rate_num=asset.frame_rate_num,
        frame_rate_den=asset.frame_rate_den,
        frame_rate_raw=asset.frame_rate_raw,
        avg_frame_rate_raw=asset.avg_frame_rate_raw,
        is_vfr_suspected=asset.is_vfr_suspected,
        video_codec=asset.video_codec,
        pixel_format=asset.pixel_format,
        video_stream_count=asset.video_stream_count,
        audio_stream_count=asset.audio_stream_count,
        audio_streams=[AudioStreamResponse(**s) for s in asset.audio_streams],
        probe_status=asset.probe_status,
        created_at=asset.created_at,
    )


def _job_to_response(job: JobRecord) -> JobResponse:
    return JobResponse(
        id=job.id,
        media_asset_id=job.media_asset_id,
        job_type=job.job_type,
        status=job.status.value,
        progress=job.progress,
        created_at=job.created_at,
        updated_at=job.updated_at,
        retry_count=job.retry_count,
        max_retry_count=job.max_retry_count,
        error_code=job.error_code,
        error_message=job.error_message,
        idempotency_key=job.idempotency_key,
        metadata=job.metadata,
    )


def _event_to_response(ev: JobEventRecord) -> JobEventResponse:
    return JobEventResponse(
        id=ev.id,
        job_id=ev.job_id,
        timestamp=ev.timestamp,
        previous_state=ev.previous_state,
        next_state=ev.next_state,
        event_type=ev.event_type,
        metadata=ev.metadata,
    )


def _tx_to_response(tx: TranscriptionRecord) -> TranscriptionResponse:
    return TranscriptionResponse(
        id=tx.id,
        media_asset_id=tx.media_asset_id,
        job_id=tx.job_id,
        version=tx.version,
        status=tx.status,
        approved=tx.approved,
        audio_stream_index=tx.audio_stream_index,
        audio_start_time_sec=tx.audio_start_time_sec,
        source_duration_sec=tx.source_duration_sec,
        detected_language=tx.detected_language,
        language_probability=tx.language_probability,
        forced_language=tx.forced_language,
        required_output_script=tx.required_output_script,
        script_flags=tx.script_flags,
        validation_status=tx.validation_status,
        validation_issues=tx.validation_issues,
        model_name=tx.model_name,
        model_repo=tx.model_repo,
        model_revision=tx.model_revision,
        compute_device=tx.compute_device,
        compute_type=tx.compute_type,
        settings_fingerprint=tx.settings_fingerprint,
        processing_duration_sec=tx.processing_duration_sec,
        schema_version=tx.schema_version,
        created_at=tx.created_at,
        completed_at=tx.completed_at,
    )


def _det_run_to_response(run: DetectionRunRecord) -> DetectionRunResponse:
    return DetectionRunResponse(
        id=run.id,
        media_asset_id=run.media_asset_id,
        transcript_id=run.transcript_id,
        job_id=run.job_id,
        audio_stream_index=run.audio_stream_index,
        rule_pack_id=run.rule_pack_id,
        rule_pack_version=run.rule_pack_version,
        scoring_version=run.scoring_version,
        evidence_schema_version=run.evidence_schema_version,
        config_fingerprint=run.config_fingerprint,
        transcript_fingerprint=run.transcript_fingerprint,
        media_sha256=run.media_sha256,
        audio_track_kind=run.audio_track_kind,
        ai_provider=run.ai_provider,
        ai_model=run.ai_model,
        ai_enabled=run.ai_enabled,
        status=run.status,
        candidate_count=run.candidate_count,
        evidence_count=run.evidence_count,
        merged_count=run.merged_count,
        duration_sec=run.duration_sec,
        processing_duration_sec=run.processing_duration_sec,
        summary=run.summary,
        created_at=run.created_at,
        completed_at=run.completed_at,
    )


@router.get("/", response_model=RootInfoResponse)
def get_root(request: Request):
    accept = (request.headers.get("accept") or "").lower()
    dist_root = getattr(request.app.state, "frontend_dist", None)
    if "text/html" in accept and dist_root is not None:
        index_html = dist_root / "index.html"
        if index_html.is_file():
            from fastapi.responses import FileResponse
            return FileResponse(index_html, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})
    return RootInfoResponse(
        app="CutVera",
        version=__version__,
        phase="v0.15.0 - Local-First AI Video Clipping Studio",
        status="ready",
        health_endpoint="/api/health",
        doctor_endpoint="/api/doctor",
    )


@router.get("/api/health", response_model=HealthResponse)
def get_health(request: Request) -> HealthResponse:
    started_at: float = request.app.state.started_at
    uptime = max(0.0, time.monotonic() - started_at)
    return HealthResponse(
        app="cutvera",
        status="ok",
        version=__version__,
        timestamp=datetime.now(timezone.utc),
        uptime_sec=round(uptime, 3),
    )


@router.get("/api/doctor", response_model=DoctorReport)
def get_doctor(
    request: Request,
    probe_encoders: bool = Query(default=False, description="Run synthetic FFmpeg encode probes."),
) -> DoctorReport:
    return run_doctor(
        request.app.state.config,
        base_dir=request.app.state.base_dir,
        server_self_listening=True,
        run_encode_probes=probe_encoders,
        expose_paths=False,
        resources=request.app.state.resources,
    )


@router.get("/api/media", response_model=MediaListResponse)
def list_media(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=10_000),
) -> MediaListResponse:
    assets = request.app.state.media_repo.list_assets(limit=limit, offset=offset)
    return MediaListResponse(
        items=[_asset_to_response(a) for a in assets],
        limit=limit,
        offset=offset,
    )


@router.get("/api/media/{media_id}", response_model=MediaAssetResponse)
def get_media(media_id: str, request: Request) -> MediaAssetResponse:
    valid_id = _validate_uuid(media_id, label="media")
    asset = request.app.state.media_repo.get_by_id(valid_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Media asset not found.")
    return _asset_to_response(asset)


@router.get("/api/media/{media_id}/audio-tracks", response_model=AudioTrackListResponse)
def get_media_audio_tracks(media_id: str, request: Request) -> AudioTrackListResponse:
    valid_id = _validate_uuid(media_id, label="media")
    asset = request.app.state.media_repo.get_by_id(valid_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Media asset not found.")
    cfg = request.app.state.config
    base = request.app.state.base_dir
    try:
        media_path = ensure_safe_contained_path(
            cfg.resolved_data_dir(base) / asset.managed_rel_path,
            cfg.resolved_media_originals_dir(base),
            label="managed media",
        )
        tracks = probe_audio_tracks(
            cfg.ffmpeg.ffprobe_path,
            media_path,
            timeout_sec=cfg.ffmpeg.probe_timeout_sec,
            max_output_bytes=cfg.ffmpeg.max_output_bytes,
            resources=request.app.state.resources,
        )
    except (UnsafePathError, AudioExtractionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return AudioTrackListResponse(
        media_id=valid_id,
        selection_required=len(tracks) > 1,
        items=[
            AudioTrackResponse(
                stream_index=t.stream_index,
                codec=t.codec,
                language=t.language,
                title=t.title,
                channels=t.channels,
                sample_rate=t.sample_rate,
                duration_sec=t.duration_sec,
                start_time_sec=t.start_time_sec,
            )
            for t in tracks
        ],
    )


@router.post("/api/media/{media_id}/transcriptions", response_model=JobResponse, status_code=202)
def enqueue_transcription(
    media_id: str,
    body: CreateTranscriptionRequest,
    request: Request,
) -> JobResponse:
    valid_id = _validate_uuid(media_id, label="media")
    asset = request.app.state.media_repo.get_by_id(valid_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Media asset not found.")
    cfg = request.app.state.config
    base = request.app.state.base_dir

    model_name = (body.model_name or cfg.transcription.default_model).strip().lower()
    if model_name not in MODEL_REGISTRY:
        raise HTTPException(status_code=400, detail="Unsupported model name.")
    if not inspect_model_status(cfg.resolved_whisper_models_dir(base), model_name).installed:
        raise HTTPException(
            status_code=409,
            detail=f"Model '{model_name}' is not installed locally. Download it via CLI first.",
        )

    req_script = (body.required_output_script or cfg.transcription.required_output_script).strip().lower()
    if req_script not in VALID_SCRIPTS:
        raise HTTPException(status_code=400, detail="Unsupported required_output_script value.")

    try:
        media_path = ensure_safe_contained_path(
            cfg.resolved_data_dir(base) / asset.managed_rel_path,
            cfg.resolved_media_originals_dir(base),
            label="managed media",
        )
        tracks = probe_audio_tracks(
            cfg.ffmpeg.ffprobe_path,
            media_path,
            timeout_sec=cfg.ffmpeg.probe_timeout_sec,
            max_output_bytes=cfg.ffmpeg.max_output_bytes,
            resources=request.app.state.resources,
        )
        selected = select_audio_track(tracks, requested_stream_index=body.audio_stream_index)
    except (UnsafePathError, AudioExtractionError, AudioSelectionError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    settings = TranscriptionSettings(
        model_name=model_name,
        device=cfg.transcription.device,
        cuda_compute_type=cfg.transcription.cuda_compute_type,
        cpu_compute_type=cfg.transcription.cpu_compute_type,
        language=body.language.strip().lower() if body.language else None,
        beam_size=cfg.transcription.beam_size,
        patience=cfg.transcription.patience,
        temperature=cfg.transcription.temperature,
        word_timestamps=cfg.transcription.word_timestamps,
        required_output_script=req_script,
        chunk_duration_sec=cfg.transcription.chunk_duration_sec,
        chunk_overlap_sec=cfg.transcription.chunk_overlap_sec,
        unload_after_job=cfg.transcription.unload_after_job,
        cpu_threads=cfg.transcription.cpu_threads,
    )

    job, _ = request.app.state.job_repo.create_job(
        "transcription",
        media_asset_id=valid_id,
        metadata={
            "model_name": model_name,
            "audio_stream_index": selected.stream_index,
            "required_output_script": req_script,
        },
    )

    pipeline = TranscriptionPipeline(
        config=cfg,
        db=request.app.state.db,
        base_dir=base,
        resources=request.app.state.resources,
        cache=request.app.state.cache,
    )

    def _run_job(cancel_ev) -> None:
        try:
            pipeline.run(
                valid_id,
                audio_stream_index=selected.stream_index,
                settings=settings,
                vad_enabled=body.vad_enabled,
                existing_job_id=job.id,
                cancel_event=cancel_ev,
            )
        except Exception:
            pass  # Job failure/cancellation already recorded transactionally.

    request.app.state.job_runner.submit(job.id, _run_job)
    return _job_to_response(job)

@router.post("/api/media/{media_id}/detection-runs", response_model=JobResponse, status_code=202)
def enqueue_detection_run(
    media_id: str,
    body: CreateDetectionRunRequest,
    request: Request,
) -> JobResponse:
    valid_media = _validate_uuid(media_id, label="media")
    valid_tx = _validate_uuid(body.transcript_id, label="transcription")
    asset = request.app.state.media_repo.get_by_id(valid_media)
    if asset is None:
        raise HTTPException(status_code=404, detail="Media asset not found.")
    tx = request.app.state.tx_repo.get_by_id(valid_tx)
    if tx is None or tx.media_asset_id != valid_media:
        raise HTTPException(status_code=404, detail="Transcription not found for media asset.")
    if tx.status not in {"completed", "review_required", "approved"}:
        raise HTTPException(status_code=409, detail="Transcription is not completed.")

    cfg = request.app.state.config
    pack_id = (body.rule_pack_id or cfg.detection.default_rule_pack).strip()
    valid_packs = {p.stem for p in list_rule_pack_files()}
    if pack_id not in valid_packs:
        raise HTTPException(status_code=400, detail="Unsupported rule pack id.")
    try:
        load_rule_pack(pack_id)
    except RulePackError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if body.audio_track_kind is not None and body.audio_track_kind not in {"mic_only", "mixed", "unknown"}:
        raise HTTPException(status_code=400, detail="Invalid audio_track_kind.")

    job, _ = request.app.state.job_repo.create_job(
        "detection",
        media_asset_id=valid_media,
        metadata={
            "transcript_id": valid_tx,
            "rule_pack_id": pack_id,
            "enable_ai_advisory": bool(body.enable_ai_advisory),
        },
    )
    pipeline = DetectionPipeline(
        config=cfg,
        db=request.app.state.db,
        base_dir=request.app.state.base_dir,
        resources=request.app.state.resources,
        cache=request.app.state.cache,
    )

    def _run_det(cancel_ev) -> None:
        try:
            pipeline.run(
                valid_media,
                transcript_id=valid_tx,
                rule_pack_id=pack_id,
                extract_audio=body.extract_audio,
                audio_track_kind=body.audio_track_kind,
                enable_ai_advisory=body.enable_ai_advisory,
                existing_job_id=job.id,
                cancel_event=cancel_ev,
            )
        except Exception:
            pass  # Failure/cancel persisted transactionally.

    request.app.state.job_runner.submit(job.id, _run_det)
    return _job_to_response(job)


@router.get("/api/detection-runs", response_model=DetectionRunListResponse)
def list_detection_runs(
    request: Request,
    media_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=10_000),
) -> DetectionRunListResponse:
    valid_media = _validate_uuid(media_id, label="media") if media_id else None
    runs = request.app.state.det_repo.list_runs(
        media_asset_id=valid_media, limit=limit, offset=offset
    )
    return DetectionRunListResponse(
        items=[_det_run_to_response(r) for r in runs],
        limit=limit,
        offset=offset,
    )


@router.get("/api/detection-runs/{run_id}", response_model=DetectionRunResponse)
def get_detection_run(run_id: str, request: Request) -> DetectionRunResponse:
    valid_id = _validate_uuid(run_id, label="detection run")
    run = request.app.state.det_repo.get_run(valid_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Detection run not found.")
    return _det_run_to_response(run)


@router.get("/api/detection-runs/{run_id}/candidates", response_model=CandidateListResponse)
def get_detection_run_candidates(
    run_id: str,
    request: Request,
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10_000),
) -> CandidateListResponse:
    valid_id = _validate_uuid(run_id, label="detection run")
    if request.app.state.det_repo.get_run(valid_id) is None:
        raise HTTPException(status_code=404, detail="Detection run not found.")
    items = request.app.state.det_repo.list_candidates(valid_id, limit=limit, offset=offset)
    return CandidateListResponse(
        run_id=valid_id,
        items=[CandidateResponse(**c) for c in items],
        limit=limit,
        offset=offset,
    )


@router.get("/api/candidates/{candidate_id}", response_model=CandidateResponse)
def get_candidate(candidate_id: str, request: Request) -> CandidateResponse:
    valid_id = _validate_uuid(candidate_id, label="candidate")
    cand = request.app.state.det_repo.get_candidate(valid_id)
    if cand is None:
        raise HTTPException(status_code=404, detail="Candidate not found.")
    return CandidateResponse(**cand)


@router.get("/api/candidates/{candidate_id}/evidence", response_model=CandidateEvidenceListResponse)
def get_candidate_evidence(candidate_id: str, request: Request) -> CandidateEvidenceListResponse:
    valid_id = _validate_uuid(candidate_id, label="candidate")
    if request.app.state.det_repo.get_candidate(valid_id) is None:
        raise HTTPException(status_code=404, detail="Candidate not found.")
    items = request.app.state.det_repo.get_candidate_evidence(valid_id)
    return CandidateEvidenceListResponse(
        candidate_id=valid_id,
        items=[EvidenceResponse(**e) for e in items],
    )


@router.get("/api/detection/evaluations/{evaluation_id}", response_model=EvaluationResponse)
def get_detection_evaluation(evaluation_id: str, request: Request) -> EvaluationResponse:
    valid_id = _validate_uuid(evaluation_id, label="evaluation")
    rec = request.app.state.det_repo.get_evaluation(valid_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Evaluation not found.")
    return EvaluationResponse(**rec)


@router.get("/api/brands", response_model=BrandProfileListResponse)
def list_brands(request: Request) -> BrandProfileListResponse:
    items = request.app.state.render_repo.list_brand_profiles()
    return BrandProfileListResponse(items=[BrandProfileResponse(**b) for b in items])


@router.get("/api/brands/{brand_id}", response_model=BrandProfileResponse)
def get_brand(brand_id: str, request: Request, version: int | None = Query(default=None, ge=1)) -> BrandProfileResponse:
    rec = request.app.state.render_repo.get_brand_profile(brand_id.strip(), version)
    if rec is None:
        raise HTTPException(status_code=404, detail="Brand profile not found.")
    return BrandProfileResponse(**rec)


@router.get("/api/export-profiles", response_model=ExportProfileListResponse)
def list_export_profiles(request: Request) -> ExportProfileListResponse:
    items = request.app.state.render_repo.list_export_profiles()
    return ExportProfileListResponse(items=[ExportProfileResponse(**p) for p in items])


@router.post("/api/candidates/{candidate_id}/renders", response_model=JobResponse, status_code=202)
def enqueue_candidate_render(
    candidate_id: str,
    body: CreateRenderRequest,
    request: Request,
) -> JobResponse:
    valid_cand = _validate_uuid(candidate_id, label="candidate")
    cand = request.app.state.det_repo.get_candidate(valid_cand)
    if cand is None:
        raise HTTPException(status_code=404, detail="Candidate not found.")
    if request.app.state.render_repo.get_brand_profile(body.brand_id.strip()) is None:
        raise HTTPException(status_code=404, detail="Brand profile not found.")
    if body.export_profile_id is not None and body.export_profile_id not in DEFAULT_EXPORT_PROFILES:
        raise HTTPException(status_code=400, detail="Unsupported export profile id.")
    valid_layouts = {"portrait_fill", "portrait_fit", "stacked_split", "gaming_facecam", "speaker_focus", "manual_crop"}
    if body.layout_mode is not None and body.layout_mode not in valid_layouts:
        raise HTTPException(status_code=400, detail="Unsupported layout mode.")
    if body.encoder is not None and body.encoder not in {"auto", "h264_nvenc", "libx264"}:
        raise HTTPException(status_code=400, detail="Unsupported encoder choice.")

    job, _ = request.app.state.job_repo.create_job(
        "render",
        media_asset_id=cand["media_asset_id"],
        metadata={"candidate_id": valid_cand, "brand_id": body.brand_id, "is_preview": body.is_preview},
    )
    pipeline = RenderPipeline(
        config=request.app.state.config,
        db=request.app.state.db,
        base_dir=request.app.state.base_dir,
        resources=request.app.state.resources,
    )
    l_req = LayoutRequest(mode=body.layout_mode) if body.layout_mode else None  # type: ignore[arg-type]

    def _run_render(cancel_ev) -> None:
        try:
            pipeline.render_candidate(
                valid_cand,
                brand_id=body.brand_id.strip(),
                export_profile_id=body.export_profile_id,
                layout_request=l_req,
                encoder=body.encoder,  # type: ignore[arg-type]
                is_preview=body.is_preview,
                existing_job_id=job.id,
                cancel_event=cancel_ev,
            )
        except Exception:
            pass  # Persisted transactionally.

    request.app.state.job_runner.submit(job.id, _run_render)
    return _job_to_response(job)


@router.get("/api/renders/{revision_id}", response_model=RenderRevisionResponse)
def get_render_revision(revision_id: str, request: Request) -> RenderRevisionResponse:
    valid_id = _validate_uuid(revision_id, label="render revision")
    rec = request.app.state.render_repo.get_revision(valid_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Render revision not found.")
    return RenderRevisionResponse(**rec)


@router.get("/api/renders/{revision_id}/qa", response_model=RenderQAResponse)
def get_render_qa(revision_id: str, request: Request) -> RenderQAResponse:
    valid_id = _validate_uuid(revision_id, label="render revision")
    rec = request.app.state.render_repo.get_qa_report(valid_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Render QA report not found.")
    return RenderQAResponse(**rec)


@router.get("/api/renders/{revision_id}/revisions", response_model=RenderRevisionListResponse)
def list_render_revisions(revision_id: str, request: Request) -> RenderRevisionListResponse:
    valid_id = _validate_uuid(revision_id, label="render revision")
    rec = request.app.state.render_repo.get_revision(valid_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Render revision not found.")
    spec_id = rec["render_spec_id"]
    items = request.app.state.render_repo.list_revisions(spec_id)
    return RenderRevisionListResponse(
        render_spec_id=spec_id,
        items=[RenderRevisionResponse(**r) for r in items],
    )


@router.get("/api/transcriptions", response_model=TranscriptionListResponse)
def list_transcriptions(
    request: Request,
    media_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=10_000),
) -> TranscriptionListResponse:
    valid_media = _validate_uuid(media_id, label="media") if media_id else None
    items = request.app.state.tx_repo.list_transcriptions(
        media_asset_id=valid_media, limit=limit, offset=offset
    )
    return TranscriptionListResponse(
        items=[_tx_to_response(t) for t in items],
        limit=limit,
        offset=offset,
    )


@router.get("/api/transcriptions/{transcript_id}", response_model=TranscriptionResponse)
def get_transcription(transcript_id: str, request: Request) -> TranscriptionResponse:
    valid_id = _validate_uuid(transcript_id, label="transcription")
    tx = request.app.state.tx_repo.get_by_id(valid_id)
    if tx is None:
        raise HTTPException(status_code=404, detail="Transcription not found.")
    return _tx_to_response(tx)


@router.get("/api/transcriptions/{transcript_id}/segments", response_model=TranscriptSegmentListResponse)
def get_transcription_segments(
    transcript_id: str,
    request: Request,
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0, le=100_000),
) -> TranscriptSegmentListResponse:
    valid_id = _validate_uuid(transcript_id, label="transcription")
    if request.app.state.tx_repo.get_by_id(valid_id) is None:
        raise HTTPException(status_code=404, detail="Transcription not found.")
    items = request.app.state.tx_repo.get_segments(valid_id, limit=limit, offset=offset)
    return TranscriptSegmentListResponse(
        transcription_id=valid_id,
        items=[TranscriptSegmentResponse(**s) for s in items],
        limit=limit,
        offset=offset,
    )


@router.get("/api/transcriptions/{transcript_id}/words", response_model=TranscriptWordListResponse)
def get_transcription_words(
    transcript_id: str,
    request: Request,
    limit: int = Query(default=500, ge=1, le=2000),
    offset: int = Query(default=0, ge=0, le=200_000),
) -> TranscriptWordListResponse:
    valid_id = _validate_uuid(transcript_id, label="transcription")
    if request.app.state.tx_repo.get_by_id(valid_id) is None:
        raise HTTPException(status_code=404, detail="Transcription not found.")
    items = request.app.state.tx_repo.get_words(valid_id, limit=limit, offset=offset)
    return TranscriptWordListResponse(
        transcription_id=valid_id,
        items=[TranscriptWordResponse(**w) for w in items],
        limit=limit,
        offset=offset,
    )


@router.get("/api/transcriptions/{transcript_id}/validation", response_model=TranscriptValidationResponse)
def get_transcription_validation(transcript_id: str, request: Request) -> TranscriptValidationResponse:
    valid_id = _validate_uuid(transcript_id, label="transcription")
    tx = request.app.state.tx_repo.get_by_id(valid_id)
    if tx is None:
        raise HTTPException(status_code=404, detail="Transcription not found.")
    return TranscriptValidationResponse(
        transcription_id=tx.id,
        status=tx.status,
        validation_status=tx.validation_status,
        issues=tx.validation_issues,
        script_flags=tx.script_flags,
        approved=tx.approved,
    )


@router.get("/api/jobs", response_model=JobListResponse)
def list_jobs(
    request: Request,
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=10_000),
) -> JobListResponse:
    status_filter: JobStatus | None = None
    if status is not None:
        try:
            status_filter = JobStatus(status.strip().lower())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Unsupported job status filter.") from exc
    jobs = request.app.state.job_repo.list_jobs(status=status_filter, limit=limit, offset=offset)
    return JobListResponse(
        items=[_job_to_response(j) for j in jobs],
        limit=limit,
        offset=offset,
    )


@router.get("/api/jobs/{job_id}", response_model=JobResponse)
def get_job(job_id: str, request: Request) -> JobResponse:
    valid_id = _validate_uuid(job_id, label="job")
    job = request.app.state.job_repo.get_job(valid_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    return _job_to_response(job)
















@router.get("/api/jobs/{job_id}/events", response_model=JobEventListResponse)
def get_job_events(
    job_id: str,
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
) -> JobEventListResponse:
    valid_id = _validate_uuid(job_id, label="job")
    if request.app.state.job_repo.get_job(valid_id) is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    events = request.app.state.job_repo.get_events(valid_id, limit=limit)
    return JobEventListResponse(
        job_id=valid_id,
        items=[_event_to_response(e) for e in events],
        limit=limit,
    )


@router.post("/api/jobs/{job_id}/cancel", response_model=JobResponse)
def cancel_job(job_id: str, request: Request) -> JobResponse:
    valid_id = _validate_uuid(job_id, label="job")
    try:
        job = request.app.state.job_runner.request_cancel(valid_id, reason="cancelled_via_api")
    except JobNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Job not found.") from exc
    except InvalidJobTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _job_to_response(job)
















@router.post("/api/jobs/{job_id}/retry", response_model=JobResponse)
def retry_job(job_id: str, request: Request) -> JobResponse:
    valid_id = _validate_uuid(job_id, label="job")
    try:
        job = request.app.state.job_repo.retry_job(valid_id, reason="retried_via_api")
    except JobNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Job not found.") from exc
    except JobRetryNotAllowedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _job_to_response(job)
















