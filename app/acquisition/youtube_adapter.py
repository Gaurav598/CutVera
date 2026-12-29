"""Strict-compliance YouTube source reference & metadata adapter (NO scraping, NO downloading)."""

from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from app.acquisition.adapter_base import SourceAdapter
from app.acquisition.repository import AcquisitionRepository
from app.acquisition.schemas import (
    YOUTUBE_COMPLIANCE_NOTICE,
    AcquisitionState,
    AdapterDiagnostics,
    AvailabilityCheckResult,
    SourceInspectionResult,
    SourceType,
    SourceValidationResult,
    YouTubeSourceState,
)
from app.acquisition.url_security import redact_url_tokens
from app.logging_setup import redact_text

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
})

_YOUTUBE_ALTERNATIVES = [
    "Record your own stream locally in OBS Studio and connect CutVera's OBS adapter.",
    "Import an authorized recording or export via Media Library or local CLI import.",
    "Supply a separate, authorized direct HTTP/HLS media URL you have rights to process.",
]


def parse_youtube_video_id(raw_url: str) -> tuple[str | None, str]:
    """Extract an 11-char YouTube video ID without network requests or page scraping."""
    cleaned = str(raw_url or "").strip()
    if not cleaned:
        return None, "YouTube URL is empty."
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return None, "Malformed YouTube URL."
    if (parsed.scheme or "").lower() not in {"http", "https"}:
        return None, "YouTube URL must use http or https."
    host = (parsed.hostname or "").lower()
    if host not in _YOUTUBE_HOSTS:
        return None, f"Host '{host}' is not a recognized YouTube domain."
    path_parts = [p for p in (parsed.path or "").split("/") if p]
    vid: str | None = None
    if host == "youtu.be":
        if path_parts:
            vid = path_parts[0]
    elif path_parts and path_parts[0] == "watch":
        qs = parse_qs(parsed.query)
        vid = (qs.get("v") or [None])[0]
    elif len(path_parts) >= 2 and path_parts[0] in {"live", "shorts", "embed", "v"}:
        vid = path_parts[1]
    if not vid or not _VIDEO_ID_RE.match(vid):
        return None, "Could not extract a valid 11-character YouTube video ID from URL."
    return vid, "ok"


def classify_youtube_api_item(item: dict[str, Any] | None) -> tuple[YouTubeSourceState, dict[str, Any]]:
    """Map official YouTube Data API v3 `videos.list` payload honestly without inventing archive availability."""
    if not item:
        return YouTubeSourceState.UNAVAILABLE, {"reason": "Video not returned by YouTube Data API (deleted, unavailable, or private)."}
    snippet = item.get("snippet") or {}
    live_details = item.get("liveStreamingDetails") or {}
    lbc = str(snippet.get("liveBroadcastContent") or "none").lower()
    scheduled_start = live_details.get("scheduledStartTime")
    actual_start = live_details.get("actualStartTime")
    actual_end = live_details.get("actualEndTime")

    meta = {
        "title": str(snippet.get("title") or ""),
        "channel_title": str(snippet.get("channelTitle") or ""),
        "published_at": snippet.get("publishedAt"),
        "live_broadcast_content": lbc,
        "scheduled_start_time": scheduled_start,
        "actual_start_time": actual_start,
        "actual_end_time": actual_end,
        # Honest compliance note: actualEndTime NEVER proves a downloadable archive exists.
        "archive_download_status": "UNKNOWN_NOT_OFFICIAL_DOWNLOAD_API",
    }
    if lbc == "live" or (actual_start and not actual_end):
        return YouTubeSourceState.LIVE_NOW, meta
    if lbc == "upcoming" or (scheduled_start and not actual_start):
        return YouTubeSourceState.UPCOMING, meta
    if actual_end:
        return YouTubeSourceState.ENDED_ARCHIVE_STATUS_UNKNOWN, meta
    return YouTubeSourceState.NOT_CURRENTLY_LIVE, meta


