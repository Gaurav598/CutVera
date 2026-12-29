# Chunked Upload & Safe Range Serving Protocol — CutVera (Phase 6)

## Chunked Resumable Browser Upload (`app/workspace/uploads.py`)
The browser never submits or receives arbitrary server filesystem paths.

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `POST` | `/api/uploads` | Create upload session (validates extension, size cap, disk space, optional project ID) |
| `GET` | `/api/uploads/{upload_id}` | Retrieve received chunk indices for resumption |
| `PUT` | `/api/uploads/{upload_id}/chunks/{index}` | Stream one bounded chunk (default `4 MiB` max) with optional `X-Chunk-SHA256` |
| `POST` | `/api/uploads/{upload_id}/complete` | Re-verify chunk hashes, assemble via `.part`, run `MediaIngestService` (FFprobe + dedup + originals untouched), auto-attach to project if requested, clean staging |
| `DELETE` | `/api/uploads/{upload_id}` | Abort session and remove staging directory |

### Safety Controls
- Allowed extensions: `.mp4`, `.mkv`, `.mov`, `.webm`, `.m4v`, `.avi`.
- Basename sanitization strips directories/traversal segments (`../../escape.mp4` → `escape.mp4`).
- `LoopbackSecurityMiddleware` permits bodies above `server.max_request_bytes` (`1 MiB`) **exclusively** on `PUT /api/uploads/{uuid}/chunks/{digits}` up to `upload.chunk_size_bytes + 65536`.
- Expired/abandoned sessions (`session_ttl_hours = 24`) are cleaned on app startup; only CutVera-owned staging directories under `data/uploads/` are removed.

## Safe HTTP Range Preview (`app/workspace/media_serving.py`)
- Endpoints: `GET`/`HEAD /api/media/{media_id}/stream`, `/api/renders/{revision_id}/stream`, `/api/renders/{revision_id}/contact-sheet`.
- Single-range `bytes=start-end` returns `206 Partial Content` capped at `32 MiB` per response; multi-range or invalid ranges return `416 Range Not Satisfiable`.
- Every resolved path is checked with `ensure_safe_contained_path()` against its strict managed root (`media/originals/`, `renders/`, `deliveries/`). No directory listings or arbitrary path downloads exist.
