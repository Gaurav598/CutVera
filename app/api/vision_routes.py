"""Loopback FastAPI routes for Phase 11 multimodal visual analysis, comparisons & Nomic embeddings."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from app.evaluation.model_registry import list_model_registry
from app.storage.paths import UnsafePathError, ensure_safe_contained_path
from app.vision.adapter import ExperimentalModelBlockedError
from app.vision.schemas import (
    AnalyzeCandidateVisualRequest,
    CompareTextModelsRequest,
    CompareVisionModelsRequest,
    ComputeEmbeddingsRequest,
    SimilaritySearchRequest,
)
from app.vision.service import CandidateNotFoundError

vision_router = APIRouter()


def _uuid(raw: str, label: str) -> str:
    try:
        return str(uuid.UUID(raw))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid {label} identifier.") from exc


@vision_router.get("/api/vision/health")
def vision_health(request: Request) -> dict[str, Any]:
    svc = request.app.state.vision_service
    h = svc.adapter.health_check()
    return {
        **h,
        "enabled_in_config": request.app.state.config.vision.enabled,
        "default_model": request.app.state.config.vision.default_model,
        "comparison_model": request.app.state.config.vision.comparison_model,
        "embedding_model": request.app.state.config.vision.embedding_model,
        "active_capture_session": svc.repo.has_active_capture_session(),
    }


@vision_router.get("/api/vision/models")
def vision_models(request: Request) -> dict[str, Any]:
    svc = request.app.state.vision_service
    reg = {m["model_name"]: m for m in list_model_registry(request.app.state.db)}
    items: list[dict[str, Any]] = []
    for cap in svc.adapter.discover_models():
        r = reg.get(cap.model_name)
        items.append(
            {
                "model_name": cap.model_name,
                "digest": cap.digest,
                "size_bytes": cap.size_bytes,
                "family": cap.family,
                "parameter_size": cap.parameter_size,
                "quantization": cap.quantization,
                "context_length": cap.context_length,
                "embedding_length": cap.embedding_length,
                "capabilities": list(cap.capabilities),
                "license_spdx": r["license_spdx"] if r else "NEEDS_REVIEW",
                "verification_status": r["verification_status"] if r else "NEEDS_REVIEW",
                "commercial_use_status": r["commercial_use_status"] if r else "NEEDS_REVIEW",
            }
        )
    return {"items": items}


@vision_router.post("/api/vision/models/{model_name:path}/unload")
def unload_vision_model(model_name: str, request: Request) -> dict[str, Any]:
    ok = request.app.state.vision_service.adapter.unload_model(model_name)
    return {"model_name": model_name, "unloaded": ok}


@vision_router.post("/api/vision/candidates/{candidate_id}/analyze", status_code=201)
def analyze_candidate_visual(
    candidate_id: str, body: AnalyzeCandidateVisualRequest, request: Request
) -> dict[str, Any]:
    cid = _uuid(candidate_id, "candidate")
    did = _uuid(body.dataset_id, "dataset") if body.dataset_id else None
    try:
        return request.app.state.vision_service.analyze_candidate(
            cid,
            model_name=body.model_name,
            content_type=body.content_type,
            dataset_id=did,
            allow_experimental=body.allow_experimental,
            max_frames=body.max_frames,
            retain_audit_frames=body.retain_audit_frames,
            is_synthetic=body.is_synthetic,
        )
    except CandidateNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ExperimentalModelBlockedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@vision_router.get("/api/vision/candidates/{candidate_id}/runs")
def list_candidate_visual_runs(
    candidate_id: str, request: Request, limit: int = Query(default=20, ge=1, le=100)
) -> dict[str, Any]:
    cid = _uuid(candidate_id, "candidate")
    return {"items": request.app.state.vision_service.repo.list_runs_for_candidate(cid, limit=limit)}


@vision_router.get("/api/vision/runs/{run_id}")
def get_visual_run(run_id: str, request: Request) -> dict[str, Any]:
    rid = _uuid(run_id, "visual run")
    run = request.app.state.vision_service.repo.get_visual_run(rid)
    if run is None:
        raise HTTPException(status_code=404, detail="Visual analysis run not found.")
    return run


@vision_router.get("/api/vision/runs/{run_id}/frames/{frame_id}")
def serve_visual_frame(run_id: str, frame_id: str, request: Request) -> FileResponse:
    rid = _uuid(run_id, "visual run")
    fid = _uuid(frame_id, "frame")
    rec = request.app.state.vision_service.repo.get_frame_record(rid, fid)
    if rec is None or rec.get("cleaned_up") or not rec.get("rel_path"):
        raise HTTPException(status_code=404, detail="Sampled frame is unavailable or cleaned up.")
    svc = request.app.state.vision_service
    try:
        path = ensure_safe_contained_path(
            svc.data_dir / str(rec["rel_path"]),
            svc.vision_cache_dir,
            label="visual sampled frame",
        )
    except UnsafePathError as exc:
        raise HTTPException(status_code=403, detail="Disallowed frame path.") from exc
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Frame file not found on disk.")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@vision_router.post("/api/vision/candidates/{candidate_id}/compare", status_code=201)
def compare_vision_models(
    candidate_id: str, body: CompareVisionModelsRequest, request: Request
) -> dict[str, Any]:
    cid = _uuid(candidate_id, "candidate")
    did = _uuid(body.dataset_id, "dataset") if body.dataset_id else None
    try:
        return request.app.state.vision_benchmark_service.compare_vision_models(
            cid,
            model_a=body.model_a,
            model_b=body.model_b,
            content_type=body.content_type,
            dataset_id=did,
            allow_experimental=body.allow_experimental,
            max_frames=body.max_frames,
            is_synthetic=body.is_synthetic,
        )
    except CandidateNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ExperimentalModelBlockedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@vision_router.post("/api/vision/candidates/{candidate_id}/compare-text", status_code=201)
def compare_text_models(
    candidate_id: str, body: CompareTextModelsRequest, request: Request
) -> dict[str, Any]:
    cid = _uuid(candidate_id, "candidate")
    did = _uuid(body.dataset_id, "dataset") if body.dataset_id else None
    try:
        return request.app.state.vision_benchmark_service.compare_text_models(
            cid,
            model_a=body.model_a,
            model_b=body.model_b,
            dataset_id=did,
            allow_experimental=body.allow_experimental,
            is_synthetic=body.is_synthetic,
        )
    except CandidateNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ExperimentalModelBlockedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@vision_router.get("/api/vision/comparisons")
def list_comparisons(
    request: Request,
    candidate_id: str | None = Query(default=None),
    dataset_id: str | None = Query(default=None),
    kind: str | None = Query(default=None, max_length=24),
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, Any]:
    cid = _uuid(candidate_id, "candidate") if candidate_id else None
    did = _uuid(dataset_id, "dataset") if dataset_id else None
    return {
        "items": request.app.state.vision_service.repo.list_comparisons(
            candidate_id=cid, dataset_id=did, comparison_kind=kind, limit=limit
        )
    }


@vision_router.get("/api/vision/comparisons/{comparison_id}")
def get_comparison(comparison_id: str, request: Request) -> dict[str, Any]:
    cmp_id = _uuid(comparison_id, "comparison")
    res = request.app.state.vision_service.repo.get_comparison(cmp_id)
    if res is None:
        raise HTTPException(status_code=404, detail="Model comparison run not found.")
    return res


@vision_router.post("/api/vision/embeddings/index")
def index_embeddings(body: ComputeEmbeddingsRequest, request: Request) -> dict[str, Any]:
    ids = [_uuid(x, "source") for x in body.source_ids]
    try:
        return request.app.state.embedding_service.index_sources(source_kind=body.source_kind, source_ids=ids)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Embedding service unavailable: {type(exc).__name__}") from exc


@vision_router.post("/api/vision/embeddings/search")
def search_embeddings(body: SimilaritySearchRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.embedding_service.search_similar(
            query_text=body.query_text,
            source_kind=body.source_kind,
            top_k=body.top_k,
            min_cosine=body.min_cosine,
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Embedding search unavailable: {type(exc).__name__}") from exc
