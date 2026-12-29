"""SQLite repository for Phase 6 clients, projects, work items, drafts, overrides, reports & overview."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from app.storage.database import Database
from app.workspace.transitions import (
    InvalidWorkflowTransitionError,
    ensure_project_transition,
    ensure_work_item_transition,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_loads_safe(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


class WorkspaceNotFoundError(KeyError):
    """Raised when a workspace entity ID is not found."""


class WorkspaceRepository:
    """Thin transactional persistence layer for Phase 6 commercial clipping operations.

    Never logs client contact details (email, phone, contact person).
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # Clients
    # ------------------------------------------------------------------
    def create_client(
        self,
        *,
        display_name: str,
        contact_person: str = "",
        business_email: str = "",
        phone: str = "",
        content_niche: str = "",
        preferred_language: str = "auto",
        description: str = "",
        notes: str = "",
        default_brand_id: str | None = None,
        default_brand_version: int | None = None,
        default_export_profile_id: str | None = None,
        preferred_captions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO clients (
                    id, display_name, contact_person, business_email, phone,
                    content_niche, preferred_language, description, notes,
                    default_brand_id, default_brand_version, default_export_profile_id,
                    preferred_captions_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?);
                """,
                (
                    cid, display_name.strip(), contact_person.strip(), business_email.strip(),
                    phone.strip(), content_niche.strip(), preferred_language.strip() or "auto",
                    description.strip(), notes.strip(), default_brand_id, default_brand_version,
                    default_export_profile_id,
                    json.dumps(preferred_captions or {}, ensure_ascii=True, separators=(",", ":")),
                    now, now,
                ),
            )
            if default_brand_id:
                ver = int(default_brand_version or 1)
                conn.execute(
                    """
                    INSERT INTO client_brand_assignments (id, client_id, brand_id, brand_version, is_default, notes, created_at)
                    VALUES (?, ?, ?, ?, 1, 'Initial default brand', ?);
                    """,
                    (str(uuid.uuid4()), cid, default_brand_id, ver, now),
                )
        return self.get_client(cid) or {}

    def get_client(self, client_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM clients WHERE id = ?;", (client_id,)).fetchone()
            if row is None:
                return None
            proj_count = int(conn.execute("SELECT COUNT(*) FROM projects WHERE client_id = ?;", (client_id,)).fetchone()[0])
            deliv_count = int(conn.execute("SELECT COUNT(*) FROM delivery_packages WHERE client_id = ?;", (client_id,)).fetchone()[0])
            notes = conn.execute(
                "SELECT * FROM client_notes WHERE client_id = ? ORDER BY created_at DESC LIMIT 100;", (client_id,)
            ).fetchall()
            brands = conn.execute(
                "SELECT * FROM client_brand_assignments WHERE client_id = ? ORDER BY is_default DESC, created_at DESC;", (client_id,)
            ).fetchall()
        out = self._client_row(row)
        out["project_count"] = proj_count
        out["delivery_count"] = deliv_count
        out["notes_history"] = [dict(n) for n in notes]
        out["brand_assignments"] = [
            {
                "id": str(b["id"]),
                "client_id": str(b["client_id"]),
                "brand_id": str(b["brand_id"]),
                "brand_version": int(b["brand_version"]),
                "is_default": bool(b["is_default"]),
                "notes": str(b["notes"]),
                "created_at": str(b["created_at"]),
            }
            for b in brands
        ]
        return out

    def list_clients(
        self,
        *,
        status: str | None = None,
        search: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        lim = min(200, max(1, int(limit)))
        off = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []
        if status in {"active", "archived"}:
            clauses.append("c.status = ?")
            params.append(status)
        if search and search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(c.display_name LIKE ? OR c.content_niche LIKE ? OR c.contact_person LIKE ?)")
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([lim, off])
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT c.*,
                    (SELECT COUNT(*) FROM projects p WHERE p.client_id = c.id) AS project_count,
                    (SELECT COUNT(*) FROM delivery_packages d WHERE d.client_id = c.id) AS delivery_count
                FROM clients c
                {where}
                ORDER BY c.updated_at DESC
                LIMIT ? OFFSET ?;
                """,
                params,
            ).fetchall()
        results = []
        for r in rows:
            item = self._client_row(r)
            item["project_count"] = int(r["project_count"])
            item["delivery_count"] = int(r["delivery_count"])
            results.append(item)
        return results

    def update_client(self, client_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "display_name", "contact_person", "business_email", "phone",
            "content_niche", "preferred_language", "description", "notes",
            "default_brand_id", "default_brand_version", "default_export_profile_id",
        }
        sets: list[str] = []
        params: list[Any] = []
        for k, v in updates.items():
            if k == "preferred_captions" and isinstance(v, dict):
                sets.append("preferred_captions_json = ?")
                params.append(json.dumps(v, ensure_ascii=True, separators=(",", ":")))
            elif k in allowed:
                sets.append(f"{k} = ?")
                params.append(v.strip() if isinstance(v, str) else v)
        if not sets:
            existing = self.get_client(client_id)
            if existing is None:
                raise WorkspaceNotFoundError("Client not found.")
            return existing
        sets.append("updated_at = ?")
        params.append(_utc_now())
        params.append(client_id)
        with self.db.write_transaction() as conn:
            cur = conn.execute(f"UPDATE clients SET {', '.join(sets)} WHERE id = ?;", params)
            if cur.rowcount == 0:
                raise WorkspaceNotFoundError("Client not found.")
        return self.get_client(client_id) or {}

    def set_client_status(self, client_id: str, status: str) -> dict[str, Any]:
        if status not in {"active", "archived"}:
            raise ValueError("Client status must be 'active' or 'archived'.")
        with self.db.write_transaction() as conn:
            cur = conn.execute(
                "UPDATE clients SET status = ?, updated_at = ? WHERE id = ?;",
                (status, _utc_now(), client_id),
            )
            if cur.rowcount == 0:
                raise WorkspaceNotFoundError("Client not found.")
        return self.get_client(client_id) or {}

    def add_client_note(self, client_id: str, *, note_type: str, content: str) -> dict[str, Any]:
        nid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            if conn.execute("SELECT id FROM clients WHERE id = ?;", (client_id,)).fetchone() is None:
                raise WorkspaceNotFoundError("Client not found.")
            conn.execute(
                "INSERT INTO client_notes (id, client_id, note_type, content, created_at) VALUES (?, ?, ?, ?, ?);",
                (nid, client_id, note_type, content.strip(), now),
            )
            conn.execute("UPDATE clients SET updated_at = ? WHERE id = ?;", (now, client_id))
        return {"id": nid, "client_id": client_id, "note_type": note_type, "content": content.strip(), "created_at": now}

    def assign_client_brand(
        self, client_id: str, *, brand_id: str, brand_version: int, is_default: bool = True, notes: str = ""
    ) -> dict[str, Any]:
        aid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            if conn.execute("SELECT id FROM clients WHERE id = ?;", (client_id,)).fetchone() is None:
                raise WorkspaceNotFoundError("Client not found.")
            if is_default:
                conn.execute("UPDATE client_brand_assignments SET is_default = 0 WHERE client_id = ?;", (client_id,))
                conn.execute(
                    "UPDATE clients SET default_brand_id = ?, default_brand_version = ?, updated_at = ? WHERE id = ?;",
                    (brand_id, int(brand_version), now, client_id),
                )
            conn.execute(
                """
                INSERT INTO client_brand_assignments (id, client_id, brand_id, brand_version, is_default, notes, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (aid, client_id, brand_id, int(brand_version), 1 if is_default else 0, notes.strip(), now),
            )
        return self.get_client(client_id) or {}

    @staticmethod
    def _client_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "display_name": str(r["display_name"]),
            "contact_person": str(r["contact_person"]),
            "business_email": str(r["business_email"]),
            "phone": str(r["phone"]),
            "content_niche": str(r["content_niche"]),
            "preferred_language": str(r["preferred_language"]),
            "description": str(r["description"]),
            "notes": str(r["notes"]),
            "default_brand_id": r["default_brand_id"],
            "default_brand_version": r["default_brand_version"],
            "default_export_profile_id": r["default_export_profile_id"],
            "preferred_captions": _json_loads_safe(r["preferred_captions_json"], {}),
            "status": str(r["status"]),
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }

    # ------------------------------------------------------------------
    # Projects
    # ------------------------------------------------------------------
    def create_project(self, *, client_id: str, name: str, data: dict[str, Any]) -> dict[str, Any]:
        pid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            client = conn.execute("SELECT * FROM clients WHERE id = ?;", (client_id,)).fetchone()
            if client is None:
                raise WorkspaceNotFoundError("Client not found.")
            # Inherit client default brand/export explicitly if caller omitted them.
            brand_id = data.get("brand_profile_id") if data.get("brand_profile_id") is not None else client["default_brand_id"]
            brand_ver = data.get("brand_profile_version") if data.get("brand_profile_version") is not None else client["default_brand_version"]
            exp_id = data.get("export_profile_id") if data.get("export_profile_id") is not None else client["default_export_profile_id"]
            conn.execute(
                """
                INSERT INTO projects (
                    id, client_id, name, description, content_type, preferred_language,
                    target_platforms_json, requested_clip_count, target_min_duration_sec, target_max_duration_sec,
                    required_aspect_ratio, brand_profile_id, brand_profile_version, export_profile_id,
                    caption_prefs_json, content_brief, style_notes, deadline_at, status,
                    quoted_fee, agreed_fee, currency, payment_status, delivery_notes,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'planning', ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    pid, client_id, name.strip(),
                    str(data.get("description") or "").strip(),
                    str(data.get("content_type") or "general").strip(),
                    str(data.get("preferred_language") or client["preferred_language"] or "auto").strip(),
                    json.dumps(data.get("target_platforms") or [], ensure_ascii=True),
                    int(data.get("requested_clip_count") or 0),
                    float(data.get("target_min_duration_sec") or 15.0),
                    float(data.get("target_max_duration_sec") or 60.0),
                    str(data.get("required_aspect_ratio") or "9:16").strip(),
                    brand_id, brand_ver, exp_id,
                    json.dumps(data.get("caption_prefs") or {}, ensure_ascii=True),
                    str(data.get("content_brief") or "").strip(),
                    str(data.get("style_notes") or "").strip(),
                    data.get("deadline_at") or None,
                    data.get("quoted_fee"),
                    data.get("agreed_fee"),
                    str(data.get("currency") or "INR").strip().upper()[:8],
                    str(data.get("payment_status") or "unquoted").strip(),
                    str(data.get("delivery_notes") or "").strip(),
                    now, now,
                ),
            )
            conn.execute(
                """
                INSERT INTO review_events (entity_type, entity_id, previous_status, next_status, event_type, actor, notes, metadata_json, created_at)
                VALUES ('project', ?, NULL, 'planning', 'project_created', 'user', 'Project initialized.', '{}', ?);
                """,
                (pid, now),
            )
        return self.get_project(pid) or {}

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT p.*, c.display_name AS client_name
                FROM projects p JOIN clients c ON c.id = p.client_id
                WHERE p.id = ?;
                """,
                (project_id,),
            ).fetchone()
            if row is None:
                return None
            media = conn.execute(
                """
                SELECT m.id, m.original_filename, m.duration_sec, m.width, m.height,
                       m.file_size_bytes, m.video_codec, pm.role, pm.attached_at
                FROM project_media pm JOIN media_assets m ON m.id = pm.media_asset_id
                WHERE pm.project_id = ? ORDER BY pm.attached_at DESC;
                """,
                (project_id,),
            ).fetchall()
            clip_counts = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM clip_work_items WHERE project_id = ? GROUP BY status;",
                (project_id,),
            ).fetchall()
            events = conn.execute(
                "SELECT * FROM review_events WHERE entity_type = 'project' AND entity_id = ? ORDER BY id DESC LIMIT 50;",
                (project_id,),
            ).fetchall()
        out = self._project_row(row)
        out["client_name"] = str(row["client_name"])
        out["media"] = [dict(m) for m in media]
        out["clip_counts"] = {str(r["status"]): int(r["cnt"]) for r in clip_counts}
        out["brand_warning"] = not bool(out["brand_profile_id"])
        out["review_events"] = [dict(e) for e in events]
        return out

    def list_projects(
        self,
        *,
        client_id: str | None = None,
        status: str | None = None,
        search: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        lim = min(200, max(1, int(limit)))
        off = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []
        if client_id:
            clauses.append("p.client_id = ?")
            params.append(client_id)
        if status:
            clauses.append("p.status = ?")
            params.append(status)
        if search and search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(p.name LIKE ? OR p.content_type LIKE ? OR c.display_name LIKE ?)")
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([lim, off])
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT p.*, c.display_name AS client_name,
                    (SELECT COUNT(*) FROM project_media pm WHERE pm.project_id = p.id) AS media_count,
                    (SELECT COUNT(*) FROM clip_work_items w WHERE w.project_id = p.id) AS clip_count,
                    (SELECT COUNT(*) FROM clip_work_items w WHERE w.project_id = p.id AND w.status IN ('approved','delivery_ready','delivered')) AS approved_count
                FROM projects p
                JOIN clients c ON c.id = p.client_id
                {where}
                ORDER BY p.updated_at DESC
                LIMIT ? OFFSET ?;
                """,
                params,
            ).fetchall()
        out = []
        for r in rows:
            item = self._project_row(r)
            item["client_name"] = str(r["client_name"])
            item["media_count"] = int(r["media_count"])
            item["clip_count"] = int(r["clip_count"])
            item["approved_count"] = int(r["approved_count"])
            item["brand_warning"] = not bool(item["brand_profile_id"])
            out.append(item)
        return out

    def update_project(self, project_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "name", "description", "content_type", "preferred_language",
            "requested_clip_count", "target_min_duration_sec", "target_max_duration_sec",
            "required_aspect_ratio", "brand_profile_id", "brand_profile_version",
            "export_profile_id", "content_brief", "style_notes", "deadline_at",
            "quoted_fee", "agreed_fee", "currency", "payment_status", "delivery_notes",
        }
        sets: list[str] = []
        params: list[Any] = []
        for k, v in updates.items():
            if k == "target_platforms" and isinstance(v, list):
                sets.append("target_platforms_json = ?")
                params.append(json.dumps(v, ensure_ascii=True))
            elif k == "caption_prefs" and isinstance(v, dict):
                sets.append("caption_prefs_json = ?")
                params.append(json.dumps(v, ensure_ascii=True))
            elif k in allowed:
                sets.append(f"{k} = ?")
                params.append(v.strip() if isinstance(v, str) else v)
        if not sets:
            existing = self.get_project(project_id)
            if existing is None:
                raise WorkspaceNotFoundError("Project not found.")
            return existing
        sets.append("updated_at = ?")
        params.append(_utc_now())
        params.append(project_id)
        with self.db.write_transaction() as conn:
            cur = conn.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id = ?;", params)
            if cur.rowcount == 0:
                raise WorkspaceNotFoundError("Project not found.")
        return self.get_project(project_id) or {}

    def transition_project(self, project_id: str, next_status: str, *, notes: str = "", actor: str = "user") -> dict[str, Any]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            row = conn.execute("SELECT status FROM projects WHERE id = ?;", (project_id,)).fetchone()
            if row is None:
                raise WorkspaceNotFoundError("Project not found.")
            prev = str(row["status"])
            tgt = ensure_project_transition(prev, next_status)
            if tgt.value == "delivered":
                # Guard: project cannot be marked delivered merely because a render completed.
                pkg_cnt = int(
                    conn.execute("SELECT COUNT(*) FROM delivery_packages WHERE project_id = ?;", (project_id,)).fetchone()[0]
                )
                if pkg_cnt <= 0:
                    raise InvalidWorkflowTransitionError(
                        "Project cannot be marked delivered without at least one created delivery package."
                    )
            conn.execute("UPDATE projects SET status = ?, updated_at = ? WHERE id = ?;", (tgt.value, now, project_id))
            conn.execute(
                """
                INSERT INTO review_events (entity_type, entity_id, previous_status, next_status, event_type, actor, notes, metadata_json, created_at)
                VALUES ('project', ?, ?, ?, 'project_status_changed', ?, ?, '{}', ?);
                """,
                (project_id, prev, tgt.value, actor, notes.strip(), now),
            )
        return self.get_project(project_id) or {}

    def attach_media(self, project_id: str, media_asset_id: str, *, role: str = "source") -> dict[str, Any]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            proj = conn.execute("SELECT status FROM projects WHERE id = ?;", (project_id,)).fetchone()
            if proj is None:
                raise WorkspaceNotFoundError("Project not found.")
            if conn.execute("SELECT id FROM media_assets WHERE id = ?;", (media_asset_id,)).fetchone() is None:
                raise WorkspaceNotFoundError("Media asset not found.")
            conn.execute(
                "INSERT OR REPLACE INTO project_media (project_id, media_asset_id, role, attached_at) VALUES (?, ?, ?, ?);",
                (project_id, media_asset_id, role, now),
            )
            if str(proj["status"]) in {"planning", "awaiting_media"}:
                conn.execute("UPDATE projects SET status = 'media_ready', updated_at = ? WHERE id = ?;", (now, project_id))
                conn.execute(
                    """
                    INSERT INTO review_events (entity_type, entity_id, previous_status, next_status, event_type, actor, notes, metadata_json, created_at)
                    VALUES ('project', ?, ?, 'media_ready', 'media_attached', 'user', 'Source media attached.', ?, ?);
                    """,
                    (project_id, str(proj["status"]), json.dumps({"media_asset_id": media_asset_id}), now),
                )
        return self.get_project(project_id) or {}

    def detach_media(self, project_id: str, media_asset_id: str) -> dict[str, Any]:
        with self.db.write_transaction() as conn:
            conn.execute(
                "DELETE FROM project_media WHERE project_id = ? AND media_asset_id = ?;",
                (project_id, media_asset_id),
            )
            conn.execute("UPDATE projects SET updated_at = ? WHERE id = ?;", (_utc_now(), project_id))
        return self.get_project(project_id) or {}

    @staticmethod
    def _project_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "client_id": str(r["client_id"]),
            "name": str(r["name"]),
            "description": str(r["description"]),
            "content_type": str(r["content_type"]),
            "preferred_language": str(r["preferred_language"]),
            "target_platforms": _json_loads_safe(r["target_platforms_json"], []),
            "requested_clip_count": int(r["requested_clip_count"]),
            "target_min_duration_sec": float(r["target_min_duration_sec"]),
            "target_max_duration_sec": float(r["target_max_duration_sec"]),
            "required_aspect_ratio": str(r["required_aspect_ratio"]),
            "brand_profile_id": r["brand_profile_id"],
            "brand_profile_version": r["brand_profile_version"],
            "export_profile_id": r["export_profile_id"],
            "caption_prefs": _json_loads_safe(r["caption_prefs_json"], {}),
            "content_brief": str(r["content_brief"]),
            "style_notes": str(r["style_notes"]),
            "deadline_at": r["deadline_at"],
            "status": str(r["status"]),
            "quoted_fee": r["quoted_fee"],
            "agreed_fee": r["agreed_fee"],
            "currency": str(r["currency"]),
            "payment_status": str(r["payment_status"]),
            "delivery_notes": str(r["delivery_notes"]),
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }

    # ------------------------------------------------------------------
    # Clip Work Items, Drafts, Caption Overrides & Crop Keyframes
    # ------------------------------------------------------------------
    def create_or_get_work_item_from_candidate(
        self, candidate_id: str, *, project_id: str | None = None
    ) -> dict[str, Any]:
        with self.db.read_connection() as conn:
            existing = conn.execute(
                "SELECT id FROM clip_work_items WHERE candidate_id = ? LIMIT 1;", (candidate_id,)
            ).fetchone()
            if existing is not None:
                wid = str(existing["id"])
                if project_id:
                    proj = conn.execute("SELECT client_id FROM projects WHERE id = ?;", (project_id,)).fetchone()
                    if proj is None:
                        raise WorkspaceNotFoundError("Project not found.")
                    with self.db.write_transaction() as wconn:
                        wconn.execute(
                            "UPDATE clip_work_items SET project_id = ?, client_id = ?, updated_at = ? WHERE id = ?;",
                            (project_id, str(proj["client_id"]), _utc_now(), wid),
                        )
                return self.get_work_item(wid) or {}

            cand = conn.execute("SELECT * FROM candidate_moments WHERE id = ?;", (candidate_id,)).fetchone()
            if cand is None:
                raise WorkspaceNotFoundError("Candidate not found.")
            run = conn.execute("SELECT transcript_id FROM detection_runs WHERE id = ?;", (cand["detection_run_id"],)).fetchone()
            tx_id = str(run["transcript_id"]) if run is not None else None
            cid_client: str | None = None
            brand_id: str | None = None
            brand_ver: int | None = None
            exp_id: str | None = None
            if project_id:
                proj = conn.execute("SELECT * FROM projects WHERE id = ?;", (project_id,)).fetchone()
                if proj is None:
                    raise WorkspaceNotFoundError("Project not found.")
                cid_client = str(proj["client_id"])
                brand_id = proj["brand_profile_id"]
                brand_ver = proj["brand_profile_version"]
                exp_id = proj["export_profile_id"]

        wid = str(uuid.uuid4())
        did = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO clip_work_items (
                    id, project_id, client_id, media_asset_id, candidate_id, detection_run_id,
                    transcript_id, title, status, rejection_reason,
                    requested_start_sec, requested_end_sec, resolved_start_sec, resolved_end_sec,
                    snap_review_required, editorial_notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'candidate', '', ?, ?, ?, ?, ?, '', ?, ?);
                """,
                (
                    wid, project_id, cid_client, str(cand["media_asset_id"]), candidate_id,
                    str(cand["detection_run_id"]), tx_id, str(cand["title"] or cand["category"]),
                    float(cand["requested_start_sec"]), float(cand["requested_end_sec"]),
                    float(cand["start_sec"]), float(cand["end_sec"]),
                    1 if cand["review_required"] else 0, now, now,
                ),
            )
            conn.execute(
                """
                INSERT INTO clip_edit_drafts (
                    id, work_item_id, start_sec, end_sec, requested_start_sec, requested_end_sec,
                    snap_review_required, layout_mode, brand_id, brand_version, export_profile_id,
                    words_per_group, profanity_masking, fade_in_sec, fade_out_sec,
                    enable_captions, enable_face_tracking, draft_version, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'portrait_fit', ?, ?, ?, 3, 0, 0.0, 0.0, 1, 1, 1, ?);
                """,
                (
                    did, wid, float(cand["start_sec"]), float(cand["end_sec"]),
                    float(cand["requested_start_sec"]), float(cand["requested_end_sec"]),
                    1 if cand["review_required"] else 0, brand_id, brand_ver, exp_id, now,
                ),
            )
            conn.execute(
                """
                INSERT INTO review_events (entity_type, entity_id, previous_status, next_status, event_type, actor, notes, metadata_json, created_at)
                VALUES ('clip_work_item', ?, NULL, 'candidate', 'work_item_created', 'user', 'Initialized from candidate moment.', ?, ?);
                """,
                (wid, json.dumps({"candidate_id": candidate_id}), now),
            )
        return self.get_work_item(wid) or {}

    def get_work_item(self, work_item_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT w.*, p.name AS project_name, c.display_name AS client_name,
                       m.original_filename AS media_filename, m.duration_sec AS media_duration_sec,
                       m.width AS media_width, m.height AS media_height
                FROM clip_work_items w
                LEFT JOIN projects p ON p.id = w.project_id
                LEFT JOIN clients c ON c.id = w.client_id
                JOIN media_assets m ON m.id = w.media_asset_id
                WHERE w.id = ?;
                """,
                (work_item_id,),
            ).fetchone()
            if row is None:
                return None
            draft = conn.execute("SELECT * FROM clip_edit_drafts WHERE work_item_id = ?;", (work_item_id,)).fetchone()
            overrides = conn.execute("SELECT * FROM caption_overrides WHERE work_item_id = ?;", (work_item_id,)).fetchall()
            keyframes = conn.execute("SELECT * FROM crop_keyframes WHERE work_item_id = ? ORDER BY timestamp_sec ASC;", (work_item_id,)).fetchall()
            events = conn.execute(
                "SELECT * FROM review_events WHERE entity_type = 'clip_work_item' AND entity_id = ? ORDER BY id DESC LIMIT 50;",
                (work_item_id,),
            ).fetchall()
            revs: list[sqlite3.Row] = []
            if row["active_render_spec_id"]:
                revs = conn.execute(
                    "SELECT r.*, q.overall_status AS qa_status, q.summary AS qa_summary FROM render_revisions r LEFT JOIN render_qa_reports q ON q.render_revision_id = r.id WHERE r.render_spec_id = ? ORDER BY r.revision_number DESC;",
                    (row["active_render_spec_id"],),
                ).fetchall()
        out = {
            "id": str(row["id"]),
            "project_id": row["project_id"],
            "project_name": row["project_name"],
            "client_id": row["client_id"],
            "client_name": row["client_name"],
            "media_asset_id": str(row["media_asset_id"]),
            "media_filename": str(row["media_filename"]),
            "media_duration_sec": row["media_duration_sec"],
            "media_width": row["media_width"],
            "media_height": row["media_height"],
            "candidate_id": row["candidate_id"],
            "detection_run_id": row["detection_run_id"],
            "transcript_id": row["transcript_id"],
            "title": str(row["title"]),
            "status": str(row["status"]),
            "rejection_reason": str(row["rejection_reason"]),
            "requested_start_sec": float(row["requested_start_sec"]),
            "requested_end_sec": float(row["requested_end_sec"]),
            "resolved_start_sec": float(row["resolved_start_sec"]),
            "resolved_end_sec": float(row["resolved_end_sec"]),
            "snap_review_required": bool(row["snap_review_required"]),
            "active_render_spec_id": row["active_render_spec_id"],
            "active_revision_id": row["active_revision_id"],
            "editorial_notes": str(row["editorial_notes"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "draft": self._draft_row(draft) if draft is not None else None,
            "caption_overrides": [
                {
                    "id": str(o["id"]),
                    "transcript_word_id": str(o["transcript_word_id"]),
                    "original_text": str(o["original_text"]),
                    "override_text": str(o["override_text"]),
                    "hidden": bool(o["hidden"]),
                    "updated_at": str(o["updated_at"]),
                }
                for o in overrides
            ],
            "crop_keyframes": [
                {
                    "id": str(k["id"]),
                    "timestamp_sec": float(k["timestamp_sec"]),
                    "x": float(k["x"]),
                    "y": float(k["y"]),
                    "w": float(k["w"]),
                    "h": float(k["h"]),
                }
                for k in keyframes
            ],
            "review_events": [dict(e) for e in events],
            "revisions": [
                {
                    "id": str(r["id"]),
                    "render_spec_id": str(r["render_spec_id"]),
                    "revision_number": int(r["revision_number"]),
                    "status": str(r["status"]),
                    "approved": bool(r["approved"]),
                    "is_preview": bool(r["is_preview"]),
                    "encoder_used": str(r["encoder_used"]),
                    "output_size_bytes": int(r["output_size_bytes"]),
                    "measured_lufs": r["measured_lufs"],
                    "measured_true_peak": r["measured_true_peak"],
                    "qa_status": r["qa_status"],
                    "qa_summary": r["qa_summary"],
                    "contact_sheet_rel_path": r["contact_sheet_rel_path"],
                    "output_rel_path": r["output_rel_path"],
                    "created_at": str(r["created_at"]),
                }
                for r in revs
            ],
        }
        return out

    def list_work_items(
        self,
        *,
        project_id: str | None = None,
        client_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        lim = min(200, max(1, int(limit)))
        off = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("w.project_id = ?")
            params.append(project_id)
        if client_id:
            clauses.append("w.client_id = ?")
            params.append(client_id)
        if status:
            clauses.append("w.status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([lim, off])
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT w.*, p.name AS project_name, c.display_name AS client_name,
                       m.original_filename AS media_filename,
                       q.overall_status AS qa_status, r.approved AS revision_approved,
                       r.revision_number AS revision_number
                FROM clip_work_items w
                LEFT JOIN projects p ON p.id = w.project_id
                LEFT JOIN clients c ON c.id = w.client_id
                JOIN media_assets m ON m.id = w.media_asset_id
                LEFT JOIN render_revisions r ON r.id = w.active_revision_id
                LEFT JOIN render_qa_reports q ON q.render_revision_id = w.active_revision_id
                {where}
                ORDER BY w.updated_at DESC
                LIMIT ? OFFSET ?;
                """,
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def transition_work_item(
        self,
        work_item_id: str,
        next_status: str,
        *,
        notes: str = "",
        rejection_reason: str = "",
        actor: str = "user",
        revision_id: str | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            row = conn.execute("SELECT status, active_revision_id FROM clip_work_items WHERE id = ?;", (work_item_id,)).fetchone()
            if row is None:
                raise WorkspaceNotFoundError("Clip work item not found.")
            prev = str(row["status"])
            tgt = ensure_work_item_transition(prev, next_status)
            eff_rev = revision_id or row["active_revision_id"]
            if tgt.value == "approved":
                if not eff_rev:
                    raise InvalidWorkflowTransitionError("Cannot approve a clip without a completed render revision.")
                rev = conn.execute("SELECT status FROM render_revisions WHERE id = ?;", (eff_rev,)).fetchone()
                if rev is None or str(rev["status"]) not in {"completed", "review_required", "approved"}:
                    raise InvalidWorkflowTransitionError("Active render revision is not ready for approval.")
                conn.execute("UPDATE render_revisions SET approved = 1, status = 'approved' WHERE id = ?;", (eff_rev,))
            rej_text = rejection_reason.strip() if tgt.value == "rejected" else ""
            conn.execute(
                """
                UPDATE clip_work_items
                SET status = ?, rejection_reason = CASE WHEN ? != '' THEN ? ELSE rejection_reason END,
                    active_revision_id = ?, updated_at = ?
                WHERE id = ?;
                """,
                (tgt.value, rej_text, rej_text, eff_rev, now, work_item_id),
            )
            conn.execute(
                """
                INSERT INTO review_events (entity_type, entity_id, previous_status, next_status, event_type, actor, revision_id, notes, metadata_json, created_at)
                VALUES ('clip_work_item', ?, ?, ?, 'work_item_status_changed', ?, ?, ?, '{}', ?);
                """,
                (work_item_id, prev, tgt.value, actor, eff_rev, (rejection_reason or notes).strip(), now),
            )
        return self.get_work_item(work_item_id) or {}

    def assign_work_item_project(self, work_item_id: str, project_id: str) -> dict[str, Any]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            proj = conn.execute("SELECT * FROM projects WHERE id = ?;", (project_id,)).fetchone()
            if proj is None:
                raise WorkspaceNotFoundError("Project not found.")
            cur = conn.execute(
                "UPDATE clip_work_items SET project_id = ?, client_id = ?, updated_at = ? WHERE id = ?;",
                (project_id, str(proj["client_id"]), now, work_item_id),
            )
            if cur.rowcount == 0:
                raise WorkspaceNotFoundError("Clip work item not found.")
            if proj["brand_profile_id"]:
                conn.execute(
                    "UPDATE clip_edit_drafts SET brand_id = COALESCE(brand_id, ?), brand_version = COALESCE(brand_version, ?), updated_at = ? WHERE work_item_id = ?;",
                    (proj["brand_profile_id"], proj["brand_profile_version"], now, work_item_id),
                )
        return self.get_work_item(work_item_id) or {}

    def save_draft(self, work_item_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM clip_edit_drafts WHERE work_item_id = ?;", (work_item_id,)).fetchone()
            if row is None:
                raise WorkspaceNotFoundError("Edit draft not found.")
            sets = ["draft_version = draft_version + 1", "updated_at = ?"]
            params: list[Any] = [now]
            direct = {
                "start_sec", "end_sec", "requested_start_sec", "requested_end_sec",
                "snap_review_required", "layout_mode", "split_ratio", "brand_id",
                "brand_version", "export_profile_id", "words_per_group", "profanity_masking",
                "caption_font_size", "caption_highlight_color", "caption_primary_color",
                "fade_in_sec", "fade_out_sec", "enable_captions", "enable_face_tracking",
                "edl_version",
            }
            for k, v in updates.items():
                if k in {"manual_crop", "facecam_roi", "gameplay_roi"}:
                    sets.append(f"{k}_json = ?")
                    params.append(json.dumps(v, separators=(",", ":")) if v is not None else None)
                elif k == "edl":
                    sets.append("edl_json = ?")
                    params.append(json.dumps(v, ensure_ascii=True, separators=(",", ":")) if v is not None else "{}")
                elif k in direct:
                    if k in {"snap_review_required", "profanity_masking", "enable_captions", "enable_face_tracking"}:
                        sets.append(f"{k} = ?")
                        params.append(1 if v else 0)
                    else:
                        sets.append(f"{k} = ?")
                        params.append(v)
            params.append(work_item_id)
            conn.execute(f"UPDATE clip_edit_drafts SET {', '.join(sets)} WHERE work_item_id = ?;", params)
            conn.execute("UPDATE clip_work_items SET updated_at = ? WHERE id = ?;", (now, work_item_id))
            updated = conn.execute("SELECT * FROM clip_edit_drafts WHERE work_item_id = ?;", (work_item_id,)).fetchone()
        return self._draft_row(updated)

    def upsert_caption_overrides(self, work_item_id: str, items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            wi = conn.execute("SELECT transcript_id FROM clip_work_items WHERE id = ?;", (work_item_id,)).fetchone()
            if wi is None:
                raise WorkspaceNotFoundError("Clip work item not found.")
            for item in items:
                wid = str(item["transcript_word_id"])
                wrow = conn.execute("SELECT text, transcription_id FROM transcript_words WHERE id = ?;", (wid,)).fetchone()
                if wrow is None:
                    raise WorkspaceNotFoundError(f"Transcript word not found: {wid}")
                conn.execute(
                    """
                    INSERT INTO caption_overrides (id, work_item_id, transcript_word_id, original_text, override_text, hidden, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(work_item_id, transcript_word_id) DO UPDATE SET
                        override_text = excluded.override_text,
                        hidden = excluded.hidden,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        str(uuid.uuid4()), work_item_id, wid, str(wrow["text"]),
                        str(item["override_text"]), 1 if item.get("hidden") else 0, now,
                    ),
                )
            conn.execute("UPDATE clip_work_items SET updated_at = ? WHERE id = ?;", (now, work_item_id))
            rows = conn.execute("SELECT * FROM caption_overrides WHERE work_item_id = ?;", (work_item_id,)).fetchall()
        return [
            {
                "id": str(r["id"]),
                "transcript_word_id": str(r["transcript_word_id"]),
                "original_text": str(r["original_text"]),
                "override_text": str(r["override_text"]),
                "hidden": bool(r["hidden"]),
                "updated_at": str(r["updated_at"]),
            }
            for r in rows
        ]

    def replace_crop_keyframes(self, work_item_id: str, keyframes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            if conn.execute("SELECT id FROM clip_work_items WHERE id = ?;", (work_item_id,)).fetchone() is None:
                raise WorkspaceNotFoundError("Clip work item not found.")
            conn.execute("DELETE FROM crop_keyframes WHERE work_item_id = ?;", (work_item_id,))
            for kf in sorted(keyframes, key=lambda k: float(k["timestamp_sec"])):
                conn.execute(
                    """
                    INSERT INTO crop_keyframes (id, work_item_id, timestamp_sec, x, y, w, h, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        str(uuid.uuid4()), work_item_id,
                        float(kf["timestamp_sec"]), float(kf["x"]), float(kf["y"]), float(kf["w"]), float(kf["h"]), now,
                    ),
                )
            conn.execute("UPDATE clip_work_items SET updated_at = ? WHERE id = ?;", (now, work_item_id))
            rows = conn.execute(
                "SELECT * FROM crop_keyframes WHERE work_item_id = ? ORDER BY timestamp_sec ASC;", (work_item_id,)
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "timestamp_sec": float(r["timestamp_sec"]),
                "x": float(r["x"]),
                "y": float(r["y"]),
                "w": float(r["w"]),
                "h": float(r["h"]),
            }
            for r in rows
        ]

    def list_candidates_enriched(
        self,
        *,
        project_id: str | None = None,
        client_id: str | None = None,
        rule_pack_id: str | None = None,
        status: str | None = None,
        min_score: float | None = None,
        min_confidence: float | None = None,
        search: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        lim = min(200, max(1, int(limit)))
        off = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("(w.project_id = ? OR EXISTS (SELECT 1 FROM project_media pm WHERE pm.project_id = ? AND pm.media_asset_id = cm.media_asset_id))")
            params.extend([project_id, project_id])
        if client_id:
            clauses.append("w.client_id = ?")
            params.append(client_id)
        if rule_pack_id:
            clauses.append("dr.rule_pack_id = ?")
            params.append(rule_pack_id)
        if status:
            clauses.append("COALESCE(w.status, cm.status) = ?")
            params.append(status)
        if min_score is not None:
            clauses.append("cm.editorial_score >= ?")
            params.append(float(min_score))
        if min_confidence is not None:
            clauses.append("cm.evidence_confidence >= ?")
            params.append(float(min_confidence))
        if search and search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(cm.title LIKE ? OR cm.description LIKE ? OR cm.category LIKE ?)")
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([lim, off])
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT cm.*, dr.rule_pack_id, dr.transcript_id, m.original_filename AS media_filename,
                       w.id AS work_item_id, w.status AS work_item_status, w.project_id AS project_id,
                       p.name AS project_name, c.display_name AS client_name
                FROM candidate_moments cm
                JOIN detection_runs dr ON dr.id = cm.detection_run_id
                JOIN media_assets m ON m.id = cm.media_asset_id
                LEFT JOIN clip_work_items w ON w.candidate_id = cm.id
                LEFT JOIN projects p ON p.id = w.project_id
                LEFT JOIN clients c ON c.id = w.client_id
                {where}
                ORDER BY cm.editorial_score DESC, cm.created_at DESC
                LIMIT ? OFFSET ?;
                """,
                params,
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "media_asset_id": str(r["media_asset_id"]),
                "media_filename": str(r["media_filename"]),
                "detection_run_id": str(r["detection_run_id"]),
                "transcript_id": r["transcript_id"],
                "rule_pack_id": str(r["rule_pack_id"]),
                "work_item_id": r["work_item_id"],
                "work_item_status": r["work_item_status"] or "candidate",
                "project_id": r["project_id"],
                "project_name": r["project_name"],
                "client_name": r["client_name"],
                "anchor_sec": float(r["anchor_sec"]),
                "start_sec": float(r["start_sec"]),
                "end_sec": float(r["end_sec"]),
                "requested_start_sec": float(r["requested_start_sec"]),
                "requested_end_sec": float(r["requested_end_sec"]),
                "category": str(r["category"]),
                "title": str(r["title"]),
                "description": str(r["description"]),
                "editorial_score": float(r["editorial_score"]),
                "score_tier": str(r["score_tier"]),
                "evidence_confidence": float(r["evidence_confidence"]),
                "evidence_coverage": float(r["evidence_coverage"]),
                "review_required": bool(r["review_required"]),
                "supporting_evidence_ids": _json_loads_safe(r["supporting_evidence_ids_json"], []),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Overview & Business Reporting (100% real DB data)
    # ------------------------------------------------------------------
    def get_overview(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        soon = (now + timedelta(days=7)).isoformat()
        with self.db.read_connection() as conn:
            counts = {
                "active_clients": int(conn.execute("SELECT COUNT(*) FROM clients WHERE status = 'active';").fetchone()[0]),
                "active_projects": int(conn.execute("SELECT COUNT(*) FROM projects WHERE status NOT IN ('delivered', 'archived');").fetchone()[0]),
                "media_assets": int(conn.execute("SELECT COUNT(*) FROM media_assets;").fetchone()[0]),
                "candidates_awaiting_review": int(conn.execute("SELECT COUNT(*) FROM candidate_moments cm WHERE NOT EXISTS (SELECT 1 FROM clip_work_items w WHERE w.candidate_id = cm.id AND w.status NOT IN ('candidate'));").fetchone()[0]),
                "clips_editing": int(conn.execute("SELECT COUNT(*) FROM clip_work_items WHERE status IN ('shortlisted', 'editing', 'revision_requested');").fetchone()[0]),
                "renders_in_progress": int(conn.execute("SELECT COUNT(*) FROM jobs WHERE job_type = 'render' AND status IN ('queued', 'validating', 'ready', 'running');").fetchone()[0]),
                "clips_awaiting_approval": int(conn.execute("SELECT COUNT(*) FROM clip_work_items WHERE status = 'internal_review';").fetchone()[0]),
                "approved_awaiting_delivery": int(conn.execute("SELECT COUNT(*) FROM clip_work_items WHERE status IN ('approved', 'delivery_ready');").fetchone()[0]),
                "completed_deliveries": int(conn.execute("SELECT COUNT(*) FROM delivery_packages;").fetchone()[0]),
                "failed_jobs": int(conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('failed', 'interrupted');").fetchone()[0]),
            }
            upcoming = conn.execute(
                """
                SELECT p.id, p.name, p.status, p.deadline_at, c.display_name AS client_name,
                       p.requested_clip_count,
                       (SELECT COUNT(*) FROM clip_work_items w WHERE w.project_id = p.id AND w.status IN ('approved','delivery_ready','delivered')) AS approved_count
                FROM projects p JOIN clients c ON c.id = p.client_id
                WHERE p.deadline_at IS NOT NULL AND p.status NOT IN ('delivered', 'archived')
                ORDER BY p.deadline_at ASC LIMIT 8;
                """
            ).fetchall()
            recent_deliveries = conn.execute(
                """
                SELECT d.id, d.label, d.item_count, d.status, d.created_at, p.name AS project_name, c.display_name AS client_name
                FROM delivery_packages d
                JOIN projects p ON p.id = d.project_id
                JOIN clients c ON c.id = d.client_id
                ORDER BY d.created_at DESC LIMIT 6;
                """
            ).fetchall()
            active_jobs = conn.execute(
                "SELECT id, job_type, status, progress, error_code, error_message, updated_at FROM jobs WHERE status IN ('queued','validating','copying','probing','ready','running','failed','interrupted') ORDER BY updated_at DESC LIMIT 10;"
            ).fetchall()
            recent_events = conn.execute(
                "SELECT id, entity_type, entity_id, previous_status, next_status, event_type, actor, notes, created_at FROM review_events ORDER BY id DESC LIMIT 12;"
            ).fetchall()
            due_soon_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM projects WHERE deadline_at IS NOT NULL AND deadline_at <= ? AND status NOT IN ('delivered', 'archived');",
                    (soon,),
                ).fetchone()[0]
            )
        return {
            "counts": counts,
            "due_within_7_days": due_soon_count,
            "upcoming_deadlines": [dict(r) for r in upcoming],
            "recent_deliveries": [dict(r) for r in recent_deliveries],
            "active_and_failed_jobs": [dict(r) for r in active_jobs],
            "recent_activity": [dict(r) for r in recent_events],
        }

    def get_business_report(
        self,
        *,
        client_id: str | None = None,
        project_id: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        p_clauses: list[str] = []
        p_params: list[Any] = []
        if client_id:
            p_clauses.append("p.client_id = ?")
            p_params.append(client_id)
        if project_id:
            p_clauses.append("p.id = ?")
            p_params.append(project_id)
        if date_from:
            p_clauses.append("p.created_at >= ?")
            p_params.append(date_from)
        if date_to:
            p_clauses.append("p.created_at <= ?")
            p_params.append(date_to)
        p_where = f"WHERE {' AND '.join(p_clauses)}" if p_clauses else ""

        with self.db.read_connection() as conn:
            projects = conn.execute(
                f"""
                SELECT p.*, c.display_name AS client_name,
                    (SELECT COUNT(*) FROM clip_work_items w WHERE w.project_id = p.id) AS total_clips,
                    (SELECT COUNT(*) FROM clip_work_items w WHERE w.project_id = p.id AND w.status IN ('approved','delivery_ready','delivered')) AS approved_clips,
                    (SELECT COUNT(*) FROM clip_work_items w WHERE w.project_id = p.id AND w.status = 'delivered') AS delivered_clips
                FROM projects p JOIN clients c ON c.id = p.client_id
                {p_where}
                ORDER BY p.created_at DESC;
                """,
                p_params,
            ).fetchall()

            proj_ids = [str(r["id"]) for r in projects]
            avg_turnaround: float | None = None
            avg_revisions: float | None = None
            clips_produced = 0
            if proj_ids:
                ph = ",".join("?" for _ in proj_ids)
                r_stats = conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt, AVG(r.processing_duration_sec) AS avg_sec
                    FROM render_revisions r
                    JOIN render_specs s ON s.id = r.render_spec_id
                    JOIN clip_work_items w ON w.active_render_spec_id = s.id
                    WHERE w.project_id IN ({ph}) AND r.status IN ('completed','review_required','approved');
                    """,
                    proj_ids,
                ).fetchone()
                clips_produced = int(r_stats["cnt"] or 0)
                if r_stats["avg_sec"] is not None:
                    avg_turnaround = round(float(r_stats["avg_sec"]), 2)
                rev_row = conn.execute(
                    f"""
                    SELECT AVG(rev_cnt) AS avg_revs FROM (
                        SELECT COUNT(r.id) AS rev_cnt
                        FROM clip_work_items w
                        JOIN render_revisions r ON r.render_spec_id = w.active_render_spec_id
                        WHERE w.project_id IN ({ph})
                        GROUP BY w.id
                    );
                    """,
                    proj_ids,
                ).fetchone()
                if rev_row["avg_revs"] is not None:
                    avg_revisions = round(float(rev_row["avg_revs"]), 2)
            else:
                all_r = conn.execute(
                    "SELECT COUNT(*) AS cnt, AVG(processing_duration_sec) AS avg_sec FROM render_revisions WHERE status IN ('completed','review_required','approved');"
                ).fetchone()
                clips_produced = int(all_r["cnt"] or 0) if not (client_id or project_id or date_from or date_to) else 0
                if clips_produced > 0 and all_r["avg_sec"] is not None:
                    avg_turnaround = round(float(all_r["avg_sec"]), 2)

            active_clients = int(conn.execute("SELECT COUNT(*) FROM clients WHERE status = 'active';").fetchone()[0])

        fee_totals_by_currency: dict[str, dict[str, float]] = {}
        outstanding_deliverables = 0
        rows_out: list[dict[str, Any]] = []
        now_iso = _utc_now()
        for r in projects:
            cur = str(r["currency"] or "INR")
            bucket = fee_totals_by_currency.setdefault(cur, {"quoted": 0.0, "agreed": 0.0, "paid": 0.0})
            if r["quoted_fee"] is not None:
                bucket["quoted"] += float(r["quoted_fee"])
            if r["agreed_fee"] is not None:
                bucket["agreed"] += float(r["agreed_fee"])
                if str(r["payment_status"]) == "paid":
                    bucket["paid"] += float(r["agreed_fee"])
            req_n = int(r["requested_clip_count"])
            deliv_n = int(r["delivered_clips"])
            rem = max(0, req_n - deliv_n)
            if str(r["status"]) not in {"delivered", "archived"}:
                outstanding_deliverables += rem
            overdue = bool(r["deadline_at"] and r["deadline_at"] < now_iso and str(r["status"]) not in {"delivered", "archived"})
            rows_out.append({
                "project_id": str(r["id"]),
                "project_name": str(r["name"]),
                "client_id": str(r["client_id"]),
                "client_name": str(r["client_name"]),
                "status": str(r["status"]),
                "deadline_at": r["deadline_at"],
                "overdue": overdue,
                "requested_clip_count": req_n,
                "total_clips": int(r["total_clips"]),
                "approved_clips": int(r["approved_clips"]),
                "delivered_clips": deliv_n,
                "outstanding_clips": rem,
                "quoted_fee": r["quoted_fee"],
                "agreed_fee": r["agreed_fee"],
                "currency": cur,
                "payment_status": str(r["payment_status"]),
            })

        return {
            "active_clients": active_clients,
            "active_projects": sum(1 for x in rows_out if x["status"] not in {"delivered", "archived"}),
            "clips_produced": clips_produced,
            "clips_approved": sum(x["approved_clips"] for x in rows_out),
            "clips_delivered": sum(x["delivered_clips"] for x in rows_out),
            "outstanding_deliverables": outstanding_deliverables,
            "avg_render_turnaround_sec": avg_turnaround,
            "avg_revision_count": avg_revisions,
            "fee_totals_by_currency": {
                cur: {k: round(v, 2) for k, v in vals.items()} for cur, vals in fee_totals_by_currency.items()
            },
            "projects": rows_out,
            "disclaimer": "Operational record totals only; not an accounting, tax, or profit report.",
        }

    def format_report_csv(self, report: dict[str, Any]) -> str:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "project_id", "project_name", "client_name", "status", "deadline_at",
            "requested_clips", "approved_clips", "delivered_clips", "outstanding_clips",
            "quoted_fee", "agreed_fee", "currency", "payment_status",
        ])
        for p in report["projects"]:
            writer.writerow([
                p["project_id"], p["project_name"], p["client_name"], p["status"],
                p["deadline_at"] or "", p["requested_clip_count"], p["approved_clips"],
                p["delivered_clips"], p["outstanding_clips"], p["quoted_fee"] if p["quoted_fee"] is not None else "",
                p["agreed_fee"] if p["agreed_fee"] is not None else "", p["currency"], p["payment_status"],
            ])
        return buf.getvalue()

    def list_all_render_revisions(self, *, limit: int = 100) -> list[dict[str, Any]]:
        lim = min(200, max(1, int(limit)))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT r.*, s.media_asset_id, s.candidate_id, s.brand_profile_id, s.brand_profile_version,
                       s.export_profile_id, s.layout_mode, s.start_sec, s.end_sec,
                       q.overall_status AS qa_status, q.summary AS qa_summary,
                       w.id AS work_item_id, w.title AS clip_title, w.status AS work_item_status
                FROM render_revisions r
                JOIN render_specs s ON s.id = r.render_spec_id
                LEFT JOIN render_qa_reports q ON q.render_revision_id = r.id
                LEFT JOIN clip_work_items w ON w.active_render_spec_id = s.id
                ORDER BY r.created_at DESC LIMIT ?;
                """,
                (lim,),
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "render_spec_id": str(r["render_spec_id"]),
                "revision_number": int(r["revision_number"]),
                "job_id": r["job_id"],
                "status": str(r["status"]),
                "approved": bool(r["approved"]),
                "is_preview": bool(r["is_preview"]),
                "encoder_used": str(r["encoder_used"]),
                "fallback_used": bool(r["fallback_used"]),
                "output_size_bytes": int(r["output_size_bytes"]),
                "measured_lufs": r["measured_lufs"],
                "measured_true_peak": r["measured_true_peak"],
                "processing_duration_sec": float(r["processing_duration_sec"]),
                "qa_status": r["qa_status"],
                "qa_summary": r["qa_summary"],
                "brand_profile_id": str(r["brand_profile_id"]),
                "brand_profile_version": int(r["brand_profile_version"]),
                "export_profile_id": str(r["export_profile_id"]),
                "layout_mode": str(r["layout_mode"]),
                "work_item_id": r["work_item_id"],
                "clip_title": r["clip_title"],
                "work_item_status": r["work_item_status"],
                "has_output": bool(r["output_rel_path"]),
                "has_contact_sheet": bool(r["contact_sheet_rel_path"]),
                "error_code": r["error_code"],
                "error_message": r["error_message"],
                "created_at": str(r["created_at"]),
                "completed_at": r["completed_at"],
            }
            for r in rows
        ]

    def get_latest_face_tracks(
        self,
        media_asset_id: str,
        *,
        start_sec: float | None = None,
        end_sec: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return anonymous Track A/B/C summaries from the latest matching face analysis run."""
        with self.db.read_connection() as conn:
            if start_sec is not None and end_sec is not None:
                run = conn.execute(
                    """
                    SELECT id, start_sec, end_sec FROM face_analysis_runs
                    WHERE media_asset_id = ? AND end_sec >= ? AND start_sec <= ?
                    ORDER BY created_at DESC LIMIT 1;
                    """,
                    (media_asset_id, float(start_sec), float(end_sec)),
                ).fetchone()
            else:
                run = None
            if run is None:
                run = conn.execute(
                    "SELECT id, start_sec, end_sec FROM face_analysis_runs WHERE media_asset_id = ? ORDER BY created_at DESC LIMIT 1;",
                    (media_asset_id,),
                ).fetchone()
            if run is None:
                return []
            dur = max(0.1, float(run["end_sec"]) - float(run["start_sec"]))
            rows = conn.execute(
                "SELECT * FROM face_tracks WHERE face_analysis_run_id = ? ORDER BY track_index ASC;",
                (run["id"],),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            idx = int(r["track_index"])
            lbl = f"Track {chr(ord('A') + idx)}" if idx < 26 else f"Track {idx + 1}"
            span = max(0.0, float(r["end_sec"]) - float(r["start_sec"]))
            out.append(
                {
                    "track_index": idx,
                    "track_label": lbl,
                    "entry_sec": round(float(r["start_sec"]), 3),
                    "exit_sec": round(float(r["end_sec"]), 3),
                    "visibility_ratio": round(min(1.0, span / dur), 4),
                    "detection_count": int(r["detection_count"]),
                    "avg_confidence": round(float(r["avg_confidence"]), 4),
                    "mean_area_norm": round(float(r["mean_area_norm"]), 5),
                    "center_distance_norm": round(float(r["center_distance_norm"]), 5),
                }
            )
        return out

    @staticmethod
    def _draft_row(r: sqlite3.Row) -> dict[str, Any]:
        keys = r.keys()
        return {
            "id": str(r["id"]),
            "work_item_id": str(r["work_item_id"]),
            "start_sec": float(r["start_sec"]),
            "end_sec": float(r["end_sec"]),
            "requested_start_sec": float(r["requested_start_sec"]),
            "requested_end_sec": float(r["requested_end_sec"]),
            "snap_review_required": bool(r["snap_review_required"]),
            "layout_mode": str(r["layout_mode"]),
            "manual_crop": _json_loads_safe(r["manual_crop_json"], None),
            "facecam_roi": _json_loads_safe(r["facecam_roi_json"], None),
            "gameplay_roi": _json_loads_safe(r["gameplay_roi_json"], None),
            "split_ratio": float(r["split_ratio"]),
            "brand_id": r["brand_id"],
            "brand_version": r["brand_version"],
            "export_profile_id": r["export_profile_id"],
            "words_per_group": int(r["words_per_group"]),
            "profanity_masking": bool(r["profanity_masking"]),
            "caption_font_size": r["caption_font_size"],
            "caption_highlight_color": r["caption_highlight_color"],
            "caption_primary_color": r["caption_primary_color"],
            "fade_in_sec": float(r["fade_in_sec"]),
            "fade_out_sec": float(r["fade_out_sec"]),
            "enable_captions": bool(r["enable_captions"]),
            "enable_face_tracking": bool(r["enable_face_tracking"]),
            "edl_version": str(r["edl_version"]) if "edl_version" in keys else "1.0",
            "edl": _json_loads_safe(r["edl_json"], {}) if "edl_json" in keys else {},
            "draft_version": int(r["draft_version"]),
            "updated_at": str(r["updated_at"]),
        }
