"""Versioned client/project ProcessingPolicy & honest candidate recommendation selector."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field

ContentTypeKey = Literal["general", "gaming", "podcast", "interview", "commentary"]

CONTENT_TYPE_PRESETS: dict[str, dict[str, Any]] = {
    "general": {"rule_pack_id": "general", "min_duration_sec": 12.0, "max_duration_sec": 60.0, "min_editorial_score": 45.0, "min_confidence": 0.35},
    "gaming": {"rule_pack_id": "gta_vi", "min_duration_sec": 10.0, "max_duration_sec": 55.0, "min_editorial_score": 50.0, "min_confidence": 0.35},
    "podcast": {"rule_pack_id": "podcast_interview", "min_duration_sec": 20.0, "max_duration_sec": 90.0, "min_editorial_score": 48.0, "min_confidence": 0.45},
    "interview": {"rule_pack_id": "podcast_interview", "min_duration_sec": 20.0, "max_duration_sec": 90.0, "min_editorial_score": 48.0, "min_confidence": 0.45},
    "commentary": {"rule_pack_id": "general", "min_duration_sec": 15.0, "max_duration_sec": 65.0, "min_editorial_score": 46.0, "min_confidence": 0.40},
}


class ProcessingPolicy(BaseModel):
    """Versioned, immutable policy snapshot capturing project/client choices for a run."""

    model_config = ConfigDict(extra="forbid")

    policy_key: str = Field(default="default", min_length=1, max_length=64)
    version: int = Field(default=1, ge=1)
    content_type: str = Field(default="general", min_length=1, max_length=32)
    preferred_language: str = Field(default="auto", max_length=32)
    required_output_script: Literal["auto", "latin_hinglish", "english", "devanagari"] = "auto"
    rule_pack_id: str = Field(default="general", max_length=64)
    whisper_model: str = Field(default="large-v3-turbo", max_length=32)
    enable_vad: bool = True
    enable_ai_advisory: bool = False  # Always disabled by default
    target_platform: str = Field(default="youtube_shorts", max_length=48)
    target_clip_count: int = Field(default=5, ge=0, le=200)
    min_duration_sec: float = Field(default=10.0, ge=1.0, le=300.0)
    max_duration_sec: float = Field(default=60.0, ge=2.0, le=600.0)
    min_editorial_score: float = Field(default=45.0, ge=0.0, le=100.0)
    min_confidence: float = Field(default=0.35, ge=0.0, le=1.0)
    allowed_categories: list[str] = Field(default_factory=list)
    min_separation_sec: float = Field(default=8.0, ge=0.0, le=120.0)
    brand_profile_id: str = Field(default="apex_horizon", max_length=64)
    brand_profile_version: int = Field(default=1, ge=1)
    export_profile_id: str = Field(default="youtube_shorts", max_length=64)
    layout_mode: str = Field(default="portrait_fit", max_length=32)
    profanity_masking: bool = False
    words_per_group: int = Field(default=3, ge=1, le=8)
    content_brief: str = Field(default="", max_length=2000)

    def sha256(self) -> str:
        raw = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_policy_for_project(
    *,
    project: dict[str, Any] | None,
    config_defaults: dict[str, Any],
    overrides: dict[str, Any] | None = None,
) -> ProcessingPolicy:
    """Resolve an immutable ProcessingPolicy without modifying client/project defaults."""
    content_type = str((project or {}).get("content_type") or "general").strip().lower()
    preset = CONTENT_TYPE_PRESETS.get(content_type, CONTENT_TYPE_PRESETS["general"])
    data: dict[str, Any] = {
        "policy_key": f"project_{(project or {}).get('id', 'standalone')[:12]}",
        "version": 1,
        "content_type": content_type,
        "preferred_language": str((project or {}).get("preferred_language") or "auto"),
        "required_output_script": config_defaults.get("required_output_script", "auto"),
        "rule_pack_id": preset["rule_pack_id"],
        "whisper_model": config_defaults.get("whisper_model", "large-v3-turbo"),
        "enable_vad": bool(config_defaults.get("enable_vad", True)),
        "enable_ai_advisory": False,
        "target_platform": str(((project or {}).get("target_platforms") or ["youtube_shorts"])[0]),
        "target_clip_count": int((project or {}).get("requested_clip_count") or 5),
        "min_duration_sec": float((project or {}).get("target_min_duration_sec") or preset["min_duration_sec"]),
        "max_duration_sec": float((project or {}).get("target_max_duration_sec") or preset["max_duration_sec"]),
        "min_editorial_score": float(preset["min_editorial_score"]),
        "min_confidence": float(preset["min_confidence"]),
        "brand_profile_id": str((project or {}).get("brand_profile_id") or "apex_horizon"),
        "brand_profile_version": int((project or {}).get("brand_profile_version") or 1),
        "export_profile_id": str((project or {}).get("export_profile_id") or config_defaults.get("export_profile_id", "youtube_shorts")),
        "layout_mode": str(config_defaults.get("layout_mode", "portrait_fit")),
        "profanity_masking": bool(config_defaults.get("profanity_masking", False)),
        "words_per_group": int(config_defaults.get("words_per_group", 3)),
        "content_brief": str((project or {}).get("content_brief") or ""),
    }
    if overrides:
        for k, v in overrides.items():
            if v is not None and k in ProcessingPolicy.model_fields:
                data[k] = v
    if data["max_duration_sec"] < data["min_duration_sec"]:
        data["max_duration_sec"] = data["min_duration_sec"]
    return ProcessingPolicy.model_validate(data)


@dataclass(frozen=True)
class RecommendationResult:
    recommended_ids: tuple[str, ...]
    review_only_ids: tuple[str, ...]
    reasons: dict[str, str]


def select_recommended_candidates(
    candidates: Sequence[dict[str, Any]],
    policy: ProcessingPolicy,
) -> RecommendationResult:
    """Select strong candidates without inflating scores to meet target_clip_count."""
    ranked = sorted(
        candidates,
        key=lambda c: (float(c.get("editorial_score", 0.0)), float(c.get("evidence_confidence", 0.0))),
        reverse=True,
    )
    recommended: list[str] = []
    review_only: list[str] = []
    reasons: dict[str, str] = {}
    chosen_anchors: list[float] = []
    cap = policy.target_clip_count if policy.target_clip_count > 0 else len(ranked)
    allowed_cats = {x.strip().lower() for x in policy.allowed_categories if x.strip()}

    for c in ranked:
        cid = str(c["id"])
        score = float(c.get("editorial_score", 0.0))
        conf = float(c.get("evidence_confidence", 0.0))
        dur = float(c.get("end_sec", 0.0)) - float(c.get("start_sec", 0.0))
        anchor = float(c.get("anchor_sec", c.get("start_sec", 0.0)))
        cat = str(c.get("category", "")).lower()

        if len(recommended) >= cap:
            review_only.append(cid)
            reasons[cid] = f"Target recommendation count ({cap}) reached; preserved for manual review."
            continue
        if score < policy.min_editorial_score:
            review_only.append(cid)
            reasons[cid] = f"Editorial score {score:.1f} below policy threshold {policy.min_editorial_score:.1f}; not inflated."
            continue
        if conf < policy.min_confidence:
            review_only.append(cid)
            reasons[cid] = f"Evidence confidence {conf:.2f} below policy minimum {policy.min_confidence:.2f}."
            continue
        if dur < policy.min_duration_sec or dur > policy.max_duration_sec:
            review_only.append(cid)
            reasons[cid] = f"Duration {dur:.1f}s outside policy range [{policy.min_duration_sec:.1f}, {policy.max_duration_sec:.1f}]s."
            continue
        if allowed_cats and cat not in allowed_cats:
            review_only.append(cid)
            reasons[cid] = f"Category '{cat}' excluded by project policy allowlist."
            continue
        if any(abs(anchor - prev) < policy.min_separation_sec for prev in chosen_anchors):
            review_only.append(cid)
            reasons[cid] = f"Within {policy.min_separation_sec:.1f}s of a higher-ranked candidate (anti-crowding)."
            continue

        recommended.append(cid)
        chosen_anchors.append(anchor)
        reasons[cid] = f"Recommended (score={score:.1f}, conf={conf:.2f}, dur={dur:.1f}s)."

    return RecommendationResult(
        recommended_ids=tuple(recommended),
        review_only_ids=tuple(review_only),
        reasons=reasons,
    )
