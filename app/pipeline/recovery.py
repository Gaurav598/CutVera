"""Startup recovery for interrupted pipeline runs (never assumes unverified stages completed)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.pipeline.checkpoints import verify_checkpoint_valid
from app.pipeline.repositories import PipelineRepository
from app.pipeline.stages import STAGE_ORDER
from app.storage.database import Database


def recover_interrupted_pipeline_runs(
    *,
    db: Database,
    pipeline_repo: PipelineRepository,
    data_dir: Path,
    originals_dir: Path,
    renders_dir: Path,
) -> list[dict[str, Any]]:
    """Mark in-flight runs/stage attempts interrupted and record last verified checkpoint."""
    now = datetime.now(timezone.utc).isoformat()
    with db.read_connection() as conn:
        rows = conn.execute(
            "SELECT id, media_asset_id, stage_fingerprints_json FROM pipeline_runs WHERE status IN ('running', 'queued');"
        ).fetchall()

    recovered: list[dict[str, Any]] = []
    for row in rows:
        run_id = str(row["id"])
        mid = row["media_asset_id"]
        checkpoints = pipeline_repo.get_checkpoints(run_id, media_asset_id=mid)
        import json
        try:
            fps = json.loads(row["stage_fingerprints_json"] or "{}")
        except (ValueError, TypeError):
            fps = {}

        last_valid: str | None = None
        next_safe: str | None = None
        for st in STAGE_ORDER:
            cp = checkpoints.get(st.value)
            ok, _reason = verify_checkpoint_valid(
                stage=st,
                checkpoint=cp,
                expected_fingerprint=fps.get(st.value, ""),
                db=db,
                data_dir=data_dir,
                originals_dir=originals_dir,
                renders_dir=renders_dir,
            )
            if ok:
                last_valid = st.value
            elif next_safe is None:
                next_safe = st.value
                break

        with db.write_transaction() as conn:
            conn.execute(
                "UPDATE pipeline_stage_runs SET status = 'cancelled', error_code = 'process_interrupted', error_message = 'Process exited before stage completed.', completed_at = ? WHERE pipeline_run_id = ? AND status = 'running';",
                (now, run_id),
            )
            conn.execute(
                "UPDATE pipeline_run_media SET status = 'interrupted', error_code = 'process_interrupted', error_message = 'Interrupted during shutdown.', updated_at = ? WHERE pipeline_run_id = ? AND status = 'running';",
                (now, run_id),
            )
        updated = pipeline_repo.update_run(
            run_id,
            status="interrupted",
            error_code="process_interrupted",
            error_message="Run interrupted when previous process exited. Resume to continue from last verified checkpoint.",
            recovery_meta={
                "recovered_at": now,
                "last_verified_stage": last_valid,
                "next_safe_stage": next_safe or STAGE_ORDER[0].value,
            },
        )
        recovered.append(updated)
    return recovered
