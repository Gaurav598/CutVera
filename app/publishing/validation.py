"""Pre-publish technical, QA, approval, authorization & client-isolation validator."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.services.ffprobe import ProbeError, probe_media_file
from app.storage.database import Database
from app.storage.paths import UnsafePathError, ensure_safe_contained_path

_ALLOWED_CONTAINERS = ("mp4", "mov", "matroska", "webm", "avi")
_ALLOWED_CODECS = ("h264", "hevc", "vp9", "av1")
_THUMB_EXTS = frozenset({".jpg", ".jpeg", ".png"})
_CAPTION_EXTS = frozenset({".srt", ".vtt", ".sbv"})


@dataclass(frozen=True)
class ValidationCheck:
    id: str
    status: str  # PASS | WARNING | BLOCKED
    detail: str


@dataclass(frozen=True)
class PrePublishValidationReport:
    ready: bool
    checks: tuple[ValidationCheck, ...]
    resolved_file_path: Path | None
    resolved_rel_path: str
    file_size_bytes: int
    file_sha256: str
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "checks": [asdict(c) for c in self.checks],
            "resolved_rel_path": self.resolved_rel_path,
            "file_size_bytes": self.file_size_bytes,
            "file_sha256": self.file_sha256,
            "summary": self.summary,
        }


def _stream_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(1_048_576)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def validate_optional_asset_path(rel_path: str | None, allowed_roots: tuple[Path, ...], exts: frozenset[str], label: str) -> Path | None:
    if not rel_path or not rel_path.strip():
        return None
    for root in allowed_roots:
        try:
            cand = ensure_safe_contained_path(root / rel_path.strip(), root, label=label)
            if cand.is_file() and cand.suffix.lower() in exts:
                return cand
        except UnsafePathError:
            continue
    raise ValueError(f"Configured {label} file was not found inside managed directories or has an unsupported extension.")


def validate_for_youtube_publish(
    *,
    db: Database,
    ffprobe_path: str,
    data_dir: Path,
    originals_dir: Path,
    renders_dir: Path,
    deliveries_dir: Path,
    media_asset_id: str,
    channel: dict[str, Any],
    client_id: str | None = None,
    project_id: str | None = None,
    work_item_id: str | None = None,
    render_revision_id: str | None = None,
    delivery_package_id: str | None = None,
    allow_long_form: bool = False,
) -> PrePublishValidationReport:
    """Block unapproved, failed-QA, incomplete, cross-client, or corrupt media before uploading."""
    checks: list[ValidationCheck] = []
    target_path: Path | None = None
    target_rel = ""
    file_size = 0
    file_sha = ""

    # 1. Channel health & client isolation check
    if channel.get("status") != "active" or channel.get("connection_status") != "connected":
        checks.append(ValidationCheck("channel_connection", "BLOCKED", f"Channel status={channel.get('status')}, connection={channel.get('connection_status')}. Reconnect first."))
    else:
        checks.append(ValidationCheck("channel_connection", "PASS", f"Channel '{channel.get('local_alias')}' active & connected."))

    ch_client = channel.get("client_id")
    if client_id and ch_client and ch_client != client_id and not channel.get("allow_cross_client"):
        checks.append(ValidationCheck("client_isolation", "BLOCKED", "Destination channel belongs to a different client without explicit cross-client permission."))
    else:
        checks.append(ValidationCheck("client_isolation", "PASS", "Channel client ownership permitted."))

    with db.read_connection() as conn:
        asset = conn.execute("SELECT * FROM media_assets WHERE id = ?;", (media_asset_id,)).fetchone()
        if asset is None:
            checks.append(ValidationCheck("media_exists", "BLOCKED", "Media asset record not found."))
            return PrePublishValidationReport(False, tuple(checks), None, "", 0, "", "Blocked: media asset not found.")

        # 2. Approval & Render QA gates
        approved_ok = False
        if render_revision_id:
            rev = conn.execute("SELECT * FROM render_revisions WHERE id = ?;", (render_revision_id,)).fetchone()
            if rev is None:
                checks.append(ValidationCheck("render_revision", "BLOCKED", "Specified render revision not found."))
            elif rev["status"] in {"running", "failed", "cancelled"}:
                checks.append(ValidationCheck("render_revision", "BLOCKED", f"Render revision status '{rev['status']}' cannot be published."))
            else:
                qa = conn.execute("SELECT overall_status FROM render_qa_reports WHERE render_revision_id = ?;", (render_revision_id,)).fetchone()
                qa_st = str(qa["overall_status"]) if qa else "MISSING"
                if qa_st == "FAILED":
                    checks.append(ValidationCheck("render_qa", "BLOCKED", "Render QA status is FAILED — cannot publish."))
                elif qa_st == "PASS":
                    checks.append(ValidationCheck("render_qa", "PASS", "Render QA passed."))
                else:
                    checks.append(ValidationCheck("render_qa", "WARNING", f"Render QA status is {qa_st}; review recommended."))
                if rev["approved"]:
                    approved_ok = True
                    checks.append(ValidationCheck("approval", "PASS", "Render revision explicitly approved."))
                else:
                    checks.append(ValidationCheck("approval", "BLOCKED", "Render revision is not approved yet."))
                if rev["output_rel_path"]:
                    target_rel = str(rev["output_rel_path"])
                    try:
                        target_path = ensure_safe_contained_path(data_dir / target_rel, renders_dir, label="render output")
                    except UnsafePathError:
                        target_path = None
        elif delivery_package_id:
            pkg = conn.execute("SELECT * FROM delivery_packages WHERE id = ?;", (delivery_package_id,)).fetchone()
            if pkg is None or pkg["status"] not in {"verified", "delivered"}:
                checks.append(ValidationCheck("delivery_approval", "BLOCKED", "Delivery package must exist and be verified or delivered."))
            else:
                approved_ok = True
                checks.append(ValidationCheck("delivery_approval", "PASS", f"Delivery package #{pkg['package_number']} ({pkg['status']})."))
        elif work_item_id:
            wi = conn.execute("SELECT * FROM clip_work_items WHERE id = ?;", (work_item_id,)).fetchone()
            if wi is None:
                checks.append(ValidationCheck("work_item_approval", "BLOCKED", "Clip work item not found."))
            elif wi["status"] not in {"approved", "delivery_ready", "delivered"}:
                checks.append(ValidationCheck("work_item_approval", "BLOCKED", f"Clip work item status '{wi['status']}' requires human approval first."))
            else:
                approved_ok = True
                checks.append(ValidationCheck("work_item_approval", "PASS", f"Clip work item status '{wi['status']}'."))
                if wi["active_revision_id"]:
                    rev = conn.execute("SELECT output_rel_path FROM render_revisions WHERE id = ?;", (wi["active_revision_id"],)).fetchone()
                    if rev and rev["output_rel_path"]:
                        target_rel = str(rev["output_rel_path"])
                        try:
                            target_path = ensure_safe_contained_path(data_dir / target_rel, renders_dir, label="render output")
                        except UnsafePathError:
                            target_path = None
        elif allow_long_form:
            approved_ok = True
            checks.append(ValidationCheck("approval", "PASS", "Explicit long-form Media Library asset upload approved by operator."))
        else:
            checks.append(ValidationCheck("approval", "BLOCKED", "Unreviewed assets require an approved render revision, clip work item, delivery package, or explicit allow_long_form=true."))

        # Cross-client project check
        if project_id:
            proj = conn.execute("SELECT client_id FROM projects WHERE id = ?;", (project_id,)).fetchone()
            if proj and client_id and proj["client_id"] != client_id:
                checks.append(ValidationCheck("project_client_match", "BLOCKED", "Selected project belongs to a different client."))
            elif proj and ch_client and proj["client_id"] != ch_client and not channel.get("allow_cross_client"):
                checks.append(ValidationCheck("project_channel_isolation", "BLOCKED", "Project client differs from destination channel client."))

        # Check source authorization provenance if an acquisition source exists
        acq = conn.execute(
            "SELECT sa.authorization_basis FROM acquisition_sessions s JOIN source_authorization_audit sa ON sa.session_id = s.id WHERE s.media_asset_id = ? LIMIT 1;",
            (media_asset_id,),
        ).fetchone()
        if acq is not None:
            checks.append(ValidationCheck("source_authorization", "PASS", f"Recorded basis: {acq['authorization_basis']}."))
        else:
            checks.append(ValidationCheck("source_authorization", "WARNING", "Local imported media has no acquisition audit entry; ensure you hold rights to publish."))

        if target_path is None:
            target_rel = str(asset["managed_rel_path"])
            try:
                target_path = ensure_safe_contained_path(data_dir / target_rel, originals_dir, label="media original")
            except UnsafePathError:
                target_path = None

    # 3. Physical file & FFprobe technical validation
    if target_path is None or not target_path.is_file():
        checks.append(ValidationCheck("file_exists", "BLOCKED", "Target media file is missing on disk."))
        return PrePublishValidationReport(False, tuple(checks), None, target_rel, 0, "", "Blocked: file missing.")
    if target_path.name.endswith(".part"):
        checks.append(ValidationCheck("file_finalized", "BLOCKED", "Incomplete .part file cannot be published."))
        return PrePublishValidationReport(False, tuple(checks), None, target_rel, 0, "", "Blocked: incomplete file.")

    file_size = target_path.stat().st_size
    if file_size <= 0:
        checks.append(ValidationCheck("file_size", "BLOCKED", "Target media file is 0 bytes."))
        return PrePublishValidationReport(False, tuple(checks), None, target_rel, 0, "", "Blocked: empty file.")
    checks.append(ValidationCheck("file_exists", "PASS", f"Finalized file verified ({file_size:,} bytes)."))

    try:
        pm = probe_media_file(ffprobe_path, target_path, require_video=True)
        cont_ok = any(c in pm.container_format.lower() for c in _ALLOWED_CONTAINERS)
        codec_ok = any(c in (pm.video_codec or "").lower() for c in _ALLOWED_CODECS)
        checks.append(ValidationCheck("container", "PASS" if cont_ok else "BLOCKED", pm.container_format))
        checks.append(ValidationCheck("video_codec", "PASS" if codec_ok else "WARNING", pm.video_codec or "unknown"))
        checks.append(ValidationCheck("duration", "PASS" if (pm.duration_sec or 0) >= 0.5 else "BLOCKED", f"{(pm.duration_sec or 0):.2f}s"))
        checks.append(ValidationCheck("resolution", "PASS" if (pm.width and pm.height) else "BLOCKED", f"{pm.width}x{pm.height}"))
        ar = (pm.width / pm.height) if (pm.width and pm.height) else 0.0
        checks.append(ValidationCheck("aspect_ratio", "PASS", f"{ar:.3f} ({'vertical/Shorts-ready' if ar < 1.0 else 'landscape'})"))
        checks.append(ValidationCheck("audio_stream", "PASS" if pm.audio_stream_count >= 1 else "WARNING", f"count={pm.audio_stream_count}"))
    except ProbeError as exc:
        checks.append(ValidationCheck("ffprobe", "BLOCKED", f"FFprobe failed: {exc.message}"))

    file_sha = _stream_sha256(target_path) if approved_ok and not any(c.status == "BLOCKED" for c in checks) else ""
    ready = not any(c.status == "BLOCKED" for c in checks)
    n_pass = sum(1 for c in checks if c.status == "PASS")
    n_warn = sum(1 for c in checks if c.status == "WARNING")
    n_blk = sum(1 for c in checks if c.status == "BLOCKED")
    summary = f"{'READY' if ready else 'BLOCKED'}: {n_pass} pass, {n_warn} warn, {n_blk} blocked."
    return PrePublishValidationReport(ready, tuple(checks), target_path, target_rel, file_size, file_sha, summary)
