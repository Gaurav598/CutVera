"""Comprehensive automated & security tests for OBS acquisition workflows (existing + live + AI handoff)."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import load_config

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            b = fh.read(262_144)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _make_mkv(ffmpeg: str, out_path: Path, duration_sec: float = 1.2) -> None:
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c=navy:s=320x240:r=30:d={duration_sec}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_sec}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "1",
        str(out_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, shell=False, creationflags=_CREATE_NO_WINDOW)
    assert res.returncode == 0, res.stderr
    # Age file slightly so it clears stability window deterministically.
    old_t = out_path.stat().st_mtime - 10.0
    os.utime(out_path, (old_t, old_t))


def _client_and_csrf(tmp_path: Path) -> tuple[TestClient, Any, dict[str, str]]:
    cfg = load_config()
    cfg.paths.data_dir = "data"
    cfg.acquisition.obs_allow_control = False
    app = create_app(cfg, base_dir=tmp_path, allow_testserver=True, setup_logging=False)
    tc = TestClient(app)
    csrf = tc.get("/api/csrf-token").json()["csrf_token"]
    return tc, app, {"X-CutVera-CSRF": csrf}


def test_obs_workflow_empty_scan_and_zero_dup_routes(tmp_path: Path) -> None:
    tc, app, headers = _client_and_csrf(tmp_path)
    with tc:
        keys = [
            (m, r.path)
            for r in app.routes
            if hasattr(r, "methods") and hasattr(r, "path") and r.path.startswith("/api/")
            for m in r.methods
            if m not in {"HEAD", "OPTIONS"}
        ]
        assert len(keys) == len(set(keys))

        empty_dir = tmp_path / "empty_obs"
        empty_dir.mkdir()
        res = tc.post("/api/acquisition/obs/scan-existing", json={"recording_dir": str(empty_dir)}, headers=headers)
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["finalized_count"] == 0
        assert body["items"] == []

        miss = tc.post("/api/acquisition/obs/scan-existing", json={"recording_dir": str(tmp_path / "nope")}, headers=headers)
        assert miss.status_code == 200
        assert miss.json()["ok"] is False


@pytest.mark.media
def test_obs_existing_recording_full_workflow_and_security(tmp_path: Path) -> None:
    tc, app, headers = _client_and_csrf(tmp_path)
    ff = app.state.config.ffmpeg.ffmpeg_path
    rec_dir = tmp_path / "obs_recs"
    rec_dir.mkdir()
    seg1 = rec_dir / "2026-12-29_01.mkv"
    seg2 = rec_dir / "2026-12-29_02.mkv"
    active_part = rec_dir / "2026-12-29_03.mkv.part"
    corrupt = rec_dir / "2026-12-29_corrupt.mkv"
    _make_mkv(ff, seg1, 1.2)
    _make_mkv(ff, seg2, 1.2)
    active_part.write_bytes(b"writing...")
    corrupt.write_bytes(b"not a valid matroska file")
    os.utime(corrupt, (corrupt.stat().st_mtime - 10.0, corrupt.stat().st_mtime - 10.0))

    sha1_before = _sha256(seg1)
    sha2_before = _sha256(seg2)

    with tc:
        # 1. Create client + project (isolation & provenance)
        c_res = tc.post("/api/clients", json={"display_name": "OBS Test Client"}, headers=headers)
        assert c_res.status_code == 201
        cid = c_res.json()["id"]
        p_res = tc.post("/api/projects", json={"client_id": cid, "name": "OBS Test Project"}, headers=headers)
        assert p_res.status_code == 201
        pid = p_res.json()["id"]

        # 2. Save OBS profile (monitoring-only default)
        prof_res = tc.post(
            "/api/acquisition/obs/profiles",
            json={"name": "Studio OBS", "host": "127.0.0.1", "port": 4455, "recording_dir": str(rec_dir)},
            headers=headers,
        )
        assert prof_res.status_code == 201
        prof_id = prof_res.json()["id"]

        # 3. Scan existing recordings -> 2 finalized, .part excluded, corrupt rejected
        scan = tc.post("/api/acquisition/obs/scan-existing", json={"obs_profile_id": prof_id}, headers=headers).json()
        assert scan["ok"] is True
        assert scan["finalized_count"] == 2
        assert scan["compatible_for_concat"] is True
        by_name = {i["filename"]: i for i in scan["items"]}
        assert by_name[seg1.name]["classification"] == "finalized_candidate"
        assert by_name[seg2.name]["classification"] == "finalized_candidate"
        assert by_name[active_part.name]["classification"] == "active_or_unsettled"
        assert by_name[corrupt.name]["classification"] == "invalid"

        # 4. Reject ingest without authorization acknowledgement
        bad_auth = tc.post(
            "/api/acquisition/obs/ingest-existing",
            json={"obs_profile_id": prof_id, "authorization_acknowledged": False},
            headers=headers,
        )
        assert bad_auth.status_code == 400

        # 5. Reject unattended AI handoff without explicit confirmation
        bad_ai = tc.post(
            "/api/acquisition/obs/ingest-existing",
            json={
                "obs_profile_id": prof_id,
                "authorization_acknowledged": True,
                "authorization_basis": "creator_owned_recording",
                "auto_consolidate": True,
                "enqueue_pipeline_on_complete": True,
                "unattended_policy_confirmed": False,
            },
            headers=headers,
        )
        assert bad_ai.status_code == 400

        # 6. Full authorized ingest + lossless consolidation (originals untouched!)
        ing = tc.post(
            "/api/acquisition/obs/ingest-existing",
            json={
                "obs_profile_id": prof_id,
                "client_id": cid,
                "project_id": pid,
                "authorization_acknowledged": True,
                "authorization_basis": "creator_owned_recording",
                "authorization_note": "Operator test batch",
                "auto_consolidate": True,
            },
            headers=headers,
        )
        assert ing.status_code == 201, ing.text
        body = ing.json()
        sid = body["session"]["id"]
        assert body["imported_count"] == 2
        assert body["consolidation"]["ok"] is True
        assert body["consolidation"]["method"] == "ffconcat_copy_remux"
        media_id = body["consolidation"]["media_asset_id"]
        assert media_id
        assert body["session"]["client_id"] == cid
        assert body["session"]["project_id"] == pid

        # Original OBS files strictly untouched (existence + exact SHA-256)
        assert _sha256(seg1) == sha1_before
        assert _sha256(seg2) == sha2_before

        # Manifest continuity & authorization audit recorded
        manifest = tc.get(f"/api/acquisition/sessions/{sid}/manifest").json()
        assert manifest["totals"]["segment_count"] == 2
        with app.state.db.read_connection() as conn:
            auth_cnt = conn.execute("SELECT COUNT(*) FROM source_authorization_audit WHERE session_id = ?;", (sid,)).fetchone()[0]
        assert auth_cnt == 1

        # 7. Duplicate scan prevention: both MKVs now classified already_imported
        scan2 = tc.post("/api/acquisition/obs/scan-existing", json={"obs_profile_id": prof_id}, headers=headers).json()
        assert scan2["finalized_count"] == 0
        assert scan2["already_imported_count"] == 2

        # 8. AI handoff requires explicit confirmation
        no_conf = tc.post(f"/api/acquisition/sessions/{sid}/process-ai", json={"confirmed": False}, headers=headers)
        assert no_conf.status_code == 400

        # 9. Stub orchestrator to verify exact Phase 7 handoff contract
        called: list[dict[str, Any]] = []

        class _FakeOrch:
            def create_media_run(self, **kw: Any) -> dict[str, Any]:
                called.append({"create": kw})
                return {"id": "11111111-1111-1111-1111-111111111111", "status": "queued"}

            def execute_run(self, run_id: str, render_selected: bool = False) -> dict[str, Any]:
                called.append({"exec": run_id, "render_selected": render_selected})
                return {"id": run_id, "status": "completed"}

        app.state.pipeline_orchestrator = _FakeOrch()
        ai_ok = tc.post(
            f"/api/acquisition/sessions/{sid}/process-ai",
            json={"project_id": pid, "confirmed": True, "run_async": False},
            headers=headers,
        )
        assert ai_ok.status_code == 202
        assert called[0]["create"]["media_asset_id"] == media_id
        assert called[0]["create"]["project_id"] == pid
        assert called[1]["render_selected"] is False  # Human clip approval never bypassed!

        # 10. Unauthorized OBS recording control rejected by monitoring-only default
        ctrl_res = tc.post(
            "/api/acquisition/obs/start",
            json={
                "obs_profile_id": prof_id,
                "authorization_acknowledged": True,
                "authorization_basis": "creator_owned_recording",
                "start_obs_recording": True,
            },
            headers=headers,
        )
        assert ctrl_res.status_code == 202
        import time
        time.sleep(0.3)
        sess_ctrl = tc.get(f"/api/acquisition/sessions/{ctrl_res.json()['id']}").json()
        assert sess_ctrl["status"] == "FAILED"
        assert sess_ctrl["error_code"] == "obs_control_disabled"
