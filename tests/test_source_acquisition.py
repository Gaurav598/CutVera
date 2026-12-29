"""Phase 8 tests: adapters, YouTube compliance, HTTP Range/ETag, HLS, OBS WS v5 mock, SSRF, consolidation, 8h synthetic manifest."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.acquisition.consolidation import check_segments_concat_compatible, consolidate_session_to_media
from app.acquisition.hls_dash_adapter import HlsDashAdapter, inspect_dash_manifest, parse_hls_playlist
from app.acquisition.http_adapter import DirectHttpMediaAdapter
from app.acquisition.lan_ingest_adapter import check_ffmpeg_supports_srt, validate_srt_bind_host
from app.acquisition.obs_adapter import ObsStudioAdapter
from app.acquisition.obs_ws import ObsWebSocketClient, ObsWebSocketError, WS_GUID, compute_obs_auth
from app.acquisition.repository import AcquisitionRepository
from app.acquisition.schemas import AcquisitionState, AuthorizationBasis, SegmentStatus, SourceType, YouTubeSourceState
from app.acquisition.url_security import (
    UnsafeRemoteURLError,
    redact_url_tokens,
    revalidate_redirect_url,
    sanitize_filename,
    validate_obs_endpoint,
    validate_remote_url,
)
from app.acquisition.youtube_adapter import (
    YouTubeReferenceAdapter,
    classify_youtube_api_item,
    parse_youtube_video_id,
)
from app.api.main import create_app
from app.config import AppConfig, ensure_runtime_dirs
from app.logging_setup import redact_text
from app.services.media_ingest import MediaIngestService
from app.services.resources import DiskSpaceGuard, ResourceManager
from app.storage.cache import AnalysisCache
from app.storage.database import Database
from app.storage.retention import RetentionManager


def _make_mp4(path: Path, ffmpeg_path: str, duration_sec: float = 1.5, freq: int = 440) -> bytes:
    subprocess.run(
        [
            ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=30:duration={duration_sec}",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={duration_sec}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(path),
        ],
        check=True, timeout=30,
    )
    return path.read_bytes()


def _start_http_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, int]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


# ==============================================================================
# A. YouTube Compliance & Metadata Tests
# ==============================================================================
def test_youtube_url_parsing_and_missing_key(initialized_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    repo = AcquisitionRepository(initialized_db)
    yt = YouTubeReferenceAdapter(acq_repo=repo)

    for url in [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ?t=42",
        "https://youtube.com/live/dQw4w9WgXcQ",
        "https://m.youtube.com/shorts/dQw4w9WgXcQ",
    ]:
        vid, _ = parse_youtube_video_id(url)
        assert vid == "dQw4w9WgXcQ"
        val = yt.validate_source(url)
        assert val.valid is True
        assert val.acquirable is False  # Reference only!

    assert parse_youtube_video_id("https://example.com/watch?v=dQw4w9WgXcQ")[0] is None
    assert parse_youtube_video_id("https://www.youtube.com/watch")[0] is None
    assert parse_youtube_video_id("file:///C:/video.mp4")[0] is None

    insp = yt.inspect_source("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert insp.availability_state == YouTubeSourceState.METADATA_UNAVAILABLE.value
    assert insp.acquirable is False
    assert "does not guarantee an officially supported media acquisition path" in insp.explanation


def test_youtube_api_state_classification_and_mock_responses(initialized_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    # Live, upcoming, ended (archive unknown!), not currently live, missing item.
    assert classify_youtube_api_item({"snippet": {"liveBroadcastContent": "live"}, "liveStreamingDetails": {"actualStartTime": "2026-12-28T00:00:00Z"}})[0] == YouTubeSourceState.LIVE_NOW
    assert classify_youtube_api_item({"snippet": {"liveBroadcastContent": "upcoming"}, "liveStreamingDetails": {"scheduledStartTime": "2026-12-29T00:00:00Z"}})[0] == YouTubeSourceState.UPCOMING
    ended_state, ended_meta = classify_youtube_api_item({"snippet": {"liveBroadcastContent": "none"}, "liveStreamingDetails": {"actualStartTime": "2026-12-28T00:00:00Z", "actualEndTime": "2026-12-28T02:00:00Z"}})
    assert ended_state == YouTubeSourceState.ENDED_ARCHIVE_STATUS_UNKNOWN
    assert ended_meta["archive_download_status"] == "UNKNOWN_NOT_OFFICIAL_DOWNLOAD_API"
    assert classify_youtube_api_item({"snippet": {"liveBroadcastContent": "none"}})[0] == YouTubeSourceState.NOT_CURRENTLY_LIVE
    assert classify_youtube_api_item(None)[0] == YouTubeSourceState.UNAVAILABLE

    monkeypatch.setenv("YOUTUBE_API_KEY", "AIzaFakeTestKey1234567890123456")
    repo = AcquisitionRepository(initialized_db)

    def _mock_403(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Forbidden private")

    yt_priv = YouTubeReferenceAdapter(acq_repo=repo, http_client=httpx.Client(transport=httpx.MockTransport(_mock_403)))
    assert yt_priv.inspect_source("https://youtu.be/dQw4w9WgXcQ").availability_state == YouTubeSourceState.PRIVATE_OR_AUTH_REQUIRED.value

    def _mock_quota(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="quotaExceeded")

    yt_q = YouTubeReferenceAdapter(acq_repo=repo, http_client=httpx.Client(transport=httpx.MockTransport(_mock_quota)))
    assert yt_q.inspect_source("https://youtu.be/dQw4w9WgXcQ").availability_state == YouTubeSourceState.METADATA_UNAVAILABLE.value


# ==============================================================================
# B. HTTP Progressive Acquisition Tests (Real Local HTTP Test Server)
# ==============================================================================
def test_http_normal_range_resume_etag_change_416_403_and_bad_mime(
    initialized_db: Database, tmp_path: Path, real_ffmpeg_paths: tuple[str, str]
) -> None:
    ff, fp = real_ffmpeg_paths
    mp4_bytes = _make_mp4(tmp_path / "src.mp4", ff, duration_sec=1.2)
    data_dir = tmp_path / "data"
    cap_dir = data_dir / "captures"
    cap_dir.mkdir(parents=True)
    repo = AcquisitionRepository(initialized_db)
    dg = DiskSpaceGuard(data_dir, warn_gb=0.01, fail_gb=0.001)

    state: dict[str, Any] = {"etag": '"v1"', "interrupt_once": False, "range_enabled": True}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a: Any) -> None:
            pass

        def do_HEAD(self) -> None:
            if self.path.startswith("/video.mp4"):
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(mp4_bytes)))
                self.send_header("ETag", state["etag"])
                if state["range_enabled"]:
                    self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
            elif self.path.startswith("/page.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

        def do_GET(self) -> None:
            if self.path.startswith("/expired"):
                self.send_response(403)
                self.end_headers()
                return
            if self.path.startswith("/page.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<html>not video</html>")
                return
            if self.path.startswith("/badlen"):
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(mp4_bytes) + 5000))
                self.end_headers()
                self.wfile.write(mp4_bytes[:1024])
                return
            rng = self.headers.get("Range")
            if rng and state["range_enabled"] and rng.startswith("bytes="):
                start = int(rng.split("=", 1)[1].split("-", 1)[0])
                if start >= len(mp4_bytes):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(mp4_bytes)}")
                    self.end_headers()
                    return
                chunk = mp4_bytes[start:]
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("ETag", state["etag"])
                self.send_header("Content-Range", f"bytes {start}-{len(mp4_bytes)-1}/{len(mp4_bytes)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("ETag", state["etag"])
            self.send_header("Content-Length", str(len(mp4_bytes)))
            self.end_headers()
            if state["interrupt_once"]:
                state["interrupt_once"] = False
                self.wfile.write(mp4_bytes[: max(100, len(mp4_bytes) // 3)])
                return
            self.wfile.write(mp4_bytes)

    srv, port = _start_http_server(Handler)
    try:
        adapter = DirectHttpMediaAdapter(
            acq_repo=repo, data_dir=data_dir, captures_dir=cap_dir, ffprobe_path=fp, disk_guard=dg,
            max_retries=2, retry_base_delay_sec=0.05, retry_max_delay_sec=0.1,
            _allow_loopback_for_tests=True,
        )
        base = f"http://127.0.0.1:{port}"

        def _mk_sess(url: str) -> dict[str, Any]:
            sid = str(uuid.uuid4())
            src = repo.create_source(source_type="direct_http", source_identifier="t", original_ref=url, authorization_basis="licensed_media")
            return repo.create_session(session_id=sid, source_id=src["id"], source_type="direct_http", source_ref=url, capture_topology="direct_url", session_rel_dir=f"captures/{sid}")

        # 1. Normal download + signed URL token redacted from DB.
        signed_url = f"{base}/video.mp4?token=SUPERSECRET999"
        s1 = _mk_sess(signed_url)
        assert "SUPERSECRET999" not in s1["source_ref_redacted"]
        r1 = adapter.start_acquisition(s1, source_ref=signed_url)
        assert r1["status"] == AcquisitionState.COMPLETED.value
        assert r1["total_segments"] == 1
        assert r1["segments"][0]["sha256"] == hashlib.sha256(mp4_bytes).hexdigest()

        # 2. Interrupted download resumes safely via matching ETag & HTTP 206!
        state["interrupt_once"] = True
        s2 = _mk_sess(f"{base}/video.mp4")
        r2 = adapter.start_acquisition(s2, source_ref=f"{base}/video.mp4")
        assert r2["status"] == AcquisitionState.COMPLETED.value
        assert r2["segments"][0]["sha256"] == hashlib.sha256(mp4_bytes).hexdigest()

        # 3. Changed ETag restarts cleanly instead of blindly appending corrupt bytes!
        s3 = _mk_sess(f"{base}/video.mp4")
        sess3_dir = data_dir / s3["session_rel_dir"]
        sess3_dir.mkdir(parents=True)
        (sess3_dir / "segment_000001.mp4.part").write_bytes(b"OLD_BYTES_" * 50)
        repo.update_session(s3["id"], recovery={"etag": '"old-etag"', "content_length": len(mp4_bytes)})
        state["etag"] = '"new-etag"'
        r3 = adapter.start_acquisition(repo.get_session(s3["id"]), source_ref=f"{base}/video.mp4")
        assert r3["status"] == AcquisitionState.COMPLETED.value
        assert r3["segments"][0]["sha256"] == hashlib.sha256(mp4_bytes).hexdigest()

        # 4. HTTP 416 stale .part discarded & restarted cleanly.
        s4 = _mk_sess(f"{base}/video.mp4")
        sess4_dir = data_dir / s4["session_rel_dir"]
        sess4_dir.mkdir(parents=True)
        (sess4_dir / "segment_000001.mp4.part").write_bytes(b"X" * (len(mp4_bytes) + 500))
        repo.update_session(s4["id"], recovery={"etag": state["etag"]})
        r4 = adapter.start_acquisition(repo.get_session(s4["id"]), source_ref=f"{base}/video.mp4")
        assert r4["status"] == AcquisitionState.COMPLETED.value

        # 5. Expired signed URL (403), bad MIME (text/html), wrong Content-Length.
        assert adapter.start_acquisition(_mk_sess(f"{base}/expired"), source_ref=f"{base}/expired")["error_code"] == "expired_or_unauthorized"
        assert adapter.check_availability(f"{base}/page.html").availability_state == AcquisitionState.UNSUPPORTED.value
        r_bad = adapter.start_acquisition(_mk_sess(f"{base}/badlen"), source_ref=f"{base}/badlen")
        assert r_bad["status"] in {AcquisitionState.FAILED.value, AcquisitionState.RECOVERY_REQUIRED.value}
    finally:
        srv.shutdown()


# ==============================================================================
# C. HLS / DASH Tests
# ==============================================================================
def test_hls_parsing_encryption_rejection_and_live_sequence_gaps(initialized_db: Database, tmp_path: Path, real_ffmpeg_paths: tuple[str, str]) -> None:
    _ff, fp = real_ffmpeg_paths
    enc = parse_hls_playlist("#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"key\"\n#EXTINF:4.0,\na.ts\n#EXT-X-ENDLIST\n", "https://cdn.example.com/live/p.m3u8")
    assert enc.encrypted is True and enc.encryption_method == "AES-128"
    assert inspect_dash_manifest('<MPD><Period><AdaptationSet><ContentProtection schemeIdUri="urn:uuid:edef8ba9"/></AdaptationSet></Period></MPD>')["encrypted"] is True

    data_dir = tmp_path / "data"
    cap_dir = data_dir / "captures"
    cap_dir.mkdir(parents=True)
    repo = AcquisitionRepository(initialized_db)
    dg = DiskSpaceGuard(data_dir, warn_gb=0.01, fail_gb=0.001)

    poll_counter = {"n": 0}
    seg_bytes = {
        "seg0.ts": b"TS_SEG_ZERO_BYTES_000",
        "seg1.ts": b"TS_SEG_ONE_BYTES_1111",
        "seg3.ts": b"TS_SEG_THREE_BYTES_33",
    }

    class HlsHandler(BaseHTTPRequestHandler):
        def log_message(self, *_a: Any) -> None:
            pass

        def do_GET(self) -> None:
            if self.path == "/enc.m3u8":
                self.send_response(200); self.end_headers()
                self.wfile.write(b'#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k"\n#EXTINF:2.0,\na.ts\n')
                return
            if self.path == "/live.m3u8":
                poll_counter["n"] += 1
                self.send_response(200); self.end_headers()
                if poll_counter["n"] == 1:
                    self.wfile.write(b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:10\n#EXTINF:2.0,\nseg0.ts\n#EXTINF:2.0,\nseg1.ts\n")
                else:
                    # Sequence skips 12 (missing segment!) and adds discontinuity + ENDLIST!
                    self.wfile.write(b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:13\n#EXT-X-DISCONTINUITY\n#EXTINF:2.0,\nseg3.ts\n#EXT-X-ENDLIST\n")
                return
            key = self.path.lstrip("/")
            if key in seg_bytes:
                self.send_response(200); self.end_headers()
                self.wfile.write(seg_bytes[key])
                return
            self.send_response(404); self.end_headers()

    srv, port = _start_http_server(HlsHandler)
    try:
        adapter = HlsDashAdapter(
            acq_repo=repo, data_dir=data_dir, captures_dir=cap_dir, ffprobe_path=fp, disk_guard=dg,
            poll_interval_sec=0.2, _allow_loopback_for_tests=True,
        )
        assert adapter.inspect_source(f"http://127.0.0.1:{port}/enc.m3u8").acquirable is False

        sid = str(uuid.uuid4())
        src = repo.create_source(source_type="hls", source_identifier="live", original_ref=f"http://127.0.0.1:{port}/live.m3u8", authorization_basis="licensed_media")
        sess = repo.create_session(session_id=sid, source_id=src["id"], source_type="hls", source_ref=f"http://127.0.0.1:{port}/live.m3u8", capture_topology="direct_url", session_rel_dir=f"captures/{sid}")
        res = adapter.start_acquisition(sess, source_ref=f"http://127.0.0.1:{port}/live.m3u8", max_duration_sec=5)
        assert res["status"] == AcquisitionState.PARTIAL.value
        assert res["total_segments"] == 3
        assert any(s["discontinuity"] for s in res["segments"])
        assert any(e["event_type"] == "missing_hls_segments" for e in res["events"])
    finally:
        srv.shutdown()


# ==============================================================================
# D. OBS WebSocket v5 Mock & Recording Directory Monitor Tests
# ==============================================================================
def _start_mock_obs_server(*, password: str = "obsSecret42", ws_version: str = "5.5.2", rpc_version: int = 1) -> tuple[socket.socket, int, list[str]]:
    seen_reqs: list[str] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]

    def _ws_recv(conn: socket.socket) -> dict[str, Any] | None:
        hdr = conn.recv(2)
        if len(hdr) < 2:
            return None
        op = hdr[0] & 0x0F
        masked = bool(hdr[1] & 0x80)
        ln = hdr[1] & 0x7F
        if ln == 126:
            ln = struct.unpack("!H", conn.recv(2))[0]
        mask = conn.recv(4) if masked else b""
        buf = bytearray()
        while len(buf) < ln:
            ch = conn.recv(ln - len(buf))
            if not ch:
                return None
            buf.extend(ch)
        if masked:
            buf = bytearray(b ^ mask[i & 3] for i, b in enumerate(buf))
        if op == 0x08:
            return None
        return json.loads(buf.decode("utf-8"))

    def _ws_send(conn: socket.socket, obj: dict[str, Any]) -> None:
        data = json.dumps(obj).encode("utf-8")
        out = bytearray([0x81])
        if len(data) < 126:
            out.append(len(data))
        else:
            out.append(126); out.extend(struct.pack("!H", len(data)))
        conn.sendall(bytes(out) + data)

    def _accept_loop() -> None:
        srv.settimeout(0.5)
        while True:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                req = b""
                while b"\r\n\r\n" not in req:
                    req += conn.recv(1024)
                key = ""
                for line in req.decode("latin-1").splitlines():
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
                conn.sendall((f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode("ascii"))
                salt, challenge = "salt123", "chal456"
                _ws_send(conn, {"op": 0, "d": {"rpcVersion": rpc_version, "authentication": {"salt": salt, "challenge": challenge}}})
                ident = _ws_recv(conn)
                if not ident or ident.get("op") != 1:
                    conn.close(); continue
                expected = compute_obs_auth(password, salt, challenge)
                if ident["d"].get("authentication") != expected:
                    conn.sendall(bytes([0x88, 0x02]) + struct.pack("!H", 4009))
                    conn.close(); continue
                _ws_send(conn, {"op": 2, "d": {"negotiatedRpcVersion": rpc_version}})
                while True:
                    msg = _ws_recv(conn)
                    if not msg:
                        break
                    rtype = msg["d"]["requestType"]
                    rid = msg["d"]["requestId"]
                    seen_reqs.append(rtype)
                    if rtype == "GetVersion":
                        data = {"obsVersion": "31.0.0", "obsWebSocketVersion": ws_version, "rpcVersion": rpc_version, "platform": "windows", "availableRequests": ["GetVersion", "GetRecordStatus", "GetStreamStatus"]}
                    elif rtype == "GetRecordStatus":
                        data = {"outputActive": True, "outputPaused": False, "outputDuration": 12000, "outputBytes": 500000}
                    elif rtype == "GetStreamStatus":
                        data = {"outputActive": True, "outputDuration": 60000}
                    else:
                        data = {}
                    _ws_send(conn, {"op": 7, "d": {"requestType": rtype, "requestId": rid, "requestStatus": {"result": True, "code": 100}, "responseData": data}})
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    threading.Thread(target=_accept_loop, daemon=True).start()
    return srv, port, seen_reqs


def test_obs_ws_auth_capabilities_and_directory_monitor(initialized_db: Database, tmp_path: Path, real_ffmpeg_paths: tuple[str, str]) -> None:
    ff, fp = real_ffmpeg_paths
    srv_new, port_new, _ = _start_mock_obs_server(ws_version="5.5.2")
    srv_old, port_old, _ = _start_mock_obs_server(ws_version="5.4.0")
    srv_bad, port_bad, _ = _start_mock_obs_server(rpc_version=0)
    try:
        # 1. Valid auth & SplitRecordFile gated >= 5.5.0
        with ObsWebSocketClient("127.0.0.1", port_new, password="obsSecret42") as ws:
            caps = ws.get_version()
            assert caps.supports_split_record_file is True
            assert ws.get_record_status()["outputActive"] is True
            assert ws.get_stream_status()["outputActive"] is True

        with ObsWebSocketClient("127.0.0.1", port_old, password="obsSecret42") as ws:
            assert ws.get_version().supports_split_record_file is False

        # 2. Failed auth & unsupported RPC
        with pytest.raises(ObsWebSocketError) as exc_auth:
            with ObsWebSocketClient("127.0.0.1", port_new, password="wrong"):
                pass
        assert exc_auth.value.code == "obs_auth_failed"

        with pytest.raises(ObsWebSocketError) as exc_rpc:
            with ObsWebSocketClient("127.0.0.1", port_bad, password="obsSecret42"):
                pass
        assert exc_rpc.value.code == "obs_unsupported_protocol"

        # 3. Recording-directory monitor ignores unstable file until stabilized!
        data_dir = tmp_path / "data"
        cap_dir = data_dir / "captures"
        rec_dir = tmp_path / "obs_recs"
        cap_dir.mkdir(parents=True); rec_dir.mkdir(parents=True)
        repo = AcquisitionRepository(initialized_db)
        obs = ObsStudioAdapter(
            acq_repo=repo, data_dir=data_dir, captures_dir=cap_dir, ffprobe_path=fp,
            disk_guard=DiskSpaceGuard(data_dir, warn_gb=0.01, fail_gb=0.001), stability_checks=2,
        )
        sid = str(uuid.uuid4())
        src = repo.create_source(source_type="obs_capture", source_identifier="obs", original_ref=f"ws://127.0.0.1:{port_new}", authorization_basis="creator_owned_recording")
        repo.create_session(session_id=sid, source_id=src["id"], source_type="obs_capture", source_ref=f"ws://127.0.0.1:{port_new}", capture_topology="same_pc_obs", session_rel_dir=f"captures/{sid}")

        rec_file = rec_dir / "2026-12-28_clip.mkv"
        _make_mp4(rec_file, ff, duration_sec=1.0)
        stability: dict[str, tuple[int, float, int]] = {}
        seen: set[str] = set()
        assert obs.scan_and_import_directory_once(session_id=sid, recording_dir=rec_dir, stability_state=stability, imported_src_names=seen) == []
        imported = obs.scan_and_import_directory_once(session_id=sid, recording_dir=rec_dir, stability_state=stability, imported_src_names=seen)
        assert len(imported) == 1
        assert imported[0]["status"] == SegmentStatus.FINALIZED.value
        assert imported[0]["probe_status"] == "valid"
        # Re-scanning is idempotent (no duplicate).
        assert obs.scan_and_import_directory_once(session_id=sid, recording_dir=rec_dir, stability_state=stability, imported_src_names=seen) == []

        # Monitoring-only refuses StartRecord when disabled!
        sess_res = obs.start_acquisition(repo.get_session(sid), obs_profile={"host": "127.0.0.1", "port": port_new, "control_enabled": False}, start_obs_recording=True)
        assert sess_res["error_code"] == "obs_control_disabled"
    finally:
        srv_new.close(); srv_old.close(); srv_bad.close()


# ==============================================================================
# E. Security, SSRF, Redaction, SRT & Retention Tests
# ==============================================================================
def test_ssrf_redirects_redaction_obs_srt_and_retention(sample_config: AppConfig, temp_app_dir: Path) -> None:
    def _fake_dns(ip: str):
        return lambda _h, _p: [ip]

    for bad_ip in ["127.0.0.1", "10.0.0.5", "172.16.1.2", "192.168.1.9", "169.254.169.254", "::1", "::ffff:127.0.0.1", "fc00::1"]:
        with pytest.raises(UnsafeRemoteURLError):
            validate_remote_url("https://evil.example/v.mp4", resolver=_fake_dns(bad_ip))

    for bad_url in [
        "file:///C:/Windows/win.ini",
        "https://user:pass@public.example/v.mp4",
        "https://public.example:22/v.mp4",
        "https://localhost/v.mp4",
        "-i /etc/passwd",
    ]:
        with pytest.raises(UnsafeRemoteURLError):
            validate_remote_url(bad_url, resolver=_fake_dns("93.184.216.34"))

    with pytest.raises(UnsafeRemoteURLError):
        revalidate_redirect_url("https://public.example/v.mp4", "http://169.254.169.254/latest/meta-data/", resolver=_fake_dns("169.254.169.254"))

    assert sanitize_filename("../../evil/dir/clip?.mp4") == "clip_.mp4"
    assert "SECRET_SIG" not in redact_url_tokens("https://cdn.example.com/v.mp4?sig=SECRET_SIG&token=TOK999")
    assert "TOK999" not in redact_text("Fetching https://cdn.example.com/v.m3u8?token=TOK999")

    with pytest.raises(UnsafeRemoteURLError):
        validate_obs_endpoint("93.184.216.34", 4455, allow_remote_lan=True, resolver=_fake_dns("93.184.216.34"))
    with pytest.raises(UnsafeRemoteURLError):
        validate_obs_endpoint("192.168.1.50", 4455, allow_remote_lan=False, resolver=_fake_dns("192.168.1.50"))
    assert validate_srt_bind_host("0.0.0.0")[0] is False
    assert validate_srt_bind_host("127.0.0.1")[0] is True

    # RetentionManager hard-protects active capture folders!
    ensure_runtime_dirs(sample_config, temp_app_dir)
    cap_file = sample_config.resolved_captures_dir(temp_app_dir) / "sess1" / "segment_000001.mkv"
    cap_file.parent.mkdir(parents=True, exist_ok=True)
    cap_file.write_bytes(b"precious-capture")
    os.utime(cap_file, (time.time() - 99 * 86400, time.time() - 99 * 86400))
    db = Database.from_config(sample_config, temp_app_dir); db.initialize()
    cache = AnalysisCache.from_config(sample_config, db, temp_app_dir)
    mgr = RetentionManager.from_config(sample_config, cache, temp_app_dir)
    mgr.run(dry_run=False)
    assert cap_file.is_file()


# ==============================================================================
# F. Consolidation, Restart Recovery & Synthetic 8-Hour Timeline Simulation
# ==============================================================================
def test_concat_consolidation_crash_recovery_and_8h_synthetic_manifest(
    sample_config: AppConfig, temp_app_dir: Path, real_ffmpeg_paths: tuple[str, str]
) -> None:
    ff, fp = real_ffmpeg_paths
    cfg = sample_config.model_copy(update={"ffmpeg": sample_config.ffmpeg.model_copy(update={"ffmpeg_path": ff, "ffprobe_path": fp})})
    ensure_runtime_dirs(cfg, temp_app_dir)
    db = Database.from_config(cfg, temp_app_dir); db.initialize()
    repo = AcquisitionRepository(db)
    data_dir = cfg.resolved_data_dir(temp_app_dir)
    cap_dir = cfg.resolved_captures_dir(temp_app_dir)
    res = ResourceManager.from_config(cfg)
    cache = AnalysisCache.from_config(cfg, db, temp_app_dir)
    ingest = MediaIngestService.from_config(cfg, db, base_dir=temp_app_dir, resources=res, cache=cache)

    # 1. Real 2-segment lossless FFconcat remux preserving originals!
    sid = str(uuid.uuid4())
    sess_dir = cap_dir / sid; sess_dir.mkdir(parents=True)
    src = repo.create_source(source_type="obs_capture", source_identifier="obs", original_ref="ws://127.0.0.1:4455", authorization_basis="creator_owned_recording")
    repo.create_session(session_id=sid, source_id=src["id"], source_type="obs_capture", source_ref="ws://127.0.0.1:4455", capture_topology="same_pc_obs", session_rel_dir=f"captures/{sid}", status="CAPTURING")
    for idx in (1, 2):
        seg_p = sess_dir / f"segment_{idx:06d}.mkv"
        b = _make_mp4(seg_p, ff, duration_sec=1.0)
        repo.upsert_segment(
            session_id=sid, sequence_number=idx, filename=seg_p.name,
            rel_path=seg_p.relative_to(data_dir).as_posix(), status="finalized",
            duration_sec=1.0, size_bytes=len(b), sha256=hashlib.sha256(b).hexdigest(),
            probe_status="valid", video_codec="h264", audio_codec="aac", audio_stream_count=1,
            media_pts_start=float(idx - 1), media_pts_end=float(idx),
        )
    # Simulate process crash -> startup recovery marks RECOVERY_REQUIRED.
    rec = repo.recover_interrupted_sessions()
    assert len(rec) == 1 and rec[0]["status"] == AcquisitionState.RECOVERY_REQUIRED.value

    out = consolidate_session_to_media(
        session_id=sid, acq_repo=repo, ingest_service=ingest, ffmpeg_path=ff,
        disk_guard=DiskSpaceGuard(data_dir, warn_gb=0.01, fail_gb=0.001), data_dir=data_dir, captures_dir=cap_dir,
    )
    assert out["ok"] is True and out["method"] == "ffconcat_copy_remux"
    assert (sess_dir / "segment_000001.mkv").is_file()  # Originals preserved!
    assert (sess_dir / "segment_000002.mkv").is_file()
    assert check_segments_concat_compatible([{"status": "finalized", "probe_status": "valid", "video_codec": "h264", "audio_codec": "aac", "audio_stream_count": 1}, {"status": "finalized", "probe_status": "valid", "video_codec": "hevc", "audio_codec": "aac", "audio_stream_count": 1}])[0] is False

    # 2. SYNTHETIC 8-hour timeline/manifest simulation (96 x 300s = 28,800s; does NOT certify real 8h soak!)
    sid8 = str(uuid.uuid4())
    src8 = repo.create_source(source_type="obs_capture", source_identifier="synth8h", original_ref="synthetic://8h", authorization_basis="original_local_recording")
    repo.create_session(session_id=sid8, source_id=src8["id"], source_type="obs_capture", source_ref="synthetic://8h", capture_topology="same_pc_obs", session_rel_dir=f"captures/{sid8}", status="COMPLETED")
    t_cursor = 0.0
    for i in range(1, 97):
        if i == 40:
            t_cursor += 300.0  # Inject 5-min gap!
        pts_start = t_cursor - 4.5 if i == 70 else t_cursor  # Inject 4.5s overlap!
        pts_end = pts_start + 300.0
        repo.upsert_segment(
            session_id=sid8, sequence_number=i, filename=f"segment_{i:06d}.mkv",
            rel_path=f"captures/{sid8}/segment_{i:06d}.mkv", status="finalized",
            media_pts_start=pts_start, media_pts_end=pts_end,
            duration_sec=300.0, size_bytes=200_000_000, sha256=hashlib.sha256(f"seg{i}".encode()).hexdigest(),
            probe_status="valid", video_codec="h264", audio_codec="aac", audio_stream_count=2,
        )
        t_cursor = pts_end
    m8 = repo.export_manifest(sid8)
    assert m8 is not None
    assert m8["totals"]["segment_count"] == 96
    assert m8["totals"]["total_duration_sec"] == 28_800.0
    assert m8["totals"]["timeline_gap_count"] >= 1
    assert m8["totals"]["overlap_count"] >= 1


def test_acquisition_api_endpoints_and_srt_protocol_check(sample_config: AppConfig, temp_app_dir: Path, real_ffmpeg_paths: tuple[str, str]) -> None:
    ff, fp = real_ffmpeg_paths
    cfg = sample_config.model_copy(update={"ffmpeg": sample_config.ffmpeg.model_copy(update={"ffmpeg_path": ff, "ffprobe_path": fp})})
    assert check_ffmpeg_supports_srt(ff) is True
    app = create_app(cfg, base_dir=temp_app_dir, allow_testserver=True, setup_logging=False)
    client = TestClient(app)

    diag = client.get("/api/acquisition/diagnostics").json()
    srt_ad = next(a for a in diag["adapters"] if a["adapter_id"] == "lan_srt")
    assert srt_ad["capabilities"]["ffmpeg_srt_protocol"] is True

    # YouTube inspect persists reference only, never acquirable directly.
    insp = client.post("/api/acquisition/inspect", json={"source_ref": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "persist_reference": True})
    assert insp.status_code == 200
    assert insp.json()["acquirable"] is False

    # Session creation rejects missing authorization acknowledgement!
    bad = client.post("/api/acquisition/sessions", json={"source_type": "direct_http", "source_ref": "https://93.184.216.34/v.mp4", "authorization_basis": "licensed_media", "authorization_acknowledged": False})
    assert bad.status_code == 400

    # OBS profile refuses wildcard host & never stores password!
    assert client.post("/api/acquisition/obs/profiles", json={"name": "Bad", "host": "0.0.0.0", "port": 4455}).status_code == 400
    ok_p = client.post("/api/acquisition/obs/profiles", json={"name": "Local OBS", "host": "127.0.0.1", "port": 4455})
    assert ok_p.status_code == 201
    assert "password" not in ok_p.json()
