"""End-to-end Phase 5 RenderPipeline orchestrator (single active render, atomic finalize & QA)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from app.config import AppConfig
from app.detection.repository import DetectionRepository
from app.jobs.lifecycle import JobRecord, JobRepository, JobStatus
from app.rendering.audio import build_audio_filter_chain, measure_loudness
from app.rendering.captions import (
    CaptionBuildResult,
    CaptionStyle,
    CaptionWordInput,
    build_ass_captions,
    resolve_caption_style,
)
from app.rendering.edl import (
    EditDecisionList,
    track_label_to_index,
)
from app.rendering.face_detector import (
    YUNET_COMMIT,
    YUNET_MODEL_NAME,
    YuNetFaceDetector,
    analyze_video_faces_and_scenes,
)
from app.rendering.ffmpeg_builder import build_render_argv, build_video_filter_complex
from app.rendering.layouts import CropKeyframe, LayoutRequest, NormalizedRect, build_layout_plan
from app.rendering.motion import build_motion_plan
from app.rendering.profiles import (
    BrandProfileSchema,
    ExportProfileSchema,
    resolve_audio_targets,
    resolve_brand_logo_path,
)
from app.rendering.qa import QAStatus, RenderQAReport, generate_contact_sheet, verify_rendered_output
from app.rendering.repository import RenderRepository
from app.rendering.templates import apply_brand_override_to_template, get_template
from app.rendering.tracking import (
    FaceTrack,
    SelectionStrategy,
    build_face_tracks,
    build_zoom_points,
    compute_max_safe_zoom,
    project_face_boxes_to_canvas,
    stabilize_crop_track,
    suggest_zoom_keyframes,
    summarize_face_tracks,
)
from app.services.ffmpeg_engine import FFmpegEngine, VideoEncoderChoice
from app.services.media_ingest import MediaRepository
from app.services.resources import DiskSpaceGuard, OperationCancelledError, ResourceManager
from app.storage.database import Database
from app.storage.paths import ensure_safe_contained_path
from app.transcription.repository import TranscriptionRepository


@dataclass(frozen=True)
class RenderJobResult:
    render_spec_id: str
    revision_id: str
    revision_number: int
    job: JobRecord
    output_path: Path | None
    contact_sheet_path: Path | None
    encoder_used: str
    fallback_used: bool
    qa_report: RenderQAReport | None


class RenderPipeline:
    """Renders candidate or manual intervals non-destructively using Phase 2/3/4 artifacts."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: Database,
        base_dir: Path | None = None,
        resources: ResourceManager | None = None,
        ffmpeg_engine: FFmpegEngine | None = None,
        face_detector: YuNetFaceDetector | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.base_dir = base_dir
        self.data_dir = config.resolved_data_dir(base_dir)
        self.originals_dir = config.resolved_media_originals_dir(base_dir)
        self.renders_dir = config.resolved_renders_dir(base_dir)
        self.temp_dir = config.resolved_temp_dir(base_dir)
        self.brands_dir = config.resolved_brands_dir(base_dir)
        self.face_model_path = config.resolved_face_model_path(base_dir)
        self.media_repo = MediaRepository(db)
        self.tx_repo = TranscriptionRepository(db)
        self.det_repo = DetectionRepository(db)
        self.job_repo = JobRepository(db, default_max_retries=config.limits.default_max_retries)
        self.render_repo = RenderRepository(db)
        self.render_repo.seed_defaults()
        self.resources = resources or ResourceManager.from_config(config)
        self.disk_guard = DiskSpaceGuard.from_config(config, base_dir)
        self.ffmpeg = ffmpeg_engine or FFmpegEngine(
            ffmpeg_path=config.ffmpeg.ffmpeg_path,
            ffprobe_path=config.ffmpeg.ffprobe_path,
            resources=self.resources,
            disk_guard=self.disk_guard,
            exec_timeout_sec=config.ffmpeg.exec_timeout_sec,
            probe_timeout_sec=config.ffmpeg.probe_timeout_sec,
            max_output_bytes=config.ffmpeg.max_output_bytes,
        )
        self._face_detector = face_detector

    def render_candidate(
        self,
        candidate_id: str,
        *,
        brand_id: str = "apex_horizon",
        export_profile_id: str | None = None,
        layout_request: LayoutRequest | None = None,
        encoder: VideoEncoderChoice | None = None,
        is_preview: bool = False,
        existing_job_id: str | None = None,
        on_progress: Callable[[str, float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> RenderJobResult:
        cand = self.det_repo.get_candidate(candidate_id)
        if cand is None:
            raise KeyError(f"Candidate not found: {candidate_id}")
        run = self.det_repo.get_run(cand["detection_run_id"])
        return self.render_interval(
            media_asset_id=cand["media_asset_id"],
            start_sec=float(cand["start_sec"]),
            end_sec=float(cand["end_sec"]),
            candidate_id=cand["id"],
            detection_run_id=cand["detection_run_id"],
            transcript_id=run.transcript_id if run else None,
            audio_stream_index=run.audio_stream_index if run else None,
            brand_id=brand_id,
            export_profile_id=export_profile_id,
            layout_request=layout_request,
            encoder=encoder,
            is_preview=is_preview,
            existing_job_id=existing_job_id,
            on_progress=on_progress,
            cancel_event=cancel_event,
        )

    def render_batch(
        self,
        detection_run_id: str,
        *,
        brand_id: str = "apex_horizon",
        export_profile_id: str | None = None,
        layout_request: LayoutRequest | None = None,
        encoder: VideoEncoderChoice | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[RenderJobResult]:
        cands = self.det_repo.list_candidates(detection_run_id, limit=200)
        results: list[RenderJobResult] = []
        for cand in cands:
            if cancel_event is not None and cancel_event.is_set():
                break
            results.append(
                self.render_candidate(
                    cand["id"],
                    brand_id=brand_id,
                    export_profile_id=export_profile_id,
                    layout_request=layout_request,
                    encoder=encoder,
                    cancel_event=cancel_event,
                )
            )
        return results

    def render_interval(
        self,
        *,
        media_asset_id: str,
        start_sec: float,
        end_sec: float,
        candidate_id: str | None = None,
        detection_run_id: str | None = None,
        transcript_id: str | None = None,
        audio_stream_index: int | None = None,
        brand_id: str = "apex_horizon",
        brand_version: int | None = None,
        export_profile_id: str | None = None,
        export_profile_version: int | None = None,
        layout_request: LayoutRequest | None = None,
        encoder: VideoEncoderChoice | None = None,
        enable_captions: bool | None = None,
        enable_face_tracking: bool | None = None,
        fade_in_sec: float = 0.0,
        fade_out_sec: float = 0.0,
        is_preview: bool = False,
        existing_spec_id: str | None = None,
        existing_job_id: str | None = None,
        caption_overrides: dict[str, str] | None = None,
        hidden_word_ids: set[str] | None = None,
        words_per_group_override: int | None = None,
        profanity_masking_override: bool | None = None,
        caption_font_size_override: int | None = None,
        caption_primary_color_override: str | None = None,
        caption_highlight_color_override: str | None = None,
        edl: EditDecisionList | None = None,
        template_id: str | None = None,
        selection_strategy: SelectionStrategy | None = None,
        manual_track_index: int | None = None,
        on_progress: Callable[[str, float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> RenderJobResult:
        started = time.monotonic()
        dur = float(end_sec) - float(start_sec)
        if dur <= 0.1 or start_sec < 0.0:
            raise ValueError(f"Invalid render interval: [{start_sec}, {end_sec}].")

        # Resolve optional Phase 13 template + brand kit override without hardcoding fictional brands inside templates.
        eff_template_id = (edl.template_id if edl is not None else template_id) or None
        template = get_template(eff_template_id) if eff_template_id else None
        eff_brand_id = (
            (edl.branding.brand_id if (edl is not None and edl.branding.brand_id) else brand_id)
            if (brand_id or (edl is not None and edl.branding.brand_id))
            else "apex_horizon"
        )
        eff_brand_ver = edl.branding.brand_version if (edl is not None and edl.branding.brand_version is not None) else brand_version
        brand_row = self.render_repo.get_brand_profile(eff_brand_id, eff_brand_ver)
        if brand_row is None:
            raise KeyError(f"Brand profile not found: {eff_brand_id}")
        brand = BrandProfileSchema.model_validate(brand_row["profile"])
        appearance = (
            apply_brand_override_to_template(template, brand if (edl is None or edl.branding.brand_id) else None, edl.branding if edl else None)
            if template is not None
            else None
        )

        exp_id = (
            export_profile_id
            or (edl.export_profile_id if edl is not None else None)
            or (appearance.export_profile if appearance is not None else None)
            or brand.default_export_profile
            or self.config.render.default_export_profile
        ).strip()
        exp_row = self.render_repo.get_export_profile(exp_id, export_profile_version)
        if exp_row is None:
            raise KeyError(f"Export profile not found: {exp_id}")
        export_profile = ExportProfileSchema.model_validate(exp_row["profile"])

        if layout_request is not None:
            eff_layout_req = layout_request
        elif edl is not None:
            f = edl.framing
            eff_layout_req = LayoutRequest(
                mode=f.layout_mode,
                split_ratio=f.split_ratio,
                manual_crop=NormalizedRect(f.manual_crop.x, f.manual_crop.y, f.manual_crop.w, f.manual_crop.h) if f.manual_crop else None,
                facecam_roi=NormalizedRect(f.facecam_roi.x, f.facecam_roi.y, f.facecam_roi.w, f.facecam_roi.h) if f.facecam_roi else None,
                gameplay_roi=NormalizedRect(f.gameplay_roi.x, f.gameplay_roi.y, f.gameplay_roi.w, f.gameplay_roi.h) if f.gameplay_roi else None,
                manual_keyframes=tuple(
                    CropKeyframe(k.timestamp_sec, NormalizedRect(k.crop.x, k.crop.y, k.crop.w, k.crop.h))
                    for k in f.crop_keyframes
                ),
                exclusion_regions=tuple(
                    NormalizedRect(r.x, r.y, r.w, r.h) for r in f.exclusion_regions
                ),
                background_blur_sigma=f.blur_sigma,
                blur_dim_brightness=f.blur_dim_brightness,
                border_px=f.border_px,
                multi_face_split=f.multi_face_split,
            )
        else:
            eff_layout_req = LayoutRequest(mode=brand.default_layout)

        eff_encoder: VideoEncoderChoice = encoder or self.config.render.encoder
        use_captions = (
            bool(edl.captions.enabled)
            if (edl is not None and enable_captions is None)
            else (self.config.captions.enabled if enable_captions is None else bool(enable_captions))
        )
        use_face = (
            self.config.face.enabled
            and (
                eff_layout_req.mode in {"portrait_fill", "speaker_focus"}
                or eff_layout_req.multi_face_split
            )
            if enable_face_tracking is None
            else bool(enable_face_tracking)
        )
        eff_strategy: SelectionStrategy = (
            selection_strategy
            or (edl.framing.selection_strategy if edl is not None else self.config.face.selection_strategy)
        )
        eff_manual_idx = manual_track_index
        if eff_manual_idx is None and edl is not None:
            eff_manual_idx = (
                edl.framing.manual_track_index
                if edl.framing.manual_track_index is not None
                else track_label_to_index(edl.framing.manual_track_label)
            )
        if eff_manual_idx is not None and eff_strategy != "manual_track":
            eff_strategy = "manual_track"

        def _report(stage: str, pct: float) -> None:
            if on_progress is not None:
                on_progress(stage, pct)

        if existing_job_id:
            job = self.job_repo.get_job(existing_job_id)
            if job is None:
                raise KeyError(f"Job not found: {existing_job_id}")
        else:
            job, _ = self.job_repo.create_job(
                "render",
                media_asset_id=media_asset_id,
                metadata={
                    "candidate_id": candidate_id,
                    "brand": f"{brand.brand_id}@v{brand.version}",
                    "export_profile": f"{export_profile.profile_id}@v{export_profile.version}",
                    "layout": eff_layout_req.mode,
                    "is_preview": is_preview,
                },
            )

        ass_path: Path | None = None
        part_mp4: Path | None = None
        rev_id: str | None = None
        try:
            job = self.job_repo.transition(job.id, JobStatus.VALIDATING, event_type="render_validating", progress=5.0)
            asset = self.media_repo.get_by_id(media_asset_id)
            if asset is None:
                raise ValueError(f"Media asset not found: {media_asset_id}")
            media_path = ensure_safe_contained_path(
                self.data_dir / asset.managed_rel_path,
                self.originals_dir,
                label="managed media",
            )
            src_w = int(asset.width or 0)
            src_h = int(asset.height or 0)
            if src_w < 16 or src_h < 16:
                raise ValueError("Source media dimensions are invalid.")

            # Validate brand logo safely (if configured & watermark enabled).
            apply_wm = edl.branding.apply_watermark if edl is not None else True
            logo_path = resolve_brand_logo_path(brand, self.brands_dir) if apply_wm else None
            logo_expected = bool(brand.logo_rel_path) and apply_wm

            # Validate optional explicit local ambience audio file safely (never auto-inserted!).
            ambience_path: Path | None = None
            if edl is not None and edl.audio.ambience_rel_path:
                cand_amb = ensure_safe_contained_path(
                    self.brands_dir / edl.audio.ambience_rel_path,
                    self.brands_dir,
                    label="ambience audio",
                )
                if cand_amb.is_file() and cand_amb.suffix.lower() in {".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac"}:
                    ambience_path = cand_amb
                else:
                    raise ValueError(f"Configured ambience audio not found or unsupported: {edl.audio.ambience_rel_path}")

            # Resolve output dimensions (half-size preview keeps 9:16 crisp & fast).
            out_w = (export_profile.width // 2 // 2 * 2) if is_preview else export_profile.width
            out_h = (export_profile.height // 2 // 2 * 2) if is_preview else export_profile.height
            base_audio_profile = appearance.audio_profile if appearance is not None else brand.default_audio_profile
            target_lufs, true_peak = resolve_audio_targets(
                base_audio_profile,
                self.config.render.target_lufs,
                self.config.render.true_peak_dbtp,
            )
            if edl is not None and edl.audio.target_lufs is not None:
                target_lufs = float(edl.audio.target_lufs)
            if edl is not None and edl.audio.true_peak_dbtp is not None:
                true_peak = float(edl.audio.true_peak_dbtp)

            edl_ver = edl.edl_version if edl is not None else "1.0"
            edl_json_str = edl.model_dump_json() if edl is not None else "{}"
            spec_dict = {
                "media_sha256": asset.sha256,
                "start_sec": round(start_sec, 4),
                "end_sec": round(end_sec, 4),
                "brand_id": brand.brand_id,
                "brand_version": brand.version,
                "brand_sha256": brand.sha256(),
                "template_id": template.template_id if template else None,
                "export_profile": export_profile.model_dump(),
                "layout_mode": eff_layout_req.mode,
                "target_lufs": target_lufs,
                "true_peak_dbtp": true_peak,
                "is_preview": is_preview,
                "edl_sha256": edl.sha256() if edl is not None else None,
            }
            spec_fp = hashlib.sha256(json.dumps(spec_dict, sort_keys=True).encode("utf-8")).hexdigest()[:24]

            job = self.job_repo.transition(job.id, JobStatus.READY, event_type="render_ready", progress=10.0, media_asset_id=asset.id)
            job = self.job_repo.transition(job.id, JobStatus.RUNNING, event_type="render_running", progress=15.0)
            spec_id, rev_id, rev_num = self.render_repo.create_spec_and_revision(
                spec_id=existing_spec_id,
                media_asset_id=asset.id,
                candidate_id=candidate_id,
                detection_run_id=detection_run_id,
                transcript_id=transcript_id,
                brand_profile_id=brand.brand_id,
                brand_profile_version=brand.version,
                export_profile_id=export_profile.profile_id,
                export_profile_version=export_profile.version,
                layout_mode=eff_layout_req.mode,
                start_sec=start_sec,
                end_sec=end_sec,
                spec_dict=spec_dict,
                spec_fingerprint=spec_fp,
                job_id=job.id,
                is_preview=is_preview,
                render_engine_version=self.config.app.version,
                edl_version=edl_ver,
                edl_json=edl_json_str,
            )

            # Check disk headroom before any heavy work.
            self.disk_guard.ensure_writable(required_bytes=50_000_000)

            # 1. Optional YuNet ONNX CPU face detection + scene cuts (never runs concurrently with Whisper!).
            track_plan = None
            tracks: list[FaceTrack] = []
            tracks_summary: list[dict[str, object]] = []
            face_review_req = False
            face_run_id: str | None = None
            if use_face and self.face_model_path.is_file():
                _report("face_tracking", 22.0)
                det = self._face_detector or YuNetFaceDetector(self.face_model_path)
                analysis = analyze_video_faces_and_scenes(
                    media_path,
                    detector=det,
                    start_sec=start_sec,
                    end_sec=end_sec,
                    sample_fps=self.config.face.sample_fps,
                    max_sampled_frames=self.config.face.max_sampled_frames,
                    conf_threshold=self.config.face.confidence_threshold,
                    nms_threshold=self.config.face.nms_threshold,
                    scene_cut_threshold=self.config.face.scene_cut_threshold,
                    cancel_event=cancel_event,
                )
                tracks = build_face_tracks(analysis.detections, scene_cuts=analysis.scene_cuts)
                tracks_summary = summarize_face_tracks(tracks, dur)
                face_run_id = self.render_repo.save_face_analysis(
                    media_asset_id=asset.id,
                    start_sec=start_sec,
                    end_sec=end_sec,
                    model_name=YUNET_MODEL_NAME,
                    model_revision=YUNET_COMMIT,
                    analysis=analysis,
                    tracks=tracks,
                )
                track_plan = stabilize_crop_track(
                    duration_sec=dur,
                    tracks=tracks,
                    strategy=eff_strategy,
                    manual_track_index=eff_manual_idx,
                    scene_cuts=analysis.scene_cuts,
                    min_track_confidence=self.config.face.min_track_confidence,
                    smoothing_alpha=self.config.face.smoothing_alpha,
                    dead_zone_ratio=self.config.face.dead_zone_ratio,
                    max_speed_norm_per_sec=self.config.face.max_speed_norm_per_sec,
                    hold_loss_sec=self.config.face.hold_loss_sec,
                )
                face_review_req = track_plan.review_required

            # 2. Composition / layout plan + bounded smart zoom trajectory
            layout = build_layout_plan(
                eff_layout_req,
                src_width=src_w,
                src_height=src_h,
                out_width=out_w,
                out_height=out_h,
                track_plan=track_plan,
                face_tracks=tracks,
            )
            gc_ref = layout.gameplay_crop
            max_safe_zoom = compute_max_safe_zoom(
                src_width=src_w,
                src_height=src_h,
                crop_width=gc_ref.w if gc_ref else src_w,
                crop_height=gc_ref.h if gc_ref else src_h,
                out_width=out_w,
                out_height=out_h,
                requested_max=edl.framing.max_zoom_factor if edl is not None else 1.25,
                prevent_upscale=edl.framing.prevent_excessive_upscale if edl is not None else True,
            )
            zoom_kfs = list(edl.framing.zoom_keyframes) if edl is not None else []
            if not zoom_kfs and edl is not None and edl.framing.auto_zoom_enabled:
                zoom_kfs = suggest_zoom_keyframes(duration_sec=dur, enabled=True, max_zoom=min(1.18, max_safe_zoom))
            zoom_pts = build_zoom_points(
                duration_sec=dur,
                zoom_keyframes=zoom_kfs,
                max_safe_zoom=max_safe_zoom,
                intro_zoom_in_sec=edl.transitions.intro_duration_sec if (edl is not None and edl.transitions.intro_transition == "zoom_in") else 0.0,
                outro_zoom_out_sec=edl.transitions.outro_duration_sec if (edl is not None and edl.transitions.outro_transition == "zoom_out") else 0.0,
            )
            layout = replace(layout, zoom_points=zoom_pts, max_safe_zoom=max_safe_zoom)

            # 3. Motion graphics plan + animated ASS captions (+ face-box obstruction check)
            motion_plan = build_motion_plan(
                overlays=edl.motion_overlays if edl is not None else (),
                duration_sec=dur,
                out_width=out_w,
                out_height=out_h,
                latin_font=appearance.latin_font if appearance else brand.caption_font,
                default_accent_hex=appearance.highlight_color if appearance else brand.highlight_color,
            )
            face_boxes_canvas = project_face_boxes_to_canvas(
                tracks,
                src_width=src_w,
                src_height=src_h,
                gameplay_crop=layout.gameplay_crop,
                out_width=out_w,
                out_height=out_h,
                layout_mode=layout.mode,
            )
            protected_tuples = tuple(
                (r.x, r.y, r.w, r.h) for r in eff_layout_req.exclusion_regions
            )
            eff_wm_tag = (appearance.watermark_tag if appearance else brand.brand_tag) if apply_wm else ""
            wm_pad = edl.branding.watermark_top_pad_px if edl is not None else 56

            caption_res: CaptionBuildResult | None = None
            ass_path: Path | None = None
            has_ass_content = False
            if (use_captions and transcript_id) or motion_plan.ass_events:
                _report("building_captions", 36.0)
                cap_inputs: list[CaptionWordInput] = []
                if use_captions and transcript_id:
                    raw_words = self.tx_repo.get_words(transcript_id, limit=2000)
                    ov_map = caption_overrides or {}
                    hidden_set = hidden_word_ids or set()
                    cap_inputs = [
                        CaptionWordInput(
                            text=str(w["text"]),
                            start_sec=w["start_sec"],
                            end_sec=w["end_sec"],
                            display_override=ov_map.get(str(w["id"])),
                        )
                        for w in raw_words
                        if str(w["id"]) not in hidden_set
                    ]
                if edl is not None:
                    style, eff_wpg = resolve_caption_style(
                        cfg=edl.captions,
                        caption_section=self.config.captions,
                        latin_font=appearance.latin_font if appearance else brand.caption_font,
                        devanagari_font=appearance.devanagari_font if appearance else brand.caption_devanagari_font,
                        base_primary_hex=appearance.primary_color if appearance else brand.primary_color,
                        base_highlight_hex=appearance.highlight_color if appearance else brand.highlight_color,
                        base_outline_hex=appearance.outline_color if appearance else brand.stroke_color,
                        brand_tag_margin_top_px=wm_pad,
                        is_preview=is_preview,
                    )
                    if words_per_group_override is not None:
                        eff_wpg = max(1, min(8, int(words_per_group_override)))
                    eff_mask = (
                        bool(profanity_masking_override)
                        if profanity_masking_override is not None
                        else (
                            bool(edl.captions.profanity_masking)
                            if edl.captions.profanity_masking is not None
                            else (brand.profanity_masking or self.config.captions.profanity_masking)
                        )
                    )
                else:
                    eff_wpg = words_per_group_override if words_per_group_override is not None else brand.words_per_group
                    eff_mask = (
                        bool(profanity_masking_override)
                        if profanity_masking_override is not None
                        else (brand.profanity_masking or self.config.captions.profanity_masking)
                    )
                    base_fs = (
                        int(caption_font_size_override)
                        if caption_font_size_override is not None
                        else brand.caption_font_size
                    )
                    style = CaptionStyle(
                        latin_font=brand.caption_font,
                        devanagari_font=brand.caption_devanagari_font,
                        font_size=max(32, base_fs // 2) if is_preview else base_fs,
                        bold=brand.caption_bold,
                        primary_color_hex=caption_primary_color_override or brand.primary_color,
                        highlight_color_hex=caption_highlight_color_override or brand.highlight_color,
                        outline_color_hex=brand.stroke_color,
                        outline_width=brand.stroke_width,
                        shadow_depth=brand.shadow_depth,
                        margin_l=self.config.captions.safe_margin_x_px,
                        margin_r=self.config.captions.safe_margin_x_px,
                        margin_v=(self.config.captions.safe_margin_bottom_px // 2) if is_preview else self.config.captions.safe_margin_bottom_px,
                        brand_tag_margin_top_px=wm_pad,
                    )
                cap_cfg = self.config.captions.model_copy(
                    update={
                        "words_per_group": max(1, min(8, int(eff_wpg))),
                        "profanity_masking": eff_mask,
                    }
                )
                self.temp_dir.mkdir(parents=True, exist_ok=True)
                ass_path = self.temp_dir / f"caps_{rev_id}.ass"
                caption_res = build_ass_captions(
                    words=cap_inputs,
                    clip_start_sec=start_sec,
                    clip_end_sec=end_sec,
                    out_width=out_w,
                    out_height=out_h,
                    output_ass_path=ass_path,
                    style=style,
                    caption_cfg=cap_cfg,
                    protected_regions_norm=protected_tuples,
                    face_boxes_norm=face_boxes_canvas,
                    brand_tag=eff_wm_tag,
                    extra_ass_styles=motion_plan.ass_styles,
                    extra_ass_events=motion_plan.ass_events,
                )
                has_ass_content = caption_res.event_count > 0

            # 4. Audio loudness pass 1 + voice polish filter chain
            has_audio = asset.audio_stream_count > 0
            audio_filter: str | None = None
            loudness_action = "no_audio"
            eff_fade_in = float(edl.audio.fade_in_sec) if (edl is not None and edl.audio.fade_in_sec > 0) else float(fade_in_sec)
            eff_fade_out = float(edl.audio.fade_out_sec) if (edl is not None and edl.audio.fade_out_sec > 0) else float(fade_out_sec)
            if has_audio:
                _report("measuring_audio", 44.0)
                meas = measure_loudness(
                    ffmpeg_path=self.config.ffmpeg.ffmpeg_path,
                    media_path=media_path,
                    start_sec=start_sec,
                    duration_sec=dur,
                    audio_stream_index=audio_stream_index,
                    target_lufs=target_lufs,
                    true_peak_dbtp=true_peak,
                )
                audio_filter, loudness_action = build_audio_filter_chain(
                    measurement=meas,
                    sample_rate=export_profile.audio_sample_rate,
                    target_lufs=target_lufs,
                    true_peak_dbtp=true_peak,
                    duration_sec=dur,
                    fade_in_sec=eff_fade_in,
                    fade_out_sec=eff_fade_out,
                    gain_db=edl.audio.gain_db if edl is not None else 0.0,
                    voice_emphasis=edl.audio.voice_emphasis if edl is not None else False,
                    silence_mode=edl.audio.silence_mode if edl is not None else "preserve",
                    normalize_loudness=edl.audio.normalize_loudness if edl is not None else True,
                )

            # 5. Execute FFmpeg render under ComputeLease("transcode") with atomic .part promote
            selected_enc, fallback_used = self.ffmpeg.select_encoder(eff_encoder)
            out_dir = self.renders_dir / spec_id
            out_dir.mkdir(parents=True, exist_ok=True)
            tag = "preview" if is_preview else "render"
            final_mp4 = out_dir / f"rev_{rev_num:03d}_{tag}.mp4"
            part_mp4 = out_dir / f"rev_{rev_num:03d}_{tag}.mp4.part"

            fc = build_video_filter_complex(
                layout=layout,
                ass_path=caption_res.ass_path if (caption_res and has_ass_content) else None,
                logo_input_index=1 if logo_path is not None else None,
                logo_placement=brand.logo_placement,
                logo_scale_ratio=brand.logo_scale_ratio,
                logo_pad_px=wm_pad,
                fade_in_sec=eff_fade_in,
                fade_out_sec=eff_fade_out,
                intro_transition=edl.transitions.intro_transition if edl is not None else "hard_cut",
                intro_duration_sec=edl.transitions.intro_duration_sec if edl is not None else 0.0,
                outro_transition=edl.transitions.outro_transition if edl is not None else "hard_cut",
                outro_duration_sec=edl.transitions.outro_duration_sec if edl is not None else 0.0,
                emphasis_freezes=edl.transitions.emphasis_freezes if edl is not None else (),
                progress_bars=motion_plan.ffmpeg_progress_bars,
                duration_sec=dur,
                target_fps=export_profile.fps,
            )
            cmd = build_render_argv(
                ffmpeg_path=self.config.ffmpeg.ffmpeg_path,
                input_path=media_path,
                output_part_path=part_mp4,
                start_sec=start_sec,
                duration_sec=dur,
                filter_complex=fc,
                audio_filter=audio_filter,
                has_audio=has_audio,
                audio_stream_index=audio_stream_index,
                encoder=selected_enc,
                export_profile=export_profile,
                nvenc_preset=self.config.render.nvenc_preset,
                x264_preset=self.config.render.x264_preset,
                logo_path=logo_path,
                music_path=ambience_path,
                music_volume=edl.audio.ambience_volume if edl is not None else 0.08,
                is_preview=is_preview,
            )

            _report("rendering_video", 52.0)
            run_res = self.ffmpeg._execute(
                cmd=cmd,
                part_path=part_mp4,
                final_path=final_mp4,
                encoder_used=selected_enc,
                fallback_used=fallback_used,
                expected_duration_sec=dur,
                verify_output=True,
                on_progress=lambda p: self.job_repo.update_progress(job.id, 52.0 + p * 0.36),
                cancel_event=cancel_event,
                timeout_sec=self.config.ffmpeg.exec_timeout_sec,
                required_bytes=50_000_000,
            )
            if run_res.cancelled:
                raise OperationCancelledError(run_res.error_message or "Render cancelled.")
            if not run_res.ok or run_res.output_path is None:
                raise RuntimeError(run_res.error_message or run_res.error_code or "FFmpeg render failed.")

            # 6. Automated technical & visual QA report + optional contact sheet
            _report("verifying_qa", 90.0)
            qa = verify_rendered_output(
                ffmpeg_path=self.config.ffmpeg.ffmpeg_path,
                ffprobe_path=self.config.ffmpeg.ffprobe_path,
                output_path=final_mp4,
                expected_width=out_w,
                expected_height=out_h,
                expected_fps=export_profile.fps,
                expected_duration_sec=dur,
                expect_audio=has_audio,
                target_lufs=target_lufs,
                loudness_tolerance_lu=self.config.render.loudness_tolerance_lu,
                duration_tolerance_sec=self.config.render.duration_tolerance_sec,
                max_output_bytes=self.config.render.max_output_bytes,
                layout=layout,
                caption_result=caption_res,
                brand_logo_expected=logo_expected,
                brand_logo_resolved=logo_path is not None,
                face_review_required=face_review_req,
                template_id=template.template_id if template else None,
                brand_id=brand.brand_id,
                motion_overlay_count=motion_plan.overlay_count,
                expected_codec=export_profile.video_codec,
            )

            cs_path: Path | None = None
            cs_rel: str | None = None
            if self.config.render.generate_contact_sheet:
                cs_cand = out_dir / f"rev_{rev_num:03d}_contact.png"
                if generate_contact_sheet(
                    ffmpeg_path=self.config.ffmpeg.ffmpeg_path,
                    video_path=final_mp4,
                    output_png_path=cs_cand,
                    duration_sec=dur,
                ):
                    cs_path = cs_cand
                    cs_rel = cs_cand.relative_to(self.data_dir).as_posix()

            out_rel = final_mp4.relative_to(self.data_dir).as_posix()
            elapsed = round(time.monotonic() - started, 4)
            manifest = {
                "spec_fingerprint": spec_fp,
                "edl_version": edl_ver,
                "edl_sha256": edl.sha256() if edl is not None else None,
                "template_id": template.template_id if template else None,
                "layout": layout.to_dict(),
                "face_analysis_run_id": face_run_id,
                "face_tracks": tracks_summary,
                "selected_track_index": track_plan.selected_track_index if track_plan else None,
                "motion": motion_plan.to_dict(),
                "zoom_point_count": len(zoom_pts),
                "max_safe_zoom": max_safe_zoom,
                "captions": caption_res.to_dict() if caption_res else None,
                "brand_profile_sha256": brand.sha256(),
                "export_profile": export_profile.model_dump(),
                "encoder_used": selected_enc,
                "fallback_used": fallback_used,
                "loudness_action": loudness_action,
            }
            rev_status = (
                "failed"
                if qa.overall_status == QAStatus.FAILED
                else ("review_required" if qa.overall_status == QAStatus.REVIEW_REQUIRED else "completed")
            )
            self.render_repo.finish_revision(
                revision_id=rev_id,
                status=rev_status,
                output_rel_path=out_rel,
                contact_sheet_rel_path=cs_rel,
                output_size_bytes=run_res.output_size_bytes,
                encoder_used=selected_enc,
                fallback_used=fallback_used,
                measured_lufs=qa.measured_lufs,
                measured_true_peak=qa.measured_true_peak,
                loudness_action=loudness_action,
                processing_duration_sec=elapsed,
                manifest=manifest,
                qa_report=qa,
            )
            job = self.job_repo.transition(
                job.id,
                JobStatus.COMPLETED if qa.overall_status != QAStatus.FAILED else JobStatus.FAILED,
                event_type="render_completed" if qa.overall_status != QAStatus.FAILED else "render_qa_failed",
                progress=100.0,
                media_asset_id=asset.id,
                metadata={"revision_id": rev_id, "qa_status": qa.overall_status.value, "encoder": selected_enc},
            )
            _report("completed", 100.0)
            return RenderJobResult(
                render_spec_id=spec_id,
                revision_id=rev_id,
                revision_number=rev_num,
                job=job,
                output_path=final_mp4,
                contact_sheet_path=cs_path,
                encoder_used=selected_enc,
                fallback_used=fallback_used,
                qa_report=qa,
            )
        except OperationCancelledError as exc:
            if rev_id is not None:
                self.render_repo.finish_revision(
                    revision_id=rev_id, status="cancelled", output_rel_path=None, contact_sheet_rel_path=None,
                    output_size_bytes=0, encoder_used="", fallback_used=False,
                    measured_lufs=None, measured_true_peak=None, loudness_action="",
                    processing_duration_sec=time.monotonic() - started, manifest={}, qa_report=None,
                    error_code="cancelled", error_message=str(exc),
                )
            self.job_repo.transition(job.id, JobStatus.CANCELLED, event_type="render_cancelled", error_code="cancelled", error_message=str(exc))
            raise
        except Exception as exc:
            if rev_id is not None:
                self.render_repo.finish_revision(
                    revision_id=rev_id, status="failed", output_rel_path=None, contact_sheet_rel_path=None,
                    output_size_bytes=0, encoder_used="", fallback_used=False,
                    measured_lufs=None, measured_true_peak=None, loudness_action="",
                    processing_duration_sec=time.monotonic() - started, manifest={}, qa_report=None,
                    error_code=type(exc).__name__, error_message=str(exc),
                )
            self.job_repo.transition(job.id, JobStatus.FAILED, event_type="render_failed", error_code=type(exc).__name__, error_message=str(exc))
            raise
        finally:
            if ass_path is not None:
                try:
                    ass_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if part_mp4 is not None and part_mp4.exists():
                try:
                    part_mp4.unlink(missing_ok=True)
                except OSError:
                    pass
