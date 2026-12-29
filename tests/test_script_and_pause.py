"""Unit tests for Unicode script classification, Hinglish/Arabic safeguards, and pause snapping."""

from __future__ import annotations

import pytest

from app.transcription.pause_analysis import TimeInterval, find_pause_gaps, snap_boundary
from app.transcription.script_analysis import TextNormalizer, classify_script


class _DummyNormalizer(TextNormalizer):
    def normalize(self, text: str, *, source_language: str, target_script: str) -> str:
        return text


def test_script_classification_unicode_families() -> None:
    en = classify_script("Hello world, let's drive to the checkpoint!", required_output_script="latin_hinglish")
    assert en.dominant_script == "latin"
    assert en.has_latin is True
    assert en.is_mixed is False
    assert en.review_required is False

    hi_dev = classify_script("भाई ये क्या सीन है", required_output_script="latin_hinglish")
    assert hi_dev.dominant_script == "devanagari"
    assert hi_dev.has_devanagari is True
    assert hi_dev.review_required is True
    assert "requires_roman_hinglish_review_devanagari" in hi_dev.flags

    mixed = classify_script("Bhai yeh mission बहुत hard hai!", required_output_script="latin_hinglish")
    assert mixed.dominant_script == "mixed"
    assert mixed.is_mixed is True
    assert mixed.has_latin is True
    assert mixed.has_devanagari is True
    assert mixed.review_required is True

    # Arabic script safeguard triggers review in BOTH latin_hinglish AND auto modes.
    ar_auto = classify_script("مرحبا hello bhai", required_output_script="auto")
    assert ar_auto.has_arabic is True
    assert ar_auto.is_mixed is True
    assert ar_auto.review_required is True
    assert "unusual_arabic_script_mix" in ar_auto.flags

    ar_only = classify_script("سلام", required_output_script="auto")
    assert ar_only.dominant_script == "arabic"
    assert ar_only.review_required is True

    other = classify_script("こんにちは", required_output_script="english")
    assert other.dominant_script == "other"
    assert other.review_required is True

    punct = classify_script("12345 !?! ... ", required_output_script="latin_hinglish")
    assert punct.dominant_script == "none"
    assert punct.review_required is False


def test_text_normalizer_abc_cannot_be_instantiated_directly() -> None:
    with pytest.raises(TypeError):
        TextNormalizer()  # type: ignore[abstract]
    dummy = _DummyNormalizer()
    raw = "भाई रुक जा"
    assert dummy.normalize(raw, source_language="hi", target_script="latin_hinglish") == raw


def test_pause_shorter_than_threshold_ignored() -> None:
    words = [TimeInterval(0.0, 1.0), TimeInterval(1.18, 2.5)]  # 0.18s gap < 0.25s threshold
    gaps = find_pause_gaps(duration_sec=2.5, words=words, min_pause_sec=0.25)
    assert gaps == []


def test_valid_pauses_and_start_end_snap() -> None:
    words = [
        TimeInterval(0.0, 1.0),
        TimeInterval(1.8, 3.0),
        TimeInterval(4.0, 5.0),
    ]
    gaps = find_pause_gaps(duration_sec=5.0, words=words, min_pause_sec=0.25)
    assert len(gaps) == 2
    assert gaps[0].start == pytest.approx(1.0)
    assert gaps[0].end == pytest.approx(1.8)

    # Start snap inside first word moves to right before second word onset (1.8 - 0.08 = 1.72).
    s_res = snap_boundary(0.9, side="start", duration_sec=5.0, words=words, min_pause_sec=0.25, max_snap_sec=2.0)
    assert s_res.snapped is True
    assert s_res.snapped_sec == pytest.approx(1.72)
    assert s_res.moved_sec == pytest.approx(0.82)
    assert s_res.pause is not None

    # End snap inside second word moves to right after first word offset (1.0 + 0.08 = 1.08) or after second (3.08).
    e_res = snap_boundary(3.2, side="end", duration_sec=5.0, words=words, min_pause_sec=0.25, max_snap_sec=2.0)
    assert e_res.snapped is False  # Already inside safe pause [3.0, 4.0]!
    assert e_res.reason == "already_inside_safe_pause"

    e_inside = snap_boundary(2.9, side="end", duration_sec=5.0, words=words, min_pause_sec=0.25, max_snap_sec=2.0)
    assert e_inside.snapped is True
    assert e_inside.snapped_sec == pytest.approx(3.08)


