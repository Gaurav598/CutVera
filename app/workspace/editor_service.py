"""Non-destructive clip editor service (pause-snap preview + revision rendering with overrides)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from app.config import AppConfig
from app.jobs.lifecycle import JobRecord, JobRepository
from app.rendering.edl import build_edl_from_legacy_draft
from app.rendering.layouts import CropKeyframe, LayoutMode, LayoutRequest, NormalizedRect
from app.rendering.pipeline import RenderPipeline
from app.services.resources import ResourceManager
from app.storage.database import Database
from app.transcription.pause_analysis import TimeInterval, snap_boundary
from app.transcription.repository import TranscriptionRepository
from app.workspace.repository import WorkspaceNotFoundError, WorkspaceRepository


def _to_rect(raw: dict[str, Any] | None) -> NormalizedRect | None:
    if not raw:
        return None
    rect = NormalizedRect(
        x=float(raw["x"]),
        y=float(raw["y"]),
        w=float(raw["w"]),
        h=float(raw["h"]),
    )
    rect.validate()
    return rect


class EditorService:
    """Applies Phase 3 pause-snapping safely and renders non-destructive revisions from drafts."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: Database,
        base_dir: Path | None = None,
        resources: ResourceManager | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.base_dir = base_dir
        self.resources = resources or ResourceManager.from_config(config)
        self.ws_repo = WorkspaceRepository(db)
        self.tx_repo = TranscriptionRepository(db)
        self.job_repo = JobRepository(db, default_max_retries=config.limits.default_max_retries)

    def preview_boundary_snap(
        self,
        work_item_id: str,
        *,
        requested_start_sec: float,
        requested_end_sec: float,
    ) -> dict[str, Any]:
        wi = self.ws_repo.get_work_item(work_item_id)
        if wi is None:
            raise WorkspaceNotFoundError("Clip work item not found.")
        duration = float(wi["media_duration_sec"] or 0.0)
        if duration <= 0.0:
            duration = max(requested_end_sec, wi["resolved_end_sec"])

        words_iv: list[TimeInterval] = []
        segs_iv: list[TimeInterval] = []
        if wi["transcript_id"]:
            raw_words = self.tx_repo.get_words(wi["transcript_id"], limit=2000)
            for w in raw_words:
                if w["start_sec"] is not None and w["end_sec"] is not None and float(w["end_sec"]) > float(w["start_sec"]):
                    words_iv.append(TimeInterval(float(w["start_sec"]), float(w["end_sec"])))
            raw_segs = self.tx_repo.get_segments(wi["transcript_id"], limit=1000)
            for s in raw_segs:
                if float(s["end_sec"]) > float(s["start_sec"]):
                    segs_iv.append(TimeInterval(float(s["start_sec"]), float(s["end_sec"])))

        max_snap = float(self.config.pause.max_snap_sec)
        min_pause = float(self.config.pause.min_pause_sec)
        start_snap = snap_boundary(
            requested_start_sec,
            side="start",
            duration_sec=duration,
            words=words_iv,
            segments=segs_iv,
            min_pause_sec=min_pause,
            max_snap_sec=max_snap,
        )
        end_snap = snap_boundary(
            requested_end_sec,
            side="end",
            duration_sec=duration,
            words=words_iv,
            segments=segs_iv,
            min_pause_sec=min_pause,
            max_snap_sec=max_snap,
        )
        return {
            "max_snap_sec": max_snap,
            "min_pause_sec": min_pause,
            "requested_start_sec": start_snap.requested_sec,
            "resolved_start_sec": start_snap.snapped_sec,
            "start_moved_sec": start_snap.moved_sec,
            "start_snapped": start_snap.snapped,
            "start_reason": start_snap.reason,
            "start_review_required": start_snap.review_required,
            "requested_end_sec": end_snap.requested_sec,
            "resolved_end_sec": end_snap.snapped_sec,
            "end_moved_sec": end_snap.moved_sec,
            "end_snapped": end_snap.snapped,
            "end_reason": end_snap.reason,
            "end_review_required": end_snap.review_required,
            "review_required": bool(start_snap.review_required or end_snap.review_required),
        }

    def enqueue_render_from_draft(
        self,
        work_item_id: str,
        *,
        is_preview: bool = False,
        encoder: str | None = None,
        job_runner: Any,
    ) -> JobRecord:
        wi = self.ws_repo.get_work_item(work_item_id)
        if wi is None:
            raise WorkspaceNotFoundError("Clip work item not found.")
        draft = wi["draft"]
        if draft is None:
            raise ValueError("Clip work item has no edit draft.")
        brand_id = (draft["brand_id"] or "apex_horizon").strip()
        exp_id = draft["export_profile_id"] or self.config.render.default_export_profile
        mode: LayoutMode = draft["layout_mode"] or "portrait_fit"

        kfs = tuple(
            CropKeyframe(
                timestamp_sec=float(k["timestamp_sec"]),
                crop=NormalizedRect(x=float(k["x"]), y=float(k["y"]), w=float(k["w"]), h=float(k["h"])),
            )
            for k in wi["crop_keyframes"]
        )
        edl = build_edl_from_legacy_draft(
            draft,
            crop_keyframes=wi["crop_keyframes"],
            media_asset_id=wi["media_asset_id"],
        )
        # Keep draft trim/layout/branding synced cleanly with EDL if caller edited legacy fields.
        edl = edl.model_copy(
            update={
                "clip_start_sec": float(draft["start_sec"]),
                "clip_end_sec": float(draft["end_sec"]),
                "export_profile_id": exp_id,
                "branding": edl.branding.model_copy(
                    update={"brand_id": draft["brand_id"], "brand_version": draft["brand_version"]}
                ),
            }
        )
        layout_req = LayoutRequest(
            mode=mode,
            split_ratio=float(draft["split_ratio"]),
            manual_crop=_to_rect(draft["manual_crop"]),
            facecam_roi=_to_rect(draft["facecam_roi"]),
            gameplay_roi=_to_rect(draft["gameplay_roi"]),
            manual_keyframes=kfs,
            background_blur_sigma=edl.framing.blur_sigma,
            blur_dim_brightness=edl.framing.blur_dim_brightness,
            border_px=edl.framing.border_px,
            multi_face_split=edl.framing.multi_face_split,
            exclusion_regions=tuple(NormalizedRect(r.x, r.y, r.w, r.h) for r in edl.framing.exclusion_regions),
        )
        cap_overrides = {
            str(o["transcript_word_id"]): str(o["override_text"])
            for o in wi["caption_overrides"]
            if not o["hidden"]
        }
        hidden_ids = {
            str(o["transcript_word_id"])
            for o in wi["caption_overrides"]
            if o["hidden"]
        }

        job, _ = self.job_repo.create_job(
            "render",
            media_asset_id=wi["media_asset_id"],
            metadata={
                "work_item_id": work_item_id,
                "brand_id": brand_id,
                "export_profile_id": exp_id,
                "layout_mode": mode,
                "is_preview": is_preview,
            },
        )
        if wi["status"] == "candidate":
            self.ws_repo.transition_work_item(work_item_id, "editing", notes="Opened for editor render.")
            wi["status"] = "editing"
        if wi["status"] in {"shortlisted", "editing", "revision_requested"}:
            self.ws_repo.transition_work_item(work_item_id, "rendering", notes="Render job queued from editor.")

        pipeline = RenderPipeline(
            config=self.config,
            db=self.db,
            base_dir=self.base_dir,
            resources=self.resources,
        )

        def _run(cancel_ev: threading.Event) -> None:
            try:
                res = pipeline.render_interval(
                    media_asset_id=wi["media_asset_id"],
                    start_sec=float(draft["start_sec"]),
                    end_sec=float(draft["end_sec"]),
                    candidate_id=wi["candidate_id"],
                    detection_run_id=wi["detection_run_id"],
                    transcript_id=wi["transcript_id"],
                    brand_id=brand_id,
                    brand_version=draft["brand_version"],
                    export_profile_id=exp_id,
                    layout_request=layout_req,
                    encoder=encoder,  # type: ignore[arg-type]
                    enable_captions=bool(draft["enable_captions"]),
                    enable_face_tracking=bool(draft["enable_face_tracking"]),
                    fade_in_sec=float(draft["fade_in_sec"]),
                    fade_out_sec=float(draft["fade_out_sec"]),
                    is_preview=is_preview,
                    existing_spec_id=wi["active_render_spec_id"],
                    existing_job_id=job.id,
                    caption_overrides=cap_overrides,
                    hidden_word_ids=hidden_ids,
                    words_per_group_override=int(draft["words_per_group"]),
                    profanity_masking_override=bool(draft["profanity_masking"]),
                    caption_font_size_override=draft["caption_font_size"],
                    caption_primary_color_override=draft["caption_primary_color"],
                    caption_highlight_color_override=draft["caption_highlight_color"],
                    edl=edl,
                    cancel_event=cancel_ev,
                )
                with self.db.write_transaction() as conn:
                    conn.execute(
                        "UPDATE clip_work_items SET active_render_spec_id = ?, active_revision_id = ?, updated_at = datetime('now') WHERE id = ?;",
                        (res.render_spec_id, res.revision_id, work_item_id),
                    )
                if res.qa_report is not None and res.qa_report.overall_status.value != "FAILED":
                    try:
                        self.ws_repo.transition_work_item(
                            work_item_id,
                            "internal_review",
                            notes=f"Revision #{res.revision_number} completed ({res.qa_report.overall_status.value}).",
                            revision_id=res.revision_id,
                            actor="system",
                        )
                    except Exception:
                        pass
            except Exception:
                try:
                    self.ws_repo.transition_work_item(
                        work_item_id, "editing", notes="Render failed or cancelled; returned to editing.", actor="system"
                    )
                except Exception:
                    pass

        job_runner.submit(job.id, _run)
        return job
