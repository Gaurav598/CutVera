"""Phase 17 tests: IANA tzdata DST, container_failures isolation, YouTube lifecycle, privacy deletion, backup/restore, sync policy, diagnostics & OAuth scope."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import __version__
from app.compliance.backup_restore import BackupRestoreService
from app.compliance.diagnostics import AnalyticsSyncPolicyService, get_api_compatibility_matrix
from app.compliance.privacy import ClientPrivacyService
from app.compliance.youtube_lifecycle import YouTubeDataLifecycleService
from app.publishing.campaigns import parse_to_utc_iso
from app.storage.database import SCHEMA_VERSION
from tests.test_phase15_instagram import _make_reel_mp4
from tests.test_phase16_operations import _make_app, _seed_client_project_wi


def test_iana_tzdata_and_strict_dst_validation() -> None:
    # Major global IANA timezones via stdlib zoneinfo + tzdata==2025.2
    assert parse_to_utc_iso("2026-12-29T18:00:00", "Asia/Kolkata") == "2026-12-29T12:30:00Z"
    assert parse_to_utc_iso("2026-01-15T10:00:00", "UTC") == "2026-01-15T10:00:00Z"
    assert parse_to_utc_iso("2026-01-15T10:00:00", "America/New_York") == "2026-01-15T15:00:00Z"
    assert parse_to_utc_iso("2026-07-15T10:00:00", "America/New_York") == "2026-07-15T14:00:00Z"
    assert parse_to_utc_iso("2026-07-15T10:00:00", "America/Los_Angeles") == "2026-07-15T17:00:00Z"
    assert parse_to_utc_iso("2026-07-15T10:00:00", "Europe/London") == "2026-07-15T09:00:00Z"
    assert parse_to_utc_iso("2026-07-15T10:00:00", "Europe/Berlin") == "2026-07-15T08:00:00Z"
    # Southern Hemisphere DST: Jan = AEDT (UTC+11), Jul = AEST (UTC+10)
    assert parse_to_utc_iso("2026-01-15T12:00:00", "Australia/Sydney") == "2026-01-15T01:00:00Z"
    assert parse_to_utc_iso("2026-07-15T12:00:00", "Australia/Sydney") == "2026-07-15T02:00:00Z"

    # Nonexistent DST spring-forward time rejected cleanly when strict_dst=True
    with pytest.raises(ValueError, match="Nonexistent local time"):
        parse_to_utc_iso("2026-03-08T02:30:00", "America/New_York", strict_dst=True)

    # Ambiguous DST fall-back time rejected cleanly when strict_dst=True
    with pytest.raises(ValueError, match="Ambiguous local time"):
        parse_to_utc_iso("2026-11-01T01:30:00", "America/New_York", strict_dst=True)

    # Unknown timezone rejected cleanly
    with pytest.raises(ValueError, match="unknown IANA timezone"):
        parse_to_utc_iso("2026-07-15T10:00:00", "Mars/Olympus_Mons")


def test_operational_analytics_container_failures_client_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, _yt, ig_svc, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    media_id = app.state.ingest_service.import_local_file(str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "iso.mp4"))).asset.id
    c_a, p_a, _w_a = _seed_client_project_wi(app.state.db, media_id, "Client A")
    c_b, _p_b, _w_b = _seed_client_project_wi(app.state.db, media_id, "Client B")

    with TestClient(app) as client:
        st = client.post("/api/publishing/instagram/oauth/start", json={"client_id": c_a}).json()["authorization_url"].split("state=")[1].split("&")[0]
        assert client.get(f"/api/publishing/instagram/oauth/callback?code=c&state={st}").status_code == 200
        acct_a = client.get("/api/publishing/instagram/accounts").json()["accounts"][0]["id"]

        job_a, _ = ig_svc.repo.create_job(
            {
                "idempotency_key": "ig-fail-a",
                "provider": "instagram",
                "client_id": c_a,
                "project_id": p_a,
                "media_asset_id": media_id,
                "channel_id": acct_a,
                "status": "failed",
            }
        )
        now = datetime.now(timezone.utc).isoformat()
        with app.state.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO instagram_media_containers (
                    id, publishing_job_id, account_id, auth_mode, external_container_id,
                    status_code, created_at, updated_at
                ) VALUES (?, ?, ?, 'instagram_login', 'ext-err-1', 'ERROR', ?, ?);
                """,
                (str(uuid.uuid4()), job_a["id"], acct_a, now, now),
            )

        res_a = app.state.analytics_service.get_operational_analytics(client_id=c_a)
        res_b = app.state.analytics_service.get_operational_analytics(client_id=c_b)
        res_global = app.state.analytics_service.get_operational_analytics(client_id=None)

        assert res_a["scope"] == "client" and res_a["container_failures"] == 1
        assert res_b["scope"] == "client" and res_b["container_failures"] == 0
        assert res_global["scope"] == "global_admin" and res_global["container_failures"] == 1


