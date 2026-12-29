"""Loopback API routes for Phase 7 recorded-video pipeline orchestration & VOD human evaluation."""

from __future__ import annotations

import threading
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.pipeline.orchestrator import PipelineConflictError, PipelineNotFoundError
from app.pipeline.schemas import (
    CreatePipelineRunRequest,
    RecordVodEvaluationRequest,
    ResumePipelineRunRequest,
    RetryStageRequest,
)
from app.pipeline.stages import PipelineStage

pipeline_router = APIRouter()


def _uuid(raw: str, label: str) -> str:
    try:
        return str(uuid.UUID(raw))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid {label} identifier.") from exc


@pipeline_router.post("/api/pipeline/runs", status_code=202)
def create_pipeline_run(body: CreatePipelineRunRequest, request: Request) -> dict[str, Any]:
    orch = request.app.state.pipeline_orchestrator
    pid = _uuid(body.project_id, "project") if body.project_id else None
    mid = _uuid(body.media_asset_id, "media") if body.media_asset_id else None
    if not pid and not mid:
        raise HTTPException(status_code=400, detail="Provide either project_id or media_asset_id.")
    overrides = dict(body.policy_overrides)
    if body.rule_pack_id:
        overrides["rule_pack_id"] = body.rule_pack_id
    if body.whisper_model:
        overrides["whisper_model"] = body.whisper_model
    if body.enable_vad is not None:
        overrides["enable_vad"] = body.enable_vad
    overrides["enable_ai_advisory"] = bool(body.enable_ai_advisory)

    try:
        if pid and not mid:
            run = orch.create_project_batch_run(project_id=pid, policy_overrides=overrides)
        else:
            run = orch.create_media_run(
                media_asset_id=mid,  # type: ignore[arg-type]
                project_id=pid,
                audio_stream_index=body.audio_stream_index,
                policy_overrides=overrides,
            )
    except PipelineConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if body.run_async:
        def _bg() -> None:
            try:
                orch.execute_run(run["id"], render_selected=body.render_recommended)
            except Exception:
                pass
        threading.Thread(target=_bg, name=f"ac-pipe-{run['id'][:8]}", daemon=True).start()
        return run
    return orch.execute_run(run["id"], render_selected=body.render_recommended)


@pipeline_router.get("/api/pipeline/runs")
def list_pipeline_runs(
    request: Request,
    project_id: str | None = Query(default=None),
    status: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, Any]:
    pid = _uuid(project_id, "project") if project_id else None
    items = request.app.state.pipeline_repo.list_runs(project_id=pid, status=status, limit=limit)
    return {"items": items, "limit": limit}


@pipeline_router.get("/api/pipeline/runs/{run_id}")
def get_pipeline_run(run_id: str, request: Request) -> dict[str, Any]:
    rid = _uuid(run_id, "pipeline run")
    run = request.app.state.pipeline_repo.get_run(rid)
    if run is None:
        raise HTTPException(status_code=404, detail="Pipeline run not found.")
    return run


@pipeline_router.get("/api/pipeline/runs/{run_id}/stages")
def get_pipeline_run_stages(run_id: str, request: Request) -> dict[str, Any]:
    rid = _uuid(run_id, "pipeline run")
    run = request.app.state.pipeline_repo.get_run(rid)
    if run is None:
        raise HTTPException(status_code=404, detail="Pipeline run not found.")
    return {"run_id": rid, "stages": run["stages"], "checkpoints": run["checkpoints"], "errors": run["errors"]}


@pipeline_router.post("/api/pipeline/runs/{run_id}/resume")
def resume_pipeline_run(run_id: str, body: ResumePipelineRunRequest, request: Request) -> dict[str, Any]:
    rid = _uuid(run_id, "pipeline run")
    orch = request.app.state.pipeline_orchestrator
    if request.app.state.pipeline_repo.get_run(rid) is None:
        raise HTTPException(status_code=404, detail="Pipeline run not found.")
    wids = [_uuid(w, "work item") for w in body.selected_work_item_ids]
    if body.run_async:
        def _bg() -> None:
            try:
                orch.execute_run(
                    rid,
                    audio_stream_index=body.audio_stream_index,
                    selected_work_item_ids=wids,
                    render_selected=body.render_selected,
                )
            except Exception:
                pass
        threading.Thread(target=_bg, name=f"ac-pipe-res-{rid[:8]}", daemon=True).start()
        return request.app.state.pipeline_repo.get_run(rid) or {}
    return orch.execute_run(
        rid,
        audio_stream_index=body.audio_stream_index,
        selected_work_item_ids=wids,
        render_selected=body.render_selected,
    )


