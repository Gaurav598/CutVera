"""Optional read-only live chat spike & viewer-nominated moment collectors (YouTube Data API v3 & Twitch IRC).

Security guarantees:
- Read-only; zero chat posting, zero scraping, zero browser cookies.
- Credentials come ONLY from environment variables (`YOUTUBE_API_KEY`, `TWITCH_CHAT_USERNAME`, `TWITCH_CHAT_TOKEN`)
  and are never logged, persisted to SQLite, or returned over APIs.
"""

from __future__ import annotations

import os
import re
import socket
import ssl
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

import httpx

CHAT_REACTION_RE = re.compile(
    r"\b(?:lol|lmao|rofl|wtf|omg|no way|clip it|clip that|insane|crazy|rip|bruh|op|clutch|"
    r"khatarnak|pagal|bawaal|bhai|mast|gajab|lul|kekw|pog|poggers|monkas|omegalul)\b|😂|🤣|💀|😱|😮|🔥",
    re.IGNORECASE,
)
VIEWER_NOMINATION_RE = re.compile(r"\b(?:clip it|clip that|clip kar|clip karo|save replay)\b", re.IGNORECASE)
_YOUTUBE_VIDEO_RE = re.compile(r"(?:v=|youtu\.be/|youtube\.com/live/)([A-Za-z0-9_-]{6,})")


def is_reaction_message(text: str) -> bool:
    return bool(CHAT_REACTION_RE.search(str(text or "")))


def is_clip_nomination(text: str) -> bool:
    return bool(VIEWER_NOMINATION_RE.search(str(text or "")))


