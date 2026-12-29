"""Minimal zero-dependency RFC 6455 client for OBS WebSocket v5 protocol.

Official protocol ref: https://github.com/obsproject/obs-websocket
Supports: GetVersion, GetRecordStatus, GetStreamStatus, StartRecord, StopRecord, SplitRecordFile.
Never stops the user's broadcast stream and never logs authentication passwords.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import struct
import uuid
from dataclasses import dataclass
from typing import Any

from app.logging_setup import redact_text

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_HELLO = 0
OP_IDENTIFY = 1
OP_IDENTIFIED = 2
OP_REQUEST = 6
OP_REQUEST_RESPONSE = 7

_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


class ObsWebSocketError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def parse_semver(raw: str) -> tuple[int, int, int]:
    m = _VERSION_RE.search(str(raw or ""))
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def compute_obs_auth(password: str, salt: str, challenge: str) -> str:
    """OBS WebSocket v5 SHA-256 auth response."""
    secret_digest = base64.b64encode(hashlib.sha256((password + salt).encode("utf-8")).digest()).decode("ascii")
    return base64.b64encode(hashlib.sha256((secret_digest + challenge).encode("utf-8")).digest()).decode("ascii")


@dataclass(frozen=True)
class ObsCapabilities:
    obs_version: str
    obs_websocket_version: str
    rpc_version: int
    supports_split_record_file: bool
    platform: str = ""
    raw_requests_count: int = 0


class ObsWebSocketClient:
    """Synchronous bounded-timeout OBS WebSocket v5 client over stdlib TCP sockets."""

    def __init__(
        self,
        host: str,
        port: int = 4455,
        *,
        password: str = "",
        timeout_sec: float = 5.0,
    ) -> None:
        self.host = host
        self.port = int(port)
        self._password = password or ""
        self.timeout_sec = max(1.0, float(timeout_sec))
        self._sock: socket.socket | None = None
        self._recv_buf = bytearray()
        self.rpc_version: int | None = None

    def __enter__(self) -> "ObsWebSocketClient":
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._recv_buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._recv_buf)))
            if not chunk:
                raise ObsWebSocketError("obs_disconnected", "OBS WebSocket closed connection unexpectedly.")
            self._recv_buf.extend(chunk)
        out = bytes(self._recv_buf[:n])
        del self._recv_buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_json(self) -> dict[str, Any]:
        while True:
            b0, b1 = self._recv_exact(2)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if length > 4_194_304:
                raise ObsWebSocketError("obs_frame_too_large", "OBS WebSocket frame exceeded 4 MiB limit.")
            mask = self._recv_exact(4) if masked else b""
            data = self._recv_exact(length)
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x09:  # ping
                self._send_frame(0x0A, data)
                continue
            if opcode == 0x08:  # close
                close_code = struct.unpack("!H", data[:2])[0] if len(data) >= 2 else 1000
                if close_code == 4009:
                    raise ObsWebSocketError("obs_auth_failed", "OBS WebSocket authentication failed.")
                raise ObsWebSocketError("obs_closed", f"OBS WebSocket closed session (code {close_code}).")
            if opcode == 0x01:
                try:
                    return json.loads(data.decode("utf-8"))
                except Exception as exc:
                    raise ObsWebSocketError("obs_invalid_json", "OBS WebSocket returned malformed JSON.") from exc

    def connect(self) -> None:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout_sec)
        except OSError as exc:
            raise ObsWebSocketError(
                "obs_connect_failed",
                f"Could not connect to OBS WebSocket at {self.host}:{self.port} ({redact_text(type(exc).__name__)}).",
            ) from exc
        sock.settimeout(self.timeout_sec)
        self._sock = sock
        self._recv_buf.clear()

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        handshake = (
            f"GET / HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"Sec-WebSocket-Protocol: obswebsocket.json\r\n\r\n"
        ).encode("ascii")
        sock.sendall(handshake)

        while b"\r\n\r\n" not in self._recv_buf:
            chunk = sock.recv(4096)
            if not chunk:
                self.close()
                raise ObsWebSocketError("obs_handshake_failed", "OBS closed socket during WebSocket handshake.")
            self._recv_buf.extend(chunk)
            if len(self._recv_buf) > 16384:
                self.close()
                raise ObsWebSocketError("obs_handshake_too_large", "OBS handshake response exceeded 16 KiB.")

        sep = self._recv_buf.index(b"\r\n\r\n")
        head = bytes(self._recv_buf[:sep]).decode("latin-1", errors="replace")
        del self._recv_buf[: sep + 4]
        if " 101 " not in head.splitlines()[0]:
            self.close()
            raise ObsWebSocketError("obs_handshake_rejected", "Endpoint rejected WebSocket upgrade.")
        accept_ok = False
        for line in head.splitlines()[1:]:
            if line.lower().startswith("sec-websocket-accept:"):
                val = line.split(":", 1)[1].strip()
                accept_ok = (val == expected_accept)
                break
        if not accept_ok:
            self.close()
            raise ObsWebSocketError("obs_bad_accept", "Invalid Sec-WebSocket-Accept from OBS endpoint.")

        hello = self._recv_json()
        if int(hello.get("op", -1)) != OP_HELLO:
            self.close()
            raise ObsWebSocketError("obs_protocol_mismatch", "Endpoint did not send OBS WebSocket v5 Hello.")
        d = hello.get("d") or {}
        rpc = int(d.get("rpcVersion", 0))
        if rpc < 1:
            self.close()
            raise ObsWebSocketError("obs_unsupported_protocol", f"Unsupported OBS WebSocket RPC version: {rpc}.")

        ident_d: dict[str, Any] = {"rpcVersion": rpc, "eventSubscriptions": 0}
        auth_info = d.get("authentication")
        if auth_info:
            if not self._password:
                self.close()
                raise ObsWebSocketError("obs_auth_required", "OBS WebSocket requires a password (set OBS_WEBSOCKET_PASSWORD or session password).")
            ident_d["authentication"] = compute_obs_auth(
                self._password, str(auth_info["salt"]), str(auth_info["challenge"])
            )
        self._send_frame(0x01, json.dumps({"op": OP_IDENTIFY, "d": ident_d}).encode("utf-8"))
        resp = self._recv_json()
        if int(resp.get("op", -1)) != OP_IDENTIFIED:
            self.close()
            raise ObsWebSocketError("obs_identify_failed", "OBS WebSocket failed Identify handshake.")
        self.rpc_version = int((resp.get("d") or {}).get("negotiatedRpcVersion", rpc))

    def request(self, request_type: str, request_data: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._sock is None:
            raise ObsWebSocketError("obs_not_connected", "OBS WebSocket client is not connected.")
        rid = str(uuid.uuid4())
        payload = {"op": OP_REQUEST, "d": {"requestType": request_type, "requestId": rid}}
        if request_data:
            payload["d"]["requestData"] = request_data
        self._send_frame(0x01, json.dumps(payload).encode("utf-8"))
        while True:
            msg = self._recv_json()
            if int(msg.get("op", -1)) == OP_REQUEST_RESPONSE and str((msg.get("d") or {}).get("requestId")) == rid:
                d = msg["d"]
                status = d.get("requestStatus") or {}
                if not status.get("result"):
                    raise ObsWebSocketError(
                        "obs_request_failed",
                        f"OBS request '{request_type}' failed (code {status.get('code')}): {redact_text(str(status.get('comment', '')))}",
                    )
                return d.get("responseData") or {}

    def get_version(self) -> ObsCapabilities:
        data = self.request("GetVersion")
        ws_ver = str(data.get("obsWebSocketVersion") or "0.0.0")
        reqs = data.get("availableRequests") or []
        supports_split = ("SplitRecordFile" in reqs) or (parse_semver(ws_ver) >= (5, 5, 0))
        return ObsCapabilities(
            obs_version=str(data.get("obsVersion") or ""),
            obs_websocket_version=ws_ver,
            rpc_version=int(data.get("rpcVersion") or self.rpc_version or 1),
            supports_split_record_file=supports_split,
            platform=str(data.get("platform") or ""),
            raw_requests_count=len(reqs),
        )

    def get_record_status(self) -> dict[str, Any]:
        return self.request("GetRecordStatus")

    def get_stream_status(self) -> dict[str, Any]:
        return self.request("GetStreamStatus")

    def start_record(self) -> None:
        self.request("StartRecord")

    def stop_record(self) -> dict[str, Any]:
        return self.request("StopRecord")

    def split_record_file(self) -> None:
        self.request("SplitRecordFile")

    # -- Replay Buffer & Facecam Scene-Item ROI helpers (never calls StopStream!) --

    def get_replay_buffer_status(self) -> dict[str, Any]:
        return self.request("GetReplayBufferStatus")

    def start_replay_buffer(self) -> None:
        self.request("StartReplayBuffer")

    def stop_replay_buffer(self) -> None:
        self.request("StopReplayBuffer")

    def save_replay_buffer(self) -> None:
        """Trigger manual 'Clip It Now' save via OBS Replay Buffer (requires explicit operator action)."""
        self.request("SaveReplayBuffer")

    def get_last_replay_buffer_replay(self) -> dict[str, Any]:
        return self.request("GetLastReplayBufferReplay")

    def get_current_program_scene(self) -> str:
        data = self.request("GetCurrentProgramScene")
        return str(data.get("currentProgramSceneName") or data.get("sceneName") or "")

    def get_scene_item_list(self, scene_name: str) -> list[dict[str, Any]]:
        data = self.request("GetSceneItemList", {"sceneName": scene_name})
        return list(data.get("sceneItems") or [])

    def get_scene_item_transform(self, scene_name: str, scene_item_id: int) -> dict[str, Any]:
        data = self.request(
            "GetSceneItemTransform",
            {"sceneName": scene_name, "sceneItemId": int(scene_item_id)},
        )
        return dict(data.get("sceneItemTransform") or {})

    def query_facecam_roi(self, *, source_name_hint: str = "facecam", scene_name: str | None = None) -> dict[str, Any] | None:
        """Locate a facecam scene item in OBS and return its normalized bounding-box ROI (0..1)."""
        target_scene = scene_name or self.get_current_program_scene()
        if not target_scene:
            return None
        needle = source_name_hint.strip().lower()
        items = self.get_scene_item_list(target_scene)
        matched = next(
            (it for it in items if needle and needle in str(it.get("sourceName") or "").lower()),
            None,
        )
        if matched is None:
            return None
        item_id = int(matched["sceneItemId"])
        tr = self.get_scene_item_transform(target_scene, item_id)
        canvas_w = float(tr.get("sourceWidth") or 0) * float(tr.get("scaleX") or 1.0)
        canvas_h = float(tr.get("sourceHeight") or 0) * float(tr.get("scaleY") or 1.0)
        crop_l = float(tr.get("cropLeft") or 0)
        crop_r = float(tr.get("cropRight") or 0)
        crop_t = float(tr.get("cropTop") or 0)
        crop_b = float(tr.get("cropBottom") or 0)
        eff_w = max(0.0, (float(tr.get("sourceWidth") or 0) - crop_l - crop_r) * abs(float(tr.get("scaleX") or 1.0)))
        eff_h = max(0.0, (float(tr.get("sourceHeight") or 0) - crop_t - crop_b) * abs(float(tr.get("scaleY") or 1.0)))
        return {
            "scene_name": target_scene,
            "scene_item_id": item_id,
            "source_name": str(matched.get("sourceName") or ""),
            "position_x": float(tr.get("positionX") or 0.0),
            "position_y": float(tr.get("positionY") or 0.0),
            "width": round(eff_w or canvas_w, 2),
            "height": round(eff_h or canvas_h, 2),
            "enabled": bool(matched.get("sceneItemEnabled", True)),
        }

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._send_frame(0x08, struct.pack("!H", 1000))
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
