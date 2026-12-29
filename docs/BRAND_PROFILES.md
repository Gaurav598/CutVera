# Client Brand Profiles (`app/rendering/profiles.py`)

**Phase:** 5  
**Table:** `brand_profiles` (SQLite Migration v4, versioned & immutable per `(brand_id, version)`).

---

## 1. Purpose & Isolation

A single local CutVera installation can serve multiple paying clients cleanly without mixing colors, handles, fonts, watermarks, or export defaults. Editing a brand creates a **new version** (`version + 1`), so past finished exports remain bound to the exact `brand_profile_version` and `brand_profile_sha256` used when rendered.

---

## 2. Included Fictional Example Profiles (Seeded Idempotently)

| `brand_id` | Display Name | Handle | Highlight Color | Default Layout | Words/Group | Profanity Mask | Default Export |
| --- | --- | --- | --- | --- | ---: | --- | --- |
| `apex_horizon` | `Apex Horizon Studio (Example)` | `@apexhorizon_example` | `#38BDF8` | `portrait_fit` | `3` | `false` | `youtube_shorts` |
| `chaibyte_gaming` | `ChaiByte Gaming (Example)` | `@chaibyte_example` | `#FACC15` | `stacked_split` | `2` | `true` | `instagram_reels` |

*(Strictly fictional names — zero personal user handles and zero reference-repo assets.)*

---

## 3. Asset Security & Licensing

- Optional `logo_rel_path` must be a relative path (`png`, `webp`, `jpg`, `jpeg`) resolving strictly inside `data/brands/` via `ensure_safe_contained_path` (blocks `../`, absolute paths, UNC paths, symlinks, and Windows reparse points).
- Profiles include `logo_license` and `logo_attribution` fields for client compliance tracking.
- Colors strictly validated as `#RRGGBB`.

```powershell
python -m app brands list
python -m app brands validate path\to\client_brand.json
python -m app brands create path\to\client_brand.json
```
