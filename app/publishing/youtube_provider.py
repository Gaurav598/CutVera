"""Official Google OAuth 2.0 + YouTube Data API v3 publishing provider (zero scraping, zero unofficial libs).

Uses already-installed `httpx` against official Google endpoints only:
- Auth:     https://accounts.google.com/o/oauth2/v2/auth
- Token:    https://oauth2.googleapis.com/token
- Revoke:   https://oauth2.googleapis.com/revoke
- Data API: https://www.googleapis.com/youtube/v3/*
- Upload:   https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

import httpx

from app.logging_setup import redact_text
from app.publishing.schemas import (
    DiscoveredChannel,
    PrivacyStatus,
    PublishingProvider,
    PublishingProviderError,
    ResumableUploadStart,
    TokenBundle,
    UploadChunkOutcome,
    YouTubeMetadata,
)

GOOGLE_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_ENDPOINT = "https://oauth2.googleapis.com/revoke"
YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
YOUTUBE_UPLOAD_BASE = "https://www.googleapis.com/upload/youtube/v3"
_RANGE_RE = re.compile(r"bytes=0-(\d+)")


def _expires_iso(expires_in: Any) -> str | None:
    try:
        secs = int(expires_in)
    except (TypeError, ValueError):
        return None
    if secs <= 0:
        return None
    return (datetime.now(timezone.utc) + timedelta(seconds=secs)).isoformat()


def _safe_int(val: Any) -> int | None:
    try:
        return int(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def _parse_google_error(resp: httpx.Response, *, context: str) -> PublishingProviderError:
    reason = ""
    msg = ""
    try:
        body = resp.json()
        err = body.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or "")
            errs = err.get("errors") or []
            if errs and isinstance(errs[0], dict):
                reason = str(errs[0].get("reason") or "")
        elif isinstance(err, str):
            reason = err
            msg = str(body.get("error_description") or err)
    except Exception:
        msg = f"HTTP {resp.status_code} during {context}."

    msg = redact_text(msg)[:300]
    st = resp.status_code
    if reason == "invalid_grant":
        return PublishingProviderError(
            "oauth_invalid_grant",
            "Google OAuth grant expired or was revoked.",
            http_status=st,
            retryable=False,
            reauth_required=True,
            recommended_action="Reconnect your YouTube channel. Note: Google Cloud apps in 'Testing' mode expire refresh tokens after 7 days.",
        )
    if reason in {"quotaExceeded", "dailyLimitExceeded"}:
        return PublishingProviderError(
            "youtube_quota_exceeded",
            "YouTube Data API daily quota exceeded.",
            http_status=st,
            retryable=False,
            recommended_action="Wait until quota resets (midnight Pacific Time) or request a higher quota in Google Cloud Console.",
        )
    if reason in {"uploadLimitExceeded", "rateLimitExceeded", "userRateLimitExceeded"}:
        return PublishingProviderError(
            "youtube_rate_limit",
            f"YouTube upload/rate limit reached ({reason}).",
            http_status=st,
            retryable=True,
            recommended_action="Retry later after waiting for the channel or API rate limit window to clear.",
        )
    if st == 401:
        return PublishingProviderError(
            "oauth_unauthorized",
            f"YouTube API authorization rejected during {context}.",
            http_status=st,
            retryable=False,
            reauth_required=True,
            recommended_action="Refresh or reconnect the YouTube channel.",
        )
    if st == 403:
        extra = ""
        if "public" in msg.lower() or "audit" in msg.lower() or "verified" in msg.lower():
            extra = " Unverified Google Cloud OAuth apps may be restricted to private uploads until YouTube API audit approval."
        return PublishingProviderError(
            reason or "youtube_forbidden",
            f"Permission denied during {context}: {msg}.{extra}",
            http_status=st,
            retryable=False,
            recommended_action="Verify granted OAuth scopes, channel manager permissions, and Google Cloud YouTube API verification status.",
        )
    if st == 404:
        return PublishingProviderError(
            "youtube_not_found",
            f"YouTube resource or upload session not found during {context}.",
            http_status=st,
            retryable=False,
            recommended_action="Upload session may have expired; start a new upload if not already published.",
        )
    if st in {408, 429, 500, 502, 503, 504}:
        return PublishingProviderError(
            f"youtube_http_{st}",
            f"Temporary YouTube API error ({st}) during {context}.",
            http_status=st,
            retryable=True,
            recommended_action="Retry safely; resumable upload will probe the server offset before sending bytes.",
        )
    return PublishingProviderError(
        reason or f"youtube_http_{st}",
        f"YouTube API rejected {context} ({st}): {msg}",
        http_status=st,
        retryable=False,
        recommended_action="Check metadata, file format, and channel permissions before retrying.",
    )


class YouTubePublishingProvider(PublishingProvider):
    """Official YouTube Data API v3 + resumable upload client."""

    provider_id = "youtube"

    def __init__(
        self,
        *,
        timeout_sec: float = 60.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.timeout_sec = max(5.0, float(timeout_sec))
        self._client = http_client

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        kwargs.setdefault("timeout", self.timeout_sec)
        try:
            if self._client is not None:
                return self._client.request(method, url, **kwargs)
            with httpx.Client(timeout=self.timeout_sec, follow_redirects=False) as client:
                return client.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            raise PublishingProviderError(
                "network_timeout",
                f"Request timed out talking to Google/YouTube API ({type(exc).__name__}).",
                retryable=True,
                recommended_action="Reconcile upload status before retrying — the server may have accepted the upload.",
            ) from exc
        except httpx.HTTPError as exc:
            raise PublishingProviderError(
                "network_error",
                f"Network error contacting Google/YouTube API ({type(exc).__name__}).",
                retryable=True,
                recommended_action="Check internet connectivity and resume/retry the job.",
            ) from exc

    def build_authorization_url(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        state: str,
        code_challenge: str,
        scopes: tuple[str, ...],
    ) -> str:
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(scopes),
            "access_type": "offline",
            "prompt": "consent select_account",
            "include_granted_scopes": "true",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return f"{GOOGLE_AUTH_ENDPOINT}?{urlencode(params)}"

    def exchange_code_for_tokens(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> TokenBundle:
        resp = self._request(
            "POST",
            GOOGLE_TOKEN_ENDPOINT,
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": code_verifier,
            },
        )
        if resp.status_code != 200:
            raise _parse_google_error(resp, context="token_exchange")
        data = resp.json()
        access_tok = str(data.get("access_token") or "")
        if not access_tok:
            raise PublishingProviderError("oauth_missing_token", "Google token endpoint returned no access_token.")
        scope_str = str(data.get("scope") or "")
        scopes = tuple(s for s in scope_str.split() if s)
        return TokenBundle(
            access_token=access_tok,
            refresh_token=str(data["refresh_token"]) if data.get("refresh_token") else None,
            expires_at_iso=_expires_iso(data.get("expires_in")),
            scopes=scopes,
            token_type=str(data.get("token_type") or "Bearer"),
        )

    def refresh_tokens(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        existing_scopes: tuple[str, ...],
    ) -> TokenBundle:
        resp = self._request(
            "POST",
            GOOGLE_TOKEN_ENDPOINT,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        if resp.status_code != 200:
            raise _parse_google_error(resp, context="token_refresh")
        data = resp.json()
        access_tok = str(data.get("access_token") or "")
        if not access_tok:
            raise PublishingProviderError("oauth_missing_token", "Google token refresh returned no access_token.")
        scope_str = str(data.get("scope") or "")
        scopes = tuple(s for s in scope_str.split() if s) or existing_scopes
        # Handle refresh-token rotation cleanly (keep prior refresh_token if Google omits a new one).
        new_rt = str(data["refresh_token"]) if data.get("refresh_token") else refresh_token
        return TokenBundle(
            access_token=access_tok,
            refresh_token=new_rt,
            expires_at_iso=_expires_iso(data.get("expires_in")),
            scopes=scopes,
        )

    def revoke_token(self, token: str) -> bool:
        if not token:
            return False
        try:
            resp = self._request("POST", GOOGLE_REVOKE_ENDPOINT, data={"token": token})
            return resp.status_code in {200, 400}
        except PublishingProviderError:
            return False

    def list_channels(self, access_token: str) -> list[DiscoveredChannel]:
        resp = self._request(
            "GET",
            f"{YOUTUBE_API_BASE}/channels",
            params={"part": "snippet,statistics,status", "mine": "true", "maxResults": "50"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code != 200:
            raise _parse_google_error(resp, context="channels.list")
        items = resp.json().get("items") or []
        out: list[DiscoveredChannel] = []
        for item in items:
            sn = item.get("snippet") or {}
            st = item.get("statistics") or {}
            stat_obj = item.get("status") or {}
            thumbs = sn.get("thumbnails") or {}
            thumb_url = str((thumbs.get("default") or thumbs.get("medium") or {}).get("url") or "")
            out.append(
                DiscoveredChannel(
                    external_channel_id=str(item.get("id") or ""),
                    official_title=str(sn.get("title") or "Untitled YouTube Channel"),
                    handle=str(sn.get("customUrl") or ""),
                    thumbnail_url=thumb_url,
                    subscriber_count=None if st.get("hiddenSubscriberCount") else _safe_int(st.get("subscriberCount")),
                    video_count=_safe_int(st.get("videoCount")),
                    view_count=_safe_int(st.get("viewCount")),
                    permissions={
                        "privacy_status": stat_obj.get("privacyStatus"),
                        "long_uploads_status": stat_obj.get("longUploadsStatus"),
                        "is_linked": stat_obj.get("isLinked"),
                    },
                )
            )
        return out

    def list_playlists(self, access_token: str) -> list[dict[str, str]]:
        resp = self._request(
            "GET",
            f"{YOUTUBE_API_BASE}/playlists",
            params={"part": "snippet", "mine": "true", "maxResults": "50"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code != 200:
            raise _parse_google_error(resp, context="playlists.list")
        out: list[dict[str, str]] = []
        for item in resp.json().get("items") or []:
            sn = item.get("snippet") or {}
            out.append({"id": str(item.get("id") or ""), "title": str(sn.get("title") or "")})
        return out

    def initiate_resumable_upload(
        self,
        *,
        access_token: str,
        metadata: YouTubeMetadata,
        privacy_status: PrivacyStatus,
        scheduled_publish_at: str | None,
        total_bytes: int,
        mime_type: str = "video/mp4",
    ) -> ResumableUploadStart:
        snippet: dict[str, Any] = {
            "title": metadata.title,
            "description": metadata.effective_description(),
            "categoryId": metadata.category_id,
            "defaultLanguage": metadata.default_language,
        }
        if metadata.tags:
            snippet["tags"] = metadata.tags
        if metadata.default_audio_language:
            snippet["defaultAudioLanguage"] = metadata.default_audio_language

        # Google API requires privacyStatus='private' whenever publishAt is set!
        status_obj: dict[str, Any] = {
            "privacyStatus": "private" if scheduled_publish_at else privacy_status.value,
            "selfDeclaredMadeForKids": bool(metadata.made_for_kids),
        }
        if scheduled_publish_at:
            status_obj["publishAt"] = scheduled_publish_at

        payload: dict[str, Any] = {"snippet": snippet, "status": status_obj}
        if metadata.recording_date:
            payload["recordingDetails"] = {"recordingDate": metadata.recording_date}

        parts = "snippet,status,recordingDetails" if metadata.recording_date else "snippet,status"
        resp = self._request(
            "POST",
            f"{YOUTUBE_UPLOAD_BASE}/videos",
            params={"uploadType": "resumable", "part": parts},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(int(total_bytes)),
                "X-Upload-Content-Type": mime_type,
            },
            json=payload,
        )
        if resp.status_code not in {200, 201}:
            raise _parse_google_error(resp, context="videos.insert(init)")
        upload_uri = resp.headers.get("Location") or resp.headers.get("location") or ""
        if not upload_uri.startswith("https://"):
            raise PublishingProviderError(
                "invalid_upload_uri",
                "YouTube did not return a valid HTTPS resumable upload URI.",
                recommended_action="Retry initiating the upload session.",
            )
        exp = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
        return ResumableUploadStart(upload_uri=upload_uri, expires_at_iso=exp)

    def probe_upload_status(
        self,
        *,
        access_token: str,
        upload_uri: str,
        total_bytes: int,
    ) -> UploadChunkOutcome:
        """Query Google's resumable upload session to reconcile bytes received after timeout/restart."""
        resp = self._request(
            "PUT",
            upload_uri,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Length": "0",
                "Content-Range": f"bytes */{int(total_bytes)}",
            },
            content=b"",
        )
        if resp.status_code in {200, 201}:
            data = resp.json()
            vid = str(data.get("id") or "")
            return UploadChunkOutcome(
                completed=True,
                next_byte_offset=total_bytes,
                http_status=resp.status_code,
                external_video_id=vid or None,
                external_video_url=f"https://www.youtube.com/watch?v={vid}" if vid else None,
            )
        if resp.status_code == 308:
            rng = resp.headers.get("Range") or resp.headers.get("range") or ""
            m = _RANGE_RE.search(rng)
            next_off = (int(m.group(1)) + 1) if m else 0
            return UploadChunkOutcome(completed=False, next_byte_offset=next_off, http_status=308)
        raise _parse_google_error(resp, context="upload.probe")

    def upload_file_resumable(
        self,
        *,
        access_token: str,
        upload_uri: str,
        file_path: Path,
        start_offset: int,
        total_bytes: int,
        chunk_size_bytes: int,
        mime_type: str = "video/mp4",
        on_progress: Callable[[int, int, float | None, float | None], None] | None = None,
        should_stop: Callable[[], str | None] | None = None,
    ) -> UploadChunkOutcome:
        """Stream file in bounded chunks (never loads entire video into RAM)."""
        offset = max(0, int(start_offset))
        chunk_sz = max(262_144, (int(chunk_size_bytes) // 262_144) * 262_144)
        started_at = time.monotonic()
        initial_offset = offset

        with open(file_path, "rb") as fh:
            fh.seek(offset)
            while offset < total_bytes:
                if should_stop is not None:
                    stop_reason = should_stop()
                    if stop_reason:
                        return UploadChunkOutcome(completed=False, next_byte_offset=offset, http_status=0)
                data = fh.read(min(chunk_sz, total_bytes - offset))
                if not data:
                    break
                end_byte = offset + len(data) - 1
                resp = self._request(
                    "PUT",
                    upload_uri,
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Content-Type": mime_type,
                        "Content-Length": str(len(data)),
                        "Content-Range": f"bytes {offset}-{end_byte}/{int(total_bytes)}",
                    },
                    content=data,
                )
                if resp.status_code in {200, 201}:
                    body = resp.json()
                    vid = str(body.get("id") or "")
                    if on_progress is not None:
                        elapsed = max(0.01, time.monotonic() - started_at)
                        speed = (total_bytes - initial_offset) / elapsed
                        on_progress(total_bytes, total_bytes, round(speed, 1), 0.0)
                    return UploadChunkOutcome(
                        completed=True,
                        next_byte_offset=total_bytes,
                        http_status=resp.status_code,
                        external_video_id=vid or None,
                        external_video_url=f"https://www.youtube.com/watch?v={vid}" if vid else None,
                    )
                if resp.status_code == 308:
                    rng = resp.headers.get("Range") or resp.headers.get("range") or ""
                    m = _RANGE_RE.search(rng)
                    offset = (int(m.group(1)) + 1) if m else (end_byte + 1)
                    fh.seek(offset)
                    if on_progress is not None:
                        elapsed = max(0.01, time.monotonic() - started_at)
                        sent = max(0, offset - initial_offset)
                        speed = sent / elapsed if sent > 0 else None
                        eta = ((total_bytes - offset) / speed) if (speed and speed > 0) else None
                        on_progress(offset, total_bytes, round(speed, 1) if speed else None, round(eta, 1) if eta is not None else None)
                    continue
                raise _parse_google_error(resp, context="upload.chunk")

        return self.probe_upload_status(access_token=access_token, upload_uri=upload_uri, total_bytes=total_bytes)

    def update_video(
        self,
        *,
        access_token: str,
        video_id: str,
        metadata: YouTubeMetadata | None = None,
        privacy_status: PrivacyStatus | None = None,
        scheduled_publish_at: str | None = None,
    ) -> dict[str, Any]:
        parts: list[str] = []
        body: dict[str, Any] = {"id": video_id}
        if metadata is not None:
            parts.append("snippet")
            sn: dict[str, Any] = {
                "title": metadata.title,
                "description": metadata.effective_description(),
                "categoryId": metadata.category_id,
                "defaultLanguage": metadata.default_language,
            }
            if metadata.tags:
                sn["tags"] = metadata.tags
            body["snippet"] = sn
        if privacy_status is not None or scheduled_publish_at is not None:
            parts.append("status")
            st: dict[str, Any] = {}
            if scheduled_publish_at:
                st["privacyStatus"] = "private"
                st["publishAt"] = scheduled_publish_at
            elif privacy_status is not None:
                st["privacyStatus"] = privacy_status.value
            if metadata is not None:
                st["selfDeclaredMadeForKids"] = bool(metadata.made_for_kids)
            body["status"] = st
        resp = self._request(
            "PUT",
            f"{YOUTUBE_API_BASE}/videos",
            params={"part": ",".join(parts)},
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json=body,
        )
        if resp.status_code != 200:
            raise _parse_google_error(resp, context="videos.update")
        return resp.json()

    def get_video_status(self, *, access_token: str, video_id: str) -> dict[str, Any]:
        resp = self._request(
            "GET",
            f"{YOUTUBE_API_BASE}/videos",
            params={"part": "snippet,status,processingDetails", "id": video_id},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code != 200:
            raise _parse_google_error(resp, context="videos.list")
        items = resp.json().get("items") or []
        return items[0] if items else {}

    def upload_thumbnail(self, *, access_token: str, video_id: str, thumb_path: Path, mime_type: str = "image/jpeg") -> bool:
        data = thumb_path.read_bytes()
        if len(data) > 2_097_152:
            raise PublishingProviderError("thumbnail_too_large", "Custom thumbnail exceeds YouTube's 2 MiB limit.")
        resp = self._request(
            "POST",
            f"{YOUTUBE_UPLOAD_BASE}/thumbnails/set",
            params={"videoId": video_id, "uploadType": "media"},
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": mime_type},
            content=data,
        )
        if resp.status_code not in {200, 201}:
            raise _parse_google_error(resp, context="thumbnails.set")
        return True

    def add_to_playlist(self, *, access_token: str, video_id: str, playlist_id: str) -> bool:
        resp = self._request(
            "POST",
            f"{YOUTUBE_API_BASE}/playlistItems",
            params={"part": "snippet"},
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json={
                "snippet": {
                    "playlistId": playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id},
                }
            },
        )
        if resp.status_code not in {200, 201}:
            raise _parse_google_error(resp, context="playlistItems.insert")
        return True