def test_youtube_lifecycle_30d_7d_deleted_video_and_user_deletion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, _yt, _ig, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    media_id = app.state.ingest_service.import_local_file(str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "ytlife.mp4"))).asset.id
    c1, _p1, _w1 = _seed_client_project_wi(app.state.db, media_id, "YT Life Client")

    with TestClient(app) as client:
        st = client.post("/api/publishing/oauth/start", json={"client_id": c1}).json()["authorization_url"].split("state=")[1].split("&")[0]
        assert client.get(f"/api/publishing/oauth/callback?code=c&state={st}").status_code == 200
        conn_id = client.get("/api/publishing/connections").json()["items"][0]["id"]
        ch_id = client.get("/api/publishing/channels").json()["items"][0]["id"]

        life = YouTubeDataLifecycleService(app.state.db)
        r_pub = life.record_data_fetch(connection_id=conn_id, client_id=c1, remote_resource_id="yt_pub_old", data_category="non_authorized_public")
        r_auth = life.record_data_fetch(connection_id=conn_id, client_id=c1, remote_resource_id="yt_auth_old", data_category="authorized_statistics")
        r_rev = life.record_data_fetch(connection_id=conn_id, client_id=c1, remote_resource_id="yt_rev_old", data_category="authorized_analytics")

        now = datetime.now(timezone.utc)
        now_s = now.isoformat().replace("+00:00", "Z")
        with app.state.db.write_transaction() as conn:
            for vid in ("yt_pub_old", "yt_auth_old", "yt_rev_old", "yt_gone"):
                conn.execute(
                    """
                    INSERT INTO analytics_snapshots (
                        id, provider, account_id, remote_media_id, client_id, metric_name, metric_value,
                        metric_unit, retrieved_at, data_freshness, availability_status
                    ) VALUES (?, 'youtube', ?, ?, ?, 'views', 100.0, 'count', ?, 'realtime_counter', 'available');
                    """,
                    (str(uuid.uuid4()), ch_id, vid, c1, now_s),
                )
            # Push deadlines into the past (>30d and >7d)
            past_35d = (now - timedelta(days=35)).isoformat().replace("+00:00", "Z")
            past_10d = (now - timedelta(days=10)).isoformat().replace("+00:00", "Z")
            conn.execute("UPDATE youtube_api_data_lifecycle SET refresh_deadline_at = ? WHERE id IN (?, ?);", (past_35d, r_pub["id"], r_auth["id"]))
            conn.execute("UPDATE youtube_api_data_lifecycle SET deletion_status = 'deletion_pending', deletion_deadline_at = ? WHERE id = ?;", (past_10d, r_rev["id"]))

        # Deleted remote video marks snapshot unavailable
        life.record_data_fetch(connection_id=conn_id, client_id=c1, remote_resource_id="yt_gone", data_category="authorized_statistics")
        assert life.mark_remote_resource_deleted(remote_resource_id="yt_gone") == 1
        with app.state.db.read_connection() as rconn:
            gone_status = rconn.execute("SELECT availability_status FROM analytics_snapshots WHERE remote_media_id = 'yt_gone';").fetchone()[0]
        assert gone_status == "unavailable"

        # 30d / 7d automated cleanup
        summary = client.post("/api/hardening/youtube-lifecycle/run-cleanup").json()
        assert summary["purged_non_authorized_30d"] == 1
        assert summary["marked_stale_refresh_due"] == 1
        assert summary["purged_revoked_past_7d_sla"] == 1

        # Explicit user deletion clears remaining data + credentials, keeps redacted audit & discloses remote videos stay on YouTube
        del_res = client.post(
            f"/api/hardening/youtube-lifecycle/{conn_id}/request-deletion",
            json={"purge_immediately": True, "disconnect_credentials": True, "reason": "client_request"},
        )
        assert del_res.status_code == 200
        djson = del_res.json()
        assert djson["status"] == "completed"
        assert djson["remote_content_deleted"] is False
        assert "does NOT delete videos from YouTube" in djson["notice"]
        with app.state.db.read_connection() as rconn:
            assert rconn.execute("SELECT COUNT(*) FROM analytics_snapshots WHERE provider = 'youtube';").fetchone()[0] == 0
            assert rconn.execute("SELECT status, token_ciphertext_b64 FROM publishing_connections WHERE id = ?;", (conn_id,)).fetchone()[1] == ""
            assert rconn.execute("SELECT COUNT(*) FROM data_deletion_requests WHERE scope_type = 'youtube_connection';").fetchone()[0] == 1


