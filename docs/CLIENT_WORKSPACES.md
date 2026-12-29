# Client Workspaces & Isolation — CutVera (Phase 6)

## Data Model (SQLite v5)
- `clients`: UUID, business/display name, optional contact person, business email, phone, content niche, preferred language, description, notes, default brand ID + version, default export profile ID, preferred captions JSON, `status` (`active` | `archived`), timestamps.
- `client_notes`: timestamped local log (`general` | `feedback` | `brand` | `delivery`) for offline client feedback.
- `client_brand_assignments`: append-only assignment history tracking `brand_id`, `brand_version`, and `is_default`.

## Operational Guarantees
- **No permanent deletion:** Clients with history are archived and restorable, never hard-deleted.
- **Contact privacy:** Contact fields remain strictly in local SQLite and are never written to application logs.
- **Brand isolation:** Client default brand profiles are inherited explicitly on project creation; projects may override them. Version numbers are stored on every `render_specs` row so editing a brand kit creates a new version (`v2`, `v3`, …) without changing prior finished exports.
- **No fake client data:** Production databases ship with zero fictional clients or projects. The built-in `apex_horizon` and `chaibyte_gaming` records are explicitly flagged `is_example=1` in **Brand Kits** only.
