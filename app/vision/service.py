"""Orchestration services for Phase 11 candidate visual analysis, controlled model benchmarks & Nomic embeddings."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any

from app.config import AppConfig
from app.evaluation.model_registry import list_model_registry
from app.services.resources import OperationCancelledError, ResourceBusyError, ResourceManager
from app.storage.database import Database
from app.storage.paths import ensure_safe_contained_path
from app.vision.adapter import (
    ExperimentalModelBlockedError,
    OllamaVisionAdapter,
    VisualModelAdapter,
)
from app.vision.editorial import derive_visual_recommendation, resolve_frame_aliases_and_validate_claims
from app.vision.frame_sampler import FrameSamplingError, FrameSamplingService
from app.vision.prompts import (
    build_frame_aliases,
    build_text_reasoning_prompt,
    build_vision_analysis_prompt,
    resolve_content_profile_key,
)
from app.vision.repository import VisualEvidenceRepository
from app.vision.schemas import (
    SampledFrame,
    SamplingConfig,
    TEXT_REASONING_PROMPT_VERSION,
    VISION_PROMPT_VERSION,
    VisualRecommendation,
    VisualVerificationStatus,
)


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return (dot / (na * nb)) if (na > 0.0 and nb > 0.0) else 0.0


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class CandidateNotFoundError(LookupError):
    """Raised when a candidate moment cannot be found."""


class CandidateVisualAnalysisService:
    """High-level coordinator uniting FFmpeg frame sampling, replaceable VLM adapter & SQLite v9."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: Database,
        base_dir: Path,
        resources: ResourceManager | None = None,
        adapter: VisualModelAdapter | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.base_dir = base_dir.resolve()
        self.data_dir = config.resolved_data_dir(self.base_dir)
        self.originals_dir = config.resolved_media_originals_dir(self.base_dir)
        self.vision_cache_dir = config.resolved_vision_cache_dir(self.base_dir)
        self.resources = resources
        self.repo = VisualEvidenceRepository(db)
        self.adapter: VisualModelAdapter = adapter or OllamaVisionAdapter(
            base_url=config.vision.ollama_base_url,
            resources=resources,
            default_keep_alive=config.vision.keep_alive,
        )
        self.sampler = FrameSamplingService(
            ffmpeg_path=config.ffmpeg.ffmpeg_path,
            vision_cache_dir=self.vision_cache_dir,
            data_dir=self.data_dir,
        )

    def _build_sampling_config(
        self,
        *,
        max_frames: int | None = None,
        retain_audit_frames: bool | None = None,
    ) -> SamplingConfig:
        v = self.config.vision
        return SamplingConfig(
            max_frames=max_frames if max_frames is not None else v.max_frames,
            target_fps=v.target_fps,
            max_frame_width=v.max_frame_width,
            max_frame_height=v.max_frame_height,
            jpeg_quality=v.jpeg_quality,
            max_request_image_bytes=v.max_request_image_bytes,
            max_candidate_duration_sec=v.max_candidate_duration_sec,
            scene_change_threshold=v.scene_change_threshold,
            retain_audit_frames=v.retain_audit_frames if retain_audit_frames is None else retain_audit_frames,
        )

    def _generation_config(self) -> dict[str, Any]:
        v = self.config.vision
        return {
            "temperature": v.temperature,
            "num_ctx": v.num_ctx,
            "num_predict": v.num_predict,
            "think": False,
            "unload_after": True,
        }

    def _enforce_license_gate(self, model_name: str, *, allow_experimental: bool) -> None:
        registry = {m["model_name"]: m for m in list_model_registry(self.db)}
        entry = registry.get(model_name)
        if entry and entry["verification_status"] == "NEEDS_REVIEW":
            if not (allow_experimental or self.config.vision.allow_experimental_models):
                raise ExperimentalModelBlockedError(
                    f"Model '{model_name}' is marked NEEDS_REVIEW for commercial provenance/licensing. "
                    "Pass allow_experimental=true only for controlled experimental benchmarking."
                )

    def _load_candidate_context(self, candidate_id: str) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            cand = conn.execute("SELECT * FROM candidate_moments WHERE id = ?;", (candidate_id,)).fetchone()
            if cand is None:
                raise CandidateNotFoundError(f"Candidate not found: {candidate_id}")
            media = conn.execute("SELECT * FROM media_assets WHERE id = ?;", (cand["media_asset_id"],)).fetchone()
            if media is None:
                raise CandidateNotFoundError("Media asset for candidate not found.")
            ev_ids = json.loads(cand["supporting_evidence_ids_json"] or "[]")
            ev_rows = []
            if ev_ids:
                ph = ",".join("?" for _ in ev_ids)
                ev_rows = conn.execute(
                    f"SELECT id, evidence_type, start_sec, end_sec, raw_measurement_json, detection_method FROM candidate_evidence WHERE id IN ({ph});",
                    ev_ids,
                ).fetchall()
            run_row = conn.execute("SELECT transcript_id FROM detection_runs WHERE id = ?;", (cand["detection_run_id"],)).fetchone()
            tx_text = ""
            if run_row is not None and run_row["transcript_id"]:
                segs = conn.execute(
                    "SELECT text FROM transcript_segments WHERE transcription_id = ? AND end_sec >= ? AND start_sec <= ? ORDER BY start_sec ASC;",
                    (run_row["transcript_id"], float(cand["start_sec"]) - 3.0, float(cand["end_sec"]) + 3.0),
                ).fetchall()
                tx_text = " ".join(str(s["text"]) for s in segs).strip()
        media_abs = ensure_safe_contained_path(
            self.data_dir / str(media["managed_rel_path"]),
            self.originals_dir,
            label="candidate media asset",
        )
        ev_summaries = [
            {
                "id": str(r["id"]),
                "type": str(r["evidence_type"]),
                "start_sec": round(float(r["start_sec"]), 3),
                "end_sec": round(float(r["end_sec"]), 3),
                "method": str(r["detection_method"]),
            }
            for r in ev_rows
        ]
        ev_ts = [float(r["start_sec"] + r["end_sec"]) / 2.0 for r in ev_rows]
        return {
            "candidate": dict(cand),
            "media": dict(media),
            "media_path": media_abs,
            "evidence_summaries": ev_summaries,
            "evidence_timestamps": ev_ts,
            "transcript_window": tx_text,
        }

    def _run_with_frames(
        self,
        *,
        ctx: dict[str, Any],
        frames: list[SampledFrame],
        model_name: str,
        content_type: str,
        sampling_cfg: SamplingConfig,
        gen_cfg: dict[str, Any],
        dataset_id: str | None,
        is_synthetic: bool,
        run_id: str,
        copy_frames_from: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        cand = ctx["candidate"]
        media = ctx["media"]
        tx_hash = _sha256_text(ctx["transcript_window"])
        eff_frames = frames
        if copy_frames_from and frames:
            # Give each comparison run its own frame IDs while preserving identical JPEG bytes & SHA-256!
            run_dir = ensure_safe_contained_path(
                self.vision_cache_dir / run_id, self.vision_cache_dir, label="comparison frame dir"
            )
            run_dir.mkdir(parents=True, exist_ok=True)
            copied: list[SampledFrame] = []
            for f in frames:
                src = Path(f.abs_path)
                dst = run_dir / src.name
                if src.is_file():
                    shutil.copy2(src, dst)
                copied.append(
                    f.model_copy(
                        update={
                            "id": str(uuid.uuid4()),
                            "abs_path": str(dst.resolve()),
                            "rel_path": dst.resolve().relative_to(self.data_dir).as_posix(),
                        }
                    )
                )
            eff_frames = copied

        frame_hashes = [f.sha256 for f in eff_frames]
        cap = self.adapter.inspect_capabilities(model_name)
        self.repo.create_visual_run(
            {
                "id": run_id,
                "candidate_id": str(cand["id"]),
                "media_asset_id": str(media["id"]),
                "dataset_id": dataset_id,
                "content_type": content_type,
                "prompt_version": VISION_PROMPT_VERSION,
                "sampling_config": sampling_cfg.model_dump(),
                "model_name": model_name,
                "model_digest": cap.digest if cap else "",
                "model_tag": model_name,
                "quantization": cap.quantization if cap else "",
                "generation_config": gen_cfg,
                "input_transcript_hash": tx_hash,
                "input_frame_hashes": frame_hashes,
                "status": "running",
                "is_synthetic": is_synthetic,
            }
        )
        self.repo.save_sampled_frames(run_id, eff_frames)

        if len(eff_frames) < 2:
            rec, reason = derive_visual_recommendation(output=None, frame_count=len(eff_frames), schema_valid=False)
            return self.repo.finalize_visual_run(
                run_id,
                status="completed",
                verification_status=VisualVerificationStatus.INSUFFICIENT_VISUAL_EVIDENCE.value,
                recommendation=rec.value,
                visual_confidence="insufficient",
                recommendation_reason=reason,
                parse_valid=False,
                schema_valid=False,
            )

        alias_to_frame, fid_to_alias = build_frame_aliases(eff_frames)
        sys_p, user_p = build_vision_analysis_prompt(
            content_type=content_type,
            candidate_category=str(cand["category"]),
            start_sec=float(cand["start_sec"]),
            end_sec=float(cand["end_sec"]),
            frames=eff_frames,
            transcript_window=ctx["transcript_window"],
            evidence_summaries=ctx["evidence_summaries"],
            frame_id_to_alias=fid_to_alias,
        )

        try:
            inf = self.adapter.analyze_frames(
                model_name=model_name,
                system_prompt=sys_p,
                user_prompt=user_p,
                image_paths=[Path(f.abs_path) for f in eff_frames],
                generation_config=gen_cfg,
                timeout_sec=self.config.vision.inference_timeout_sec,
                cancel_event=cancel_event,
            )
        except OperationCancelledError:
            self.sampler.cleanup_run_frames(run_id, eff_frames)
            self.repo.mark_frames_cleaned(run_id)
            return self.repo.finalize_visual_run(
                run_id,
                status="cancelled",
                verification_status=VisualVerificationStatus.INSUFFICIENT_VISUAL_EVIDENCE.value,
                recommendation=VisualRecommendation.NEEDS_VISUAL_REVIEW.value,
                visual_confidence="insufficient",
                recommendation_reason="Visual analysis cancelled cooperatively.",
                error_code="cancelled",
                error_message="Cancelled by operator.",
            )
        except ResourceBusyError as exc:
            return self.repo.finalize_visual_run(
                run_id,
                status="deferred_resource",
                verification_status=VisualVerificationStatus.INSUFFICIENT_VISUAL_EVIDENCE.value,
                recommendation=VisualRecommendation.NEEDS_VISUAL_REVIEW.value,
                visual_confidence="insufficient",
                recommendation_reason="Heavy compute resource busy; deferred safely without impacting active jobs.",
                error_code="resource_busy",
                error_message=str(exc)[:300],
            )
        finally:
            if gen_cfg.get("unload_after", True):
                self.adapter.unload_model(model_name)

        claims_rows: list[dict[str, Any]] = []
        unsupported_n = 0
        resolved_out = inf.parsed_output
        if inf.parsed_output is not None and inf.schema_valid:
            resolved_out, claims_rows, unsupported_n, _alias_stats = resolve_frame_aliases_and_validate_claims(
                inf.parsed_output,
                alias_to_frame=alias_to_frame,
            )
        rec, reason = derive_visual_recommendation(
            output=resolved_out,
            frame_count=len(eff_frames),
            schema_valid=inf.schema_valid,
            unsupported_claim_count=unsupported_n,
        )

        if not sampling_cfg.retain_audit_frames:
            self.sampler.cleanup_run_frames(run_id, eff_frames)
            self.repo.mark_frames_cleaned(run_id)

        return self.repo.finalize_visual_run(
            run_id,
            status="completed" if inf.ok else "failed",
            verification_status=(
                resolved_out.event_verification.status.value
                if resolved_out is not None
                else VisualVerificationStatus.INSUFFICIENT_VISUAL_EVIDENCE.value
            ),
            recommendation=rec.value,
            visual_confidence=(
                resolved_out.event_verification.confidence_category.value
                if resolved_out is not None
                else "insufficient"
            ),
            recommendation_reason=reason,
            scene_type=(
                resolved_out.scene_understanding.primary_scene_type.value
                if resolved_out is not None
                else "unknown"
            ),
            reaction_visible=(
                resolved_out.reaction_analysis.visible_reaction_present
                if resolved_out is not None
                else None
            ),
            context_needed=(
                resolved_out.reaction_analysis.more_context_needed
                if resolved_out is not None
                else "unknown"
            ),
            structured_output=resolved_out.model_dump() if resolved_out is not None else {},
            raw_response_redacted=inf.raw_response,
            parse_valid=inf.parse_valid,
            schema_valid=inf.schema_valid,
            error_code=inf.error_code,
            error_message=inf.error_message,
            inference_duration_sec=inf.inference_duration_sec,
            load_duration_sec=inf.load_duration_sec,
            prompt_eval_count=inf.prompt_eval_count,
            eval_count=inf.eval_count,
            peak_vram_mb=inf.peak_vram_mb,
            peak_ram_used_mb=inf.peak_ram_used_mb,
            model_digest=inf.model_digest,
            ollama_version=inf.ollama_version,
            quantization=cap.quantization if cap else "",
            claims=claims_rows,
        )

    def analyze_candidate(
        self,
        candidate_id: str,
        *,
        model_name: str | None = None,
        content_type: str | None = None,
        dataset_id: str | None = None,
        allow_experimental: bool = False,
        max_frames: int | None = None,
        retain_audit_frames: bool | None = None,
        is_synthetic: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        target_model = (model_name or self.config.vision.default_model).strip()
        self._enforce_license_gate(target_model, allow_experimental=allow_experimental)
        ctx = self._load_candidate_context(candidate_id)
        profile_key = resolve_content_profile_key(content_type)
        sampling_cfg = self._build_sampling_config(max_frames=max_frames, retain_audit_frames=retain_audit_frames)
        gen_cfg = self._generation_config()

        # Never sacrifice active live recording for heavy visual reasoning!
        if self.repo.has_active_capture_session():
            run_id = str(uuid.uuid4())
            self.repo.create_visual_run(
                {
                    "id": run_id,
                    "candidate_id": candidate_id,
                    "media_asset_id": str(ctx["media"]["id"]),
                    "dataset_id": dataset_id,
                    "content_type": profile_key,
                    "model_name": target_model,
                    "status": "deferred_resource",
                    "recommendation_reason": "Deferred because an active live acquisition session is running.",
                    "is_synthetic": is_synthetic,
                }
            )
            return self.repo.finalize_visual_run(
                run_id,
                status="deferred_resource",
                verification_status=VisualVerificationStatus.INSUFFICIENT_VISUAL_EVIDENCE.value,
                recommendation=VisualRecommendation.NEEDS_VISUAL_REVIEW.value,
                visual_confidence="insufficient",
                recommendation_reason="Active live capture session detected; visual analysis deferred to protect live recording.",
                error_code="deferred_live_capture",
                error_message="Resume visual analysis after live capture ends.",
            )

        run_id = str(uuid.uuid4())
        try:
            frames = self.sampler.extract_candidate_frames(
                run_id=run_id,
                media_path=ctx["media_path"],
                start_sec=float(ctx["candidate"]["start_sec"]),
                end_sec=float(ctx["candidate"]["end_sec"]),
                media_duration_sec=float(ctx["media"].get("duration_sec") or 0.0),
                evidence_timestamps=ctx["evidence_timestamps"],
                cfg=sampling_cfg,
                cancel_event=cancel_event,
            )
        except FrameSamplingError as exc:
            self.repo.create_visual_run(
                {
                    "id": run_id,
                    "candidate_id": candidate_id,
                    "media_asset_id": str(ctx["media"]["id"]),
                    "dataset_id": dataset_id,
                    "content_type": profile_key,
                    "model_name": target_model,
                    "status": "failed",
                    "is_synthetic": is_synthetic,
                }
            )
            return self.repo.finalize_visual_run(
                run_id,
                status="failed",
                verification_status=VisualVerificationStatus.INSUFFICIENT_VISUAL_EVIDENCE.value,
                recommendation=VisualRecommendation.INSUFFICIENT_FRAMES.value,
                visual_confidence="insufficient",
                recommendation_reason="FFmpeg frame sampling failed.",
                error_code="frame_sampling_failed",
                error_message=str(exc),
            )
        return self._run_with_frames(
            ctx=ctx,
            frames=frames,
            model_name=target_model,
            content_type=profile_key,
            sampling_cfg=sampling_cfg,
            gen_cfg=gen_cfg,
            dataset_id=dataset_id,
            is_synthetic=is_synthetic,
            run_id=run_id,
            cancel_event=cancel_event,
        )


class ModelBenchmarkService:
    """Controlled sequential side-by-side comparison (identical inputs, zero concurrent loads)."""

    def __init__(self, visual_service: CandidateVisualAnalysisService) -> None:
        self.vs = visual_service

    def compare_vision_models(
        self,
        candidate_id: str,
        *,
        model_a: str = "qwen3-vl:4b",
        model_b: str = "qwen3.5:4b",
        content_type: str | None = None,
        dataset_id: str | None = None,
        allow_experimental: bool = False,
        max_frames: int | None = None,
        is_synthetic: bool = False,
    ) -> dict[str, Any]:
        self.vs._enforce_license_gate(model_a, allow_experimental=allow_experimental)
        self.vs._enforce_license_gate(model_b, allow_experimental=allow_experimental)
        ctx = self.vs._load_candidate_context(candidate_id)
        profile_key = resolve_content_profile_key(content_type)
        sampling_cfg = self.vs._build_sampling_config(max_frames=max_frames, retain_audit_frames=True)
        gen_cfg = {**self.vs._generation_config(), "unload_after": True}

        run_a_id = str(uuid.uuid4())
        run_b_id = str(uuid.uuid4())
        # Extract frames ONCE so both models receive strictly identical image bytes & timestamps!
        frames_a = self.vs.sampler.extract_candidate_frames(
            run_id=run_a_id,
            media_path=ctx["media_path"],
            start_sec=float(ctx["candidate"]["start_sec"]),
            end_sec=float(ctx["candidate"]["end_sec"]),
            media_duration_sec=float(ctx["media"].get("duration_sec") or 0.0),
            evidence_timestamps=ctx["evidence_timestamps"],
            cfg=sampling_cfg,
        )
        tx_hash = _sha256_text(ctx["transcript_window"])
        fp_payload = {
            "candidate_id": candidate_id,
            "content_type": profile_key,
            "prompt_version": VISION_PROMPT_VERSION,
            "sampling_version": sampling_cfg.version,
            "frame_hashes": [f.sha256 for f in frames_a],
            "frame_timestamps": [f.timestamp_sec for f in frames_a],
            "transcript_hash": tx_hash,
            "generation_config": gen_cfg,
        }
        input_fp = _sha256_text(json.dumps(fp_payload, sort_keys=True))

        # STRICT SEQUENTIAL INFERENCE: run A -> unload -> run B -> unload!
        res_a = self.vs._run_with_frames(
            ctx=ctx, frames=frames_a, model_name=model_a, content_type=profile_key,
            sampling_cfg=sampling_cfg, gen_cfg=gen_cfg, dataset_id=dataset_id,
            is_synthetic=is_synthetic, run_id=run_a_id, copy_frames_from=False,
        )
        self.vs.adapter.unload_model(model_a)
        res_b = self.vs._run_with_frames(
            ctx=ctx, frames=frames_a, model_name=model_b, content_type=profile_key,
            sampling_cfg=sampling_cfg, gen_cfg=gen_cfg, dataset_id=dataset_id,
            is_synthetic=is_synthetic, run_id=run_b_id, copy_frames_from=True,
        )
        self.vs.adapter.unload_model(model_b)

        identical = (res_a["input_frame_hashes"] == res_b["input_frame_hashes"]) and (
            res_a["input_transcript_hash"] == res_b["input_transcript_hash"]
        )
        # Check optional human review agreement if a dataset review exists.
        human_dec = None
        if dataset_id:
            with self.vs.db.read_connection() as conn:
                hr = conn.execute(
                    "SELECT decision FROM eval_candidate_reviews WHERE dataset_id = ? AND candidate_id = ? ORDER BY updated_at DESC LIMIT 1;",
                    (dataset_id, candidate_id),
                ).fetchone()
                human_dec = str(hr[0]) if hr else None

        def _summarize(r: dict[str, Any]) -> dict[str, Any]:
            unsupported = sum(1 for c in r.get("claims", []) if not c.get("verified_refs"))
            return {
                "run_id": r["id"],
                "status": r["status"],
                "model_digest": r["model_digest"],
                "quantization": r["quantization"],
                "verification_status": r["verification_status"],
                "recommendation": r["recommendation"],
                "visual_confidence": r["visual_confidence"],
                "parse_valid": r["parse_valid"],
                "schema_valid": r["schema_valid"],
                "claim_count": len(r.get("claims", [])),
                "unsupported_claim_count": unsupported,
                "resolved_frame_refs": sum(len(c.get("supporting_frame_ids", [])) for c in r.get("claims", [])) + len(((r.get("structured_output") or {}).get("event_verification") or {}).get("supporting_frame_ids", [])),
                "inference_duration_sec": r["inference_duration_sec"],
                "load_duration_sec": r["load_duration_sec"],
                "prompt_eval_count": r["prompt_eval_count"],
                "eval_count": r["eval_count"],
                "peak_vram_mb": r["peak_vram_mb"],
                "peak_ram_used_mb": r["peak_ram_used_mb"],
                "error_code": r["error_code"],
            }

        both_ok = res_a["status"] == "completed" and res_b["status"] == "completed"
        status = "synthetic_only" if (both_ok and is_synthetic) else ("completed" if both_ok else "partial")
        if res_a["status"] != "completed" and res_b["status"] != "completed":
            status = "failed"

        return self.vs.repo.save_comparison(
            {
                "comparison_kind": "vision",
                "candidate_id": candidate_id,
                "dataset_id": dataset_id,
                "content_type": profile_key,
                "prompt_version": VISION_PROMPT_VERSION,
                "input_fingerprint": input_fp,
                "model_a_name": model_a,
                "model_a_run_id": res_a["id"],
                "model_b_name": model_b,
                "model_b_run_id": res_b["id"],
                "status": status,
                "is_synthetic": is_synthetic,
                "identical_inputs_verified": identical,
                "metrics": {
                    "frame_count": len(frames_a),
                    "agreement_on_verification": res_a["verification_status"] == res_b["verification_status"],
                    "agreement_on_recommendation": res_a["recommendation"] == res_b["recommendation"],
                    "human_review_decision": human_dec,
                    "model_a": _summarize(res_a),
                    "model_b": _summarize(res_b),
                    "winner_declared": None,
                    "winner_note": "No winner declared from single/synthetic comparison; require >=30 real-media human reviews per content type.",
                },
                "notes": "Controlled sequential comparison using identical extracted frames, timestamps, transcript & prompt.",
            }
        )

    def compare_text_models(
        self,
        candidate_id: str,
        *,
        model_a: str = "nanbeige/Nanbeige4.3-3B:q4_k_m",
        model_b: str = "ornith-1.5:9b",
        dataset_id: str | None = None,
        allow_experimental: bool = False,
        is_synthetic: bool = False,
    ) -> dict[str, Any]:
        self.vs._enforce_license_gate(model_a, allow_experimental=allow_experimental)
        self.vs._enforce_license_gate(model_b, allow_experimental=allow_experimental)
        ctx = self.vs._load_candidate_context(candidate_id)
        cand = ctx["candidate"]
        sys_p, user_p = build_text_reasoning_prompt(
            content_type="general",
            candidate_category=str(cand["category"]),
            start_sec=float(cand["start_sec"]),
            end_sec=float(cand["end_sec"]),
            transcript_window=ctx["transcript_window"],
            evidence_summaries=ctx["evidence_summaries"],
        )
        gen_cfg = {"temperature": 0.1, "num_ctx": 4096, "num_predict": 600, "think": False, "unload_after": True}
        fp = _sha256_text(sys_p + "\n" + user_p)

        ra = self.vs.adapter.generate_text(
            model_name=model_a, system_prompt=sys_p, user_prompt=user_p,
            generation_config=gen_cfg, timeout_sec=self.vs.config.vision.inference_timeout_sec,
        )
        self.vs.adapter.unload_model(model_a)
        rb = self.vs.adapter.generate_text(
            model_name=model_b, system_prompt=sys_p, user_prompt=user_p,
            generation_config=gen_cfg, timeout_sec=self.vs.config.vision.inference_timeout_sec,
        )
        self.vs.adapter.unload_model(model_b)

        def _sum_txt(r) -> dict[str, Any]:
            return {
                "ok": r.ok, "model_digest": r.model_digest, "parse_valid": r.parse_valid,
                "schema_valid": r.schema_valid, "inference_duration_sec": r.inference_duration_sec,
                "load_duration_sec": r.load_duration_sec, "prompt_eval_count": r.prompt_eval_count,
                "eval_count": r.eval_count, "peak_vram_mb": r.peak_vram_mb, "peak_ram_used_mb": r.peak_ram_used_mb,
                "output": r.parsed_output.model_dump() if r.parsed_output else None, "error_code": r.error_code,
            }

        both_ok = ra.ok and rb.ok
        return self.vs.repo.save_comparison(
            {
                "comparison_kind": "text_reasoning",
                "candidate_id": candidate_id,
                "dataset_id": dataset_id,
                "content_type": "general",
                "prompt_version": TEXT_REASONING_PROMPT_VERSION,
                "input_fingerprint": fp,
                "model_a_name": model_a,
                "model_b_name": model_b,
                "status": "synthetic_only" if (both_ok and is_synthetic) else ("completed" if both_ok else "partial"),
                "is_synthetic": is_synthetic,
                "identical_inputs_verified": True,
                "metrics": {
                    "experimental_needs_review_used": allow_experimental,
                    "model_a": _sum_txt(ra),
                    "model_b": _sum_txt(rb),
                    "winner_declared": None,
                },
                "notes": "Experimental controlled sequential text-reasoning comparison (Ornith remains NEEDS_REVIEW).",
            }
        )


class EmbeddingService:
    """Retains nomic-embed-text:latest strictly for semantic retrieval (never duplicate/quality classification alone)."""

    def __init__(self, *, config: AppConfig, db: Database, adapter: VisualModelAdapter) -> None:
        self.config = config
        self.db = db
        self.repo = VisualEvidenceRepository(db)
        self.adapter = adapter
        self.model_name = config.vision.embedding_model

    def index_sources(self, *, source_kind: str, source_ids: list[str]) -> dict[str, Any]:
        texts: list[str] = []
        valid_ids: list[str] = []
        with self.db.read_connection() as conn:
            for sid in source_ids:
                if source_kind == "candidate":
                    row = conn.execute("SELECT title, description FROM candidate_moments WHERE id = ?;", (sid,)).fetchone()
                    if row is not None:
                        txt = f"{row['title']}. {row['description']}".strip()
                        if txt:
                            valid_ids.append(sid)
                            texts.append(txt)
                else:
                    row = conn.execute("SELECT text FROM transcript_segments WHERE id = ?;", (sid,)).fetchone()
                    if row is not None and str(row["text"]).strip():
                        valid_ids.append(sid)
                        texts.append(str(row["text"]).strip())
        if not valid_ids:
            return {"indexed": 0, "model_name": self.model_name, "dimensions": None}
        vectors, digest = self.adapter.embed_texts(model_name=self.model_name, texts=texts)
        dims = len(vectors[0]) if vectors else None
        for sid, txt, vec in zip(valid_ids, texts, vectors):
            self.repo.upsert_embedding(
                source_kind=source_kind, source_id=sid, model_name=self.model_name,
                model_digest=digest, vector=vec, text_sha256=_sha256_text(txt),
            )
        return {"indexed": len(valid_ids), "model_name": self.model_name, "model_digest": digest, "dimensions": dims}

    def search_similar(
        self,
        *,
        query_text: str,
        source_kind: str = "candidate",
        top_k: int = 5,
        min_cosine: float = 0.2,
    ) -> dict[str, Any]:
        vecs, digest = self.adapter.embed_texts(model_name=self.model_name, texts=[query_text])
        if not vecs:
            return {"model_name": self.model_name, "dimensions": None, "matches": []}
        qv = vecs[0]
        rows = self.repo.list_embeddings(source_kind, self.model_name)
        scored = []
        for r in rows:
            sim = _cosine(qv, r["vector"])
            if sim >= min_cosine:
                scored.append({"source_id": r["source_id"], "cosine_similarity": round(sim, 4)})
        scored.sort(key=lambda x: -x["cosine_similarity"])
        return {
            "model_name": self.model_name,
            "model_digest": digest,
            "dimensions": len(qv),
            "advisory_only": True,
            "note": "Semantic similarity is NOT editorial quality and never classifies duplicates alone.",
            "matches": scored[:top_k],
        }
