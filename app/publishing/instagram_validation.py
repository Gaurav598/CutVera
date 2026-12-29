"""Versioned, configurable Instagram Reels pre-publish media, QA, approval & client-isolation validator."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.config import InstagramSection
from app.publishing.instagram_schemas import SUPPORTED_PROFESSIONAL_ACCOUNT_TYPES
from app.services.ffprobe import ProbeError, probe_media_file
from app.storage.database import Database
from app.storage.paths import UnsafePathError, ensure_safe_contained_path

_ALLOWED_IG_CONTAINERS = ("mp4", "mov", "quicktime")
_ALLOWED_IG_VIDEO_CODECS = ("h264", "hevc")


@dataclass(frozen=True)
class ReelsValidationCheck:
    id: str
    status: str  # PASS | WARNING | BLOCKED
    detail: str


@dataclass(frozen=True)
class ReelsValidationReport:
    ready: bool
    spec_version: str
    checks: tuple[ReelsValidationCheck, ...]
    resolved_rel_path: str
    resolved_file_path: Path | None
    file_size_bytes: int
    file_sha256: str
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "spec_version": self.spec_version,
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


def _parse_fps(raw: str | None) -> float | None:
    if not raw:
        return None
    if "/" in raw:
        num_s, den_s = raw.split("/", 1)
        try:
            den = float(den_s)
            return float(num_s) / den if den > 0 else None
        except ValueError:
            return None
    try:
        return float(raw)
    except ValueError:
        return None


def validate_for_instagram_reels(
    *,
    db: Database,
    ffprobe_path: str,
    ig_config: InstagramSection,
    data_dir: Path,
    originals_dir: Path,
    renders_dir: Path,
    deliveries_dir: Path,
    media_asset_id: str,
    account: dict[str, Any],
    client_id: str | None = None,
    project_id: str | None = None,
    work_item_id: str | None = None,
    render_revision_id: str | None = None,
    delivery_package_id: str | None = None,
    allow_long_form: bool = False,
) -> ReelsValidationReport:
    """Enforce professional account type, approval/QA gates, client isolation & versioned Reels FFprobe specs."""
    checks: list[ReelsValidationCheck] = []
    target_path: Path | None = None
    target_rel = ""

    # 1. Account status, professional type & client isolation
    if account.get("provider") != "instagram":
        checks.append(ReelsValidationCheck("account_provider", "BLOCKED", "Selected destination is not an Instagram account."))
    elif account.get("status") != "active" or account.get("connection_status") != "connected":
        checks.append(ReelsValidationCheck("account_connection", "BLOCKED", f"Account status={account.get('status')}, connection={account.get('connection_status')}. Reauthorize first."))
    else:
        checks.append(ReelsValidationCheck("account_connection", "PASS", f"Account '@{account.get('handle') or account.get('local_alias')}' active & connected."))

    acct_type = str(account.get("account_type") or "").upper()
    if acct_type and acct_type not in SUPPORTED_PROFESSIONAL_ACCOUNT_TYPES:
        checks.append(ReelsValidationCheck("professional_account", "BLOCKED", f"Account type '{acct_type}' is not supported by Meta Reels publishing API (requires BUSINESS or Creator)."))
    elif acct_type:
        checks.append(ReelsValidationCheck("professional_account", "PASS", f"Verified professional account type: {acct_type}."))
    else:
        checks.append(ReelsValidationCheck("professional_account", "WARNING", "Account type not yet verified; refresh account metadata before publishing."))

    acct_client = account.get("client_id")
    if client_id and acct_client and acct_client != client_id and not account.get("allow_cross_client"):
        checks.append(ReelsValidationCheck("client_isolation", "BLOCKED", "Destination Instagram account belongs to another client without explicit cross-client permission."))
    else:
        checks.append(ReelsValidationCheck("client_isolation", "PASS", "Account client ownership permitted."))

    approved_ok = False
    with db.read_connection() as conn:
        asset = conn.execute("SELECT * FROM media_assets WHERE id = ?;", (media_asset_id,)).fetchone()
        if asset is None:
            checks.append(ReelsValidationCheck("media_exists", "BLOCKED", "Media asset record not found."))
            return ReelsValidationReport(False, ig_config.reels_spec_version, tuple(checks), "", None, 0, "", "Blocked: media asset not found.")

        if render_revision_id:
            rev = conn.execute("SELECT * FROM render_revisions WHERE id = ?;", (render_revision_id,)).fetchone()
            if rev is None:
                checks.append(ReelsValidationCheck("render_revision", "BLOCKED", "Specified render revision not found."))
            elif rev["status"] in {"running", "failed", "cancelled"}:
                checks.append(ReelsValidationCheck("render_revision", "BLOCKED", f"Render revision status '{rev['status']}' cannot be published."))
            else:
                qa = conn.execute("SELECT overall_status FROM render_qa_reports WHERE render_revision_id = ?;", (render_revision_id,)).fetchone()
                qa_st = str(qa["overall_status"]) if qa else "MISSING"
                if qa_st == "FAILED":
                    checks.append(ReelsValidationCheck("render_qa", "BLOCKED", "Render QA status is FAILED — cannot publish."))
                elif qa_st == "PASS":
                    checks.append(ReelsValidationCheck("render_qa", "PASS", "Render QA passed."))
                else:
                    checks.append(ReelsValidationCheck("render_qa", "WARNING", f"Render QA status is {qa_st}; review recommended."))
                if rev["approved"]:
                    approved_ok = True
                    checks.append(ReelsValidationCheck("approval", "PASS", "Render revision explicitly approved."))
                else:
                    checks.append(ReelsValidationCheck("approval", "BLOCKED", "Render revision is not approved yet."))
                if rev["output_rel_path"]:
                    target_rel = str(rev["output_rel_path"])
                    try:
                        target_path = ensure_safe_contained_path(data_dir / target_rel, renders_dir, label="render output")
                    except UnsafePathError:
                        target_path = None
        elif delivery_package_id:
            pkg = conn.execute("SELECT * FROM delivery_packages WHERE id = ?;", (delivery_package_id,)).fetchone()
            if pkg is None or pkg["status"] not in {"verified", "delivered"}:
                checks.append(ReelsValidationCheck("delivery_approval", "BLOCKED", "Delivery package must exist and be verified or delivered."))
            else:
                approved_ok = True
                checks.append(ReelsValidationCheck("delivery_approval", "PASS", f"Delivery package #{pkg['package_number']} ({pkg['status']})."))
        elif work_item_id:
            wi = conn.execute("SELECT * FROM clip_work_items WHERE id = ?;", (work_item_id,)).fetchone()
            if wi is None:
                checks.append(ReelsValidationCheck("work_item_approval", "BLOCKED", "Clip work item not found."))
            elif wi["status"] not in {"approved", "delivery_ready", "delivered"}:
                checks.append(ReelsValidationCheck("work_item_approval", "BLOCKED", f"Clip work item status '{wi['status']}' requires human approval first."))
            else:
                approved_ok = True
                checks.append(ReelsValidationCheck("work_item_approval", "PASS", f"Clip work item status '{wi['status']}'."))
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
            checks.append(ReelsValidationCheck("approval", "PASS", "Explicit asset upload authorized by operator."))
        else:
            checks.append(ReelsValidationCheck("approval", "BLOCKED", "Requires approved render revision, clip work item, delivery package, or explicit allow_long_form=true."))

        if project_id:
            proj = conn.execute("SELECT client_id FROM projects WHERE id = ?;", (project_id,)).fetchone()
            if proj and client_id and proj["client_id"] != client_id:
                checks.append(ReelsValidationCheck("project_client_match", "BLOCKED", "Selected project belongs to a different client."))
            elif proj and acct_client and proj["client_id"] != acct_client and not account.get("allow_cross_client"):
                checks.append(ReelsValidationCheck("project_account_isolation", "BLOCKED", "Project client differs from Instagram account client."))

        acq = conn.execute(
            "SELECT sa.authorization_basis FROM acquisition_sessions s JOIN source_authorization_audit sa ON sa.session_id = s.id WHERE s.media_asset_id = ? LIMIT 1;",
            (media_asset_id,),
        ).fetchone()
        if acq is not None:
            checks.append(ReelsValidationCheck("source_authorization", "PASS", f"Recorded basis: {acq['authorization_basis']}."))
        else:
            checks.append(ReelsValidationCheck("source_authorization", "WARNING", "Local imported media has no acquisition audit entry; confirm rights before publishing."))

        if target_path is None:
            target_rel = str(asset["managed_rel_path"])
            try:
                target_path = ensure_safe_contained_path(data_dir / target_rel, originals_dir, label="media original")
            except UnsafePathError:
                target_path = None

    if target_path is None or not target_path.is_file():
        checks.append(ReelsValidationCheck("file_exists", "BLOCKED", "Target media file is missing on disk."))
        return ReelsValidationReport(False, ig_config.reels_spec_version, tuple(checks), target_rel, None, 0, "", "Blocked: file missing.")
    if target_path.name.endswith(".part"):
        checks.append(ReelsValidationCheck("file_finalized", "BLOCKED", "Incomplete .part file cannot be published."))
        return ReelsValidationReport(False, ig_config.reels_spec_version, tuple(checks), target_rel, None, 0, "", "Blocked: incomplete file.")

    size = target_path.stat().st_size
    if size <= 0:
        checks.append(ReelsValidationCheck("file_size", "BLOCKED", "Target file is 0 bytes."))
    elif size > ig_config.reels_max_file_size_bytes:
        checks.append(ReelsValidationCheck("file_size", "BLOCKED", f"File size ({size:,} B) exceeds Reels hard limit ({ig_config.reels_max_file_size_bytes:,} B)."))
    elif size > ig_config.reels_warn_file_size_bytes:
        checks.append(ReelsValidationCheck("file_size", "WARNING", f"File size ({size:,} B) exceeds recommended 300 MiB partner limit ({ig_config.reels_warn_file_size_bytes:,} B)."))
    else:
        checks.append(ReelsValidationCheck("file_size", "PASS", f"Finalized file ({size:,} bytes) within Reels limits."))

    try:
        pm = probe_media_file(ffprobe_path, target_path, require_video=True)
        cont_low = pm.container_format.lower()
        cont_ok = any(c in cont_low for c in _ALLOWED_IG_CONTAINERS)
        checks.append(ReelsValidationCheck("container", "PASS" if cont_ok else "BLOCKED", f"{pm.container_format} (requires MP4 or MOV)"))

        vcodec = (pm.video_codec or "").lower()
        vcodec_ok = any(c in vcodec for c in _ALLOWED_IG_VIDEO_CODECS)
        checks.append(ReelsValidationCheck("video_codec", "PASS" if vcodec_ok else "BLOCKED", f"{pm.video_codec or 'unknown'} (requires H.264 or HEVC)"))

        if pm.pixel_format and pm.pixel_format != "yuv420p":
            checks.append(ReelsValidationCheck("pixel_format", "WARNING", f"{pm.pixel_format}; yuv420p (4:2:0) is strongly recommended by Meta."))

        fps = _parse_fps(pm.frame_rate.raw if pm.frame_rate else None)
        if fps is None:
            checks.append(ReelsValidationCheck("frame_rate", "WARNING", "Could not determine exact frame rate."))
        elif ig_config.reels_min_fps <= fps <= ig_config.reels_max_fps:
            checks.append(ReelsValidationCheck("frame_rate", "PASS", f"{fps:.2f} fps (within {ig_config.reels_min_fps}-{ig_config.reels_max_fps} fps)"))
        else:
            checks.append(ReelsValidationCheck("frame_rate", "BLOCKED", f"{fps:.2f} fps outside supported {ig_config.reels_min_fps}-{ig_config.reels_max_fps} fps range."))

        dur = pm.duration_sec or 0.0
        if dur < ig_config.reels_min_duration_sec:
            checks.append(ReelsValidationCheck("duration", "BLOCKED", f"{dur:.2f}s below Reels minimum {ig_config.reels_min_duration_sec:.1f}s."))
        elif dur > ig_config.reels_max_duration_sec:
            checks.append(ReelsValidationCheck("duration", "BLOCKED", f"{dur:.2f}s exceeds Reels API max {ig_config.reels_max_duration_sec:.0f}s."))
        elif dur > ig_config.reels_warn_duration_sec:
            checks.append(ReelsValidationCheck("duration", "WARNING", f"{dur:.2f}s exceeds 90s; check Reels tab/discovery eligibility."))
        else:
            checks.append(ReelsValidationCheck("duration", "PASS", f"{dur:.2f}s"))

        if pm.width and pm.height:
            ar = pm.width / pm.height
            if ar < 0.01 or ar > 10.0:
                checks.append(ReelsValidationCheck("aspect_ratio", "BLOCKED", f"{pm.width}x{pm.height} ({ar:.3f}) outside Meta container bounds."))
            elif 0.52 <= ar <= 0.60:
                checks.append(ReelsValidationCheck("aspect_ratio", "PASS", f"{pm.width}x{pm.height} (vertical 9:16 Reels-ready)"))
            else:
                checks.append(ReelsValidationCheck("aspect_ratio", "WARNING", f"{pm.width}x{pm.height} ({ar:.3f}) is not 9:16 vertical; Instagram may crop or letterbox."))
        else:
            checks.append(ReelsValidationCheck("resolution", "BLOCKED", "Missing video width/height metadata."))

        if pm.audio_stream_count < 1:
            checks.append(ReelsValidationCheck("audio_stream", "WARNING", "No audio stream detected; silent Reels are allowed only when intentional."))
        else:
            a0 = pm.audio_streams[0]
            acodec = (a0.codec or "").lower()
            if acodec != "aac":
                checks.append(ReelsValidationCheck("audio_codec", "BLOCKED", f"Audio codec '{a0.codec}' is unsupported; Reels requires AAC."))
            else:
                checks.append(ReelsValidationCheck("audio_codec", "PASS", f"AAC ({a0.sample_rate} Hz, {a0.channels} ch)"))
            if a0.sample_rate and a0.sample_rate != 48000:
                checks.append(ReelsValidationCheck("audio_sample_rate", "WARNING", f"Sample rate {a0.sample_rate} Hz; 48,000 Hz is recommended for Meta Reels."))
    except ProbeError as exc:
        checks.append(ReelsValidationCheck("ffprobe", "BLOCKED", f"FFprobe failed: {exc.message}"))

    has_blocked = any(c.status == "BLOCKED" for c in checks)
    file_sha = _stream_sha256(target_path) if approved_ok and not has_blocked else ""
    ready = not has_blocked
    n_pass = sum(1 for c in checks if c.status == "PASS")
    n_warn = sum(1 for c in checks if c.status == "WARNING")
    n_blk = sum(1 for c in checks if c.status == "BLOCKED")
    return ReelsValidationReport(
        ready=ready,
        spec_version=ig_config.reels_spec_version,
        checks=tuple(checks),
        resolved_rel_path=target_rel,
        resolved_file_path=target_path,
        file_size_bytes=size,
        file_sha256=file_sha,
        summary=f"{'READY' if ready else 'BLOCKED'} (spec {ig_config.reels_spec_version}): {n_pass} pass, {n_warn} warn, {n_blk} blocked.",
    )
