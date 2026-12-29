"""Live Phase 5 integration tests: YuNet ONNX, Hindi Devanagari libass, NVENC & CPU fallback renders."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.config import AppConfig, OptionalAISection, PathsSection, load_config
from app.rendering.captions import CaptionStyle, CaptionWordInput, build_ass_captions
from app.rendering.layouts import LayoutRequest, NormalizedRect
from app.rendering.pipeline import RenderPipeline
from app.services.media_ingest import MediaIngestService
from app.storage.database import Database
from app.transcription.repository import TranscriptionRepository
from app.transcription.validation import ChunkResult, SegmentTiming, WordTiming, validate_transcript_data


@pytest.mark.live_render
def test_live_nvenc_cpu_hindi_captions_split_layout_and_revisions(tmp_path: Path) -> None:
    app_root = Path(__file__).resolve().parent.parent
    real_cfg = load_config(app_root / "config.toml")
    ff = real_cfg.ffmpeg.ffmpeg_path
    fp = real_cfg.ffmpeg.ffprobe_path

    # Generate synthetic 1280x720 30fps test video with bright colored blocks (non-black) + 440Hz tone.
    src_mp4 = tmp_path / "source_16x9.mp4"
    subprocess.run(
        [
            ff, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=4",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-shortest", str(src_mp4),
        ],
        check=True,
    )

    data_dir = tmp_path / "data"
    cfg = AppConfig(
        paths=PathsSection(
            data_dir=str(data_dir),
            database_dir=str(data_dir / "database"),
            media_originals_dir=str(data_dir / "media" / "originals"),
            analysis_cache_dir=str(data_dir / "cache" / "analysis"),
            temp_dir=str(data_dir / "temp"),
            logs_dir=str(data_dir / "logs"),
            exports_dir=str(data_dir / "exports"),
            renders_dir=str(data_dir / "renders"),
            cache_dir=str(data_dir / "cache"),
            models_dir=str(data_dir / "models"),
            face_models_dir=str(data_dir / "models" / "face"),
            brands_dir=str(data_dir / "brands"),
        ),
        ffmpeg=real_cfg.ffmpeg,
        optional_ai=OptionalAISection(ollama_enabled=False),
    )
    db = Database.from_config(cfg, tmp_path)
    db.initialize()
    ing = MediaIngestService.from_config(cfg, db, base_dir=tmp_path)
    imp = ing.import_local_file(str(src_mp4))

    tx_repo = TranscriptionRepository(db)
    tx = tx_repo.create_transcription(
        media_asset_id=imp.asset.id, job_id=None, audio_stream_index=1,
        audio_start_time_sec=0.0, source_duration_sec=4.0, forced_language="hi",
        required_output_script="auto", model_name="large-v3-turbo",
        model_repo="mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        model_revision="0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
        compute_device="cuda", compute_type="int8_float16", settings_fingerprint="p5live",
    )
    segs = [
        SegmentTiming(
            0, 0, 0.2, 3.6, "Bhai गाड़ी ठुक गई! Run!", -0.1, 0.01,
            (
                WordTiming(0, "Bhai", 0.2, 0.8, 0.95),
                WordTiming(1, "गाड़ी", 0.9, 1.6, 0.95),
                WordTiming(2, "ठुक", 1.7, 2.2, 0.95),
                WordTiming(3, "गई!", 2.3, 2.9, 0.95),
                WordTiming(4, "Run!", 3.0, 3.6, 0.95),
            ),
        )
    ]
    tx_repo.save_chunk(transcription_id=tx.id, chunk=ChunkResult(0, 0.0, 4.0, 0.0, 0.0, tuple(segs), "hi", 0.98), settings_fingerprint="p5live")
    tx_repo.finalize_transcription(
        transcription_id=tx.id, segments=segs, detected_language="hi", language_probability=0.98,
        compute_device="cuda", compute_type="int8_float16", processing_duration_sec=0.5,
        validation=validate_transcript_data(segments=segs, source_duration_sec=4.0), expected_chunk_count=1,
    )

    pipe = RenderPipeline(config=cfg, db=db, base_dir=tmp_path)
    # 1. NVENC render (portrait_fit + Hindi/mixed ASS captions + brand tag + -14 LUFS)
    nv = pipe.render_interval(
        media_asset_id=imp.asset.id, start_sec=0.0, end_sec=3.8, transcript_id=tx.id,
        brand_id="apex_horizon", export_profile_id="youtube_shorts",
        layout_request=LayoutRequest(mode="portrait_fit"), encoder="h264_nvenc",
        enable_face_tracking=False,
    )
    assert nv.output_path is not None and nv.output_path.is_file()
    assert nv.qa_report is not None and nv.qa_report.overall_status.value in {"PASS", "WARNING"}
    assert nv.contact_sheet_path is not None and nv.contact_sheet_path.is_file()

    # 2. CPU libx264 fallback revision (stacked_split + explicit facecam ROI) — preserves rev 1!
    cpu = pipe.render_interval(
        media_asset_id=imp.asset.id, start_sec=0.0, end_sec=3.8, transcript_id=tx.id,
        brand_id="chaibyte_gaming", export_profile_id="instagram_reels",
        layout_request=LayoutRequest(mode="stacked_split", facecam_roi=NormalizedRect(0.75, 0.65, 0.24, 0.34)),
        encoder="libx264", enable_face_tracking=False, existing_spec_id=nv.render_spec_id,
    )
    assert cpu.output_path is not None and cpu.output_path.is_file()
    assert cpu.encoder_used == "libx264"
    assert cpu.revision_number == 2
    assert len(pipe.render_repo.list_revisions(nv.render_spec_id)) == 2
    assert nv.output_path.is_file()  # Previous revision untouched!
