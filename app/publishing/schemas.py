"""Typed contracts, enums, metadata validation, and PublishingProvider ABC for Phase 14."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

YOUTUBE_TITLE_MAX_CHARS = 100
YOUTUBE_DESCRIPTION_MAX_CHARS = 5000
YOUTUBE_TAGS_MAX_TOTAL_CHARS = 500
YOUTUBE_DEFAULT_CATEGORY_ID = "22"  # People & Blogs

YOUTUBE_CATEGORIES: dict[str, str] = {
    "1": "Film & Animation",
    "2": "Autos & Vehicles",
    "10": "Music",
    "17": "Sports",
    "20": "Gaming",
    "22": "People & Blogs",
    "23": "Comedy",
    "24": "Entertainment",
    "25": "News & Politics",
    "26": "Howto & Style",
    "27": "Education",
    "28": "Science & Technology",
}

MINIMAL_YOUTUBE_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)

EXTENDED_YOUTUBE_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/youtube.force-ssl",
)


class PrivacyStatus(str, Enum):
    PRIVATE = "private"
    UNLISTED = "unlisted"
    PUBLIC = "public"


class PublishingJobStatus(str, Enum):
    PENDING = "pending"
    UPLOADING = "uploading"
    PAUSED = "paused"
    UPLOADED = "uploaded"
    SCHEDULED = "scheduled"
    PUBLISHED = "published"
    FAILED = "failed"
    CANCELLED = "cancelled"
    NEEDS_ATTENTION = "needs_attention"


class ConnectionStatus(str, Enum):
    CONNECTED = "connected"
    EXPIRED = "expired"
    REVOKED = "revoked"
    ERROR = "error"
    DISCONNECTED = "disconnected"


class ChannelStatus(str, Enum):
    ACTIVE = "active"
    RESTRICTED = "restricted"
    REVOKED = "revoked"
    DISCONNECTED = "disconnected"
    ERROR = "error"


class PublishingProviderError(RuntimeError):
    """Structured external publishing provider error with safe user-facing guidance."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int | None = None,
        retryable: bool = False,
        recommended_action: str = "",
        reauth_required: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.retryable = retryable
        self.recommended_action = recommended_action
        self.reauth_required = reauth_required


