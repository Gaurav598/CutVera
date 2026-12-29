"""Checkpoint verification ensuring resumed stages rely only on valid, unchanged artifacts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.pipeline.stages import PipelineStage
from app.services.media_ingest import stream_sha256
from app.storage.database import Database
from app.storage.paths import UnsafePathError, ensure_safe_contained_path


def verify_checkpoint_valid(
    *,
    stage: PipelineStage,
    checkpoint: dict[str, Any] | None,
    expected_fingerprint: str,
    db: Database,
    data_dir: Path,
    originals_dir: Path,
    renders_dir: Path,
) -> tuple[bool, str]:
    """Validate that a checkpoint matches the expected fingerprint AND backing artifacts still exist."""
    if checkpoint is None:
        return False, "missing_checkpoint"
    if not checkpoint.get("verified"):
        return False, "checkpoint_unverified"
    if checkpoint.get("fingerprint") != expected_fingerprint:
        return False, "fingerprint_mismatch"

    refs = checkpoint.get("artifact_refs") or {}
    if stage == PipelineStage.SOURCE_VALIDATION:
        rel = refs.get("managed_rel_path")
        expected_sha = checkpoint.get("source_media_sha256")
        if not rel or not expected_sha:
            return False, "missing_source_ref"
        try:
            path = ensure_safe_contained_path(data_dir / rel, originals_dir, label="source media")
        except UnsafePathError:
            return False, "unsafe_source_path"
        if not path.is_file():
            return False, "source_file_deleted"
        actual_sha, _ = stream_sha256(path)
        if actual_sha != expected_sha:
            return False, "source_hash_changed"
        return True, "ok"

    if stage == PipelineStage.AUDIO_SELECTION:
        return (refs.get("stream_index") is not None), "ok" if refs.get("stream_index") is not None else "missing_stream_index"

    if stage == PipelineStage.TRANSCRIPTION:
        tx_id = refs.get("transcription_id")
        if not tx_id:
            return False, "missing_transcription_id"
        with db.read_connection() as conn:
            row = conn.execute("SELECT status FROM transcriptions WHERE id = ?;", (tx_id,)).fetchone()
        if row is None or str(row["status"]) not in {"completed", "review_required", "approved"}:
            return False, "transcription_missing_or_incomplete"
        return True, "ok"

    if stage == PipelineStage.MOMENT_DETECTION:
        det_id = refs.get("detection_run_id")
        if not det_id:
            return False, "missing_detection_run_id"
        with db.read_connection() as conn:
            row = conn.execute("SELECT status FROM detection_runs WHERE id = ?;", (det_id,)).fetchone()
        if row is None or str(row["status"]) != "completed":
            return False, "detection_run_missing_or_incomplete"
        return True, "ok"

    if stage == PipelineStage.CANDIDATE_PREPARATION:
        return (refs.get("work_item_ids") is not None), "ok" if refs.get("work_item_ids") is not None else "missing_work_items"

    if stage == PipelineStage.EDIT_RENDER_PREP:
        return (refs.get("prepared_work_item_ids") is not None), "ok"

    if stage == PipelineStage.RENDERING:
        rev_ids = refs.get("render_revision_ids") or []
        if not rev_ids:
            return False, "missing_render_revisions"
        with db.read_connection() as conn:
            for rid in rev_ids:
                row = conn.execute("SELECT output_rel_path, status FROM render_revisions WHERE id = ?;", (rid,)).fetchone()
                if row is None or not row["output_rel_path"]:
                    return False, "render_revision_missing"
                try:
                    p = ensure_safe_contained_path(data_dir / str(row["output_rel_path"]), renders_dir, label="render output")
                    if not p.is_file():
                        return False, "render_output_missing"
                except UnsafePathError:
                    return False, "unsafe_render_path"
        return True, "ok"

    if stage == PipelineStage.QA:
        qa_ids = refs.get("qa_report_ids") or []
        if not qa_ids:
            return False, "missing_qa_reports"
        with db.read_connection() as conn:
            for qid in qa_ids:
                if conn.execute("SELECT id FROM render_qa_reports WHERE id = ?;", (qid,)).fetchone() is None:
                    return False, "qa_report_missing"
        return True, "ok"

    if stage == PipelineStage.DELIVERY:
        pkg_id = refs.get("delivery_package_id")
        if not pkg_id:
            return False, "missing_delivery_package"
        with db.read_connection() as conn:
            if conn.execute("SELECT id FROM delivery_packages WHERE id = ?;", (pkg_id,)).fetchone() is None:
                return False, "delivery_package_missing"
        return True, "ok"

    return False, "unverified_stage"