def test_analytics_sync_policy_opt_in_quota_and_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, _yt, _ig, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    media_id = app.state.ingest_service.import_local_file(str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "syncpol.mp4"))).asset.id
    c1, _p1, _w1 = _seed_client_project_wi(app.state.db, media_id, "Sync Client")

    with TestClient(app) as client:
        st = client.post("/api/publishing/oauth/start", json={"client_id": c1}).json()["authorization_url"].split("state=")[1].split("&")[0]
        client.get(f"/api/publishing/oauth/callback?code=c&state={st}")
        acct_id = client.get("/api/publishing/channels").json()["items"][0]["id"]

        pol_svc = AnalyticsSyncPolicyService(app.state.db)
        assert pol_svc.can_run_sync(acct_id) == (False, "policy_missing")

        # Default disabled via API
        put1 = client.put("/api/hardening/analytics-policies", json={"account_id": acct_id, "provider": "youtube", "enabled": False, "interval_minutes": 120, "daily_quota_budget": 2})
        assert put1.status_code == 200 and put1.json()["enabled"] is False
        assert pol_svc.can_run_sync(acct_id) == (False, "disabled")

        # Reject below-minimum interval (<60m)
        assert client.put("/api/hardening/analytics-policies", json={"account_id": acct_id, "provider": "youtube", "enabled": True, "interval_minutes": 5}).status_code == 422

        # Enable, check quota exhaustion & exponential backoff
        pol_svc.upsert_policy(account_id=acct_id, provider="youtube", enabled=True, interval_minutes=60, daily_quota_budget=2)
        assert pol_svc.can_run_sync(acct_id) == (False, "not_due")
        future = datetime.now(timezone.utc) + timedelta(minutes=65)
        assert pol_svc.can_run_sync(acct_id, now_dt=future) == (True, "due")

        pol_svc.record_sync_result(acct_id, success=False, quota_cost=1, permission_status="rate_limited")
        assert pol_svc.can_run_sync(acct_id) == (False, "backoff_active")

        pol_svc.record_sync_result(acct_id, success=False, quota_cost=1, permission_status="rate_limited")
        assert pol_svc.can_run_sync(acct_id) == (False, "daily_quota_exhausted")

        pol_svc.record_sync_result(acct_id, success=True, quota_cost=0, permission_status="ok")
        after = pol_svc.get_policy(acct_id)
        assert after is not None and after["consecutive_failures"] == 0 and after["backoff_until"] is None and after["last_successful_sync_at"] is not None


