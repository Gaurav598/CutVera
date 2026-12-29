"""Explicit 10-stage recorded-video DAG, status enums & deterministic invalidation graph."""

from __future__ import annotations

import hashlib
import json
from enum import Enum
from typing import Any

PIPELINE_VERSION = "1.0.0"


class PipelineStage(str, Enum):
    SOURCE_VALIDATION = "source_validation"
    AUDIO_SELECTION = "audio_selection"
    TRANSCRIPTION = "transcription"
    MOMENT_DETECTION = "moment_detection"
    CANDIDATE_PREPARATION = "candidate_preparation"
    EDIT_RENDER_PREP = "edit_render_prep"
    RENDERING = "rendering"
    QA = "qa"
    HUMAN_APPROVAL = "human_approval"
    DELIVERY = "delivery"


STAGE_ORDER: tuple[PipelineStage, ...] = (
    PipelineStage.SOURCE_VALIDATION,
    PipelineStage.AUDIO_SELECTION,
    PipelineStage.TRANSCRIPTION,
    PipelineStage.MOMENT_DETECTION,
    PipelineStage.CANDIDATE_PREPARATION,
    PipelineStage.EDIT_RENDER_PREP,
    PipelineStage.RENDERING,
    PipelineStage.QA,
    PipelineStage.HUMAN_APPROVAL,
    PipelineStage.DELIVERY,
)

# Progress allocation across stages A–J (real stage boundaries, never fake ticking).
STAGE_PROGRESS_MAP: dict[PipelineStage, float] = {
    PipelineStage.SOURCE_VALIDATION: 8.0,
    PipelineStage.AUDIO_SELECTION: 14.0,
    PipelineStage.TRANSCRIPTION: 42.0,
    PipelineStage.MOMENT_DETECTION: 58.0,
    PipelineStage.CANDIDATE_PREPARATION: 66.0,
    PipelineStage.EDIT_RENDER_PREP: 72.0,
    PipelineStage.RENDERING: 86.0,
    PipelineStage.QA: 92.0,
    PipelineStage.HUMAN_APPROVAL: 96.0,
    PipelineStage.DELIVERY: 100.0,
}

# Explicit downstream dependency map for surgical invalidation.
STAGE_DEPENDENTS: dict[PipelineStage, tuple[PipelineStage, ...]] = {
    PipelineStage.SOURCE_VALIDATION: STAGE_ORDER[1:],
    PipelineStage.AUDIO_SELECTION: STAGE_ORDER[2:],
    PipelineStage.TRANSCRIPTION: STAGE_ORDER[3:],
    PipelineStage.MOMENT_DETECTION: STAGE_ORDER[4:],
    PipelineStage.CANDIDATE_PREPARATION: STAGE_ORDER[5:],
    PipelineStage.EDIT_RENDER_PREP: STAGE_ORDER[6:],
    PipelineStage.RENDERING: STAGE_ORDER[7:],
    PipelineStage.QA: STAGE_ORDER[8:],
    PipelineStage.HUMAN_APPROVAL: (PipelineStage.DELIVERY,),
    PipelineStage.DELIVERY: (),
}


class PipelineRunStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_INPUT = "waiting_for_input"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


ACTIVE_PIPELINE_STATUSES = frozenset({PipelineRunStatus.QUEUED, PipelineRunStatus.RUNNING})


def _hash_dict(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def compute_stage_fingerprints(
    *,
    media_sha256: str,
    selected_audio_stream_index: int | None,
    transcription_cfg: dict[str, Any],
    detection_cfg: dict[str, Any],
    candidate_policy_cfg: dict[str, Any],
    edit_style_cfg: dict[str, Any],
    export_cfg: dict[str, Any],
    pipeline_version: str = PIPELINE_VERSION,
) -> dict[str, str]:
    """Build per-stage dependency fingerprints.

    Changing ONLY caption/brand/layout alters `edit_render_prep`..`delivery`, never Whisper/detection.
    Changing ONLY export codec alters `rendering`..`delivery`, never transcript/detection/drafts.
    Changing audio stream invalidates `transcription`..`delivery`.
    """
    src_fp = _hash_dict({"media_sha256": media_sha256, "pipeline_version": pipeline_version})
    aud_fp = _hash_dict({"parent": src_fp, "audio_stream_index": selected_audio_stream_index})
    tx_fp = _hash_dict({"parent": aud_fp, "transcription": transcription_cfg})
    det_fp = _hash_dict({"parent": tx_fp, "detection": detection_cfg})
    cand_fp = _hash_dict({"parent": det_fp, "candidate_policy": candidate_policy_cfg})
    edit_fp = _hash_dict({"parent": cand_fp, "edit_style": edit_style_cfg})
    ren_fp = _hash_dict({"parent": edit_fp, "export": export_cfg})
    qa_fp = _hash_dict({"parent": ren_fp, "stage": "qa"})
    app_fp = _hash_dict({"parent": qa_fp, "stage": "human_approval"})
    del_fp = _hash_dict({"parent": app_fp, "stage": "delivery"})
    return {
        PipelineStage.SOURCE_VALIDATION.value: src_fp,
        PipelineStage.AUDIO_SELECTION.value: aud_fp,
        PipelineStage.TRANSCRIPTION.value: tx_fp,
        PipelineStage.MOMENT_DETECTION.value: det_fp,
        PipelineStage.CANDIDATE_PREPARATION.value: cand_fp,
        PipelineStage.EDIT_RENDER_PREP.value: edit_fp,
        PipelineStage.RENDERING.value: ren_fp,
        PipelineStage.QA.value: qa_fp,
        PipelineStage.HUMAN_APPROVAL.value: app_fp,
        PipelineStage.DELIVERY.value: del_fp,
    }


def invalidated_stages(previous_fps: dict[str, str], next_fps: dict[str, str]) -> list[PipelineStage]:
    """Return every stage (in graph order) whose fingerprint or upstream parent changed."""
    out: list[PipelineStage] = []
    dirty = False
    for st in STAGE_ORDER:
        if dirty or previous_fps.get(st.value) != next_fps.get(st.value):
            dirty = True
            out.append(st)
    return out