def score_chat_windows(
    messages: list[dict[str, Any]],
    window_starts: list[float],
    clip_len_sec: float,
    *,
    chat_lag_offset_sec: float = 0.0,
    min_nomination_chatters: int = 2,
) -> list[dict[str, Any]]:
    """Score sliding windows with per-user spam dedup, median+MAD burst scaling, and lag compensation.

    `chat_lag_offset_sec` shifts message timestamps backwards (e.g. `12.0` treats a chat message at
    t=62s as reacting to stream event t=50s). Repeated messages from one spammer cannot inflate bursts.
    """
    if not window_starts:
        return []
    shifted = [
        {
            "t": float(m.get("t", -1e9)) - float(chat_lag_offset_sec),
            "user": str(m.get("user") or "unknown").casefold(),
            "text": re.sub(r"\s+", " ", str(m.get("text") or "")).strip().casefold(),
        }
        for m in messages
    ]

    raw_rows: list[dict[str, Any]] = []
    for start in window_starts:
        end = start + float(clip_len_sec)
        selected = [m for m in shifted if start <= m["t"] < end]
        by_user: dict[str, set[str]] = {}
        buckets: dict[int, tuple[set[str], set[str]]] = {}
        nomination_users: set[str] = set()
        for item in selected:
            u = item["user"]
            txt = item["text"]
            by_user.setdefault(u, set()).add(txt)
            if is_clip_nomination(txt):
                nomination_users.add(u)
            b_idx = int((item["t"] - start) // 5.0)
            b_users, b_reacts = buckets.setdefault(b_idx, (set(), set()))
            b_users.add(u)
            if is_reaction_message(txt):
                b_reacts.add(u)

        unique_chatters = len(by_user)
        reaction_chatters = sum(1 for texts in by_user.values() if any(is_reaction_message(t) for t in texts))
        distinct_lines = sum(len(texts) for texts in by_user.values())
        peak_b, peak_pair = max(
            buckets.items(),
            key=lambda kv: len(kv[1][0]) + 2 * len(kv[1][1]),
            default=(0, (set(), set())),
        )
        raw_rows.append(
            {
                "start": float(start),
                "end": float(end),
                "messages": len(selected),
                "unique_chatters": unique_chatters,
                "reaction_chatters": reaction_chatters,
                "distinct_lines": distinct_lines,
                "peak_t": float(start + peak_b * 5.0 + 2.5),
                "peak_chatters": len(peak_pair[0]),
                "nomination_chatters": len(nomination_users),
                "viewer_nominated": len(nomination_users) >= max(2, int(min_nomination_chatters)),
            }
        )

    counts = [min(r["distinct_lines"], r["unique_chatters"] * 3) for r in raw_rows]
    ordered = sorted(counts)
    median = ordered[len(ordered) // 2]
    deviations = sorted(abs(v - median) for v in counts)
    mad = max(1.0, deviations[len(deviations) // 2])

    out: list[dict[str, Any]] = []
    for row, activity in zip(raw_rows, counts):
        burst = max(0.0, (activity - median) / mad)
        participation = min(row["unique_chatters"], 16) / 16.0
        reactions = min(row["reaction_chatters"], 5) / 5.0
        nomination_bonus = 0.75 if row["viewer_nominated"] else 0.0
        signal = min(2.5, burst * 0.55) + participation * 0.75 + reactions * 1.25 + nomination_bonus
        row["signal"] = round(min(4.0, signal), 2)
        out.append(row)
    return out


class LiveChatCollector:
    def __init__(self, *, max_messages: int = 50_000) -> None:
        self._messages: deque[dict[str, Any]] = deque(maxlen=max_messages)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.status = "idle"
        self.error: str | None = None

    def start(self) -> "LiveChatCollector":
        if self._thread is not None and self._thread.is_alive():
            return self
        self.status = "connecting"
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_guarded, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if self.status in {"connecting", "connected"}:
            self.status = "stopped"

    def messages_between(self, start_epoch: float, end_epoch: float) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(m) for m in self._messages if start_epoch <= m["epoch"] <= end_epoch]

    def count(self) -> int:
        with self._lock:
            return len(self._messages)

    def _add(self, epoch: float, user: str, text: str, message_id: str | None = None) -> None:
        with self._lock:
            self._messages.append(
                {
                    "epoch": float(epoch),
                    "user": str(user or "unknown"),
                    "text": str(text or "")[:500],
                    "id": message_id,
                }
            )

    def _run_guarded(self) -> None:
        try:
            self.run()
        except Exception as exc:
            self.error = type(exc).__name__
            self.status = "unavailable"

    def run(self) -> None:
        raise NotImplementedError


class YouTubeLiveChatCollector(LiveChatCollector):
    """Official read-only YouTube Data API v3 liveChat/messages poller (requires YOUTUBE_API_KEY)."""

    def __init__(self, video_id: str, api_key: str, *, http_client: httpx.Client | None = None) -> None:
        super().__init__()
        self.video_id = video_id
        self._api_key = api_key
        self._http = http_client

    def run(self) -> None:
        own_client = self._http is None
        client = self._http or httpx.Client(timeout=20.0)
        try:
            resp = client.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={"part": "liveStreamingDetails", "id": self.video_id, "key": self._api_key},
            )
            if resp.status_code != 200:
                self.status = "unavailable"
                self.error = f"youtube_http_{resp.status_code}"
                return
            items = resp.json().get("items") or []
            chat_id = (items[0].get("liveStreamingDetails") or {}).get("activeLiveChatId") if items else None
            if not chat_id:
                self.status = "unavailable"
                self.error = "no_active_live_chat"
                return

            self.status = "connected"
            page_token: str | None = None
            while not self._stop.is_set():
                params: dict[str, Any] = {
                    "part": "snippet,authorDetails",
                    "liveChatId": chat_id,
                    "maxResults": 200,
                    "key": self._api_key,
                }
                if page_token:
                    params["pageToken"] = page_token
                msg_resp = client.get("https://www.googleapis.com/youtube/v3/liveChat/messages", params=params)
                if msg_resp.status_code != 200:
                    self.status = "unavailable"
                    self.error = f"youtube_http_{msg_resp.status_code}"
                    return
                data = msg_resp.json()
                for item in data.get("items") or []:
                    snip = item.get("snippet") or {}
                    auth = item.get("authorDetails") or {}
                    pub = snip.get("publishedAt")
                    try:
                        epoch = datetime.fromisoformat(str(pub).replace("Z", "+00:00")).timestamp()
                    except (TypeError, ValueError):
                        epoch = time.time()
                    txt = (snip.get("textMessageDetails") or {}).get("messageText") or snip.get("displayMessage") or ""
                    self._add(epoch, str(auth.get("channelId") or auth.get("displayName") or "unknown"), str(txt), item.get("id"))
                page_token = data.get("nextPageToken")
                wait_s = max(1.0, float(data.get("pollingIntervalMillis") or 5000) / 1000.0)
                self._stop.wait(wait_s)
        finally:
            if own_client:
                client.close()


class TwitchIrcChatCollector(LiveChatCollector):
    """Read-only Twitch TLS IRC collector (`irc.chat.twitch.tv:6697`)."""

    def __init__(self, channel: str, username: str, oauth_token: str) -> None:
        super().__init__()
        self.channel = channel.lstrip("#").lower()
        self.username = username.lower()
        self._token = oauth_token.removeprefix("oauth:").strip()

    def _parse_line(self, line: str) -> None:
        tags: dict[str, str] = {}
        if line.startswith("@"):
            raw_tags, _, line = line.partition(" ")
            tags = dict(part.split("=", 1) if "=" in part else (part, "") for part in raw_tags[1:].split(";"))
        if " PRIVMSG " not in line:
            return
        prefix, _, rest = line.partition(" PRIVMSG ")
        user = prefix.lstrip(":").split("!", 1)[0]
        _, _, text = rest.partition(" :")
        try:
            epoch = float(tags.get("tmi-sent-ts", "")) / 1000.0
        except ValueError:
            epoch = time.time()
        self._add(epoch, tags.get("user-id") or user, text, tags.get("id"))

    def run(self) -> None:
        ctx = ssl.create_default_context()
        with socket.create_connection(("irc.chat.twitch.tv", 6697), timeout=20.0) as raw:
            with ctx.wrap_socket(raw, server_hostname="irc.chat.twitch.tv") as sock:
                sock.settimeout(1.0)
                sock.sendall(f"PASS oauth:{self._token}\r\n".encode())
                sock.sendall(f"NICK {self.username}\r\n".encode())
                sock.sendall(b"CAP REQ :twitch.tv/tags\r\n")
                sock.sendall(f"JOIN #{self.channel}\r\n".encode())
                self.status = "connected"
                buf = b""
                while not self._stop.is_set():
                    try:
                        chunk = sock.recv(4096)
                        if not chunk:
                            self.status = "unavailable"
                            self.error = "twitch_disconnected"
                            return
                        buf += chunk
                    except socket.timeout:
                        continue
                    while b"\r\n" in buf:
                        raw_line, buf = buf.split(b"\r\n", 1)
                        line = raw_line.decode("utf-8", errors="replace")
                        if line.startswith("PING "):
                            sock.sendall(("PONG " + line[5:] + "\r\n").encode())
                            continue
                        self._parse_line(line)


def create_live_chat_collector(
    url: str,
    *,
    video_id: str | None = None,
    environ: dict[str, str] | None = None,
) -> tuple[LiveChatCollector | None, str, str | None]:
    """Return `(collector, source_label, unavailable_reason)` without exposing credentials."""
    env = environ if environ is not None else dict(os.environ)
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host in {"youtube.com", "m.youtube.com", "youtu.be"}:
        api_key = env.get("YOUTUBE_API_KEY", "").strip()
        if not api_key:
            return None, "unavailable", "YOUTUBE_API_KEY is not configured."
        match = _YOUTUBE_VIDEO_RE.search(url or "")
        vid = video_id or (match.group(1) if match else None)
        if not vid:
            return None, "unavailable", "Could not extract YouTube video ID."
        return YouTubeLiveChatCollector(vid, api_key), "youtube_live_chat", None
    if host == "twitch.tv":
        parts = [p for p in parsed.path.split("/") if p]
        channel = parts[0].lower() if parts else ""
        username = env.get("TWITCH_CHAT_USERNAME", "").strip()
        token = env.get("TWITCH_CHAT_TOKEN", "").strip()
        if not channel:
            return None, "unavailable", "Could not extract Twitch channel name."
        if not username or not token:
            return None, "unavailable", "TWITCH_CHAT_USERNAME / TWITCH_CHAT_TOKEN not configured."
        return TwitchIrcChatCollector(channel, username, token), "twitch_live_chat", None
    return None, "unsupported", f"Unsupported live chat host: {host or 'empty'}"
