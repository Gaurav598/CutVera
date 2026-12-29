# Pluggable Event Rule Packs (`app/detection/rules.py`)

**Phase:** 4  
**Directory:** `app/detection/rule_packs/`  
**Provenance:** Original authored generic/gaming/commentary definitions — **zero** code or prompt assets copied from the five reference repositories.

---

## 1. Included Rule Packs

| Pack ID | Version | Rules | Content Type | SHA-256 (Verified) |
| --- | --- | ---: | --- | --- |
| `general` | `1.0.0` | `7` | Podcasts, interviews, commentary, reactions | `7da1d67cf57ecce1ca7c0721af748cace6595f6808c2ae020cbc44f9f6e896de` |
| `gta_vi` | `1.0.0` | `10` | Optional GTA/open-world gaming commentary | `a888d4b7c090b2be105b8212a3fe73a227cd54e48f6ac5b7560f2366b2cba88b` |

### `gta_vi` Category Coverage (All 10 Categories)
1. `unexpected_event` (`gta_unexpected_01`)
2. `funny_reaction` (`gta_funny_01`)
3. `surprise` (`gta_surprise_01`)
4. `failure_mistake` (`gta_failure_01`)
5. `achievement_success` (`gta_achievement_01`)
6. `dangerous_situation` (`gta_danger_01`)
7. `argument_disagreement` (`gta_argument_01`)
8. `strong_verbal_reaction` (`gta_strong_reaction_01`, marked `is_weak: true`)
9. `unexpected_dialogue` (`gta_dialogue_01`)
10. `memorable_commentary` (`gta_memorable_01`)

> **Explicit Limitation:** `gta_vi` performs **zero visual recognition** of GTA VI gameplay, vehicles, HUD, police stars, or explosions, and is **not validated against real GTA VI gameplay recordings**. Matches indicate spoken commentary phrases only.

---

## 2. Matching Semantics & Unicode Safety

- **Canonical Transcript Preserved:** Raw ASR text is never mutated or transliterated. Normalization (`unicodedata.normalize("NFC", ...).casefold()`, collapsing punctuation to spaces while retaining Unicode letters `L*`, combining marks `M*`, numbers `N*`, and apostrophes) runs strictly for comparison.
- **Indic / Mixed-Script Boundary Safety:** Custom `_is_word_char()` boundary checking replaces regex `\b` (which breaks on Devanagari combining marks such as `ी`, `ु`, `्`), enabling exact phrase matching across English, Roman Hinglish, and Devanagari.
- **Exclusions & Weak Flags:** Rules support `exclusions` (e.g., `"in the trailer"`, `"just kidding"`, `"not funny"`, `"don't clip that"`) and `is_weak: true` so standalone filler reactions cannot trigger high editorial scores.
- **No Synonym Double-Count:** Only the first matching phrase per rule per segment is emitted (`match_count` tracks repeats).

---

## 3. Adding Future Game/Content Packs

Create a new validated JSON file under `app/detection/rule_packs/<pack_id>.json` matching `EventRulePackSchema` (`pack_id`, `version`, `content_type`, `description`, `limitations`, `rules[]` with unique `rule_id`), then run:

```powershell
python -m app detection rules list
python -m app detection rules validate <pack_id>
```
