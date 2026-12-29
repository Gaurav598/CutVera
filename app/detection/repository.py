"""Transactional SQLite repository for Phase 4 detection runs, evidence, candidates & evaluations."""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence

from app.detection.candidates import CandidateMoment
from app.detection.evidence import EVIDENCE_SCHEMA_VERSION, EvidenceRecord
from app.detection.rules import LoadedRulePack
from app.storage.database import Database


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class DetectionRunRecord:
    id: str
    media_asset_id: str
    transcript_id: str
    job_id: str | None
    audio_stream_index: int
    rule_pack_id: str
    rule_pack_version: str
    scoring_version: str
    evidence_schema_version: int
    config_fingerprint: str
    transcript_fingerprint: str
    media_sha256: str
    audio_track_kind: str
    ai_provider: str
    ai_model: str | None
    ai_enabled: bool
    status: str
    candidate_count: int
    evidence_count: int
    merged_count: int
    duration_sec: float
    processing_duration_sec: float
    summary: dict[str, Any]
    created_at: str
    completed_at: str | None


def _row_to_run(row: sqlite3.Row) -> DetectionRunRecord:
    return DetectionRunRecord(
        id=str(row["id"]),
        media_asset_id=str(row["media_asset_id"]),
        transcript_id=str(row["transcript_id"]),
        job_id=str(row["job_id"]) if row["job_id"] is not None else None,
        audio_stream_index=int(row["audio_stream_index"]),
        rule_pack_id=str(row["rule_pack_id"]),
        rule_pack_version=str(row["rule_pack_version"]),
        scoring_version=str(row["scoring_version"]),
        evidence_schema_version=int(row["evidence_schema_version"]),
        config_fingerprint=str(row["config_fingerprint"]),
        transcript_fingerprint=str(row["transcript_fingerprint"]),
        media_sha256=str(row["media_sha256"]),
        audio_track_kind=str(row["audio_track_kind"]),
        ai_provider=str(row["ai_provider"]),
        ai_model=str(row["ai_model"]) if row["ai_model"] is not None else None,
        ai_enabled=bool(row["ai_enabled"]),
        status=str(row["status"]),
        candidate_count=int(row["candidate_count"]),
        evidence_count=int(row["evidence_count"]),
        merged_count=int(row["merged_count"]),
        duration_sec=float(row["duration_sec"]),
        processing_duration_sec=float(row["processing_duration_sec"]),
        summary=json.loads(row["summary_json"] or "{}"),
        created_at=str(row["created_at"]),
        completed_at=str(row["completed_at"]) if row["completed_at"] is not None else None,
    )


