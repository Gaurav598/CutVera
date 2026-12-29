# Local Delivery Workflow — CutVera (Phase 6)

## Immutable Storage Layout
```
data/deliveries/<client-id>/<project-id>/delivery-NNN/
    clips/
        01_<slug>_rev001.mp4
    manifest.json
    delivery-NNN.zip   (optional, Python stdlib zipfile)
```

## Mandatory Pre-Conditions (`app/workspace/deliveries.py`)
1. Every selected clip must belong to the target project.
2. Work item status must be `approved`, `delivery_ready`, or `delivered`.
3. Active render revision must have `approved = 1` and its MP4 must exist on disk.
4. Linked `RenderQAReport` must be `PASS` or `WARNING` (never `FAILED` or `REVIEW_REQUIRED`).
5. `DiskSpaceGuard` verifies adequate free space before copying/zipping.

## Integrity & Non-Destructive Rules
- Source media and earlier delivery packages are never moved, deleted, or overwritten.
- Files are staged via `.part` and atomically promoted with `os.replace`.
- `manifest.json` records `manifest_version`, `package_id`, `brand_profile@vN`, `export_profile@vN`, `qa_status`, `size_bytes`, and SHA-256 per clip; `manifest_sha256` is stored in `delivery_packages`.
- `POST /api/deliveries/{id}/verify` re-hashes `manifest.json` and every clip file on disk to detect tampering or corruption.
- `GET /api/deliveries/{id}/download` streams the optional ZIP archive safely from `data/deliveries/`.
- **Scope note:** No email sending, cloud upload, or YouTube publishing occurs in Phase 6.
