"""SQLite WAL v9 repository for visual analysis runs, frames, epistemic claims, comparisons & embeddings."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Sequence

from app.logging_setup import redact_text
from app.storage.database import Database
from app.vision.schemas import SampledFrame


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _loads(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(str(raw))
    except Exception:
        return default


class VisualEvidenceRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def has_active_capture_session(self) -> bool:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM acquisition_sessions WHERE status IN ('CAPTURING', 'RECONNECTING', 'FINALIZING');"
            ).fetchone()
        return int(row[0]) > 0 if row else False

    def create_visual_run(self, payload: dict[str, Any]) -> str:
        run_id = str(payload.get("id") or uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO visual_analysis_runs (
                    id, candidate_id, media_asset_id, dataset_id, content_type,
                    prompt_version, sampling_config_json, model_name, model_digest,
                    model_tag, quantization, ollama_version, generation_config_json,
                    input_transcript_hash, input_frame_hashes_json, status,
                    verification_status, recommendation, visual_confidence,
                    recommendation_reason, scene_type, is_synthetic, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    run_id,
                    payload["candidate_id"],
                    payload["media_asset_id"],
                    payload.get("dataset_id"),
                    payload.get("content_type", "general"),
                    payload.get("prompt_version", "vision_prompt_v1.0"),
                    json.dumps(payload.get("sampling_config", {}), ensure_ascii=True),
                    payload["model_name"],
                    payload.get("model_digest", ""),
                    payload.get("model_tag", payload["model_name"]),
                    payload.get("quantization", ""),
                    payload.get("ollama_version", ""),
                    json.dumps(payload.get("generation_config", {}), ensure_ascii=True),
                    payload.get("input_transcript_hash", ""),
                    json.dumps(payload.get("input_frame_hashes", []), ensure_ascii=True),
                    payload.get("status", "running"),
                    payload.get("verification_status", "INSUFFICIENT_VISUAL_EVIDENCE"),
                    payload.get("recommendation", "INSUFFICIENT_FRAMES"),
                    payload.get("visual_confidence", "insufficient"),
                    payload.get("recommendation_reason", ""),
                    payload.get("scene_type", "unknown"),
                    1 if payload.get("is_synthetic") else 0,
                    now,
                ),
            )
        return run_id

    def save_sampled_frames(self, run_id: str, frames: Sequence[SampledFrame]) -> None:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            for f in frames:
                conn.execute(
                    """
                    INSERT INTO visual_sampled_frames (
                        id, run_id, frame_index, timestamp_sec, sampling_reason,
                        rel_path, width, height, size_bytes, sha256, scene_delta,
                        cleaned_up, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        f.id, run_id, f.frame_index, f.timestamp_sec, f.sampling_reason,
                        f.rel_path, f.width, f.height, f.size_bytes, f.sha256, f.scene_delta,
                        1 if f.cleaned_up else 0, now,
                    ),
                )

    def mark_frames_cleaned(self, run_id: str) -> None:
        with self.db.write_transaction() as conn:
            conn.execute("UPDATE visual_sampled_frames SET cleaned_up = 1 WHERE run_id = ?;", (run_id,))

    def finalize_visual_run(
        self,
        run_id: str,
        *,
        status: str,
        verification_status: str,
        recommendation: str,
        visual_confidence: str,
        recommendation_reason: str,
        scene_type: str = "unknown",
        reaction_visible: bool | None = None,
        context_needed: str = "unknown",
        structured_output: dict[str, Any] | None = None,
        raw_response_redacted: str = "",
        parse_valid: bool = False,
        schema_valid: bool = False,
        error_code: str | None = None,
        error_message: str | None = None,
        inference_duration_sec: float = 0.0,
        load_duration_sec: float = 0.0,
        prompt_eval_count: int | None = None,
        eval_count: int | None = None,
        peak_vram_mb: float | None = None,
        peak_ram_used_mb: float | None = None,
        model_digest: str | None = None,
        ollama_version: str | None = None,
        quantization: str | None = None,
        claims: Sequence[dict[str, Any]] = (),
    ) -> dict[str, Any]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE visual_analysis_runs SET
                    status = ?, verification_status = ?, recommendation = ?,
                    visual_confidence = ?, recommendation_reason = ?, scene_type = ?,
                    reaction_visible = ?, context_needed = ?, structured_output_json = ?,
                    raw_response_redacted = ?, parse_valid = ?, schema_valid = ?,
                    error_code = ?, error_message = ?, inference_duration_sec = ?,
                    load_duration_sec = ?, prompt_eval_count = ?, eval_count = ?,
                    peak_vram_mb = ?, peak_ram_used_mb = ?,
                    model_digest = COALESCE(?, model_digest),
                    ollama_version = COALESCE(?, ollama_version),
                    quantization = COALESCE(?, quantization),
                    completed_at = ?
                WHERE id = ?;
                """,
                (
                    status,
                    verification_status,
                    recommendation,
                    visual_confidence,
                    redact_text(recommendation_reason)[:600],
                    scene_type,
                    None if reaction_visible is None else (1 if reaction_visible else 0),
                    context_needed,
                    json.dumps(structured_output or {}, ensure_ascii=True),
                    redact_text(raw_response_redacted)[:8000],
                    1 if parse_valid else 0,
                    1 if schema_valid else 0,
                    error_code,
                    redact_text(error_message or "")[:400] if error_message else None,
                    round(float(inference_duration_sec), 3),
                    round(float(load_duration_sec), 3),
                    prompt_eval_count,
                    eval_count,
                    peak_vram_mb,
                    peak_ram_used_mb,
                    model_digest,
                    ollama_version,
                    quantization,
                    now,
                    run_id,
                ),
            )
            for cl in claims:
                conn.execute(
                    """
                    INSERT INTO visual_evidence_claims (
                        id, run_id, task_type, epistemic_layer, claim_text,
                        supporting_frame_ids_json, timestamps_json, confidence_category,
                        explanation, limitations, verified_refs, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        str(uuid.uuid4()),
                        run_id,
                        cl["task_type"],
                        cl["epistemic_layer"],
                        cl["claim_text"],
                        json.dumps(cl.get("supporting_frame_ids", []), ensure_ascii=True),
                        json.dumps(cl.get("timestamps_sec", []), ensure_ascii=True),
                        cl["confidence_category"],
                        cl.get("explanation", ""),
                        cl.get("limitations", ""),
                        1 if cl.get("verified_refs") else 0,
                        now,
                    ),
                )
        res = self.get_visual_run(run_id)
        assert res is not None
        return res

    def _hydrate_run(self, conn, row) -> dict[str, Any]:
        d = dict(row)
        d["sampling_config"] = _loads(d.pop("sampling_config_json", "{}"), {})
        d["generation_config"] = _loads(d.pop("generation_config_json", "{}"), {})
        d["input_frame_hashes"] = _loads(d.pop("input_frame_hashes_json", "[]"), [])
        d["structured_output"] = _loads(d.pop("structured_output_json", "{}"), {})
        d["parse_valid"] = bool(d["parse_valid"])
        d["schema_valid"] = bool(d["schema_valid"])
        d["is_synthetic"] = bool(d["is_synthetic"])
        d["reaction_visible"] = None if d["reaction_visible"] is None else bool(d["reaction_visible"])
        f_rows = conn.execute(
            "SELECT * FROM visual_sampled_frames WHERE run_id = ? ORDER BY frame_index ASC;",
            (d["id"],),
        ).fetchall()
        d["frames"] = [
            {**dict(f), "cleaned_up": bool(f["cleaned_up"])}
            for f in f_rows
        ]
        c_rows = conn.execute(
            "SELECT * FROM visual_evidence_claims WHERE run_id = ? ORDER BY rowid ASC;",
            (d["id"],),
        ).fetchall()
        d["claims"] = [
            {
                **dict(c),
                "supporting_frame_ids": _loads(c["supporting_frame_ids_json"], []),
                "timestamps_sec": _loads(c["timestamps_json"], []),
                "verified_refs": bool(c["verified_refs"]),
            }
            for c in c_rows
        ]
        for c in d["claims"]:
            c.pop("supporting_frame_ids_json", None)
            c.pop("timestamps_json", None)
        return d

    def get_visual_run(self, run_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM visual_analysis_runs WHERE id = ?;", (run_id,)).fetchone()
            return self._hydrate_run(conn, row) if row is not None else None

    def get_frame_record(self, run_id: str, frame_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM visual_sampled_frames WHERE run_id = ? AND id = ?;",
                (run_id, frame_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_runs_for_candidate(self, candidate_id: str, *, limit: int = 30) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM visual_analysis_runs WHERE candidate_id = ? ORDER BY created_at DESC LIMIT ?;",
                (candidate_id, min(100, max(1, int(limit)))),
            ).fetchall()
            return [self._hydrate_run(conn, r) for r in rows]

    def save_comparison(self, payload: dict[str, Any]) -> dict[str, Any]:
        cid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO model_comparison_runs (
                    id, comparison_kind, candidate_id, dataset_id, content_type,
                    prompt_version, input_fingerprint, model_a_name, model_a_run_id,
                    model_b_name, model_b_run_id, status, is_synthetic,
                    identical_inputs_verified, metrics_json, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    cid,
                    payload["comparison_kind"],
                    payload["candidate_id"],
                    payload.get("dataset_id"),
                    payload.get("content_type", "general"),
                    payload.get("prompt_version", "vision_prompt_v1.0"),
                    payload["input_fingerprint"],
                    payload["model_a_name"],
                    payload.get("model_a_run_id"),
                    payload["model_b_name"],
                    payload.get("model_b_run_id"),
                    payload["status"],
                    1 if payload.get("is_synthetic") else 0,
                    1 if payload.get("identical_inputs_verified") else 0,
                    json.dumps(payload.get("metrics", {}), ensure_ascii=True),
                    payload.get("notes", ""),
                    now,
                ),
            )
        res = self.get_comparison(cid)
        assert res is not None
        return res

    def get_comparison(self, comparison_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM model_comparison_runs WHERE id = ?;", (comparison_id,)).fetchone()
            if row is None:
                return None
            d = dict(row)
            d["metrics"] = _loads(d.pop("metrics_json", "{}"), {})
            d["is_synthetic"] = bool(d["is_synthetic"])
            d["identical_inputs_verified"] = bool(d["identical_inputs_verified"])
            if d["comparison_kind"] == "vision":
                d["model_a_run"] = None
                d["model_b_run"] = None
                if d.get("model_a_run_id"):
                    ra = conn.execute("SELECT * FROM visual_analysis_runs WHERE id = ?;", (d["model_a_run_id"],)).fetchone()
                    if ra is not None:
                        d["model_a_run"] = self._hydrate_run(conn, ra)
                if d.get("model_b_run_id"):
                    rb = conn.execute("SELECT * FROM visual_analysis_runs WHERE id = ?;", (d["model_b_run_id"],)).fetchone()
                    if rb is not None:
                        d["model_b_run"] = self._hydrate_run(conn, rb)
            return d

    def list_comparisons(
        self,
        *,
        candidate_id: str | None = None,
        dataset_id: str | None = None,
        comparison_kind: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if candidate_id:
            clauses.append("candidate_id = ?")
            params.append(candidate_id)
        if dataset_id:
            clauses.append("dataset_id = ?")
            params.append(dataset_id)
        if comparison_kind:
            clauses.append("comparison_kind = ?")
            params.append(comparison_kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(min(100, max(1, int(limit))))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM model_comparison_runs {where} ORDER BY created_at DESC LIMIT ?;",
                params,
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["metrics"] = _loads(d.pop("metrics_json", "{}"), {})
                d["is_synthetic"] = bool(d["is_synthetic"])
                d["identical_inputs_verified"] = bool(d["identical_inputs_verified"])
                out.append(d)
            return out

    def upsert_embedding(
        self,
        *,
        source_kind: str,
        source_id: str,
        model_name: str,
        model_digest: str,
        vector: list[float],
        text_sha256: str,
    ) -> dict[str, Any]:
        eid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO transcript_embeddings (
                    id, source_kind, source_id, model_name, model_digest,
                    dimensions, vector_json, text_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_kind, source_id, model_name) DO UPDATE SET
                    model_digest = excluded.model_digest,
                    dimensions = excluded.dimensions,
                    vector_json = excluded.vector_json,
                    text_sha256 = excluded.text_sha256,
                    created_at = excluded.created_at;
                """,
                (
                    eid, source_kind, source_id, model_name, model_digest,
                    len(vector), json.dumps([round(x, 6) for x in vector]), text_sha256, now,
                ),
            )
        return {"source_kind": source_kind, "source_id": source_id, "model_name": model_name, "dimensions": len(vector)}

    def list_embeddings(self, source_kind: str, model_name: str) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM transcript_embeddings WHERE source_kind = ? AND model_name = ?;",
                (source_kind, model_name),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["vector"] = _loads(d.pop("vector_json", "[]"), [])
                out.append(d)
            return out
