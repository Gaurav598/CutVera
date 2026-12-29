"""Pluggable Unicode-safe transcript event rule packs & phrase matching engine.

Original implementation — zero code or prompts copied from reference repositories.
Preserves canonical transcript text verbatim; normalization applies only to matching.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from pydantic import BaseModel, ConfigDict, Field

RULE_PACKS_DIR = Path(__file__).resolve().parent / "rule_packs"


class RulePackError(ValueError):
    """Raised when an event rule pack fails loading or schema validation."""


class CueRuleSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str = Field(min_length=1, max_length=64)
    category: str = Field(min_length=1, max_length=64)
    language: str = Field(default="any", min_length=2, max_length=16)
    phrases: list[str] = Field(min_length=1)
    exclusions: list[str] = Field(default_factory=list)
    weight: float = Field(default=0.6, gt=0.0, le=1.0)
    is_weak: bool = False
    description: str = ""


class EventRulePackSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pack_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,48}$")
    version: str = Field(min_length=1, max_length=32)
    content_type: str = Field(min_length=1, max_length=64)
    description: str = ""
    limitations: list[str] = Field(default_factory=list)
    rules: list[CueRuleSchema] = Field(min_length=1)


@dataclass(frozen=True)
class LoadedRulePack:
    pack: EventRulePackSchema
    path: Path
    sha256: str
    raw_json: str


@dataclass(frozen=True)
class CueMatch:
    rule_id: str
    category: str
    phrase: str
    matched_text: str
    language: str
    weight: float
    is_weak: bool
    segment_id: str
    start_sec: float
    end_sec: float
    match_count: int
    excluded: bool = False


def normalize_for_matching(text: str) -> str:
    """Normalize strictly for phrase comparison (never mutates canonical transcript text)."""
    nfkc = unicodedata.normalize("NFC", text or "").casefold()
    # Collapse punctuation separators into single spaces while keeping letters, marks & digits.
    chars: list[str] = []
    for ch in nfkc:
        cat = unicodedata.category(ch)
        if cat[0] in {"L", "M", "N"} or ch in {"'", "’"}:
            chars.append("'" if ch == "’" else ch)
        else:
            chars.append(" ")
    return re.sub(r"\s+", " ", "".join(chars)).strip()


def _is_word_char(ch: str) -> bool:
    cat = unicodedata.category(ch)
    return cat[0] in {"L", "M", "N"} or ch == "'"


def find_unicode_phrase_spans(haystack_norm: str, phrase_norm: str) -> list[tuple[int, int]]:
    """Boundary-safe substring finder supporting Latin, Devanagari marks & mixed scripts."""
    if not haystack_norm or not phrase_norm:
        return []
    spans: list[tuple[int, int]] = []
    p_len = len(phrase_norm)
    h_len = len(haystack_norm)
    idx = 0
    while idx <= h_len - p_len:
        pos = haystack_norm.find(phrase_norm, idx)
        if pos < 0:
            break
        end = pos + p_len
        left_ok = pos == 0 or not _is_word_char(haystack_norm[pos - 1])
        right_ok = end == h_len or not _is_word_char(haystack_norm[end])
        if left_ok and right_ok:
            spans.append((pos, end))
            idx = end
        else:
            idx = pos + 1
    return spans


def list_rule_pack_files(packs_dir: Path | None = None) -> list[Path]:
    root = (packs_dir or RULE_PACKS_DIR).resolve()
    if not root.is_dir():
        return []
    return sorted(p for p in root.glob("*.json") if p.is_file())


def load_rule_pack(pack_id_or_path: str | Path, *, packs_dir: Path | None = None) -> LoadedRulePack:
    raw = str(pack_id_or_path).strip()
    root = (packs_dir or RULE_PACKS_DIR).resolve()
    candidate = Path(raw)
    if candidate.suffix.lower() == ".json" and candidate.is_file():
        target = candidate.resolve()
    else:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,48}", raw):
            raise RulePackError(f"Invalid rule pack identifier: {raw!r}")
        target = (root / f"{raw}.json").resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise RulePackError(f"Rule pack path escapes directory: {raw!r}") from exc
    if not target.is_file():
        available = ", ".join(p.stem for p in list_rule_pack_files(root))
        raise RulePackError(f"Rule pack '{raw}' not found. Available: {available or 'none'}.")

    try:
        raw_bytes = target.read_bytes()
        text = raw_bytes.decode("utf-8-sig")
        payload = json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RulePackError(f"Failed parsing rule pack '{target.name}': {exc}") from exc

    try:
        schema = EventRulePackSchema.model_validate(payload)
    except Exception as exc:
        raise RulePackError(f"Rule pack '{target.name}' failed validation: {exc}") from exc

    seen_ids: set[str] = set()
    for r in schema.rules:
        if r.rule_id in seen_ids:
            raise RulePackError(f"Duplicate rule_id '{r.rule_id}' in pack '{schema.pack_id}'.")
        seen_ids.add(r.rule_id)

    sha = hashlib.sha256(raw_bytes).hexdigest()
    return LoadedRulePack(pack=schema, path=target, sha256=sha, raw_json=text)


def list_loaded_rule_packs(packs_dir: Path | None = None) -> list[LoadedRulePack]:
    return [load_rule_pack(p, packs_dir=packs_dir) for p in list_rule_pack_files(packs_dir)]


def match_segments_against_pack(
    segments: Sequence[dict[str, Any]],
    loaded_pack: LoadedRulePack,
    *,
    detected_language: str = "",
) -> list[CueMatch]:
    """Match transcript segments against a validated rule pack without altering source text."""
    matches: list[CueMatch] = []
    lang_code = (detected_language or "").strip().lower()

    for seg in segments:
        raw_text = str(seg.get("text") or "")
        norm = normalize_for_matching(raw_text)
        if not norm:
            continue
        seg_id = str(seg.get("id") or "")
        start_sec = max(0.0, float(seg.get("start_sec") or 0.0))
        end_sec = max(start_sec, float(seg.get("end_sec") or start_sec))

        for rule in loaded_pack.pack.rules:
            r_lang = rule.language.lower()
            if r_lang != "any" and lang_code and not lang_code.startswith(r_lang):
                # Still allow explicit Hinglish/Devanagari matching when language is hi/en/mixed.
                if not (r_lang in {"hi", "hinglish"} and lang_code in {"hi", "en", "ur"}):
                    continue

            is_excluded = False
            for ex in rule.exclusions:
                ex_norm = normalize_for_matching(ex)
                if ex_norm and find_unicode_phrase_spans(norm, ex_norm):
                    is_excluded = True
                    break
            if is_excluded:
                continue

            for phrase in rule.phrases:
                p_norm = normalize_for_matching(phrase)
                spans = find_unicode_phrase_spans(norm, p_norm)
                if spans:
                    matches.append(
                        CueMatch(
                            rule_id=rule.rule_id,
                            category=rule.category,
                            phrase=phrase,
                            matched_text=raw_text[:240],
                            language=rule.language,
                            weight=rule.weight,
                            is_weak=rule.is_weak,
                            segment_id=seg_id,
                            start_sec=round(start_sec, 6),
                            end_sec=round(end_sec, 6),
                            match_count=len(spans),
                        )
                    )
                    # Record first matching phrase per rule per segment to avoid synonym double-count.
                    break
    return matches


def detect_repeated_phrases(
    segments: Sequence[dict[str, Any]],
    *,
    min_repeats: int = 3,
    min_token_len: int = 3,
    window_sec: float = 12.0,
) -> list[dict[str, Any]]:
    """Detect emphatic repeated non-stopword tokens or short bigrams within a short window."""
    stopwords = frozenset(
        {
            "the", "and", "that", "this", "with", "for", "are", "was", "were", "have", "has",
            "you", "your", "not", "but", "just", "like", "what", "from", "into", "they", "them",
            "hai", "nahi", "kya", "tha", "aur", "mein", "par", "yeh", "woh", "bhi", "toh",
            "है", "नहीं", "क्या", "था", "और", "में", "पर", "यह", "वह", "भी", "तो",
        }
    )
    hits: list[dict[str, Any]] = []
    # Sliding per-segment + adjacent-segment repetition check.
    tokens_timed: list[tuple[str, float, float, str]] = []
    for seg in segments:
        norm = normalize_for_matching(str(seg.get("text") or ""))
        seg_id = str(seg.get("id") or "")
        s = float(seg.get("start_sec") or 0.0)
        e = float(seg.get("end_sec") or s)
        for tok in norm.split():
            if len(tok) >= min_token_len and tok not in stopwords:
                tokens_timed.append((tok, s, e, seg_id))

    seen_windows: set[tuple[str, int]] = set()
    for i, (tok, s_i, _e_i, _sid) in enumerate(tokens_timed):
        count = 0
        seg_ids: list[str] = []
        end_t = s_i
        for tok_j, s_j, e_j, sid_j in tokens_timed[i:]:
            if (s_j - s_i) > window_sec:
                break
            if tok_j == tok:
                count += 1
                end_t = max(end_t, e_j)
                if sid_j and sid_j not in seg_ids:
                    seg_ids.append(sid_j)
        if count >= min_repeats:
            bucket = (tok, int(s_i // max(1.0, window_sec / 2.0)))
            if bucket not in seen_windows:
                seen_windows.add(bucket)
                hits.append(
                    {
                        "token": tok,
                        "repeat_count": count,
                        "start_sec": round(s_i, 6),
                        "end_sec": round(max(s_i, end_t), 6),
                        "segment_ids": seg_ids,
                    }
                )
    return hits
