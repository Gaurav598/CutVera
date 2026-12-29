# Business Operations Reporting — CutVera (Phase 6)

## Scope & Integrity Principles
`GET /api/reports/business` and `GET /api/reports/business.csv` compute operational metrics strictly from persisted SQLite rows (`clients`, `projects`, `clip_work_items`, `render_revisions`):

- **Active clients & active projects**
- **Clips produced, approved, delivered, and outstanding deliverables** (`max(0, requested_clip_count - delivered_clips)`)
- **Average render turnaround** (mean `processing_duration_sec` of completed render revisions)
- **Average revision count** (mean revisions per work item)
- **Deadline status** (overdue flags on non-delivered/non-archived projects)
- **Optional recorded fee totals by currency** (`quoted`, `agreed`, and `paid` sums from recorded project fields)

## Explicit Exclusions
- Does **not** estimate profit (operating expenses are not tracked).
- Does **not** forecast revenue, virality, or views.
- Does **not** act as accounting software or tax/invoice compliance.
- Supports date range (`date_from`/`date_to`), client, and project filtering plus RFC-4180 CSV export.
