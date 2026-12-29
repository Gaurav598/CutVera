# Review & Approval Workflow — CutVera (Phase 6)

## Clip Work Item Lifecycle (`WORK_ITEM_TRANSITIONS`)
```
candidate → shortlisted → editing → rendering → internal_review
→ (revision_requested → editing | approved → delivery_ready → delivered)
```
*(Rejected candidates remain accessible in history and can be reopened to `candidate` or `shortlisted`.)*

## Evidence-Driven Review
`ClipReviewPage.tsx` displays three visually distinct metrics from Phase 4:
- **Editorial Score** (`0–100`) — editorial suitability only, **never** predicted views or virality probability.
- **Evidence Confidence** (`0–100%`) — reliability of supporting signals.
- **Evidence Coverage** (`0–100%`) — proportion of available analysis modalities.

Keyboard triage: `J`/`K` move selection, `S` shortlist, `E` open in Editor. High editorial scores never auto-approve clips.

## Approval Safeguards
- Approving a work item requires a linked completed/reviewable `render_revisions` record and explicitly sets `approved = 1` on that revision.
- External client approvals are never inferred; operators record them explicitly (`actor = "user"` or `"external_client_recorded"`).
- Every transition persists an immutable `review_events` row atomically.
