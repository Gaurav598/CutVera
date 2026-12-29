"""Comprehensive Phase 13 tests: EDL, 7 caption styles, motion graphics, zoom, multi-face tracks, templates, audio polish, QA & API."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import AppConfig, CaptionSection
from app.rendering.audio import LoudnessMeasurement, build_audio_filter_chain
from app.rendering.captions import (
    CAPTION_STYLE_PRESETS,
    CaptionStyle,
    CaptionWordInput,
    build_ass_captions,
    escape_ass_text,
    resolve_caption_style,
)
from app.rendering.edl import (
    AudioPolishConfig,
    BrandingOverride,
    CaptionStyleConfig,
    EditDecisionList,
    EmphasisFreeze,
    FramingConfig,
    MotionOverlayElement,
    NormalizedRectModel,
    TransitionConfig,
    ZoomKeyframeModel,
    build_edl_from_legacy_draft,
    track_index_to_label,
    track_label_to_index,
)
from app.rendering.face_detector import FaceDetection
from app.rendering.ffmpeg_builder import build_video_filter_complex, build_zoompan_filter
from app.rendering.layouts import LayoutRequest, build_layout_plan
from app.rendering.motion import build_motion_plan
from app.rendering.profiles import DEFAULT_EXAMPLE_BRANDS, BrandProfileSchema
from app.rendering.qa import QAStatus, verify_rendered_output
from app.rendering.templates import (
    CONTENT_TEMPLATES,
    apply_brand_override_to_template,
    default_motion_overlays_for_template,
    get_template,
    list_templates,
)
from app.rendering.tracking import (
    apply_easing,
    build_face_tracks,
    build_zoom_points,
    compute_max_safe_zoom,
    project_face_boxes_to_canvas,
    select_track,
    stabilize_crop_track,
    suggest_zoom_keyframes,
    summarize_face_tracks,
)
from app.storage.database import SCHEMA_VERSION, Database


def _det(t: float, x: float, y: float, w: float, h: float, conf: float = 0.9) -> FaceDetection:
    return FaceDetection(
        timestamp_sec=t,
        x=x * 1920,
        y=y * 1080,
        w=w * 1920,
        h=h * 1080,
        x_norm=x,
        y_norm=y,
        w_norm=w,
        h_norm=h,
        confidence=conf,
        landmarks=(),
        source_width=1920,
        source_height=1080,
    )


def test_edl_strict_validation_and_sha256_stability() -> None:
    edl = EditDecisionList(
        template_id="podcast",
        source_media_id="media-1",
        clip_start_sec=10.0,
        clip_end_sec=40.0,
        framing=FramingConfig(layout_mode="portrait_fill", manual_track_label="Track B"),
        captions=CaptionStyleConfig(style_preset="podcast_interview", emphasis_keywords=["Morning", "morning", "dopamine"]),
        motion_overlays=[
            MotionOverlayElement(id="lt1", element_type="lower_third", text="Key Insight", subtitle="Intro", start_sec=0.5, end_sec=4.0)
        ],
    )
    assert edl.edl_version == "1.0"
    assert edl.captions.emphasis_keywords == ["Morning", "dopamine"]  # deduplicated case-insensitively
    assert edl.sha256() == EditDecisionList.model_validate(edl.model_dump(mode="json")).sha256()

    # Reject unknown keys, traversal ambience path, inverted clip bounds, or out-of-bounds rect.
    with pytest.raises(Exception):
        EditDecisionList.model_validate({"unknown_key": 1})
    with pytest.raises(Exception):
        AudioPolishConfig(ambience_rel_path="../secret.wav")
    with pytest.raises(Exception):
        EditDecisionList(clip_start_sec=20.0, clip_end_sec=10.0)
    with pytest.raises(Exception):
        NormalizedRectModel(x=0.8, y=0.0, w=0.5, h=1.0)


def test_templates_decoupled_from_example_brands() -> None:
    assert len(CONTENT_TEMPLATES) == 7
    expected = {"gaming", "podcast", "interview", "educational", "commentary", "reaction", "general_vertical"}
    assert set(CONTENT_TEMPLATES.keys()) == expected
    for tpl in list_templates():
        assert "apex_horizon" not in str(tpl).lower()
        assert "chaibyte" not in str(tpl).lower()

    podcast = get_template("podcast")
    neutral = apply_brand_override_to_template(podcast, None)
    assert neutral.brand_applied_id is None
    assert neutral.watermark_tag == ""

    brand = BrandProfileSchema(
        brand_id="client_alpha",
        display_name="Client Alpha",
        primary_color="#FAFAFA",
        highlight_color="#22C55E",
        brand_tag="@clientalpha",
    )
    # Apply brand colors/watermark only — keep template fonts untouched!
    partial = apply_brand_override_to_template(
        podcast, brand, BrandingOverride(brand_id="client_alpha", apply_colors=True, apply_fonts=False, apply_watermark=True)
    )
    assert partial.highlight_color == "#22C55E"
    assert partial.watermark_tag == "@clientalpha"
    assert partial.latin_font == podcast.latin_font
    assert partial.brand_applied_id == "client_alpha"
    # Unchanged example brands remain isolated
    assert DEFAULT_EXAMPLE_BRANDS[0].highlight_color != "#22C55E"
    assert len(default_motion_overlays_for_template(podcast)) == 1


def test_seven_caption_styles_hinglish_devanagari_keywords_and_safety(tmp_path: Path) -> None:
    assert set(CAPTION_STYLE_PRESETS.keys()) == {
        "clean_creator",
        "word_highlight",
        "gaming_emphasis",
        "podcast_interview",
        "educational",
        "minimal_editorial",
        "bold_shortform",
    }
    cap_cfg = CaptionSection(safe_margin_x_px=80, safe_margin_bottom_px=320)
    words = [
        CaptionWordInput("Subah", 0.0, 0.4, speaker_label="SPK_1"),
        CaptionWordInput("morning", 0.4, 0.9, speaker_label="SPK_1"),
        CaptionWordInput("नमस्ते", 0.9, 1.5, speaker_label="SPK_2"),
        CaptionWordInput("🔥", 1.5, 1.9, speaker_label="SPK_2"),
        CaptionWordInput("{\\pos(0,0)}inject", 1.9, 2.4, display_override="override_word"),
        CaptionWordInput("badtiming", None, None),
    ]
    for preset_id in CAPTION_STYLE_PRESETS:
        cfg = CaptionStyleConfig(
            style_preset=preset_id,  # type: ignore[arg-type]
            emphasis_keywords=["morning"],
            speaker_styles={"SPK_1": {"primary_color": "#FFFFFF", "highlight_color": "#38BDF8", "label_prefix": "Host"}},
            allow_emoji=True,
        )
        style, wpg = resolve_caption_style(
            cfg=cfg,
            caption_section=cap_cfg,
            latin_font="Arial",
            devanagari_font="Nirmala UI",
            base_primary_hex="#FFFFFF",
            base_highlight_hex="#FFD400",
            base_outline_hex="#000000",
            brand_tag_margin_top_px=56,
        )
        eff_cfg = cap_cfg.model_copy(update={"words_per_group": wpg})
        out_ass = tmp_path / f"{preset_id}.ass"
        res = build_ass_captions(
            words=words,
            clip_start_sec=0.0,
            clip_end_sec=3.0,
            out_width=1080,
            out_height=1920,
            output_ass_path=out_ass,
            style=style,
            caption_cfg=eff_cfg,
            face_boxes_norm=[(0.3, 0.78, 0.25, 0.14)],  # overlaps caption band deliberately!
            brand_tag="@testbrand",
        )
        content = out_ass.read_text(encoding="utf-8-sig")
        assert "Nirmala UI" in content
        assert "override_word" in content
        assert "inject" not in content
        assert "{\\pos(0,0)}" not in content
        assert ",,\\fad(" not in content  # regression: \fad MUST be wrapped in {...} ASS braces!
        assert "Host: " in content
        assert res.uses_devanagari is True
        assert res.excluded_word_count == 1
        assert res.keyword_emphasis_count >= 1
        assert res.speaker_styled_count >= 1
        assert res.face_overlap_detected is True
        assert res.review_required is True
        assert res.max_event_end_sec <= 3.01
        if preset_id in {"podcast_interview", "educational"}:
            assert ",3," in content  # BorderStyle=3 translucent box!

    # Escape helper rejects ASS tag injection.
    assert "{" not in escape_ass_text("{\\fnComic}hi\n\r\\N")
    assert "\\" not in escape_ass_text("{\\fnComic}hi\n\r\\N")

    # Karaoke sweep animation & unreadable tiny font floor.
    k_style, _ = resolve_caption_style(
        cfg=CaptionStyleConfig(style_preset="minimal_editorial", animation_preset="karaoke_sweep", font_size=28, allow_emoji=False),
        caption_section=cap_cfg,
        latin_font="Arial",
        devanagari_font="Nirmala UI",
        base_primary_hex="#FFFFFF",
        base_highlight_hex="#FFFFFF",
        base_outline_hex="#000000",
    )
    k_res = build_ass_captions(
        words=[CaptionWordInput("Hello", 0.0, 0.5), CaptionWordInput("🔥", 0.5, 0.8), CaptionWordInput("world", 0.8, 1.3)],
        clip_start_sec=0.0,
        clip_end_sec=2.0,
        out_width=1080,
        out_height=1920,
        output_ass_path=tmp_path / "karaoke.ass",
        style=k_style,
        caption_cfg=cap_cfg,
    )
    k_txt = (tmp_path / "karaoke.ass").read_text(encoding="utf-8-sig")
    assert "\\kf" in k_txt
    assert "🔥" not in k_txt
    assert k_res.font_size_readable is False
    assert k_res.review_required is True


def test_motion_graphics_alpha_and_sanitization() -> None:
    overlays = [
        MotionOverlayElement(id="lt1", element_type="lower_third", text="Dr. {\\pos} Test", subtitle="Episode 1", start_sec=0.5, end_sec=4.0, animation_in="slide_left", opacity=0.8),
        MotionOverlayElement(id="tl1", element_type="topic_label", text="Morning Light", position="top_center", start_sec=0.0, end_sec=3.0, animation_in="scale"),
        MotionOverlayElement(id="sc1", element_type="speaker_card", text="Speaker", subtitle="Host", position="top_right", start_sec=1.0, end_sec=4.0),
        MotionOverlayElement(id="wm1", element_type="watermark", text="@demo", position="top_left", opacity=0.65),
        MotionOverlayElement(id="ln1", element_type="shape_line", x_norm=0.1, y_norm=0.2, w_norm=0.3, h_norm=0.005),
        MotionOverlayElement(id="pb1", element_type="progress_bar", x_norm=0.0, y_norm=0.985, w_norm=1.0, h_norm=0.006),
    ]
    plan = build_motion_plan(
        overlays=overlays,
        duration_sec=10.0,
        out_width=1080,
        out_height=1920,
    )
    assert plan.overlay_count == 6
    assert len(plan.ffmpeg_progress_bars) == 1
    joined = "\n".join(plan.ass_events)
    assert "{\\pos}" not in joined
    assert "\\1a&H" in joined  # proper separate ASS alpha tag!
    assert "\\move(" in joined
    assert "\\fscx86" in joined


def test_anonymous_multi_face_tracks_split_and_zoom_guards() -> None:
    assert track_label_to_index("Track B") == 1
    assert track_index_to_label(0) == "Track A"
    assert track_index_to_label(2) == "Track C"

    # Two distinct faces across 4 seconds (left & right).
    dets = []
    for t in [0.0, 1.0, 2.0, 3.0]:
        dets.append(_det(t, 0.15, 0.25, 0.16, 0.28, conf=0.92))
        dets.append(_det(t, 0.68, 0.25, 0.18, 0.30, conf=0.89))
    tracks = build_face_tracks(dets)
    assert len(tracks) == 2
    summaries = summarize_face_tracks(tracks, 4.0)
    assert [s["track_label"] for s in summaries] == ["Track A", "Track B"]
    assert all("name" not in s and "identity" not in s for s in summaries)

    # Manual selection picks Track A strictly instead of larger Track B!
    chosen_a = select_track(tracks, strategy="manual_track", manual_track_index=0)
    assert chosen_a is not None and chosen_a.track_index == 0
    st_plan = stabilize_crop_track(duration_sec=4.0, tracks=tracks, strategy="manual_track", manual_track_index=0)
    assert st_plan.selected_track_index == 0

    # Multi-face podcast split layout produces top/bottom distinct crops.
    split_plan = build_layout_plan(
        LayoutRequest(mode="portrait_fill", multi_face_split=True),
        src_width=1920,
        src_height=1080,
        out_width=1080,
        out_height=1920,
        face_tracks=tracks,
    )
    assert split_plan.mode == "stacked_split"
    assert split_plan.gameplay_crop is not None and split_plan.facecam_crop is not None
    assert split_plan.gameplay_crop.x < split_plan.facecam_crop.x
    assert any("Track A / Track B" in n for n in split_plan.notes)

    # Projected canvas boxes work on portrait_fit.
    fit_boxes = project_face_boxes_to_canvas(
        tracks, src_width=1920, src_height=1080, gameplay_crop=None, out_width=1080, out_height=1920, layout_mode="portrait_fit"
    )
    assert len(fit_boxes) == 2
    assert all(0.0 <= b[0] < 1.0 and 0.3 <= b[1] <= 0.7 for b in fit_boxes)

    # Smart zoom no-upscale guard & easing interpolation.
    assert apply_easing(0.0, "ease_in_out") == 0.0
    assert apply_easing(1.0, "ease_in_out") == 1.0
    assert compute_max_safe_zoom(src_width=1920, src_height=1080, crop_width=608, crop_height=1080, out_width=1080, out_height=1920, requested_max=1.5, prevent_upscale=True) <= 1.22
    assert compute_max_safe_zoom(src_width=1280, src_height=720, crop_width=404, crop_height=720, out_width=1080, out_height=1920, requested_max=1.5, prevent_upscale=True) <= 1.12
    auto_kfs = suggest_zoom_keyframes(duration_sec=20.0, enabled=True, max_zoom=1.16)
    assert len(auto_kfs) == 4
    zpts = build_zoom_points(duration_sec=20.0, zoom_keyframes=auto_kfs, max_safe_zoom=1.16, intro_zoom_in_sec=0.5, outro_zoom_out_sec=0.5)
    assert zpts and max(p[1] for p in zpts) <= 1.1601
    zp_expr = build_zoompan_filter(zpts, out_width=1080, out_height=1920, fps=30)
    assert zp_expr is not None and "zoompan=" in zp_expr


def test_filtergraph_transitions_freeze_progress_and_audio_polish(tmp_path: Path) -> None:
    layout = build_layout_plan(
        LayoutRequest(mode="portrait_fit", blur_dim_brightness=-0.16),
        src_width=1920,
        src_height=1080,
        out_width=1080,
        out_height=1920,
    )
    fc = build_video_filter_complex(
        layout=layout,
        ass_path=tmp_path / "dummy.ass",
        logo_pad_px=56,
        intro_transition="blur_in",
        intro_duration_sec=0.4,
        outro_transition="fade_black",
        outro_duration_sec=0.5,
        emphasis_freezes=[EmphasisFreeze(at_sec=2.0, duration_sec=0.35)],
        progress_bars=[{"x": 0, "y": 1890, "w": 1080, "h": 12, "color_hex": "38BDF8", "bg_hex": "0F172A", "opacity": 0.9, "start_sec": 0.0, "end_sec": 10.0}],
        duration_sec=10.0,
        target_fps=30,
    )
    assert "eq=brightness=-0.160" in fc
    assert "gblur=sigma=18:enable='lt(t,0.400)'" in fc
    assert "tpad=stop_mode=clone:stop_duration=0.350" in fc
    assert "fade=t=out:st=9.500:d=0.500" in fc
    assert "color=c=0x38BDF8" in fc

    meas = LoudnessMeasurement(-18.5, -2.0, 6.0, -29.0, 4.5, False, True)
    af, action = build_audio_filter_chain(
        measurement=meas,
        gain_db=2.0,
        voice_emphasis=True,
        silence_mode="gentle_gate",
        fade_in_sec=0.2,
        fade_out_sec=0.4,
        duration_sec=10.0,
    )
    assert action == "two_pass_loudnorm_linear"
    assert "highpass=f=80" in af
    assert "agate=" in af
    assert "volume=2.00dB" in af
    assert "loudnorm=" in af


def test_qa_missing_file_and_legacy_draft_hydration(tmp_path: Path) -> None:
    layout = build_layout_plan(LayoutRequest(mode="portrait_fit"), src_width=1920, src_height=1080, out_width=1080, out_height=1920)
    rep = verify_rendered_output(
        ffmpeg_path="ffmpeg",
        ffprobe_path="ffprobe",
        output_path=tmp_path / "missing.mp4",
        expected_width=1080,
        expected_height=1920,
        expected_fps=30,
        expected_duration_sec=5.0,
        expect_audio=True,
        target_lufs=-14.0,
        loudness_tolerance_lu=2.0,
        duration_tolerance_sec=0.5,
        max_output_bytes=50_000_000,
        layout=layout,
        caption_result=None,
        brand_logo_expected=False,
        brand_logo_resolved=False,
    )
    assert rep.overall_status == QAStatus.FAILED

    hydrated = build_edl_from_legacy_draft(
        {
            "start_sec": 5.0,
            "end_sec": 25.0,
            "layout_mode": "portrait_fill",
            "split_ratio": 0.62,
            "words_per_group": 2,
            "enable_captions": True,
            "enable_face_tracking": True,
            "fade_in_sec": 0.2,
            "fade_out_sec": 0.3,
        },
        crop_keyframes=[{"timestamp_sec": 1.0, "x": 0.2, "y": 0.0, "w": 0.4, "h": 1.0}],
        media_asset_id="m-1",
    )
    assert hydrated.framing.layout_mode == "portrait_fill"
    assert len(hydrated.framing.crop_keyframes) == 1
    assert hydrated.captions.words_per_group == 2


def test_editor_preset_api_routes_and_migration_v10(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.paths.data_dir = "data"
    app = create_app(cfg, base_dir=tmp_path, allow_testserver=True, setup_logging=False)
    with TestClient(app) as client:
        # Check schema v10 columns exist cleanly
        status = app.state.db.status()
        assert status.schema_version == SCHEMA_VERSION >= 10
        with app.state.db.read_connection() as conn:
            cols_draft = {str(r[1]) for r in conn.execute("PRAGMA table_info(clip_edit_drafts);").fetchall()}
            cols_spec = {str(r[1]) for r in conn.execute("PRAGMA table_info(render_specs);").fetchall()}
        assert {"edl_version", "edl_json"} <= cols_draft
        assert {"edl_version", "edl_json"} <= cols_spec

        # No duplicate API routes
        route_keys = [
            (m, r.path)
            for r in app.routes
            if hasattr(r, "methods") and hasattr(r, "path") and r.path.startswith("/api/")
            for m in r.methods
            if m not in {"HEAD", "OPTIONS"}
        ]
        assert len(route_keys) == len(set(route_keys))

        tpl_res = client.get("/api/editor-presets/templates")
        assert tpl_res.status_code == 200
        assert len(tpl_res.json()["items"]) == 7

        cap_res = client.get("/api/editor-presets/caption-styles")
        assert cap_res.status_code == 200
        assert len(cap_res.json()["items"]) == 7

        from app import __version__

        info = client.get("/api/info").json()
        assert info["version"] == __version__
