"""Loopback FastAPI routes for Phase 10 Quality Evaluation, Datasets, Annotations, Benchmarks & Model Registry."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.evaluation.repository import DatasetFrozenError, EvaluationNotFoundError
from app.evaluation.schemas import (
    EVENT_CATEGORIES,
    REJECTION_REASONS,
    RUBRIC_DIMENSIONS,
    AddDatasetMediaRequest,
    CreateDatasetRequest,
    CreateGoldAnnotationRequest,
    RunBenchmarkRequest,
    SubmitCandidateReviewRequest,
    TranscriptCorrectionRequest,
    UpdateDatasetStatusRequest,
    UpdateGoldAnnotationRequest,
)

evaluation_router = APIRouter()


def _uuid(raw: str, label: str) -> str:
    try:
        return str(uuid.UUID(raw))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid {label} identifier.") from exc


@evaluation_router.get("/api/evaluation/overview")
def evaluation_overview(request: Request) -> dict[str, Any]:
    svc = request.app.state.evaluation_service
    return {
        **svc.repo.get_dashboard_overview(),
        "event_categories": list(EVENT_CATEGORIES),
        "rejection_reasons": list(REJECTION_REASONS),
        "rubric_dimensions": {k: list(v) for k, v in RUBRIC_DIMENSIONS.items()},
        "profiles": svc.repo.list_profiles(),
    }


@evaluation_router.get("/api/evaluation/profiles")
def list_eval_profiles(request: Request) -> dict[str, Any]:
    return {"items": request.app.state.evaluation_service.repo.list_profiles()}


@evaluation_router.get("/api/evaluation/models")
def list_model_license_audit(request: Request, refresh: bool = Query(default=False)) -> dict[str, Any]:
    items = request.app.state.evaluation_service.get_model_audit(refresh_ollama=refresh)
    return {"items": items}


@evaluation_router.post("/api/evaluation/datasets", status_code=201)
def create_eval_dataset(body: CreateDatasetRequest, request: Request) -> dict[str, Any]:
    data = body.model_dump()
    if data.get("client_id"):
        data["client_id"] = _uuid(data["client_id"], "client")
    if data.get("project_id"):
        data["project_id"] = _uuid(data["project_id"], "project")
    return request.app.state.evaluation_service.repo.create_dataset(data)


@evaluation_router.get("/api/evaluation/datasets")
def list_eval_datasets(
    request: Request,
    content_type: str | None = Query(default=None, max_length=40),
    status: str | None = Query(default=None, max_length=32),
    project_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, Any]:
    pid = _uuid(project_id, "project") if project_id else None
    return {
        "items": request.app.state.evaluation_service.repo.list_datasets(
            content_type=content_type, status=status, project_id=pid, limit=limit
        )
    }


@evaluation_router.get("/api/evaluation/datasets/{dataset_id}")
def get_eval_dataset(dataset_id: str, request: Request) -> dict[str, Any]:
    did = _uuid(dataset_id, "dataset")
    ds = request.app.state.evaluation_service.repo.get_dataset(did)
    if ds is None:
        raise HTTPException(status_code=404, detail="Evaluation dataset not found.")
    return ds


@evaluation_router.post("/api/evaluation/datasets/{dataset_id}/clone", status_code=201)
def clone_eval_dataset_version(dataset_id: str, request: Request) -> dict[str, Any]:
    did = _uuid(dataset_id, "dataset")
    try:
        return request.app.state.evaluation_service.repo.clone_new_version(did)
    except EvaluationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@evaluation_router.post("/api/evaluation/datasets/{dataset_id}/status")
def update_eval_dataset_status(dataset_id: str, body: UpdateDatasetStatusRequest, request: Request) -> dict[str, Any]:
    did = _uuid(dataset_id, "dataset")
    try:
        return request.app.state.evaluation_service.repo.set_dataset_status(did, body.status)
    except EvaluationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@evaluation_router.post("/api/evaluation/datasets/{dataset_id}/media", status_code=201)
def add_eval_dataset_media(dataset_id: str, body: AddDatasetMediaRequest, request: Request) -> dict[str, Any]:
    did = _uuid(dataset_id, "dataset")
    mid = _uuid(body.media_asset_id, "media")
    try:
        return request.app.state.evaluation_service.repo.add_media_member(
            did, media_asset_id=mid, authorization_basis=body.authorization_basis, notes=body.notes
        )
    except EvaluationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (DatasetFrozenError, ValueError) as exc:
        raise HTTPException(status_code=409 if isinstance(exc, DatasetFrozenError) else 400, detail=str(exc)) from exc


@evaluation_router.post("/api/evaluation/datasets/{dataset_id}/annotations", status_code=201)
def create_gold_annotation(dataset_id: str, body: CreateGoldAnnotationRequest, request: Request) -> dict[str, Any]:
    did = _uuid(dataset_id, "dataset")
    data = body.model_dump()
    data["media_asset_id"] = _uuid(data["media_asset_id"], "media")
    try:
        return request.app.state.evaluation_service.repo.create_annotation(did, data)
    except DatasetFrozenError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@evaluation_router.patch("/api/evaluation/datasets/{dataset_id}/annotations/{annotation_id}")
def update_gold_annotation(dataset_id: str, annotation_id: str, body: UpdateGoldAnnotationRequest, request: Request) -> dict[str, Any]:
    did = _uuid(dataset_id, "dataset")
    aid = _uuid(annotation_id, "annotation")
    try:
        return request.app.state.evaluation_service.repo.update_annotation(did, aid, body.model_dump(exclude_unset=True))
    except EvaluationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DatasetFrozenError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@evaluation_router.get("/api/evaluation/annotations/{annotation_id}/history")
def get_gold_annotation_history(annotation_id: str, request: Request) -> dict[str, Any]:
    aid = _uuid(annotation_id, "annotation")
    return {"items": request.app.state.evaluation_service.repo.get_annotation_history(aid)}


@evaluation_router.post("/api/evaluation/datasets/{dataset_id}/reviews", status_code=201)
def submit_candidate_review_endpoint(dataset_id: str, body: SubmitCandidateReviewRequest, request: Request) -> dict[str, Any]:
    did = _uuid(dataset_id, "dataset")
    cid = _uuid(body.candidate_id, "candidate")
    rev_id = _uuid(body.render_revision_id, "render revision") if body.render_revision_id else None
    try:
        return request.app.state.evaluation_service.repo.submit_candidate_review(
            did,
            candidate_id=cid,
            blind_mode=body.blind_mode,
            decision=body.decision.value,
            rejection_reason=body.rejection_reason,
            rejection_note=body.rejection_note,
            review_duration_sec=body.review_duration_sec,
            reviewer_name=body.reviewer_name,
            rubric_ratings=body.rubric_ratings,
            render_revision_id=rev_id,
        )
    except EvaluationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DatasetFrozenError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@evaluation_router.post("/api/evaluation/datasets/{dataset_id}/transcript-corrections", status_code=201)
def add_transcript_correction_endpoint(dataset_id: str, body: TranscriptCorrectionRequest, request: Request) -> dict[str, Any]:
    did = _uuid(dataset_id, "dataset")
    data = body.model_dump()
    data["transcription_id"] = _uuid(data["transcription_id"], "transcription")
    if data.get("transcript_word_id"):
        data["transcript_word_id"] = _uuid(data["transcript_word_id"], "transcript word")
    try:
        return request.app.state.evaluation_service.repo.add_transcript_correction(did, data)
    except EvaluationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DatasetFrozenError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@evaluation_router.post("/api/evaluation/datasets/{dataset_id}/benchmarks", status_code=201)
def run_benchmark_endpoint(dataset_id: str, body: RunBenchmarkRequest, request: Request) -> dict[str, Any]:
    did = _uuid(dataset_id, "dataset")
    drid = _uuid(body.detection_run_id, "detection run") if body.detection_run_id else None
    try:
        return request.app.state.evaluation_service.run_benchmark(
            did,
            detection_run_id=drid,
            iou_thresholds=body.iou_thresholds,
            k_values=body.k_values,
            min_gold_coverage=body.min_gold_coverage_for_match,
            freeze_dataset=body.freeze_dataset,
            case_sensitive_wer=body.case_sensitive_wer,
            strip_punctuation_wer=body.strip_punctuation_wer,
        )
    except EvaluationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@evaluation_router.get("/api/evaluation/benchmarks")
def list_benchmark_runs_endpoint(
    request: Request,
    dataset_id: str | None = Query(default=None),
    content_type: str | None = Query(default=None, max_length=40),
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, Any]:
    did = _uuid(dataset_id, "dataset") if dataset_id else None
    return {
        "items": request.app.state.evaluation_service.repo.list_benchmark_runs(
            dataset_id=did, content_type=content_type, limit=limit
        )
    }


@evaluation_router.get("/api/evaluation/benchmarks/compare")
def compare_benchmarks_endpoint(request: Request, run_a: str = Query(...), run_b: str = Query(...)) -> dict[str, Any]:
    ra = _uuid(run_a, "benchmark run A")
    rb = _uuid(run_b, "benchmark run B")
    try:
        return request.app.state.evaluation_service.compare_benchmarks(ra, rb)
    except EvaluationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@evaluation_router.get("/api/evaluation/benchmarks/{run_id}")
def get_benchmark_run_endpoint(run_id: str, request: Request) -> dict[str, Any]:
    rid = _uuid(run_id, "benchmark run")
    run = request.app.state.evaluation_service.repo.get_benchmark_run(rid)
    if run is None:
        raise HTTPException(status_code=404, detail="Benchmark run not found.")
    return run


@evaluation_router.get("/api/evaluation/benchmarks/{run_id}/export")
def export_benchmark_endpoint(run_id: str, request: Request) -> dict[str, Any]:
    rid = _uuid(run_id, "benchmark run")
    try:
        return request.app.state.evaluation_service.export_benchmark_json(rid)
    except EvaluationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
