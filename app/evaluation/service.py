"""Phase 10 EvaluationService coordinating reproducible benchmarks & safe metadata-only exports."""

from __future__ import annotations

import platform
import time
from typing import Any

from app import __version__
from app.config import AppConfig
from app.evaluation.metrics import compute_benchmark_metrics
from app.evaluation.model_registry import list_model_registry, refresh_ollama_presence, seed_model_registry
from app.evaluation.repository import EvaluationNotFoundError, EvaluationRepository
from app.storage.database import Database


class EvaluationService:
    """Executes reproducible, immutable editorial quality benchmarks without loading AI models."""

    def __init__(self, *, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db
        self.repo = EvaluationRepository(db)
        self.repo.seed_profiles()
        seed_model_registry(db)

    def _hardware_snapshot(self) -> dict[str, Any]:
        return {
            "os": f"{platform.system()} {platform.release()}",
            "arch": platform.machine(),
            "python": platform.python_version(),
        }

    def run_benchmark(
        self,
        dataset_id: str,
        *,
        detection_run_id: str | None = None,
        iou_thresholds: list[float] | None = None,
        k_values: list[int] | None = None,
        min_gold_coverage: float = 0.5,
        freeze_dataset: bool = True,
        case_sensitive_wer: bool = False,
        strip_punctuation_wer: bool = True,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        ds = self.repo.get_dataset(dataset_id)
        if ds is None:
            raise EvaluationNotFoundError(f"Evaluation dataset not found: {dataset_id}")

        media_ids = [str(m["media_asset_id"]) for m in ds["media"]]
        source_hashes = {str(m["media_asset_id"]): str(m["source_sha256"]) for m in ds["media"]}
        total_dur = sum(float(m.get("duration_sec") or 0.0) for m in ds["media"])

        candidates: list[dict[str, Any]] = []
        ruleset_ver = ""
        scoring_ver = ""
        tx_model_rev = ""
        ai_adv: dict[str, Any] = {"enabled": False, "provider": "disabled"}

        with self.db.read_connection() as conn:
            if detection_run_id:
                c_rows = conn.execute("SELECT * FROM candidate_moments WHERE detection_run_id = ?;", (detection_run_id,)).fetchall()
                d_row = conn.execute("SELECT * FROM detection_runs WHERE id = ?;", (detection_run_id,)).fetchone()
                if d_row is not None:
                    ruleset_ver = f"{d_row['rule_pack_id']}@{d_row['rule_pack_version']}"
                    scoring_ver = str(d_row["scoring_version"])
                    ai_adv = {"enabled": bool(d_row["ai_enabled"]), "provider": str(d_row["ai_provider"]), "model": d_row["ai_model"]}
                    tx_row = conn.execute("SELECT model_name, model_revision FROM transcriptions WHERE id = ?;", (d_row["transcript_id"],)).fetchone()
                    if tx_row is not None:
                        tx_model_rev = f"{tx_row['model_name']}@{tx_row['model_revision']}"
            elif media_ids:
                ph = ",".join("?" for _ in media_ids)
                c_rows = conn.execute(f"SELECT * FROM candidate_moments WHERE media_asset_id IN ({ph});", media_ids).fetchall()
            else:
                c_rows = []
            candidates = [dict(r) for r in c_rows]

            rubric_rows = conn.execute("SELECT * FROM eval_rubric_ratings WHERE dataset_id = ?;", (dataset_id,)).fetchall()
            rubrics = [dict(r) for r in rubric_rows]

            cap_ov_n = 0
            crop_kf_n = 0
            rev_total_n = 0
            rev_fail_n = 0
            del_total_n = 0
            del_fail_n = 0
            if media_ids:
                ph = ",".join("?" for _ in media_ids)
                cap_ov_n = int(conn.execute(f"SELECT COUNT(*) FROM caption_overrides co JOIN clip_work_items w ON w.id = co.work_item_id WHERE w.media_asset_id IN ({ph});", media_ids).fetchone()[0])
                crop_kf_n = int(conn.execute(f"SELECT COUNT(*) FROM crop_keyframes ck JOIN clip_work_items w ON w.id = ck.work_item_id WHERE w.media_asset_id IN ({ph});", media_ids).fetchone()[0])
                rev_total_n = int(conn.execute(f"SELECT COUNT(*) FROM render_revisions r JOIN render_specs s ON s.id = r.render_spec_id WHERE s.media_asset_id IN ({ph});", media_ids).fetchone()[0])
                rev_fail_n = int(conn.execute(f"SELECT COUNT(*) FROM render_revisions r JOIN render_specs s ON s.id = r.render_spec_id WHERE s.media_asset_id IN ({ph}) AND r.status = 'failed';", media_ids).fetchone()[0])

        eff_ious = iou_thresholds or [0.15, 0.25, 0.4, 0.5]
        eff_ks = k_values or [1, 3, 5, 10]
        metrics = compute_benchmark_metrics(
            candidates=candidates,
            gold_annotations=ds["annotations"],
            human_reviews=ds["reviews"],
            rubric_ratings=rubrics,
            transcript_corrections=ds["transcript_corrections"],
            source_duration_sec=total_dur,
            iou_thresholds=eff_ious,
            k_values=eff_ks,
            min_gold_coverage=min_gold_coverage,
            caption_override_count=cap_ov_n,
            crop_keyframe_count=crop_kf_n,
            render_revision_count=rev_total_n,
            render_failed_count=rev_fail_n,
            delivery_total_count=del_total_n,
            delivery_failed_count=del_fail_n,
            case_sensitive_wer=case_sensitive_wer,
            strip_punctuation_wer=strip_punctuation_wer,
        )

        # Safe non-secret config snapshot (never includes API keys or passwords!)
        cfg_snap = {
            "detection_rule_pack": self.config.detection.default_rule_pack,
            "scoring_version": self.config.scoring.scoring_version,
            "scoring_weights": self.config.scoring.weights.model_dump(),
            "whisper_default_model": self.config.transcription.default_model,
            "advisory_enabled": self.config.advisory.enabled,
            "advisory_provider": self.config.advisory.provider,
        }
        return self.repo.save_benchmark_run(
            {
                "dataset_id": dataset_id,
                "dataset_version": ds["version"],
                "content_type": ds["content_type"],
                "detection_run_id": detection_run_id,
                "app_version": __version__,
                "ruleset_version": ruleset_ver,
                "scoring_version": scoring_ver or self.config.scoring.scoring_version,
                "transcription_model_revision": tx_model_rev,
                "ai_advisory": ai_adv,
                "config_snapshot": cfg_snap,
                "hardware": self._hardware_snapshot(),
                "eval_params": {
                    "iou_thresholds": eff_ious,
                    "k_values": eff_ks,
                    "min_gold_coverage_for_match": min_gold_coverage,
                    "case_sensitive_wer": case_sensitive_wer,
                    "strip_punctuation_wer": strip_punctuation_wer,
                },
                "source_hashes": source_hashes,
                "metrics": metrics,
                "is_synthetic": ds["is_synthetic"],
                "execution_sec": time.monotonic() - t0,
                "freeze_dataset": freeze_dataset,
            }
        )

    def compare_benchmarks(self, run_id_a: str, run_id_b: str) -> dict[str, Any]:
        a = self.repo.get_benchmark_run(run_id_a)
        b = self.repo.get_benchmark_run(run_id_b)
        if a is None or b is None:
            raise EvaluationNotFoundError("One or both benchmark runs not found.")
        return {
            "run_a": a,
            "run_b": b,
            "same_dataset_version": (a["dataset_id"] == b["dataset_id"] and a["dataset_version"] == b["dataset_version"]),
            "same_source_hashes": (a["source_hashes"] == b["source_hashes"]),
            "note": "Always confirm same_dataset_version and same_source_hashes before attributing metric deltas to rules/models.",
        }

    def export_benchmark_json(self, run_id: str) -> dict[str, Any]:
        """Metadata-only benchmark export (NEVER embeds video/audio media bytes)."""
        run = self.repo.get_benchmark_run(run_id)
        if run is None:
            raise EvaluationNotFoundError("Benchmark run not found.")
        return {"export_schema_version": 1, "includes_media_bytes": False, "benchmark": run}

    def get_model_audit(self, *, refresh_ollama: bool = False) -> list[dict[str, Any]]:
        if refresh_ollama:
            return refresh_ollama_presence(self.db, base_url=self.config.advisory.ollama_base_url)
        return list_model_registry(self.db)
