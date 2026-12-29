"""Unified Provider Capability Registry for Phase 16 (YouTube & Instagram Login).

Exposes actual runtime capabilities honestly — never invents native scheduling, private uploads,
or insights availability that a platform/auth-mode does not support.
"""

from __future__ import annotations

from typing import Any

from app.config import AppConfig


def get_provider_capabilities(config: AppConfig) -> dict[str, dict[str, Any]]:
    """Return authoritative runtime capability descriptors keyed by provider ID."""
    return {
        "youtube": {
            "provider": "youtube",
            "display_name": "YouTube",
            "auth_mode": "google_oauth_pkce",
            "upload": True,
            "resumable_direct_upload": True,
            "native_scheduling": True,
            "local_scheduled_execution": True,
            "private_upload": True,
            "unlisted_publish": True,
            "public_publish": True,
            "media_insights": True,
            "account_insights": True,
            "permalink": True,
            "media_status": True,
            "metadata_update": True,
            "cancellation": True,
            "requires_public_media_url": False,
            "requires_human_public_confirmation": True,
            "analytics_sources": [
                "YouTube Data API v3 videos.list?part=statistics (near-realtime public counters)",
                "YouTube Analytics API v2 reports (optional yt-analytics.readonly scope; 48-72h latency)",
            ],
            "analytics_latency_note": "YouTube Analytics API reports typically lag 48–72 hours; public counters are point-in-time snapshots.",
            "scheduling_note": "Uses official status.publishAt with privacyStatus='private' until release.",
        },
        "instagram": {
            "provider": "instagram",
            "display_name": "Instagram Reels",
            "auth_mode": "instagram_login",
            "api_version": config.instagram.graph_api_version,
            "upload": True,
            "resumable_direct_upload": False,
            "native_scheduling": False,
            "local_scheduled_execution": True,
            "private_upload": False,
            "unlisted_publish": False,
            "public_publish": True,
            "media_insights": True,
            "account_insights": True,
            "permalink": True,
            "media_status": True,
            "metadata_update": False,
            "cancellation": True,
            "requires_public_media_url": True,
            "requires_human_public_confirmation": True,
            "media_delivery_mode": config.instagram.media_delivery_mode,
            "analytics_sources": [
                f"Instagram Graph API {config.instagram.graph_api_version} /{ '{media_id}' }/insights (v22.0+ uses 'views', not deprecated 'plays')",
                f"Instagram Graph API {config.instagram.graph_api_version} /{ '{ig_user_id}' }/insights (account reach/followers where supported)",
            ],
            "analytics_latency_note": "Metric availability depends on professional account type, permissions, and Meta App Review access.",
            "scheduling_note": "Instagram Login exposes NO native publishAt parameter; scheduled Reels execute via CutVera's local UTC scheduler near execution time.",
        },
    }
