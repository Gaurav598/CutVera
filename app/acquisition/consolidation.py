"""Post-capture segment compatibility check & lossless FFconcat remux into MediaRepository."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from app.acquisition.repository import AcquisitionRepository
from app.services.media_ingest import MediaIngestService
from app.services.resources import DiskSpaceGuard
from app.storage.paths import ensure_safe_contained_path

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def check_segments_concat_compatible(segments: list[dict[str, Any]]) -> tuple[bool, str]:
    """Verify finalized segments share compatible codecs/audio-stream layout for stream-copy concat."""
    valid = [s for s in segments if s.get("status") in {"finalized", "recovered"} and s.get("probe_status") == "valid"]
    if not valid:
        return False, "No finalized, probe-verified segments exist to consolidate."
    if len(valid) == 1:
        return True, "Single finalized segment."
    v0 = valid[0].get("video_codec", "")
    a0 = valid[0].get("audio_codec", "")
    ac0 = int(valid[0].get("audio_stream_count") or 0)
    for s in valid[1:]:
        if s.get("video_codec", "") != v0 or s.get("audio_codec", "") != a0 or int(s.get("audio_stream_count") or 0) != ac0:
            return False, (
                f"Segment layout mismatch at seq={s.get('sequence_number', '?')} "
                f"(expected v={v0}/a={a0}/ac={ac0}, got v={s.get('video_codec')}/a={s.get('audio_codec')}/ac={s.get('audio_stream_count')})."
            )
    return True, f"All {len(valid)} finalized segments share compatible codecs ({v0}/{a0})."


def consolidate_session_to_media(
    *,
    session_id: str,
    acq_repo: AcquisitionRepository,
    ingest_service: MediaIngestService,
    ffmpeg_path: str,
    disk_guard: DiskSpaceGuard,
    data_dir: Path,
    captures_dir: Path,
) -> dict[str, Any]:
    """Remux compatible finalized segments losslessly (-c copy) and register into Media Library.

    Preserves the original segment package on disk even after verification succeeds.
    """
    session = acq_repo.get_session(session_id)
    if session is None:
        raise KeyError(f"Acquisition session not found: {session_id}")
    if session.get("media_asset_id"):
        return {"ok": True, "media_asset_id": session["media_asset_id"], "reused": True}

    segments = acq_repo.list_segments(session_id)
    valid = [s for s in segments if s.get("status") in {"finalized", "recovered"}]
    compat, reason = check_segments_concat_compatible(segments)
    if not compat:
        raise ValueError(reason)

    sess_dir = ensure_safe_contained_path(data_dir / session["session_rel_dir"], captures_dir, label="capture session")
    if len(valid) == 1:
        seg_path = ensure_safe_contained_path(data_dir / valid[0]["rel_path"], captures_dir, label="segment")
        imp = ingest_service.import_local_file(str(seg_path))
        acq_repo.update_session(
            session_id, media_asset_id=imp.asset.id,
            event_type="consolidated_media", event_message="Single segment handed off to Media Library (originals preserved).",
        )
        return {"ok": True, "media_asset_id": imp.asset.id, "reused": False, "method": "single_segment_import"}

    total_bytes = sum(int(s["size_bytes"]) for s in valid)
    disk_guard.ensure_writable(required_bytes=int(total_bytes * 1.15))

    list_path = sess_dir / "concat.ffconcat"
    lines = ["ffconcat version 1.0"]
    for s in valid:
        seg_path = ensure_safe_contained_path(data_dir / s["rel_path"], captures_dir, label="segment")
        safe_name = seg_path.name.replace("'", "'\\''")
        lines.append(f"file '{safe_name}'")
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    part_out = sess_dir / "consolidated.mkv.part"
    final_out = sess_dir / "consolidated.mkv"
    cmd = [
        ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "1", "-protocol_whitelist", "file,pipe",
        "-i", str(list_path),
        "-c", "copy",
        "-f", "matroska",
        str(part_out),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=600, shell=False, creationflags=_CREATE_NO_WINDOW)
    if res.returncode != 0 or not part_out.is_file() or part_out.stat().st_size <= 0:
        part_out.unlink(missing_ok=True)
        raise RuntimeError(f"Lossless concat remux failed (rc={res.returncode}). Segment package preserved.")
    os.replace(part_out, final_out)
    imp = ingest_service.import_local_file(str(final_out))
    acq_repo.update_session(
        session_id, media_asset_id=imp.asset.id,
        event_type="consolidated_media", event_message=f"Consolidated {len(valid)} segments losslessly into Media Library (originals preserved).",
    )
    return {"ok": True, "media_asset_id": imp.asset.id, "reused": False, "method": "ffconcat_copy_remux", "segment_count": len(valid)}
