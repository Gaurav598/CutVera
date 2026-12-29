"""Unicode-aware script classification and Hinglish/Hindi/Arabic-script safeguards.

Preserves original ASR output verbatim — never silently transliterates, translates,
or fabricates English words from non-Latin output.
"""

from __future__ import annotations

import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


def _char_script(ch: str) -> str | None:
    """Classify alphabetic Unicode characters into broad script families."""
    if not ch.isalpha():
        return None
    cp = ord(ch)
    # Fast path for standard ASCII Latin letters.
    if (0x0041 <= cp <= 0x005A) or (0x0061 <= cp <= 0x007A):
        return "latin"
    if (0x00C0 <= cp <= 0x024F) or (0x1E00 <= cp <= 0x1EFF):
        return "latin"
    # Devanagari + Vedic extensions.
    if (0x0900 <= cp <= 0x097F) or (0xA8E0 <= cp <= 0xA8FF):
        return "devanagari"
    # Arabic, Arabic Supplement, Extended-A/B, Presentation Forms.
    if (
        (0x0600 <= cp <= 0x06FF)
        or (0x0750 <= cp <= 0x077F)
        or (0x08A0 <= cp <= 0x08FF)
        or (0xFB50 <= cp <= 0xFDFF)
        or (0xFE70 <= cp <= 0xFEFF)
    ):
        return "arabic"
    name = unicodedata.name(ch, "")
    if "LATIN" in name:
        return "latin"
    if "DEVANAGARI" in name:
        return "devanagari"
    if "ARABIC" in name:
        return "arabic"
    return "other"


@dataclass(frozen=True)
class ScriptClassification:
    dominant_script: str  # "latin" | "devanagari" | "arabic" | "other" | "mixed" | "none"
    counts: dict[str, int]
    has_latin: bool
    has_devanagari: bool
    has_arabic: bool
    has_other: bool
    is_mixed: bool
    review_required: bool
    flags: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "dominant_script": self.dominant_script,
            "counts": dict(self.counts),
            "has_latin": self.has_latin,
            "has_devanagari": self.has_devanagari,
            "has_arabic": self.has_arabic,
            "has_other": self.has_other,
            "is_mixed": self.is_mixed,
            "review_required": self.review_required,
            "flags": list(self.flags),
        }


def classify_script(
    text: str,
    *,
    required_output_script: str = "auto",
) -> ScriptClassification:
    """Analyze Unicode scripts present in `text` without modifying the original text."""
    counts: dict[str, int] = {"latin": 0, "devanagari": 0, "arabic": 0, "other": 0}
    for ch in text or "":
        script = _char_script(ch)
        if script is not None:
            counts[script] += 1

    nonzero = [name for name, cnt in counts.items() if cnt > 0]
    has_latin = counts["latin"] > 0
    has_devanagari = counts["devanagari"] > 0
    has_arabic = counts["arabic"] > 0
    has_other = counts["other"] > 0
    is_mixed = len(nonzero) > 1

    if not nonzero:
        dominant = "none"
    elif is_mixed:
        dominant = "mixed"
    else:
        dominant = nonzero[0]

    flags: list[str] = []
    if has_latin:
        flags.append("script_latin")
    if has_devanagari:
        flags.append("script_devanagari")
    if has_arabic:
        flags.append("script_arabic")
    if has_other:
        flags.append("script_other")
    if is_mixed:
        flags.append("mixed_script")

    review_required = False
    req = (required_output_script or "auto").strip().lower()
    if req == "latin_hinglish":
        if has_devanagari:
            flags.append("requires_roman_hinglish_review_devanagari")
            review_required = True
        if has_arabic:
            flags.append("requires_roman_hinglish_review_arabic")
            review_required = True
        if has_other:
            flags.append("requires_roman_hinglish_review_other")
            review_required = True
    elif req == "english":
        if has_devanagari or has_arabic or has_other:
            flags.append("unexpected_non_latin_for_english")
            review_required = True
    elif req == "devanagari":
        if has_arabic or has_other:
            flags.append("unexpected_script_for_devanagari")
            review_required = True
    else:
        # Even in auto mode, flag Arabic script inside Hindi/mixed contexts for human review.
        if has_arabic and (has_latin or has_devanagari):
            flags.append("unusual_arabic_script_mix")
            review_required = True
        elif has_arabic:
            flags.append("arabic_script_detected_review")
            review_required = True

    return ScriptClassification(
        dominant_script=dominant,
        counts=counts,
        has_latin=has_latin,
        has_devanagari=has_devanagari,
        has_arabic=has_arabic,
        has_other=has_other,
        is_mixed=is_mixed,
        review_required=review_required,
        flags=tuple(flags),
    )


