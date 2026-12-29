"""Phase 13.1 regression tests: .env loading, OBS_PASSWORD fallback, RFC 6455 opcode 0x01 & redaction."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import threading
from pathlib import Path

from app.acquisition.obs_adapter import ObsStudioAdapter, _read_obs_password_env, probe_obs_environment
from app.acquisition.obs_ws import WS_GUID, ObsWebSocketClient
from app.acquisition.repository import AcquisitionRepository
from app.config import load_local_env
from app.logging_setup import redact_text
from app.services.resources import DiskSpaceGuard
from app.storage.database import Database


def test_load_local_env_safe_no_override(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\ufeff# comment\n"
        "AC_TEST_PASSWORD='alpha_secret_123'\n"
        'AC_TEST_KEY_TWO="beta_val"\n'
        "AC_TEST_EXISTING=from_file\n"
        "BAD-KEY=ignored\n"
        "NO_EQUALS_LINE\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("AC_TEST_PASSWORD", raising=False)
    monkeypatch.delenv("AC_TEST_KEY_TWO", raising=False)
    monkeypatch.setenv("AC_TEST_EXISTING", "from_os")

    keys = load_local_env(env_file, override=False)
    assert "AC_TEST_PASSWORD" in keys
    assert "AC_TEST_KEY_TWO" in keys
    assert "AC_TEST_EXISTING" not in keys
    assert os.environ["AC_TEST_PASSWORD"] == "alpha_secret_123"
    assert os.environ["AC_TEST_KEY_TWO"] == "beta_val"
    assert os.environ["AC_TEST_EXISTING"] == "from_os"
    # Redaction automatically masks loaded secret names
    assert "alpha_secret_123" not in redact_text("err=alpha_secret_123")


def test_obs_password_env_fallback_and_never_exposed(monkeypatch) -> None:
    monkeypatch.delenv("OBS_WEBSOCKET_PASSWORD", raising=False)
    monkeypatch.setenv("OBS_PASSWORD", "supersecret_legacy_pw")
    val, key = _read_obs_password_env("OBS_WEBSOCKET_PASSWORD")
    assert val == "supersecret_legacy_pw"
    assert key == "OBS_PASSWORD"

    # Canonical OBS_WEBSOCKET_PASSWORD wins if both are set.
    monkeypatch.setenv("OBS_WEBSOCKET_PASSWORD", "canonical_pw_999")
    val2, key2 = _read_obs_password_env("OBS_WEBSOCKET_PASSWORD")
    assert val2 == "canonical_pw_999"
    assert key2 == "OBS_WEBSOCKET_PASSWORD"

    probe = probe_obs_environment(default_port=4455, password_env="OBS_WEBSOCKET_PASSWORD")
    assert probe["env_password_set"] is True
    assert "canonical_pw_999" not in json.dumps(probe)
    assert "supersecret_legacy_pw" not in json.dumps(probe)


def test_obs_ws_sends_rfc6455_text_frame_opcode_0x01() -> None:
    """Regression test: real OBS 33.0.3 (WebSocket++/0.8.2) rejects opcode 6 with close code 1002."""
    captured_opcodes: list[int] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)

    def _send_server_json(conn: socket.socket, obj: dict) -> None:
        raw = json.dumps(obj).encode("utf-8")
        hdr = bytearray([0x81])
        if len(raw) < 126:
            hdr.append(len(raw))
        else:
            hdr.append(126)
            hdr.extend(struct.pack("!H", len(raw)))
        conn.sendall(bytes(hdr) + raw)

    def _recv_client_frame(conn: socket.socket) -> tuple[int, bytes]:
        b0, b1 = conn.recv(2)
        op = b0 & 0x0F
        ln = b1 & 0x7F
        if ln == 126:
            ln = struct.unpack("!H", conn.recv(2))[0]
        mask = conn.recv(4)
        buf = bytearray()
        while len(buf) < ln:
            buf.extend(conn.recv(ln - len(buf)))
        return op, bytes(b ^ mask[i & 3] for i, b in enumerate(buf))

    def _serve() -> None:
        conn, _ = srv.accept()
        try:
            req = conn.recv(4096).decode("latin-1")
            ws_key = ""
            for line in req.splitlines():
                if line.lower().startswith("sec-websocket-key:"):
                    ws_key = line.split(":", 1)[1].strip()
            acc = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
            conn.sendall(
                f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n".encode("ascii")
            )
            _send_server_json(conn, {"op": 0, "d": {"obsWebSocketVersion": "5.7.6", "rpcVersion": 1}})
            op_ident, _ = _recv_client_frame(conn)
            captured_opcodes.append(op_ident)
            _send_server_json(conn, {"op": 2, "d": {"negotiatedRpcVersion": 1}})
            op_req, payload = _recv_client_frame(conn)
            captured_opcodes.append(op_req)
            req_j = json.loads(payload.decode("utf-8"))
            _send_server_json(
                conn,
                {
                    "op": 7,
                    "d": {
                        "requestType": "GetVersion",
                        "requestId": req_j["d"]["requestId"],
                        "requestStatus": {"result": True, "code": 100},
                        "responseData": {
                            "obsVersion": "33.0.3",
                            "obsWebSocketVersion": "5.7.6",
                            "rpcVersion": 1,
                            "platform": "windows",
                            "availableRequests": ["SplitRecordFile"],
                        },
                    },
                },
            )
        finally:
            conn.close()
            srv.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()

    with ObsWebSocketClient("127.0.0.1", port, timeout_sec=3.0) as ws:
        caps = ws.get_version()
    t.join(timeout=3.0)

    assert caps.obs_version == "33.0.3"
    assert caps.supports_split_record_file is True
    assert captured_opcodes == [0x01, 0x01]


def test_obs_adapter_ignores_unstable_file_until_settled(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.sqlite3")
    db.initialize()
    repo = AcquisitionRepository(db)
    src = repo.create_source(source_type="obs_capture", source_identifier="127.0.0.1:4455", original_ref="ws://127.0.0.1:4455")
    sid = "sess-p13-1"
    repo.create_session(
        session_id=sid, source_id=src["id"], source_type="obs_capture", source_ref="ws://127.0.0.1:4455",
        capture_topology="same_pc_obs", session_rel_dir=f"captures/{sid}", segment_duration_sec=300, status="CAPTURING",
    )
    watch = tmp_path / "obs_watch"
    watch.mkdir()
    active_file = watch / "2026-12-29_test.mkv"
    active_file.write_bytes(b"a" * 1024)

    adapter = ObsStudioAdapter(
        acq_repo=repo,
        data_dir=tmp_path,
        captures_dir=tmp_path / "captures",
        ffprobe_path="",
        disk_guard=DiskSpaceGuard(tmp_path, warn_gb=0.05, fail_gb=0.01),
        stability_checks=2,
        emergency_reserve_gb=0.01,
    )
    stab: dict[str, tuple[int, float, int]] = {}
    done: set[str] = set()
    # First check sees file for first time -> MUST NOT import yet!
    assert adapter.scan_and_import_directory_once(session_id=sid, recording_dir=watch, stability_state=stab, imported_src_names=done) == []
    # File grows (still actively written!) -> MUST NOT import yet!
    active_file.write_bytes(b"a" * 2048)
    assert adapter.scan_and_import_directory_once(session_id=sid, recording_dir=watch, stability_state=stab, imported_src_names=done) == []
    # Unchanged on next check -> NOW finalized & imported safely!
    imp = adapter.scan_and_import_directory_once(session_id=sid, recording_dir=watch, stability_state=stab, imported_src_names=done)
    assert len(imp) == 1
    assert imp[0]["status"] == "finalized"
    assert imp[0]["size_bytes"] == 2048
    assert active_file.is_file()  # original OBS file untouched!
