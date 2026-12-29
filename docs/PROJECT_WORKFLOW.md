# Project Workflow & Lifecycle — CutVera (Phase 6)

## Strict 12-State Machine (`app/workspace/transitions.py`)
```
planning → awaiting_media → media_ready → processing → editing
→ internal_review → client_review → revision_requested
→ approved → delivery_ready → delivered → archived
```
*(Controlled backward loops exist for editing/revisions/reopening archived projects; `PROJECT_TRANSITIONS` rejects all invalid jumps with HTTP `409 Conflict`.)*

## Delivery Guard
A project **cannot** transition to `delivered` merely because a render completed. `WorkspaceRepository.transition_project()` enforces that at least one verified `delivery_packages` record exists for the project before allowing `delivered`.

## Commercial Operational Fields
Optional fields (`quoted_fee`, `agreed_fee`, `currency`, `payment_status`: `unquoted` | `quoted` | `pending` | `partial` | `paid` | `waived`) serve strictly as internal operational tracking — **not** invoicing, accounting, or tax compliance.

## Auditability
Every status change and media attachment writes an immutable `review_events` entry inside the same SQLite transaction.