def format_hashtags(tags: list[str], *, max_hashtags: int = 5) -> list[str]:
    """Derive clean YouTube hashtags from tags (preserves Unicode/Hindi letters)."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        cleaned = re.sub(r"[^\w\u0900-\u097F]+", "", str(raw or "").strip())
        if not cleaned or len(cleaned) < 2:
            continue
        low = cleaned.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(f"#{cleaned}")
        if len(out) >= max_hashtags:
            break
    return out


class YouTubeMetadata(BaseModel):
    """Validated official YouTube Data API v3 snippet/status metadata (Unicode/Hindi/Hinglish/emoji safe)."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=YOUTUBE_TITLE_MAX_CHARS)
    description: str = Field(default="", max_length=YOUTUBE_DESCRIPTION_MAX_CHARS)
    tags: list[str] = Field(default_factory=list, max_length=50)
    category_id: str = Field(default=YOUTUBE_DEFAULT_CATEGORY_ID, min_length=1, max_length=8)
    default_language: str = Field(default="en", min_length=2, max_length=16)
    default_audio_language: str | None = Field(default=None, max_length=16)
    made_for_kids: bool = False
    playlist_id: str | None = Field(default=None, max_length=64)
    recording_date: str | None = Field(default=None, max_length=40)
    append_hashtags: bool = False
    caption_language: str | None = Field(default=None, max_length=16)
    caption_name: str | None = Field(default=None, max_length=80)

    @field_validator("title")
    @classmethod
    def check_title(cls, v: str) -> str:
        cleaned = str(v or "").replace("\r", " ").replace("\n", " ").strip()
        if not cleaned:
            raise ValueError("Video title cannot be empty.")
        if "<" in cleaned or ">" in cleaned:
            raise ValueError("YouTube titles must not contain angle brackets (< or >).")
        if len(cleaned) > YOUTUBE_TITLE_MAX_CHARS:
            raise ValueError(f"YouTube title exceeds {YOUTUBE_TITLE_MAX_CHARS} characters.")
        return cleaned

    @field_validator("description")
    @classmethod
    def check_description(cls, v: str) -> str:
        cleaned = str(v or "").replace("\x00", "").strip()
        if len(cleaned) > YOUTUBE_DESCRIPTION_MAX_CHARS:
            raise ValueError(f"YouTube description exceeds {YOUTUBE_DESCRIPTION_MAX_CHARS} characters.")
        return cleaned

    @field_validator("tags")
    @classmethod
    def check_tags(cls, vals: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in vals:
            t = str(raw or "").replace("<", "").replace(">", "").strip()[:100]
            tl = t.lower()
            if not t or tl in seen:
                continue
            seen.add(tl)
            cleaned.append(t)
        total = sum(len(t) for t in cleaned) + max(0, len(cleaned) - 1)
        if total > YOUTUBE_TAGS_MAX_TOTAL_CHARS:
            raise ValueError(f"Combined tag length ({total}) exceeds YouTube's {YOUTUBE_TAGS_MAX_TOTAL_CHARS}-character limit.")
        return cleaned

    @field_validator("category_id")
    @classmethod
    def check_category(cls, v: str) -> str:
        cid = str(v or "").strip()
        if not cid.isdigit():
            raise ValueError(f"Invalid YouTube category_id: {v!r}")
        return cid

    def effective_description(self) -> str:
        desc = self.description
        if self.append_hashtags and self.tags:
            tags = format_hashtags(self.tags)
            missing = [h for h in tags if h.lower() not in desc.lower()]
            if missing:
                suffix = "\n\n" + " ".join(missing) if desc else " ".join(missing)
                if len(desc) + len(suffix) <= YOUTUBE_DESCRIPTION_MAX_CHARS:
                    desc = desc + suffix
        return desc


@dataclass(frozen=True)
class TokenBundle:
    access_token: str
    refresh_token: str | None
    expires_at_iso: str | None
    scopes: tuple[str, ...]
    token_type: str = "Bearer"


@dataclass(frozen=True)
class DiscoveredChannel:
    external_channel_id: str
    official_title: str
    handle: str = ""
    thumbnail_url: str = ""
    subscriber_count: int | None = None
    video_count: int | None = None
    view_count: int | None = None
    permissions: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResumableUploadStart:
    upload_uri: str
    expires_at_iso: str | None = None


@dataclass(frozen=True)
class UploadChunkOutcome:
    completed: bool
    next_byte_offset: int
    http_status: int
    external_video_id: str | None = None
    external_video_url: str | None = None


class PublishingProvider(ABC):
    """Extensible provider contract allowing Phase 15 platforms without rewriting queues/UI."""

    provider_id: str

    @abstractmethod
    def build_authorization_url(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        state: str,
        code_challenge: str,
        scopes: tuple[str, ...],
    ) -> str: ...

    @abstractmethod
    def exchange_code_for_tokens(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> TokenBundle: ...

    @abstractmethod
    def refresh_tokens(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        existing_scopes: tuple[str, ...],
    ) -> TokenBundle: ...

    @abstractmethod
    def revoke_token(self, token: str) -> bool: ...

    @abstractmethod
    def list_channels(self, access_token: str) -> list[DiscoveredChannel]: ...

    @abstractmethod
    def initiate_resumable_upload(
        self,
        *,
        access_token: str,
        metadata: YouTubeMetadata,
        privacy_status: PrivacyStatus,
        scheduled_publish_at: str | None,
        total_bytes: int,
        mime_type: str,
    ) -> ResumableUploadStart: ...

    @abstractmethod
    def upload_file_resumable(
        self,
        *,
        access_token: str,
        upload_uri: str,
        file_path: Path,
        start_offset: int,
        total_bytes: int,
        chunk_size_bytes: int,
        mime_type: str,
        on_progress: Callable[[int, int, float | None, float | None], None] | None = None,
        should_stop: Callable[[], str | None] | None = None,
    ) -> UploadChunkOutcome: ...

    @abstractmethod
    def probe_upload_status(
        self,
        *,
        access_token: str,
        upload_uri: str,
        total_bytes: int,
    ) -> UploadChunkOutcome: ...

    @abstractmethod
    def update_video(
        self,
        *,
        access_token: str,
        video_id: str,
        metadata: YouTubeMetadata | None = None,
        privacy_status: PrivacyStatus | None = None,
        scheduled_publish_at: str | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def get_video_status(self, *, access_token: str, video_id: str) -> dict[str, Any]: ...


# ------------------------------------------------------------------
# Strict REST API Request Schemas
# ------------------------------------------------------------------
class OAuthStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str | None = Field(default=None, max_length=64)
    connection_label: str = Field(default="", max_length=100)
    include_extended_scope: bool = False
    include_analytics_scope: bool = False


class RenameChannelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    local_alias: str = Field(min_length=1, max_length=100)


class ChannelCrossClientRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allow_cross_client: bool


class CreateMetadataTemplateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str | None = Field(default=None, max_length=64)
    name: str = Field(min_length=1, max_length=100)
    title_template: str = Field(default="", max_length=YOUTUBE_TITLE_MAX_CHARS)
    description_template: str = Field(default="", max_length=YOUTUBE_DESCRIPTION_MAX_CHARS)
    category_id: str = Field(default=YOUTUBE_DEFAULT_CATEGORY_ID, max_length=8)
    default_language: str = Field(default="en", max_length=16)
    tags: list[str] = Field(default_factory=list, max_length=50)
    default_privacy: PrivacyStatus = PrivacyStatus.PRIVATE
    made_for_kids: bool = False
    default_playlist_id: str | None = Field(default=None, max_length=64)


class PrePublishValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    media_asset_id: str = Field(min_length=1, max_length=64)
    channel_id: str = Field(min_length=1, max_length=64)
    client_id: str | None = Field(default=None, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)
    work_item_id: str | None = Field(default=None, max_length=64)
    render_revision_id: str | None = Field(default=None, max_length=64)
    delivery_package_id: str | None = Field(default=None, max_length=64)
    allow_long_form: bool = False


class CreatePublishingJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel_id: str = Field(min_length=1, max_length=64)
    media_asset_id: str = Field(min_length=1, max_length=64)
    client_id: str | None = Field(default=None, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)
    work_item_id: str | None = Field(default=None, max_length=64)
    render_revision_id: str | None = Field(default=None, max_length=64)
    delivery_package_id: str | None = Field(default=None, max_length=64)
    metadata: YouTubeMetadata
    privacy_status: PrivacyStatus = PrivacyStatus.PRIVATE
    public_publish_confirmed: bool = False
    scheduled_publish_at: str | None = Field(default=None, max_length=64)
    local_timezone: str = Field(default="UTC", max_length=64)
    thumbnail_rel_path: str | None = Field(default=None, max_length=240)
    caption_rel_path: str | None = Field(default=None, max_length=240)
    allow_long_form: bool = False
    start_immediately: bool = False
    idempotency_key: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def check_public_gate(self) -> "CreatePublishingJobRequest":
        if self.privacy_status == PrivacyStatus.PUBLIC and not self.public_publish_confirmed:
            raise ValueError("Public publishing requires explicit public_publish_confirmed=true.")
        return self


class UpdatePublishingJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metadata: YouTubeMetadata | None = None
    privacy_status: PrivacyStatus | None = None
    public_publish_confirmed: bool = False
    scheduled_publish_at: str | None = Field(default=None, max_length=64)
    local_timezone: str | None = Field(default=None, max_length=64)


class PublishNowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    privacy_status: PrivacyStatus = PrivacyStatus.PUBLIC
    public_publish_confirmed: bool = False


class MetadataSuggestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    media_asset_id: str = Field(min_length=1, max_length=64)
    work_item_id: str | None = Field(default=None, max_length=64)
    template_id: str | None = Field(default=None, max_length=64)
    use_local_ai: bool = False


class PublishingPolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=64)
    client_id: str | None = Field(default=None, max_length=64)
    enabled: bool = False
    auto_queue_approved: bool = False
    auto_suggest_metadata: bool = False
    default_channel_id: str | None = Field(default=None, max_length=64)
    default_template_id: str | None = Field(default=None, max_length=64)
    default_privacy: Literal["private", "unlisted", "public"] = "private"
    allow_scheduled_auto: bool = False
    require_public_confirmation: bool = True
