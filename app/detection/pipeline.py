"""12-step Phase 4 DetectionPipeline integrating DB, Jobs, AnalysisCache, ComputeLease & L2 Advisory."""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from app.config import AppConfig
from app.detection.advisory import AdvisoryProvider, build_advisory_provider
from app.detection.audio_features import (
    AUDIO_FEATURES_VERSION,
    AdaptiveAudioBaseline,
    AudioFeatureSummary,
    extract_audio_features,
)
from app.detection.candidates import CandidateMoment, detect_candidates
from app.detection.evidence import (
    EvidenceLayer,
    EvidenceType,
    QualityState,
    SourceModality,
    make_evidence,
)
from app.detection.repository import DetectionRepository, DetectionRunRecord
from app.detection.rules import load_rule_pack
from app.jobs.lifecycle import JobRecord, JobRepository, JobStatus
from app.services.media_ingest import MediaRepository
from app.services.resources import DiskSpaceGuard, OperationCancelledError, ResourceManager
from app.storage.cache import AnalysisCache
from app.storage.database import Database
from app.storage.paths import ensure_safe_contained_path
from app.transcription.audio import extract_canonical_audio, probe_audio_tracks, select_audio_track
from app.transcription.pause_analysis import TimeInterval
from app.transcription.repository import TranscriptionRepository


@dataclass(frozen=True)
class DetectionPipelineResult:
    run: DetectionRunRecord
    job: JobRecord
    audio_cache_hit: bool
    evidence_count: int
    candidate_count: int


