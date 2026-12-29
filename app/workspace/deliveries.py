"""Immutable local delivery packaging with SHA-256 manifests and optional stdlib ZIP archives."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from app.config import AppConfig
from app.services.media_ingest import stream_sha256
from app.services.resources import DiskSpaceGuard
from app.storage.database import Database
from app.storage.paths import ensure_safe_contained_path


class DeliveryError(RuntimeError):
    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_slug(raw: str, fallback: str = "clip") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw or "")).strip("_")[:48]
    return cleaned or fallback


class DeliveryService:
    """Packages strictly approved, QA-passing renders into immutable versioned delivery folders."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: Database,
        base_dir: Path | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.data_dir = config.resolved_data_dir(base_dir)
        self.renders_dir = config.resolved_renders_dir(base_dir)
        self.deliveries_dir = config.resolved_deliveries_dir(base_dir)
        self.disk_guard = DiskSpaceGuard.from_config(config, base_dir)

    def create_package(
        self,
        *,
        project_id: str,
        work_item_ids: Sequence[str],
        label: str = "",
        notes: str = "",
        create_zip: bool = True,
    ) -> dict[str, Any]:
        unique_ids = list(dict.fromkeys(str(i) for i in work_item_ids if str(i).strip()))
        if not unique_ids:
            raise DeliveryError("no_items", "Select at least one approved clip to package.")

        with self.db.read_connection() as conn:
            proj = conn.execute("SELECT * FROM projects WHERE id = ?;", (project_id,)).fetchone()
            if proj is None:
                raise DeliveryError("project_not_found", "Project not found.", status_code=404)
            client_id = str(proj["client_id"])
            project_name = str(proj["name"])

            prepared: list[dict[str, Any]] = []
            total_bytes = 0
            for wid in unique_ids:
                wi = conn.execute("SELECT * FROM clip_work_items WHERE id = ?;", (wid,)).fetchone()
                if wi is None or str(wi["project_id"] or "") != project_id:
                    raise DeliveryError("item_not_in_project", f"Clip {wid} does not belong to this project.", status_code=404)
                if str(wi["status"]) not in {"approved", "delivery_ready", "delivered"}:
                    raise DeliveryError(
                        "clip_not_approved",
                        f"Clip '{wi['title'] or wid}' is '{wi['status']}'; only explicitly approved clips may be packaged.",
                        status_code=409,
                    )
                rev_id = wi["active_revision_id"]
                if not rev_id:
                    raise DeliveryError("missing_render", f"Clip '{wi['title'] or wid}' has no rendered revision.", status_code=409)
                rev = conn.execute("SELECT * FROM render_revisions WHERE id = ?;", (rev_id,)).fetchone()
                if rev is None or not rev["output_rel_path"]:
                    raise DeliveryError("missing_render_file", f"Render revision {rev_id} output is missing.", status_code=409)
                if not bool(rev["approved"]):
                    raise DeliveryError("revision_not_approved", f"Render revision {rev_id} is not approved.", status_code=409)
                qa = conn.execute("SELECT overall_status FROM render_qa_reports WHERE render_revision_id = ?;", (rev_id,)).fetchone()
                qa_status = str(qa["overall_status"]) if qa is not None else "MISSING"
                if qa_status not in {"PASS", "WARNING"}:
                    raise DeliveryError(
                        "qa_not_passing",
                        f"Clip '{wi['title'] or wid}' QA status is '{qa_status}'. Only PASS or WARNING renders may be delivered.",
                        status_code=409,
                    )
                spec = conn.execute("SELECT * FROM render_specs WHERE id = ?;", (rev["render_spec_id"],)).fetchone()
                if spec is None:
                    raise DeliveryError("missing_spec", f"Render spec missing for revision {rev_id}.", status_code=500)

                src_file = ensure_safe_contained_path(
                    self.data_dir / str(rev["output_rel_path"]), self.renders_dir, label="render output"
                )
                if not src_file.is_file():
                    raise DeliveryError("render_missing_on_disk", "Approved render MP4 is missing on disk.", status_code=409)
                fsize = src_file.stat().st_size
                total_bytes += fsize
                prepared.append({
                    "work_item_id": wid,
                    "title": str(wi["title"] or wid[:8]),
                    "revision_id": str(rev_id),
                    "revision_number": int(rev["revision_number"]),
                    "src_file": src_file,
                    "size_bytes": fsize,
                    "brand_id": str(spec["brand_profile_id"]),
                    "brand_version": int(spec["brand_profile_version"]),
                    "export_profile_id": str(spec["export_profile_id"]),
                    "export_profile_version": int(spec["export_profile_version"]),
                    "qa_status": qa_status,
                })

            next_num_row = conn.execute(
                "SELECT COALESCE(MAX(package_number), 0) + 1 AS n FROM delivery_packages WHERE project_id = ?;",
                (project_id,),
            ).fetchone()
            pkg_num = int(next_num_row["n"])

        self.disk_guard.ensure_writable(required_bytes=total_bytes * (2 if create_zip else 1) + 1_048_576)

        pkg_rel = f"deliveries/{client_id}/{project_id}/delivery-{pkg_num:03d}"
        pkg_dir = ensure_safe_contained_path(
            self.data_dir / pkg_rel, self.deliveries_dir, label="delivery directory"
        )
        if pkg_dir.exists():
            raise DeliveryError("package_exists", "Refusing to overwrite an existing delivery directory.", status_code=409)
        clips_dir = pkg_dir / "clips"
        clips_dir.mkdir(parents=True, exist_ok=False)

        pkg_id = str(uuid.uuid4())
        now = _utc_now()
        manifest_items: list[dict[str, Any]] = []
        db_items: list[dict[str, Any]] = []

        try:
            for idx, item in enumerate(prepared, start=1):
                slug = _safe_slug(item["title"], f"clip_{idx}")
                dst_name = f"{idx:02d}_{slug}_rev{item['revision_number']:03d}.mp4"
                dst_file = ensure_safe_contained_path(clips_dir / dst_name, clips_dir, label="delivery clip")
                part_file = ensure_safe_contained_path(clips_dir / f"{dst_name}.part", clips_dir, label="delivery clip part")
                shutil.copy2(item["src_file"], part_file)
                os.replace(part_file, dst_file)
                digest, verified_size = stream_sha256(dst_file)
                manifest_items.append({
                    "filename": f"clips/{dst_name}",
                    "title": item["title"],
                    "work_item_id": item["work_item_id"],
                    "render_revision_id": item["revision_id"],
                    "revision_number": item["revision_number"],
                    "sha256": digest,
                    "size_bytes": verified_size,
                    "brand_profile": f"{item['brand_id']}@v{item['brand_version']}",
                    "export_profile": f"{item['export_profile_id']}@v{item['export_profile_version']}",
                    "qa_status": item["qa_status"],
                })
                db_items.append({
                    "id": str(uuid.uuid4()),
                    "package_id": pkg_id,
                    "work_item_id": item["work_item_id"],
                    "render_revision_id": item["revision_id"],
                    "clip_filename": f"clips/{dst_name}",
                    "output_sha256": digest,
                    "file_size_bytes": verified_size,
                    "brand_id": item["brand_id"],
                    "brand_version": item["brand_version"],
                    "export_profile_id": item["export_profile_id"],
                    "export_profile_version": item["export_profile_version"],
                    "qa_status": item["qa_status"],
                })

            manifest = {
                "manifest_version": 1,
                "package_id": pkg_id,
                "package_number": pkg_num,
                "client_id": client_id,
                "project_id": project_id,
                "project_name": project_name,
                "label": label or f"Delivery #{pkg_num}",
                "notes": notes,
                "created_at": now,
                "item_count": len(manifest_items),
                "items": manifest_items,
            }
            manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=True).encode("utf-8")
            manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
            manifest_path = pkg_dir / "manifest.json"
            manifest_part = pkg_dir / "manifest.json.part"
            manifest_part.write_bytes(manifest_bytes)
            os.replace(manifest_part, manifest_path)

            zip_rel: str | None = None
            if create_zip:
                zip_name = f"delivery-{pkg_num:03d}.zip"
                zip_path = ensure_safe_contained_path(pkg_dir / zip_name, pkg_dir, label="delivery zip")
                zip_part = ensure_safe_contained_path(pkg_dir / f"{zip_name}.part", pkg_dir, label="delivery zip part")
                with zipfile.ZipFile(zip_part, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
                    zf.write(manifest_path, arcname="manifest.json")
                    for mi in manifest_items:
                        cfile = clips_dir / Path(mi["filename"]).name
                        zf.write(cfile, arcname=mi["filename"])
                os.replace(zip_part, zip_path)
                zip_rel = zip_path.relative_to(self.data_dir).as_posix()

            with self.db.write_transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO delivery_packages (
                        id, client_id, project_id, package_number, label, rel_dir, zip_rel_path,
                        manifest_sha256, item_count, status, notes, created_at, delivered_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'verified', ?, ?, NULL);
                    """,
                    (
                        pkg_id, client_id, project_id, pkg_num, label or f"Delivery #{pkg_num}",
                        pkg_rel, zip_rel, manifest_sha, len(db_items), notes, now,
                    ),
                )
                for di in db_items:
                    conn.execute(
                        """
                        INSERT INTO delivery_items (
                            id, package_id, work_item_id, render_revision_id, clip_filename,
                            output_sha256, file_size_bytes, brand_id, brand_version,
                            export_profile_id, export_profile_version, qa_status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            di["id"], di["package_id"], di["work_item_id"], di["render_revision_id"],
                            di["clip_filename"], di["output_sha256"], di["file_size_bytes"],
                            di["brand_id"], di["brand_version"], di["export_profile_id"],
                            di["export_profile_version"], di["qa_status"], now,
                        ),
                    )
                    conn.execute(
                        "UPDATE clip_work_items SET status = 'delivery_ready', updated_at = ? WHERE id = ? AND status = 'approved';",
                        (now, di["work_item_id"]),
                    )
                conn.execute(
                    """
                    INSERT INTO review_events (entity_type, entity_id, previous_status, next_status, event_type, actor, notes, metadata_json, created_at)
                    VALUES ('delivery', ?, NULL, 'verified', 'delivery_packaged', 'user', ?, ?, ?);
                    """,
                    (pkg_id, notes or f"Packaged {len(db_items)} approved clip(s).", json.dumps({"project_id": project_id}), now),
                )
        except Exception:
            if pkg_dir.exists():
                shutil.rmtree(pkg_dir, ignore_errors=True)
            raise

        return self.get_package(pkg_id) or {}

    def verify_package(self, package_id: str) -> dict[str, Any]:
        pkg = self.get_package(package_id)
        if pkg is None:
            raise DeliveryError("not_found", "Delivery package not found.", status_code=404)
        pkg_dir = ensure_safe_contained_path(
            self.data_dir / pkg["rel_dir"], self.deliveries_dir, label="delivery dir"
        )
        manifest_path = pkg_dir / "manifest.json"
        if not manifest_path.is_file():
            return {"package_id": package_id, "ok": False, "error": "manifest.json missing", "checks": []}
        raw = manifest_path.read_bytes()
        manifest_ok = hashlib.sha256(raw).hexdigest() == pkg["manifest_sha256"]
        checks: list[dict[str, Any]] = []
        all_ok = manifest_ok
        for item in pkg["items"]:
            c_path = ensure_safe_contained_path(
                pkg_dir / item["clip_filename"], pkg_dir, label="delivery clip"
            )
            if not c_path.is_file():
                checks.append({"filename": item["clip_filename"], "ok": False, "reason": "missing"})
                all_ok = False
                continue
            digest, fsize = stream_sha256(c_path)
            ok = digest == item["output_sha256"] and fsize == item["file_size_bytes"]
            if not ok:
                all_ok = False
            checks.append({
                "filename": item["clip_filename"],
                "ok": ok,
                "expected_sha256": item["output_sha256"],
                "actual_sha256": digest,
                "size_bytes": fsize,
            })
        return {
            "package_id": package_id,
            "ok": all_ok,
            "manifest_sha256_match": manifest_ok,
            "checks": checks,
        }

    def mark_delivered(self, package_id: str, *, notes: str = "") -> dict[str, Any]:
        pkg = self.get_package(package_id)
        if pkg is None:
            raise DeliveryError("not_found", "Delivery package not found.", status_code=404)
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                "UPDATE delivery_packages SET status = 'delivered', delivered_at = ?, notes = CASE WHEN ? != '' THEN ? ELSE notes END WHERE id = ?;",
                (now, notes, notes, package_id),
            )
            for item in pkg["items"]:
                conn.execute(
                    "UPDATE clip_work_items SET status = 'delivered', updated_at = ? WHERE id = ?;",
                    (now, item["work_item_id"]),
                )
            conn.execute(
                """
                INSERT INTO review_events (entity_type, entity_id, previous_status, next_status, event_type, actor, notes, metadata_json, created_at)
                VALUES ('delivery', ?, ?, 'delivered', 'delivery_marked_delivered', 'user', ?, '{}', ?);
                """,
                (package_id, pkg["status"], notes, now),
            )
        return self.get_package(package_id) or {}

    def get_package(self, package_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM delivery_packages WHERE id = ?;", (package_id,)).fetchone()
            if row is None:
                return None
            items = conn.execute("SELECT * FROM delivery_items WHERE package_id = ? ORDER BY clip_filename ASC;", (package_id,)).fetchall()
        return {
            "id": str(row["id"]),
            "client_id": str(row["client_id"]),
            "project_id": str(row["project_id"]),
            "package_number": int(row["package_number"]),
            "label": str(row["label"]),
            "rel_dir": str(row["rel_dir"]),
            "zip_rel_path": row["zip_rel_path"],
            "manifest_sha256": str(row["manifest_sha256"]),
            "item_count": int(row["item_count"]),
            "status": str(row["status"]),
            "notes": str(row["notes"]),
            "created_at": str(row["created_at"]),
            "delivered_at": row["delivered_at"],
            "items": [
                {
                    "id": str(i["id"]),
                    "package_id": str(i["package_id"]),
                    "work_item_id": str(i["work_item_id"]),
                    "render_revision_id": str(i["render_revision_id"]),
                    "clip_filename": str(i["clip_filename"]),
                    "output_sha256": str(i["output_sha256"]),
                    "file_size_bytes": int(i["file_size_bytes"]),
                    "brand_id": str(i["brand_id"]),
                    "brand_version": int(i["brand_version"]),
                    "export_profile_id": str(i["export_profile_id"]),
                    "export_profile_version": int(i["export_profile_version"]),
                    "qa_status": str(i["qa_status"]),
                    "created_at": str(i["created_at"]),
                }
                for i in items
            ],
        }

    def list_packages(self, *, project_id: str | None = None, client_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        lim = min(200, max(1, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if client_id:
            clauses.append("client_id = ?")
            params.append(client_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(lim)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT id FROM delivery_packages {where} ORDER BY created_at DESC LIMIT ?;",
                params,
            ).fetchall()
        return [self.get_package(str(r["id"])) for r in rows if r is not None]  # type: ignore[misc]
