"""Typed contracts, capabilities, caption validation & request schemas for Phase 15 Instagram Reels publishing."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

INSTAGRAM_CAPTION_MAX_CHARS = 2200
INSTAGRAM_MAX_HASHTAGS = 30
INSTAGRAM_AUTH_MODE_LOGIN = "instagram_login"
INSTAGRAM_AUTH_MODE_FACEBOOK_FUTURE = "facebook_login"

# Official Instagram API with Instagram Login scopes (no Facebook Page required).
INSTAGRAM_LOGIN_SCOPES: tuple[str, ...] = (
    "instagram_business_basic",
    "instagram_business_content_publish",
)

SUPPORTED_PROFESSIONAL_ACCOUNT_TYPES: frozenset[str] = frozenset({"BUSINESS", "MEDIA_CREATOR", "CREATOR"})

# Explicit capability flags so CutVera never fakes YouTube-style private/scheduled publishing on Instagram.
INSTAGRAM_LOGIN_CAPABILITIES: dict[str, Any] = {
    "provider": "instagram",
    "auth_mode": INSTAGRAM_AUTH_MODE_LOGIN,
    "requires_facebook_page": False,
    "supports_reels": True,
    "supports_create_media_container": True,
    "supports_inspect_container_status": True,
    "supports_publish_media": True,
    "supports_retrieve_published_media": True,
    "supports_permalink": True,
    "supports_share_to_feed": True,
    "supports_cover_url": True,
    "supports_token_refresh": True,
    "supports_remote_revocation_api": False,
    "native_scheduling": False,
    "private_upload": False,
    "unlisted_upload": False,
    "resumable_direct_upload": False,
    "requires_public_media_url": True,
    "requires_human_public_confirmation": True,
}

_HASHTAG_RE = re.compile(r"(?<!\w)#([\w\u0900-\u097F]+)")


class InstagramJobStage(str, Enum):
    VALIDATING_MEDIA = "validating_media"
    PREPARING_MEDIA_DELIVERY = "preparing_media_delivery"
    CREATING_CONTAINER = "creating_container"
    PROCESSING_CONTAINER = "processing_container"
    READY_TO_PUBLISH = "ready_to_publish"
    AWAITING_APPROVAL = "awaiting_approval"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    FAILED = "failed"
    NEEDS_ATTENTION = "needs_attention"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


def extract_hashtags(text: str) -> list[str]:
    """Extract unique hashtags preserving Unicode / Hindi Devanagari characters."""
    out: list[str] = []
    seen: set[str] = set()
    for match in _HASHTAG_RE.finditer(str(text or "")):
        tag = f"#{match.group(1)}"
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            out.append(tag)
    return out


def normalize_hashtags(raw_tags: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_tags:
        cleaned = re.sub(r"[^\w\u0900-\u097F]+", "", str(raw or "").strip().lstrip("#"))
        if not cleaned:
            continue
        tag = f"#{cleaned}"
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            out.append(tag)
    return out


class InstagramReelMetadata(BaseModel):
    """Instagram Reels metadata — strictly separated from YouTube title/tags/category fields."""

    model_config = ConfigDict(extra="forbid")

    caption: str = Field(default="", max_length=INSTAGRAM_CAPTION_MAX_CHARS)
    hashtags: list[str] = Field(default_factory=list, max_length=INSTAGRAM_MAX_HASHTAGS)
    share_to_feed: bool = True
    cover_url: str | None = Field(default=None, max_length=1024)
    thumb_offset_ms: int | None = Field(default=None, ge=0, le=900_000)

    @field_validator("caption")
    @classmethod
    def clean_caption(cls, v: str) -> str:
        cleaned = str(v or "").replace("\x00", "").replace("\r\n", "\n").strip()
        tags = extract_hashtags(cleaned)
        if len(tags) > INSTAGRAM_MAX_HASHTAGS:
            raise ValueError(
                f"Caption contains {len(tags)} hashtags, exceeding Instagram's {INSTAGRAM_MAX_HASHTAGS}-hashtag limit."
            )
        return cleaned

    @field_validator("hashtags")
    @classmethod
    def clean_hashtags(cls, vals: list[str]) -> list[str]:
        return normalize_hashtags(vals)

    @field_validator("cover_url")
    @classmethod
    def validate_cover_url(cls, v: str | None) -> str | None:
        if v is None or not str(v).strip():
            return None
        cleaned = str(v).strip()
        parsed = urlparse(cleaned)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("Instagram cover_url must be a valid HTTPS URL.")
        return cleaned

    def effective_caption(self) -> str:
        """Combine caption body and explicit hashtags without exceeding platform limits."""
        base = self.caption
        existing_low = {h.lower() for h in extract_hashtags(base)}
        missing = [h for h in self.hashtags if h.lower() not in existing_low]
        if missing:
            suffix = ("\n\n" if base else "") + " ".join(missing)
            if len(base) + len(suffix) > INSTAGRAM_CAPTION_MAX_CHARS:
                raise ValueError(
                    f"Combined caption and hashtags ({len(base) + len(suffix)} chars) exceed Instagram's {INSTAGRAM_CAPTION_MAX_CHARS}-character limit."
                )
            base = base + suffix
        total_hashtags = extract_hashtags(base)
        if len(total_hashtags) > INSTAGRAM_MAX_HASHTAGS:
            raise ValueError(
                f"Total hashtags ({len(total_hashtags)}) exceed Instagram's {INSTAGRAM_MAX_HASHTAGS}-hashtag limit."
            )
        return base

    def validation_summary(self) -> dict[str, Any]:
        eff = self.effective_caption()
        tags = extract_hashtags(eff)
        return {
            "effective_caption": eff,
            "char_count": len(eff),
            "char_limit": INSTAGRAM_CAPTION_MAX_CHARS,
            "hashtag_count": len(tags),
            "hashtag_limit": INSTAGRAM_MAX_HASHTAGS,
            "hashtags": tags,
        }


@dataclass(frozen=True)
class InstagramTokenBundle:
    access_token: str
    expires_at_iso: str | None
    scopes: tuple[str, ...]
    auth_mode: str = INSTAGRAM_AUTH_MODE_LOGIN
    user_id: str = ""
    token_type: str = "bearer"


@dataclass(frozen=True)
class InstagramAccountProfile:
    external_account_id: str
    username: str
    display_name: str
    account_type: str
    profile_picture_url: str = ""
    followers_count: int | None = None
    media_count: int | None = None
    is_professional: bool = True
    raw_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InstagramContainerResult:
    container_id: str
    status_code: str
    status_detail: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InstagramPublishedMedia:
    media_id: str
    permalink: str | None = None
    media_type: str = ""
    media_product_type: str = ""
    timestamp: str | None = None
    caption: str = ""


class InstagramPublishingProvider(ABC):
    """Auth-mode-agnostic Instagram publishing provider (Instagram Login now; Facebook Login ready)."""

    provider_id: str = "instagram"
    auth_mode: str = INSTAGRAM_AUTH_MODE_LOGIN

    @abstractmethod
    def get_capabilities(self) -> dict[str, Any]: ...

    @abstractmethod
    def build_authorization_url(
        self,
        *,
        app_id: str,
        redirect_uri: str,
        state: str,
        scopes: tuple[str, ...],
    ) -> str: ...

    @abstractmethod
    def exchange_code_for_long_lived_token(
        self,
        *,
        app_id: str,
        app_secret: str,
        code: str,
        redirect_uri: str,
        scopes: tuple[str, ...],
    ) -> InstagramTokenBundle: ...

    @abstractmethod
    def refresh_long_lived_token(
        self,
        *,
        access_token: str,
        existing_scopes: tuple[str, ...],
    ) -> InstagramTokenBundle: ...

    @abstractmethod
    def discover_accounts(self, access_token: str) -> list[InstagramAccountProfile]: ...

    @abstractmethod
    def create_media_container(
        self,
        *,
        access_token: str,
        ig_user_id: str,
        video_url: str,
        metadata: InstagramReelMetadata,
    ) -> InstagramContainerResult: ...

    @abstractmethod
    def inspect_container_status(
        self,
        *,
        access_token: str,
        container_id: str,
    ) -> InstagramContainerResult: ...

    @abstractmethod
    def publish_media(
        self,
        *,
        access_token: str,
        ig_user_id: str,
        creation_id: str,
    ) -> InstagramPublishedMedia: ...

    @abstractmethod
    def retrieve_published_media(
        self,
        *,
        access_token: str,
        media_id: str,
    ) -> InstagramPublishedMedia: ...

    @abstractmethod
    def list_recent_media(
        self,
        *,
        access_token: str,
        ig_user_id: str,
        limit: int = 10,
    ) -> list[InstagramPublishedMedia]: ...


# ------------------------------------------------------------------
# Strict REST Request Schemas
# ------------------------------------------------------------------
class InstagramOAuthStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str | None = Field(default=None, max_length=64)
    connection_label: str = Field(default="", max_length=100)


class InstagramCaptionValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metadata: InstagramReelMetadata


class InstagramCaptionSuggestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    media_asset_id: str = Field(min_length=1, max_length=64)
    work_item_id: str | None = Field(default=None, max_length=64)
    template_id: str | None = Field(default=None, max_length=64)
    use_local_ai: bool = False


class InstagramValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: str = Field(min_length=1, max_length=64)
    media_asset_id: str = Field(min_length=1, max_length=64)
    client_id: str | None = Field(default=None, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)
    work_item_id: str | None = Field(default=None, max_length=64)
    render_revision_id: str | None = Field(default=None, max_length=64)
    delivery_package_id: str | None = Field(default=None, max_length=64)
    allow_long_form: bool = False


class CreateInstagramReelJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: str = Field(min_length=1, max_length=64)
    media_asset_id: str = Field(min_length=1, max_length=64)
    client_id: str | None = Field(default=None, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)
    work_item_id: str | None = Field(default=None, max_length=64)
    render_revision_id: str | None = Field(default=None, max_length=64)
    delivery_package_id: str | None = Field(default=None, max_length=64)
    metadata: InstagramReelMetadata
    allow_long_form: bool = False
    prepare_now: bool = True
    idempotency_key: str | None = Field(default=None, max_length=128)


class ConfirmInstagramPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    public_publish_confirmed: bool = False
    authorization_basis_confirmed: bool = False


class CreateInstagramTemplateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str | None = Field(default=None, max_length=64)
    name: str = Field(min_length=1, max_length=100)
    caption_template: str = Field(default="", max_length=INSTAGRAM_CAPTION_MAX_CHARS)
    hashtags: list[str] = Field(default_factory=list, max_length=INSTAGRAM_MAX_HASHTAGS)
