"""Phase 12 regression tests for defects discovered on the real 24.9-min podcast recording."""

from __future__ import annotations

from app.detection.candidates import _anchor_category, _build_title
from app.detection.evidence import EvidenceLayer, EvidenceType, QualityState, SourceModality, make_evidence


def test_repeated_phrase_emphasis_never_claims_strong_verbal_reaction() -> None:
    """Real calm podcast speech repeating 'cortisol' must NOT be labeled 'strong_verbal_reaction'."""
    ev = make_evidence(
        media_asset_id="m1",
        detection_run_id="r1",
        evidence_type=EvidenceType.REPEATED_PHRASE_EMPHASIS,
        source_modality=SourceModality.TRANSCRIPT,
        layer=EvidenceLayer.DERIVED_FEATURE,
        source_record_ids=("s1",),
        start_sec=399.5,
        end_sec=444.2,
        raw_measurement={"token": "cortisol", "repeat_count": 4},
        normalized_value=0.53,
        detection_method="windowed_token_repetition",
        rule_id="repeated_phrase_emphasis",
        quality_state=QualityState.VERIFIED,
        metadata={"category": "repeated_emphasis"},
    )
    cat = _anchor_category([ev])
    assert cat == "repeated_emphasis"
    assert cat != "strong_verbal_reaction"
    title = _build_title(cat, [ev])
    assert "cortisol" in title and "x4" in title
    assert "Strong Verbal Reaction" not in title