class YouTubeReferenceAdapter(SourceAdapter):
    """Metadata-only YouTube adapter strictly compliant with YouTube Developer Policies.

    Never scrapes watch pages, extracts cookies, calls undocumented endpoints, or downloads media.
    """

    source_type = SourceType.YOUTUBE_REF

    def __init__(
        self,
        *,
        acq_repo: AcquisitionRepository,
        api_key_env: str = "YOUTUBE_API_KEY",
        timeout_sec: float = 10.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.acq_repo = acq_repo
        self.api_key_env = api_key_env
        self.timeout_sec = float(timeout_sec)
        self._http_client = http_client

    def _get_api_key(self) -> str:
        return os.environ.get(self.api_key_env, "").strip()

    def validate_source(self, source_ref: str, **kwargs: Any) -> SourceValidationResult:
        vid, reason = parse_youtube_video_id(source_ref)
        if vid is None:
            return SourceValidationResult(
                valid=False,
                source_type=self.source_type,
                error_code="invalid_youtube_url",
                message=reason,
                acquirable=False,
            )
        return SourceValidationResult(
            valid=True,
            source_type=self.source_type,
            source_identifier=vid,
            normalized_ref_redacted=f"https://www.youtube.com/watch?v={vid}",
            acquirable=False,
            message="Valid YouTube reference. Note: metadata inspection only — not a direct media download path.",
            warnings=[YOUTUBE_COMPLIANCE_NOTICE],
            metadata={"video_id": vid, "api_key_configured": bool(self._get_api_key())},
        )

    def _fetch_official_metadata(self, video_id: str) -> tuple[YouTubeSourceState, dict[str, Any]]:
        api_key = self._get_api_key()
        if not api_key:
            return YouTubeSourceState.METADATA_UNAVAILABLE, {
                "video_id": video_id,
                "api_key_configured": False,
                "note": f"Optional {self.api_key_env} not set; URL parsed locally without API verification.",
            }
        url = "https://www.googleapis.com/youtube/v3/videos"
        params = {
            "part": "snippet,liveStreamingDetails",
            "id": video_id,
            "key": api_key,
        }
        try:
            if self._http_client is not None:
                resp = self._http_client.get(url, params=params, timeout=self.timeout_sec)
            else:
                with httpx.Client(timeout=self.timeout_sec, follow_redirects=False) as client:
                    resp = client.get(url, params=params)
        except Exception as exc:
            return YouTubeSourceState.METADATA_UNAVAILABLE, {
                "video_id": video_id,
                "error": redact_text(type(exc).__name__, (api_key,)),
            }

        if resp.status_code in {401, 403}:
            body_text = ""
            try:
                body_text = resp.text[:400].lower()
            except Exception:
                pass
            if "quota" in body_text:
                return YouTubeSourceState.METADATA_UNAVAILABLE, {
                    "video_id": video_id,
                    "http_status": resp.status_code,
                    "reason": "youtube_api_quota_exceeded",
                }
            return YouTubeSourceState.PRIVATE_OR_AUTH_REQUIRED, {
                "video_id": video_id,
                "http_status": resp.status_code,
                "reason": "api_auth_or_permission_denied",
            }
        if resp.status_code == 404:
            return YouTubeSourceState.UNAVAILABLE, {"video_id": video_id, "http_status": 404}
        if resp.status_code != 200:
            return YouTubeSourceState.METADATA_UNAVAILABLE, {
                "video_id": video_id,
                "http_status": resp.status_code,
                "reason": "youtube_api_error",
            }
        try:
            payload = resp.json()
        except Exception:
            return YouTubeSourceState.METADATA_UNAVAILABLE, {"video_id": video_id, "reason": "invalid_json"}
        items = payload.get("items") or []
        return classify_youtube_api_item(items[0] if items else None)

    def inspect_source(self, source_ref: str, **kwargs: Any) -> SourceInspectionResult:
        val = self.validate_source(source_ref)
        if not val.valid:
            return SourceInspectionResult(
                source_type=self.source_type,
                source_identifier="",
                original_ref_redacted=redact_url_tokens(source_ref),
                availability_state=YouTubeSourceState.UNSUPPORTED.value,
                acquirable=False,
                explanation=val.message,
                alternatives=_YOUTUBE_ALTERNATIVES,
            )
        state, meta = self._fetch_official_metadata(val.source_identifier)
        return SourceInspectionResult(
            source_type=self.source_type,
            source_identifier=val.source_identifier,
            original_ref_redacted=val.normalized_ref_redacted,
            title=str(meta.get("title") or ""),
            availability_state=state.value,
            expected_format="youtube_reference_only",
            acquirable=False,
            explanation=YOUTUBE_COMPLIANCE_NOTICE,
            alternatives=_YOUTUBE_ALTERNATIVES,
            metadata=meta,
        )

    def check_availability(self, source_ref: str, **kwargs: Any) -> AvailabilityCheckResult:
        insp = self.inspect_source(source_ref)
        return AvailabilityCheckResult(
            source_type=self.source_type,
            availability_state=insp.availability_state,
            reachable=insp.availability_state not in {YouTubeSourceState.UNAVAILABLE.value, YouTubeSourceState.UNSUPPORTED.value},
            acquirable=False,
            resumable=False,
            message=YOUTUBE_COMPLIANCE_NOTICE,
        )

    def prepare_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.acq_repo.update_session(
            session["id"],
            status=AcquisitionState.UNSUPPORTED.value,
            error_code="youtube_reference_only",
            error_message=YOUTUBE_COMPLIANCE_NOTICE,
            event_type="unsupported_direct_download",
            event_message="YouTube URL stored as inspectable reference; direct download disabled for policy compliance.",
        )

    def start_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.prepare_acquisition(session)

    def get_acquisition_status(self, session_id: str) -> dict[str, Any]:
        return self.acq_repo.get_session(session_id) or {}

    def request_stop(self, session_id: str) -> dict[str, Any]:
        return self.acq_repo.get_session(session_id) or {}

    def recover_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.prepare_acquisition(session)

    def finalize_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.acq_repo.get_session(session["id"]) or {}

    def get_diagnostics(self) -> AdapterDiagnostics:
        has_key = bool(self._get_api_key())
        return AdapterDiagnostics(
            adapter_id="youtube_reference",
            source_type=self.source_type,
            available=True,
            status="OK" if has_key else "NOT CONFIGURED",
            summary=(
                "Official read-only YouTube Data API v3 metadata configured (no media download)."
                if has_key
                else f"URL parsing ready; optional {self.api_key_env} not configured (metadata returns METADATA_UNAVAILABLE)."
            ),
            capabilities={
                "url_parsing": True,
                "metadata_api_configured": has_key,
                "direct_media_download": False,
                "scraping": False,
            },
            limitations=[
                YOUTUBE_COMPLIANCE_NOTICE,
                "Google Data Portability API integration is intentionally out of scope for Phase 8.",
            ],
        )