@pipeline_router.post("/api/pipeline/runs/{run_id}/cancel")
def cancel_pipeline_run(run_id: str, request: Request) -> dict[str, Any]:
    rid = _uuid(run_id, "pipeline run")
    try:
        return request.app.state.pipeline_orchestrator.cancel_run(rid)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@pipeline_router.post("/api/pipeline/runs/{run_id}/retry-stage")
def retry_pipeline_stage(run_id: str, body: RetryStageRequest, request: Request) -> dict[str, Any]:
    rid = _uuid(run_id, "pipeline run")
    orch = request.app.state.pipeline_orchestrator
    if request.app.state.pipeline_repo.get_run(rid) is None:
        raise HTTPException(status_code=404, detail="Pipeline run not found.")
    stage_enum = PipelineStage(body.stage)
    if body.run_async:
        def _bg() -> None:
            try:
                orch.retry_stage(rid, stage_enum)
            except Exception:
                pass
        threading.Thread(target=_bg, name=f"ac-pipe-rt-{rid[:8]}", daemon=True).start()
        return request.app.state.pipeline_repo.get_run(rid) or {}
    return orch.retry_stage(rid, stage_enum)


@pipeline_router.get("/api/projects/{project_id}/processing-summary")
def get_project_processing_summary(project_id: str, request: Request) -> dict[str, Any]:
    pid = _uuid(project_id, "project")
    if request.app.state.ws_repo.get_project(pid) is None:
        raise HTTPException(status_code=404, detail="Project not found.")
    return request.app.state.pipeline_repo.refresh_project_summary(pid)


@pipeline_router.get("/api/pipeline/policies")
def list_processing_policies(request: Request) -> dict[str, Any]:
    return {"items": request.app.state.pipeline_repo.list_policies(limit=50)}


@pipeline_router.post("/api/pipeline/evaluate-vod", status_code=201)
def record_vod_evaluation(body: RecordVodEvaluationRequest, request: Request) -> dict[str, Any]:
    """Record human VOD labels and compute event-level precision/recall when ground truth exists."""
    good_labels = {"good_moment", "good_client_ready_clip", "missing_important_moment"}
    bad_labels = {"false_positive", "bad_moment"}
    gt_intervals = [(x.start_sec, x.end_sec) for x in body.labels if x.label in good_labels]
    fp_count = sum(1 for x in body.labels if x.label in bad_labels)

    metrics: dict[str, Any] = {
        "label_count": len(body.labels),
        "ground_truth_count": len(gt_intervals),
        "explicit_false_positive_labels": fp_count,
        "precision": None,
        "recall": None,
        "f1": None,
        "note": "Precision/recall computed only when detection_run_id and ground-truth intervals are supplied.",
    }
    if body.detection_run_id and gt_intervals:
        drid = _uuid(body.detection_run_id, "detection run")
        cands = request.app.state.det_repo.list_candidates(drid, limit=200)
        matched_gt: set[int] = set()
        tp = 0
        for c in cands:
            cs, ce = float(c["start_sec"]), float(c["end_sec"])
            best_i: int | None = None
            best_iou = 0.0
            for gi, (gs, ge) in enumerate(gt_intervals):
                if gi in matched_gt:
                    continue
                inter = max(0.0, min(ce, ge) - max(cs, gs))
                union = max(ce, ge) - min(cs, gs)
                iou = (inter / union) if union > 0 else 0.0
                if iou >= body.iou_threshold and iou > best_iou:
                    best_iou = iou
                    best_i = gi
            if best_i is not None:
                matched_gt.add(best_i)
                tp += 1
        fp = max(0, len(cands) - tp)
        fn = max(0, len(gt_intervals) - tp)
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
        metrics.update({"tp": tp, "fp": fp, "fn": fn, "precision": round(prec, 4), "recall": round(rec, 4), "f1": round(f1, 4)})

    label_counts: dict[str, int] = {}
    for item in body.labels:
        label_counts[item.label] = label_counts.get(item.label, 0) + 1
    metrics["label_breakdown"] = label_counts

    return request.app.state.det_repo.save_evaluation(
        dataset_id=body.dataset_id,
        dataset_version=1,
        fixture_provenance=body.fixture_provenance,
        is_synthetic=body.is_synthetic,
        metrics=metrics,
        details={"labels": [l.model_dump() for l in body.labels]},
        detection_run_id=_uuid(body.detection_run_id, "detection run") if body.detection_run_id else None,
    )
