"""Unified Phase 14 PublishingService (OAuth, Channels, Upload Worker, Scheduler & AI Hooks)."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import AppConfig
from app.publishing.metadata import render_metadata_template, suggest_metadata_local_ai
from app.publishing.repository import PublishingRepository
from app.publishing.schemas import (
    EXTENDED_YOUTUBE_SCOPES,
    MINIMAL_YOUTUBE_SCOPES,
    ChannelStatus,
    ConnectionStatus,
    PrivacyStatus,
    PublishingJobStatus,
    PublishingProvider,
    PublishingProviderError,
    TokenBundle,
    YouTubeMetadata,
)
from app.publishing.validation import (
    _CAPTION_EXTS,
    _THUMB_EXTS,
    validate_for_youtube_publish,
    validate_optional_asset_path,
)
from app.publishing.vault import DpapiTokenVault, OAuthStateStore, TokenVault
from app.publishing.youtube_provider import YouTubePublishingProvider
from app.storage.database import Database


def _utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now_dt().isoformat()


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def normalize_utc_iso(raw: str | None) -> str | None:
    if not raw or not str(raw).strip():
        return None
    dt = _parse_iso(raw.strip())
    if dt is None:
        raise ValueError(f"Invalid ISO-8601 timestamp: {raw!r}")
    return dt.isoformat().replace("+00:00", "Z")


class PublishingService:
    """Cohesive coordinator reusing SQLite WAL, local DPAPI vault, and bounded single-upload worker."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: Database,
        base_dir: Path | None = None,
        provider: PublishingProvider | None = None,
        vault: TokenVault | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.base_dir = base_dir
        self.data_dir = config.resolved_data_dir(base_dir)
        self.originals_dir = config.resolved_media_originals_dir(base_dir)
        self.renders_dir = config.resolved_renders_dir(base_dir)
        self.deliveries_dir = config.resolved_deliveries_dir(base_dir)
        self.brands_dir = config.resolved_brands_dir(base_dir)
        self.repo = PublishingRepository(db)
        self.provider: PublishingProvider = provider or YouTubePublishingProvider(
            timeout_sec=config.publishing.upload_timeout_sec
        )
        self.vault: TokenVault = vault if vault is not None else DpapiTokenVault()
        self.state_store = OAuthStateStore(ttl_sec=600.0)

        self._lock = threading.Lock()
        self._stop_flags: dict[str, str] = {}  # job_id -> "pause" | "cancel"
        self._active_uploads: set[str] = set()
        self._scheduler_stop = threading.Event()
        self._scheduler_thread: threading.Thread | None = None
        self._instagram_due_handler: Any = None

    def set_instagram_due_handler(self, handler: Any) -> None:
        """Attach callback executed by this single UTC scheduler for due Instagram local-scheduled jobs."""
        self._instagram_due_handler = handler

    # ------------------------------------------------------------------
    # OAuth Credential Helpers (never exposed to API/UI/logs)
    # ------------------------------------------------------------------
    def oauth_credentials_configured(self) -> dict[str, Any]:
        cid = os.environ.get(self.config.publishing.oauth_client_id_env, "").strip()
        csec = os.environ.get(self.config.publishing.oauth_client_secret_env, "").strip()
        return {
            "configured": bool(cid and csec),
            "client_id_env": self.config.publishing.oauth_client_id_env,
            "client_secret_env": self.config.publishing.oauth_client_secret_env,
            "redirect_uri": f"http://{self.config.server.host}:{self.config.server.port}/api/publishing/oauth/callback",
            "cipher_scheme": self.vault.scheme,
        }

    def _get_oauth_client_creds(self) -> tuple[str, str]:
        cid = os.environ.get(self.config.publishing.oauth_client_id_env, "").strip()
        csec = os.environ.get(self.config.publishing.oauth_client_secret_env, "").strip()
        if not cid or not csec:
            raise PublishingProviderError(
                "oauth_not_configured",
                f"Google OAuth credentials are not set in .env ({self.config.publishing.oauth_client_id_env} / {self.config.publishing.oauth_client_secret_env}).",
                recommended_action="Create a Google Cloud OAuth 2.0 Web/Desktop Client, configure the loopback redirect URI, and add both variables to .env.",
            )
        return cid, csec

    def start_oauth_flow(
        self,
        *,
        client_id: str | None = None,
        connection_label: str = "",
        include_extended_scope: bool = False,
        include_analytics_scope: bool = False,
    ) -> dict[str, Any]:
        oauth_cid, _ = self._get_oauth_client_creds()
        redirect_uri = f"http://{self.config.server.host}:{self.config.server.port}/api/publishing/oauth/callback"
        scopes_list = list(EXTENDED_YOUTUBE_SCOPES if include_extended_scope else MINIMAL_YOUTUBE_SCOPES)
        if include_analytics_scope:
            scopes_list.append("https://www.googleapis.com/auth/yt-analytics.readonly")
        scopes = tuple(dict.fromkeys(scopes_list))
        pending = self.state_store.create(
            redirect_uri=redirect_uri,
            client_id=client_id,
            connection_label=connection_label,
            scopes=scopes,
        )
        auth_url = self.provider.build_authorization_url(
            client_id=oauth_cid,
            redirect_uri=redirect_uri,
            state=pending.state,
            code_challenge=pending.code_challenge,
            scopes=scopes,
        )
        return {
            "authorization_url": auth_url,
            "redirect_uri": redirect_uri,
            "scopes": list(scopes),
            "expires_in_sec": int(self.state_store.ttl_sec),
        }

    def _seal_token_bundle(self, bundle: TokenBundle) -> str:
        payload = json.dumps(
            {
                "access_token": bundle.access_token,
                "refresh_token": bundle.refresh_token,
                "expires_at_iso": bundle.expires_at_iso,
                "scopes": list(bundle.scopes),
            },
            separators=(",", ":"),
        )
        return self.vault.encrypt(payload)

    def _unseal_token_bundle(self, connection_secret: dict[str, Any]) -> TokenBundle:
        raw = self.vault.decrypt(str(connection_secret["token_ciphertext_b64"]))
        data = json.loads(raw)
        return TokenBundle(
            access_token=str(data["access_token"]),
            refresh_token=str(data["refresh_token"]) if data.get("refresh_token") else None,
            expires_at_iso=data.get("expires_at_iso"),
            scopes=tuple(str(s) for s in (data.get("scopes") or [])),
        )

    def complete_oauth_callback(self, *, code: str, state: str) -> dict[str, Any]:
        pending = self.state_store.consume(state)
        if pending is None:
            raise PublishingProviderError(
                "oauth_invalid_state",
                "Invalid, reused, or expired OAuth state parameter.",
                recommended_action="Restart the Connect YouTube Channel flow from CutVera.",
            )
        oauth_cid, oauth_csec = self._get_oauth_client_creds()
        bundle = self.provider.exchange_code_for_tokens(
            client_id=oauth_cid,
            client_secret=oauth_csec,
            code=code,
            redirect_uri=pending.redirect_uri,
            code_verifier=pending.code_verifier,
        )
        channels = self.provider.list_channels(bundle.access_token)
        cipher = self._seal_token_bundle(bundle)
        hint = channels[0].handle or channels[0].official_title if channels else ""
        conn = self.repo.create_or_update_connection(
            provider="youtube",
            client_id=pending.client_id,
            connection_label=pending.connection_label or (channels[0].official_title if channels else "YouTube Account"),
            account_hint=hint,
            granted_scopes=list(bundle.scopes or pending.scopes),
            cipher_scheme=self.vault.scheme,
            token_ciphertext_b64=cipher,
            access_token_expires_at=bundle.expires_at_iso,
            has_refresh_token=bool(bundle.refresh_token),
            status=ConnectionStatus.CONNECTED.value,
        )
        saved_channels: list[dict[str, Any]] = []
        for ch in channels:
            saved_channels.append(
                self.repo.upsert_channel(
                    connection_id=conn["id"],
                    provider="youtube",
                    client_id=pending.client_id,
                    external_channel_id=ch.external_channel_id,
                    official_title=ch.official_title,
                    handle=ch.handle,
                    thumbnail_url=ch.thumbnail_url,
                    subscriber_count=ch.subscriber_count,
                    video_count=ch.video_count,
                    view_count=ch.view_count,
                    permissions=ch.permissions,
                    status=ChannelStatus.ACTIVE.value,
                )
            )
        self.repo.append_event(
            entity_type="connection",
            entity_id=conn["id"],
            event_type="oauth_connected",
            next_state=ConnectionStatus.CONNECTED.value,
            message=f"Connected YouTube account with {len(saved_channels)} channel(s).",
        )
        return {"connection": conn, "channels": saved_channels}

    def get_valid_access_token(self, connection_id: str) -> str:
        secret = self.repo.get_connection_secret(connection_id)
        if secret is None:
            raise PublishingProviderError("connection_missing", "Publishing connection not found.", reauth_required=True)
        if secret["status"] in {"revoked", "disconnected"}:
            raise PublishingProviderError(
                "connection_revoked",
                f"Connection is {secret['status']}.",
                reauth_required=True,
                recommended_action="Reconnect the YouTube channel before publishing.",
            )
        bundle = self._unseal_token_bundle(secret)
        exp_dt = _parse_iso(bundle.expires_at_iso)
        if exp_dt is not None and (exp_dt - _utc_now_dt()).total_seconds() > 90:
            return bundle.access_token
        if not bundle.refresh_token:
            self.repo.update_connection_status(
                connection_id,
                status=ConnectionStatus.EXPIRED.value,
                error_code="token_expired",
                error_message="Access token expired and no refresh token is stored.",
            )
            raise PublishingProviderError("token_expired", "Access token expired; reconnect required.", reauth_required=True)
        oauth_cid, oauth_csec = self._get_oauth_client_creds()
        try:
            refreshed = self.provider.refresh_tokens(
                client_id=oauth_cid,
                client_secret=oauth_csec,
                refresh_token=bundle.refresh_token,
                existing_scopes=bundle.scopes,
            )
        except PublishingProviderError as exc:
            if exc.reauth_required:
                self.repo.update_connection_status(
                    connection_id,
                    status=ConnectionStatus.REVOKED.value,
                    error_code=exc.code,
                    error_message=exc.message,
                )
                self.repo.set_channels_status_for_connection(connection_id, ChannelStatus.REVOKED.value)
            raise
        new_cipher = self._seal_token_bundle(refreshed)
        self.repo.update_connection_status(
            connection_id,
            status=ConnectionStatus.CONNECTED.value,
            token_ciphertext_b64=new_cipher,
            access_token_expires_at=refreshed.expires_at_iso,
            has_refresh_token=bool(refreshed.refresh_token),
        )
        return refreshed.access_token

    def refresh_channel_status(self, channel_id: str) -> dict[str, Any]:
        ch = self.repo.get_channel(channel_id)
        if ch is None:
            raise KeyError("Channel not found.")
        access_tok = self.get_valid_access_token(ch["connection_id"])
        discovered = self.provider.list_channels(access_tok)
        matched = next((d for d in discovered if d.external_channel_id == ch["external_channel_id"]), None)
        if matched is None:
            self.repo.set_channels_status_for_connection(ch["connection_id"], ChannelStatus.RESTRICTED.value)
            return self.repo.get_channel(channel_id) or ch
        updated = self.repo.upsert_channel(
            connection_id=ch["connection_id"],
            provider="youtube",
            client_id=ch["client_id"],
            external_channel_id=matched.external_channel_id,
            official_title=matched.official_title,
            handle=matched.handle,
            thumbnail_url=matched.thumbnail_url,
            subscriber_count=matched.subscriber_count,
            video_count=matched.video_count,
            view_count=matched.view_count,
            permissions=matched.permissions,
            status=ChannelStatus.ACTIVE.value,
        )
        self.repo.append_event(entity_type="channel", entity_id=channel_id, event_type="status_refreshed", message="Channel metadata & permissions verified.")
        return updated

    def disconnect_connection(self, connection_id: str) -> dict[str, Any]:
        secret = self.repo.get_connection_secret(connection_id)
        if secret is None:
            raise KeyError("Connection not found.")
        revoked = False
        try:
            bundle = self._unseal_token_bundle(secret)
            revoked = self.provider.revoke_token(bundle.refresh_token or bundle.access_token)
        except Exception:
            revoked = False
        empty_cipher = self.vault.encrypt("{}")
        self.repo.update_connection_status(
            connection_id,
            status=ConnectionStatus.DISCONNECTED.value,
            token_ciphertext_b64=empty_cipher,
            has_refresh_token=False,
        )
        self.repo.set_channels_status_for_connection(connection_id, ChannelStatus.DISCONNECTED.value)
        self.repo.append_event(
            entity_type="connection",
            entity_id=connection_id,
            event_type="oauth_disconnected",
            previous_state=str(secret["status"]),
            next_state=ConnectionStatus.DISCONNECTED.value,
            message=f"Disconnected channel connection (remote_revoked={revoked}).",
        )
        return {"connection": self.repo.get_connection_public(connection_id), "remote_revoked": revoked}

    # ------------------------------------------------------------------
    # Validation, Metadata Suggestions & Job Creation
    # ------------------------------------------------------------------
    def validate_publish_target(self, **kwargs: Any) -> dict[str, Any]:
        ch = self.repo.get_channel(kwargs["channel_id"])
        if ch is None:
            raise KeyError("Publishing channel not found.")
        rep = validate_for_youtube_publish(
            db=self.db,
            ffprobe_path=self.config.ffmpeg.ffprobe_path,
            data_dir=self.data_dir,
            originals_dir=self.originals_dir,
            renders_dir=self.renders_dir,
            deliveries_dir=self.deliveries_dir,
            channel=ch,
            **{k: v for k, v in kwargs.items() if k != "channel_id"},
        )
        return rep.to_dict()

    def suggest_metadata(
        self,
        *,
        media_asset_id: str,
        work_item_id: str | None = None,
        template_id: str | None = None,
        use_local_ai: bool = False,
    ) -> dict[str, Any]:
        tpl = self.repo.get_template(template_id) if template_id else None
        fallback_title = ""
        project_name = ""
        client_name = ""
        excerpt = ""
        with self.db.read_connection() as conn:
            asset = conn.execute("SELECT original_filename FROM media_assets WHERE id = ?;", (media_asset_id,)).fetchone()
            if asset:
                fallback_title = Path(str(asset["original_filename"])).stem.replace("_", " ").strip()
            if work_item_id:
                wi = conn.execute(
                    """
                    SELECT w.title, w.transcript_id, w.resolved_start_sec, w.resolved_end_sec,
                           p.name AS proj_name, c.display_name AS client_name
                    FROM clip_work_items w
                    LEFT JOIN projects p ON p.id = w.project_id
                    LEFT JOIN clients c ON c.id = w.client_id
                    WHERE w.id = ?;
                    """,
                    (work_item_id,),
                ).fetchone()
                if wi:
                    fallback_title = str(wi["title"] or fallback_title)
                    project_name = str(wi["proj_name"] or "")
                    client_name = str(wi["client_name"] or "")
                    if wi["transcript_id"]:
                        segs = conn.execute(
                            "SELECT text FROM transcript_segments WHERE transcription_id = ? AND end_sec >= ? AND start_sec <= ? ORDER BY segment_index ASC LIMIT 12;",
                            (wi["transcript_id"], wi["resolved_start_sec"], wi["resolved_end_sec"]),
                        ).fetchall()
                        excerpt = " ".join(str(s["text"]) for s in segs)
        base = render_metadata_template(tpl, fallback_title=fallback_title, project_name=project_name, client_name=client_name)
        if use_local_ai:
            ai = suggest_metadata_local_ai(
                ollama_base_url=self.config.optional_ai.ollama_base_url,
                model_name=self.config.optional_ai.ollama_model,
                clip_title=base["title"],
                transcript_excerpt=excerpt,
            )
            if ai.get("title"):
                base["title"] = ai["title"]
            if ai.get("description") and not base["description"]:
                base["description"] = ai["description"]
            if ai.get("tags") and not base["tags"]:
                base["tags"] = ai["tags"]
            base["suggestion_source"] = ai["source"]
            base["suggestion_note"] = ai["note"]
        else:
            base["suggestion_source"] = "template" if tpl else "media_title"
            base["suggestion_note"] = "Edit and verify all fields before uploading."
        return base

    def create_publishing_job(
        self,
        *,
        channel_id: str,
        media_asset_id: str,
        metadata: YouTubeMetadata,
        privacy_status: PrivacyStatus = PrivacyStatus.PRIVATE,
        public_publish_confirmed: bool = False,
        scheduled_publish_at: str | None = None,
        local_timezone: str = "UTC",
        client_id: str | None = None,
        project_id: str | None = None,
        work_item_id: str | None = None,
        render_revision_id: str | None = None,
        delivery_package_id: str | None = None,
        thumbnail_rel_path: str | None = None,
        caption_rel_path: str | None = None,
        allow_long_form: bool = False,
        start_immediately: bool = False,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        if privacy_status == PrivacyStatus.PUBLIC and not public_publish_confirmed:
            raise ValueError("Public publishing requires explicit user confirmation (public_publish_confirmed=true).")
        ch = self.repo.get_channel(channel_id)
        if ch is None:
            raise KeyError("Publishing channel not found.")
        rep = validate_for_youtube_publish(
            db=self.db,
            ffprobe_path=self.config.ffmpeg.ffprobe_path,
            data_dir=self.data_dir,
            originals_dir=self.originals_dir,
            renders_dir=self.renders_dir,
            deliveries_dir=self.deliveries_dir,
            media_asset_id=media_asset_id,
            channel=ch,
            client_id=client_id,
            project_id=project_id,
            work_item_id=work_item_id,
            render_revision_id=render_revision_id,
            delivery_package_id=delivery_package_id,
            allow_long_form=allow_long_form,
        )
        if not rep.ready:
            raise ValueError(f"Pre-publish validation failed ({rep.summary}).")

        # Validate optional thumbnail/caption paths stay strictly contained.
        validate_optional_asset_path(thumbnail_rel_path, (self.brands_dir, self.renders_dir, self.data_dir), _THUMB_EXTS, "thumbnail")
        validate_optional_asset_path(caption_rel_path, (self.renders_dir, self.deliveries_dir, self.data_dir), _CAPTION_EXTS, "caption")

        norm_sched = normalize_utc_iso(scheduled_publish_at)
        idem = idempotency_key or hashlib.sha256(
            f"youtube|{ch['id']}|{rep.file_sha256 or media_asset_id}|{render_revision_id or ''}|{work_item_id or ''}".encode("utf-8")
        ).hexdigest()[:32]

        init_status = PublishingJobStatus.SCHEDULED.value if norm_sched else PublishingJobStatus.PENDING.value
        job, created = self.repo.create_job(
            {
                "idempotency_key": idem,
                "client_id": client_id or ch.get("client_id"),
                "project_id": project_id,
                "media_asset_id": media_asset_id,
                "work_item_id": work_item_id,
                "render_revision_id": render_revision_id,
                "delivery_package_id": delivery_package_id,
                "channel_id": channel_id,
                "source_file_rel_path": rep.resolved_rel_path,
                "source_file_sha256": rep.file_sha256,
                "thumbnail_rel_path": thumbnail_rel_path,
                "caption_rel_path": caption_rel_path,
                "status": init_status,
                "privacy_status": privacy_status.value,
                "public_publish_confirmed": public_publish_confirmed,
                "scheduled_publish_at": norm_sched,
                "local_timezone": local_timezone,
                "metadata": metadata.model_dump(mode="json"),
                "validation_report": rep.to_dict(),
                "total_bytes": rep.file_size_bytes,
                "max_retry_count": self.config.publishing.max_retries,
            }
        )
        if created:
            self.repo.append_event(
                entity_type="job",
                entity_id=job["id"],
                event_type="job_created",
                next_state=init_status,
                message=f"Queued YouTube upload ({privacy_status.value}) to '{ch['local_alias']}'.",
            )
            if start_immediately and not norm_sched:
                self.start_upload_async(job["id"])
        return job, created

    # ------------------------------------------------------------------
    # Resumable Upload Worker (bounded chunks, reconciliation, pause/cancel)
    # ------------------------------------------------------------------
    def start_upload_async(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            if len(self._active_uploads) >= self.config.publishing.max_concurrent_uploads:
                raise RuntimeError("Upload concurrency limit reached; job stays queued safely.")
            if job_id in self._active_uploads:
                return self.repo.get_job(job_id) or {}
            self._stop_flags.pop(job_id, None)
            self._active_uploads.add(job_id)

        def _worker() -> None:
            try:
                self.execute_upload_sync(job_id)
            finally:
                with self._lock:
                    self._active_uploads.discard(job_id)
                    self._stop_flags.pop(job_id, None)

        threading.Thread(target=_worker, name=f"ac-pub-{job_id[:8]}", daemon=True).start()
        return self.repo.get_job(job_id) or {}

    def execute_upload_sync(self, job_id: str) -> dict[str, Any]:
        job = self.repo.get_job(job_id)
        if job is None:
            raise KeyError("Publishing job not found.")
        if job["status"] in {"published", "cancelled"}:
            return job
        if job["privacy_status"] == "public" and not job["public_publish_confirmed"]:
            return self.repo.update_job(
                job_id,
                status=PublishingJobStatus.NEEDS_ATTENTION.value,
                error_code="public_confirmation_missing",
                error_message="Public publishing requires explicit user confirmation.",
            )

        ch = self.repo.get_channel(job["channel_id"])
        if ch is None or ch["status"] != "active" or ch["connection_status"] != "connected":
            return self.repo.update_job(
                job_id,
                status=PublishingJobStatus.NEEDS_ATTENTION.value,
                error_code="channel_disconnected",
                error_message="Destination channel is disconnected or revoked.",
                recommended_action="Reconnect the YouTube channel before resuming.",
            )

        # Re-check work-item approval before uploading/publishing (approval withdrawal protection!).
        if job.get("work_item_id"):
            with self.db.read_connection() as conn:
                wi = conn.execute("SELECT status FROM clip_work_items WHERE id = ?;", (job["work_item_id"],)).fetchone()
                if wi is not None and str(wi["status"]) in {"rejected", "revision_requested"}:
                    return self.repo.update_job(
                        job_id,
                        status=PublishingJobStatus.CANCELLED.value,
                        error_code="approval_withdrawn",
                        error_message=f"Source clip approval withdrawn (status={wi['status']}). Upload cancelled.",
                    )

        rel = job["source_file_rel_path"]
        cand_file = self.data_dir / rel
        if not cand_file.is_file():
            return self.repo.update_job(
                job_id,
                status=PublishingJobStatus.FAILED.value,
                error_code="file_missing",
                error_message="Source video file no longer exists on disk.",
            )
        total_bytes = cand_file.stat().st_size
        mime_type, _ = mimetypes.guess_type(cand_file.name)
        mime_type = mime_type or "video/mp4"
        metadata = YouTubeMetadata.model_validate(job["metadata"])
        privacy = PrivacyStatus(job["privacy_status"])
        sched = job.get("scheduled_publish_at")

        try:
            access_tok = self.get_valid_access_token(ch["connection_id"])
            self.repo.update_job(job_id, status=PublishingJobStatus.UPLOADING.value, error_code=None, error_message=None, total_bytes=total_bytes)

            # Reuse & reconcile existing resumable upload session before starting a new one!
            us = self.repo.get_upload_session_secret(job_id)
            upload_uri = ""
            start_offset = 0
            if us is not None and us["status"] in {"active", "paused"}:
                upload_uri = self.vault.decrypt(str(us["upload_uri_ciphertext_b64"]))
                probe = self.provider.probe_upload_status(
                    access_token=access_tok, upload_uri=upload_uri, total_bytes=total_bytes
                )
                if probe.completed and probe.external_video_id:
                    return self._finalize_uploaded(job, ch, access_tok, metadata, probe.external_video_id, probe.external_video_url)
                start_offset = probe.next_byte_offset
            else:
                init = self.provider.initiate_resumable_upload(
                    access_token=access_tok,
                    metadata=metadata,
                    privacy_status=privacy,
                    scheduled_publish_at=sched,
                    total_bytes=total_bytes,
                    mime_type=mime_type,
                )
                upload_uri = init.upload_uri
                self.repo.upsert_upload_session(
                    publishing_job_id=job_id,
                    cipher_scheme=self.vault.scheme,
                    upload_uri_ciphertext_b64=self.vault.encrypt(upload_uri),
                    chunk_size_bytes=self.config.publishing.chunk_size_bytes,
                    next_byte_offset=0,
                    total_bytes=total_bytes,
                    file_sha256=job["source_file_sha256"] or ("0" * 64),
                    status="active",
                    expires_at=init.expires_at_iso,
                )

            def _on_prog(sent: int, total: int, speed: float | None, eta: float | None) -> None:
                pct = round(min(100.0, (sent / max(1, total)) * 100.0), 2)
                self.repo.update_job(
                    job_id,
                    progress=pct,
                    bytes_uploaded=sent,
                    total_bytes=total,
                    upload_speed_bps=speed,
                    eta_sec=eta,
                )
                self.repo.upsert_upload_session(
                    publishing_job_id=job_id,
                    cipher_scheme=self.vault.scheme,
                    upload_uri_ciphertext_b64=self.vault.encrypt(upload_uri),
                    chunk_size_bytes=self.config.publishing.chunk_size_bytes,
                    next_byte_offset=sent,
                    total_bytes=total,
                    file_sha256=job["source_file_sha256"] or ("0" * 64),
                    status="active",
                    last_http_status=308,
                )

            def _should_stop() -> str | None:
                with self._lock:
                    return self._stop_flags.get(job_id)

            outcome = self.provider.upload_file_resumable(
                access_token=access_tok,
                upload_uri=upload_uri,
                file_path=cand_file,
                start_offset=start_offset,
                total_bytes=total_bytes,
                chunk_size_bytes=self.config.publishing.chunk_size_bytes,
                mime_type=mime_type,
                on_progress=_on_prog,
                should_stop=_should_stop,
            )

            if not outcome.completed:
                stop_reason = _should_stop()
                if stop_reason == "cancel":
                    self.repo.upsert_upload_session(
                        publishing_job_id=job_id, cipher_scheme=self.vault.scheme,
                        upload_uri_ciphertext_b64=self.vault.encrypt(upload_uri),
                        chunk_size_bytes=self.config.publishing.chunk_size_bytes,
                        next_byte_offset=outcome.next_byte_offset, total_bytes=total_bytes,
                        file_sha256=job["source_file_sha256"] or ("0" * 64), status="cancelled",
                    )
                    return self.repo.update_job(job_id, status=PublishingJobStatus.CANCELLED.value)
                self.repo.upsert_upload_session(
                    publishing_job_id=job_id, cipher_scheme=self.vault.scheme,
                    upload_uri_ciphertext_b64=self.vault.encrypt(upload_uri),
                    chunk_size_bytes=self.config.publishing.chunk_size_bytes,
                    next_byte_offset=outcome.next_byte_offset, total_bytes=total_bytes,
                    file_sha256=job["source_file_sha256"] or ("0" * 64), status="paused",
                )
                return self.repo.update_job(job_id, status=PublishingJobStatus.PAUSED.value, bytes_uploaded=outcome.next_byte_offset)

            vid = outcome.external_video_id or ""
            vurl = outcome.external_video_url or (f"https://www.youtube.com/watch?v={vid}" if vid else None)
            self.repo.upsert_upload_session(
                publishing_job_id=job_id, cipher_scheme=self.vault.scheme,
                upload_uri_ciphertext_b64=self.vault.encrypt(""),
                chunk_size_bytes=self.config.publishing.chunk_size_bytes,
                next_byte_offset=total_bytes, total_bytes=total_bytes,
                file_sha256=job["source_file_sha256"] or ("0" * 64),
                status="completed", last_http_status=outcome.http_status, reconciled_video_id=vid or None,
            )
            return self._finalize_uploaded(job, ch, access_tok, metadata, vid, vurl)
        except PublishingProviderError as exc:
            status = PublishingJobStatus.NEEDS_ATTENTION.value if exc.reauth_required else PublishingJobStatus.FAILED.value
            retries = int(job["retry_count"]) + (1 if exc.retryable else 0)
            self.repo.append_event(
                entity_type="job", entity_id=job_id, event_type="upload_error",
                previous_state=job["status"], next_state=status, message=exc.message,
                metadata={"code": exc.code, "http_status": exc.http_status},
            )
            return self.repo.update_job(
                job_id,
                status=status,
                retry_count=retries,
                error_code=exc.code,
                error_message=exc.message,
                recommended_action=exc.recommended_action,
            )

    def _finalize_uploaded(
        self,
        job: dict[str, Any],
        ch: dict[str, Any],
        access_tok: str,
        metadata: YouTubeMetadata,
        video_id: str,
        video_url: str | None,
    ) -> dict[str, Any]:
        # Optional post-upload thumbnail & playlist assignment (non-fatal warnings only).
        if video_id and job.get("thumbnail_rel_path") and hasattr(self.provider, "upload_thumbnail"):
            try:
                tp = validate_optional_asset_path(
                    job["thumbnail_rel_path"], (self.brands_dir, self.renders_dir, self.data_dir), _THUMB_EXTS, "thumbnail"
                )
                if tp:
                    mime = "image/png" if tp.suffix.lower() == ".png" else "image/jpeg"
                    self.provider.upload_thumbnail(access_token=access_tok, video_id=video_id, thumb_path=tp, mime_type=mime)  # type: ignore[attr-defined]
            except Exception as exc:
                self.repo.append_event(entity_type="job", entity_id=job["id"], event_type="thumbnail_warning", message=f"Thumbnail upload skipped: {type(exc).__name__}")
        if video_id and metadata.playlist_id and hasattr(self.provider, "add_to_playlist"):
            try:
                self.provider.add_to_playlist(access_token=access_tok, video_id=video_id, playlist_id=metadata.playlist_id)  # type: ignore[attr-defined]
            except Exception as exc:
                self.repo.append_event(entity_type="job", entity_id=job["id"], event_type="playlist_warning", message=f"Playlist add skipped: {type(exc).__name__}")

        final_st = (
            PublishingJobStatus.SCHEDULED.value
            if job.get("scheduled_publish_at")
            else (
                PublishingJobStatus.PUBLISHED.value
                if (job["privacy_status"] == "public" and job["public_publish_confirmed"])
                else PublishingJobStatus.UPLOADED.value
            )
        )
        now_iso = _utc_now_iso()
        updated = self.repo.update_job(
            job["id"],
            status=final_st,
            external_video_id=video_id or None,
            external_video_url=video_url,
            progress=100.0,
            bytes_uploaded=int(job["total_bytes"]),
            eta_sec=0.0,
            error_code=None,
            error_message=None,
            published_at=now_iso if final_st == PublishingJobStatus.PUBLISHED.value else None,
        )
        self.repo.append_event(
            entity_type="job", entity_id=job["id"], event_type="upload_completed",
            previous_state="uploading", next_state=final_st,
            message=f"Video uploaded to YouTube ({final_st}) on '{ch['local_alias']}'.",
            metadata={"video_id": video_id, "privacy": job["privacy_status"]},
        )
        return updated

    def request_pause(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            self._stop_flags[job_id] = "pause"
        job = self.repo.get_job(job_id)
        if job and job["status"] == "pending":
            return self.repo.update_job(job_id, status=PublishingJobStatus.PAUSED.value)
        return job or {}

    def request_cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            self._stop_flags[job_id] = "cancel"
        job = self.repo.get_job(job_id)
        if job is None:
            raise KeyError("Publishing job not found.")
        if job["status"] in {"pending", "paused", "scheduled", "failed", "needs_attention"}:
            self.repo.append_event(entity_type="job", entity_id=job_id, event_type="job_cancelled", previous_state=job["status"], next_state="cancelled")
            return self.repo.update_job(job_id, status=PublishingJobStatus.CANCELLED.value)
        return job

    def publish_now(self, job_id: str, *, privacy_status: PrivacyStatus, public_publish_confirmed: bool) -> dict[str, Any]:
        if privacy_status == PrivacyStatus.PUBLIC and not public_publish_confirmed:
            raise ValueError("Explicit confirmation is required before publishing publicly.")
        job = self.repo.get_job(job_id)
        if job is None:
            raise KeyError("Publishing job not found.")
        if not job.get("external_video_id"):
            self.repo.update_job(
                job_id,
                privacy_status=privacy_status.value,
                public_publish_confirmed=public_publish_confirmed,
                scheduled_publish_at=None,
            )
            return self.start_upload_async(job_id)
        ch = self.repo.get_channel(job["channel_id"])
        if ch is None:
            raise KeyError("Channel not found.")
        access_tok = self.get_valid_access_token(ch["connection_id"])
        self.provider.update_video(
            access_token=access_tok,
            video_id=job["external_video_id"],
            privacy_status=privacy_status,
        )
        new_st = PublishingJobStatus.PUBLISHED.value if privacy_status == PrivacyStatus.PUBLIC else PublishingJobStatus.UPLOADED.value
        updated = self.repo.update_job(
            job_id,
            status=new_st,
            privacy_status=privacy_status.value,
            public_publish_confirmed=public_publish_confirmed,
            scheduled_publish_at=None,
            published_at=_utc_now_iso() if new_st == PublishingJobStatus.PUBLISHED.value else None,
        )
        self.repo.append_event(entity_type="job", entity_id=job_id, event_type="privacy_updated", next_state=new_st, message=f"Updated YouTube privacy to {privacy_status.value}.")
        return updated

    # ------------------------------------------------------------------
    # Persistent Scheduler & Crash Recovery
    # ------------------------------------------------------------------
    def recover_on_startup(self) -> list[str]:
        return self.repo.recover_interrupted_uploads()

    def process_due_scheduled_once(self) -> list[str]:
        now_iso = _utc_now_iso()
        triggered: list[str] = []
        for job in self.repo.list_due_scheduled_jobs(now_iso):
            if job.get("provider") == "instagram":
                if self._instagram_due_handler is not None:
                    self._instagram_due_handler(job)
                    triggered.append(job["id"])
                continue
            if job.get("external_video_id"):
                # Already uploaded privately with YouTube publishAt; check status.
                self.repo.update_job(job["id"], status=PublishingJobStatus.PUBLISHED.value, published_at=now_iso)
                triggered.append(job["id"])
            else:
                try:
                    self.start_upload_async(job["id"])
                    triggered.append(job["id"])
                except RuntimeError:
                    break
        return triggered

    def start_scheduler(self) -> None:
        if self._scheduler_thread is not None and self._scheduler_thread.is_alive():
            return
        self._scheduler_stop.clear()

        def _loop() -> None:
            while not self._scheduler_stop.wait(self.config.publishing.scheduler_poll_sec):
                try:
                    self.process_due_scheduled_once()
                except Exception:
                    pass

        self._scheduler_thread = threading.Thread(target=_loop, name="ac-pub-scheduler", daemon=True)
        self._scheduler_thread.start()

    def stop_scheduler(self) -> None:
        self._scheduler_stop.set()

    # ------------------------------------------------------------------
    # Phase 7/13 AI-to-YouTube Policy Hook (never bypasses approval!)
    # ------------------------------------------------------------------
    def apply_project_policy_for_approved_asset(
        self,
        *,
        project_id: str,
        media_asset_id: str,
        work_item_id: str | None = None,
        render_revision_id: str | None = None,
    ) -> dict[str, Any] | None:
        policy = self.repo.get_policy(project_id)
        if not policy or not policy["enabled"] or not policy["auto_queue_approved"]:
            return None
        if not policy["default_channel_id"]:
            return None
        # Default policy NEVER auto-publishes publicly!
        privacy = PrivacyStatus.PRIVATE
        suggested = self.suggest_metadata(
            media_asset_id=media_asset_id,
            work_item_id=work_item_id,
            template_id=policy["default_template_id"],
            use_local_ai=bool(policy["auto_suggest_metadata"]),
        )
        meta = YouTubeMetadata(
            title=suggested["title"] or "CutVera Clip",
            description=suggested.get("description", ""),
            tags=suggested.get("tags", []),
            category_id=str(suggested.get("category_id") or "22"),
            default_language=str(suggested.get("default_language") or "en"),
            made_for_kids=bool(suggested.get("made_for_kids", False)),
            playlist_id=suggested.get("playlist_id"),
        )
        job, _ = self.create_publishing_job(
            channel_id=policy["default_channel_id"],
            media_asset_id=media_asset_id,
            work_item_id=work_item_id,
            render_revision_id=render_revision_id,
            client_id=policy["client_id"],
            project_id=project_id,
            metadata=meta,
            privacy_status=privacy,
            public_publish_confirmed=False,
            start_immediately=False,
        )
        return job
