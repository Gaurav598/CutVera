"""Unit tests for Phase 5 YuNet provenance, tracking, 6 layouts, captions, brands & audio."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from app.config import CaptionSection
from app.rendering.audio import LoudnessMeasurement, build_audio_filter_chain
from app.rendering.captions import (
    CaptionStyle,
    CaptionWordInput,
    build_ass_captions,
    escape_ass_text,
    mask_profanity,
    validate_font_allowlist,
)
from app.rendering.face_detector import (
    YUNET_SHA256,
    FaceDetection,
    FaceDetectionError,
    YuNetFaceDetector,
)
from app.rendering.ffmpeg_builder import build_dynamic_crop_expr, build_video_filter_complex
from app.rendering.layouts import CropKeyframe, LayoutRequest, NormalizedRect, build_layout_plan
from app.rendering.profiles import (
    DEFAULT_EXAMPLE_BRANDS,
    DEFAULT_EXPORT_PROFILES,
    BrandProfileSchema,
    resolve_brand_logo_path,
)
from app.rendering.repository import RenderRepository
from app.rendering.tracking import build_face_tracks, select_track, stabilize_crop_track
from app.storage.database import Database


def _det(t: float, x_n: float, y_n: float, w_n: float, h_n: float, conf: float = 0.9) -> FaceDetection:
    return FaceDetection(
        timestamp_sec=t, x=x_n * 1920, y=y_n * 1080, w=w_n * 1920, h=h_n * 1080,
        x_norm=x_n, y_norm=y_n, w_norm=w_n, h_norm=h_n, confidence=conf,
        landmarks=(), source_width=1920, source_height=1080,
    )


def test_yunet_checksum_fail_closed_and_inference(tmp_path: Path) -> None:
    model_path = Path(__file__).resolve().parent.parent / "data" / "models" / "face" / "face_detection_yunet_2023mar.onnx"
    if not model_path.is_file():
        pytest.skip("YuNet ONNX not present on disk")
    with pytest.raises(FaceDetectionError, match="SHA-256"):
        YuNetFaceDetector(model_path, expected_sha256="0" * 64)
    det = YuNetFaceDetector(model_path, expected_sha256=YUNET_SHA256)
    blank = np.zeros((360, 640, 3), dtype=np.uint8)
    assert det.detect_bgr_array(blank, conf_threshold=0.6) == []


def test_tracking_selection_scene_cut_reset_smoothing_and_loss_fallback() -> None:
    # No faces -> safe fallback + review_required
    empty_plan = stabilize_crop_track(duration_sec=5.0, tracks=[], strategy="largest_face")
    assert empty_plan.selected_track_index is None
    assert empty_plan.review_required is True
    assert empty_plan.coverage_ratio == 0.0

    # Two simultaneous faces: left small near center, right large near edge
    dets = [
        _det(0.0, 0.45, 0.3, 0.08, 0.14, 0.92),
        _det(0.0, 0.72, 0.2, 0.18, 0.32, 0.95),
        _det(0.5, 0.46, 0.3, 0.08, 0.14, 0.93),
        _det(0.5, 0.73, 0.2, 0.18, 0.32, 0.94),
        # Scene cut at 2.0s jumps face to left side
        _det(2.5, 0.12, 0.25, 0.18, 0.32, 0.95),
    ]
    tracks = build_face_tracks(dets, scene_cuts=[2.0])
    assert len(tracks) == 3  # cut broke track cleanly!
    largest = select_track(tracks, strategy="largest_face")
    centered = select_track(tracks, strategy="center_weighted")
    manual = select_track(tracks, strategy="manual_track", manual_track_index=tracks[0].track_index)
    full = select_track(tracks, strategy="keep_full_scene")
    assert largest is not None and largest.mean_area_norm > 0.05
    assert centered is not None and centered.center_distance_norm < largest.center_distance_norm
    assert manual is not None
    assert full is None

    # Tracking loss -> hold briefly then fallback
    short_dets = [_det(0.0, 0.2, 0.2, 0.15, 0.25, 0.9), _det(0.5, 0.21, 0.2, 0.15, 0.25, 0.9)]
    loss_tracks = build_face_tracks(short_dets)
    loss_plan = stabilize_crop_track(duration_sec=5.0, tracks=loss_tracks, hold_loss_sec=1.0, step_sec=0.5)
    assert any(p.reason == "hold_previous_crop" for p in loss_plan.points)
    assert any(p.reason == "fallback_center" for p in loss_plan.points)
    assert loss_plan.review_required is True


def test_all_six_layouts_facecam_exclusion_and_manual_keyframes() -> None:
    # 1. portrait_fit
    fit = build_layout_plan(LayoutRequest(mode="portrait_fit"), src_width=1920, src_height=1080, out_width=1080, out_height=1920)
    assert fit.mode == "portrait_fit" and fit.degraded_to_fit is False
    # 2. portrait_fill with exclusion region
    fill = build_layout_plan(
        LayoutRequest(mode="portrait_fill", exclusion_regions=(NormalizedRect(0.75, 0.65, 0.24, 0.34),)),
        src_width=1920, src_height=1080, out_width=1080, out_height=1920,
    )
    assert fill.gameplay_crop is not None and fill.gameplay_crop.inside(1920, 1080)
    # 3. stacked_split with explicit facecam ROI avoids facecam overlap
    split = build_layout_plan(
        LayoutRequest(mode="stacked_split", split_ratio=0.62, facecam_roi=NormalizedRect(0.75, 0.65, 0.24, 0.34)),
        src_width=1920, src_height=1080, out_width=1080, out_height=1920,
    )
    assert split.mode == "stacked_split" and split.facecam_crop is not None and split.facecam_target is not None
    # Missing ROI degrades safely to portrait_fit + review_required
    degraded = build_layout_plan(LayoutRequest(mode="stacked_split"), src_width=1920, src_height=1080, out_width=1080, out_height=1920)
    assert degraded.degraded_to_fit is True and degraded.review_required is True
    # 4. gaming_facecam
    gf = build_layout_plan(
        LayoutRequest(mode="gaming_facecam", facecam_roi=NormalizedRect(0.75, 0.65, 0.24, 0.34)),
        src_width=1920, src_height=1080, out_width=1080, out_height=1920,
    )
    assert gf.mode == "gaming_facecam" and gf.facecam_target is not None
    # 5. speaker_focus without track degrades safely
    sf = build_layout_plan(LayoutRequest(mode="speaker_focus"), src_width=1920, src_height=1080, out_width=1080, out_height=1920)
    assert sf.degraded_to_fit is True and sf.review_required is True
    # 6. manual_crop + manual_keyframes
    mc = build_layout_plan(
        LayoutRequest(mode="manual_crop", manual_crop=NormalizedRect(0.2, 0.0, 0.5, 1.0)),
        src_width=1920, src_height=1080, out_width=1080, out_height=1920,
    )
    assert mc.gameplay_crop is not None and mc.gameplay_crop.inside(1920, 1080)
    kf = build_layout_plan(
        LayoutRequest(
            mode="portrait_fill",
            manual_keyframes=(
                CropKeyframe(0.0, NormalizedRect(0.0, 0.0, 0.32, 1.0)),
                CropKeyframe(4.0, NormalizedRect(0.5, 0.0, 0.32, 1.0)),
            ),
        ),
        src_width=1920, src_height=1080, out_width=1080, out_height=1920,
    )
    assert len(kf.crop_points) == 2
    x_expr, _ = build_dynamic_crop_expr(kf.crop_points, crop_w=608, src_w=1920, crop_h=1080, src_h=1080)
    assert "if(lt(t," in x_expr
    fc = build_video_filter_complex(layout=split, target_fps=30)
    assert "vstack=inputs=2" in fc


def test_captions_escaping_hindi_unicode_grouping_profanity_and_safe_area(tmp_path: Path) -> None:
    # ASS tag injection attempt neutralized completely.
    evil = escape_ass_text(r"{\pos(0,0)\fnComic}hello\Nworld")
    assert "{" not in evil and "}" not in evil and "\\" not in evil
    assert mask_profanity("This damn example is damn clean", ["damn"]) == "This d*** example is d*** clean"
    assert validate_font_allowlist([str(tmp_path)], tmp_path / "missing.ttf") is False

    ass_out = tmp_path / "hindi.ass"
    res = build_ass_captions(
        words=[
            CaptionWordInput("Bhai", 10.0, 10.4),
            CaptionWordInput("गाड़ी", 10.5, 11.0),
            CaptionWordInput("ठुक", 11.1, 11.5),
            CaptionWordInput("गई!", 11.6, 12.1),
            CaptionWordInput("orphan", None, None),  # Excluded, never fabricated!
        ],
        clip_start_sec=10.0,
        clip_end_sec=14.0,
        out_width=1080,
        out_height=1920,
        output_ass_path=ass_out,
        style=CaptionStyle(),
        caption_cfg=CaptionSection(words_per_group=3),
    )
    assert ass_out.is_file()
    content = ass_out.read_text(encoding="utf-8-sig")
    assert "Nirmala UI" in content
    assert "गाड़ी" in content
    assert res.uses_devanagari is True
    assert res.excluded_word_count == 1
    assert res.review_required is True
    assert res.safe_margin_ok is True
    assert res.max_event_end_sec <= 4.0


def test_brand_profiles_versioning_export_profiles_and_audio_silence_guard(
    initialized_db: Database, tmp_path: Path
) -> None:
    repo = RenderRepository(initialized_db)
    repo.seed_defaults()
    assert len(repo.list_brand_profiles()) == 2
    assert len(repo.list_export_profiles()) == 5
    assert "client_master" in DEFAULT_EXPORT_PROFILES

    # Traversal logo path rejected.
    with pytest.raises(ValidationError, match="safe relative path"):
        BrandProfileSchema(brand_id="bad_co", display_name="Bad", logo_rel_path="../secret.png")
    b = DEFAULT_EXAMPLE_BRANDS[0].model_copy(update={"version": 2, "display_name": "Apex v2"})
    repo.save_brand_profile(b)
    assert repo.get_brand_profile("apex_horizon", 1)["display_name"] == "Apex Horizon Studio (Example)"
    assert repo.get_brand_profile("apex_horizon", 2)["display_name"] == "Apex v2"
    assert resolve_brand_logo_path(b, tmp_path) is None

    # Near-silence skips aggressive amplification!
    silent = LoudnessMeasurement(-72.0, -50.0, 0.0, -70.0, 0.0, True, True)
    af_sil, act_sil = build_audio_filter_chain(measurement=silent)
    assert act_sil == "skipped_near_silence"
    assert "loudnorm" not in af_sil

    normal = LoudnessMeasurement(-20.0, -5.0, 6.0, -30.0, 0.5, False, True)
    af_norm, act_norm = build_audio_filter_chain(measurement=normal, fade_in_sec=0.2, fade_out_sec=0.3, duration_sec=10.0)
    assert act_norm == "two_pass_loudnorm_linear"
    assert "loudnorm=" in af_norm and "afade=" in af_norm
