"""SQLite repository for Phase 5 brands, export profiles, face tracks, render specs/revisions & QA."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Sequence

from app.rendering.face_detector import SampledFrameAnalysis
from app.rendering.profiles import (
    DEFAULT_EXAMPLE_BRANDS,
    DEFAULT_EXPORT_PROFILES,
    BrandProfileSchema,
    ExportProfileSchema,
)
from app.rendering.qa import RenderQAReport
from app.rendering.tracking import FaceTrack
from app.storage.database import Database


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RenderRepository:
    """Append-only, versioned repository protecting approved exports & historical revisions."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def seed_defaults(self) -> None:
        """Idempotently register built-in fictional example brands & 5 export profiles."""
        for brand in DEFAULT_EXAMPLE_BRANDS:
            if self.get_brand_profile(brand.brand_id, brand.version) is None:
                self.save_brand_profile(brand)
        for ep in DEFAULT_EXPORT_PROFILES.values():
            if self.get_export_profile(ep.profile_id, ep.version) is None:
                self.save_export_profile(ep)

    def save_brand_profile(self, brand: BrandProfileSchema) -> dict[str, Any]:
        rec_id = f"{brand.brand_id}@v{brand.version}"
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO brand_profiles (
                    id, brand_id, version, display_name, creator_handle,
                    is_example, sha256, profile_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    rec_id,
                    brand.brand_id,
                    brand.version,
                    brand.display_name,
                    brand.creator_handle,
                    1 if brand.is_example else 0,
                    brand.sha256(),
                    brand.model_dump_json(),
                    now,
                ),
            )
        return self.get_brand_profile(brand.brand_id, brand.version) or {}

    def get_brand_profile(self, brand_id: str, version: int | None = None) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            if version is not None:
                row = conn.execute(
                    "SELECT * FROM brand_profiles WHERE brand_id = ? AND version = ?;",
                    (brand_id, int(version)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM brand_profiles WHERE brand_id = ? ORDER BY version DESC LIMIT 1;",
                    (brand_id,),
                ).fetchone()
        if row is None:
            return None
        return {
            "id": str(row["id"]),
            "brand_id": str(row["brand_id"]),
            "version": int(row["version"]),
            "display_name": str(row["display_name"]),
            "creator_handle": str(row["creator_handle"]),
            "is_example": bool(row["is_example"]),
            "sha256": str(row["sha256"]),
            "profile": json.loads(row["profile_json"]),
            "created_at": str(row["created_at"]),
        }

    def list_brand_profiles(self) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM brand_profiles ORDER BY brand_id ASC, version DESC;"
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "brand_id": str(r["brand_id"]),
                "version": int(r["version"]),
                "display_name": str(r["display_name"]),
                "creator_handle": str(r["creator_handle"]),
                "is_example": bool(r["is_example"]),
                "sha256": str(r["sha256"]),
                "profile": json.loads(r["profile_json"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def save_export_profile(self, profile: ExportProfileSchema) -> None:
        rec_id = f"{profile.profile_id}@v{profile.version}"
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO export_profiles (
                    id, profile_id, version, display_name, target_platform,
                    width, height, fps, profile_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    rec_id,
                    profile.profile_id,
                    profile.version,
                    profile.display_name,
                    profile.target_platform,
                    profile.width,
                    profile.height,
                    profile.fps,
                    profile.model_dump_json(),
                    _utc_now(),
                ),
            )

    def get_export_profile(self, profile_id: str, version: int | None = None) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            if version is not None:
                row = conn.execute(
                    "SELECT * FROM export_profiles WHERE profile_id = ? AND version = ?;",
                    (profile_id, int(version)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM export_profiles WHERE profile_id = ? ORDER BY version DESC LIMIT 1;",
                    (profile_id,),
                ).fetchone()
        if row is None:
            return None
        return {
            "id": str(row["id"]),
            "profile_id": str(row["profile_id"]),
            "version": int(row["version"]),
            "display_name": str(row["display_name"]),
            "target_platform": str(row["target_platform"]),
            "width": int(row["width"]),
            "height": int(row["height"]),
            "fps": int(row["fps"]),
            "profile": json.loads(row["profile_json"]),
            "created_at": str(row["created_at"]),
        }

    def list_export_profiles(self) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM export_profiles ORDER BY profile_id ASC, version DESC;"
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "profile_id": str(r["profile_id"]),
                "version": int(r["version"]),
                "display_name": str(r["display_name"]),
                "target_platform": str(r["target_platform"]),
                "width": int(r["width"]),
                "height": int(r["height"]),
                "fps": int(r["fps"]),
                "profile": json.loads(r["profile_json"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def save_face_analysis(
        self,
        *,
        media_asset_id: str,
        start_sec: float,
        end_sec: float,
        model_name: str,
        model_revision: str,
        analysis: SampledFrameAnalysis,
        tracks: Sequence[FaceTrack],
    ) -> str:
        run_id = str(uuid.uuid4())
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO face_analysis_runs (
                    id, media_asset_id, start_sec, end_sec, model_name, model_revision,
                    sample_fps, sampled_frame_count, scene_cuts_json, processing_duration_sec, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    run_id,
                    media_asset_id,
                    start_sec,
                    end_sec,
                    model_name,
                    model_revision,
                    analysis.sample_fps,
                    analysis.frame_count,
                    json.dumps(list(analysis.scene_cuts)),
                    analysis.processing_duration_sec,
                    _utc_now(),
                ),
            )
            for tr in tracks:
                conn.execute(
                    """
                    INSERT INTO face_tracks (
                        id, face_analysis_run_id, track_index, start_sec, end_sec,
                        detection_count, avg_confidence, mean_area_norm, center_distance_norm, samples_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        str(uuid.uuid4()),
                        run_id,
                        tr.track_index,
                        tr.start_sec,
                        tr.end_sec,
                        len(tr.samples),
                        tr.avg_confidence,
                        tr.mean_area_norm,
                        tr.center_distance_norm,
                        json.dumps([s.to_dict() for s in tr.samples], separators=(",", ":")),
                    ),
                )
        return run_id

    def create_spec_and_revision(
        self,
        *,
        spec_id: str | None,
        media_asset_id: str,
        candidate_id: str | None,
        detection_run_id: str | None,
        transcript_id: str | None,
        brand_profile_id: str,
        brand_profile_version: int,
        export_profile_id: str,
        export_profile_version: int,
        layout_mode: str,
        start_sec: float,
        end_sec: float,
        spec_dict: dict[str, Any],
        spec_fingerprint: str,
        job_id: str | None,
        is_preview: bool,
        render_engine_version: str,
        edl_version: str = "1.0",
        edl_json: str = "{}",
    ) -> tuple[str, str, int]:
        now = _utc_now()
        sid = spec_id or str(uuid.uuid4())
        rid = str(uuid.uuid4())
        with self.db.write_transaction() as conn:
            exists = conn.execute("SELECT id FROM render_specs WHERE id = ?;", (sid,)).fetchone()
            if exists is None:
                conn.execute(
                    """
                    INSERT INTO render_specs (
                        id, media_asset_id, candidate_id, detection_run_id, transcript_id,
                        brand_profile_id, brand_profile_version, export_profile_id, export_profile_version,
                        layout_mode, start_sec, end_sec, spec_json, spec_fingerprint,
                        edl_version, edl_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        sid, media_asset_id, candidate_id, detection_run_id, transcript_id,
                        brand_profile_id, brand_profile_version, export_profile_id, export_profile_version,
                        layout_mode, start_sec, end_sec,
                        json.dumps(spec_dict, ensure_ascii=True, separators=(",", ":")),
                        spec_fingerprint, edl_version, edl_json, now,
                    ),
                )
            prev_row = conn.execute(
                "SELECT id, revision_number FROM render_revisions WHERE render_spec_id = ? ORDER BY revision_number DESC LIMIT 1;",
                (sid,),
            ).fetchone()
            next_num = (int(prev_row["revision_number"]) + 1) if prev_row is not None else 1
            supersedes = str(prev_row["id"]) if prev_row is not None else None
            conn.execute(
                """
                INSERT INTO render_revisions (
                    id, render_spec_id, revision_number, job_id, supersedes_revision_id,
                    status, approved, is_preview, render_engine_version, created_at
                ) VALUES (?, ?, ?, ?, ?, 'running', 0, ?, ?, ?);
                """,
                (rid, sid, next_num, job_id, supersedes, 1 if is_preview else 0, render_engine_version, now),
            )
        return sid, rid, next_num

    def finish_revision(
        self,
        *,
        revision_id: str,
        status: str,
        output_rel_path: str | None,
        contact_sheet_rel_path: str | None,
        output_size_bytes: int,
        encoder_used: str,
        fallback_used: bool,
        measured_lufs: float | None,
        measured_true_peak: float | None,
        loudness_action: str,
        processing_duration_sec: float,
        manifest: dict[str, Any],
        qa_report: RenderQAReport | None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE render_revisions
                SET status = ?,
                    output_rel_path = ?,
                    contact_sheet_rel_path = ?,
                    output_size_bytes = ?,
                    encoder_used = ?,
                    fallback_used = ?,
                    measured_lufs = ?,
                    measured_true_peak = ?,
                    loudness_action = ?,
                    processing_duration_sec = ?,
                    manifest_json = ?,
                    error_code = ?,
                    error_message = ?,
                    completed_at = ?
                WHERE id = ? AND approved = 0;
                """,
                (
                    status,
                    output_rel_path,
                    contact_sheet_rel_path,
                    max(0, int(output_size_bytes)),
                    encoder_used,
                    1 if fallback_used else 0,
                    measured_lufs,
                    measured_true_peak,
                    loudness_action,
                    max(0.0, float(processing_duration_sec)),
                    json.dumps(manifest, ensure_ascii=True, separators=(",", ":")),
                    error_code,
                    error_message,
                    now,
                    revision_id,
                ),
            )
            if qa_report is not None:
                d = qa_report.to_dict()
                conn.execute(
                    """
                    INSERT INTO render_qa_reports (
                        id, render_revision_id, overall_status, technical_checks_json,
                        visual_checks_json, summary, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(render_revision_id) DO UPDATE SET
                        overall_status = excluded.overall_status,
                        technical_checks_json = excluded.technical_checks_json,
                        visual_checks_json = excluded.visual_checks_json,
                        summary = excluded.summary;
                    """,
                    (
                        str(uuid.uuid4()),
                        revision_id,
                        d["overall_status"],
                        json.dumps(d["technical_checks"], ensure_ascii=True, separators=(",", ":")),
                        json.dumps(d["visual_checks"], ensure_ascii=True, separators=(",", ":")),
                        d["summary"],
                        now,
                    ),
                )

    def get_revision(self, revision_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM render_revisions WHERE id = ?;", (revision_id,)).fetchone()
            if row is None:
                return None
            spec = conn.execute("SELECT * FROM render_specs WHERE id = ?;", (row["render_spec_id"],)).fetchone()
        out = self._rev_row_to_dict(row)
        out["spec"] = (
            {
                "id": str(spec["id"]),
                "media_asset_id": str(spec["media_asset_id"]),
                "candidate_id": spec["candidate_id"],
                "detection_run_id": spec["detection_run_id"],
                "transcript_id": spec["transcript_id"],
                "brand_profile_id": str(spec["brand_profile_id"]),
                "brand_profile_version": int(spec["brand_profile_version"]),
                "export_profile_id": str(spec["export_profile_id"]),
                "export_profile_version": int(spec["export_profile_version"]),
                "layout_mode": str(spec["layout_mode"]),
                "start_sec": float(spec["start_sec"]),
                "end_sec": float(spec["end_sec"]),
                "spec_fingerprint": str(spec["spec_fingerprint"]),
                "edl_version": str(spec["edl_version"]) if "edl_version" in spec.keys() else "1.0",
                "edl": json.loads(spec["edl_json"] or "{}") if "edl_json" in spec.keys() else {},
            }
            if spec is not None
            else None
        )
        return out

    def list_revisions(self, render_spec_id: str) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM render_revisions WHERE render_spec_id = ? ORDER BY revision_number DESC;",
                (render_spec_id,),
            ).fetchall()
        return [self._rev_row_to_dict(r) for r in rows]

    def get_qa_report(self, revision_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM render_qa_reports WHERE render_revision_id = ?;", (revision_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "id": str(row["id"]),
            "render_revision_id": str(row["render_revision_id"]),
            "overall_status": str(row["overall_status"]),
            "technical_checks": json.loads(row["technical_checks_json"] or "[]"),
            "visual_checks": json.loads(row["visual_checks_json"] or "[]"),
            "summary": str(row["summary"]),
            "created_at": str(row["created_at"]),
        }

    def set_approved(self, revision_id: str, approved: bool) -> None:
        with self.db.write_transaction() as conn:
            conn.execute(
                "UPDATE render_revisions SET approved = ?, status = CASE WHEN ? = 1 THEN 'approved' ELSE status END WHERE id = ?;",
                (1 if approved else 0, 1 if approved else 0, revision_id),
            )

    @staticmethod
    def _rev_row_to_dict(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "render_spec_id": str(r["render_spec_id"]),
            "revision_number": int(r["revision_number"]),
            "job_id": r["job_id"],
            "supersedes_revision_id": r["supersedes_revision_id"],
            "status": str(r["status"]),
            "approved": bool(r["approved"]),
            "is_preview": bool(r["is_preview"]),
            "output_rel_path": r["output_rel_path"],
            "contact_sheet_rel_path": r["contact_sheet_rel_path"],
            "output_size_bytes": int(r["output_size_bytes"]),
            "encoder_used": str(r["encoder_used"]),
            "fallback_used": bool(r["fallback_used"]),
            "measured_lufs": r["measured_lufs"],
            "measured_true_peak": r["measured_true_peak"],
            "loudness_action": str(r["loudness_action"]),
            "processing_duration_sec": float(r["processing_duration_sec"]),
            "manifest": json.loads(r["manifest_json"] or "{}"),
            "error_code": r["error_code"],
            "error_message": r["error_message"],
            "render_engine_version": str(r["render_engine_version"]),
            "created_at": str(r["created_at"]),
            "completed_at": r["completed_at"],
        }