class TextNormalizer(ABC):
    """Future interface for optional transliteration / Hinglish normalization (Phase 4+).

    Implementations MUST preserve original ASR text separately and never silently replace it.
    """

    @abstractmethod
    def normalize(self, text: str, *, source_language: str, target_script: str) -> str:
        """Return a normalized candidate string without mutating canonical source records."""


# Devanagari -> Roman Hinglish transliteration tables
_DEVANAGARI_CONSONANTS: dict[str, str] = {
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "ng",
    "च": "ch", "छ": "chh", "ज": "j", "झ": "jh", "ञ": "ny",
    "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n",
    "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n",
    "प": "p", "फ": "ph", "ब": "b", "भ": "bh", "म": "m",
    "य": "y", "र": "r", "ल": "l", "व": "v", "श": "sh",
    "ष": "sh", "स": "s", "ह": "h", "ळ": "l", "क़": "q",
    "ख़": "kh", "ग़": "gh", "ज़": "z", "ड़": "r", "ढ़": "rh",
    "फ़": "f",
}
_DEVANAGARI_VOWELS: dict[str, str] = {
    "अ": "a", "आ": "aa", "इ": "i", "ई": "ee", "उ": "u", "ऊ": "oo",
    "ऋ": "ri", "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au",
}
_DEVANAGARI_MATRAS: dict[str, str] = {
    "ा": "aa", "ि": "i", "ी": "ee", "ु": "u", "ू": "oo", "ृ": "ri",
    "े": "e", "ै": "ai", "ो": "o", "ौ": "au",
}
_DEVANAGARI_VIRAMA = "्"
_DEVANAGARI_NUKTA = "़"


def contains_arabic_script(text: str) -> bool:
    """Detect Arabic/Urdu script ranges that must NOT be silently romanized as Hindi."""
    return classify_script(text or "").has_arabic


def romanize_devanagari_hinglish(text: str) -> tuple[str, bool]:
    """Transliterate Devanagari characters to readable Roman Hinglish without mutating input.

    Returns `(candidate_text, review_required)`.
    - Never fabricates phonetic guesses for Arabic/Urdu script (`review_required=True`, input returned as-is).
    - Keeps Latin words, numbers, emojis, and punctuation verbatim.
    - Applies conservative word-final inherent-'a' dropping (e.g., `कर` -> `kar`) for readable casual Hinglish.
    """
    raw = str(text or "")
    if not raw:
        return "", False
    cls_info = classify_script(raw)
    if cls_info.has_arabic:
        return raw, True
    if not cls_info.has_devanagari:
        return raw, False

    out: list[str] = []
    idx = 0
    length = len(raw)
    while idx < length:
        ch = raw[idx]
        if ch in _DEVANAGARI_CONSONANTS:
            consonant = ch
            if idx + 1 < length and raw[idx + 1] == _DEVANAGARI_NUKTA and (ch + _DEVANAGARI_NUKTA) in _DEVANAGARI_CONSONANTS:
                consonant = ch + _DEVANAGARI_NUKTA
                idx += 1
            out.append(_DEVANAGARI_CONSONANTS[consonant])
            idx += 1
            if idx < length and raw[idx] in _DEVANAGARI_MATRAS:
                out.append(_DEVANAGARI_MATRAS[raw[idx]])
                idx += 1
            elif idx < length and raw[idx] == _DEVANAGARI_VIRAMA:
                idx += 1
            else:
                # Word-final bare consonant typically drops inherent 'a' in casual Hinglish (e.g. 'कर' -> 'kar').
                next_ch = raw[idx] if idx < length else ""
                at_word_end = (idx >= length) or (not next_ch.isalpha() and next_ch not in _DEVANAGARI_MATRAS and next_ch != _DEVANAGARI_VIRAMA)
                prev_is_alpha = len(out) > 1 or (idx >= 2 and raw[idx - 2].isalpha())
                if not (at_word_end and prev_is_alpha):
                    out.append("a")
            continue
        if ch in _DEVANAGARI_VOWELS:
            out.append(_DEVANAGARI_VOWELS[ch])
        elif ch in {"ं", "ँ"}:
            out.append("n")
        elif ch == "ः":
            out.append("h")
        elif ch == "ऽ":
            out.append("'")
        elif ch in {"।", "॥"}:
            out.append(". ")
        elif ch != _DEVANAGARI_VIRAMA:
            out.append(ch)
        idx += 1
    return "".join(out), False


class DevanagariHinglishNormalizer(TextNormalizer):
    """Non-destructive Devanagari -> Roman Hinglish candidate normalizer.

    Never overwrites canonical SQLite transcripts; call explicitly for preview or optional subtitle export.
    """

    def normalize(self, text: str, *, source_language: str = "hi", target_script: str = "latin_hinglish") -> str:
        target = (target_script or "").strip().lower()
        if target not in {"latin_hinglish", "hinglish", "latin"}:
            return str(text or "")
        candidate, _review_req = romanize_devanagari_hinglish(text)
        return candidate
