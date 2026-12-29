"""Unified Phase 15 Instagram Reels publishing coordinator reusing Phase 14 vault, repository & policies."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.config import AppConfig
from app.publishing.instagram_provider import InstagramLoginProvider
from app.publishing.instagram_schemas import (
    INSTAGRAM_AUTH_MODE_LOGIN,
    INSTAGRAM_CAPTION_MAX_CHARS,
    INSTAGRAM_LOGIN_SCOPES,
    InstagramJobStage,
    InstagramPublishingProvider,
    InstagramReelMetadata,
    InstagramTokenBundle,
)
from app.publishing.instagram_validation import validate_for_instagram_reels
from app.publishing.media_delivery import (
    TemporaryMediaDeliveryProvider,
    build_media_delivery_provider,
)
from app.publishing.metadata import suggest_metadata_local_ai
from app.publishing.repository import PublishingRepository
from app.publishing.schemas import (
    ChannelStatus,
    ConnectionStatus,
    PublishingProviderError,
)
from app.publishing.vault import DpapiTokenVault, OAuthStateStore, TokenVault
from app.storage.database import Database


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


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


class InstagramPublishingService:
    """Reuses PublishingRepository, DPAPI vault, OAuthStateStore, and single-worker publishing conventions."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: Database,
        base_dir: Path | None = None,
        provider: InstagramPublishingProvider | None = None,
        vault: TokenVault | None = None,
        media_delivery: TemporaryMediaDeliveryProvider | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.base_dir = base_dir
        self.data_dir = config.resolved_data_dir(base_dir)
        self.originals_dir = config.resolved_media_originals_dir(base_dir)
        self.renders_dir = config.resolved_renders_dir(base_dir)
        self.deliveries_dir = config.resolved_deliveries_dir(base_dir)
        self.repo = PublishingRepository(db)
        self.provider: InstagramPublishingProvider = provider or InstagramLoginProvider(
            api_version=os.environ.get("META_GRAPH_API_VERSION", config.instagram.graph_api_version)
        )
        self.vault: TokenVault = vault if vault is not None else DpapiTokenVault()
        self.media_delivery: TemporaryMediaDeliveryProvider = (
            media_delivery if media_delivery is not None else build_media_delivery_provider(config, db, base_dir)
        )
        self.state_store = OAuthStateStore(ttl_sec=600.0)
        self._lock = threading.Lock()
        self._active_polls: set[str] = set()

    # ------------------------------------------------------------------
    # Configuration & Diagnostics
    # ------------------------------------------------------------------
    def oauth_credentials_configured(self) -> dict[str, Any]:
        ig = self.config.instagram
        app_id = os.environ.get(ig.app_id_env, "").strip()
        app_sec = os.environ.get(ig.app_secret_env, "").strip()
        redir = os.environ.get(ig.redirect_uri_env, "").strip()
        return {
            "configured": bool(app_id and app_sec and redir),
            "app_id_env": ig.app_id_env,
            "app_secret_env": ig.app_secret_env,
            "redirect_uri_env": ig.redirect_uri_env,
            "redirect_uri": redir,
            "graph_api_version": os.environ.get("META_GRAPH_API_VERSION", ig.graph_api_version),
            "auth_mode": self.provider.auth_mode,
            "cipher_scheme": self.vault.scheme,
            "scopes": list(INSTAGRAM_LOGIN_SCOPES),
            "media_delivery": self.media_delivery.get_diagnostics(),
            "capabilities": self.provider.get_capabilities(),
        }

    def _get_meta_creds(self) -> tuple[str, str, str]:
        ig = self.config.instagram
        app_id = os.environ.get(ig.app_id_env, "").strip()
        app_sec = os.environ.get(ig.app_secret_env, "").strip()
        redir = os.environ.get(ig.redirect_uri_env, "").strip()
        if not app_id or not app_sec or not redir:
            raise PublishingProviderError(
                "instagram_oauth_not_configured",
                f"Meta Instagram credentials are incomplete in .env ({ig.app_id_env} / {ig.app_secret_env} / {ig.redirect_uri_env}).",
                recommended_action="Configure a Business-type Meta App with Instagram Login and add all three variables to .env. See docs/INSTAGRAM_PUBLISHING_SETUP.md.",
            )
        return app_id, app_sec, redir

    # ------------------------------------------------------------------
    # OAuth Flow (Instagram Login — No Facebook Page Required)
    # ------------------------------------------------------------------
    def start_oauth_flow(self, *, client_id: str | None = None, connection_label: str = "") -> dict[str, Any]:
        app_id, _sec, redir = self._get_meta_creds()
        pending = self.state_store.create(
            redirect_uri=redir,
            client_id=client_id,
            connection_label=connection_label,
            scopes=INSTAGRAM_LOGIN_SCOPES,
        )
        auth_url = self.provider.build_authorization_url(
            app_id=app_id,
            redirect_uri=redir,
            state=pending.state,
            scopes=INSTAGRAM_LOGIN_SCOPES,
        )
        return {
            "authorization_url": auth_url,
            "redirect_uri": redir,
            "scopes": list(INSTAGRAM_LOGIN_SCOPES),
            "auth_mode": self.provider.auth_mode,
            "expires_in_sec": int(self.state_store.ttl_sec),
        }

    def _seal_token_bundle(self, bundle: InstagramTokenBundle) -> str:
        payload = json.dumps(
            {
                "access_token": bundle.access_token,
                "expires_at_iso": bundle.expires_at_iso,
                "scopes": list(bundle.scopes),
                "auth_mode": bundle.auth_mode,
                "user_id": bundle.user_id,
            },
            separators=(",", ":"),
        )
        return self.vault.encrypt(payload)

    def _unseal_token_bundle(self, conn_secret: dict[str, Any]) -> InstagramTokenBundle:
        raw = self.vault.decrypt(str(conn_secret["token_ciphertext_b64"]))
        data = json.loads(raw)
        if not data.get("access_token"):
            raise PublishingProviderError("token_missing", "Stored Instagram token bundle is empty.", reauth_required=True)
        return InstagramTokenBundle(
            access_token=str(data["access_token"]),
            expires_at_iso=data.get("expires_at_iso"),
            scopes=tuple(str(s) for s in (data.get("scopes") or [])),
            auth_mode=str(data.get("auth_mode") or INSTAGRAM_AUTH_MODE_LOGIN),
            user_id=str(data.get("user_id") or ""),
        )

    def complete_oauth_callback(self, *, code: str, state: str) -> dict[str, Any]:
        pending = self.state_store.consume(state)
        if pending is None:
            raise PublishingProviderError(
                "oauth_invalid_state",
                "Invalid, reused, or expired Meta OAuth state parameter.",
                recommended_action="Restart the Connect Instagram Account flow from CutVera.",
            )
        app_id, app_sec, redir = self._get_meta_creds()
        bundle = self.provider.exchange_code_for_long_lived_token(
            app_id=app_id,
            app_secret=app_sec,
            code=code,
            redirect_uri=pending.redirect_uri or redir,
            scopes=pending.scopes,
        )
        accounts = self.provider.discover_accounts(bundle.access_token)
        if not accounts:
            raise PublishingProviderError(
                "instagram_no_account",
                "No Instagram professional account could be retrieved for this authorization.",
                recommended_action="Ensure you authorized a Business or Creator Instagram account.",
            )
        # Enforce professional-only restriction honestly!
        unsupported = [a for a in accounts if not a.is_professional]
        if len(unsupported) == len(accounts):
            raise PublishingProviderError(
                "instagram_personal_account_unsupported",
                f"Account '@{unsupported[0].username}' is type '{unsupported[0].account_type}', which is NOT supported by Meta's official Reels publishing API.",
                recommended_action="Convert the Instagram account to a Professional (Business or Creator) account in the Instagram app, then reconnect.",
            )

        cipher = self._seal_token_bundle(bundle)
        pro_accounts = [a for a in accounts if a.is_professional]
        hint = f"@{pro_accounts[0].username}" if pro_accounts[0].username else pro_accounts[0].display_name
        conn = self.repo.create_or_update_connection(
            provider="instagram",
            auth_mode=bundle.auth_mode,
            client_id=pending.client_id,
            connection_label=pending.connection_label or hint,
            account_subject=pro_accounts[0].external_account_id,
            account_hint=hint,
            granted_scopes=list(bundle.scopes),
            cipher_scheme=self.vault.scheme,
            token_ciphertext_b64=cipher,
            access_token_expires_at=bundle.expires_at_iso,
            has_refresh_token=True,  # Long-lived IG tokens refresh via ig_refresh_token
            status=ConnectionStatus.CONNECTED.value,
        )
        saved_accounts: list[dict[str, Any]] = []
        caps = self.provider.get_capabilities()
        for acct in pro_accounts:
            saved = self.repo.upsert_channel(
                connection_id=conn["id"],
                provider="instagram",
                auth_mode=bundle.auth_mode,
                account_type=acct.account_type,
                client_id=pending.client_id,
                external_channel_id=acct.external_account_id,
                official_title=acct.display_name,
                handle=acct.username,
                thumbnail_url=acct.profile_picture_url,
                subscriber_count=acct.followers_count,
                video_count=acct.media_count,
                permissions={"scopes": list(bundle.scopes), "account_type": acct.account_type},
                status=ChannelStatus.ACTIVE.value,
            )
            self.repo.upsert_account_capabilities(
                channel_id=saved["id"],
                provider="instagram",
                auth_mode=bundle.auth_mode,
                account_type=acct.account_type,
                api_version=str(caps.get("api_version") or self.config.instagram.graph_api_version),
                capabilities=caps,
                profile=acct.raw_metadata,
            )
            saved_accounts.append(saved)

        self.repo.append_event(
            entity_type="connection",
            entity_id=conn["id"],
            event_type="instagram_oauth_connected",
            next_state=ConnectionStatus.CONNECTED.value,
            message=f"Connected {len(saved_accounts)} Instagram professional account(s) ({bundle.auth_mode}).",
        )
        return {"connection": conn, "accounts": saved_accounts}

    def get_valid_access_token(self, connection_id: str) -> str:
        secret = self.repo.get_connection_secret(connection_id)
        if secret is None:
            raise PublishingProviderError("connection_missing", "Instagram connection not found.", reauth_required=True)
        if secret["status"] in {"revoked", "disconnected"}:
            raise PublishingProviderError("connection_revoked", f"Connection is {secret['status']}.", reauth_required=True)
        bundle = self._unseal_token_bundle(secret)
        exp_dt = _parse_iso(bundle.expires_at_iso)
        if exp_dt is not None:
            remaining = (exp_dt - _utc_now()).total_seconds()
            if remaining <= 0:
                self.repo.update_connection_status(
                    connection_id,
                    status=ConnectionStatus.EXPIRED.value,
                    error_code="token_expired",
                    error_message="Instagram long-lived access token expired.",
                )
                self.repo.set_channels_status_for_connection(connection_id, ChannelStatus.REVOKED.value)
                raise PublishingProviderError("token_expired", "Instagram token expired; reauthorize required.", reauth_required=True)
            # Refresh proactively when < 7 days left.
            if remaining < 7 * 86_400:
                try:
                    refreshed = self.provider.refresh_long_lived_token(
                        access_token=bundle.access_token, existing_scopes=bundle.scopes
                    )
                    self.repo.update_connection_status(
                        connection_id,
                        status=ConnectionStatus.CONNECTED.value,
                        token_ciphertext_b64=self._seal_token_bundle(refreshed),
                        access_token_expires_at=refreshed.expires_at_iso,
                        has_refresh_token=True,
                    )
                    return refreshed.access_token
                except PublishingProviderError as exc:
                    if exc.reauth_required:
                        self.repo.update_connection_status(
                            connection_id, status=ConnectionStatus.REVOKED.value,
                            error_code=exc.code, error_message=exc.message,
                        )
                        self.repo.set_channels_status_for_connection(connection_id, ChannelStatus.REVOKED.value)
                        raise
        return bundle.access_token

    def refresh_account(self, account_id: str) -> dict[str, Any]:
        acct = self.repo.get_channel(account_id)
        if acct is None or acct["provider"] != "instagram":
            raise KeyError("Instagram account not found.")
        tok = self.get_valid_access_token(acct["connection_id"])
        profiles = self.provider.discover_accounts(tok)
        matched = next((p for p in profiles if p.external_account_id == acct["external_channel_id"]), None)
        if matched is None:
            self.repo.set_channels_status_for_connection(acct["connection_id"], ChannelStatus.RESTRICTED.value)
            return self.repo.get_channel(account_id) or acct
        status = ChannelStatus.ACTIVE.value if matched.is_professional else ChannelStatus.RESTRICTED.value
        updated = self.repo.upsert_channel(
            connection_id=acct["connection_id"],
            provider="instagram",
            auth_mode=acct["auth_mode"],
            account_type=matched.account_type,
            client_id=acct["client_id"],
            external_channel_id=matched.external_account_id,
            official_title=matched.display_name,
            handle=matched.username,
            thumbnail_url=matched.profile_picture_url,
            subscriber_count=matched.followers_count,
            video_count=matched.media_count,
            permissions={"scopes": acct["granted_scopes"], "account_type": matched.account_type},
            status=status,
        )
        caps = self.provider.get_capabilities()
        self.repo.upsert_account_capabilities(
            channel_id=account_id,
            provider="instagram",
            auth_mode=acct["auth_mode"],
            account_type=matched.account_type,
            api_version=str(caps.get("api_version") or self.config.instagram.graph_api_version),
            capabilities=caps,
            profile=matched.raw_metadata,
        )
        self.repo.append_event(entity_type="channel", entity_id=account_id, event_type="instagram_account_refreshed", message=f"Refreshed @{matched.username} ({matched.account_type}).")
        return updated

    def disconnect_connection(self, connection_id: str) -> dict[str, Any]:
        secret = self.repo.get_connection_secret(connection_id)
        if secret is None or secret["provider"] != "instagram":
            raise KeyError("Instagram connection not found.")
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
            event_type="instagram_disconnected",
            previous_state=str(secret["status"]),
            next_state=ConnectionStatus.DISCONNECTED.value,
            message="Cleared encrypted Instagram tokens locally. Note: Meta Instagram Login has no remote revoke endpoint; revoke app access inside Instagram Settings if desired.",
        )
        return {
            "connection": self.repo.get_connection_public(connection_id),
            "remote_revocation_supported": False,
            "user_action": "To remove CutVera from Instagram completely, revoke it in Instagram App → Settings → Website Permissions.",
        }

    # ------------------------------------------------------------------
    # Validation & Local Caption Suggestion
    # ------------------------------------------------------------------
    def validate_reel_target(self, **kwargs: Any) -> dict[str, Any]:
        acct = self.repo.get_channel(kwargs["account_id"])
        if acct is None or acct["provider"] != "instagram":
            raise KeyError("Instagram account not found.")
        rep = validate_for_instagram_reels(
            db=self.db,
            ffprobe_path=self.config.ffmpeg.ffprobe_path,
            ig_config=self.config.instagram,
            data_dir=self.data_dir,
            originals_dir=self.originals_dir,
            renders_dir=self.renders_dir,
            deliveries_dir=self.deliveries_dir,
            account=acct,
            **{k: v for k, v in kwargs.items() if k != "account_id"},
        )
        return rep.to_dict()

    def suggest_caption(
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

        caption = fallback_title
        hashtags: list[str] = []
        if tpl:
            raw = str(tpl.get("description_template") or tpl.get("title_template") or fallback_title)
            for k, v in {"title": fallback_title, "project": project_name, "client": client_name}.items():
                raw = raw.replace(f"{{{{{k}}}}}", v).replace(f"{{{k}}}", v)
            caption = raw.strip()
            hashtags = list(tpl.get("tags") or [])
        source = "template" if tpl else "media_title"
        note = "Review and edit caption and hashtags before creating a container."
        if use_local_ai:
            ai = suggest_metadata_local_ai(
                ollama_base_url=self.config.optional_ai.ollama_base_url,
                model_name=self.config.optional_ai.ollama_model if hasattr(self.config.optional_ai, "ollama_model") else self.config.advisory.ollama_model,
                clip_title=caption,
                transcript_excerpt=excerpt,
            )
            if ai.get("description"):
                caption = str(ai["description"])[:INSTAGRAM_CAPTION_MAX_CHARS]
            if ai.get("tags") and not hashtags:
                hashtags = [str(t) for t in ai["tags"]]
            source = str(ai["source"])
            note = str(ai["note"])
        return {"caption": caption[:INSTAGRAM_CAPTION_MAX_CHARS], "hashtags": hashtags, "source": source, "note": note}

    # ------------------------------------------------------------------
    # Reels Container Lifecycle (Create → Poll → Human Confirm → Publish)
    # ------------------------------------------------------------------
    def create_reel_job(
        self,
        *,
        account_id: str,
        media_asset_id: str,
        metadata: InstagramReelMetadata,
        client_id: str | None = None,
        project_id: str | None = None,
        work_item_id: str | None = None,
        render_revision_id: str | None = None,
        delivery_package_id: str | None = None,
        allow_long_form: bool = False,
        prepare_now: bool = True,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        # Validate caption + hashtag limits eagerly.
        metadata.effective_caption()
        acct = self.repo.get_channel(account_id)
        if acct is None or acct["provider"] != "instagram":
            raise KeyError("Instagram account not found.")

        rep = validate_for_instagram_reels(
            db=self.db,
            ffprobe_path=self.config.ffmpeg.ffprobe_path,
            ig_config=self.config.instagram,
            data_dir=self.data_dir,
            originals_dir=self.originals_dir,
            renders_dir=self.renders_dir,
            deliveries_dir=self.deliveries_dir,
            media_asset_id=media_asset_id,
            account=acct,
            client_id=client_id,
            project_id=project_id,
            work_item_id=work_item_id,
            render_revision_id=render_revision_id,
            delivery_package_id=delivery_package_id,
            allow_long_form=allow_long_form,
        )
        if not rep.ready:
            raise ValueError(f"Reels validation blocked ({rep.summary}).")

        idem = idempotency_key or hashlib.sha256(
            f"instagram|{account_id}|{rep.file_sha256 or media_asset_id}|{render_revision_id or ''}|{work_item_id or ''}".encode("utf-8")
        ).hexdigest()[:32]

        job, created = self.repo.create_job(
            {
                "idempotency_key": idem,
                "provider": "instagram",
                "client_id": client_id or acct.get("client_id"),
                "project_id": project_id,
                "media_asset_id": media_asset_id,
                "work_item_id": work_item_id,
                "render_revision_id": render_revision_id,
                "delivery_package_id": delivery_package_id,
                "channel_id": account_id,
                "source_file_rel_path": rep.resolved_rel_path,
                "source_file_sha256": rep.file_sha256,
                "status": InstagramJobStage.VALIDATING_MEDIA.value,
                # Instagram has NO private upload mode; keep public_publish_confirmed=0 until explicit human publish!
                "privacy_status": "public",
                "public_publish_confirmed": False,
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
                event_type="instagram_reel_created",
                next_state=InstagramJobStage.VALIDATING_MEDIA.value,
                message=f"Created Reel job for '@{acct['handle'] or acct['local_alias']}' (awaiting container & explicit publish confirmation).",
            )
            if prepare_now:
                job = self.prepare_container_sync(job["id"])
        return job, created

    def prepare_container_sync(self, job_id: str) -> dict[str, Any]:
        """Stage temporary media & create IG Reels container — NEVER publishes publicly!"""
        job = self.repo.get_job(job_id)
        if job is None or job["provider"] != "instagram":
            raise KeyError("Instagram Reel job not found.")
        if job["status"] in {"published", "cancelled"}:
            return job

        # Check approval withdrawal before staging private client media externally!
        if self._is_approval_withdrawn(job):
            return self.repo.update_job(
                job_id,
                status=InstagramJobStage.CANCELLED.value,
                error_code="approval_withdrawn",
                error_message="Clip approval was withdrawn; cancelled before staging media.",
            )

        acct = self.repo.get_channel(job["channel_id"])
        if acct is None or acct["status"] != "active" or acct["connection_status"] != "connected":
            return self.repo.update_job(
                job_id,
                status=InstagramJobStage.NEEDS_ATTENTION.value,
                error_code="account_disconnected",
                error_message="Destination Instagram account is disconnected or restricted.",
            )

        # If a container already exists, inspect it before creating a duplicate!
        existing_c = self.repo.get_instagram_container(job_id)
        if existing_c and existing_c["status_code"] not in {"ERROR", "EXPIRED"}:
            return self.poll_container_once(job_id)

        file_path = self.data_dir / str(job["source_file_rel_path"])
        if not file_path.is_file() or file_path.name.endswith(".part"):
            return self.repo.update_job(
                job_id,
                status=InstagramJobStage.FAILED.value,
                error_code="file_missing",
                error_message="Approved media file is missing or incomplete.",
            )
        mime_type, _ = mimetypes.guess_type(file_path.name)
        mime_type = "video/quicktime" if file_path.suffix.lower() == ".mov" else (mime_type or "video/mp4")
        metadata = InstagramReelMetadata.model_validate(job["metadata"])

        delivery_id: str | None = None
        try:
            self.repo.update_job(job_id, status=InstagramJobStage.PREPARING_MEDIA_DELIVERY.value, error_code=None, error_message=None)
            tok = self.get_valid_access_token(acct["connection_id"])
            staged = self.media_delivery.stage_media(
                publishing_job_id=job_id,
                media_asset_id=job["media_asset_id"],
                file_path=file_path,
                local_rel_path=str(job["source_file_rel_path"]),
                file_sha256=str(job["source_file_sha256"]),
                mime_type=mime_type,
                ttl_sec=self.config.instagram.staged_media_ttl_sec,
            )
            delivery_id = staged.delivery_id
            self.repo.append_event(
                entity_type="media_delivery",
                entity_id=delivery_id,
                event_type="media_staged",
                message=f"Staged approved media ({staged.delivery_mode}) with redacted URL {staged.public_url_redacted}.",
            )

            self.repo.update_job(job_id, status=InstagramJobStage.CREATING_CONTAINER.value, progress=25.0)
            c_res = self.provider.create_media_container(
                access_token=tok,
                ig_user_id=acct["external_channel_id"],
                video_url=staged.public_url,
                metadata=metadata,
            )
            exp_iso = (_utc_now() + timedelta(hours=24)).isoformat()
            self.repo.upsert_instagram_container(
                publishing_job_id=job_id,
                account_id=acct["id"],
                external_container_id=c_res.container_id,
                status_code="IN_PROGRESS",
                status_detail=c_res.status_detail,
                media_delivery_id=delivery_id,
                share_to_feed=metadata.share_to_feed,
                poll_count=0,
                expires_at=exp_iso,
                auth_mode=acct["auth_mode"],
            )
            self.repo.append_event(
                entity_type="container",
                entity_id=c_res.container_id,
                event_type="container_created",
                next_state="IN_PROGRESS",
                message="Created Instagram Reels media container; awaiting processing completion.",
            )
            return self.repo.update_job(job_id, status=InstagramJobStage.PROCESSING_CONTAINER.value, progress=50.0)
        except PublishingProviderError as exc:
            if delivery_id:
                self.media_delivery.cleanup(delivery_id)
            st = InstagramJobStage.NEEDS_ATTENTION.value if exc.reauth_required else InstagramJobStage.FAILED.value
            self.repo.append_event(
                entity_type="job", entity_id=job_id, event_type="container_error",
                next_state=st, message=exc.message, metadata={"code": exc.code},
            )
            return self.repo.update_job(
                job_id, status=st, error_code=exc.code, error_message=exc.message,
                recommended_action=exc.recommended_action,
            )

    def poll_container_once(self, job_id: str) -> dict[str, Any]:
        """Inspect container status once (bounded, non-blocking); never publishes automatically."""
        job = self.repo.get_job(job_id)
        if job is None or job["provider"] != "instagram":
            raise KeyError("Instagram Reel job not found.")
        cont = self.repo.get_instagram_container(job_id)
        if cont is None:
            return job
        if cont["status_code"] == "PUBLISHED":
            return job
        acct = self.repo.get_channel(job["channel_id"])
        if acct is None:
            raise KeyError("Instagram account not found.")

        try:
            tok = self.get_valid_access_token(acct["connection_id"])
            res = self.provider.inspect_container_status(
                access_token=tok, container_id=cont["external_container_id"]
            )
            polls = cont["poll_count"] + 1
            self.repo.upsert_instagram_container(
                publishing_job_id=job_id,
                account_id=acct["id"],
                external_container_id=cont["external_container_id"],
                status_code=res.status_code,
                status_detail=res.status_detail,
                poll_count=polls,
                share_to_feed=cont["share_to_feed"],
                auth_mode=cont["auth_mode"],
            )
            if res.status_code == "FINISHED":
                # Clean up temporary media once Meta confirms FINISHED!
                if cont.get("media_delivery_id"):
                    self.media_delivery.cleanup(cont["media_delivery_id"])
                return self.repo.update_job(
                    job_id,
                    status=InstagramJobStage.READY_TO_PUBLISH.value,
                    progress=90.0,
                    error_code=None,
                    error_message=None,
                    recommended_action="Container processed. Review preview and confirm public publication.",
                )
            if res.status_code == "EXPIRED":
                if cont.get("media_delivery_id"):
                    self.media_delivery.cleanup(cont["media_delivery_id"])
                return self.repo.update_job(
                    job_id,
                    status=InstagramJobStage.EXPIRED.value,
                    error_code="container_expired",
                    error_message="Instagram container expired (24h window elapsed).",
                    recommended_action="Retry to stage media and create a fresh container.",
                )
            if res.status_code == "ERROR":
                if cont.get("media_delivery_id"):
                    self.media_delivery.cleanup(cont["media_delivery_id"])
                return self.repo.update_job(
                    job_id,
                    status=InstagramJobStage.FAILED.value,
                    error_code="container_processing_error",
                    error_message=res.status_detail or "Meta container processing failed.",
                    recommended_action="Check FFprobe video format (MP4/MOV, H.264/HEVC, AAC 48 kHz).",
                )
            if res.status_code == "PUBLISHED":
                return self.repo.update_job(job_id, status=InstagramJobStage.PUBLISHED.value, progress=100.0)
            if polls >= self.config.instagram.container_max_poll_attempts:
                return self.repo.update_job(
                    job_id,
                    status=InstagramJobStage.NEEDS_ATTENTION.value,
                    error_code="container_poll_limit",
                    error_message=f"Container still IN_PROGRESS after {polls} bounded status checks.",
                    recommended_action="Check container status later before retrying.",
                )
            return self.repo.update_job(job_id, status=InstagramJobStage.PROCESSING_CONTAINER.value, progress=min(85.0, 50.0 + polls * 2.0))
        except PublishingProviderError as exc:
            return self.repo.update_job(
                job_id,
                status=InstagramJobStage.NEEDS_ATTENTION.value,
                error_code=exc.code,
                error_message=exc.message,
                recommended_action=exc.recommended_action,
            )

    def poll_container_async(self, job_id: str) -> None:
        with self._lock:
            if job_id in self._active_polls:
                return
            self._active_polls.add(job_id)

        def _worker() -> None:
            try:
                delay = self.config.instagram.container_poll_interval_sec
                for attempt in range(self.config.instagram.container_max_poll_attempts):
                    job = self.poll_container_once(job_id)
                    if job["status"] not in {InstagramJobStage.PROCESSING_CONTAINER.value}:
                        break
                    # Bounded backoff with mild jitter cap
                    time.sleep(min(30.0, delay * (1.2 ** min(attempt, 6))))
            finally:
                with self._lock:
                    self._active_polls.discard(job_id)

        threading.Thread(target=_worker, name=f"ac-ig-poll-{job_id[:8]}", daemon=True).start()

    def confirm_and_publish_reel(
        self,
        job_id: str,
        *,
        public_publish_confirmed: bool,
        authorization_basis_confirmed: bool,
    ) -> dict[str, Any]:
        """Hard gate: REQUIRES_HUMAN_PUBLICATION_CONFIRMATION before invoking media_publish."""
        if not public_publish_confirmed or not authorization_basis_confirmed:
            raise ValueError(
                "REQUIRES_HUMAN_PUBLICATION_CONFIRMATION: both public_publish_confirmed and authorization_basis_confirmed must be true."
            )
        job = self.repo.get_job(job_id)
        if job is None or job["provider"] != "instagram":
            raise KeyError("Instagram Reel job not found.")
        if job["status"] == InstagramJobStage.PUBLISHED.value and job.get("external_video_id"):
            return job
        if self._is_approval_withdrawn(job):
            return self.repo.update_job(
                job_id,
                status=InstagramJobStage.CANCELLED.value,
                error_code="approval_withdrawn",
                error_message="Source clip approval withdrawn — publication blocked.",
            )

        cont = self.repo.get_instagram_container(job_id)
        if cont is None:
            raise ValueError("No Instagram media container exists yet; prepare the container first.")
        if cont["status_code"] != "FINISHED":
            # Perform one fresh inspection first!
            self.poll_container_once(job_id)
            cont = self.repo.get_instagram_container(job_id) or cont
            if cont["status_code"] != "FINISHED":
                raise ValueError(f"Container is not ready to publish (status_code={cont['status_code']}).")

        acct = self.repo.get_channel(job["channel_id"])
        if acct is None or acct["status"] != "active" or acct["connection_status"] != "connected":
            raise ValueError("Instagram account is disconnected or restricted.")

        tok = self.get_valid_access_token(acct["connection_id"])
        self.repo.update_job(
            job_id,
            status=InstagramJobStage.PUBLISHING.value,
            public_publish_confirmed=True,
            error_code=None,
            error_message=None,
        )
        try:
            pub = self.provider.publish_media(
                access_token=tok,
                ig_user_id=acct["external_channel_id"],
                creation_id=cont["external_container_id"],
            )
        except PublishingProviderError as exc:
            # Reconcile recent account media after network timeouts to prevent duplicate public Reels!
            if exc.code in {"network_timeout", "network_error"}:
                reconciled = self._try_reconcile_recent_publish(job, acct, tok)
                if reconciled is not None:
                    return self._finalize_published(job_id, cont, acct, reconciled.media_id, reconciled.permalink)
            st = InstagramJobStage.NEEDS_ATTENTION.value if exc.reauth_required or exc.code == "network_timeout" else InstagramJobStage.FAILED.value
            return self.repo.update_job(
                job_id,
                status=st,
                retry_count=int(job["retry_count"]) + (1 if exc.retryable else 0),
                error_code=exc.code,
                error_message=exc.message,
                recommended_action=exc.recommended_action or "Reconcile account media before retrying publish.",
            )

        permalink = pub.permalink
        if not permalink:
            try:
                details = self.provider.retrieve_published_media(access_token=tok, media_id=pub.media_id)
                permalink = details.permalink
            except PublishingProviderError:
                permalink = None
        return self._finalize_published(job_id, cont, acct, pub.media_id, permalink)

    def _try_reconcile_recent_publish(self, job: dict[str, Any], acct: dict[str, Any], access_token: str):
        try:
            metadata = InstagramReelMetadata.model_validate(job["metadata"])
            expected_caption = metadata.effective_caption().strip()
            recent = self.provider.list_recent_media(
                access_token=access_token, ig_user_id=acct["external_channel_id"], limit=10
            )
            created_dt = _parse_iso(job.get("updated_at") or job.get("created_at"))
            for item in recent:
                if item.media_product_type and item.media_product_type.upper() != "REELS":
                    continue
                if expected_caption and item.caption.strip() == expected_caption:
                    item_dt = _parse_iso(item.timestamp)
                    if created_dt is None or item_dt is None or item_dt >= (created_dt - timedelta(minutes=5)):
                        return item
        except Exception:
            return None
        return None

    def _finalize_published(
        self,
        job_id: str,
        cont: dict[str, Any],
        acct: dict[str, Any],
        media_id: str,
        permalink: str | None,
    ) -> dict[str, Any]:
        if cont.get("media_delivery_id"):
            self.media_delivery.cleanup(cont["media_delivery_id"])
        self.repo.upsert_instagram_container(
            publishing_job_id=job_id,
            account_id=acct["id"],
            external_container_id=cont["external_container_id"],
            status_code="PUBLISHED",
            poll_count=cont["poll_count"],
            published_media_id=media_id,
            permalink=permalink,
            share_to_feed=cont["share_to_feed"],
            auth_mode=cont["auth_mode"],
        )
        now_iso = _utc_now().isoformat()
        updated = self.repo.update_job(
            job_id,
            status=InstagramJobStage.PUBLISHED.value,
            external_video_id=media_id,
            external_video_url=permalink,
            progress=100.0,
            error_code=None,
            error_message=None,
            published_at=now_iso,
        )
        self.repo.append_event(
            entity_type="job",
            entity_id=job_id,
            event_type="instagram_reel_published",
            previous_state="publishing",
            next_state="published",
            message=f"Published Instagram Reel ({media_id}) to '@{acct['handle'] or acct['local_alias']}'.",
            metadata={"media_id": media_id, "permalink": permalink or ""},
        )
        return updated

    def retry_or_reconcile(self, job_id: str) -> dict[str, Any]:
        job = self.repo.get_job(job_id)
        if job is None or job["provider"] != "instagram":
            raise KeyError("Instagram Reel job not found.")
        if job["status"] == InstagramJobStage.PUBLISHED.value:
            return job
        acct = self.repo.get_channel(job["channel_id"])
        if acct is None:
            raise KeyError("Instagram account not found.")
        cont = self.repo.get_instagram_container(job_id)
        if cont is not None and cont["status_code"] not in {"ERROR", "EXPIRED"}:
            tok = self.get_valid_access_token(acct["connection_id"])
            reconciled = self._try_reconcile_recent_publish(job, acct, tok)
            if reconciled is not None:
                return self._finalize_published(job_id, cont, acct, reconciled.media_id, reconciled.permalink)
            return self.poll_container_once(job_id)
        return self.prepare_container_sync(job_id)

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        job = self.repo.get_job(job_id)
        if job is None or job["provider"] != "instagram":
            raise KeyError("Instagram Reel job not found.")
        if job["status"] == InstagramJobStage.PUBLISHED.value:
            raise ValueError("Cannot cancel an already published Reel.")
        cont = self.repo.get_instagram_container(job_id)
        if cont and cont.get("media_delivery_id"):
            self.media_delivery.cleanup(cont["media_delivery_id"])
        self.repo.append_event(
            entity_type="job", entity_id=job_id, event_type="instagram_job_cancelled",
            previous_state=job["status"], next_state="cancelled",
        )
        return self.repo.update_job(job_id, status=InstagramJobStage.CANCELLED.value)

    def _is_approval_withdrawn(self, job: dict[str, Any]) -> bool:
        wi_id = job.get("work_item_id")
        if not wi_id:
            return False
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT status FROM clip_work_items WHERE id = ?;", (wi_id,)).fetchone()
        return row is not None and str(row["status"]) in {"rejected", "revision_requested"}
