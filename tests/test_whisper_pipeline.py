"""Unit tests for chunking, overlap reconciliation, validation, Whisper fallback, DB, cache & pipeline."""

from __future__ import annotations

import threading
import time
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from app.config import AppConfig, FFmpegSection, OptionalAISection, PathsSection, VadSection
from app.jobs.lifecycle import JobRepository, JobStatus
from app.services.resources import OperationCancelledError, ResourceManager
from app.storage.cache import AnalysisCache
from app.storage.database import Database
from app.transcription.audio import AudioTrackInfo, ExtractedAudio
from app.transcription.models import CudaRuntimeStatus
from app.transcription.pipeline import TranscriptionPipeline
from app.transcription.repository import TranscriptApprovalProtectedError, TranscriptionRepository
from app.transcription.vad import SpeechRegion
from app.transcription.validation import ChunkResult, SegmentTiming, WordTiming, validate_transcript_data
from app.transcription.whisper_engine import (
    TranscriptionSettings,
    WhisperTranscriptionService,
    plan_audio_chunks,
    reconcile_chunk_results,
)


def _make_wav(path: Path, duration_sec: float = 12.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(round(duration_sec * 16000))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(np.zeros(n, dtype=np.int16).tobytes())
    return path


def _seed_asset(db: Database, data_dir: Path, asset_id: str = "22222222-2222-2222-2222-222222222222") -> Path:
    orig = data_dir / "media" / "originals" / f"{asset_id}.mp4"
    orig.parent.mkdir(parents=True, exist_ok=True)
    orig.write_bytes(b"fake-media-bytes")
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO media_assets (
                id, original_filename, managed_rel_path, file_size_bytes, sha256,
                container_format, duration_sec, width, height,
                frame_rate_num, frame_rate_den, frame_rate_raw, avg_frame_rate_raw,
                is_vfr_suspected, video_codec, pixel_format, video_stream_count,
                audio_stream_count, audio_streams_json, probe_status, created_at
            ) VALUES (?, 'sample.mp4', ?, 16, ?, 'mp4', 12.0, 640, 360,
                      30, 1, '30/1', '30/1', 0, 'h264', 'yuv420p', 1, 1, '[]', 'valid', '2026-12-28T00:00:00+00:00');
            """,
            (asset_id, f"media/originals/{asset_id}.mp4", "c" * 64),
        )
    return orig


class _FakeWhisperBackend:
    active_count = 0
    max_active_seen = 0
    _guard = threading.Lock()

    def __init__(self, device: str, fail_cuda_once: bool = False, delay_sec: float = 0.0) -> None:
        self.device = device
        self.fail_cuda_once = fail_cuda_once
        self.delay_sec = delay_sec
        self.unloaded = False
        with self._guard:
            type(self).active_count += 1
            type(self).max_active_seen = max(type(self).max_active_seen, type(self).active_count)

    def transcribe_array(self, audio: np.ndarray, *, settings: TranscriptionSettings):
        if self.delay_sec:
            time.sleep(self.delay_sec)
        if self.fail_cuda_once and self.device == "cuda":
            raise RuntimeError("cublas runtime simulated failure")
        dur = max(0.5, audio.size / 16000.0)
        return (
            [
                {
                    "start": 0.1,
                    "end": min(dur, 1.4),
                    "text": "Hello world",
                    "avg_logprob": -0.2,
                    "no_speech_prob": 0.01,
                    "words": [
                        {"word": "Hello", "start": 0.1, "end": 0.6, "probability": 0.98},
                        {"word": " world", "start": 0.7, "end": 1.3, "probability": None},  # Never invent!
                    ],
                }
            ],
            "en",
            0.97,
        )

    def unload(self) -> None:
        if not self.unloaded:
            self.unloaded = True
            with self._guard:
                type(self).active_count = max(0, type(self).active_count - 1)


def test_plan_chunks_and_overlap_reconciliation() -> None:
    chunks = plan_audio_chunks(25.0, chunk_duration_sec=10.0, chunk_overlap_sec=2.0)
    assert len(chunks) == 3
    assert chunks[0].start_sec == 0.0 and chunks[0].end_sec == 10.0
    assert chunks[1].start_sec == 8.0 and chunks[1].end_sec == 18.0
    assert chunks[2].start_sec == 16.0 and chunks[2].end_sec == 25.0

    c0 = ChunkResult(
        chunk_index=0, start_sec=0.0, end_sec=10.0, overlap_before_sec=0.0, overlap_after_sec=2.0,
        detected_language="en", language_probability=0.95,
        segments=(
            SegmentTiming(
                chunk_index=0, segment_index=0, start_sec=8.2, end_sec=9.4, text="hello world",
                words=(
                    WordTiming(0, "hello", 8.2, 8.7, 0.9),
                    WordTiming(1, " world", 8.8, 9.3, 0.9),  # mid=9.05 > cut 9.0 -> dropped in chunk 0
                ),
            ),
        ),
    )
    c1 = ChunkResult(
        chunk_index=1, start_sec=8.0, end_sec=18.0, overlap_before_sec=2.0, overlap_after_sec=0.0,
        detected_language="en", language_probability=0.96,
        segments=(
            SegmentTiming(
                chunk_index=1, segment_index=0, start_sec=8.85, end_sec=10.2, text="world again",
                words=(
                    WordTiming(0, "world", 8.85, 9.35, 0.91),  # mid=9.1 >= cut 9.0 -> kept once!
                    WordTiming(1, " again", 9.4, 10.1, 0.93),
                ),
            ),
        ),
    )
    merged = reconcile_chunk_results([c0, c1])
    words = [w for s in merged for w in s.words]
    assert [w.text.strip() for w in words] == ["hello", "world", "again"]
    assert [w.word_index for w in words] == [0, 1, 2]


def test_transcript_validation_flags_invalid_bounds_and_preserves_missing_prob() -> None:
    segs = [
        SegmentTiming(
            chunk_index=0, segment_index=0, start_sec=0.0, end_sec=2.0, text="भाई test",
            words=(
                WordTiming(0, "भाई", 0.5, 0.4, None, timing_status="invalid"),  # end <= start
                WordTiming(1, " test", None, None, None, timing_status="missing"),  # missing ts
                WordTiming(2, " late", 15.0, 16.0, 0.5),  # > source duration
            ),
        ),
    ]
    report = validate_transcript_data(
        segments=segs,
        source_duration_sec=10.0,
        required_output_script="latin_hinglish",
    )
    assert report.status == "review_required"
    assert report.invalid_word_count >= 2
    assert report.missing_word_timestamp_count == 1
    assert any("script safeguard" in i for i in report.issues)


def test_whisper_cpu_fallback_and_single_model_mutex(tmp_path: Path) -> None:
    wav = _make_wav(tmp_path / "audio.wav", duration_sec=6.0)
    _FakeWhisperBackend.active_count = 0
    _FakeWhisperBackend.max_active_seen = 0
    created: list[_FakeWhisperBackend] = []

    def factory(_model_dir: Path, device: str, _ctype: str, _threads: int):
        b = _FakeWhisperBackend(device, fail_cuda_once=True, delay_sec=0.05)
        created.append(b)
        return b

    svc = WhisperTranscriptionService(tmp_path / "models", backend_factory=factory)
    settings = TranscriptionSettings(model_name="large-v3-turbo", device="auto", unload_after_job=True)

    with patch(
        "app.transcription.whisper_engine.probe_cuda_runtime",
        return_value=CudaRuntimeStatus(1, (), True, True, True, "CUDA OK"),
    ):
        results = []
        t1 = threading.Thread(target=lambda: results.append(svc.transcribe_wav(wav, duration_sec=6.0, settings=settings)))
        t2 = threading.Thread(target=lambda: results.append(svc.transcribe_wav(wav, duration_sec=6.0, settings=settings)))
        t1.start(); t2.start()
        t1.join(timeout=10); t2.join(timeout=10)

    assert len(results) == 2
    assert all(r.fallback_used is True and r.compute_device == "cpu" for r in results)
    assert _FakeWhisperBackend.max_active_seen == 1
    assert all(b.unloaded for b in created)
    # Word probability None is NEVER invented!
    assert results[0].segments[0].words[1].probability is None


def test_pipeline_persistence_cache_corruption_resume_and_approval_protection(tmp_path: Path) -> None:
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
            cache_dir=str(data_dir / "cache"),
            models_dir=str(data_dir / "models"),
        ),
        ffmpeg=FFmpegSection(
            ffmpeg_path=str((tmp_path / "ffmpeg.exe").resolve()),
            ffprobe_path=str((tmp_path / "ffprobe.exe").resolve()),
        ),
        vad=VadSection(enabled=True),
        optional_ai=OptionalAISection(ollama_enabled=False),
    )
    db = Database.from_config(cfg, tmp_path)
    db.initialize()
    asset_id = "22222222-2222-2222-2222-222222222222"
    _seed_asset(db, data_dir, asset_id)

    resources = ResourceManager.from_config(cfg)
    cache = AnalysisCache.from_config(cfg, db, tmp_path)
    calls = {"whisper": 0}

    def factory(_dir: Path, device: str, _ctype: str, _threads: int):
        calls["whisper"] += 1
        return _FakeWhisperBackend(device)

    class _FakeVad:
        def detect_wav(self, *_args, **_kwargs):
            return [SpeechRegion(0.1, 1.4, 0.99)]

    def _fake_extract(**kwargs):
        wav = _make_wav(data_dir / "temp" / "extracted.wav", duration_sec=12.0)
        return ExtractedAudio(
            wav_path=wav,
            source_stream_index=1,
            source_start_time_sec=0.0,
            sample_rate=16000,
            channels=1,
            duration_sec=12.0,
            size_bytes=wav.stat().st_size,
            audio_sha256="d" * 64,
            extraction_params={"sr": 16000},
        )

    pipeline = TranscriptionPipeline(
        config=cfg,
        db=db,
        base_dir=tmp_path,
        resources=resources,
        cache=cache,
        whisper_service=WhisperTranscriptionService(cfg.resolved_whisper_models_dir(tmp_path), backend_factory=factory),
        vad_engine=_FakeVad(),  # type: ignore[arg-type]
    )
    settings = TranscriptionSettings(
        model_name="large-v3-turbo",
        device="cpu",
        chunk_duration_sec=7.0,
        chunk_overlap_sec=1.0,
    )

    with (
        patch("app.transcription.pipeline.probe_audio_tracks", return_value=[AudioTrackInfo(1, "aac", "en", "", 1, 48000, 12.0, 0.0)]),
        patch("app.transcription.pipeline.extract_canonical_audio", side_effect=_fake_extract),
    ):
        res1 = pipeline.run(asset_id, settings=settings)
        assert res1.cache_hit is False
        assert res1.vad_region_count == 1
        assert calls["whisper"] == 1
        assert res1.job.status == JobStatus.COMPLETED
        # Temp WAV deleted after job!
        assert not (data_dir / "temp" / "extracted.wav").exists()
        # ComputeLease released!
        assert resources.snapshots()["heavy_compute"].active == 0

        # Second identical run hits lightweight cache pointer (zero Whisper calls!).
        res2 = pipeline.run(asset_id, settings=settings)
        assert res2.cache_hit is True
        assert res2.transcription.id == res1.transcription.id
        assert calls["whisper"] == 1

        # Corrupt cache file on disk -> treated as cache miss, pipeline succeeds cleanly!
        cache_files = list(cfg.resolved_analysis_cache_dir(tmp_path).rglob("*.json"))
        assert len(cache_files) >= 1
        for p in cache_files:
            p.write_text("{corrupt", encoding="utf-8")
        res3 = pipeline.run(asset_id, settings=settings)
        assert res3.cache_hit is False
        assert res3.transcription.version == 2
        assert calls["whisper"] == 2

        # Approved transcript cannot be overwritten.
        tx_repo = TranscriptionRepository(db)
        tx_repo.set_approved(res1.transcription.id, True)
        with pytest.raises(TranscriptApprovalProtectedError):
            tx_repo.finalize_transcription(
                transcription_id=res1.transcription.id,
                segments=[],
                detected_language="en",
                language_probability=0.9,
                compute_device="cpu",
                compute_type="int8",
                processing_duration_sec=1.0,
                validation=validate_transcript_data(segments=[], source_duration_sec=12.0),
                expected_chunk_count=0,
            )

        # Resume reuses completed chunk 0 without rerunning it!
        tx_partial = tx_repo.create_transcription(
            media_asset_id=asset_id,
            job_id=None,
            audio_stream_index=1,
            audio_start_time_sec=0.0,
            source_duration_sec=12.0,
            forced_language=None,
            required_output_script="auto",
            model_name="large-v3-turbo",
            model_repo="mobiuslabsgmbh/faster-whisper-large-v3-turbo",
            model_revision="0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
            compute_device="cpu",
            compute_type="int8",
            settings_fingerprint=res1.transcription.settings_fingerprint,
        )
        tx_repo.save_chunk(
            transcription_id=tx_partial.id,
            chunk=ChunkResult(
                chunk_index=0, start_sec=0.0, end_sec=7.0, overlap_before_sec=0.0, overlap_after_sec=1.0,
                segments=(), detected_language="en", language_probability=0.9,
            ),
            settings_fingerprint=res1.transcription.settings_fingerprint,
        )
        res_resume = pipeline.run(
            asset_id, settings=settings, resume_transcription_id=tx_partial.id
        )
        assert res_resume.resumed_chunks == 1
        assert res_resume.transcription.id == tx_partial.id

        # Cancellation releases ComputeLease cleanly and marks job cancelled.
        ev = threading.Event()
        ev.set()
        with pytest.raises(OperationCancelledError):
            pipeline.run(asset_id, settings=settings, cancel_event=ev, resume_transcription_id=tx_partial.id)
        assert resources.snapshots()["heavy_compute"].active == 0
        jobs = JobRepository(db).list_jobs(status=JobStatus.CANCELLED)
        assert len(jobs) == 1