def test_client_privacy_deletion_guards_scrub_and_preserves_media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, _yt, _ig, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    ingested = app.state.ingest_service.import_local_file(str(_make_reel_mp4(cfg.ffmpeg.ffmpeg_path, tmp_path / "priv.mp4"))).asset
    c1, p1, _w1 = _seed_client_project_wi(app.state.db, ingested.id, "Alice Sensitive Client")
    with app.state.db.write_transaction() as conn:
        conn.execute(
            "UPDATE clients SET contact_person = 'Alice Doe', business_email = 'alice@example.com', phone = '+1-555-0100' WHERE id = ?;",
            (c1,),
        )
        now = datetime.now(timezone.utc).isoformat()
        conn.execute("INSERT INTO project_media (project_id, media_asset_id, attached_at) VALUES (?, ?, ?);", (p1, ingested.id, now))
        src_id, sess_id = str(uuid.uuid4()), str(uuid.uuid4())
        conn.execute("INSERT INTO sources (id, source_type, source_identifier, original_ref_redacted, created_at, updated_at) VALUES (?, 'local_file', 'local-priv', 'local', ?, ?);", (src_id, now, now))
        conn.execute(
            """
            INSERT INTO acquisition_sessions (
                id, source_id, client_id, project_id, source_type, source_ref_redacted,
                capture_topology, status, session_rel_dir, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'obs_capture', 'obs://local', 'same_pc_obs', 'CAPTURING', ?, ?, ?);
            """,
            (sess_id, src_id, c1, p1, f"captures/{sess_id}", now, now),
        )

    managed_file = cfg.resolved_data_dir(tmp_path) / ingested.managed_rel_path
    assert managed_file.is_file()

    with TestClient(app) as client:
        # Diagnostics reflects real uppercase acquisition_sessions states
        diag_cap = client.get("/api/hardening/diagnostics").json()
        assert diag_cap["processing_health"]["active_acquisitions"] == 1

        prev = client.get(f"/api/hardening/clients/{c1}/deletion-preview").json()
        assert prev["blocked_by_active_capture"] is True
        assert prev["associated"]["linked_media_assets"] == 1

        # Requires confirmed=true
        assert client.post(f"/api/hardening/clients/{c1}/delete", json={"confirmed": False}).status_code == 400
        # Blocked while active capture exists
        assert client.post(f"/api/hardening/clients/{c1}/delete", json={"confirmed": True}).status_code == 400

        # Check RECOVERY_REQUIRED telemetry, then complete capture -> deletion succeeds, scrubs PII, preserves source recording file on disk!
        with app.state.db.write_transaction() as conn:
            conn.execute("UPDATE acquisition_sessions SET status = 'RECOVERY_REQUIRED' WHERE id = ?;", (sess_id,))
        assert client.get("/api/hardening/diagnostics").json()["recovery_health"]["recovery_required_sessions"] == 1
        with app.state.db.write_transaction() as conn:
            conn.execute("UPDATE acquisition_sessions SET status = 'COMPLETED' WHERE id = ?;", (sess_id,))
        res = client.post(f"/api/hardening/clients/{c1}/delete", json={"confirmed": True, "delete_api_data": True, "reason": "gdpr_erasure"})
        assert res.status_code == 200
        assert res.json()["source_recordings_preserved"] is True
        assert res.json()["client_pii_scrubbed"] is True
        assert managed_file.is_file()  # Source media NEVER silently deleted!

        with app.state.db.read_connection() as rconn:
            row = rconn.execute("SELECT display_name, contact_person, business_email, phone, status FROM clients WHERE id = ?;", (c1,)).fetchone()
        assert row["status"] == "archived"
        assert "Alice" not in row["display_name"]
        assert row["contact_person"] == "" and row["business_email"] == "" and row["phone"] == ""
        audit = client.get("/api/hardening/deletion-audit").json()["items"]
        assert any(a["scope_type"] == "client" and a["target_id"] == c1 for a in audit)


