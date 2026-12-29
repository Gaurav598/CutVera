"""SQLite repository for Phase 7 pipeline runs, stage history, checkpoints, batch items, errors & summaries."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Sequence

from app.logging_setup import redact_text, redact_value
from app.pipeline.policies import ProcessingPolicy
from app.pipeline.stages import ACTIVE_PIPELINE_STATUSES, PipelineStage
from app.storage.database import Database


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _jloads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _jdumps(val: Any) -> str:
    return json.dumps(redact_value(val), ensure_ascii=True, separators=(",", ":"))


class PipelineRepository:
    """Durable store for Phase 7 orchestration metadata (zero media blobs)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def save_policy(self, policy: ProcessingPolicy) -> str:
        digest = policy.sha256()
        with self.db.read_connection() as conn:
            existing = conn.execute(
                "SELECT id FROM processing_policies WHERE policy_key = ? AND sha256 = ? LIMIT 1;",
                (policy.policy_key, digest),
            ).fetchone()
            if existing is not None:
                return str(existing["id"])
            ver_row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS v FROM processing_policies WHERE policy_key = ?;",
                (policy.policy_key,),
            ).fetchone()
            next_ver = int(ver_row["v"])

        eff = policy.model_copy(update={"version": next_ver})
        pid = f"{eff.policy_key}@v{eff.version}"
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO processing_policies (id, policy_key, version, content_type, sha256, policy_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (pid, eff.policy_key, eff.version, eff.content_type, eff.sha256(), eff.model_dump_json(), _utc_now()),
            )
        return pid

    def get_policy(self, policy_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM processing_policies WHERE id = ?;", (policy_id,)).fetchone()
        if row is None:
            return None
        return {
            "id": str(row["id"]),
            "policy_key": str(row["policy_key"]),
            "version": int(row["version"]),
            "content_type": str(row["content_type"]),
            "sha256": str(row["sha256"]),
            "policy": _jloads(row["policy_json"], {}),
            "created_at": str(row["created_at"]),
        }

    def list_policies(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM processing_policies ORDER BY created_at DESC LIMIT ?;", (min(100, max(1, limit)),)
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "policy_key": str(r["policy_key"]),
                "version": int(r["version"]),
                "content_type": str(r["content_type"]),
                "sha256": str(r["sha256"]),
                "policy": _jloads(r["policy_json"], {}),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def find_active_run(self, *, project_id: str | None, media_asset_id: str | None, is_batch: bool) -> dict[str, Any] | None:
        active_vals = [s.value for s in ACTIVE_PIPELINE_STATUSES]
        ph = ",".join("?" for _ in active_vals)
        with self.db.read_connection() as conn:
            if is_batch and project_id:
                row = conn.execute(
                    f"SELECT id FROM pipeline_runs WHERE project_id = ? AND is_batch = 1 AND status IN ({ph}) LIMIT 1;",
                    [project_id, *active_vals],
                ).fetchone()
            elif media_asset_id:
                row = conn.execute(
                    f"SELECT id FROM pipeline_runs WHERE media_asset_id = ? AND COALESCE(project_id, '') = COALESCE(?, '') AND status IN ({ph}) LIMIT 1;",
                    [media_asset_id, project_id, *active_vals],
                ).fetchone()
            else:
                row = None
        return self.get_run(str(row["id"])) if row is not None else None

    def create_run(
        self,
        *,
        project_id: str | None,
        client_id: str | None,
        media_asset_id: str | None,
        media_sha256: str | None,
        pipeline_version: str,
        policy_id: str | None,
        config_fingerprint: str,
        stage_fingerprints: dict[str, str],
        selected_audio_stream_index: int | None = None,
        is_batch: bool = False,
        batch_media_ids: Sequence[str] = (),
    ) -> dict[str, Any]:
        rid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO pipeline_runs (
                    id, project_id, client_id, media_asset_id, media_sha256,
                    pipeline_version, policy_id, config_fingerprint, stage_fingerprints_json,
                    status, current_stage, progress, selected_audio_stream_index,
                    is_batch, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', NULL, 0.0, ?, ?, ?, ?);
                """,
                (
                    rid, project_id, client_id, media_asset_id, media_sha256,
                    pipeline_version, policy_id, config_fingerprint,
                    json.dumps(stage_fingerprints, separators=(",", ":")),
                    selected_audio_stream_index, 1 if is_batch else 0, now, now,
                ),
            )
            for idx, mid in enumerate(batch_media_ids):
                conn.execute(
                    """
                    INSERT INTO pipeline_run_media (id, pipeline_run_id, media_asset_id, position, status, updated_at)
                    VALUES (?, ?, ?, ?, 'queued', ?);
                    """,
                    (str(uuid.uuid4()), rid, mid, idx, now),
                )
        return self.get_run(rid) or {}

    def update_run(self, run_id: str, **fields: Any) -> dict[str, Any]:
        json_cols = {
            "stage_fingerprints": "stage_fingerprints_json",
            "waiting_payload": "waiting_payload_json",
            "candidate_ids": "candidate_ids_json",
            "work_item_ids": "work_item_ids_json",
            "render_revision_ids": "render_revision_ids_json",
            "qa_report_ids": "qa_report_ids_json",
            "recovery_meta": "recovery_meta_json",
        }
        direct = {
            "status", "current_stage", "waiting_reason", "progress",
            "selected_audio_stream_index", "audio_selection_reason",
            "transcription_id", "detection_run_id", "delivery_package_id",
            "error_code", "error_message", "started_at", "completed_at",
            "config_fingerprint", "media_sha256", "policy_id",
        }
        sets = ["updated_at = ?"]
        params: list[Any] = [_utc_now()]
        for k, v in fields.items():
            if k in json_cols:
                sets.append(f"{json_cols[k]} = ?")
                params.append(_jdumps(v))
            elif k in direct:
                sets.append(f"{k} = ?")
                if k == "error_message" and v is not None:
                    params.append(redact_text(str(v)))
                elif k == "progress" and v is not None:
                    params.append(round(max(0.0, min(100.0, float(v))), 2))
                else:
                    params.append(v)
        params.append(run_id)
        with self.db.write_transaction() as conn:
            conn.execute(f"UPDATE pipeline_runs SET {', '.join(sets)} WHERE id = ?;", params)
        return self.get_run(run_id) or {}

    def start_stage(
        self,
        *,
        pipeline_run_id: str,
        media_asset_id: str | None,
        stage_name: str,
        fingerprint: str,
    ) -> str:
        sid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            att = int(
                conn.execute(
                    "SELECT COALESCE(MAX(attempt_number), 0) + 1 FROM pipeline_stage_runs WHERE pipeline_run_id = ? AND COALESCE(media_asset_id, '') = COALESCE(?, '') AND stage_name = ?;",
                    (pipeline_run_id, media_asset_id, stage_name),
                ).fetchone()[0]
            )
            conn.execute(
                """
                INSERT INTO pipeline_stage_runs (
                    id, pipeline_run_id, media_asset_id, stage_name, attempt_number,
                    status, fingerprint, progress, duration_sec, started_at
                ) VALUES (?, ?, ?, ?, ?, 'running', ?, 0.0, 0.0, ?);
                """,
                (sid, pipeline_run_id, media_asset_id, stage_name, att, fingerprint, now),
            )
        return sid

    def finish_stage(
        self,
        *,
        stage_run_id: str,
        status: str,
        duration_sec: float,
        progress: float = 100.0,
        artifact_refs: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE pipeline_stage_runs
                SET status = ?, duration_sec = ?, progress = ?, artifact_refs_json = ?,
                    error_code = ?, error_message = ?, completed_at = ?
                WHERE id = ?;
                """,
                (
                    status,
                    round(max(0.0, float(duration_sec)), 4),
                    round(max(0.0, min(100.0, float(progress))), 2),
                    _jdumps(artifact_refs or {}),
                    error_code,
                    redact_text(error_message) if error_message else None,
                    _utc_now(),
                    stage_run_id,
                ),
            )

    def save_checkpoint(
        self,
        *,
        pipeline_run_id: str,
        media_asset_id: str | None,
        stage_name: str,
        fingerprint: str,
        source_media_sha256: str | None,
        artifact_refs: dict[str, Any],
    ) -> None:
        cid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO pipeline_checkpoints (
                    id, pipeline_run_id, media_asset_id, stage_name, fingerprint,
                    source_media_sha256, artifact_refs_json, verified, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(pipeline_run_id, media_asset_id, stage_name) DO UPDATE SET
                    fingerprint = excluded.fingerprint,
                    source_media_sha256 = excluded.source_media_sha256,
                    artifact_refs_json = excluded.artifact_refs_json,
                    verified = 1,
                    created_at = excluded.created_at;
                """,
                (
                    cid, pipeline_run_id, media_asset_id, stage_name, fingerprint,
                    source_media_sha256, _jdumps(artifact_refs), now,
                ),
            )

    def get_checkpoints(self, pipeline_run_id: str, *, media_asset_id: str | None = None) -> dict[str, dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM pipeline_checkpoints WHERE pipeline_run_id = ? AND COALESCE(media_asset_id, '') = COALESCE(?, '');",
                (pipeline_run_id, media_asset_id),
            ).fetchall()
        return {
            str(r["stage_name"]): {
                "id": str(r["id"]),
                "stage_name": str(r["stage_name"]),
                "fingerprint": str(r["fingerprint"]),
                "source_media_sha256": r["source_media_sha256"],
                "artifact_refs": _jloads(r["artifact_refs_json"], {}),
                "verified": bool(r["verified"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        }

    def invalidate_checkpoints(self, pipeline_run_id: str, stages: Sequence[PipelineStage], *, media_asset_id: str | None = None) -> None:
        if not stages:
            return
        names = [s.value for s in stages]
        ph = ",".join("?" for _ in names)
        with self.db.write_transaction() as conn:
            conn.execute(
                f"DELETE FROM pipeline_checkpoints WHERE pipeline_run_id = ? AND COALESCE(media_asset_id, '') = COALESCE(?, '') AND stage_name IN ({ph});",
                [pipeline_run_id, media_asset_id, *names],
            )
            conn.execute(
                f"UPDATE pipeline_stage_runs SET status = 'invalidated' WHERE pipeline_run_id = ? AND COALESCE(media_asset_id, '') = COALESCE(?, '') AND stage_name IN ({ph}) AND status = 'completed';",
                [pipeline_run_id, media_asset_id, *names],
            )

    def record_error(
        self,
        *,
        pipeline_run_id: str,
        media_asset_id: str | None,
        stage_name: str,
        error_code: str,
        error_message: str,
        recoverable: bool = True,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO pipeline_errors (
                    pipeline_run_id, media_asset_id, stage_name, error_code, error_message, recoverable, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    pipeline_run_id, media_asset_id, stage_name, error_code,
                    redact_text(error_message), 1 if recoverable else 0, _jdumps(details or {}), _utc_now(),
                ),
            )

    def update_batch_item(self, pipeline_run_id: str, media_asset_id: str, **fields: Any) -> None:
        allowed = {
            "status", "current_stage", "selected_audio_stream_index",
            "transcription_id", "detection_run_id", "candidate_count",
            "error_code", "error_message", "started_at", "completed_at",
        }
        sets = ["updated_at = ?"]
        params: list[Any] = [_utc_now()]
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k} = ?")
                params.append(redact_text(str(v)) if (k == "error_message" and v is not None) else v)
        params.extend([pipeline_run_id, media_asset_id])
        with self.db.write_transaction() as conn:
            conn.execute(
                f"UPDATE pipeline_run_media SET {', '.join(sets)} WHERE pipeline_run_id = ? AND media_asset_id = ?;",
                params,
            )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM pipeline_runs WHERE id = ?;", (run_id,)).fetchone()
            if row is None:
                return None
            stages = conn.execute(
                "SELECT * FROM pipeline_stage_runs WHERE pipeline_run_id = ? ORDER BY started_at ASC, rowid ASC;",
                (run_id,),
            ).fetchall()
            errors = conn.execute(
                "SELECT * FROM pipeline_errors WHERE pipeline_run_id = ? ORDER BY id DESC LIMIT 30;",
                (run_id,),
            ).fetchall()
            batch_items = conn.execute(
                "SELECT rm.*, m.original_filename FROM pipeline_run_media rm JOIN media_assets m ON m.id = rm.media_asset_id WHERE rm.pipeline_run_id = ? ORDER BY rm.position ASC;",
                (run_id,),
            ).fetchall()
            checkpoints = conn.execute(
                "SELECT stage_name, media_asset_id, fingerprint, verified, created_at FROM pipeline_checkpoints WHERE pipeline_run_id = ?;",
                (run_id,),
            ).fetchall()
        out = self._run_row(row)
        out["stages"] = [
            {
                "id": str(s["id"]),
                "media_asset_id": s["media_asset_id"],
                "stage_name": str(s["stage_name"]),
                "attempt_number": int(s["attempt_number"]),
                "status": str(s["status"]),
                "fingerprint": str(s["fingerprint"]),
                "artifact_refs": _jloads(s["artifact_refs_json"], {}),
                "progress": float(s["progress"]),
                "duration_sec": float(s["duration_sec"]),
                "error_code": s["error_code"],
                "error_message": s["error_message"],
                "started_at": str(s["started_at"]),
                "completed_at": s["completed_at"],
            }
            for s in stages
        ]
        out["errors"] = [
            {
                "id": int(e["id"]),
                "media_asset_id": e["media_asset_id"],
                "stage_name": str(e["stage_name"]),
                "error_code": str(e["error_code"]),
                "error_message": str(e["error_message"]),
                "recoverable": bool(e["recoverable"]),
                "created_at": str(e["created_at"]),
            }
            for e in errors
        ]
        out["batch_items"] = [dict(b) for b in batch_items]
        out["checkpoints"] = [
            {
                "stage_name": str(c["stage_name"]),
                "media_asset_id": c["media_asset_id"],
                "fingerprint": str(c["fingerprint"]),
                "verified": bool(c["verified"]),
                "created_at": str(c["created_at"]),
            }
            for c in checkpoints
        ]
        return out

    def list_runs(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(min(100, max(1, int(limit))))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM pipeline_runs {where} ORDER BY created_at DESC LIMIT ?;", params
            ).fetchall()
        return [self._run_row(r) for r in rows]

    def refresh_project_summary(self, project_id: str) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            dur = float(
                conn.execute(
                    "SELECT COALESCE(SUM(m.duration_sec), 0.0) FROM project_media pm JOIN media_assets m ON m.id = pm.media_asset_id WHERE pm.project_id = ?;",
                    (project_id,),
                ).fetchone()[0]
            )
            detected = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT cm.id) FROM candidate_moments cm JOIN project_media pm ON pm.media_asset_id = cm.media_asset_id WHERE pm.project_id = ?;",
                    (project_id,),
                ).fetchone()[0]
            )
            shortlisted = int(
                conn.execute(
                    "SELECT COUNT(*) FROM clip_work_items WHERE project_id = ? AND status IN ('shortlisted','editing','rendering','internal_review','revision_requested','approved','delivery_ready','delivered');",
                    (project_id,),
                ).fetchone()[0]
            )
            rendered = int(
                conn.execute(
                    "SELECT COUNT(*) FROM clip_work_items WHERE project_id = ? AND active_revision_id IS NOT NULL;",
                    (project_id,),
                ).fetchone()[0]
            )
            approved = int(
                conn.execute(
                    "SELECT COUNT(*) FROM clip_work_items WHERE project_id = ? AND status IN ('approved','delivery_ready','delivered');",
                    (project_id,),
                ).fetchone()[0]
            )
            rejected = int(
                conn.execute(
                    "SELECT COUNT(*) FROM clip_work_items WHERE project_id = ? AND status = 'rejected';",
                    (project_id,),
                ).fetchone()[0]
            )
            delivered = int(
                conn.execute(
                    "SELECT COUNT(*) FROM clip_work_items WHERE project_id = ? AND status = 'delivered';",
                    (project_id,),
                ).fetchone()[0]
            )
            qa_warn = int(
                conn.execute(
                    "SELECT COUNT(*) FROM render_qa_reports q JOIN render_revisions r ON r.id = q.render_revision_id JOIN clip_work_items w ON w.active_render_spec_id = r.render_spec_id WHERE w.project_id = ? AND q.overall_status IN ('WARNING','REVIEW_REQUIRED','FAILED');",
                    (project_id,),
                ).fetchone()[0]
            )
            proc_sec = float(
                conn.execute(
                    "SELECT COALESCE(SUM(s.duration_sec), 0.0) FROM pipeline_stage_runs s JOIN pipeline_runs pr ON pr.id = s.pipeline_run_id WHERE pr.project_id = ?;",
                    (project_id,),
                ).fetchone()[0]
            )
            ren_sec = float(
                conn.execute(
                    "SELECT COALESCE(SUM(r.processing_duration_sec), 0.0) FROM render_revisions r JOIN clip_work_items w ON w.active_render_spec_id = r.render_spec_id WHERE w.project_id = ?;",
                    (project_id,),
                ).fetchone()[0]
            )
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO project_processing_summaries (
                    project_id, source_duration_sec, candidates_detected, candidates_shortlisted,
                    candidates_rendered, candidates_approved, candidates_rejected, qa_warnings,
                    total_processing_sec, total_render_sec, delivered_clip_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    source_duration_sec = excluded.source_duration_sec,
                    candidates_detected = excluded.candidates_detected,
                    candidates_shortlisted = excluded.candidates_shortlisted,
                    candidates_rendered = excluded.candidates_rendered,
                    candidates_approved = excluded.candidates_approved,
                    candidates_rejected = excluded.candidates_rejected,
                    qa_warnings = excluded.qa_warnings,
                    total_processing_sec = excluded.total_processing_sec,
                    total_render_sec = excluded.total_render_sec,
                    delivered_clip_count = excluded.delivered_clip_count,
                    updated_at = excluded.updated_at;
                """,
                (
                    project_id, round(dur, 3), detected, shortlisted, rendered,
                    approved, rejected, qa_warn, round(proc_sec, 3), round(ren_sec, 3),
                    delivered, now,
                ),
            )
        return {
            "project_id": project_id,
            "source_duration_sec": round(dur, 3),
            "candidates_detected": detected,
            "candidates_shortlisted": shortlisted,
            "candidates_rendered": rendered,
            "candidates_approved": approved,
            "candidates_rejected": rejected,
            "qa_warnings": qa_warn,
            "total_processing_sec": round(proc_sec, 3),
            "total_render_sec": round(ren_sec, 3),
            "delivered_clip_count": delivered,
            "updated_at": now,
        }

    @staticmethod
    def _run_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "project_id": r["project_id"],
            "client_id": r["client_id"],
            "media_asset_id": r["media_asset_id"],
            "media_sha256": r["media_sha256"],
            "pipeline_version": str(r["pipeline_version"]),
            "policy_id": r["policy_id"],
            "config_fingerprint": str(r["config_fingerprint"]),
            "stage_fingerprints": _jloads(r["stage_fingerprints_json"], {}),
            "status": str(r["status"]),
            "current_stage": r["current_stage"],
            "waiting_reason": r["waiting_reason"],
            "waiting_payload": _jloads(r["waiting_payload_json"], {}),
            "progress": float(r["progress"]),
            "selected_audio_stream_index": r["selected_audio_stream_index"],
            "audio_selection_reason": r["audio_selection_reason"],
            "transcription_id": r["transcription_id"],
            "detection_run_id": r["detection_run_id"],
            "candidate_ids": _jloads(r["candidate_ids_json"], []),
            "work_item_ids": _jloads(r["work_item_ids_json"], []),
            "render_revision_ids": _jloads(r["render_revision_ids_json"], []),
            "qa_report_ids": _jloads(r["qa_report_ids_json"], []),
            "delivery_package_id": r["delivery_package_id"],
            "error_code": r["error_code"],
            "error_message": r["error_message"],
            "recovery_meta": _jloads(r["recovery_meta_json"], {}),
            "is_batch": bool(r["is_batch"]),
            "started_at": r["started_at"],
            "completed_at": r["completed_at"],
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }
