"""Transactional SQLite repository for Phase 10 evaluation datasets, annotations, reviews & immutable benchmarks."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Sequence

from app.evaluation.schemas import (
    DEFAULT_EVAL_PROFILES,
    FROZEN_DATASET_STATUSES,
    RUBRIC_DIMENSIONS,
    DatasetStatus,
)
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
    return json.dumps(val, ensure_ascii=True, separators=(",", ":"))


class DatasetFrozenError(ValueError):
    """Raised when attempting to mutate an EVALUATED or ARCHIVED dataset."""


class EvaluationNotFoundError(KeyError):
    """Raised when a dataset, annotation, or review ID does not exist."""


class EvaluationRepository:
    """Authoritative SQLite store for Phase 10 quality datasets, human labels & reproducible benchmarks."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def seed_profiles(self) -> None:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            for p in DEFAULT_EVAL_PROFILES:
                conn.execute(
                    """
                    INSERT INTO eval_profiles (id, content_type, display_name, criteria_json, notes, version, updated_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(content_type) DO NOTHING;
                    """,
                    (p["id"], p["content_type"], p["display_name"], _jdumps(p["criteria"]), p["notes"], now),
                )

    def list_profiles(self) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute("SELECT * FROM eval_profiles ORDER BY content_type ASC;").fetchall()
        return [
            {
                "id": str(r["id"]),
                "content_type": str(r["content_type"]),
                "display_name": str(r["display_name"]),
                "criteria": _jloads(r["criteria_json"], []),
                "notes": str(r["notes"]),
                "version": int(r["version"]),
                "updated_at": str(r["updated_at"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Versioned Evaluation Datasets
    # ------------------------------------------------------------------
    def _ensure_mutable(self, dataset_id: str, conn: sqlite3.Connection) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM eval_datasets WHERE id = ?;", (dataset_id,)).fetchone()
        if row is None:
            raise EvaluationNotFoundError(f"Evaluation dataset not found: {dataset_id}")
        if str(row["status"]) in FROZEN_DATASET_STATUSES:
            raise DatasetFrozenError(
                f"Dataset '{row['dataset_key']}@v{row['version']}' is {row['status']} (frozen). Create a new version to modify."
            )
        return row

    def create_dataset(self, data: dict[str, Any]) -> dict[str, Any]:
        did = str(uuid.uuid4())
        now = _utc_now()
        key = str(data["dataset_key"]).strip()
        with self.db.write_transaction() as conn:
            ver = int(
                conn.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 FROM eval_datasets WHERE dataset_key = ?;",
                    (key,),
                ).fetchone()[0]
            )
            conn.execute(
                """
                INSERT INTO eval_datasets (
                    id, dataset_key, version, name, description, content_type, niche,
                    primary_language, script_profile, client_id, project_id, status,
                    is_synthetic, reviewer_name, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'DRAFT', ?, ?, ?, ?);
                """,
                (
                    did, key, ver, str(data["name"]).strip(), str(data.get("description") or "").strip(),
                    str(data.get("content_type") or "general").strip().lower(),
                    str(data.get("niche") or "").strip(),
                    str(data.get("primary_language") or "en").strip().lower(),
                    str(data.get("script_profile") or "latin"),
                    data.get("client_id") or None,
                    data.get("project_id") or None,
                    1 if data.get("is_synthetic") else 0,
                    str(data.get("reviewer_name") or "local_operator").strip(),
                    now, now,
                ),
            )
        return self.get_dataset(did) or {}

    def clone_new_version(self, dataset_id: str) -> dict[str, Any]:
        """Clone an existing (possibly frozen) dataset into a mutable v(N+1) copy."""
        src = self.get_dataset(dataset_id)
        if src is None:
            raise EvaluationNotFoundError(f"Evaluation dataset not found: {dataset_id}")
        new_ds = self.create_dataset(
            {
                "dataset_key": src["dataset_key"],
                "name": src["name"],
                "description": src["description"],
                "content_type": src["content_type"],
                "niche": src["niche"],
                "primary_language": src["primary_language"],
                "script_profile": src["script_profile"],
                "client_id": src["client_id"],
                "project_id": src["project_id"],
                "is_synthetic": src["is_synthetic"],
                "reviewer_name": src["reviewer_name"],
            }
        )
        now = _utc_now()
        with self.db.write_transaction() as conn:
            for m in src["media"]:
                conn.execute(
                    """
                    INSERT INTO eval_dataset_media (dataset_id, media_asset_id, source_sha256, authorization_basis, notes, added_at)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (new_ds["id"], m["media_asset_id"], m["source_sha256"], m["authorization_basis"], m["notes"], now),
                )
            for a in src["annotations"]:
                if not a["is_active"]:
                    continue
                new_aid = str(uuid.uuid4())
                conn.execute(
                    """
                    INSERT INTO eval_gold_annotations (
                        id, dataset_id, media_asset_id, annotation_version, supersedes_id,
                        start_sec, end_sec, event_category, event_description, context_before, context_after,
                        value_reason, opening_hook, reaction_required, expected_clip_start_sec, expected_clip_end_sec,
                        content_type, importance_label, reviewer_name, reviewer_confidence, notes, is_active, created_at
                    ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?);
                    """,
                    (
                        new_aid, new_ds["id"], a["media_asset_id"], a["id"],
                        a["start_sec"], a["end_sec"], a["event_category"], a["event_description"],
                        a["context_before"], a["context_after"], a["value_reason"], a["opening_hook"],
                        1 if a["reaction_required"] else 0, a["expected_clip_start_sec"], a["expected_clip_end_sec"],
                        a["content_type"], a["importance_label"], a["reviewer_name"], a["reviewer_confidence"],
                        a["notes"], now,
                    ),
                )
        return self.get_dataset(new_ds["id"]) or {}

    def set_dataset_status(self, dataset_id: str, status: DatasetStatus) -> dict[str, Any]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            row = conn.execute("SELECT id, status FROM eval_datasets WHERE id = ?;", (dataset_id,)).fetchone()
            if row is None:
                raise EvaluationNotFoundError(f"Evaluation dataset not found: {dataset_id}")
            frozen_at = now if status.value in FROZEN_DATASET_STATUSES else None
            conn.execute(
                "UPDATE eval_datasets SET status = ?, frozen_at = COALESCE(?, frozen_at), updated_at = ? WHERE id = ?;",
                (status.value, frozen_at, now, dataset_id),
            )
        return self.get_dataset(dataset_id) or {}

    def add_media_member(
        self,
        dataset_id: str,
        *,
        media_asset_id: str,
        authorization_basis: str = "original_local_recording",
        notes: str = "",
    ) -> dict[str, Any]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            ds = self._ensure_mutable(dataset_id, conn)
            asset = conn.execute("SELECT id, sha256 FROM media_assets WHERE id = ?;", (media_asset_id,)).fetchone()
            if asset is None:
                raise EvaluationNotFoundError(f"Media asset not found: {media_asset_id}")
            # Respect project/client isolation if dataset belongs to a project with restricted assets.
            if ds["project_id"]:
                pm = conn.execute(
                    "SELECT 1 FROM project_media WHERE project_id = ? AND media_asset_id = ?;",
                    (ds["project_id"], media_asset_id),
                ).fetchone()
                if pm is None:
                    raise ValueError("Media asset does not belong to the dataset's isolated project.")
            conn.execute(
                """
                INSERT INTO eval_dataset_media (dataset_id, media_asset_id, source_sha256, authorization_basis, notes, added_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(dataset_id, media_asset_id) DO NOTHING;
                """,
                (dataset_id, media_asset_id, str(asset["sha256"]), authorization_basis, notes[:500], now),
            )
            if str(ds["status"]) == DatasetStatus.DRAFT.value:
                conn.execute("UPDATE eval_datasets SET status = 'ANNOTATING', updated_at = ? WHERE id = ?;", (now, dataset_id))
        return self.get_dataset(dataset_id) or {}

    def get_dataset(self, dataset_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM eval_datasets WHERE id = ?;", (dataset_id,)).fetchone()
            if row is None:
                return None
            media = conn.execute(
                """
                SELECT dm.*, m.original_filename, m.duration_sec, m.width, m.height, m.video_codec
                FROM eval_dataset_media dm JOIN media_assets m ON m.id = dm.media_asset_id
                WHERE dm.dataset_id = ? ORDER BY dm.added_at ASC;
                """,
                (dataset_id,),
            ).fetchall()
            anns = conn.execute(
                "SELECT * FROM eval_gold_annotations WHERE dataset_id = ? ORDER BY start_sec ASC, created_at ASC;",
                (dataset_id,),
            ).fetchall()
            revs = conn.execute(
                "SELECT * FROM eval_candidate_reviews WHERE dataset_id = ? ORDER BY created_at DESC;",
                (dataset_id,),
            ).fetchall()
            corrs = conn.execute(
                "SELECT * FROM eval_transcript_corrections WHERE dataset_id = ? ORDER BY created_at DESC;",
                (dataset_id,),
            ).fetchall()
            benches = conn.execute(
                "SELECT id, dataset_id, dataset_version, content_type, detection_run_id, app_version, ruleset_version, scoring_version, is_synthetic, execution_sec, created_at FROM eval_benchmark_runs WHERE dataset_id = ? ORDER BY created_at DESC;",
                (dataset_id,),
            ).fetchall()
        out = self._dataset_row(row)
        out["media"] = [dict(m) for m in media]
        out["annotations"] = [self._annotation_row(a) for a in anns]
        out["reviews"] = [self._review_row(r) for r in revs]
        out["transcript_corrections"] = [dict(c) for c in corrs]
        out["benchmark_runs"] = [{**dict(b), "is_synthetic": bool(b["is_synthetic"])} for b in benches]
        return out

    def list_datasets(
        self,
        *,
        content_type: str | None = None,
        status: str | None = None,
        project_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if content_type:
            clauses.append("d.content_type = ?")
            params.append(content_type)
        if status:
            clauses.append("d.status = ?")
            params.append(status)
        if project_id:
            clauses.append("d.project_id = ?")
            params.append(project_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(min(100, max(1, int(limit))))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT d.*,
                    (SELECT COUNT(*) FROM eval_dataset_media dm WHERE dm.dataset_id = d.id) AS media_count,
                    (SELECT COUNT(*) FROM eval_gold_annotations ga WHERE ga.dataset_id = d.id AND ga.is_active = 1) AS active_annotation_count,
                    (SELECT COUNT(*) FROM eval_candidate_reviews cr WHERE cr.dataset_id = d.id) AS review_count,
                    (SELECT COUNT(*) FROM eval_benchmark_runs br WHERE br.dataset_id = d.id) AS benchmark_count
                FROM eval_datasets d {where}
                ORDER BY d.updated_at DESC LIMIT ?;
                """,
                params,
            ).fetchall()
        out = []
        for r in rows:
            d = self._dataset_row(r)
            d["media_count"] = int(r["media_count"])
            d["active_annotation_count"] = int(r["active_annotation_count"])
            d["review_count"] = int(r["review_count"])
            d["benchmark_count"] = int(r["benchmark_count"])
            out.append(d)
        return out

    # ------------------------------------------------------------------
    # Gold-Standard Human Annotations (with immutable edit history)
    # ------------------------------------------------------------------
    def create_annotation(self, dataset_id: str, data: dict[str, Any]) -> dict[str, Any]:
        aid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            self._ensure_mutable(dataset_id, conn)
            member = conn.execute(
                "SELECT 1 FROM eval_dataset_media WHERE dataset_id = ? AND media_asset_id = ?;",
                (dataset_id, data["media_asset_id"]),
            ).fetchone()
            if member is None:
                raise ValueError("Media asset must be added to the dataset before annotating.")
            imp = data.get("importance_label", "good_moment")
            imp_val = imp.value if hasattr(imp, "value") else str(imp)
            conn.execute(
                """
                INSERT INTO eval_gold_annotations (
                    id, dataset_id, media_asset_id, annotation_version, supersedes_id,
                    start_sec, end_sec, event_category, event_description, context_before, context_after,
                    value_reason, opening_hook, reaction_required, expected_clip_start_sec, expected_clip_end_sec,
                    content_type, importance_label, reviewer_name, reviewer_confidence, notes, is_active, created_at
                ) VALUES (?, ?, ?, 1, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?);
                """,
                (
                    aid, dataset_id, data["media_asset_id"], float(data["start_sec"]), float(data["end_sec"]),
                    str(data["event_category"]).strip(), str(data.get("event_description") or "").strip(),
                    str(data.get("context_before") or "").strip(), str(data.get("context_after") or "").strip(),
                    str(data.get("value_reason") or "").strip(), str(data.get("opening_hook") or "").strip(),
                    1 if data.get("reaction_required") else 0,
                    data.get("expected_clip_start_sec"), data.get("expected_clip_end_sec"),
                    str(data.get("content_type") or "general").strip(), imp_val,
                    str(data.get("reviewer_name") or "local_operator").strip(),
                    data.get("reviewer_confidence"), str(data.get("notes") or "").strip(), now,
                ),
            )
            conn.execute(
                "INSERT INTO eval_annotation_history (annotation_id, action, previous_json, new_json, actor, created_at) VALUES (?, 'created', '{}', ?, ?, ?);",
                (aid, _jdumps({k: (v.value if hasattr(v, "value") else v) for k, v in data.items()}), str(data.get("reviewer_name") or "local_operator"), now),
            )
            conn.execute("UPDATE eval_datasets SET updated_at = ? WHERE id = ?;", (now, dataset_id))
            row = conn.execute("SELECT * FROM eval_gold_annotations WHERE id = ?;", (aid,)).fetchone()
        return self._annotation_row(row)

    def update_annotation(self, dataset_id: str, annotation_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            self._ensure_mutable(dataset_id, conn)
            prev_row = conn.execute(
                "SELECT * FROM eval_gold_annotations WHERE id = ? AND dataset_id = ?;",
                (annotation_id, dataset_id),
            ).fetchone()
            if prev_row is None:
                raise EvaluationNotFoundError("Annotation not found.")
            prev = self._annotation_row(prev_row)
            merged = dict(prev)
            for k, v in patch.items():
                if v is not None and k in {
                    "start_sec", "end_sec", "event_category", "event_description",
                    "context_before", "context_after", "value_reason", "opening_hook",
                    "reaction_required", "expected_clip_start_sec", "expected_clip_end_sec",
                    "importance_label", "reviewer_confidence", "notes", "reviewer_name",
                }:
                    merged[k] = v.value if hasattr(v, "value") else v
            if float(merged["end_sec"]) <= float(merged["start_sec"]):
                raise ValueError("end_sec must be strictly greater than start_sec.")
            # Versioned replacement: mark old row inactive & insert v(N+1) linking supersedes_id!
            new_id = str(uuid.uuid4())
            next_ver = int(prev["annotation_version"]) + 1
            conn.execute("UPDATE eval_gold_annotations SET is_active = 0 WHERE id = ?;", (annotation_id,))
            conn.execute(
                """
                INSERT INTO eval_gold_annotations (
                    id, dataset_id, media_asset_id, annotation_version, supersedes_id,
                    start_sec, end_sec, event_category, event_description, context_before, context_after,
                    value_reason, opening_hook, reaction_required, expected_clip_start_sec, expected_clip_end_sec,
                    content_type, importance_label, reviewer_name, reviewer_confidence, notes, is_active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?);
                """,
                (
                    new_id, dataset_id, prev["media_asset_id"], next_ver, annotation_id,
                    float(merged["start_sec"]), float(merged["end_sec"]), merged["event_category"],
                    merged["event_description"], merged["context_before"], merged["context_after"],
                    merged["value_reason"], merged["opening_hook"], 1 if merged["reaction_required"] else 0,
                    merged["expected_clip_start_sec"], merged["expected_clip_end_sec"],
                    merged["content_type"], merged["importance_label"], merged["reviewer_name"],
                    merged["reviewer_confidence"], merged["notes"], now,
                ),
            )
            conn.execute(
                "INSERT INTO eval_annotation_history (annotation_id, action, previous_json, new_json, actor, created_at) VALUES (?, 'superseded', ?, ?, ?, ?);",
                (annotation_id, _jdumps(prev), _jdumps(merged), merged["reviewer_name"], now),
            )
            row = conn.execute("SELECT * FROM eval_gold_annotations WHERE id = ?;", (new_id,)).fetchone()
        return self._annotation_row(row)

    def get_annotation_history(self, annotation_id: str) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM eval_annotation_history WHERE annotation_id = ? ORDER BY id ASC;",
                (annotation_id,),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "annotation_id": str(r["annotation_id"]),
                "action": str(r["action"]),
                "previous": _jloads(r["previous_json"], {}),
                "new": _jloads(r["new_json"], {}),
                "actor": str(r["actor"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Candidate Reviews & Independent Rubric Ratings
    # ------------------------------------------------------------------
    def submit_candidate_review(
        self,
        dataset_id: str,
        *,
        candidate_id: str,
        blind_mode: bool,
        decision: str,
        rejection_reason: str = "",
        rejection_note: str = "",
        review_duration_sec: float | None = None,
        reviewer_name: str = "local_operator",
        rubric_ratings: Sequence[dict[str, Any]] = (),
        render_revision_id: str | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            self._ensure_mutable(dataset_id, conn)
            cand = conn.execute("SELECT * FROM candidate_moments WHERE id = ?;", (candidate_id,)).fetchone()
            if cand is None:
                raise EvaluationNotFoundError(f"Candidate not found: {candidate_id}")
            det = conn.execute("SELECT * FROM detection_runs WHERE id = ?;", (cand["detection_run_id"],)).fetchone()
            tx_id = str(det["transcript_id"]) if det is not None else None
            snapshot = {
                "candidate_id": str(cand["id"]),
                "media_asset_id": str(cand["media_asset_id"]),
                "detection_run_id": str(cand["detection_run_id"]),
                "transcript_id": tx_id,
                "start_sec": float(cand["start_sec"]),
                "end_sec": float(cand["end_sec"]),
                "category": str(cand["category"]),
                "title": str(cand["title"]),
                "editorial_score": float(cand["editorial_score"]),
                "evidence_confidence": float(cand["evidence_confidence"]),
                "evidence_coverage": float(cand["evidence_coverage"]),
                "supporting_evidence_ids": _jloads(cand["supporting_evidence_ids_json"], []),
                "rule_pack_id": str(det["rule_pack_id"]) if det else "",
                "rule_pack_version": str(cand["rule_pack_version"]),
                "ai_provider": str(det["ai_provider"]) if det else "disabled",
                "ai_model": det["ai_model"] if det else None,
                "captured_at": now,
            }
            existing = conn.execute(
                "SELECT id, initial_human_decision FROM eval_candidate_reviews WHERE dataset_id = ? AND candidate_id = ? AND reviewer_name = ?;",
                (dataset_id, candidate_id, reviewer_name),
            ).fetchone()
            if existing is None:
                rid = str(uuid.uuid4())
                initial_dec = decision if blind_mode else None
                conn.execute(
                    """
                    INSERT INTO eval_candidate_reviews (
                        id, dataset_id, media_asset_id, candidate_id, detection_run_id, transcript_id,
                        snapshot_json, blind_mode, initial_human_decision, decision, rejection_reason,
                        rejection_note, review_duration_sec, reviewer_name, revealed_score_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        rid, dataset_id, str(cand["media_asset_id"]), candidate_id,
                        str(cand["detection_run_id"]), tx_id, _jdumps(snapshot),
                        1 if blind_mode else 0, initial_dec, decision, rejection_reason,
                        rejection_note[:500], review_duration_sec, reviewer_name,
                        now if not blind_mode else None, now, now,
                    ),
                )
            else:
                rid = str(existing["id"])
                conn.execute(
                    """
                    UPDATE eval_candidate_reviews
                    SET decision = ?, rejection_reason = ?, rejection_note = ?,
                        review_duration_sec = COALESCE(?, review_duration_sec),
                        revealed_score_at = COALESCE(revealed_score_at, ?),
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (decision, rejection_reason, rejection_note[:500], review_duration_sec, now, now, rid),
                )

            for rr in rubric_ratings:
                grp = str(rr.get("dimension_group") or "")
                key = str(rr.get("dimension_key") or "")
                if grp not in RUBRIC_DIMENSIONS or key not in RUBRIC_DIMENSIONS[grp]:
                    continue
                rating_val = rr.get("rating")
                if rating_val is not None:
                    rating_val = int(rating_val)
                    if not (1 <= rating_val <= 5):
                        raise ValueError("Rubric rating must be between 1 and 5 (or null for N/A).")
                conn.execute(
                    """
                    INSERT INTO eval_rubric_ratings (
                        id, dataset_id, candidate_review_id, render_revision_id,
                        dimension_group, dimension_key, rating, notes, reviewer_name, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(candidate_review_id, dimension_group, dimension_key) DO UPDATE SET
                        rating = excluded.rating,
                        notes = excluded.notes,
                        created_at = excluded.created_at;
                    """,
                    (
                        str(uuid.uuid4()), dataset_id, rid, render_revision_id,
                        grp, key, rating_val, str(rr.get("notes") or "")[:400], reviewer_name, now,
                    ),
                )
            row = conn.execute("SELECT * FROM eval_candidate_reviews WHERE id = ?;", (rid,)).fetchone()
            ratings = conn.execute("SELECT * FROM eval_rubric_ratings WHERE candidate_review_id = ?;", (rid,)).fetchall()
        out = self._review_row(row)
        out["rubric_ratings"] = [dict(r) for r in ratings]
        return out

    # ------------------------------------------------------------------
    # Transcript Ground-Truth Corrections (canonical ASR untouched!)
    # ------------------------------------------------------------------
    def add_transcript_correction(self, dataset_id: str, data: dict[str, Any]) -> dict[str, Any]:
        cid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            self._ensure_mutable(dataset_id, conn)
            tx = conn.execute("SELECT id FROM transcriptions WHERE id = ?;", (data["transcription_id"],)).fetchone()
            if tx is None:
                raise EvaluationNotFoundError("Transcription not found.")
            conn.execute(
                """
                INSERT INTO eval_transcript_corrections (
                    id, dataset_id, transcription_id, transcript_word_id,
                    original_text, corrected_text, original_start_sec, original_end_sec,
                    corrected_start_sec, corrected_end_sec, original_script, corrected_script,
                    reviewer_name, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    cid, dataset_id, data["transcription_id"], data.get("transcript_word_id"),
                    str(data["original_text"]), str(data["corrected_text"]),
                    data.get("original_start_sec"), data.get("original_end_sec"),
                    data.get("corrected_start_sec"), data.get("corrected_end_sec"),
                    str(data.get("original_script") or ""), str(data.get("corrected_script") or ""),
                    str(data.get("reviewer_name") or "local_operator"), str(data.get("notes") or "")[:500], now,
                ),
            )
            row = conn.execute("SELECT * FROM eval_transcript_corrections WHERE id = ?;", (cid,)).fetchone()
        return dict(row)

    # ------------------------------------------------------------------
    # Immutable Reproducible Benchmark Runs
    # ------------------------------------------------------------------
    def save_benchmark_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        bid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO eval_benchmark_runs (
                    id, dataset_id, dataset_version, content_type, detection_run_id,
                    app_version, ruleset_version, scoring_version, transcription_model_revision,
                    ai_advisory_json, config_snapshot_json, hardware_json, eval_params_json,
                    source_hashes_json, metrics_json, is_synthetic, execution_sec, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    bid, payload["dataset_id"], int(payload["dataset_version"]),
                    str(payload["content_type"]), payload.get("detection_run_id"),
                    str(payload["app_version"]), str(payload.get("ruleset_version") or ""),
                    str(payload.get("scoring_version") or ""),
                    str(payload.get("transcription_model_revision") or ""),
                    _jdumps(payload.get("ai_advisory") or {}),
                    _jdumps(payload.get("config_snapshot") or {}),
                    _jdumps(payload.get("hardware") or {}),
                    _jdumps(payload.get("eval_params") or {}),
                    _jdumps(payload.get("source_hashes") or {}),
                    _jdumps(payload.get("metrics") or {}),
                    1 if payload.get("is_synthetic") else 0,
                    round(max(0.0, float(payload.get("execution_sec") or 0.0)), 4),
                    now,
                ),
            )
            if payload.get("freeze_dataset"):
                conn.execute(
                    "UPDATE eval_datasets SET status = 'EVALUATED', frozen_at = COALESCE(frozen_at, ?), updated_at = ? WHERE id = ?;",
                    (now, now, payload["dataset_id"]),
                )
        return self.get_benchmark_run(bid) or {}

    def get_benchmark_run(self, run_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            r = conn.execute("SELECT * FROM eval_benchmark_runs WHERE id = ?;", (run_id,)).fetchone()
        return self._benchmark_row(r) if r is not None else None

    def list_benchmark_runs(self, *, dataset_id: str | None = None, content_type: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if dataset_id:
            clauses.append("dataset_id = ?")
            params.append(dataset_id)
        if content_type:
            clauses.append("content_type = ?")
            params.append(content_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(min(100, max(1, int(limit))))
        with self.db.read_connection() as conn:
            rows = conn.execute(f"SELECT * FROM eval_benchmark_runs {where} ORDER BY created_at DESC LIMIT ?;", params).fetchall()
        return [self._benchmark_row(r) for r in rows]

    def get_dashboard_overview(self) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            ds_count = int(conn.execute("SELECT COUNT(*) FROM eval_datasets WHERE status != 'ARCHIVED';").fetchone()[0])
            ann_count = int(conn.execute("SELECT COUNT(*) FROM eval_gold_annotations WHERE is_active = 1;").fetchone()[0])
            rev_count = int(conn.execute("SELECT COUNT(*) FROM eval_candidate_reviews;").fetchone()[0])
            total_cands = int(conn.execute("SELECT COUNT(*) FROM candidate_moments;").fetchone()[0])
            bench_count = int(conn.execute("SELECT COUNT(*) FROM eval_benchmark_runs;").fetchone()[0])
            real_media = int(conn.execute("SELECT COUNT(*) FROM eval_dataset_media dm JOIN eval_datasets d ON d.id = dm.dataset_id WHERE d.is_synthetic = 0;").fetchone()[0])
            by_ct = conn.execute("SELECT content_type, COUNT(*) AS cnt FROM eval_benchmark_runs GROUP BY content_type;").fetchall()
            reviewed_cids = int(conn.execute("SELECT COUNT(DISTINCT candidate_id) FROM eval_candidate_reviews;").fetchone()[0])
        return {
            "dataset_count": ds_count,
            "active_gold_annotations": ann_count,
            "candidate_reviews_count": rev_count,
            "unreviewed_candidates_count": max(0, total_cands - reviewed_cids),
            "benchmark_run_count": bench_count,
            "real_media_member_count": real_media,
            "benchmarks_by_content_type": {str(r["content_type"]): int(r["cnt"]) for r in by_ct},
            "warnings": (
                ["Zero real user-owned recordings are currently enrolled in evaluation datasets. Synthetic benchmarks do not certify commercial quality."]
                if real_media == 0
                else []
            ),
        }

    @staticmethod
    def _dataset_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "dataset_key": str(r["dataset_key"]),
            "version": int(r["version"]),
            "name": str(r["name"]),
            "description": str(r["description"]),
            "content_type": str(r["content_type"]),
            "niche": str(r["niche"]),
            "primary_language": str(r["primary_language"]),
            "script_profile": str(r["script_profile"]),
            "client_id": r["client_id"],
            "project_id": r["project_id"],
            "status": str(r["status"]),
            "is_synthetic": bool(r["is_synthetic"]),
            "reviewer_name": str(r["reviewer_name"]),
            "frozen_at": r["frozen_at"],
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }

    @staticmethod
    def _annotation_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "dataset_id": str(r["dataset_id"]),
            "media_asset_id": str(r["media_asset_id"]),
            "annotation_version": int(r["annotation_version"]),
            "supersedes_id": r["supersedes_id"],
            "start_sec": float(r["start_sec"]),
            "end_sec": float(r["end_sec"]),
            "event_category": str(r["event_category"]),
            "event_description": str(r["event_description"]),
            "context_before": str(r["context_before"]),
            "context_after": str(r["context_after"]),
            "value_reason": str(r["value_reason"]),
            "opening_hook": str(r["opening_hook"]),
            "reaction_required": bool(r["reaction_required"]),
            "expected_clip_start_sec": r["expected_clip_start_sec"],
            "expected_clip_end_sec": r["expected_clip_end_sec"],
            "content_type": str(r["content_type"]),
            "importance_label": str(r["importance_label"]),
            "reviewer_name": str(r["reviewer_name"]),
            "reviewer_confidence": r["reviewer_confidence"],
            "notes": str(r["notes"]),
            "is_active": bool(r["is_active"]),
            "created_at": str(r["created_at"]),
        }

    @staticmethod
    def _review_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "dataset_id": str(r["dataset_id"]),
            "media_asset_id": str(r["media_asset_id"]),
            "candidate_id": str(r["candidate_id"]),
            "detection_run_id": str(r["detection_run_id"]),
            "transcript_id": r["transcript_id"],
            "snapshot": _jloads(r["snapshot_json"], {}),
            "blind_mode": bool(r["blind_mode"]),
            "initial_human_decision": r["initial_human_decision"],
            "decision": str(r["decision"]),
            "rejection_reason": str(r["rejection_reason"]),
            "rejection_note": str(r["rejection_note"]),
            "review_duration_sec": r["review_duration_sec"],
            "reviewer_name": str(r["reviewer_name"]),
            "revealed_score_at": r["revealed_score_at"],
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }

    @staticmethod
    def _benchmark_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "dataset_id": str(r["dataset_id"]),
            "dataset_version": int(r["dataset_version"]),
            "content_type": str(r["content_type"]),
            "detection_run_id": r["detection_run_id"],
            "app_version": str(r["app_version"]),
            "ruleset_version": str(r["ruleset_version"]),
            "scoring_version": str(r["scoring_version"]),
            "transcription_model_revision": str(r["transcription_model_revision"]),
            "ai_advisory": _jloads(r["ai_advisory_json"], {}),
            "config_snapshot": _jloads(r["config_snapshot_json"], {}),
            "hardware": _jloads(r["hardware_json"], {}),
            "eval_params": _jloads(r["eval_params_json"], {}),
            "source_hashes": _jloads(r["source_hashes_json"], {}),
            "metrics": _jloads(r["metrics_json"], {}),
            "is_synthetic": bool(r["is_synthetic"]),
            "execution_sec": float(r["execution_sec"]),
            "created_at": str(r["created_at"]),
        }