def test_backup_verify_tamper_collision_proof_and_isolated_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, _yt, _ig, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    backup_root = tmp_path / "backups_out"
    isolated_dir = tmp_path / "restore_isolated"

    with TestClient(app) as client:
        b1 = client.post("/api/hardening/backups/create", json={"dest_dir": str(backup_root), "notes": "Snap 1"})
        b2 = client.post("/api/hardening/backups/create", json={"dest_dir": str(backup_root), "notes": "Snap 2"})
        assert b1.status_code == 201 and b2.status_code == 201
        d1 = Path(b1.json()["bundle_dir"])
        d2 = Path(b2.json()["bundle_dir"])
        assert d1 != d2  # Collision-proof even within the same second!
        assert b1.json()["includes_plaintext_secrets"] is False
        assert "DPAPI" in b1.json()["dpapi_note"]

        # Config snapshot contains zero secret values!
        cfg_text = (d1 / "config_snapshot_no_secrets.json").read_text(encoding="utf-8")
        assert "yt-csec" not in cfg_text and "ig-asec" not in cfg_text

        # Clean verify passes
        v_ok = client.post("/api/hardening/backups/verify", json={"bundle_dir": str(d1)}).json()
        assert v_ok["ok"] is True and v_ok["sha256_match"] is True and v_ok["integrity_ok"] is True

        # Isolated restore refuses confirmed=False and refuses live DB directory overwrite
        assert client.post("/api/hardening/backups/restore-isolated", json={"bundle_dir": str(d1), "isolated_target_dir": str(isolated_dir), "confirmed": False}).status_code == 400
        assert client.post("/api/hardening/backups/restore-isolated", json={"bundle_dir": str(d1), "isolated_target_dir": str(app.state.db.db_path.parent), "confirmed": True}).status_code == 400

        # Valid isolated restore succeeds without touching live DB
        rest = client.post("/api/hardening/backups/restore-isolated", json={"bundle_dir": str(d1), "isolated_target_dir": str(isolated_dir), "confirmed": True})
        assert rest.status_code == 200
        assert rest.json()["post_restore_integrity_ok"] is True
        assert rest.json()["production_db_modified"] is False
        assert (isolated_dir / "autoclipper.sqlite3").is_file()

        # Tampering 1 byte fails verify and blocks restore!
        db_copy = d1 / "autoclipper.sqlite3"
        raw = bytearray(db_copy.read_bytes())
        raw[-1] ^= 0xFF
        db_copy.write_bytes(bytes(raw))
        v_bad = client.post("/api/hardening/backups/verify", json={"bundle_dir": str(d1)}).json()
        assert v_bad["ok"] is False and v_bad["sha256_match"] is False
        assert client.post("/api/hardening/backups/restore-isolated", json={"bundle_dir": str(d1), "isolated_target_dir": str(tmp_path / "r2"), "confirmed": True}).status_code == 400


def test_diagnostics_api_matrix_incremental_scope_and_unique_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, cfg, _yt, _ig, _fyt, _fig = _make_app(tmp_path, monkeypatch)
    assert __version__ == "0.15.0"

    matrix = get_api_compatibility_matrix(cfg)
    assert matrix["meta_instagram"]["configured_version"] == "v22.0"
    assert matrix["meta_instagram"]["configured_available_until"] == "2027-05-20"

    with TestClient(app) as client:
        diag = client.get("/api/hardening/diagnostics")
        assert diag.status_code == 200
        dtext = diag.text
        assert "yt-csec" not in dtext and "ig-asec" not in dtext
        dj = diag.json()
        assert dj["system_health"]["app_version"] == "0.15.0"
        assert dj["system_health"]["schema_version"] == SCHEMA_VERSION == 14

        # Incremental YouTube Analytics scope is opt-in (False by default!)
        s_min = client.post("/api/publishing/oauth/start", json={}).json()
        assert "https://www.googleapis.com/auth/yt-analytics.readonly" not in s_min["scopes"]
        s_an = client.post("/api/publishing/oauth/start", json={"include_analytics_scope": True}).json()
        assert "https://www.googleapis.com/auth/yt-analytics.readonly" in s_an["scopes"]

    keys = [(mth, r.path) for r in app.routes if getattr(r, "path", "").startswith("/api/") for mth in getattr(r, "methods", set()) if mth not in {"HEAD", "OPTIONS"}]
    assert len(keys) == len(set(keys))
