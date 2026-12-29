"""Safe single-range HTTP 206 media serving restricted to allowlisted managed roots."""

from __future__ import annotations

import mimetypes
import re
from collections.abc import Iterator
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from app.storage.paths import UnsafePathError, ensure_safe_contained_path

STREAM_CHUNK_BYTES = 262_144  # 256 KiB per streamed read
MAX_SINGLE_RANGE_BYTES = 33_554_432  # 32 MiB cap per range response (keeps memory/IO bounded)
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

_EXT_MIME: dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".zip": "application/zip",
}


def resolve_managed_file(rel_path: str, data_dir: Path, allowed_root: Path, *, label: str) -> Path:
    if not rel_path or "\x00" in rel_path:
        raise HTTPException(status_code=404, detail=f"{label} not available.")
    try:
        candidate = ensure_safe_contained_path(data_dir / rel_path, allowed_root, label=label)
    except UnsafePathError as exc:
        raise HTTPException(status_code=403, detail=f"Blocked unsafe {label} path.") from exc
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail=f"{label} file missing on disk.")
    return candidate


def _guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _EXT_MIME:
        return _EXT_MIME[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _iter_file_range(path: Path, start: int, length: int) -> Iterator[bytes]:
    remaining = length
    with path.open("rb") as fh:
        fh.seek(start)
        while remaining > 0:
            chunk = fh.read(min(STREAM_CHUNK_BYTES, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def build_safe_file_response(
    request: Request,
    path: Path,
    *,
    download_filename: str | None = None,
    support_range: bool = True,
) -> Response:
    """Serve a validated managed file with safe single-range HTTP 206/416 and HEAD support."""
    file_size = path.stat().st_size
    content_type = _guess_mime(path)
    base_headers: dict[str, str] = {
        "Accept-Ranges": "bytes" if support_range else "none",
        "X-Content-Type-Options": "nosniff",
    }
    if download_filename:
        safe_name = re.sub(r'[^A-Za-z0-9._-]+', "_", download_filename)[:120] or "download"
        base_headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'

    is_head = request.method.upper() == "HEAD"
    range_header = request.headers.get("range") if support_range else None

    if not range_header:
        base_headers["Content-Length"] = str(file_size)
        if is_head:
            return Response(status_code=200, media_type=content_type, headers=base_headers)
        return StreamingResponse(
            _iter_file_range(path, 0, file_size),
            status_code=200,
            media_type=content_type,
            headers=base_headers,
        )

    # Reject multi-range requests cleanly.
    if "," in range_header:
        return Response(
            status_code=416,
            headers={**base_headers, "Content-Range": f"bytes */{file_size}"},
        )

    match = _RANGE_RE.fullmatch(range_header.strip())
    if not match or file_size == 0:
        return Response(
            status_code=416,
            headers={**base_headers, "Content-Range": f"bytes */{file_size}"},
        )

    start_raw, end_raw = match.group(1), match.group(2)
    if start_raw == "" and end_raw == "":
        return Response(
            status_code=416,
            headers={**base_headers, "Content-Range": f"bytes */{file_size}"},
        )

    if start_raw == "":
        suffix = int(end_raw)
        if suffix <= 0:
            return Response(
                status_code=416,
                headers={**base_headers, "Content-Range": f"bytes */{file_size}"},
            )
        start = max(0, file_size - suffix)
        end = file_size - 1
    else:
        start = int(start_raw)
        end = int(end_raw) if end_raw != "" else (file_size - 1)

    if start < 0 or start >= file_size or end < start:
        return Response(
            status_code=416,
            headers={**base_headers, "Content-Range": f"bytes */{file_size}"},
        )

    end = min(end, file_size - 1)
    # Bound single chunk delivery cleanly (browsers auto-request subsequent ranges smoothly).
    if (end - start + 1) > MAX_SINGLE_RANGE_BYTES:
        end = start + MAX_SINGLE_RANGE_BYTES - 1

    length = end - start + 1
    headers = {
        **base_headers,
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Content-Length": str(length),
    }
    if is_head:
        return Response(status_code=206, media_type=content_type, headers=headers)
    return StreamingResponse(
        _iter_file_range(path, start, length),
        status_code=206,
        media_type=content_type,
        headers=headers,
    )
