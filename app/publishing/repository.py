"""SQLite WAL repository for Phase 14 publishing connections, channels, templates, queue, uploads, policies & audit."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from app.logging_setup import redact_text
from app.storage.database import Database


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _jloads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


class PublishingRepository:
    """Never returns encrypted ciphertext or raw OAuth tokens in public projection methods."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # Audit Events
    # ------------------------------------------------------------------
    def append_event(
        self,
        *,
        entity_type: str,
        entity_id: str,
        event_type: str,
        previous_state: str | None = None,
        next_state: str | None = None,
        actor: str = "user",
        message: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO publishing_events (
                    entity_type, entity_id, event_type, previous_state, next_state,
                    actor, message, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    entity_type, entity_id, event_type, previous_state, next_state,
                    actor, redact_text(message)[:500],
                    json.dumps(metadata or {}, ensure_ascii=True, separators=(",", ":")),
                    _utc_now(),
                ),
            )

    def list_events(self, *, entity_type: str | None = None, entity_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        lim = min(200, max(1, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if entity_type:
            clauses.append("entity_type = ?")
            params.append(entity_type)
        if entity_id:
            clauses.append("entity_id = ?")
            params.append(entity_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(lim)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM publishing_events {where} ORDER BY id DESC LIMIT ?;",
                params,
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "entity_type": str(r["entity_type"]),
                "entity_id": str(r["entity_id"]),
                "event_type": str(r["event_type"]),
                "previous_state": r["previous_state"],
                "next_state": r["next_state"],
                "actor": str(r["actor"]),
                "message": str(r["message"]),
                "metadata": _jloads(r["metadata_json"], {}),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Connections (token ciphertext strictly internal!)
    # ------------------------------------------------------------------
    def create_or_update_connection(
        self,
        *,
        connection_id: str | None = None,
        provider: str = "youtube",
        auth_mode: str | None = None,
        client_id: str | None = None,
        connection_label: str = "",
        account_subject: str = "",
        account_hint: str = "",
        granted_scopes: list[str],
        cipher_scheme: str,
        token_ciphertext_b64: str,
        access_token_expires_at: str | None,
        has_refresh_token: bool,
        status: str = "connected",
    ) -> dict[str, Any]:
        cid = connection_id or str(uuid.uuid4())
        resolved_auth_mode = auth_mode or ("google_oauth_pkce" if provider == "youtube" else "instagram_login")
        now = _utc_now()
        with self.db.write_transaction() as conn:
            exists = conn.execute("SELECT id FROM publishing_connections WHERE id = ?;", (cid,)).fetchone()
            if exists:
                conn.execute(
                    """
                    UPDATE publishing_connections
                    SET auth_mode = ?, client_id = ?, connection_label = ?, account_subject = ?, account_hint = ?,
                        granted_scopes_json = ?, cipher_scheme = ?, token_ciphertext_b64 = ?,
                        access_token_expires_at = ?, has_refresh_token = ?, status = ?,
                        last_error_code = NULL, last_error_message = NULL,
                        last_checked_at = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        resolved_auth_mode, client_id, connection_label.strip(), account_subject, account_hint,
                        json.dumps(granted_scopes), cipher_scheme, token_ciphertext_b64,
                        access_token_expires_at, 1 if has_refresh_token else 0, status,
                        now, now, cid,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO publishing_connections (
                        id, provider, auth_mode, client_id, connection_label, account_subject, account_hint,
                        granted_scopes_json, cipher_scheme, token_ciphertext_b64,
                        access_token_expires_at, has_refresh_token, status, last_checked_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        cid, provider, resolved_auth_mode, client_id, connection_label.strip(), account_subject, account_hint,
                        json.dumps(granted_scopes), cipher_scheme, token_ciphertext_b64,
                        access_token_expires_at, 1 if has_refresh_token else 0, status, now, now, now,
                    ),
                )
        return self.get_connection_public(cid) or {}

    def get_connection_secret(self, connection_id: str) -> dict[str, Any] | None:
        """INTERNAL ONLY: returns encrypted ciphertext for token vault decryption inside backend."""
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM publishing_connections WHERE id = ?;", (connection_id,)).fetchone()
        return dict(row) if row is not None else None

    def get_connection_public(self, connection_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM publishing_connections WHERE id = ?;", (connection_id,)).fetchone()
        return self._conn_public(row) if row is not None else None

    def list_connections_public(self, *, client_id: str | None = None, provider: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if client_id:
            clauses.append("client_id = ?")
            params.append(client_id)
        if provider:
            clauses.append("provider = ?")
            params.append(provider)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM publishing_connections {where} ORDER BY updated_at DESC;", params
            ).fetchall()
        return [self._conn_public(r) for r in rows]

    def update_connection_status(
        self,
        connection_id: str,
        *,
        status: str,
        error_code: str | None = None,
        error_message: str | None = None,
        token_ciphertext_b64: str | None = None,
        access_token_expires_at: str | None = None,
        has_refresh_token: bool | None = None,
    ) -> None:
        now = _utc_now()
        sets = ["status = ?", "last_error_code = ?", "last_error_message = ?", "last_checked_at = ?", "updated_at = ?"]
        params: list[Any] = [status, error_code, redact_text(error_message)[:400] if error_message else None, now, now]
        if token_ciphertext_b64 is not None:
            sets.append("token_ciphertext_b64 = ?")
            params.append(token_ciphertext_b64)
        if access_token_expires_at is not None:
            sets.append("access_token_expires_at = ?")
            params.append(access_token_expires_at)
        if has_refresh_token is not None:
            sets.append("has_refresh_token = ?")
            params.append(1 if has_refresh_token else 0)
        params.append(connection_id)
        with self.db.write_transaction() as conn:
            conn.execute(f"UPDATE publishing_connections SET {', '.join(sets)} WHERE id = ?;", params)

    @staticmethod
    def _conn_public(r: sqlite3.Row) -> dict[str, Any]:
        # Intentionally OMITS token_ciphertext_b64!
        return {
            "id": str(r["id"]),
            "provider": str(r["provider"]),
            "auth_mode": str(r["auth_mode"]) if "auth_mode" in r.keys() else "default",
            "client_id": r["client_id"],
            "connection_label": str(r["connection_label"]),
            "account_hint": str(r["account_hint"]),
            "granted_scopes": _jloads(r["granted_scopes_json"], []),
            "cipher_scheme": str(r["cipher_scheme"]),
            "access_token_expires_at": r["access_token_expires_at"],
            "has_refresh_token": bool(r["has_refresh_token"]),
            "status": str(r["status"]),
            "last_error_code": r["last_error_code"],
            "last_error_message": r["last_error_message"],
            "last_checked_at": r["last_checked_at"],
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }

    # ------------------------------------------------------------------
    # Channels
    # ------------------------------------------------------------------
    def upsert_channel(
        self,
        *,
        connection_id: str,
        provider: str = "youtube",
        auth_mode: str | None = None,
        account_type: str = "",
        client_id: str | None = None,
        external_channel_id: str,
        official_title: str,
        handle: str = "",
        thumbnail_url: str = "",
        subscriber_count: int | None = None,
        video_count: int | None = None,
        view_count: int | None = None,
        permissions: dict[str, Any] | None = None,
        status: str = "active",
    ) -> dict[str, Any]:
        now = _utc_now()
        resolved_auth_mode = auth_mode or ("google_oauth_pkce" if provider == "youtube" else "instagram_login")
        with self.db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT id, local_alias, is_default, allow_cross_client FROM publishing_channels WHERE provider = ? AND external_channel_id = ?;",
                (provider, external_channel_id),
            ).fetchone()
            if existing is not None:
                ch_id = str(existing["id"])
                conn.execute(
                    """
                    UPDATE publishing_channels
                    SET connection_id = ?, auth_mode = ?, account_type = ?, client_id = COALESCE(?, client_id),
                        official_title = ?, handle = ?, thumbnail_url = ?,
                        subscriber_count = ?, video_count = ?, view_count = ?,
                        status = ?, permissions_json = ?, last_checked_at = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        connection_id, resolved_auth_mode, account_type, client_id, official_title, handle, thumbnail_url,
                        subscriber_count, video_count, view_count,
                        status, json.dumps(permissions or {}), now, now, ch_id,
                    ),
                )
            else:
                ch_id = str(uuid.uuid4())
                has_def = conn.execute(
                    "SELECT COUNT(*) FROM publishing_channels WHERE provider = ? AND is_default = 1;", (provider,)
                ).fetchone()[0]
                conn.execute(
                    """
                    INSERT INTO publishing_channels (
                        id, connection_id, provider, auth_mode, account_type, client_id, external_channel_id,
                        official_title, local_alias, handle, thumbnail_url,
                        subscriber_count, video_count, view_count, is_default, status,
                        allow_cross_client, permissions_json, last_checked_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?);
                    """,
                    (
                        ch_id, connection_id, provider, resolved_auth_mode, account_type, client_id, external_channel_id,
                        official_title, official_title, handle, thumbnail_url,
                        subscriber_count, video_count, view_count, 0 if has_def else 1, status,
                        json.dumps(permissions or {}), now, now, now,
                    ),
                )
        return self.get_channel(ch_id) or {}

    def get_channel(self, channel_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT ch.*, cn.status AS connection_status, cn.connection_label,
                       cn.account_hint, cn.granted_scopes_json,
                       cn.access_token_expires_at AS connection_token_expires_at,
                       cn.last_checked_at AS conn_checked_at,
                       cap.capabilities_json AS capabilities_json
                FROM publishing_channels ch
                JOIN publishing_connections cn ON cn.id = ch.connection_id
                LEFT JOIN publishing_account_capabilities cap ON cap.channel_id = ch.id
                WHERE ch.id = ?;
                """,
                (channel_id,),
            ).fetchone()
        return self._channel_row(row) if row is not None else None

    def list_channels(self, *, client_id: str | None = None, provider: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if client_id:
            clauses.append("(ch.client_id = ? OR ch.allow_cross_client = 1)")
            params.append(client_id)
        if provider:
            clauses.append("ch.provider = ?")
            params.append(provider)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT ch.*, cn.status AS connection_status, cn.connection_label,
                       cn.account_hint, cn.granted_scopes_json,
                       cn.access_token_expires_at AS connection_token_expires_at,
                       cn.last_checked_at AS conn_checked_at,
                       cap.capabilities_json AS capabilities_json
                FROM publishing_channels ch
                JOIN publishing_connections cn ON cn.id = ch.connection_id
                LEFT JOIN publishing_account_capabilities cap ON cap.channel_id = ch.id
                {where}
                ORDER BY ch.is_default DESC, ch.updated_at DESC;
                """,
                params,
            ).fetchall()
        return [self._channel_row(r) for r in rows]

    def rename_channel(self, channel_id: str, local_alias: str) -> dict[str, Any]:
        with self.db.write_transaction() as conn:
            cur = conn.execute(
                "UPDATE publishing_channels SET local_alias = ?, updated_at = ? WHERE id = ?;",
                (local_alias.strip(), _utc_now(), channel_id),
            )
            if cur.rowcount == 0:
                raise KeyError("Channel not found.")
        return self.get_channel(channel_id) or {}

    def set_default_channel(self, channel_id: str) -> dict[str, Any]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            row = conn.execute("SELECT provider, client_id FROM publishing_channels WHERE id = ?;", (channel_id,)).fetchone()
            if row is None:
                raise KeyError("Channel not found.")
            if row["client_id"]:
                conn.execute("UPDATE publishing_channels SET is_default = 0 WHERE provider = ? AND client_id = ?;", (row["provider"], row["client_id"]))
            else:
                conn.execute("UPDATE publishing_channels SET is_default = 0 WHERE provider = ? AND client_id IS NULL;", (row["provider"],))
            conn.execute("UPDATE publishing_channels SET is_default = 1, updated_at = ? WHERE id = ?;", (now, channel_id))
        return self.get_channel(channel_id) or {}

    def set_channel_cross_client(self, channel_id: str, allow: bool) -> dict[str, Any]:
        with self.db.write_transaction() as conn:
            cur = conn.execute(
                "UPDATE publishing_channels SET allow_cross_client = ?, updated_at = ? WHERE id = ?;",
                (1 if allow else 0, _utc_now(), channel_id),
            )
            if cur.rowcount == 0:
                raise KeyError("Channel not found.")
        return self.get_channel(channel_id) or {}

    def set_channels_status_for_connection(self, connection_id: str, status: str) -> None:
        with self.db.write_transaction() as conn:
            conn.execute(
                "UPDATE publishing_channels SET status = ?, updated_at = ? WHERE connection_id = ?;",
                (status, _utc_now(), connection_id),
            )

    @staticmethod
    def _channel_row(r: sqlite3.Row) -> dict[str, Any]:
        keys = set(r.keys())
        return {
            "id": str(r["id"]),
            "connection_id": str(r["connection_id"]),
            "provider": str(r["provider"]),
            "auth_mode": str(r["auth_mode"]) if "auth_mode" in keys else "default",
            "account_type": str(r["account_type"]) if "account_type" in keys else "",
            "client_id": r["client_id"],
            "external_channel_id": str(r["external_channel_id"]),
            "official_title": str(r["official_title"]),
            "local_alias": str(r["local_alias"] or r["official_title"]),
            "handle": str(r["handle"]),
            "thumbnail_url": str(r["thumbnail_url"]),
            "subscriber_count": r["subscriber_count"],
            "video_count": r["video_count"],
            "view_count": r["view_count"],
            "is_default": bool(r["is_default"]),
            "status": str(r["status"]),
            "allow_cross_client": bool(r["allow_cross_client"]),
            "permissions": _jloads(r["permissions_json"], {}),
            "capabilities": _jloads(r["capabilities_json"], {}) if "capabilities_json" in keys else {},
            "connection_status": str(r["connection_status"]),
            "connection_label": str(r["connection_label"]),
            "account_hint": str(r["account_hint"]),
            "granted_scopes": _jloads(r["granted_scopes_json"], []),
            "token_expires_at": r["connection_token_expires_at"] if "connection_token_expires_at" in keys else None,
            "last_checked_at": r["last_checked_at"],
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }

    def upsert_account_capabilities(
        self,
        *,
        channel_id: str,
        provider: str,
        auth_mode: str,
        account_type: str,
        api_version: str,
        capabilities: dict[str, Any],
        profile: dict[str, Any] | None = None,
    ) -> None:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO publishing_account_capabilities (
                    channel_id, provider, auth_mode, account_type, api_version,
                    capabilities_json, profile_json, checked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    auth_mode = excluded.auth_mode,
                    account_type = excluded.account_type,
                    api_version = excluded.api_version,
                    capabilities_json = excluded.capabilities_json,
                    profile_json = excluded.profile_json,
                    checked_at = excluded.checked_at;
                """,
                (
                    channel_id, provider, auth_mode, account_type, api_version,
                    json.dumps(capabilities), json.dumps(profile or {}), now,
                ),
            )

    # ------------------------------------------------------------------
    # Metadata Templates
    # ------------------------------------------------------------------
    def create_template(self, data: dict[str, Any]) -> dict[str, Any]:
        tid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO publishing_metadata_templates (
                    id, client_id, name, provider, title_template, description_template,
                    category_id, default_language, tags_json, default_privacy,
                    made_for_kids, default_playlist_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    tid, data.get("client_id"), data["name"].strip(), data.get("provider", "youtube"),
                    data.get("title_template", ""), data.get("description_template", ""),
                    data.get("category_id", "22"), data.get("default_language", "en"),
                    json.dumps(data.get("tags", [])), data.get("default_privacy", "private"),
                    1 if data.get("made_for_kids") else 0, data.get("default_playlist_id"),
                    now, now,
                ),
            )
        return self.get_template(tid) or {}

    def get_template(self, template_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM publishing_metadata_templates WHERE id = ?;", (template_id,)).fetchone()
        return self._tpl_row(row) if row is not None else None

    def list_templates(self, *, client_id: str | None = None, provider: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if client_id:
            clauses.append("(client_id = ? OR client_id IS NULL)")
            params.append(client_id)
        if provider:
            clauses.append("provider = ?")
            params.append(provider)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM publishing_metadata_templates {where} ORDER BY updated_at DESC;",
                params,
            ).fetchall()
        return [self._tpl_row(r) for r in rows]

    def delete_template(self, template_id: str) -> bool:
        with self.db.write_transaction() as conn:
            cur = conn.execute("DELETE FROM publishing_metadata_templates WHERE id = ?;", (template_id,))
            return cur.rowcount > 0

    @staticmethod
    def _tpl_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "client_id": r["client_id"],
            "name": str(r["name"]),
            "provider": str(r["provider"]),
            "title_template": str(r["title_template"]),
            "description_template": str(r["description_template"]),
            "category_id": str(r["category_id"]),
            "default_language": str(r["default_language"]),
            "tags": _jloads(r["tags_json"], []),
            "default_privacy": str(r["default_privacy"]),
            "made_for_kids": bool(r["made_for_kids"]),
            "default_playlist_id": r["default_playlist_id"],
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }

    # ------------------------------------------------------------------
    # Publishing Jobs & Upload Sessions
    # ------------------------------------------------------------------
    def create_job(self, data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Idempotently create a publishing job; returns `(job, created)`."""
        idem = str(data["idempotency_key"])
        with self.db.read_connection() as conn:
            existing = conn.execute("SELECT id FROM publishing_jobs WHERE idempotency_key = ?;", (idem,)).fetchone()
            if existing is not None:
                return self.get_job(str(existing["id"])) or {}, False
        jid = str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO publishing_jobs (
                    id, idempotency_key, provider, client_id, project_id, media_asset_id,
                    work_item_id, render_revision_id, delivery_package_id, channel_id,
                    source_file_rel_path, source_file_sha256, thumbnail_rel_path, caption_rel_path,
                    status, privacy_status, public_publish_confirmed, scheduled_publish_at,
                    local_timezone, metadata_json, validation_report_json, total_bytes,
                    max_retry_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    jid, idem, data.get("provider", "youtube"), data.get("client_id"), data.get("project_id"), data["media_asset_id"],
                    data.get("work_item_id"), data.get("render_revision_id"), data.get("delivery_package_id"),
                    data["channel_id"], data.get("source_file_rel_path", ""), data.get("source_file_sha256", ""),
                    data.get("thumbnail_rel_path"), data.get("caption_rel_path"),
                    data.get("status", "pending"), data.get("privacy_status", "private"),
                    1 if data.get("public_publish_confirmed") else 0,
                    data.get("scheduled_publish_at"), data.get("local_timezone", "UTC"),
                    json.dumps(data.get("metadata", {}), ensure_ascii=False, separators=(",", ":")),
                    json.dumps(data.get("validation_report", {}), ensure_ascii=True, separators=(",", ":")),
                    int(data.get("total_bytes") or 0), int(data.get("max_retry_count", 3)),
                    now, now,
                ),
            )
        return self.get_job(jid) or {}, True

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT j.*, ch.local_alias AS channel_name, ch.external_channel_id AS external_channel_id,
                       ch.account_type AS account_type, ch.handle AS channel_handle,
                       us.status AS upload_session_status, us.next_byte_offset AS upload_next_offset,
                       us.chunk_size_bytes AS upload_chunk_size,
                       igc.external_container_id AS container_id,
                       igc.status_code AS container_status_code,
                       igc.status_detail AS container_status_detail,
                       igc.media_delivery_id AS media_delivery_id,
                       igc.share_to_feed AS container_share_to_feed,
                       igc.poll_count AS container_poll_count,
                       igc.permalink AS container_permalink
                FROM publishing_jobs j
                JOIN publishing_channels ch ON ch.id = j.channel_id
                LEFT JOIN publishing_upload_sessions us ON us.publishing_job_id = j.id
                LEFT JOIN instagram_media_containers igc ON igc.publishing_job_id = j.id
                WHERE j.id = ?;
                """,
                (job_id,),
            ).fetchone()
        return self._job_row(row) if row is not None else None

    def list_jobs(
        self,
        *,
        provider: str | None = None,
        status: str | None = None,
        client_id: str | None = None,
        project_id: str | None = None,
        channel_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        lim = min(200, max(1, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if provider:
            clauses.append("j.provider = ?")
            params.append(provider)
        if status:
            clauses.append("j.status = ?")
            params.append(status)
        if client_id:
            clauses.append("j.client_id = ?")
            params.append(client_id)
        if project_id:
            clauses.append("j.project_id = ?")
            params.append(project_id)
        if channel_id:
            clauses.append("j.channel_id = ?")
            params.append(channel_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(lim)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT j.*, ch.local_alias AS channel_name, ch.external_channel_id AS external_channel_id,
                       ch.account_type AS account_type, ch.handle AS channel_handle,
                       us.status AS upload_session_status, us.next_byte_offset AS upload_next_offset,
                       us.chunk_size_bytes AS upload_chunk_size,
                       igc.external_container_id AS container_id,
                       igc.status_code AS container_status_code,
                       igc.status_detail AS container_status_detail,
                       igc.media_delivery_id AS media_delivery_id,
                       igc.share_to_feed AS container_share_to_feed,
                       igc.poll_count AS container_poll_count,
                       igc.permalink AS container_permalink
                FROM publishing_jobs j
                JOIN publishing_channels ch ON ch.id = j.channel_id
                LEFT JOIN publishing_upload_sessions us ON us.publishing_job_id = j.id
                LEFT JOIN instagram_media_containers igc ON igc.publishing_job_id = j.id
                {where}
                ORDER BY j.created_at DESC
                LIMIT ?;
                """,
                params,
            ).fetchall()
        return [self._job_row(r) for r in rows]

    def list_due_scheduled_jobs(self, now_iso: str) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT id FROM publishing_jobs
                WHERE status IN ('pending', 'scheduled')
                  AND scheduled_publish_at IS NOT NULL
                  AND scheduled_publish_at <= ?
                ORDER BY scheduled_publish_at ASC LIMIT 20;
                """,
                (now_iso,),
            ).fetchall()
        return [self.get_job(str(r["id"])) for r in rows if self.get_job(str(r["id"])) is not None]  # type: ignore[misc]

    def update_job(self, job_id: str, **fields: Any) -> dict[str, Any]:
        allowed = {
            "status", "privacy_status", "public_publish_confirmed", "scheduled_publish_at",
            "local_timezone", "external_video_id", "external_video_url", "progress",
            "bytes_uploaded", "total_bytes", "upload_speed_bps", "eta_sec",
            "retry_count", "error_code", "error_message", "recommended_action", "published_at",
        }
        sets = ["updated_at = ?"]
        params: list[Any] = [_utc_now()]
        for k, v in fields.items():
            if k == "metadata":
                sets.append("metadata_json = ?")
                params.append(json.dumps(v, ensure_ascii=False, separators=(",", ":")))
            elif k in allowed:
                if k == "error_message" and v is not None:
                    v = redact_text(str(v))[:500]
                elif k == "public_publish_confirmed":
                    v = 1 if v else 0
                sets.append(f"{k} = ?")
                params.append(v)
        params.append(job_id)
        with self.db.write_transaction() as conn:
            conn.execute(f"UPDATE publishing_jobs SET {', '.join(sets)} WHERE id = ?;", params)
        return self.get_job(job_id) or {}

    def delete_job(self, job_id: str) -> bool:
        with self.db.write_transaction() as conn:
            cur = conn.execute(
                "DELETE FROM publishing_jobs WHERE id = ? AND status IN ('failed', 'cancelled', 'needs_attention', 'expired');",
                (job_id,),
            )
            return cur.rowcount > 0

    def upsert_upload_session(
        self,
        *,
        publishing_job_id: str,
        cipher_scheme: str,
        upload_uri_ciphertext_b64: str,
        chunk_size_bytes: int,
        next_byte_offset: int,
        total_bytes: int,
        file_sha256: str,
        status: str = "active",
        last_http_status: int | None = None,
        reconciled_video_id: str | None = None,
        expires_at: str | None = None,
    ) -> str:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM publishing_upload_sessions WHERE publishing_job_id = ?;", (publishing_job_id,)
            ).fetchone()
            if existing is not None:
                sid = str(existing["id"])
                conn.execute(
                    """
                    UPDATE publishing_upload_sessions
                    SET cipher_scheme = ?, upload_uri_ciphertext_b64 = ?, chunk_size_bytes = ?,
                        next_byte_offset = ?, total_bytes = ?, file_sha256 = ?, status = ?,
                        last_http_status = ?, reconciled_video_id = ?, expires_at = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        cipher_scheme, upload_uri_ciphertext_b64, chunk_size_bytes,
                        next_byte_offset, total_bytes, file_sha256, status,
                        last_http_status, reconciled_video_id, expires_at, now, sid,
                    ),
                )
                return sid
            sid = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO publishing_upload_sessions (
                    id, publishing_job_id, cipher_scheme, upload_uri_ciphertext_b64,
                    chunk_size_bytes, next_byte_offset, total_bytes, file_sha256,
                    status, last_http_status, reconciled_video_id, expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    sid, publishing_job_id, cipher_scheme, upload_uri_ciphertext_b64,
                    chunk_size_bytes, next_byte_offset, total_bytes, file_sha256,
                    status, last_http_status, reconciled_video_id, expires_at, now, now,
                ),
            )
            return sid

    def get_upload_session_secret(self, publishing_job_id: str) -> dict[str, Any] | None:
        """INTERNAL ONLY: returns encrypted upload URI ciphertext for resumable recovery."""
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM publishing_upload_sessions WHERE publishing_job_id = ?;", (publishing_job_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def recover_interrupted_uploads(self) -> list[str]:
        """Mark mid-flight uploading/publishing jobs as needs_attention on restart so they safely reconcile."""
        now = _utc_now()
        with self.db.write_transaction() as conn:
            rows = conn.execute(
                """
                SELECT id FROM publishing_jobs
                WHERE status IN (
                    'uploading', 'validating_media', 'preparing_media_delivery',
                    'creating_container', 'processing_container', 'publishing'
                );
                """
            ).fetchall()
            ids = [str(r["id"]) for r in rows]
            if ids:
                conn.execute(
                    """
                    UPDATE publishing_jobs
                    SET status = 'needs_attention',
                        error_code = 'interrupted_restart',
                        error_message = 'Publishing job interrupted by application restart. Resume/reconcile will verify provider state before continuing.',
                        recommended_action = 'Click Resume / Reconcile to check provider progress and avoid duplicate posts.',
                        updated_at = ?
                    WHERE status IN (
                        'uploading', 'validating_media', 'preparing_media_delivery',
                        'creating_container', 'processing_container', 'publishing'
                    );
                    """,
                    (now,),
                )
        return ids

    def upsert_instagram_container(
        self,
        *,
        publishing_job_id: str,
        account_id: str,
        external_container_id: str,
        status_code: str,
        status_detail: str = "",
        media_delivery_id: str | None = None,
        share_to_feed: bool = True,
        poll_count: int = 0,
        published_media_id: str | None = None,
        permalink: str | None = None,
        expires_at: str | None = None,
        auth_mode: str = "instagram_login",
    ) -> dict[str, Any]:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM instagram_media_containers WHERE publishing_job_id = ?;", (publishing_job_id,)
            ).fetchone()
            if existing is not None:
                cid = str(existing["id"])
                conn.execute(
                    """
                    UPDATE instagram_media_containers
                    SET external_container_id = ?, media_delivery_id = COALESCE(?, media_delivery_id),
                        share_to_feed = ?, status_code = ?, status_detail = ?, poll_count = ?,
                        published_media_id = COALESCE(?, published_media_id),
                        permalink = COALESCE(?, permalink),
                        expires_at = COALESCE(?, expires_at),
                        last_polled_at = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        external_container_id, media_delivery_id, 1 if share_to_feed else 0,
                        status_code, redact_text(status_detail)[:300], int(poll_count),
                        published_media_id, permalink, expires_at, now, now, cid,
                    ),
                )
            else:
                cid = str(uuid.uuid4())
                conn.execute(
                    """
                    INSERT INTO instagram_media_containers (
                        id, publishing_job_id, account_id, auth_mode, external_container_id,
                        media_delivery_id, share_to_feed, status_code, status_detail, poll_count,
                        published_media_id, permalink, expires_at, last_polled_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        cid, publishing_job_id, account_id, auth_mode, external_container_id,
                        media_delivery_id, 1 if share_to_feed else 0, status_code,
                        redact_text(status_detail)[:300], int(poll_count),
                        published_media_id, permalink, expires_at, now, now, now,
                    ),
                )
        return self.get_instagram_container(publishing_job_id) or {}

    def get_instagram_container(self, publishing_job_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM instagram_media_containers WHERE publishing_job_id = ?;", (publishing_job_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "id": str(row["id"]),
            "publishing_job_id": str(row["publishing_job_id"]),
            "account_id": str(row["account_id"]),
            "auth_mode": str(row["auth_mode"]),
            "external_container_id": str(row["external_container_id"]),
            "media_delivery_id": row["media_delivery_id"],
            "share_to_feed": bool(row["share_to_feed"]),
            "status_code": str(row["status_code"]),
            "status_detail": str(row["status_detail"]),
            "poll_count": int(row["poll_count"]),
            "published_media_id": row["published_media_id"],
            "permalink": row["permalink"],
            "expires_at": row["expires_at"],
            "last_polled_at": row["last_polled_at"],
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def list_media_deliveries(self, *, limit: int = 50) -> list[dict[str, Any]]:
        lim = min(200, max(1, int(limit)))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT id, publishing_job_id, media_asset_id, provider, delivery_mode,
                       file_sha256, file_size_bytes, mime_type, public_url_redacted,
                       status, expires_at, access_count, last_error, created_at, cleaned_at
                FROM temporary_media_deliveries ORDER BY created_at DESC LIMIT ?;
                """,
                (lim,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_instagram_overview_counts(self) -> dict[str, int]:
        with self.db.read_connection() as conn:
            return {
                "connected_accounts": int(conn.execute("SELECT COUNT(*) FROM publishing_channels WHERE provider = 'instagram' AND status = 'active';").fetchone()[0]),
                "pending_reels": int(conn.execute("SELECT COUNT(*) FROM publishing_jobs WHERE provider = 'instagram' AND status IN ('pending', 'validating_media', 'preparing_media_delivery', 'creating_container');").fetchone()[0]),
                "processing_containers": int(conn.execute("SELECT COUNT(*) FROM publishing_jobs WHERE provider = 'instagram' AND status = 'processing_container';").fetchone()[0]),
                "ready_to_publish": int(conn.execute("SELECT COUNT(*) FROM publishing_jobs WHERE provider = 'instagram' AND status IN ('ready_to_publish', 'awaiting_approval');").fetchone()[0]),
                "published_reels": int(conn.execute("SELECT COUNT(*) FROM publishing_jobs WHERE provider = 'instagram' AND status = 'published';").fetchone()[0]),
                "failed_jobs": int(conn.execute("SELECT COUNT(*) FROM publishing_jobs WHERE provider = 'instagram' AND status IN ('failed', 'needs_attention', 'expired');").fetchone()[0]),
            }

    def get_overview_counts(self) -> dict[str, int]:
        with self.db.read_connection() as conn:
            counts = {
                "total_uploads": int(conn.execute("SELECT COUNT(*) FROM publishing_jobs;").fetchone()[0]),
                "published_videos": int(conn.execute("SELECT COUNT(*) FROM publishing_jobs WHERE status = 'published';").fetchone()[0]),
                "scheduled_videos": int(conn.execute("SELECT COUNT(*) FROM publishing_jobs WHERE status = 'scheduled';").fetchone()[0]),
                "pending_uploads": int(conn.execute("SELECT COUNT(*) FROM publishing_jobs WHERE status IN ('pending', 'paused', 'uploading', 'uploaded');").fetchone()[0]),
                "failed_uploads": int(conn.execute("SELECT COUNT(*) FROM publishing_jobs WHERE status IN ('failed', 'needs_attention');").fetchone()[0]),
                "connected_channels": int(conn.execute("SELECT COUNT(*) FROM publishing_channels WHERE status = 'active';").fetchone()[0]),
            }
        return counts

    # ------------------------------------------------------------------
    # Automation Policies
    # ------------------------------------------------------------------
    def upsert_policy(self, data: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now()
        pid = str(data["project_id"])
        with self.db.write_transaction() as conn:
            existing = conn.execute("SELECT id FROM publishing_policies WHERE project_id = ?;", (pid,)).fetchone()
            pol_id = str(existing["id"]) if existing else str(uuid.uuid4())
            if existing:
                conn.execute(
                    """
                    UPDATE publishing_policies
                    SET client_id = ?, enabled = ?, auto_queue_approved = ?, auto_suggest_metadata = ?,
                        default_channel_id = ?, default_template_id = ?, default_privacy = ?,
                        allow_scheduled_auto = ?, require_public_confirmation = ?, updated_at = ?
                    WHERE project_id = ?;
                    """,
                    (
                        data.get("client_id"), 1 if data.get("enabled") else 0,
                        1 if data.get("auto_queue_approved") else 0, 1 if data.get("auto_suggest_metadata") else 0,
                        data.get("default_channel_id"), data.get("default_template_id"),
                        data.get("default_privacy", "private"),
                        1 if data.get("allow_scheduled_auto") else 0,
                        1 if data.get("require_public_confirmation", True) else 0,
                        now, pid,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO publishing_policies (
                        id, project_id, client_id, enabled, auto_queue_approved, auto_suggest_metadata,
                        default_channel_id, default_template_id, default_privacy,
                        allow_scheduled_auto, require_public_confirmation, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        pol_id, pid, data.get("client_id"), 1 if data.get("enabled") else 0,
                        1 if data.get("auto_queue_approved") else 0, 1 if data.get("auto_suggest_metadata") else 0,
                        data.get("default_channel_id"), data.get("default_template_id"),
                        data.get("default_privacy", "private"),
                        1 if data.get("allow_scheduled_auto") else 0,
                        1 if data.get("require_public_confirmation", True) else 0,
                        now,
                    ),
                )
        return self.get_policy(pid) or {}

    def get_policy(self, project_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM publishing_policies WHERE project_id = ?;", (project_id,)).fetchone()
        if row is None:
            return None
        return {
            "id": str(row["id"]),
            "project_id": str(row["project_id"]),
            "client_id": row["client_id"],
            "enabled": bool(row["enabled"]),
            "auto_queue_approved": bool(row["auto_queue_approved"]),
            "auto_suggest_metadata": bool(row["auto_suggest_metadata"]),
            "default_channel_id": row["default_channel_id"],
            "default_template_id": row["default_template_id"],
            "default_privacy": str(row["default_privacy"]),
            "allow_scheduled_auto": bool(row["allow_scheduled_auto"]),
            "require_public_confirmation": bool(row["require_public_confirmation"]),
            "updated_at": str(row["updated_at"]),
        }

    def list_policies(self) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute("SELECT project_id FROM publishing_policies ORDER BY updated_at DESC;").fetchall()
        return [p for r in rows if (p := self.get_policy(str(r["project_id"]))) is not None]

    @staticmethod
    def _job_row(r: sqlite3.Row) -> dict[str, Any]:
        keys = set(r.keys())
        return {
            "id": str(r["id"]),
            "idempotency_key": str(r["idempotency_key"]),
            "provider": str(r["provider"]),
            "client_id": r["client_id"],
            "project_id": r["project_id"],
            "media_asset_id": str(r["media_asset_id"]),
            "work_item_id": r["work_item_id"],
            "render_revision_id": r["render_revision_id"],
            "delivery_package_id": r["delivery_package_id"],
            "channel_id": str(r["channel_id"]),
            "channel_name": str(r["channel_name"]),
            "external_channel_id": str(r["external_channel_id"]),
            "account_type": str(r["account_type"]) if "account_type" in keys else "",
            "channel_handle": str(r["channel_handle"]) if "channel_handle" in keys else "",
            "container_id": r["container_id"] if "container_id" in keys else None,
            "container_status_code": r["container_status_code"] if "container_status_code" in keys else None,
            "container_status_detail": r["container_status_detail"] if "container_status_detail" in keys else "",
            "media_delivery_id": r["media_delivery_id"] if "media_delivery_id" in keys else None,
            "container_share_to_feed": bool(r["container_share_to_feed"]) if ("container_share_to_feed" in keys and r["container_share_to_feed"] is not None) else None,
            "container_poll_count": int(r["container_poll_count"]) if ("container_poll_count" in keys and r["container_poll_count"] is not None) else 0,
            "container_permalink": r["container_permalink"] if "container_permalink" in keys else None,
            "source_file_rel_path": str(r["source_file_rel_path"]),
            "source_file_sha256": str(r["source_file_sha256"]),
            "thumbnail_rel_path": r["thumbnail_rel_path"],
            "caption_rel_path": r["caption_rel_path"],
            "status": str(r["status"]),
            "privacy_status": str(r["privacy_status"]),
            "public_publish_confirmed": bool(r["public_publish_confirmed"]),
            "scheduled_publish_at": r["scheduled_publish_at"],
            "local_timezone": str(r["local_timezone"]),
            "metadata": _jloads(r["metadata_json"], {}),
            "validation_report": _jloads(r["validation_report_json"], {}),
            "external_video_id": r["external_video_id"],
            "external_video_url": r["external_video_url"],
            "progress": float(r["progress"]),
            "bytes_uploaded": int(r["bytes_uploaded"]),
            "total_bytes": int(r["total_bytes"]),
            "upload_speed_bps": r["upload_speed_bps"],
            "eta_sec": r["eta_sec"],
            "retry_count": int(r["retry_count"]),
            "max_retry_count": int(r["max_retry_count"]),
            "error_code": r["error_code"],
            "error_message": r["error_message"],
            "recommended_action": r["recommended_action"],
            "upload_session_status": r["upload_session_status"],
            "upload_next_offset": r["upload_next_offset"],
            "upload_chunk_size": r["upload_chunk_size"],
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
            "published_at": r["published_at"],
        }