class DetectionRepository:
    """Append-only detection run store (never overwrites historical runs)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def upsert_rule_pack(self, loaded: LoadedRulePack) -> None:
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO event_rule_packs (
                    id, pack_id, version, content_type, description, sha256, definition_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pack_id, version) DO UPDATE SET
                    sha256 = excluded.sha256,
                    definition_json = excluded.definition_json;
                """,
                (
                    f"{loaded.pack.pack_id}@{loaded.pack.version}",
                    loaded.pack.pack_id,
                    loaded.pack.version,
                    loaded.pack.content_type,
                    loaded.pack.description,
                    loaded.sha256,
                    loaded.raw_json,
                    _utc_now(),
                ),
            )

    def create_run(
        self,
        *,
        run_id: str | None = None,
        media_asset_id: str,
        transcript_id: str,
        job_id: str | None,
        audio_stream_index: int,
        rule_pack_id: str,
        rule_pack_version: str,
        scoring_version: str,
        config_fingerprint: str,
        transcript_fingerprint: str,
        media_sha256: str,
        audio_track_kind: str,
        ai_provider: str,
        ai_model: str | None,
        ai_enabled: bool,
        duration_sec: float,
    ) -> DetectionRunRecord:
        rid = run_id or str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO detection_runs (
                    id, media_asset_id, transcript_id, job_id, audio_stream_index,
                    rule_pack_id, rule_pack_version, scoring_version, evidence_schema_version,
                    config_fingerprint, transcript_fingerprint, media_sha256, audio_track_kind,
                    ai_provider, ai_model, ai_enabled, status,
                    candidate_count, evidence_count, merged_count,
                    duration_sec, processing_duration_sec, summary_json, created_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', 0, 0, 0, ?, 0.0, '{}', ?, NULL);
                """,
                (
                    rid,
                    media_asset_id,
                    transcript_id,
                    job_id,
                    int(audio_stream_index),
                    rule_pack_id,
                    rule_pack_version,
                    scoring_version,
                    EVIDENCE_SCHEMA_VERSION,
                    config_fingerprint,
                    transcript_fingerprint,
                    media_sha256,
                    audio_track_kind,
                    ai_provider,
                    ai_model,
                    1 if ai_enabled else 0,
                    max(0.0, float(duration_sec)),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM detection_runs WHERE id = ?;", (rid,)).fetchone()
        return _row_to_run(row)

    def persist_results(
        self,
        *,
        run_id: str,
        evidence: Sequence[EvidenceRecord],
        candidates: Sequence[CandidateMoment],
        merged_count: int,
        processing_duration_sec: float,
        summary: dict[str, Any],
    ) -> DetectionRunRecord:
        """Persist evidence, candidates, score breakdowns & initial review events atomically."""
        now = _utc_now()
        with self.db.write_transaction() as conn:
            for ev in evidence:
                if ev.layer.value == "editorial_recommendation":
                    raise ValueError("Editorial recommendation cannot be stored as evidence.")
                conn.execute(
                    """
                    INSERT INTO candidate_evidence (
                        id, media_asset_id, detection_run_id, evidence_type, source_modality, layer,
                        source_record_ids_json, start_sec, end_sec, raw_measurement_json,
                        normalized_value, detection_method, rule_id, quality_state,
                        score_contribution, metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        ev.id,
                        ev.media_asset_id,
                        run_id,
                        ev.evidence_type.value,
                        ev.source_modality.value,
                        ev.layer.value,
                        json.dumps(list(ev.source_record_ids), ensure_ascii=True, separators=(",", ":")),
                        ev.start_sec,
                        ev.end_sec,
                        json.dumps(ev.raw_measurement, ensure_ascii=True, separators=(",", ":")),
                        ev.normalized_value,
                        ev.detection_method,
                        ev.rule_id,
                        ev.quality_state.value,
                        ev.score_contribution,
                        json.dumps(ev.metadata, ensure_ascii=True, separators=(",", ":")),
                        ev.created_at,
                    ),
                )

            for cand in candidates:
                conn.execute(
                    """
                    INSERT INTO candidate_moments (
                        id, media_asset_id, detection_run_id, anchor_sec,
                        requested_start_sec, requested_end_sec, start_sec, end_sec,
                        snap_start_review_required, snap_end_review_required,
                        category, title, description,
                        editorial_score, score_tier, evidence_confidence, evidence_coverage,
                        status, review_required, merge_info_json, supporting_evidence_ids_json,
                        ai_advisory_json, rule_pack_version, pipeline_version, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        cand.id,
                        cand.media_asset_id,
                        run_id,
                        cand.anchor_sec,
                        cand.requested_start_sec,
                        cand.requested_end_sec,
                        cand.start_sec,
                        cand.end_sec,
                        1 if cand.snap_start_review_required else 0,
                        1 if cand.snap_end_review_required else 0,
                        cand.category,
                        cand.title,
                        cand.description,
                        cand.editorial_score,
                        cand.score_tier,
                        cand.evidence_confidence,
                        cand.evidence_coverage,
                        cand.status,
                        1 if cand.review_required else 0,
                        json.dumps(cand.merge_info, ensure_ascii=True, separators=(",", ":")),
                        json.dumps(list(cand.supporting_evidence_ids), ensure_ascii=True, separators=(",", ":")),
                        json.dumps(cand.ai_advisory, ensure_ascii=True, separators=(",", ":")),
                        cand.rule_pack_version,
                        cand.pipeline_version,
                        cand.created_at,
                    ),
                )
                bd = cand.breakdown
                conn.execute(
                    """
                    INSERT INTO candidate_score_breakdowns (
                        candidate_id, scoring_version, total_score, tier, confidence, coverage,
                        dimensions_json, penalties_json, corroboration_groups_json,
                        explanation, disclaimer, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        cand.id,
                        bd.scoring_version,
                        bd.total_score,
                        bd.tier,
                        bd.confidence,
                        bd.coverage,
                        json.dumps(bd.to_dict()["dimensions"], ensure_ascii=True, separators=(",", ":")),
                        json.dumps(list(bd.penalties), ensure_ascii=True, separators=(",", ":")),
                        json.dumps(list(bd.corroboration_families), ensure_ascii=True, separators=(",", ":")),
                        bd.explanation,
                        bd.disclaimer,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO candidate_review_events (
                        candidate_id, timestamp, event_type, previous_status, next_status, actor, notes, metadata_json
                    ) VALUES (?, ?, 'candidate_created', NULL, ?, 'system', ?, '{}');
                    """,
                    (
                        cand.id,
                        now,
                        cand.status,
                        "Auto-proposed by deterministic L1 engine; human approval required before export/publish.",
                    ),
                )

            conn.execute(
                """
                UPDATE detection_runs
                SET status = 'completed',
                    candidate_count = ?,
                    evidence_count = ?,
                    merged_count = ?,
                    processing_duration_sec = ?,
                    summary_json = ?,
                    completed_at = ?
                WHERE id = ?;
                """,
                (
                    len(candidates),
                    len(evidence),
                    int(merged_count),
                    max(0.0, float(processing_duration_sec)),
                    json.dumps(summary, ensure_ascii=True, separators=(",", ":")),
                    now,
                    run_id,
                ),
            )
            row = conn.execute("SELECT * FROM detection_runs WHERE id = ?;", (run_id,)).fetchone()
        return _row_to_run(row)

    def mark_run_status(self, run_id: str, status: str) -> None:
        with self.db.write_transaction() as conn:
            conn.execute("UPDATE detection_runs SET status = ? WHERE id = ?;", (status, run_id))

    def get_run(self, run_id: str) -> DetectionRunRecord | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM detection_runs WHERE id = ?;", (run_id,)).fetchone()
        return _row_to_run(row) if row is not None else None

    def list_runs(
        self,
        *,
        media_asset_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[DetectionRunRecord]:
        lim = min(100, max(1, int(limit)))
        off = max(0, int(offset))
        with self.db.read_connection() as conn:
            if media_asset_id:
                rows = conn.execute(
                    "SELECT * FROM detection_runs WHERE media_asset_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?;",
                    (media_asset_id, lim, off),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM detection_runs ORDER BY created_at DESC LIMIT ? OFFSET ?;",
                    (lim, off),
                ).fetchall()
        return [_row_to_run(r) for r in rows]

    def list_candidates(
        self,
        run_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        lim = min(200, max(1, int(limit)))
        off = max(0, int(offset))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM candidate_moments
                WHERE detection_run_id = ?
                ORDER BY editorial_score DESC, start_sec ASC
                LIMIT ? OFFSET ?;
                """,
                (run_id, lim, off),
            ).fetchall()
        return [self._cand_row_to_dict(r) for r in rows]

    def get_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM candidate_moments WHERE id = ?;", (candidate_id,)).fetchone()
            if row is None:
                return None
            bd = conn.execute(
                "SELECT * FROM candidate_score_breakdowns WHERE candidate_id = ?;", (candidate_id,)
            ).fetchone()
            events = conn.execute(
                "SELECT * FROM candidate_review_events WHERE candidate_id = ? ORDER BY id ASC;",
                (candidate_id,),
            ).fetchall()
        out = self._cand_row_to_dict(row)
        out["score_breakdown"] = (
            {
                "scoring_version": str(bd["scoring_version"]),
                "total_score": float(bd["total_score"]),
                "tier": str(bd["tier"]),
                "confidence": float(bd["confidence"]),
                "coverage": float(bd["coverage"]),
                "dimensions": json.loads(bd["dimensions_json"] or "[]"),
                "penalties": json.loads(bd["penalties_json"] or "[]"),
                "corroboration_families": json.loads(bd["corroboration_groups_json"] or "[]"),
                "explanation": str(bd["explanation"]),
                "disclaimer": str(bd["disclaimer"]),
            }
            if bd is not None
            else None
        )
        out["review_events"] = [
            {
                "id": int(e["id"]),
                "timestamp": str(e["timestamp"]),
                "event_type": str(e["event_type"]),
                "previous_status": e["previous_status"],
                "next_status": str(e["next_status"]),
                "actor": str(e["actor"]),
                "notes": str(e["notes"]),
            }
            for e in events
        ]
        return out

    def get_candidate_evidence(self, candidate_id: str) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT supporting_evidence_ids_json FROM candidate_moments WHERE id = ?;",
                (candidate_id,),
            ).fetchone()
            if row is None:
                return []
            ids = json.loads(row["supporting_evidence_ids_json"] or "[]")
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            ev_rows = conn.execute(
                f"SELECT * FROM candidate_evidence WHERE id IN ({placeholders}) ORDER BY start_sec ASC;",
                ids,
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "media_asset_id": str(r["media_asset_id"]),
                "detection_run_id": str(r["detection_run_id"]),
                "evidence_type": str(r["evidence_type"]),
                "source_modality": str(r["source_modality"]),
                "layer": str(r["layer"]),
                "source_record_ids": json.loads(r["source_record_ids_json"] or "[]"),
                "start_sec": float(r["start_sec"]),
                "end_sec": float(r["end_sec"]),
                "raw_measurement": json.loads(r["raw_measurement_json"] or "{}"),
                "normalized_value": r["normalized_value"],
                "detection_method": str(r["detection_method"]),
                "rule_id": str(r["rule_id"]),
                "quality_state": str(r["quality_state"]),
                "score_contribution": r["score_contribution"],
                "metadata": json.loads(r["metadata_json"] or "{}"),
                "created_at": str(r["created_at"]),
            }
            for r in ev_rows
        ]

    def save_evaluation(
        self,
        *,
        dataset_id: str,
        dataset_version: int,
        fixture_provenance: str,
        is_synthetic: bool,
        metrics: dict[str, Any],
        details: dict[str, Any],
        detection_run_id: str | None = None,
    ) -> dict[str, Any]:
        eval_id = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO detection_evaluations (
                    id, dataset_id, dataset_version, detection_run_id,
                    fixture_provenance, is_synthetic, metrics_json, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    eval_id,
                    dataset_id,
                    int(dataset_version),
                    detection_run_id,
                    fixture_provenance,
                    1 if is_synthetic else 0,
                    json.dumps(metrics, ensure_ascii=True, separators=(",", ":")),
                    json.dumps(details, ensure_ascii=True, separators=(",", ":")),
                    now,
                ),
            )
        return self.get_evaluation(eval_id) or {}

    def get_evaluation(self, evaluation_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM detection_evaluations WHERE id = ?;", (evaluation_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "id": str(row["id"]),
            "dataset_id": str(row["dataset_id"]),
            "dataset_version": int(row["dataset_version"]),
            "detection_run_id": row["detection_run_id"],
            "fixture_provenance": str(row["fixture_provenance"]),
            "is_synthetic": bool(row["is_synthetic"]),
            "metrics": json.loads(row["metrics_json"] or "{}"),
            "details": json.loads(row["details_json"] or "{}"),
            "created_at": str(row["created_at"]),
        }

    def export_run(self, run_id: str) -> dict[str, Any]:
        from dataclasses import asdict

        run = self.get_run(run_id)
        if run is None:
            raise KeyError(f"Detection run not found: {run_id}")
        cands = self.list_candidates(run_id, limit=200)
        enriched = []
        for c in cands:
            detail = self.get_candidate(c["id"]) or c
            detail["evidence"] = self.get_candidate_evidence(c["id"])
            enriched.append(detail)
        return {"run": asdict(run), "candidates": enriched}

    @staticmethod
    def _cand_row_to_dict(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "media_asset_id": str(r["media_asset_id"]),
            "detection_run_id": str(r["detection_run_id"]),
            "anchor_sec": float(r["anchor_sec"]),
            "requested_start_sec": float(r["requested_start_sec"]),
            "requested_end_sec": float(r["requested_end_sec"]),
            "start_sec": float(r["start_sec"]),
            "end_sec": float(r["end_sec"]),
            "snap_start_review_required": bool(r["snap_start_review_required"]),
            "snap_end_review_required": bool(r["snap_end_review_required"]),
            "category": str(r["category"]),
            "title": str(r["title"]),
            "description": str(r["description"]),
            "editorial_score": float(r["editorial_score"]),
            "score_tier": str(r["score_tier"]),
            "evidence_confidence": float(r["evidence_confidence"]),
            "evidence_coverage": float(r["evidence_coverage"]),
            "status": str(r["status"]),
            "review_required": bool(r["review_required"]),
            "merge_info": json.loads(r["merge_info_json"] or "{}"),
            "supporting_evidence_ids": json.loads(r["supporting_evidence_ids_json"] or "[]"),
            "ai_advisory": json.loads(r["ai_advisory_json"] or "{}"),
            "rule_pack_version": str(r["rule_pack_version"]),
            "pipeline_version": str(r["pipeline_version"]),
            "created_at": str(r["created_at"]),
        }
