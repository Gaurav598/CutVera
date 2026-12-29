"""SQLite repository for Phase 8 sources, authorization audit, acquisition sessions, segments & OBS profiles."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from app.acquisition.schemas import (
    AUTHORIZATION_DISCLAIMER,
    MANIFEST_SCHEMA_VERSION,
    AcquisitionState,
    SegmentStatus,
)
from app.acquisition.url_security import redact_url_tokens
from app.logging_setup import redact_text, redact_value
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


def _jdumps(val: Any) -> str:
    return json.dumps(redact_value(val), ensure_ascii=True, separators=(",", ":"))


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


class AcquisitionRepository:
    """Durable SQLite persistence for Phase 8 manifests (SQLite is the sole source of truth)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # Sources & Authorization Audit
    # ------------------------------------------------------------------
    def create_source(
        self,
        *,
        source_type: str,
        source_identifier: str,
        original_ref: str,
        title: str = "",
        client_id: str | None = None,
        project_id: str | None = None,
        authorization_basis: str = "unspecified",
        authorization_note: str = "",
        availability_state: str = "METADATA_UNAVAILABLE",
        expected_format: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sid = str(uuid.uuid4())
        now = _utc_now()
        declared_at = now if authorization_basis != "unspecified" else None
        redacted_ref = redact_url_tokens(original_ref) if "://" in original_ref else redact_text(original_ref)
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO sources (
                    id, source_type, source_identifier, original_ref_redacted, title,
                    client_id, project_id, authorization_basis, authorization_declared_at,
                    authorization_note, availability_state, expected_format, metadata_json,
                    last_checked_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    sid, source_type, source_identifier, redacted_ref, title[:200],
                    client_id, project_id, authorization_basis, declared_at,
                    redact_text(authorization_note[:500]), availability_state,
                    expected_format[:64], _jdumps(metadata or {}), now, now, now,
                ),
            )
            if authorization_basis != "unspecified":
                conn.execute(
                    """
                    INSERT INTO source_authorization_audit (
                        source_id, session_id, client_id, project_id,
                        authorization_basis, declaration_text, operator_note, declared_at
                    ) VALUES (?, NULL, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        sid, client_id, project_id, authorization_basis,
                        AUTHORIZATION_DISCLAIMER, redact_text(authorization_note[:500]), now,
                    ),
                )
        return self.get_source(sid) or {}

    def get_source(self, source_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM sources WHERE id = ?;", (source_id,)).fetchone()
        return self._source_row(row) if row is not None else None

    def list_sources(self, *, project_id: str | None = None, source_type: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if source_type:
            clauses.append("source_type = ?")
            params.append(source_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(min(100, max(1, int(limit))))
        with self.db.read_connection() as conn:
            rows = conn.execute(f"SELECT * FROM sources {where} ORDER BY updated_at DESC LIMIT ?;", params).fetchall()
        return [self._source_row(r) for r in rows]

    def record_authorization(
        self,
        *,
        source_id: str,
        session_id: str | None,
        client_id: str | None,
        project_id: str | None,
        authorization_basis: str,
        operator_note: str = "",
    ) -> None:
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO source_authorization_audit (
                    source_id, session_id, client_id, project_id,
                    authorization_basis, declaration_text, operator_note, declared_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    source_id, session_id, client_id, project_id, authorization_basis,
                    AUTHORIZATION_DISCLAIMER, redact_text(operator_note[:500]), now,
                ),
            )

    # ------------------------------------------------------------------
    # Acquisition Sessions
    # ------------------------------------------------------------------
    def create_session(
        self,
        *,
        source_id: str,
        source_type: str,
        source_ref: str,
        capture_topology: str,
        session_rel_dir: str,
        client_id: str | None = None,
        project_id: str | None = None,
        job_id: str | None = None,
        segment_duration_sec: int = 300,
        container_format: str = "mkv",
        status: str = AcquisitionState.VALIDATING.value,
        source_timestamps: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        sid = session_id or str(uuid.uuid4())
        now = _utc_now()
        redacted_ref = redact_url_tokens(source_ref) if "://" in source_ref else redact_text(source_ref)
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO acquisition_sessions (
                    id, source_id, client_id, project_id, job_id, source_type,
                    source_ref_redacted, capture_topology, status, segment_duration_sec,
                    container_format, session_rel_dir, manifest_version, source_timestamps_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    sid, source_id, client_id, project_id, job_id, source_type,
                    redacted_ref, capture_topology, status, int(segment_duration_sec),
                    container_format, session_rel_dir.replace("\\", "/"),
                    MANIFEST_SCHEMA_VERSION, _jdumps(source_timestamps or {}), now, now,
                ),
            )
            conn.execute(
                """
                INSERT INTO acquisition_events (session_id, event_type, previous_state, next_state, message, metadata_json, created_at)
                VALUES (?, 'session_created', NULL, ?, 'Acquisition session initialized.', '{}', ?);
                """,
                (sid, status, now),
            )
        return self.get_session(sid) or {}

    def update_session(
        self,
        session_id: str,
        *,
        event_type: str | None = None,
        event_message: str = "",
        event_meta: dict[str, Any] | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        json_cols = {"recovery": "recovery_json", "source_timestamps": "source_timestamps_json"}
        direct = {
            "status", "total_segments", "total_bytes", "total_duration_sec",
            "reconnect_count", "interruption_count", "timeline_gap_count", "overlap_count",
            "media_asset_id", "error_code", "error_message", "started_at", "ended_at", "job_id",
        }
        now = _utc_now()
        with self.db.write_transaction() as conn:
            cur_row = conn.execute("SELECT status FROM acquisition_sessions WHERE id = ?;", (session_id,)).fetchone()
            prev_status = str(cur_row["status"]) if cur_row is not None else None
            sets = ["updated_at = ?"]
            params: list[Any] = [now]
            for k, v in fields.items():
                if k in json_cols:
                    sets.append(f"{json_cols[k]} = ?")
                    params.append(_jdumps(v))
                elif k in direct:
                    sets.append(f"{k} = ?")
                    if k == "error_message" and v is not None:
                        params.append(redact_text(str(v)))
                    else:
                        params.append(v)
            params.append(session_id)
            conn.execute(f"UPDATE acquisition_sessions SET {', '.join(sets)} WHERE id = ?;", params)
            if event_type or ("status" in fields and fields["status"] != prev_status):
                next_st = str(fields.get("status", prev_status or ""))
                conn.execute(
                    """
                    INSERT INTO acquisition_events (session_id, event_type, previous_state, next_state, message, metadata_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        session_id,
                        event_type or "state_changed",
                        prev_status,
                        next_st,
                        redact_text(event_message[:500]),
                        _jdumps(event_meta or {}),
                        now,
                    ),
                )
        return self.get_session(session_id) or {}

    def append_event(
        self,
        session_id: str,
        event_type: str,
        message: str,
        *,
        previous_state: str | None = None,
        next_state: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO acquisition_events (session_id, event_type, previous_state, next_state, message, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    session_id, event_type, previous_state, next_state,
                    redact_text(message[:500]), _jdumps(metadata or {}), _utc_now(),
                ),
            )

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM acquisition_sessions WHERE id = ?;", (session_id,)).fetchone()
            if row is None:
                return None
            segs = conn.execute(
                "SELECT * FROM acquisition_segments WHERE session_id = ? ORDER BY sequence_number ASC;",
                (session_id,),
            ).fetchall()
            events = conn.execute(
                "SELECT * FROM acquisition_events WHERE session_id = ? ORDER BY id DESC LIMIT 100;",
                (session_id,),
            ).fetchall()
            auth_rows = conn.execute(
                "SELECT * FROM source_authorization_audit WHERE source_id = ? ORDER BY id DESC LIMIT 10;",
                (row["source_id"],),
            ).fetchall()
        out = self._session_row(row)
        out["segments"] = [self._segment_row(s) for s in segs]
        out["events"] = [
            {
                "id": int(e["id"]),
                "event_type": str(e["event_type"]),
                "previous_state": e["previous_state"],
                "next_state": e["next_state"],
                "message": str(e["message"]),
                "metadata": _jloads(e["metadata_json"], {}),
                "created_at": str(e["created_at"]),
            }
            for e in events
        ]
        out["authorization_audit"] = [
            {
                "id": int(a["id"]),
                "authorization_basis": str(a["authorization_basis"]),
                "declaration_text": str(a["declaration_text"]),
                "operator_note": str(a["operator_note"]),
                "declared_at": str(a["declared_at"]),
            }
            for a in auth_rows
        ]
        return out

    def list_sessions(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(min(100, max(1, int(limit))))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM acquisition_sessions {where} ORDER BY created_at DESC LIMIT ?;", params
            ).fetchall()
        return [self._session_row(r) for r in rows]

    # ------------------------------------------------------------------
    # Segments & Timeline Continuity Reconciliation
    # ------------------------------------------------------------------
    def next_sequence_number(self, session_id: str) -> int:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(sequence_number), 0) + 1 FROM acquisition_segments WHERE session_id = ?;",
                (session_id,),
            ).fetchone()
        return int(row[0])

    def upsert_segment(
        self,
        *,
        session_id: str,
        sequence_number: int,
        filename: str,
        rel_path: str,
        status: str = SegmentStatus.WRITING.value,
        media_pts_start: float | None = None,
        media_pts_end: float | None = None,
        time_base: str = "",
        capture_utc_start: str | None = None,
        capture_utc_end: str | None = None,
        monotonic_start_sec: float | None = None,
        monotonic_end_sec: float | None = None,
        duration_sec: float = 0.0,
        size_bytes: int = 0,
        sha256: str | None = None,
        probe_status: str = "pending",
        probe_info: dict[str, Any] | None = None,
        video_codec: str = "",
        audio_codec: str = "",
        audio_stream_count: int = 0,
        retry_count: int = 0,
        gap_before_sec: float = 0.0,
        overlap_before_sec: float = 0.0,
        discontinuity: bool = False,
        warning_message: str = "",
        finalized_at: str | None = None,
    ) -> dict[str, Any]:
        seg_id = str(uuid.uuid4())
        now = _utc_now()
        norm_rel = rel_path.replace("\\", "/")
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO acquisition_segments (
                    id, session_id, sequence_number, filename, rel_path, status,
                    media_pts_start, media_pts_end, time_base,
                    capture_utc_start, capture_utc_end, monotonic_start_sec, monotonic_end_sec,
                    duration_sec, size_bytes, sha256, probe_status, probe_json,
                    video_codec, audio_codec, audio_stream_count, retry_count,
                    gap_before_sec, overlap_before_sec, discontinuity, warning_message,
                    finalized_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, sequence_number) DO UPDATE SET
                    filename = excluded.filename,
                    rel_path = excluded.rel_path,
                    status = excluded.status,
                    media_pts_start = COALESCE(excluded.media_pts_start, acquisition_segments.media_pts_start),
                    media_pts_end = COALESCE(excluded.media_pts_end, acquisition_segments.media_pts_end),
                    time_base = CASE WHEN excluded.time_base != '' THEN excluded.time_base ELSE acquisition_segments.time_base END,
                    capture_utc_start = COALESCE(excluded.capture_utc_start, acquisition_segments.capture_utc_start),
                    capture_utc_end = COALESCE(excluded.capture_utc_end, acquisition_segments.capture_utc_end),
                    monotonic_start_sec = COALESCE(excluded.monotonic_start_sec, acquisition_segments.monotonic_start_sec),
                    monotonic_end_sec = COALESCE(excluded.monotonic_end_sec, acquisition_segments.monotonic_end_sec),
                    duration_sec = excluded.duration_sec,
                    size_bytes = excluded.size_bytes,
                    sha256 = COALESCE(excluded.sha256, acquisition_segments.sha256),
                    probe_status = excluded.probe_status,
                    probe_json = excluded.probe_json,
                    video_codec = excluded.video_codec,
                    audio_codec = excluded.audio_codec,
                    audio_stream_count = excluded.audio_stream_count,
                    retry_count = excluded.retry_count,
                    gap_before_sec = excluded.gap_before_sec,
                    overlap_before_sec = excluded.overlap_before_sec,
                    discontinuity = excluded.discontinuity,
                    warning_message = excluded.warning_message,
                    finalized_at = COALESCE(excluded.finalized_at, acquisition_segments.finalized_at);
                """,
                (
                    seg_id, session_id, int(sequence_number), filename, norm_rel, status,
                    media_pts_start, media_pts_end, time_base,
                    capture_utc_start, capture_utc_end, monotonic_start_sec, monotonic_end_sec,
                    max(0.0, float(duration_sec)), max(0, int(size_bytes)), sha256,
                    probe_status, _jdumps(probe_info or {}), video_codec, audio_codec,
                    max(0, int(audio_stream_count)), max(0, int(retry_count)),
                    max(0.0, float(gap_before_sec)), max(0.0, float(overlap_before_sec)),
                    1 if discontinuity else 0, redact_text(warning_message[:400]),
                    finalized_at, now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM acquisition_segments WHERE session_id = ? AND sequence_number = ?;",
                (session_id, int(sequence_number)),
            ).fetchone()
        self.reconcile_session_totals(session_id)
        return self._segment_row(row) if row is not None else {}

    def list_segments(self, session_id: str) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM acquisition_segments WHERE session_id = ? ORDER BY sequence_number ASC;",
                (session_id,),
            ).fetchall()
        return [self._segment_row(r) for r in rows]

    def has_segment_sha256(self, session_id: str, sha256: str) -> bool:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM acquisition_segments WHERE session_id = ? AND sha256 = ? LIMIT 1;",
                (session_id, sha256),
            ).fetchone()
        return row is not None

    def reconcile_session_totals(self, session_id: str, *, gap_tolerance_sec: float = 1.0) -> dict[str, Any]:
        """Compute gap/overlap/discontinuity counts and aggregate totals without loading media."""
        segs = self.list_segments(session_id)
        total_bytes = 0
        total_dur = 0.0
        gap_count = 0
        overlap_count = 0
        finalized_count = 0
        updates: list[tuple[float, float, int, str]] = []

        prev: dict[str, Any] | None = None
        for s in segs:
            if s["status"] in {"finalized", "recovered"}:
                finalized_count += 1
                total_bytes += int(s["size_bytes"])
                total_dur += float(s["duration_sec"])
            gap = float(s["gap_before_sec"])
            overlap = float(s["overlap_before_sec"])
            disc = 1 if s["discontinuity"] else 0

            if prev is not None and s["status"] in {"finalized", "recovered", "missing"}:
                if s["status"] == "missing":
                    disc = 1
                elif int(s["sequence_number"]) > int(prev["sequence_number"]) + 1:
                    disc = 1
                # Compare media PTS if both available and continuous (not a reset), else UTC wall-clock.
                p_pts_end = prev.get("media_pts_end")
                s_pts_start = s.get("media_pts_start")
                if p_pts_end is not None and s_pts_start is not None:
                    delta = float(s_pts_start) - float(p_pts_end)
                    if delta < -0.5:
                        # Timestamp reset or overlap
                        if float(s_pts_start) <= 0.5 and float(p_pts_end) > 2.0:
                            disc = 1
                        else:
                            overlap = max(overlap, abs(delta))
                    elif delta > gap_tolerance_sec:
                        gap = max(gap, delta)
                        disc = 1
                else:
                    p_end_dt = _parse_iso(prev.get("capture_utc_end"))
                    s_start_dt = _parse_iso(s.get("capture_utc_start"))
                    if p_end_dt and s_start_dt:
                        delta = (s_start_dt - p_end_dt).total_seconds()
                        if delta > gap_tolerance_sec:
                            gap = max(gap, delta)
                            disc = 1
                        elif delta < -gap_tolerance_sec:
                            overlap = max(overlap, abs(delta))

            if gap > gap_tolerance_sec:
                gap_count += 1
            if overlap > gap_tolerance_sec:
                overlap_count += 1
            updates.append((round(gap, 3), round(overlap, 3), disc, s["id"]))
            if s["status"] in {"finalized", "recovered"}:
                prev = {**s, "gap_before_sec": gap, "overlap_before_sec": overlap, "discontinuity": bool(disc)}

        with self.db.write_transaction() as conn:
            for gap, overlap, disc, sid in updates:
                conn.execute(
                    "UPDATE acquisition_segments SET gap_before_sec = ?, overlap_before_sec = ?, discontinuity = ? WHERE id = ?;",
                    (gap, overlap, disc, sid),
                )
            conn.execute(
                """
                UPDATE acquisition_sessions
                SET total_segments = ?, total_bytes = ?, total_duration_sec = ?,
                    timeline_gap_count = ?, overlap_count = ?, updated_at = ?
                WHERE id = ?;
                """,
                (finalized_count, total_bytes, round(total_dur, 3), gap_count, overlap_count, _utc_now(), session_id),
            )
        return {
            "total_segments": finalized_count,
            "total_bytes": total_bytes,
            "total_duration_sec": round(total_dur, 3),
            "timeline_gap_count": gap_count,
            "overlap_count": overlap_count,
        }

    def export_manifest(self, session_id: str) -> dict[str, Any] | None:
        """Build versioned JSON manifest representation from SQLite (never a competing source of truth)."""
        session = self.get_session(session_id)
        if session is None:
            return None
        source = self.get_source(session["source_id"]) or {}
        return {
            "manifest_schema_version": session["manifest_version"],
            "authoritative_store": "sqlite",
            "exported_at": _utc_now(),
            "session_id": session["id"],
            "source_id": session["source_id"],
            "source_type": session["source_type"],
            "source_ref_redacted": session["source_ref_redacted"],
            "source_title": source.get("title", ""),
            "client_id": session["client_id"],
            "project_id": session["project_id"],
            "capture_topology": session["capture_topology"],
            "status": session["status"],
            "segment_duration_sec": session["segment_duration_sec"],
            "container_format": session["container_format"],
            "created_at": session["created_at"],
            "started_at": session["started_at"],
            "ended_at": session["ended_at"],
            "totals": {
                "segment_count": session["total_segments"],
                "total_bytes": session["total_bytes"],
                "total_duration_sec": session["total_duration_sec"],
                "reconnect_count": session["reconnect_count"],
                "interruption_count": session["interruption_count"],
                "timeline_gap_count": session["timeline_gap_count"],
                "overlap_count": session["overlap_count"],
            },
            "source_timestamps": session["source_timestamps"],
            "authorization_audit": session["authorization_audit"],
            "recovery": session["recovery"],
            "error_code": session["error_code"],
            "error_message": session["error_message"],
            "media_asset_id": session["media_asset_id"],
            "segments": session["segments"],
            "events": session["events"],
        }

    def recover_interrupted_sessions(self) -> list[dict[str, Any]]:
        """Mark in-flight sessions interrupted on restart without blindly restarting remote streams."""
        now = _utc_now()
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT id, status, interruption_count FROM acquisition_sessions WHERE status IN ('CAPTURING', 'RECONNECTING', 'FINALIZING', 'VALIDATING');"
            ).fetchall()
        recovered: list[dict[str, Any]] = []
        for r in rows:
            sid = str(r["id"])
            with self.db.write_transaction() as conn:
                conn.execute(
                    "UPDATE acquisition_segments SET status = 'partial', warning_message = 'Writer stopped unexpectedly during process exit.' WHERE session_id = ? AND status = 'writing';",
                    (sid,),
                )
            updated = self.update_session(
                sid,
                status=AcquisitionState.RECOVERY_REQUIRED.value,
                interruption_count=int(r["interruption_count"]) + 1,
                error_code="process_interrupted",
                error_message="Application exited while acquisition was active. Run recovery to validate finalized/partial segments.",
                recovery={
                    "recovered_at": now,
                    "previous_status": str(r["status"]),
                    "requires_manual_check": True,
                },
                event_type="startup_recovery",
                event_message="Session marked RECOVERY_REQUIRED after restart.",
            )
            recovered.append(updated)
        return recovered

    # ------------------------------------------------------------------
    # OBS Profiles (ZERO plaintext passwords stored!)
    # ------------------------------------------------------------------
    def save_obs_profile(self, data: dict[str, Any]) -> dict[str, Any]:
        pid = data.get("id") or str(uuid.uuid4())
        now = _utc_now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO obs_profiles (
                    id, name, host, port, topology, allow_remote_lan, control_enabled,
                    recording_dir, auto_split_hint_sec, srt_enabled, srt_listen_host, srt_port,
                    last_version, last_rpc_version, capabilities_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    host = excluded.host,
                    port = excluded.port,
                    topology = excluded.topology,
                    allow_remote_lan = excluded.allow_remote_lan,
                    control_enabled = excluded.control_enabled,
                    recording_dir = excluded.recording_dir,
                    auto_split_hint_sec = excluded.auto_split_hint_sec,
                    srt_enabled = excluded.srt_enabled,
                    srt_listen_host = excluded.srt_listen_host,
                    srt_port = excluded.srt_port,
                    updated_at = excluded.updated_at;
                """,
                (
                    pid, str(data["name"]).strip()[:100], str(data.get("host", "127.0.0.1")).strip(),
                    int(data.get("port", 4455)), str(data.get("topology", "same_pc")),
                    1 if data.get("allow_remote_lan") else 0,
                    1 if data.get("control_enabled") else 0,
                    str(data.get("recording_dir", "")).strip()[:512],
                    int(data.get("auto_split_hint_sec", 300)),
                    1 if data.get("srt_enabled") else 0,
                    str(data.get("srt_listen_host", "")).strip(),
                    int(data.get("srt_port", 9000)),
                    str(data.get("last_version", "")),
                    data.get("last_rpc_version"),
                    _jdumps(data.get("capabilities") or {}),
                    now, now,
                ),
            )
        return self.get_obs_profile(pid) or {}

    def update_obs_capabilities(
        self,
        profile_id: str,
        *,
        version: str,
        rpc_version: int | None,
        capabilities: dict[str, Any],
    ) -> dict[str, Any]:
        with self.db.write_transaction() as conn:
            conn.execute(
                "UPDATE obs_profiles SET last_version = ?, last_rpc_version = ?, capabilities_json = ?, updated_at = ? WHERE id = ?;",
                (version[:64], rpc_version, _jdumps(capabilities), _utc_now(), profile_id),
            )
        return self.get_obs_profile(profile_id) or {}

    def get_obs_profile(self, profile_id: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM obs_profiles WHERE id = ?;", (profile_id,)).fetchone()
        return self._obs_row(row) if row is not None else None

    def get_operational_summary(self) -> dict[str, Any]:
        """Real persisted reliability metrics for the operational Source Acquisition dashboard."""
        with self.db.read_connection() as conn:
            sess_row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status IN ('CAPTURING', 'RECONNECTING', 'WAITING_FOR_SOURCE', 'FINALIZING') THEN 1 ELSE 0 END) AS active_sessions,
                    SUM(CASE WHEN status = 'RECOVERY_REQUIRED' THEN 1 ELSE 0 END) AS recovery_required_sessions,
                    SUM(CASE WHEN status = 'PARTIAL' THEN 1 ELSE 0 END) AS partial_sessions,
                    COALESCE(SUM(reconnect_count), 0) AS reconnects_total,
                    COALESCE(SUM(timeline_gap_count), 0) AS timeline_gaps_total
                FROM acquisition_sessions;
                """
            ).fetchone()
            seg_row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status IN ('corrupt', 'missing') THEN 1 ELSE 0 END) AS failed_segments,
                    MAX(finalized_at) AS last_successful_segment_at
                FROM acquisition_segments;
                """
            ).fetchone()
        return {
            "active_sessions": int(sess_row["active_sessions"] or 0),
            "recovery_required_sessions": int(sess_row["recovery_required_sessions"] or 0),
            "partial_sessions": int(sess_row["partial_sessions"] or 0),
            "reconnects_total": int(sess_row["reconnects_total"] or 0),
            "timeline_gaps_total": int(sess_row["timeline_gaps_total"] or 0),
            "failed_segments": int(seg_row["failed_segments"] or 0),
            "last_successful_segment_at": seg_row["last_successful_segment_at"],
        }

    def list_obs_profiles(self) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute("SELECT * FROM obs_profiles ORDER BY updated_at DESC;").fetchall()
        return [self._obs_row(r) for r in rows]

    @staticmethod
    def _source_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "source_type": str(r["source_type"]),
            "source_identifier": str(r["source_identifier"]),
            "original_ref_redacted": str(r["original_ref_redacted"]),
            "title": str(r["title"]),
            "client_id": r["client_id"],
            "project_id": r["project_id"],
            "authorization_basis": str(r["authorization_basis"]),
            "authorization_declared_at": r["authorization_declared_at"],
            "authorization_note": str(r["authorization_note"]),
            "availability_state": str(r["availability_state"]),
            "expected_format": str(r["expected_format"]),
            "metadata": _jloads(r["metadata_json"], {}),
            "last_checked_at": r["last_checked_at"],
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }

    @staticmethod
    def _session_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "source_id": str(r["source_id"]),
            "client_id": r["client_id"],
            "project_id": r["project_id"],
            "job_id": r["job_id"],
            "source_type": str(r["source_type"]),
            "source_ref_redacted": str(r["source_ref_redacted"]),
            "capture_topology": str(r["capture_topology"]),
            "status": str(r["status"]),
            "segment_duration_sec": int(r["segment_duration_sec"]),
            "container_format": str(r["container_format"]),
            "total_segments": int(r["total_segments"]),
            "total_bytes": int(r["total_bytes"]),
            "total_duration_sec": float(r["total_duration_sec"]),
            "reconnect_count": int(r["reconnect_count"]),
            "interruption_count": int(r["interruption_count"]),
            "timeline_gap_count": int(r["timeline_gap_count"]),
            "overlap_count": int(r["overlap_count"]),
            "session_rel_dir": str(r["session_rel_dir"]),
            "media_asset_id": r["media_asset_id"],
            "manifest_version": int(r["manifest_version"]),
            "error_code": r["error_code"],
            "error_message": r["error_message"],
            "recovery": _jloads(r["recovery_json"], {}),
            "source_timestamps": _jloads(r["source_timestamps_json"], {}),
            "started_at": r["started_at"],
            "ended_at": r["ended_at"],
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }

    @staticmethod
    def _segment_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "session_id": str(r["session_id"]),
            "sequence_number": int(r["sequence_number"]),
            "filename": str(r["filename"]),
            "rel_path": str(r["rel_path"]),
            "status": str(r["status"]),
            "media_pts_start": r["media_pts_start"],
            "media_pts_end": r["media_pts_end"],
            "time_base": str(r["time_base"]),
            "capture_utc_start": r["capture_utc_start"],
            "capture_utc_end": r["capture_utc_end"],
            "monotonic_start_sec": r["monotonic_start_sec"],
            "monotonic_end_sec": r["monotonic_end_sec"],
            "duration_sec": float(r["duration_sec"]),
            "size_bytes": int(r["size_bytes"]),
            "sha256": r["sha256"],
            "probe_status": str(r["probe_status"]),
            "probe_info": _jloads(r["probe_json"], {}),
            "video_codec": str(r["video_codec"]),
            "audio_codec": str(r["audio_codec"]),
            "audio_stream_count": int(r["audio_stream_count"]),
            "retry_count": int(r["retry_count"]),
            "gap_before_sec": float(r["gap_before_sec"]),
            "overlap_before_sec": float(r["overlap_before_sec"]),
            "discontinuity": bool(r["discontinuity"]),
            "warning_message": str(r["warning_message"]),
            "finalized_at": r["finalized_at"],
            "created_at": str(r["created_at"]),
        }

    @staticmethod
    def _obs_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["id"]),
            "name": str(r["name"]),
            "host": str(r["host"]),
            "port": int(r["port"]),
            "topology": str(r["topology"]),
            "allow_remote_lan": bool(r["allow_remote_lan"]),
            "control_enabled": bool(r["control_enabled"]),
            "recording_dir": str(r["recording_dir"]),
            "auto_split_hint_sec": int(r["auto_split_hint_sec"]),
            "srt_enabled": bool(r["srt_enabled"]),
            "srt_listen_host": str(r["srt_listen_host"]),
            "srt_port": int(r["srt_port"]),
            "last_version": str(r["last_version"]),
            "last_rpc_version": r["last_rpc_version"],
            "capabilities": _jloads(r["capabilities_json"], {}),
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }
