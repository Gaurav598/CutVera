"""End-to-end Phase 3 transcription job orchestrator with checkpoints, cache & cleanup."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.config import AppConfig
from app.jobs.lifecycle import JobRecord, JobRepository, JobStatus
from app.services.media_ingest import MediaRepository
from app.services.resources import DiskSpaceGuard, OperationCancelledError, ResourceManager
from app.storage.cache import AnalysisCache
from app.storage.database import Database
from app.storage.paths import ensure_safe_contained_path
from app.transcription.audio import (
    CANONICAL_CHANNELS,
    CANONICAL_SAMPLE_RATE,
    extract_canonical_audio,
    probe_audio_tracks,
    select_audio_track,
)
from app.transcription.models import get_model_spec
from app.transcription.repository import TranscriptionRecord, TranscriptionRepository
from app.transcription.vad import SILERO_VAD_V5_TAG, SileroVadV5, VadParams
from app.transcription.validation import validate_transcript_data
from app.transcription.whisper_engine import (
    TranscriptionSettings,
    WhisperTranscriptionService,
    plan_audio_chunks,
)


@dataclass(frozen=True)
class TranscriptionPipelineResult:
    transcription: TranscriptionRecord
    job: JobRecord
    cache_hit: bool
    resumed_chunks: int
    vad_region_count: int


def _vad_fingerprint(params: VadParams) -> str:
    raw = json.dumps(
        {"model": SILERO_VAD_V5_TAG, **params.to_dict()},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class TranscriptionPipeline:
    """Runs the 12-step local speech pipeline using Phase 2 DB, Jobs, Cache, and ComputeLease."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: Database,
        base_dir: Path | None = None,
        resources: ResourceManager | None = None,
        cache: AnalysisCache | None = None,
        whisper_service: WhisperTranscriptionService | None = None,
        vad_engine: SileroVadV5 | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.base_dir = base_dir
        self.data_dir = config.resolved_data_dir(base_dir)
        self.originals_dir = config.resolved_media_originals_dir(base_dir)
        self.temp_dir = config.resolved_temp_dir(base_dir)
        self.models_dir = config.resolved_whisper_models_dir(base_dir)
        self.vad_model_path = config.resolved_vad_model_path(base_dir)
        self.media_repo = MediaRepository(db)
        self.job_repo = JobRepository(db, default_max_retries=config.limits.default_max_retries)
        self.tx_repo = TranscriptionRepository(db)
        self.disk_guard = DiskSpaceGuard.from_config(config, base_dir)
        self.resources = resources or ResourceManager.from_config(config)
        self.cache = cache or AnalysisCache.from_config(config, db, base_dir)
        self.whisper = whisper_service or WhisperTranscriptionService(self.models_dir)
        self._vad_engine = vad_engine

    def run(
        self,
        media_asset_id: str,
        *,
        audio_stream_index: int | None = None,
        settings: TranscriptionSettings | None = None,
        vad_enabled: bool | None = None,
        resume_transcription_id: str | None = None,
        existing_job_id: str | None = None,
        on_progress: Callable[[str, float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> TranscriptionPipelineResult:
        started = time.monotonic()
        cfg_t = self.config.transcription
        eff_settings = settings or TranscriptionSettings(
            model_name=cfg_t.default_model,
            device=cfg_t.device,
            cuda_compute_type=cfg_t.cuda_compute_type,
            cpu_compute_type=cfg_t.cpu_compute_type,
            language=None,
            beam_size=cfg_t.beam_size,
            patience=cfg_t.patience,
            temperature=cfg_t.temperature,
            word_timestamps=cfg_t.word_timestamps,
            required_output_script=cfg_t.required_output_script,
            chunk_duration_sec=cfg_t.chunk_duration_sec,
            chunk_overlap_sec=cfg_t.chunk_overlap_sec,
            unload_after_job=cfg_t.unload_after_job,
            cpu_threads=cfg_t.cpu_threads,
        )
        use_vad = self.config.vad.enabled if vad_enabled is None else bool(vad_enabled)
        vad_params = VadParams(
            threshold=self.config.vad.threshold,
            neg_threshold=self.config.vad.neg_threshold,
            min_speech_duration_ms=self.config.vad.min_speech_duration_ms,
            min_silence_duration_ms=self.config.vad.min_silence_duration_ms,
            speech_pad_ms=self.config.vad.speech_pad_ms,
            merge_gap_ms=self.config.vad.merge_gap_ms,
            sample_rate=self.config.vad.sample_rate,
        )
        vad_fp = _vad_fingerprint(vad_params) if use_vad else "vad_disabled"
        spec = get_model_spec(eff_settings.model_name)
        settings_fp = eff_settings.fingerprint(model_revision=spec.revision, vad_fingerprint=vad_fp)

        def _report(stage: str, pct: float) -> None:
            if on_progress is not None:
                on_progress(stage, pct)

        if existing_job_id:
            job = self.job_repo.get_job(existing_job_id)
            if job is None:
                raise KeyError(f"Job not found: {existing_job_id}")
        else:
            job, _ = self.job_repo.create_job(
                "transcription",
                media_asset_id=media_asset_id,
                metadata={
                    "model_name": spec.name,
                    "model_revision": spec.revision,
                    "audio_stream_index": audio_stream_index,
                },
            )

        extracted_wav: Path | None = None
        tx_record: TranscriptionRecord | None = None
        attempt_id: int | None = None

        try:
            # 1. Validate media asset
            job = self.job_repo.transition(job.id, JobStatus.VALIDATING, event_type="tx_validating", progress=2.0)
            _report("validating", 2.0)
            asset = self.media_repo.get_by_id(media_asset_id)
            if asset is None:
                raise ValueError(f"Media asset not found: {media_asset_id}")
            media_path = ensure_safe_contained_path(
                self.data_dir / asset.managed_rel_path,
                self.originals_dir,
                label="managed media file",
            )
            if not media_path.is_file():
                raise ValueError("Managed media file is missing on disk.")

            # 2. Explicit audio stream selection
            tracks = probe_audio_tracks(
                self.config.ffmpeg.ffprobe_path,
                media_path,
                timeout_sec=self.config.ffmpeg.probe_timeout_sec,
                max_output_bytes=self.config.ffmpeg.max_output_bytes,
                resources=self.resources,
            )
            selected = select_audio_track(tracks, requested_stream_index=audio_stream_index)

            # 3. Lightweight cache check (stores pointer ID only — never duplicates huge payloads!)
            cache_params = {
                "stream_index": selected.stream_index,
                "extract": {"sr": CANONICAL_SAMPLE_RATE, "ch": CANONICAL_CHANNELS, "fmt": "pcm_s16le"},
                "settings_fp": settings_fp,
                "vad_fp": vad_fp,
                "word_timestamps": eff_settings.word_timestamps,
            }
            if resume_transcription_id is None:
                cached = self.cache.get(
                    file_sha256=asset.sha256,
                    operation="transcription_ref",
                    params=cache_params,
                    pipeline_version=self.config.app.version,
                )
                if cached and cached.get("transcription_id"):
                    existing_tx = self.tx_repo.get_by_id(str(cached["transcription_id"]))
                    if existing_tx and existing_tx.status in {"completed", "review_required", "approved"}:
                        job = self.job_repo.transition(
                            job.id,
                            JobStatus.COMPLETED,
                            event_type="tx_cache_hit",
                            progress=100.0,
                            media_asset_id=asset.id,
                            metadata={"transcription_id": existing_tx.id},
                        )
                        _report("completed", 100.0)
                        return TranscriptionPipelineResult(
                            transcription=existing_tx,
                            job=job,
                            cache_hit=True,
                            resumed_chunks=0,
                            vad_region_count=len(
                                self.tx_repo.get_vad_regions(asset.id, audio_stream_index=selected.stream_index)
                            ),
                        )

            # 4. Mark job READY, then acquire single heavy_compute lease and enter RUNNING.
            job = self.job_repo.transition(
                job.id,
                JobStatus.READY,
                event_type="tx_ready",
                progress=6.0,
                media_asset_id=asset.id,
                metadata={"audio_stream_index": selected.stream_index},
            )
            job = self.job_repo.transition(job.id, JobStatus.RUNNING, event_type="tx_running", progress=8.0)
            with self.resources.acquire("heavy_compute", cancel_event=cancel_event):
                # 5. Extract canonical 16 kHz mono WAV under data/temp/
                _report("extracting_audio", 12.0)
                extracted = extract_canonical_audio(
                    ffmpeg_path=self.config.ffmpeg.ffmpeg_path,
                    media_path=media_path,
                    track=selected,
                    temp_dir=self.temp_dir,
                    duration_sec=asset.duration_sec,
                    resources=self.resources,
                    disk_guard=self.disk_guard,
                    timeout_sec=self.config.ffmpeg.exec_timeout_sec,
                    cancel_event=cancel_event,
                    on_progress=lambda p: self.job_repo.update_progress(job.id, 10.0 + p * 0.15),
                )
                extracted_wav = extracted.wav_path

                # Create or resume transcription version
                if resume_transcription_id is not None:
                    tx_record = self.tx_repo.get_by_id(resume_transcription_id)
                    if tx_record is None:
                        raise ValueError(f"Resume target not found: {resume_transcription_id}")
                    if tx_record.approved:
                        raise ValueError("Cannot resume/overwrite an approved transcript.")
                else:
                    tx_record = self.tx_repo.create_transcription(
                        media_asset_id=asset.id,
                        job_id=job.id,
                        audio_stream_index=selected.stream_index,
                        audio_start_time_sec=extracted.source_start_time_sec,
                        source_duration_sec=extracted.duration_sec,
                        forced_language=eff_settings.language,
                        required_output_script=eff_settings.required_output_script,
                        model_name=spec.name,
                        model_repo=spec.repo_id,
                        model_revision=spec.revision,
                        compute_device=eff_settings.device,
                        compute_type=(
                            eff_settings.cpu_compute_type
                            if eff_settings.device == "cpu"
                            else eff_settings.cuda_compute_type
                        ),
                        settings_fingerprint=settings_fp,
                    )

                attempt_id = self.tx_repo.start_attempt(
                    transcription_id=tx_record.id,
                    job_id=job.id,
                    compute_device=eff_settings.device,
                    compute_type=eff_settings.cpu_compute_type
                    if eff_settings.device == "cpu"
                    else eff_settings.cuda_compute_type,
                    model_name=spec.name,
                )

                # 6. Run Silero VAD v5 (ONNX CPU) preserving exact original offsets
                vad_regions = []
                if use_vad:
                    _report("vad", 30.0)
                    self.job_repo.update_progress(job.id, 30.0, event_type="vad_started")
                    vad = self._vad_engine or SileroVadV5(self.vad_model_path)
                    vad_regions = vad.detect_wav(
                        extracted.wav_path,
                        params=vad_params,
                        timeline_offset_sec=extracted.source_start_time_sec,
                        cancel_event=cancel_event,
                    )
                    self.tx_repo.save_vad_regions(
                        media_asset_id=asset.id,
                        audio_stream_index=selected.stream_index,
                        transcription_id=tx_record.id,
                        regions=vad_regions,
                        vad_model=SILERO_VAD_V5_TAG,
                        params_fingerprint=vad_fp,
                    )

                # 7. Run chunked Whisper reusing ONLY matching verified completed chunks
                existing_chunks = self.tx_repo.load_completed_chunks(
                    tx_record.id, settings_fingerprint=settings_fp
                )
                resumed_count = len(existing_chunks)
                chunks_plan = plan_audio_chunks(
                    extracted.duration_sec,
                    chunk_duration_sec=eff_settings.chunk_duration_sec,
                    chunk_overlap_sec=eff_settings.chunk_overlap_sec,
                )
                _report("transcribing", 40.0)
                run_out = self.whisper.transcribe_wav(
                    extracted.wav_path,
                    duration_sec=extracted.duration_sec,
                    settings=eff_settings,
                    timeline_offset_sec=extracted.source_start_time_sec,
                    existing_chunks=existing_chunks,
                    on_chunk_completed=lambda ch: self.tx_repo.save_chunk(
                        transcription_id=tx_record.id,
                        chunk=ch,
                        settings_fingerprint=settings_fp,
                    ),
                    on_progress=lambda p: self.job_repo.update_progress(job.id, 40.0 + p * 0.50),
                    cancel_event=cancel_event,
                )

                # 8. Validate timestamps & Unicode script safeguards
                _report("validating_transcript", 93.0)
                val_report = validate_transcript_data(
                    segments=run_out.segments,
                    source_duration_sec=extracted.source_start_time_sec + extracted.duration_sec,
                    required_output_script=eff_settings.required_output_script,
                )

                # 9 & 10. Persist segments/words transactionally and commit final status
                elapsed = round(time.monotonic() - started, 4)
                final_tx = self.tx_repo.finalize_transcription(
                    transcription_id=tx_record.id,
                    segments=run_out.segments,
                    detected_language=run_out.detected_language,
                    language_probability=run_out.language_probability,
                    compute_device=run_out.compute_device,
                    compute_type=run_out.compute_type,
                    processing_duration_sec=elapsed,
                    validation=val_report,
                    expected_chunk_count=len(chunks_plan),
                )
                self.tx_repo.finish_attempt(
                    attempt_id,
                    status="completed",
                    processing_duration_sec=elapsed,
                )
                attempt_id = None

                # Store lightweight cache pointer (relational tables own actual transcript payloads!)
                self.cache.put(
                    file_sha256=asset.sha256,
                    operation="transcription_ref",
                    payload={
                        "transcription_id": final_tx.id,
                        "settings_fp": settings_fp,
                        "validation_status": final_tx.validation_status,
                    },
                    params=cache_params,
                    pipeline_version=self.config.app.version,
                )

                job = self.job_repo.transition(
                    job.id,
                    JobStatus.COMPLETED,
                    event_type="tx_completed",
                    progress=100.0,
                    media_asset_id=asset.id,
                    metadata={
                        "transcription_id": final_tx.id,
                        "status": final_tx.status,
                        "device": final_tx.compute_device,
                        "compute_type": final_tx.compute_type,
                        "fallback_used": run_out.fallback_used,
                        "resumed_chunks": resumed_count,
                    },
                )
                _report("completed", 100.0)
                return TranscriptionPipelineResult(
                    transcription=final_tx,
                    job=job,
                    cache_hit=False,
                    resumed_chunks=resumed_count,
                    vad_region_count=len(vad_regions),
                )

        except OperationCancelledError as exc:
            if attempt_id is not None:
                self.tx_repo.finish_attempt(
                    attempt_id, status="cancelled", processing_duration_sec=time.monotonic() - started,
                    error_code="cancelled", error_message=str(exc),
                )
            if tx_record is not None:
                self.tx_repo.mark_status(tx_record.id, "cancelled")
            self.job_repo.transition(
                job.id, JobStatus.CANCELLED, event_type="tx_cancelled",
                error_code="cancelled", error_message=str(exc),
            )
            raise
        except Exception as exc:
            err_code = getattr(exc, "code", type(exc).__name__)
            if attempt_id is not None:
                self.tx_repo.finish_attempt(
                    attempt_id, status="failed", processing_duration_sec=time.monotonic() - started,
                    error_code=err_code, error_message=str(exc),
                )
            if tx_record is not None:
                self.tx_repo.mark_status(tx_record.id, "failed")
            self.job_repo.transition(
                job.id, JobStatus.FAILED, event_type="tx_failed",
                error_code=err_code, error_message=str(exc),
            )
            raise
        finally:
            # 12. Always remove temporary extracted audio WAV.
            if extracted_wav is not None:
                try:
                    extracted_wav.unlink(missing_ok=True)
                except OSError:
                    pass
