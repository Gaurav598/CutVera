"""Versioned, strongly typed Evidence contract enforcing provenance & layer separation."""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

EVIDENCE_SCHEMA_VERSION = 1


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class EvidenceType(str, Enum):
    AUDIO_INTENSITY_ANOMALY = "audio_intensity_anomaly"
    VOCAL_ACTIVITY_CHANGE = "vocal_activity_change"
    SPEECH_DENSITY_CHANGE = "speech_density_change"
    SPEECH_REACTION_PATTERN = "speech_reaction_pattern"
    TRANSCRIPT_EVENT_CUE = "transcript_event_cue"
    REPEATED_PHRASE_EMPHASIS = "repeated_phrase_emphasis"
    SPEECH_BURST = "speech_burst"
    CONTEXTUAL_SEQUENCE = "contextual_sequence"
    INDEPENDENT_CORROBORATION = "independent_corroboration"


class SourceModality(str, Enum):
    AUDIO_SIGNAL = "audio_signal"
    VAD = "vad"
    TRANSCRIPT = "transcript"
    MULTI_MODAL = "multi_modal"
    ADVISORY_LLM = "advisory_llm"


class EvidenceLayer(str, Enum):
    """Explicit epistemic distinction — LLM interpretations are never deterministic evidence."""

    RAW_OBSERVATION = "raw_observation"
    DERIVED_FEATURE = "derived_feature"
    AI_INTERPRETATION = "ai_interpretation"
    EDITORIAL_RECOMMENDATION = "editorial_recommendation"


class QualityState(str, Enum):
    VERIFIED = "verified"
    UNCERTAIN_MIXED_TRACK = "uncertain_mixed_track"
    LOW_TRANSCRIPT_QUALITY = "low_transcript_quality"
    SCRIPT_REVIEW_REQUIRED = "script_review_required"
    MISSING_DATA = "missing_data"
    UNVERIFIED_ADVISORY = "unverified_advisory"


# Correlated evidence shares a group so e.g. audio intensity + speech burst loudness
# cannot masquerade as independent corroboration.
EVIDENCE_CORRELATION_GROUP: dict[EvidenceType, str] = {
    EvidenceType.AUDIO_INTENSITY_ANOMALY: "audio_loudness",
    EvidenceType.VOCAL_ACTIVITY_CHANGE: "speech_activity",
    EvidenceType.SPEECH_DENSITY_CHANGE: "speech_tempo",
    EvidenceType.SPEECH_BURST: "speech_tempo",
    EvidenceType.SPEECH_REACTION_PATTERN: "transcript_reaction",
    EvidenceType.TRANSCRIPT_EVENT_CUE: "transcript_cue",
    EvidenceType.REPEATED_PHRASE_EMPHASIS: "transcript_emphasis",
    EvidenceType.CONTEXTUAL_SEQUENCE: "context_structure",
    EvidenceType.INDEPENDENT_CORROBORATION: "corroboration_meta",
}

# Only truly distinct sensory/semantic families count as independent corroboration.
INDEPENDENT_FAMILIES: dict[EvidenceType, str] = {
    EvidenceType.AUDIO_INTENSITY_ANOMALY: "acoustic_energy",
    EvidenceType.VOCAL_ACTIVITY_CHANGE: "speech_activity",
    EvidenceType.SPEECH_DENSITY_CHANGE: "speech_dynamics",
    EvidenceType.SPEECH_BURST: "speech_dynamics",
    EvidenceType.TRANSCRIPT_EVENT_CUE: "semantic_transcript",
    EvidenceType.SPEECH_REACTION_PATTERN: "semantic_transcript",
    EvidenceType.REPEATED_PHRASE_EMPHASIS: "semantic_emphasis",
    EvidenceType.CONTEXTUAL_SEQUENCE: "context",
}


@dataclass(frozen=True)
class EvidenceRecord:
    id: str
    media_asset_id: str
    detection_run_id: str
    evidence_type: EvidenceType
    source_modality: SourceModality
    layer: EvidenceLayer
    source_record_ids: tuple[str, ...]
    start_sec: float
    end_sec: float
    raw_measurement: dict[str, Any]
    normalized_value: float | None
    detection_method: str
    rule_id: str
    quality_state: QualityState
    score_contribution: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now_iso)
    schema_version: int = EVIDENCE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.start_sec < 0.0:
            raise ValueError(f"Evidence start_sec must be >= 0, got {self.start_sec}")
        if self.end_sec < self.start_sec:
            raise ValueError(
                f"Evidence end_sec ({self.end_sec}) must be >= start_sec ({self.start_sec})"
            )
        if self.normalized_value is not None and not (0.0 <= self.normalized_value <= 1.0):
            raise ValueError(
                f"Evidence normalized_value must be in [0, 1], got {self.normalized_value}"
            )
        if self.layer == EvidenceLayer.EDITORIAL_RECOMMENDATION:
            raise ValueError(
                "Editorial recommendations must be stored as candidate_moments, not candidate_evidence."
            )

    @property
    def correlation_group(self) -> str:
        return EVIDENCE_CORRELATION_GROUP[self.evidence_type]

    @property
    def is_deterministic(self) -> bool:
        return self.layer in {EvidenceLayer.RAW_OBSERVATION, EvidenceLayer.DERIVED_FEATURE}

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "evidence_type": self.evidence_type.value,
            "source_modality": self.source_modality.value,
            "layer": self.layer.value,
            "quality_state": self.quality_state.value,
            "source_record_ids": list(self.source_record_ids),
            "correlation_group": self.correlation_group,
        }


def make_evidence(
    *,
    media_asset_id: str,
    detection_run_id: str,
    evidence_type: EvidenceType,
    source_modality: SourceModality,
    layer: EvidenceLayer,
    source_record_ids: tuple[str, ...] | list[str],
    start_sec: float,
    end_sec: float,
    raw_measurement: dict[str, Any],
    normalized_value: float | None,
    detection_method: str,
    rule_id: str = "",
    quality_state: QualityState = QualityState.VERIFIED,
    score_contribution: float | None = None,
    metadata: dict[str, Any] | None = None,
) -> EvidenceRecord:
    return EvidenceRecord(
        id=str(uuid.uuid4()),
        media_asset_id=media_asset_id,
        detection_run_id=detection_run_id,
        evidence_type=evidence_type,
        source_modality=source_modality,
        layer=layer,
        source_record_ids=tuple(str(x) for x in source_record_ids),
        start_sec=round(max(0.0, float(start_sec)), 6),
        end_sec=round(max(float(start_sec), float(end_sec)), 6),
        raw_measurement=dict(raw_measurement),
        normalized_value=(
            round(max(0.0, min(1.0, float(normalized_value))), 4)
            if normalized_value is not None
            else None
        ),
        detection_method=detection_method,
        rule_id=rule_id,
        quality_state=quality_state,
        score_contribution=(
            round(max(0.0, float(score_contribution)), 4)
            if score_contribution is not None
            else None
        ),
        metadata=dict(metadata or {}),
    )