def _config_fingerprint(config: AppConfig, rule_pack_sha: str, ai_enabled: bool, ai_model: str | None) -> str:
    payload = {
        "detection": config.detection.model_dump(),
        "scoring": config.scoring.model_dump(),
        "pause": config.pause.model_dump(),
        "rule_pack_sha": rule_pack_sha,
        "ai_enabled": ai_enabled,
        "ai_provider": config.advisory.provider if ai_enabled else "disabled",
        "ai_model": ai_model if ai_enabled else None,
        "audio_features_version": AUDIO_FEATURES_VERSION,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class DetectionPipeline:
    """Orchestrates L1 deterministic detection (+ optional L2 advisory) without re-running Whisper."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: Database,
        base_dir: Path | None = None,
        resources: ResourceManager | None = None,
        cache: AnalysisCache | None = None,
        advisory_provider: AdvisoryProvider | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.base_dir = base_dir
        self.data_dir = config.resolved_data_dir(base_dir)
        self.originals_dir = config.resolved_media_originals_dir(base_dir)
        self.temp_dir = config.resolved_temp_dir(base_dir)
        self.media_repo = MediaRepository(db)
        self.tx_repo = TranscriptionRepository(db)
        self.job_repo = JobRepository(db, default_max_retries=config.limits.default_max_retries)
        self.det_repo = DetectionRepository(db)
        self.resources = resources or ResourceManager.from_config(config)
        self.cache = cache or AnalysisCache.from_config(config, db, base_dir)
        self.disk_guard = DiskSpaceGuard.from_config(config, base_dir)
        self._advisory_provider = advisory_provider

    def run(
        self,
        media_asset_id: str,
        *,
        transcript_id: str,
        rule_pack_id: str | None = None,
        extract_audio: bool = True,
        audio_track_kind: str | None = None,
        enable_ai_advisory: bool | None = None,
        existing_job_id: str | None = None,
        on_progress: Callable[[str, float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> DetectionPipelineResult:
        started = time.monotonic()
        pack_id = (rule_pack_id or self.config.detection.default_rule_pack).strip()
        loaded_pack = load_rule_pack(pack_id)
        self.det_repo.upsert_rule_pack(loaded_pack)

        adv_cfg = self.config.advisory
        ai_on = adv_cfg.enabled if enable_ai_advisory is None else bool(enable_ai_advisory)
        if self._advisory_provider is not None and enable_ai_advisory is None:
            provider = self._advisory_provider
            ai_on = provider.name != "disabled"
        elif ai_on:
            eff_adv_cfg = adv_cfg.model_copy(
                update={
                    "enabled": True,
                    "provider": "ollama" if adv_cfg.provider == "disabled" else adv_cfg.provider,
                }
            )
            provider = self._advisory_provider or build_advisory_provider(
                eff_adv_cfg, resources=self.resources
            )
        else:
            provider = build_advisory_provider(adv_cfg.model_copy(update={"enabled": False, "provider": "disabled"}))

        cfg_fp = _config_fingerprint(self.config, loaded_pack.sha256, ai_on, provider.model)

        def _report(stage: str, pct: float) -> None:
            if on_progress is not None:
                on_progress(stage, pct)

        if existing_job_id:
            job = self.job_repo.get_job(existing_job_id)
            if job is None:
                raise KeyError(f"Job not found: {existing_job_id}")
        else:
            job, _ = self.job_repo.create_job(
                "detection",
                media_asset_id=media_asset_id,
                metadata={
                    "transcript_id": transcript_id,
                    "rule_pack": f"{loaded_pack.pack.pack_id}@{loaded_pack.pack.version}",
                    "ai_provider": provider.name,
                },
            )

        extracted_wav: Path | None = None
        run_id = str(uuid.uuid4())
        run_created = False

        try:
            # 1. Validate source media
            job = self.job_repo.transition(job.id, JobStatus.VALIDATING, event_type="det_validating", progress=5.0)
            _report("validating", 5.0)
            asset = self.media_repo.get_by_id(media_asset_id)
            if asset is None:
                raise ValueError(f"Media asset not found: {media_asset_id}")

            # 2. Validate selected transcript
            tx = self.tx_repo.get_by_id(transcript_id)
            if tx is None:
                raise ValueError(f"Transcription not found: {transcript_id}")
            if tx.media_asset_id != asset.id:
                raise ValueError("Transcription does not belong to the specified media asset.")
            if tx.status not in {"completed", "review_required", "approved"}:
                raise ValueError(f"Transcription status '{tx.status}' is not eligible for detection.")

            # 3. Load transcript segments, words, and VAD intervals from SQLite
            segments = self.tx_repo.get_segments(tx.id, limit=1000)
            words = self.tx_repo.get_words(tx.id, limit=2000)
            vad_regions = self.tx_repo.get_vad_regions(asset.id, audio_stream_index=tx.audio_stream_index)
            vad_intervals = [TimeInterval(float(v["start_sec"]), float(v["end_sec"])) for v in vad_regions]

            duration_sec = float(asset.duration_sec or tx.source_duration_sec or 0.0)
            eff_track_kind = (
                audio_track_kind
                if audio_track_kind in {"mic_only", "mixed", "unknown"}
                else ("mic_only" if self.config.detection.track_is_mic_only else "mixed")
            )

            job = self.job_repo.transition(
                job.id,
                JobStatus.READY,
                event_type="det_ready",
                progress=12.0,
                media_asset_id=asset.id,
                metadata={"transcript_id": tx.id, "audio_track_kind": eff_track_kind},
            )
            job = self.job_repo.transition(job.id, JobStatus.RUNNING, event_type="det_running", progress=18.0)

            self.det_repo.create_run(
                run_id=run_id,
                media_asset_id=asset.id,
                transcript_id=tx.id,
                job_id=job.id,
                audio_stream_index=tx.audio_stream_index,
                rule_pack_id=loaded_pack.pack.pack_id,
                rule_pack_version=loaded_pack.pack.version,
                scoring_version=self.config.scoring.scoring_version,
                config_fingerprint=cfg_fp,
                transcript_fingerprint=tx.settings_fingerprint,
                media_sha256=asset.sha256,
                audio_track_kind=eff_track_kind,
                ai_provider=provider.name,
                ai_model=provider.model,
                ai_enabled=ai_on,
                duration_sec=duration_sec,
            )
            run_created = True

            # 4. Extract or load cached lightweight acoustic features (never reruns Whisper!)
            audio_features: AudioFeatureSummary | None = None
            audio_cache_hit = False
            if extract_audio:
                if cancel_event is not None and cancel_event.is_set():
                    raise OperationCancelledError("Detection cancelled before audio feature extraction.")
                cache_params = {
                    "stream_index": tx.audio_stream_index,
                    "track_kind": eff_track_kind,
                    "window_sec": self.config.detection.audio_window_sec,
                    "hop_sec": self.config.detection.audio_hop_sec,
                    "warmup_sec": self.config.detection.baseline_warmup_sec,
                    "db_delta_min": self.config.detection.baseline_db_delta_min,
                    "z_threshold": self.config.detection.baseline_z_threshold,
                    "vad_count": len(vad_regions),
                }
                cached_audio = self.cache.get(
                    file_sha256=asset.sha256,
                    operation="audio_features",
                    params=cache_params,
                    pipeline_version=AUDIO_FEATURES_VERSION,
                )
                if cached_audio is not None:
                    try:
                        audio_features = AudioFeatureSummary.from_cache_dict(cached_audio)
                        audio_cache_hit = True
                    except (KeyError, ValueError, TypeError):
                        audio_features = None

                if audio_features is None:
                    _report("extracting_audio_features", 28.0)
                    media_path = ensure_safe_contained_path(
                        self.data_dir / asset.managed_rel_path,
                        self.originals_dir,
                        label="managed media",
                    )
                    tracks = probe_audio_tracks(
                        self.config.ffmpeg.ffprobe_path,
                        media_path,
                        timeout_sec=self.config.ffmpeg.probe_timeout_sec,
                        max_output_bytes=self.config.ffmpeg.max_output_bytes,
                        resources=self.resources,
                    )
                    selected = select_audio_track(tracks, requested_stream_index=tx.audio_stream_index)
                    extracted = extract_canonical_audio(
                        ffmpeg_path=self.config.ffmpeg.ffmpeg_path,
                        media_path=media_path,
                        track=selected,
                        temp_dir=self.temp_dir,
                        duration_sec=duration_sec,
                        resources=self.resources,
                        disk_guard=self.disk_guard,
                        timeout_sec=self.config.ffmpeg.exec_timeout_sec,
                        cancel_event=cancel_event,
                    )
                    extracted_wav = extracted.wav_path
                    dc = self.config.detection
                    baseline = AdaptiveAudioBaseline(
                        warmup_sec=dc.baseline_warmup_sec,
                        min_rms=dc.baseline_min_rms,
                        alpha=dc.baseline_alpha,
                        z_threshold=dc.baseline_z_threshold,
                        db_delta_min=dc.baseline_db_delta_min,
                        db_delta_max=dc.baseline_db_delta_max,
                        min_speech_ratio=dc.baseline_min_speech_ratio,
                        hop_sec=dc.audio_hop_sec,
                    )
                    audio_features = extract_audio_features(
                        extracted.wav_path,
                        vad_regions=vad_intervals,
                        window_sec=dc.audio_window_sec,
                        hop_sec=dc.audio_hop_sec,
                        baseline=baseline,
                        track_kind=eff_track_kind,
                    )
                    self.cache.put(
                        file_sha256=asset.sha256,
                        operation="audio_features",
                        payload=audio_features.to_cache_dict(),
                        params=cache_params,
                        pipeline_version=AUDIO_FEATURES_VERSION,
                    )

            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelledError("Detection cancelled before L1 analysis.")

            # 5–8. Deterministic L1 evidence, candidates, merging, dedup & scoring
            _report("detecting_moments", 55.0)
            self.job_repo.update_progress(job.id, 55.0, event_type="det_l1_started")
            script_review = bool((tx.script_flags or {}).get("review_required"))
            det_out = detect_candidates(
                media_asset_id=asset.id,
                detection_run_id=run_id,
                duration_sec=duration_sec,
                segments=segments,
                words=words,
                vad_regions=vad_regions,
                audio_features=audio_features,
                rule_pack=loaded_pack,
                detection_cfg=self.config.detection,
                scoring_cfg=self.config.scoring,
                pause_cfg=self.config.pause,
                detected_language=tx.detected_language,
                tx_validation_status=tx.validation_status,
                tx_script_review_required=script_review,
                pipeline_version=self.config.app.version,
            )

            # 9 & 10. Optional L2 AI advisory (validates every evidence ID & quote; never mutates L1!)
            evidence_list = list(det_out.evidence)
            ev_by_id = {e.id: e for e in evidence_list}
            final_candidates: list[CandidateMoment] = []
            ai_applied_count = 0
            if ai_on and det_out.candidates:
                _report("ai_advisory", 75.0)
                self.job_repo.update_progress(job.id, 75.0, event_type="det_l2_advisory_started")
                for idx, cand in enumerate(det_out.candidates):
                    if cancel_event is not None and cancel_event.is_set():
                        raise OperationCancelledError("Detection cancelled during advisory.")
                    if idx >= self.config.advisory.max_candidates_per_run:
                        final_candidates.append(cand)
                        continue
                    win_text = " ".join(
                        str(s.get("text") or "")
                        for s in segments
                        if float(s["end_sec"]) >= cand.start_sec and float(s["start_sec"]) <= cand.end_sec
                    )
                    allowed_ids = set(cand.supporting_evidence_ids)
                    ev_summaries = [
                        {
                            "id": eid,
                            "type": ev_by_id[eid].evidence_type.value,
                            "start_sec": ev_by_id[eid].start_sec,
                            "end_sec": ev_by_id[eid].end_sec,
                            "summary": ev_by_id[eid].raw_measurement,
                        }
                        for eid in cand.supporting_evidence_ids
                        if eid in ev_by_id
                    ]
                    adv_res = provider.advise(
                        category=cand.category,
                        evidence_summaries=ev_summaries,
                        allowed_evidence_ids=allowed_ids,
                        transcript_window_text=win_text,
                    )
                    sup_ids = list(cand.supporting_evidence_ids)
                    if adv_res.applied:
                        ai_applied_count += 1
                        ai_ev = make_evidence(
                            media_asset_id=asset.id,
                            detection_run_id=run_id,
                            evidence_type=EvidenceType.CONTEXTUAL_SEQUENCE,
                            source_modality=SourceModality.ADVISORY_LLM,
                            layer=EvidenceLayer.AI_INTERPRETATION,
                            source_record_ids=list(adv_res.supporting_evidence_ids),
                            start_sec=cand.start_sec,
                            end_sec=cand.end_sec,
                            raw_measurement={
                                "provider": adv_res.provider,
                                "model": adv_res.model,
                                "context_summary": adv_res.context_summary,
                                "rejected_evidence_ids": list(adv_res.rejected_evidence_ids),
                                "rejected_quotes": list(adv_res.rejected_quotes),
                            },
                            normalized_value=None,
                            detection_method=f"advisory:{adv_res.provider}:{adv_res.model or 'none'}",
                            rule_id="l2_ai_advisory",
                            quality_state=QualityState.UNVERIFIED_ADVISORY,
                        )
                        evidence_list.append(ai_ev)
                        sup_ids.append(ai_ev.id)
                    final_candidates.append(
                        replace(
                            cand,
                            ai_advisory=adv_res.to_dict(),
                            supporting_evidence_ids=tuple(sup_ids),
                        )
                    )
            else:
                final_candidates = list(det_out.candidates)

            # Always validate evidence reference integrity before committing (even on cache hit!).
            valid_ev_ids = {e.id for e in evidence_list}
            for cand in final_candidates:
                missing_refs = [eid for eid in cand.supporting_evidence_ids if eid not in valid_ev_ids]
                if missing_refs:
                    raise RuntimeError(f"Evidence reference integrity error: missing {missing_refs}")

            elapsed = round(time.monotonic() - started, 4)
            summary = {
                **det_out.summary,
                "audio_cache_hit": audio_cache_hit,
                "ai_enabled": ai_on,
                "ai_provider": provider.name,
                "ai_model": provider.model,
                "ai_applied_count": ai_applied_count,
                "rule_pack_limitations": list(loaded_pack.pack.limitations),
            }

            # 11. Persist run atomically
            _report("persisting", 92.0)
            run_rec = self.det_repo.persist_results(
                run_id=run_id,
                evidence=evidence_list,
                candidates=final_candidates,
                merged_count=det_out.merged_count,
                processing_duration_sec=elapsed,
                summary=summary,
            )
            job = self.job_repo.transition(
                job.id,
                JobStatus.COMPLETED,
                event_type="det_completed",
                progress=100.0,
                media_asset_id=asset.id,
                metadata={
                    "detection_run_id": run_rec.id,
                    "candidate_count": run_rec.candidate_count,
                    "audio_cache_hit": audio_cache_hit,
                },
            )
            _report("completed", 100.0)
            return DetectionPipelineResult(
                run=run_rec,
                job=job,
                audio_cache_hit=audio_cache_hit,
                evidence_count=len(evidence_list),
                candidate_count=len(final_candidates),
            )
        except OperationCancelledError as exc:
            if run_created:
                self.det_repo.mark_run_status(run_id, "cancelled")
            self.job_repo.transition(
                job.id, JobStatus.CANCELLED, event_type="det_cancelled",
                error_code="cancelled", error_message=str(exc),
            )
            raise
        except Exception as exc:
            err_code = getattr(exc, "code", type(exc).__name__)
            if run_created:
                self.det_repo.mark_run_status(run_id, "failed")
            self.job_repo.transition(
                job.id, JobStatus.FAILED, event_type="det_failed",
                error_code=err_code, error_message=str(exc),
            )
            raise
        finally:
            if extracted_wav is not None:
                try:
                    extracted_wav.unlink(missing_ok=True)
                except OSError:
                    pass
