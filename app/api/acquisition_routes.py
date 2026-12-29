"""Loopback REST API routes for Phase 8 Source Acquisition Layer."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.acquisition.schemas import (
    AcquisitionState,
    CaptureTopology,
    CreateAcquisitionSessionRequest,
    IngestExistingObsRequest,
    InspectSourceRequest,
    ObsProfileRequest,
    ProcessSessionAIRequest,
    RecoverAcquisitionRequest,
    ScanObsFolderRequest,
    SourceType,
    StartObsAcquisitionRequest,
    TestObsConnectionRequest,
    ValidateSourceRequest,
)
from app.acquisition.url_security import UnsafeRemoteURLError, validate_obs_endpoint

acquisition_router = APIRouter()


def _uuid(raw: str, label: str) -> str:
    try:
        return str(uuid.UUID(raw))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid {label} identifier.") from exc


@acquisition_router.post("/api/acquisition/validate")
def validate_source_endpoint(body: ValidateSourceRequest, request: Request) -> dict[str, Any]:
    svc = request.app.state.acquisition_service
    return svc.validate_source(body.source_ref, source_type=body.source_type).model_dump()


@acquisition_router.post("/api/acquisition/inspect")
def inspect_source_endpoint(body: InspectSourceRequest, request: Request) -> dict[str, Any]:
    svc = request.app.state.acquisition_service
    cid = _uuid(body.client_id, "client") if body.client_id else None
    pid = _uuid(body.project_id, "project") if body.project_id else None
    return svc.inspect_source(
        body.source_ref,
        source_type=body.source_type,
        client_id=cid,
        project_id=pid,
        persist_reference=body.persist_reference,
        authorization_basis=body.authorization_basis,
        authorization_note=body.authorization_note,
    )


@acquisition_router.post("/api/acquisition/availability")
def availability_endpoint(body: ValidateSourceRequest, request: Request) -> dict[str, Any]:
    svc = request.app.state.acquisition_service
    return svc.check_availability(body.source_ref, source_type=body.source_type).model_dump()


@acquisition_router.get("/api/acquisition/sources")
def list_sources_endpoint(
    request: Request,
    project_id: str | None = Query(default=None),
    source_type: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, Any]:
    pid = _uuid(project_id, "project") if project_id else None
    return {"items": request.app.state.acquisition_service.repo.list_sources(project_id=pid, source_type=source_type, limit=limit)}


@acquisition_router.post("/api/acquisition/sessions", status_code=201)
def create_acquisition_session(body: CreateAcquisitionSessionRequest, request: Request) -> dict[str, Any]:
    svc = request.app.state.acquisition_service
    cid = _uuid(body.client_id, "client") if body.client_id else None
    pid = _uuid(body.project_id, "project") if body.project_id else None
    try:
        sess = svc.create_session(
            source_type=body.source_type,
            source_ref=body.source_ref,
            title=body.title,
            client_id=cid,
            project_id=pid,
            authorization_basis=body.authorization_basis,
            authorization_acknowledged=body.authorization_acknowledged,
            authorization_note=body.authorization_note,
            segment_duration_sec=body.segment_duration_sec,
            capture_topology=body.capture_topology,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if body.auto_start and sess["status"] == AcquisitionState.READY.value:
        sess = svc.start_session_async(sess["id"], max_duration_sec=body.max_duration_sec)
    return sess


@acquisition_router.get("/api/acquisition/sessions")
def list_acquisition_sessions(
    request: Request,
    project_id: str | None = Query(default=None),
    status: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, Any]:
    pid = _uuid(project_id, "project") if project_id else None
    return {"items": request.app.state.acquisition_service.repo.list_sessions(project_id=pid, status=status, limit=limit)}


@acquisition_router.get("/api/acquisition/sessions/{session_id}")
def get_acquisition_session(session_id: str, request: Request) -> dict[str, Any]:
    sid = _uuid(session_id, "session")
    svc = request.app.state.acquisition_service
    sess = svc.repo.get_session(sid)
    if sess is None:
        raise HTTPException(status_code=404, detail="Acquisition session not found.")
    live = svc.obs_adapter.get_live_status(sid)
    if live is not None:
        sess["live_status"] = live
    return sess


@acquisition_router.get("/api/acquisition/sessions/{session_id}/segments")
def list_session_segments(session_id: str, request: Request) -> dict[str, Any]:
    sid = _uuid(session_id, "session")
    repo = request.app.state.acquisition_service.repo
    if repo.get_session(sid) is None:
        raise HTTPException(status_code=404, detail="Acquisition session not found.")
    return {"session_id": sid, "items": repo.list_segments(sid)}


@acquisition_router.get("/api/acquisition/sessions/{session_id}/manifest")
def get_session_manifest(session_id: str, request: Request) -> dict[str, Any]:
    sid = _uuid(session_id, "session")
    manifest = request.app.state.acquisition_service.repo.export_manifest(sid)
    if manifest is None:
        raise HTTPException(status_code=404, detail="Acquisition session not found.")
    return manifest


@acquisition_router.post("/api/acquisition/sessions/{session_id}/stop")
def stop_acquisition_session(session_id: str, request: Request) -> dict[str, Any]:
    sid = _uuid(session_id, "session")
    try:
        return request.app.state.acquisition_service.stop_session(sid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@acquisition_router.post("/api/acquisition/sessions/{session_id}/recover")
def recover_acquisition_session(session_id: str, body: RecoverAcquisitionRequest, request: Request) -> dict[str, Any]:
    sid = _uuid(session_id, "session")
    try:
        return request.app.state.acquisition_service.recover_session(sid, resume_capture=body.resume_capture)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@acquisition_router.post("/api/acquisition/sessions/{session_id}/consolidate")
def consolidate_acquisition_session(session_id: str, request: Request) -> dict[str, Any]:
    sid = _uuid(session_id, "session")
    try:
        return request.app.state.acquisition_service.consolidate_session(sid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@acquisition_router.get("/api/acquisition/obs/profiles")
def list_obs_profiles(request: Request) -> dict[str, Any]:
    return {"items": request.app.state.acquisition_service.repo.list_obs_profiles()}


@acquisition_router.post("/api/acquisition/obs/profiles", status_code=201)
def save_obs_profile(body: ObsProfileRequest, request: Request) -> dict[str, Any]:
    try:
        safe_host, safe_port = validate_obs_endpoint(body.host, body.port, allow_remote_lan=body.allow_remote_lan)
    except UnsafeRemoteURLError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    data = body.model_dump()
    data["host"] = safe_host
    data["port"] = safe_port
    if data.get("srt_listen_host") in {"0.0.0.0", "::", "*"}:
        raise HTTPException(status_code=400, detail="SRT listen host cannot be wildcard 0.0.0.0/::.")
    return request.app.state.acquisition_service.repo.save_obs_profile(data)


@acquisition_router.post("/api/acquisition/obs/test")
def test_obs_connection(body: TestObsConnectionRequest, request: Request) -> dict[str, Any]:
    svc = request.app.state.acquisition_service
    host = body.host or "127.0.0.1"
    port = body.port or 4455
    allow_lan = body.allow_remote_lan
    profile_id = _uuid(body.obs_profile_id, "OBS profile") if body.obs_profile_id else None
    if profile_id:
        prof = svc.repo.get_obs_profile(profile_id)
        if prof is None:
            raise HTTPException(status_code=404, detail="OBS profile not found.")
        host = prof["host"]
        port = prof["port"]
        allow_lan = bool(prof["allow_remote_lan"])
    if body.session_password and profile_id:
        svc.obs_adapter.set_session_password(profile_id, body.session_password)
    return svc.obs_adapter.test_connection(
        host=host,
        port=port,
        allow_remote_lan=allow_lan,
        password=body.session_password or "",
        profile_id=profile_id,
    )


@acquisition_router.post("/api/acquisition/obs/scan-existing")
def scan_existing_obs(body: ScanObsFolderRequest, request: Request) -> dict[str, Any]:
    svc = request.app.state.acquisition_service
    rec_dir = (body.recording_dir or "").strip()
    if not rec_dir and body.obs_profile_id:
        prof = svc.repo.get_obs_profile(_uuid(body.obs_profile_id, "OBS profile"))
        if prof is None:
            raise HTTPException(status_code=404, detail="OBS profile not found.")
        rec_dir = str(prof.get("recording_dir") or "").strip()
    try:
        return svc.scan_existing_obs_recordings(
            recording_dir=rec_dir, probe_candidates=body.probe_candidates
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@acquisition_router.post("/api/acquisition/obs/ingest-existing", status_code=201)
def ingest_existing_obs(body: IngestExistingObsRequest, request: Request) -> dict[str, Any]:
    svc = request.app.state.acquisition_service
    prof = None
    rec_dir = (body.recording_dir or "").strip()
    if body.obs_profile_id:
        prof = svc.repo.get_obs_profile(_uuid(body.obs_profile_id, "OBS profile"))
        if prof is None:
            raise HTTPException(status_code=404, detail="OBS profile not found.")
        if not rec_dir:
            rec_dir = str(prof.get("recording_dir") or "").strip()
    cid = _uuid(body.client_id, "client") if body.client_id else None
    pid = _uuid(body.project_id, "project") if body.project_id else None
    try:
        return svc.ingest_existing_obs_recordings(
            obs_profile=prof,
            recording_dir=rec_dir,
            selected_filenames=body.selected_filenames,
            title=body.title,
            client_id=cid,
            project_id=pid,
            authorization_basis=body.authorization_basis,
            authorization_acknowledged=body.authorization_acknowledged,
            authorization_note=body.authorization_note,
            auto_consolidate=body.auto_consolidate,
            pipeline_orchestrator=request.app.state.pipeline_orchestrator,
            enqueue_pipeline_on_complete=body.enqueue_pipeline_on_complete,
            unattended_policy_confirmed=body.unattended_policy_confirmed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@acquisition_router.post("/api/acquisition/sessions/{session_id}/process-ai", status_code=202)
def process_session_with_ai(session_id: str, body: ProcessSessionAIRequest, request: Request) -> dict[str, Any]:
    sid = _uuid(session_id, "session")
    pid = _uuid(body.project_id, "project") if body.project_id else None
    try:
        return request.app.state.acquisition_service.hand_off_session_to_pipeline(
            sid,
            pipeline_orchestrator=request.app.state.pipeline_orchestrator,
            project_id=pid,
            rule_pack_id=body.rule_pack_id,
            run_async=body.run_async,
            confirmed=body.confirmed,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@acquisition_router.post("/api/acquisition/obs/start", status_code=202)
def start_obs_acquisition(body: StartObsAcquisitionRequest, request: Request) -> dict[str, Any]:
    svc = request.app.state.acquisition_service
    prof_id = _uuid(body.obs_profile_id, "OBS profile")
    prof = svc.repo.get_obs_profile(prof_id)
    if prof is None:
        raise HTTPException(status_code=404, detail="OBS profile not found.")
    if body.enqueue_pipeline_on_complete and not body.unattended_policy_confirmed:
        raise HTTPException(
            status_code=400,
            detail="Explicit confirmation is required before enabling automatic AI pipeline handoff.",
        )
    cid = _uuid(body.client_id, "client") if body.client_id else None
    pid = _uuid(body.project_id, "project") if body.project_id else None
    if body.session_password:
        svc.obs_adapter.set_session_password(prof_id, body.session_password)
    topo = CaptureTopology.TWO_PC_LAN_FOLDER if prof["topology"] == "two_pc_lan" else CaptureTopology.SAME_PC_OBS
    try:
        sess = svc.create_session(
            source_type=SourceType.OBS_CAPTURE,
            source_ref=str(prof["host"]),
            title=body.title,
            client_id=cid,
            project_id=pid,
            authorization_basis=body.authorization_basis,
            authorization_acknowledged=body.authorization_acknowledged,
            authorization_note=body.authorization_note,
            segment_duration_sec=body.segment_duration_sec or int(prof["auto_split_hint_sec"]),
            capture_topology=topo,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _on_complete(completed_sess: dict[str, Any]) -> None:
        if body.auto_consolidate_on_stop or body.enqueue_pipeline_on_complete:
            svc.consolidate_session(completed_sess["id"])
        if body.enqueue_pipeline_on_complete:
            svc.hand_off_session_to_pipeline(
                completed_sess["id"],
                pipeline_orchestrator=request.app.state.pipeline_orchestrator,
                project_id=pid,
                run_async=True,
                confirmed=True,
            )

    return svc.start_session_async(
        sess["id"],
        obs_profile=prof,
        start_obs_recording=body.start_obs_recording,
        session_password=body.session_password,
        on_complete_callback=_on_complete if (body.auto_consolidate_on_stop or body.enqueue_pipeline_on_complete) else None,
    )


@acquisition_router.get("/api/acquisition/diagnostics")
def acquisition_diagnostics(request: Request) -> dict[str, Any]:
    return request.app.state.acquisition_service.get_diagnostics()