def test_boundary_at_file_start_and_end() -> None:
    words = [TimeInterval(0.5, 2.0), TimeInterval(2.5, 4.0)]
    start_res = snap_boundary(0.0, side="start", duration_sec=5.0, words=words)
    assert start_res.snapped is False
    assert start_res.snapped_sec == 0.0
    assert start_res.reason == "already_at_file_start"

    end_res = snap_boundary(5.0, side="end", duration_sec=5.0, words=words)
    assert end_res.snapped is False
    assert end_res.snapped_sec == 5.0
    assert end_res.reason == "already_at_file_end"


def test_adjacent_words_and_overlapping_timestamps_have_no_valid_pause() -> None:
    adjacent = [TimeInterval(0.0, 2.0), TimeInterval(2.0, 4.0)]
    res_adj = snap_boundary(2.0, side="start", duration_sec=4.0, words=adjacent, min_pause_sec=0.25)
    assert res_adj.snapped is False
    assert res_adj.reason == "no_valid_pause_available"

    overlapping = [TimeInterval(0.0, 2.5), TimeInterval(2.1, 4.0)]
    res_ov = snap_boundary(2.3, side="end", duration_sec=4.0, words=overlapping, min_pause_sec=0.25)
    assert res_ov.snapped is False
    assert res_ov.snapped_sec == 2.3
    assert res_ov.reason == "no_valid_pause_available"


def test_missing_word_timestamps_falls_back_to_segments() -> None:
    segments = [TimeInterval(0.0, 1.5), TimeInterval(2.2, 4.0)]
    res = snap_boundary(1.4, side="end", duration_sec=4.0, words=(), segments=segments, min_pause_sec=0.25)
    assert res.snapped is True
    assert 1.5 <= res.snapped_sec <= 2.2
    assert res.pause is not None
    assert res.pause.source == "segments"


def test_max_snap_distance_blocks_large_silent_moves() -> None:
    words = [TimeInterval(0.0, 5.0), TimeInterval(5.8, 10.0)]
    res = snap_boundary(
        2.0,
        side="start",
        duration_sec=10.0,
        words=words,
        min_pause_sec=0.25,
        max_snap_sec=1.0,
    )
    assert res.snapped is False
    assert res.snapped_sec == 2.0
    assert res.moved_sec == 0.0
    assert res.reason == "no_pause_within_max_snap_distance"


def test_mixed_segment_and_vad_with_word_timing_never_cuts_word() -> None:
    words = [TimeInterval(1.0, 1.6), TimeInterval(2.4, 3.0)]
    vad = [TimeInterval(0.9, 1.7), TimeInterval(2.3, 3.1)]
    segs = [TimeInterval(0.9, 3.1)]  # Coarser than words/VAD
    gaps = find_pause_gaps(duration_sec=4.0, words=words, segments=segs, vad_regions=vad, min_pause_sec=0.25)
    # Gap between 1.7 and 2.3 (0.6s) is preserved!
    mid_gaps = [g for g in gaps if g.start >= 1.6 and g.end <= 2.4]
    assert len(mid_gaps) == 1
    assert mid_gaps[0].source == "words+vad"
    res = snap_boundary(1.3, side="end", duration_sec=4.0, words=words, segments=segs, vad_regions=vad, max_snap_sec=1.5)
    assert res.snapped is True
    assert not (1.0 < res.snapped_sec < 1.6)
    assert not (2.4 < res.snapped_sec < 3.0)


def test_phase3_1_06s_movement_regression_default_conservative_cap() -> None:
    """Regression: Phase 3 moved end 3.89s -> 2.83s (-1.06s); default max_snap_sec=0.5 must refuse & flag."""
    words = [TimeInterval(1.0, 2.75), TimeInterval(3.08, 8.89)]
    vad = [TimeInterval(1.0, 2.75), TimeInterval(3.08, 8.89)]
    res = snap_boundary(3.89, side="end", duration_sec=31.308, words=words, vad_regions=vad, min_pause_sec=0.25)
    assert res.snapped is False
    assert res.requested_sec == pytest.approx(3.89)
    assert res.snapped_sec == pytest.approx(3.89)
    assert res.moved_sec == 0.0
    assert res.review_required is True
    assert res.reason == "no_pause_within_max_snap_distance"

    # Explicit opt-in cap >= 1.1s still snaps safely outside words.
    opt = snap_boundary(
        3.89, side="end", duration_sec=31.308, words=words, vad_regions=vad, min_pause_sec=0.25, max_snap_sec=1.2
    )
    assert opt.snapped is True
    assert opt.snapped_sec == pytest.approx(2.83)
    assert opt.review_required is False
