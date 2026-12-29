"""Phase 6 workspace API routes (clients, projects, uploads, Range preview, review, editor, renders, brands, deliveries, reports)."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from pydantic import ValidationError

from app import __version__
from app.rendering.captions import list_caption_style_presets
from app.rendering.edl import EditDecisionList, build_edl_from_legacy_draft
from app.rendering.profiles import BrandProfileSchema
from app.rendering.templates import list_templates
from app.schemas_workspace import (
    AssignBrandRequest,
    AssignWorkItemProjectRequest,
    AttachMediaRequest,
    BatchWorkItemActionRequest,
    ClientNoteRequest,
    CreateBrandProfileRequest,
    CreateClientRequest,
    CreateDeliveryRequest,
    CreateProjectRequest,
    CreateUploadSessionRequest,
    CreateWorkItemRequest,
    EditorRenderRequest,
    MarkDeliveredRequest,
    SaveCaptionOverridesRequest,
    SaveCropKeyframesRequest,
    SaveDraftRequest,
    SnapPreviewRequest,
    TransitionStatusRequest,
    UpdateClientRequest,
    UpdateProjectRequest,
)
from app.workspace.deliveries import DeliveryError
from app.workspace.media_serving import build_safe_file_response, resolve_managed_file
from app.workspace.repository import WorkspaceNotFoundError
from app.workspace.transitions import InvalidWorkflowTransitionError
from app.workspace.uploads import UploadError

logger = logging.getLogger("autoclipper.workspace_api")
workspace_router = APIRouter()


def _uuid(raw: str, label: str) -> str:
    try:
        return str(uuid.UUID(raw))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid {label} identifier.") from exc


# ------------------------------------------------------------------
# Session / CSRF / App info
# ------------------------------------------------------------------
@workspace_router.get("/api/csrf-token")
def get_csrf_token(request: Request) -> JSONResponse:
    token: str = request.app.state.csrf_token
    res = JSONResponse(content={"csrf_token": token})
    res.set_cookie(
        key="ac_csrf",
        value=token,
        httponly=False,
        samesite="strict",
        secure=False,
        path="/",
    )
    return res


@workspace_router.get("/api/info")
def get_app_info() -> dict[str, Any]:
    return {
        "app": "CutVera",
        "version": __version__,
        "phase": "v0.15.0 - CutVera Studio (Local-First AI Video Clipping)",
        "status": "ready",
        "health_endpoint": "/api/health",
        "doctor_endpoint": "/api/doctor",
    }


@workspace_router.get("/api/overview")
def get_overview(request: Request) -> dict[str, Any]:
    return request.app.state.ws_repo.get_overview()


# ------------------------------------------------------------------
# Clients
# ------------------------------------------------------------------
@workspace_router.get("/api/clients")
def list_clients(
    request: Request,
    status: str | None = Query(default=None),
    search: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10_000),
) -> dict[str, Any]:
    items = request.app.state.ws_repo.list_clients(status=status, search=search, limit=limit, offset=offset)
    return {"items": items, "limit": limit, "offset": offset}


@workspace_router.post("/api/clients", status_code=201)
def create_client(body: CreateClientRequest, request: Request) -> dict[str, Any]:
    if body.default_brand_id:
        brand = request.app.state.render_repo.get_brand_profile(body.default_brand_id, body.default_brand_version)
        if brand is None:
            raise HTTPException(status_code=404, detail="Assigned brand profile not found.")
    rec = request.app.state.ws_repo.create_client(**body.model_dump())
    logger.info("Client created", extra={"client_id": rec["id"]})
    return rec


@workspace_router.get("/api/clients/{client_id}")
def get_client(client_id: str, request: Request) -> dict[str, Any]:
    cid = _uuid(client_id, "client")
    rec = request.app.state.ws_repo.get_client(cid)
    if rec is None:
        raise HTTPException(status_code=404, detail="Client not found.")
    projects = request.app.state.ws_repo.list_projects(client_id=cid, limit=100)
    deliveries = request.app.state.delivery_service.list_packages(client_id=cid, limit=50)
    rec["projects"] = projects
    rec["deliveries"] = deliveries
    return rec


@workspace_router.patch("/api/clients/{client_id}")
def update_client(client_id: str, body: UpdateClientRequest, request: Request) -> dict[str, Any]:
    cid = _uuid(client_id, "client")
    updates = body.model_dump(exclude_unset=True)
    if updates.get("default_brand_id"):
        brand = request.app.state.render_repo.get_brand_profile(
            updates["default_brand_id"], updates.get("default_brand_version")
        )
        if brand is None:
            raise HTTPException(status_code=404, detail="Assigned brand profile not found.")
    try:
        return request.app.state.ws_repo.update_client(cid, updates)
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Client not found.") from exc


@workspace_router.post("/api/clients/{client_id}/archive")
def archive_client(client_id: str, request: Request) -> dict[str, Any]:
    cid = _uuid(client_id, "client")
    try:
        return request.app.state.ws_repo.set_client_status(cid, "archived")
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Client not found.") from exc


@workspace_router.post("/api/clients/{client_id}/restore")
def restore_client(client_id: str, request: Request) -> dict[str, Any]:
    cid = _uuid(client_id, "client")
    try:
        return request.app.state.ws_repo.set_client_status(cid, "active")
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Client not found.") from exc


@workspace_router.post("/api/clients/{client_id}/notes", status_code=201)
def add_client_note(client_id: str, body: ClientNoteRequest, request: Request) -> dict[str, Any]:
    cid = _uuid(client_id, "client")
    try:
        return request.app.state.ws_repo.add_client_note(cid, note_type=body.note_type, content=body.content)
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Client not found.") from exc


@workspace_router.post("/api/clients/{client_id}/brands")
def assign_client_brand(client_id: str, body: AssignBrandRequest, request: Request) -> dict[str, Any]:
    cid = _uuid(client_id, "client")
    brand = request.app.state.render_repo.get_brand_profile(body.brand_id, body.brand_version)
    if brand is None:
        raise HTTPException(status_code=404, detail="Brand profile not found.")
    try:
        return request.app.state.ws_repo.assign_client_brand(
            cid,
            brand_id=str(brand["brand_id"]),
            brand_version=int(brand["version"]),
            is_default=body.is_default,
            notes=body.notes,
        )
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Client not found.") from exc


# ------------------------------------------------------------------
# Projects
# ------------------------------------------------------------------
@workspace_router.get("/api/projects")
def list_projects(
    request: Request,
    client_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    search: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10_000),
) -> dict[str, Any]:
    cid = _uuid(client_id, "client") if client_id else None
    items = request.app.state.ws_repo.list_projects(client_id=cid, status=status, search=search, limit=limit, offset=offset)
    return {"items": items, "limit": limit, "offset": offset}


@workspace_router.post("/api/projects", status_code=201)
def create_project(body: CreateProjectRequest, request: Request) -> dict[str, Any]:
    cid = _uuid(body.client_id, "client")
    if body.target_max_duration_sec < body.target_min_duration_sec:
        raise HTTPException(status_code=422, detail="target_max_duration_sec must be >= target_min_duration_sec.")
    if body.brand_profile_id:
        brand = request.app.state.render_repo.get_brand_profile(body.brand_profile_id, body.brand_profile_version)
        if brand is None:
            raise HTTPException(status_code=404, detail="Assigned brand profile not found.")
    try:
        return request.app.state.ws_repo.create_project(client_id=cid, name=body.name, data=body.model_dump())
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@workspace_router.get("/api/projects/{project_id}")
def get_project(project_id: str, request: Request) -> dict[str, Any]:
    pid = _uuid(project_id, "project")
    proj = request.app.state.ws_repo.get_project(pid)
    if proj is None:
        raise HTTPException(status_code=404, detail="Project not found.")
    proj["work_items"] = request.app.state.ws_repo.list_work_items(project_id=pid, limit=100)
    proj["deliveries"] = request.app.state.delivery_service.list_packages(project_id=pid, limit=50)
    return proj


@workspace_router.patch("/api/projects/{project_id}")
def update_project(project_id: str, body: UpdateProjectRequest, request: Request) -> dict[str, Any]:
    pid = _uuid(project_id, "project")
    updates = body.model_dump(exclude_unset=True)
    if updates.get("brand_profile_id"):
        brand = request.app.state.render_repo.get_brand_profile(
            updates["brand_profile_id"], updates.get("brand_profile_version")
        )
        if brand is None:
            raise HTTPException(status_code=404, detail="Brand profile not found.")
    try:
        return request.app.state.ws_repo.update_project(pid, updates)
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Project not found.") from exc


@workspace_router.post("/api/projects/{project_id}/status")
def transition_project(project_id: str, body: TransitionStatusRequest, request: Request) -> dict[str, Any]:
    pid = _uuid(project_id, "project")
    try:
        return request.app.state.ws_repo.transition_project(pid, body.status, notes=body.notes, actor=body.actor)
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Project not found.") from exc
    except (InvalidWorkflowTransitionError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@workspace_router.post("/api/projects/{project_id}/media")
def attach_project_media(project_id: str, body: AttachMediaRequest, request: Request) -> dict[str, Any]:
    pid = _uuid(project_id, "project")
    mid = _uuid(body.media_asset_id, "media")
    try:
        return request.app.state.ws_repo.attach_media(pid, mid, role=body.role)
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@workspace_router.delete("/api/projects/{project_id}/media/{media_id}")
def detach_project_media(project_id: str, media_id: str, request: Request) -> dict[str, Any]:
    pid = _uuid(project_id, "project")
    mid = _uuid(media_id, "media")
    return request.app.state.ws_repo.detach_media(pid, mid)


# ------------------------------------------------------------------
# Chunked Resumable Local Uploads
# ------------------------------------------------------------------
@workspace_router.post("/api/uploads", status_code=201)
def create_upload_session(body: CreateUploadSessionRequest, request: Request) -> dict[str, Any]:
    pid = _uuid(body.project_id, "project") if body.project_id else None
    try:
        return request.app.state.upload_service.create_session(
            filename=body.filename,
            total_size_bytes=body.total_size_bytes,
            chunk_size_bytes=body.chunk_size_bytes,
            expected_sha256=body.expected_sha256,
            project_id=pid,
        )
    except UploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@workspace_router.get("/api/uploads/{upload_id}")
def get_upload_session(upload_id: str, request: Request) -> dict[str, Any]:
    uid = _uuid(upload_id, "upload")
    sess = request.app.state.upload_service.public_session(uid)
    if sess is None:
        raise HTTPException(status_code=404, detail="Upload session not found.")
    return sess


@workspace_router.put("/api/uploads/{upload_id}/chunks/{index}")
async def upload_chunk(upload_id: str, index: int, request: Request) -> dict[str, Any]:
    uid = _uuid(upload_id, "upload")
    max_chunk = request.app.state.config.upload.chunk_size_bytes + 65_536
    buf = bytearray()
    async for piece in request.stream():
        buf.extend(piece)
        if len(buf) > max_chunk:
            raise HTTPException(status_code=413, detail="Uploaded chunk exceeds configured limit.")
    chunk_sha = request.headers.get("x-chunk-sha256")
    try:
        return request.app.state.upload_service.write_chunk(
            upload_id=uid,
            index=index,
            data_bytes=bytes(buf),
            chunk_sha256=chunk_sha,
        )
    except UploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@workspace_router.post("/api/uploads/{upload_id}/complete")
def complete_upload(upload_id: str, request: Request) -> dict[str, Any]:
    uid = _uuid(upload_id, "upload")
    try:
        sess, res = request.app.state.upload_service.complete_session(uid)
    except UploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {
        "session": sess,
        "media_asset_id": res.asset.id,
        "duplicate": res.duplicate,
        "job_id": res.job.id,
        "original_filename": res.asset.original_filename,
        "duration_sec": res.asset.duration_sec,
        "width": res.asset.width,
        "height": res.asset.height,
    }


@workspace_router.delete("/api/uploads/{upload_id}")
def abort_upload(upload_id: str, request: Request) -> dict[str, Any]:
    uid = _uuid(upload_id, "upload")
    try:
        return request.app.state.upload_service.abort_session(uid)
    except UploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


# ------------------------------------------------------------------
# Safe Range Preview & Managed Asset Streaming
# ------------------------------------------------------------------
@workspace_router.api_route("/api/media/{media_id}/stream", methods=["GET", "HEAD"])
def stream_media(media_id: str, request: Request) -> Response:
    mid = _uuid(media_id, "media")
    asset = request.app.state.media_repo.get_by_id(mid)
    if asset is None:
        raise HTTPException(status_code=404, detail="Media asset not found.")
    cfg = request.app.state.config
    base = request.app.state.base_dir
    path = resolve_managed_file(
        asset.managed_rel_path,
        cfg.resolved_data_dir(base),
        cfg.resolved_media_originals_dir(base),
        label="media",
    )
    return build_safe_file_response(request, path, support_range=True)


@workspace_router.api_route("/api/renders/{revision_id}/stream", methods=["GET", "HEAD"])
def stream_render(revision_id: str, request: Request) -> Response:
    rid = _uuid(revision_id, "render revision")
    rev = request.app.state.render_repo.get_revision(rid)
    if rev is None or not rev.get("output_rel_path"):
        raise HTTPException(status_code=404, detail="Render output not found.")
    cfg = request.app.state.config
    base = request.app.state.base_dir
    path = resolve_managed_file(
        str(rev["output_rel_path"]),
        cfg.resolved_data_dir(base),
        cfg.resolved_renders_dir(base),
        label="render output",
    )
    return build_safe_file_response(request, path, support_range=True)


@workspace_router.api_route("/api/renders/{revision_id}/contact-sheet", methods=["GET", "HEAD"])
def get_render_contact_sheet(revision_id: str, request: Request) -> Response:
    rid = _uuid(revision_id, "render revision")
    rev = request.app.state.render_repo.get_revision(rid)
    if rev is None or not rev.get("contact_sheet_rel_path"):
        raise HTTPException(status_code=404, detail="Contact sheet not found.")
    cfg = request.app.state.config
    base = request.app.state.base_dir
    path = resolve_managed_file(
        str(rev["contact_sheet_rel_path"]),
        cfg.resolved_data_dir(base),
        cfg.resolved_renders_dir(base),
        label="contact sheet",
    )
    return build_safe_file_response(request, path, support_range=False)


# ------------------------------------------------------------------
# Candidates Review & Clip Work Items
# ------------------------------------------------------------------
@workspace_router.get("/api/candidates")
def list_candidates_enriched(
    request: Request,
    project_id: str | None = Query(default=None),
    client_id: str | None = Query(default=None),
    rule_pack_id: str | None = Query(default=None, max_length=64),
    status: str | None = Query(default=None, max_length=32),
    min_score: float | None = Query(default=None, ge=0.0, le=100.0),
    min_confidence: float | None = Query(default=None, ge=0.0, le=1.0),
    search: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10_000),
) -> dict[str, Any]:
    pid = _uuid(project_id, "project") if project_id else None
    cid = _uuid(client_id, "client") if client_id else None
    items = request.app.state.ws_repo.list_candidates_enriched(
        project_id=pid, client_id=cid, rule_pack_id=rule_pack_id, status=status,
        min_score=min_score, min_confidence=min_confidence, search=search, limit=limit, offset=offset,
    )
    return {"items": items, "limit": limit, "offset": offset}


@workspace_router.get("/api/clip-work-items")
def list_work_items(
    request: Request,
    project_id: str | None = Query(default=None),
    client_id: str | None = Query(default=None),
    status: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10_000),
) -> dict[str, Any]:
    pid = _uuid(project_id, "project") if project_id else None
    cid = _uuid(client_id, "client") if client_id else None
    items = request.app.state.ws_repo.list_work_items(
        project_id=pid, client_id=cid, status=status, limit=limit, offset=offset
    )
    return {"items": items, "limit": limit, "offset": offset}


@workspace_router.post("/api/clip-work-items", status_code=201)
def create_or_get_work_item(body: CreateWorkItemRequest, request: Request) -> dict[str, Any]:
    cid = _uuid(body.candidate_id, "candidate")
    pid = _uuid(body.project_id, "project") if body.project_id else None
    try:
        return request.app.state.ws_repo.create_or_get_work_item_from_candidate(cid, project_id=pid)
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@workspace_router.post("/api/clip-work-items/batch")
def batch_work_item_action(body: BatchWorkItemActionRequest, request: Request) -> dict[str, Any]:
    pid = _uuid(body.project_id, "project") if body.project_id else None
    target = "shortlisted" if body.action == "shortlist" else "rejected"
    updated: list[str] = []
    errors: list[dict[str, str]] = []
    for raw_cid in body.candidate_ids:
        try:
            cid = _uuid(raw_cid, "candidate")
            wi = request.app.state.ws_repo.create_or_get_work_item_from_candidate(cid, project_id=pid)
            request.app.state.ws_repo.transition_work_item(
                wi["id"], target, rejection_reason=body.reason if target == "rejected" else "", notes="Batch review action."
            )
            updated.append(wi["id"])
        except Exception as exc:
            errors.append({"candidate_id": raw_cid, "error": str(exc)})
    return {"updated": updated, "errors": errors}


@workspace_router.get("/api/clip-work-items/{work_item_id}")
def get_work_item(work_item_id: str, request: Request) -> dict[str, Any]:
    wid = _uuid(work_item_id, "work item")
    wi = request.app.state.ws_repo.get_work_item(wid)
    if wi is None:
        raise HTTPException(status_code=404, detail="Clip work item not found.")
    return wi


@workspace_router.post("/api/clip-work-items/{work_item_id}/status")
def transition_work_item(work_item_id: str, body: TransitionStatusRequest, request: Request) -> dict[str, Any]:
    wid = _uuid(work_item_id, "work item")
    rev_id = _uuid(body.revision_id, "revision") if body.revision_id else None
    try:
        updated = request.app.state.ws_repo.transition_work_item(
            wid, body.status, notes=body.notes, rejection_reason=body.rejection_reason,
            actor=body.actor, revision_id=rev_id,
        )
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Clip work item not found.") from exc
    except (InvalidWorkflowTransitionError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    # Non-fatal Phase 14 policy hook: only fires AFTER explicit human approval, never publishes publicly.
    if body.status == "approved" and updated.get("project_id") and updated.get("media_asset_id"):
        try:
            pub_svc = getattr(request.app.state, "publishing_service", None)
            if pub_svc is not None:
                pub_svc.apply_project_policy_for_approved_asset(
                    project_id=updated["project_id"],
                    media_asset_id=updated["media_asset_id"],
                    work_item_id=wid,
                    render_revision_id=updated.get("active_revision_id"),
                )
        except Exception:
            pass
    return updated


@workspace_router.post("/api/clip-work-items/{work_item_id}/assign-project")
def assign_work_item_project(work_item_id: str, body: AssignWorkItemProjectRequest, request: Request) -> dict[str, Any]:
    wid = _uuid(work_item_id, "work item")
    pid = _uuid(body.project_id, "project")
    try:
        return request.app.state.ws_repo.assign_work_item_project(wid, pid)
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ------------------------------------------------------------------
# Non-Destructive Editor
# ------------------------------------------------------------------
@workspace_router.get("/api/editor-presets/templates")
def get_editor_templates() -> dict[str, Any]:
    return {"items": list_templates()}


@workspace_router.get("/api/editor-presets/caption-styles")
def get_editor_caption_styles() -> dict[str, Any]:
    return {"items": list_caption_style_presets()}


@workspace_router.get("/api/editor/{work_item_id}/face-tracks")
def get_editor_face_tracks(work_item_id: str, request: Request) -> dict[str, Any]:
    wid = _uuid(work_item_id, "work item")
    wi = request.app.state.ws_repo.get_work_item(wid)
    if wi is None:
        raise HTTPException(status_code=404, detail="Clip work item not found.")
    tracks = request.app.state.ws_repo.get_latest_face_tracks(
        wi["media_asset_id"],
        start_sec=wi["resolved_start_sec"],
        end_sec=wi["resolved_end_sec"],
    )
    return {
        "items": tracks,
        "note": "Anonymous face-region tracks only; no biometric identity or active-speaker matching.",
    }


@workspace_router.get("/api/editor/{work_item_id}")
def get_editor_state(work_item_id: str, request: Request) -> dict[str, Any]:
    wid = _uuid(work_item_id, "work item")
    wi = request.app.state.ws_repo.get_work_item(wid)
    if wi is None:
        raise HTTPException(status_code=404, detail="Clip work item not found.")
    words = request.app.state.tx_repo.get_words(wi["transcript_id"], limit=2000) if wi["transcript_id"] else []
    segments = request.app.state.tx_repo.get_segments(wi["transcript_id"], limit=1000) if wi["transcript_id"] else []
    brands = request.app.state.render_repo.list_brand_profiles()
    exports = request.app.state.render_repo.list_export_profiles()
    face_tracks = request.app.state.ws_repo.get_latest_face_tracks(
        wi["media_asset_id"],
        start_sec=wi["resolved_start_sec"],
        end_sec=wi["resolved_end_sec"],
    )
    hydrated_edl = (
        build_edl_from_legacy_draft(
            wi["draft"],
            crop_keyframes=wi["crop_keyframes"],
            media_asset_id=wi["media_asset_id"],
        ).model_dump(mode="json")
        if wi["draft"] is not None
        else None
    )
    return {
        "work_item": wi,
        "transcript_words": words,
        "transcript_segments": segments,
        "brands": brands,
        "export_profiles": exports,
        "templates": list_templates(),
        "caption_presets": list_caption_style_presets(),
        "face_tracks": face_tracks,
        "edl": hydrated_edl,
        "max_snap_sec": request.app.state.config.pause.max_snap_sec,
    }


@workspace_router.put("/api/editor/{work_item_id}/draft")
def save_editor_draft(work_item_id: str, body: SaveDraftRequest, request: Request) -> dict[str, Any]:
    wid = _uuid(work_item_id, "work item")
    updates = body.model_dump(exclude_unset=True)
    if "start_sec" in updates and "end_sec" in updates and updates["end_sec"] <= updates["start_sec"]:
        raise HTTPException(status_code=422, detail="end_sec must exceed start_sec.")
    if "edl" in updates and updates["edl"] is not None:
        try:
            validated_edl = EditDecisionList.model_validate(updates["edl"])
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid EDL specification: {exc.errors()[0].get('msg', 'validation failed')}") from exc
        updates["edl"] = validated_edl.model_dump(mode="json")
        updates["edl_version"] = validated_edl.edl_version
    try:
        return request.app.state.ws_repo.save_draft(wid, updates)
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Edit draft not found.") from exc


@workspace_router.post("/api/editor/{work_item_id}/snap-preview")
def snap_preview(work_item_id: str, body: SnapPreviewRequest, request: Request) -> dict[str, Any]:
    wid = _uuid(work_item_id, "work item")
    if body.requested_end_sec <= body.requested_start_sec:
        raise HTTPException(status_code=422, detail="requested_end_sec must exceed requested_start_sec.")
    try:
        return request.app.state.editor_service.preview_boundary_snap(
            wid, requested_start_sec=body.requested_start_sec, requested_end_sec=body.requested_end_sec
        )
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Clip work item not found.") from exc


@workspace_router.put("/api/editor/{work_item_id}/caption-overrides")
def save_caption_overrides(work_item_id: str, body: SaveCaptionOverridesRequest, request: Request) -> dict[str, Any]:
    wid = _uuid(work_item_id, "work item")
    try:
        items = request.app.state.ws_repo.upsert_caption_overrides(wid, [i.model_dump() for i in body.items])
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"items": items}


@workspace_router.put("/api/editor/{work_item_id}/crop-keyframes")
def save_crop_keyframes(work_item_id: str, body: SaveCropKeyframesRequest, request: Request) -> dict[str, Any]:
    wid = _uuid(work_item_id, "work item")
    try:
        items = request.app.state.ws_repo.replace_crop_keyframes(wid, [k.model_dump() for k in body.keyframes])
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"items": items}


@workspace_router.post("/api/editor/{work_item_id}/render", status_code=202)
def render_from_editor_draft(work_item_id: str, body: EditorRenderRequest, request: Request) -> dict[str, Any]:
    wid = _uuid(work_item_id, "work item")
    try:
        job = request.app.state.editor_service.enqueue_render_from_draft(
            wid, is_preview=body.is_preview, encoder=body.encoder, job_runner=request.app.state.job_runner
        )
    except WorkspaceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"job_id": job.id, "status": job.status.value, "job_type": job.job_type}


# ------------------------------------------------------------------
# Renders listing & Brand profile creation (versioned!)
# ------------------------------------------------------------------
@workspace_router.get("/api/renders")
def list_all_renders(request: Request, limit: int = Query(default=100, ge=1, le=200)) -> dict[str, Any]:
    return {"items": request.app.state.ws_repo.list_all_render_revisions(limit=limit)}


@workspace_router.post("/api/brands", status_code=201)
def create_brand_profile_version(body: CreateBrandProfileRequest, request: Request) -> dict[str, Any]:
    existing = request.app.state.render_repo.get_brand_profile(body.brand_id)
    next_ver = (int(existing["version"]) + 1) if existing is not None else 1
    schema = BrandProfileSchema(
        **body.model_dump(),
        version=next_ver,
        is_example=False,
    )
    return request.app.state.render_repo.save_brand_profile(schema)


# ------------------------------------------------------------------
# Deliveries
# ------------------------------------------------------------------
@workspace_router.get("/api/deliveries")
def list_deliveries(
    request: Request,
    project_id: str | None = Query(default=None),
    client_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    pid = _uuid(project_id, "project") if project_id else None
    cid = _uuid(client_id, "client") if client_id else None
    return {"items": request.app.state.delivery_service.list_packages(project_id=pid, client_id=cid, limit=limit)}


@workspace_router.post("/api/deliveries", status_code=201)
def create_delivery(body: CreateDeliveryRequest, request: Request) -> dict[str, Any]:
    pid = _uuid(body.project_id, "project")
    wids = [_uuid(w, "work item") for w in body.work_item_ids]
    try:
        return request.app.state.delivery_service.create_package(
            project_id=pid, work_item_ids=wids, label=body.label, notes=body.notes, create_zip=body.create_zip
        )
    except DeliveryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@workspace_router.get("/api/deliveries/{package_id}")
def get_delivery(package_id: str, request: Request) -> dict[str, Any]:
    pkg_id = _uuid(package_id, "delivery")
    pkg = request.app.state.delivery_service.get_package(pkg_id)
    if pkg is None:
        raise HTTPException(status_code=404, detail="Delivery package not found.")
    return pkg


@workspace_router.post("/api/deliveries/{package_id}/verify")
def verify_delivery(package_id: str, request: Request) -> dict[str, Any]:
    pkg_id = _uuid(package_id, "delivery")
    try:
        return request.app.state.delivery_service.verify_package(pkg_id)
    except DeliveryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@workspace_router.post("/api/deliveries/{package_id}/mark-delivered")
def mark_delivery_delivered(package_id: str, body: MarkDeliveredRequest, request: Request) -> dict[str, Any]:
    pkg_id = _uuid(package_id, "delivery")
    try:
        return request.app.state.delivery_service.mark_delivered(pkg_id, notes=body.notes)
    except DeliveryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@workspace_router.get("/api/deliveries/{package_id}/download")
def download_delivery_zip(package_id: str, request: Request) -> Response:
    pkg_id = _uuid(package_id, "delivery")
    pkg = request.app.state.delivery_service.get_package(pkg_id)
    if pkg is None or not pkg.get("zip_rel_path"):
        raise HTTPException(status_code=404, detail="Delivery ZIP archive not found.")
    cfg = request.app.state.config
    base = request.app.state.base_dir
    path = resolve_managed_file(
        str(pkg["zip_rel_path"]),
        cfg.resolved_data_dir(base),
        cfg.resolved_deliveries_dir(base),
        label="delivery archive",
    )
    return build_safe_file_response(
        request, path, download_filename=f"delivery-{pkg['package_number']:03d}.zip", support_range=False
    )


# ------------------------------------------------------------------
# Business Reports (operational persisted metrics only)
# ------------------------------------------------------------------
@workspace_router.get("/api/reports/business")
def get_business_report(
    request: Request,
    client_id: str | None = Query(default=None),
    project_id: str | None = Query(default=None),
    date_from: str | None = Query(default=None, max_length=40),
    date_to: str | None = Query(default=None, max_length=40),
) -> dict[str, Any]:
    cid = _uuid(client_id, "client") if client_id else None
    pid = _uuid(project_id, "project") if project_id else None
    return request.app.state.ws_repo.get_business_report(
        client_id=cid, project_id=pid, date_from=date_from, date_to=date_to
    )


@workspace_router.get("/api/reports/business.csv")
def export_business_report_csv(
    request: Request,
    client_id: str | None = Query(default=None),
    project_id: str | None = Query(default=None),
    date_from: str | None = Query(default=None, max_length=40),
    date_to: str | None = Query(default=None, max_length=40),
) -> Response:
    cid = _uuid(client_id, "client") if client_id else None
    pid = _uuid(project_id, "project") if project_id else None
    report = request.app.state.ws_repo.get_business_report(
        client_id=cid, project_id=pid, date_from=date_from, date_to=date_to
    )
    csv_text = request.app.state.ws_repo.format_report_csv(report)
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="cutvera-operations-report.csv"',
            "X-Content-Type-Options": "nosniff",
        },
    )
