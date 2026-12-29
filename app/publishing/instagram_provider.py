"""Official Meta Instagram API with Instagram Login provider (zero scraping, zero unofficial libs).

Primary endpoints (verified against developers.facebook.com docs for Instagram Login):
- Authorize:          https://www.instagram.com/oauth/authorize
- Short-lived token:  https://api.instagram.com/oauth/access_token  (POST form-urlencoded)
- Long-lived token:   https://graph.instagram.com/access_token      (GET ig_exchange_token)
- Refresh token:      https://graph.instagram.com/refresh_access_token (GET ig_refresh_token)
- Graph API base:     https://graph.instagram.com/<META_GRAPH_API_VERSION>

Never mixes Facebook Login (`graph.facebook.com`) tokens or endpoints into Instagram Login.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from app.logging_setup import redact_text
from app.publishing.instagram_schemas import (
    INSTAGRAM_AUTH_MODE_LOGIN,
    INSTAGRAM_LOGIN_CAPABILITIES,
    SUPPORTED_PROFESSIONAL_ACCOUNT_TYPES,
    InstagramAccountProfile,
    InstagramContainerResult,
    InstagramPublishedMedia,
    InstagramPublishingProvider,
    InstagramReelMetadata,
    InstagramTokenBundle,
)
from app.publishing.schemas import PublishingProviderError

IG_OAUTH_AUTHORIZE_URL = "https://www.instagram.com/oauth/authorize"
IG_OAUTH_TOKEN_URL = "https://api.instagram.com/oauth/access_token"
IG_LONG_LIVED_TOKEN_URL = "https://graph.instagram.com/access_token"
IG_REFRESH_TOKEN_URL = "https://graph.instagram.com/refresh_access_token"
IG_GRAPH_HOST = "https://graph.instagram.com"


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


def _parse_meta_error(resp: httpx.Response, *, context: str) -> PublishingProviderError:
    err_code = 0
    err_subcode = 0
    err_type = ""
    msg = ""
    try:
        body = resp.json()
        err = body.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or "")
            err_code = int(err.get("code") or 0)
            err_subcode = int(err.get("error_subcode") or 0)
            err_type = str(err.get("type") or "")
        elif body.get("error_message"):
            msg = str(body.get("error_message") or "")
            err_type = str(body.get("error_type") or "")
    except Exception:
        msg = f"HTTP {resp.status_code} during {context}."

    msg = redact_text(msg)[:300]
    st = resp.status_code
    if err_code == 190 or st == 401 or err_type == "OAuthException":
        return PublishingProviderError(
            "instagram_oauth_invalid",
            f"Instagram authorization expired or invalid ({context}): {msg}",
            http_status=st,
            retryable=False,
            reauth_required=True,
            recommended_action="Reauthorize the Instagram professional account in /publishing → Instagram Accounts.",
        )
    if err_code in {10, 200} or st == 403:
        return PublishingProviderError(
            "instagram_permission_denied",
            f"Meta permission denied ({context}): {msg}",
            http_status=st,
            retryable=False,
            reauth_required=True,
            recommended_action="Ensure instagram_business_basic and instagram_business_content_publish permissions are granted and approved via Meta App Review (or account has an App Role in Development mode).",
        )
    if err_code in {4, 17, 32, 613} or st == 429:
        return PublishingProviderError(
            "instagram_rate_limit",
            f"Instagram API rate or publishing limit reached ({context}): {msg}",
            http_status=st,
            retryable=True,
            recommended_action="Wait before retrying (Instagram enforces rolling API rate and daily publishing caps).",
        )
    if err_subcode == 2207026 or "unsupported" in msg.lower():
        return PublishingProviderError(
            "instagram_unsupported_media",
            f"Instagram rejected video format ({context}): {msg}",
            http_status=st,
            retryable=False,
            recommended_action="Re-validate FFprobe video specs (MP4/MOV, H.264/HEVC, AAC 48 kHz, 9:16).",
        )
    return PublishingProviderError(
        f"instagram_api_error_{err_code or st}",
        f"Instagram API error during {context}: {msg}",
        http_status=st,
        retryable=st >= 500 or err_code in {1, 2},
        recommended_action="Check container status and retry safely — avoid duplicate publishing calls.",
    )


class InstagramLoginProvider(InstagramPublishingProvider):
    """Official Instagram API with Instagram Login (Business / Creator professional accounts)."""

    provider_id = "instagram"
    auth_mode = INSTAGRAM_AUTH_MODE_LOGIN

    def __init__(
        self,
        *,
        api_version: str = "v22.0",
        timeout_sec: float = 60.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.api_version = api_version.strip() or "v22.0"
        self.timeout_sec = max(5.0, float(timeout_sec))
        self._client = http_client

    @property
    def graph_base(self) -> str:
        return f"{IG_GRAPH_HOST}/{self.api_version}"

    def get_capabilities(self) -> dict[str, Any]:
        caps = dict(INSTAGRAM_LOGIN_CAPABILITIES)
        caps["api_version"] = self.api_version
        return caps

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
                f"Request timed out talking to Meta Instagram API ({type(exc).__name__}).",
                retryable=True,
                recommended_action="Reconcile container or recent media state before retrying to avoid duplicate Reels.",
            ) from exc
        except httpx.HTTPError as exc:
            raise PublishingProviderError(
                "network_error",
                f"Network error contacting Meta Instagram API ({type(exc).__name__}).",
                retryable=True,
                recommended_action="Verify internet connectivity and retry.",
            ) from exc

    def build_authorization_url(
        self,
        *,
        app_id: str,
        redirect_uri: str,
        state: str,
        scopes: tuple[str, ...],
    ) -> str:
        params = {
            "client_id": app_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": ",".join(scopes),
            "state": state,
        }
        return f"{IG_OAUTH_AUTHORIZE_URL}?{urlencode(params)}"

    def exchange_code_for_long_lived_token(
        self,
        *,
        app_id: str,
        app_secret: str,
        code: str,
        redirect_uri: str,
        scopes: tuple[str, ...],
    ) -> InstagramTokenBundle:
        # Per Meta docs: strip trailing "#_" if appended to authorization code.
        clean_code = str(code or "").split("#", 1)[0].strip()
        if not clean_code:
            raise PublishingProviderError("instagram_missing_code", "Empty authorization code received.")

        short_resp = self._request(
            "POST",
            IG_OAUTH_TOKEN_URL,
            data={
                "client_id": app_id,
                "client_secret": app_secret,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
                "code": clean_code,
            },
        )
        if short_resp.status_code != 200:
            raise _parse_meta_error(short_resp, context="oauth.short_lived_token")
        short_data = short_resp.json()
        short_tok = str(short_data.get("access_token") or "")
        user_id = str(short_data.get("user_id") or "")
        if not short_tok:
            raise PublishingProviderError("instagram_missing_token", "Meta token exchange returned no access_token.")

        # Exchange immediately for 60-day long-lived token.
        long_resp = self._request(
            "GET",
            IG_LONG_LIVED_TOKEN_URL,
            params={
                "grant_type": "ig_exchange_token",
                "client_secret": app_secret,
                "access_token": short_tok,
            },
        )
        if long_resp.status_code != 200:
            raise _parse_meta_error(long_resp, context="oauth.long_lived_token")
        long_data = long_resp.json()
        long_tok = str(long_data.get("access_token") or "")
        if not long_tok:
            raise PublishingProviderError("instagram_missing_token", "Meta long-lived token exchange returned no access_token.")

        raw_perms = short_data.get("permissions")
        if isinstance(raw_perms, list) and raw_perms:
            granted = tuple(str(p) for p in raw_perms)
        else:
            granted = scopes
        return InstagramTokenBundle(
            access_token=long_tok,
            expires_at_iso=_expires_iso(long_data.get("expires_in", 5_184_000)),
            scopes=granted,
            auth_mode=self.auth_mode,
            user_id=user_id,
            token_type=str(long_data.get("token_type") or "bearer"),
        )

    def refresh_long_lived_token(
        self,
        *,
        access_token: str,
        existing_scopes: tuple[str, ...],
    ) -> InstagramTokenBundle:
        resp = self._request(
            "GET",
            IG_REFRESH_TOKEN_URL,
            params={
                "grant_type": "ig_refresh_token",
                "access_token": access_token,
            },
        )
        if resp.status_code != 200:
            raise _parse_meta_error(resp, context="oauth.refresh_long_lived_token")
        data = resp.json()
        new_tok = str(data.get("access_token") or "")
        if not new_tok:
            raise PublishingProviderError("instagram_missing_token", "Meta refresh returned no access_token.")
        return InstagramTokenBundle(
            access_token=new_tok,
            expires_at_iso=_expires_iso(data.get("expires_in", 5_184_000)),
            scopes=existing_scopes,
            auth_mode=self.auth_mode,
            token_type=str(data.get("token_type") or "bearer"),
        )

    def discover_accounts(self, access_token: str) -> list[InstagramAccountProfile]:
        resp = self._request(
            "GET",
            f"{self.graph_base}/me",
            params={
                "fields": "user_id,id,username,name,account_type,profile_picture_url,followers_count,media_count",
            },
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code != 200:
            raise _parse_meta_error(resp, context="me.profile")
        item = resp.json()
        acct_type = str(item.get("account_type") or "").upper()
        ig_uid = str(item.get("user_id") or item.get("id") or "")
        username = str(item.get("username") or "")
        is_pro = acct_type in SUPPORTED_PROFESSIONAL_ACCOUNT_TYPES
        return [
            InstagramAccountProfile(
                external_account_id=ig_uid,
                username=username,
                display_name=str(item.get("name") or username or "Instagram Account"),
                account_type=acct_type or "UNKNOWN",
                profile_picture_url=str(item.get("profile_picture_url") or ""),
                followers_count=_safe_int(item.get("followers_count")),
                media_count=_safe_int(item.get("media_count")),
                is_professional=is_pro,
                raw_metadata={
                    "user_id": ig_uid,
                    "username": username,
                    "account_type": acct_type,
                    "api_version": self.api_version,
                },
            )
        ]

    def create_media_container(
        self,
        *,
        access_token: str,
        ig_user_id: str,
        video_url: str,
        metadata: InstagramReelMetadata,
    ) -> InstagramContainerResult:
        payload: dict[str, Any] = {
            "media_type": "REELS",
            "video_url": video_url,
            "caption": metadata.effective_caption(),
            "share_to_feed": bool(metadata.share_to_feed),
        }
        if metadata.cover_url:
            payload["cover_url"] = metadata.cover_url
        if metadata.thumb_offset_ms is not None:
            payload["thumb_offset"] = int(metadata.thumb_offset_ms)
        resp = self._request(
            "POST",
            f"{self.graph_base}/{ig_user_id}/media",
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json=payload,
        )
        if resp.status_code not in {200, 201}:
            raise _parse_meta_error(resp, context="media.create_container")
        data = resp.json()
        cid = str(data.get("id") or "")
        if not cid:
            raise PublishingProviderError("instagram_missing_container", "Meta did not return a container ID.")
        return InstagramContainerResult(container_id=cid, status_code="IN_PROGRESS", raw=data)

    def inspect_container_status(
        self,
        *,
        access_token: str,
        container_id: str,
    ) -> InstagramContainerResult:
        resp = self._request(
            "GET",
            f"{self.graph_base}/{container_id}",
            params={"fields": "id,status_code,status"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code != 200:
            raise _parse_meta_error(resp, context="media.container_status")
        data = resp.json()
        st = str(data.get("status_code") or "IN_PROGRESS").upper()
        detail = redact_text(str(data.get("status") or ""))[:300]
        return InstagramContainerResult(
            container_id=str(data.get("id") or container_id),
            status_code=st,
            status_detail=detail,
            raw=data,
        )

    def publish_media(
        self,
        *,
        access_token: str,
        ig_user_id: str,
        creation_id: str,
    ) -> InstagramPublishedMedia:
        resp = self._request(
            "POST",
            f"{self.graph_base}/{ig_user_id}/media_publish",
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json={"creation_id": creation_id},
        )
        if resp.status_code not in {200, 201}:
            raise _parse_meta_error(resp, context="media_publish")
        data = resp.json()
        mid = str(data.get("id") or "")
        if not mid:
            raise PublishingProviderError("instagram_missing_media_id", "Meta publish returned no media ID.")
        return InstagramPublishedMedia(media_id=mid, media_product_type="REELS")

    def retrieve_published_media(
        self,
        *,
        access_token: str,
        media_id: str,
    ) -> InstagramPublishedMedia:
        resp = self._request(
            "GET",
            f"{self.graph_base}/{media_id}",
            params={"fields": "id,media_type,media_product_type,permalink,timestamp,caption"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code != 200:
            raise _parse_meta_error(resp, context="media.retrieve")
        data = resp.json()
        return InstagramPublishedMedia(
            media_id=str(data.get("id") or media_id),
            permalink=str(data.get("permalink") or "") or None,
            media_type=str(data.get("media_type") or ""),
            media_product_type=str(data.get("media_product_type") or ""),
            timestamp=str(data.get("timestamp") or "") or None,
            caption=str(data.get("caption") or ""),
        )

    def list_recent_media(
        self,
        *,
        access_token: str,
        ig_user_id: str,
        limit: int = 10,
    ) -> list[InstagramPublishedMedia]:
        resp = self._request(
            "GET",
            f"{self.graph_base}/{ig_user_id}/media",
            params={
                "fields": "id,media_type,media_product_type,permalink,timestamp,caption",
                "limit": str(min(25, max(1, int(limit)))),
            },
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code != 200:
            raise _parse_meta_error(resp, context="media.list_recent")
        out: list[InstagramPublishedMedia] = []
        for item in resp.json().get("data") or []:
            out.append(
                InstagramPublishedMedia(
                    media_id=str(item.get("id") or ""),
                    permalink=str(item.get("permalink") or "") or None,
                    media_type=str(item.get("media_type") or ""),
                    media_product_type=str(item.get("media_product_type") or ""),
                    timestamp=str(item.get("timestamp") or "") or None,
                    caption=str(item.get("caption") or ""),
                )
            )
        return out
