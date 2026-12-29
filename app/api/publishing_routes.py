"""Phase 14 YouTube Publishing REST API routes (OAuth, Channels, Templates, Validation, Queue, Scheduler & Policies)."""

from __future__ import annotations

import html
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from app.publishing.schemas import (
    YOUTUBE_CATEGORIES,
    ChannelCrossClientRequest,
    CreateMetadataTemplateRequest,
    CreatePublishingJobRequest,
    MetadataSuggestionRequest,
    OAuthStartRequest,
    PrePublishValidateRequest,
    PrivacyStatus,
    PublishingJobStatus,
    PublishingPolicyRequest,
    PublishingProviderError,
    PublishNowRequest,
    RenameChannelRequest,
    UpdatePublishingJobRequest,
)
from app.publishing.service import normalize_utc_iso

publishing_router = APIRouter(tags=["publishing"])

_CALLBACK_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'self'; frame-ancestors 'none'"


def _uuid(raw: str, label: str) -> str:
    try:
        return str(uuid.UUID(str(raw).strip()))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid {label} identifier.") from exc


def _callback_html(*, ok: bool, title: str, message: str, detail: str = "") -> HTMLResponse:
    safe_title = html.escape(title)
    safe_msg = html.escape(message)
    safe_detail = html.escape(detail)
    accent = "#34d399" if ok else "#f87171"
    meta_refresh = '<meta http-equiv="refresh" content="3;url=/channels">' if ok else ""
    body = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{safe_title} | CutVera</title>
  {meta_refresh}
  <style>
    body {{
      margin: 0; font-family: system-ui, -apple-system, Segoe UI, sans-serif;
      background: #0d1117; color: #e6edf3;
      display: flex; align-items: center; justify-content: center; min-height: 100vh;
    }}
    .card {{
      max-width: 480px; width: 92%; background: #161b22;
      border: 1px solid #30363d; border-radius: 12px; padding: 28px;
    }}
    h1 {{ margin: 0 0 10px; font-size: 20px; color: {accent}; }}
    p {{ margin: 0 0 12px; line-height: 1.5; color: #c9d1d9; font-size: 14px; }}
    .detail {{ font-size: 12px; color: #8b949e; }}
    a {{
      display: inline-block; margin-top: 10px; padding: 8px 16px; border-radius: 6px;
      background: #238636; color: #fff; text-decoration: none; font-size: 13px; font-weight: 600;
    }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{safe_title}</h1>
    <p>{safe_msg}</p>
    {"<p class='detail'>" + safe_detail + "</p>" if safe_detail else ""}
    <a href="/channels">Return to YouTube Channels</a>
  </div>
</body>
</html>"""
    return HTMLResponse(
        content=body,
        status_code=200 if ok else 400,
        headers={"Content-Security-Policy": _CALLBACK_CSP, "Cache-Control": "no-store"},
    )


def _handle_provider_error(exc: PublishingProviderError) -> HTTPException:
    code = 503 if exc.code in {"oauth_not_configured", "vault_unavailable"} else (401 if exc.reauth_required else (exc.http_status or 502))
    if code < 400 or code >= 600:
        code = 502
    detail = f"{exc.message} {exc.recommended_action}".strip()
    return HTTPException(status_code=code, detail=detail)


# ------------------------------------------------------------------
# Overview & Configuration Diagnostics
# ------------------------------------------------------------------
@publishing_router.get("/api/publishing/overview")
def get_publishing_overview(request: Request) -> dict[str, Any]:
    svc = request.app.state.publishing_service
    cfg = request.app.state.config.publishing
    return {
        "counts": svc.repo.get_overview_counts(),
        "oauth_config": svc.oauth_credentials_configured(),
        "categories": [{"id": k, "label": v} for k, v in YOUTUBE_CATEGORIES.items()],
        "quota": {
            "daily_limit_units": cfg.api_quota_daily_limit,
            "estimated_upload_cost_units": 1600,
            "note": "Quota tracking is informational; YouTube Data API v3 enforces exact daily quotas in Google Cloud Console.",
        },
        "defaults": {
            "privacy": cfg.default_privacy,
            "chunk_size_bytes": cfg.chunk_size_bytes,
            "max_concurrent_uploads": cfg.max_concurrent_uploads,
            "scheduler_poll_sec": cfg.scheduler_poll_sec,
            "max_retries": cfg.max_retries,
        },
        "privacy_options": ["private", "unlisted", "public"],
    }


# ------------------------------------------------------------------
# Official Google OAuth 2.0 Flow (PKCE S256 + Single-Use State)
# ------------------------------------------------------------------
@publishing_router.post("/api/publishing/oauth/start")
def start_youtube_oauth(body: OAuthStartRequest, request: Request) -> dict[str, Any]:
    cid = _uuid(body.client_id, "client") if body.client_id else None
    svc = request.app.state.publishing_service
    try:
        return svc.start_oauth_flow(
            client_id=cid,
            connection_label=body.connection_label.strip(),
            include_extended_scope=body.include_extended_scope,
            include_analytics_scope=body.include_analytics_scope,
        )
    except PublishingProviderError as exc:
        raise _handle_provider_error(exc) from exc


@publishing_router.get("/api/publishing/oauth/callback", include_in_schema=False)
def youtube_oauth_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    if error:
        return _callback_html(
            ok=False,
            title="YouTube Authorization Cancelled",
            message=f"Google returned an authorization error: {error}.",
            detail="No tokens were stored. You can retry connecting anytime from YouTube Channels.",
        )
    if not code or not state:
        return _callback_html(
            ok=False,
            title="Missing OAuth Parameters",
            message="The callback URL did not include required authorization code and state parameters.",
        )
    try:
        result = request.app.state.publishing_service.complete_oauth_callback(code=code, state=state)
        ch_count = len(result.get("channels") or [])
        names = ", ".join(str(c.get("local_alias") or c.get("official_title")) for c in (result.get("channels") or [])[:5])
        return _callback_html(
            ok=True,
            title="YouTube Channel Connected",
            message=f"Successfully connected {ch_count} authorized channel(s).",
            detail=f"Channels: {names}. Credentials encrypted locally with OS vault. Redirecting..." if names else "Redirecting...",
        )
    except PublishingProviderError as exc:
        return _callback_html(
            ok=False,
            title="Connection Failed",
            message=exc.message,
            detail=exc.recommended_action,
        )
    except Exception:
        return _callback_html(
            ok=False,
            title="Connection Error",
            message="An unexpected error occurred while completing YouTube OAuth.",
            detail="Check local diagnostics logs (tokens are never logged).",
        )


# ------------------------------------------------------------------
# Connections & Multi-Channel Management
# ------------------------------------------------------------------
@publishing_router.get("/api/publishing/connections")
def list_publishing_connections(
    request: Request,
    client_id: str | None = Query(default=None),
    provider: str | None = Query(default="youtube"),
) -> dict[str, Any]:
    cid = _uuid(client_id, "client") if client_id else None
    prov = None if provider == "all" else provider
    return {"items": request.app.state.publishing_service.repo.list_connections_public(client_id=cid, provider=prov)}


@publishing_router.post("/api/publishing/connections/{connection_id}/disconnect")
def disconnect_publishing_connection(connection_id: str, request: Request) -> dict[str, Any]:
    cid = _uuid(connection_id, "connection")
    try:
        return request.app.state.publishing_service.disconnect_connection(cid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Publishing connection not found.") from exc


@publishing_router.get("/api/publishing/channels")
def list_publishing_channels(
    request: Request,
    client_id: str | None = Query(default=None),
    provider: str | None = Query(default="youtube"),
) -> dict[str, Any]:
    cid = _uuid(client_id, "client") if client_id else None
    prov = None if provider == "all" else provider
    return {"items": request.app.state.publishing_service.repo.list_channels(client_id=cid, provider=prov)}


@publishing_router.patch("/api/publishing/channels/{channel_id}")
def rename_publishing_channel(channel_id: str, body: RenameChannelRequest, request: Request) -> dict[str, Any]:
    chid = _uuid(channel_id, "channel")
    try:
        return request.app.state.publishing_service.repo.rename_channel(chid, body.local_alias)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Channel not found.") from exc


@publishing_router.post("/api/publishing/channels/{channel_id}/default")
def set_default_publishing_channel(channel_id: str, request: Request) -> dict[str, Any]:
    chid = _uuid(channel_id, "channel")
    try:
        return request.app.state.publishing_service.repo.set_default_channel(chid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Channel not found.") from exc


@publishing_router.post("/api/publishing/channels/{channel_id}/cross-client")
def toggle_channel_cross_client(channel_id: str, body: ChannelCrossClientRequest, request: Request) -> dict[str, Any]:
    chid = _uuid(channel_id, "channel")
    try:
        return request.app.state.publishing_service.repo.set_channel_cross_client(chid, body.allow_cross_client)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Channel not found.") from exc


@publishing_router.post("/api/publishing/channels/{channel_id}/refresh")
def refresh_publishing_channel(channel_id: str, request: Request) -> dict[str, Any]:
    chid = _uuid(channel_id, "channel")
    try:
        return request.app.state.publishing_service.refresh_channel_status(chid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Channel not found.") from exc
    except PublishingProviderError as exc:
        raise _handle_provider_error(exc) from exc


@publishing_router.get("/api/publishing/channels/{channel_id}/playlists")
def list_channel_playlists(channel_id: str, request: Request) -> dict[str, Any]:
    chid = _uuid(channel_id, "channel")
    svc = request.app.state.publishing_service
    ch = svc.repo.get_channel(chid)
    if ch is None:
        raise HTTPException(status_code=404, detail="Channel not found.")
    try:
        access_tok = svc.get_valid_access_token(ch["connection_id"])
        if hasattr(svc.provider, "list_playlists"):
            items = svc.provider.list_playlists(access_tok)
        else:
            items = []
        return {"items": items}
    except PublishingProviderError as exc:
        raise _handle_provider_error(exc) from exc


# ------------------------------------------------------------------
# Metadata Templates & Pre-Publish Validation / Advisory Drafts
# ------------------------------------------------------------------
@publishing_router.get("/api/publishing/templates")
def list_metadata_templates(request: Request, client_id: str | None = Query(default=None)) -> dict[str, Any]:
    cid = _uuid(client_id, "client") if client_id else None
    return {"items": request.app.state.publishing_service.repo.list_templates(client_id=cid)}


@publishing_router.post("/api/publishing/templates", status_code=201)
def create_metadata_template(body: CreateMetadataTemplateRequest, request: Request) -> dict[str, Any]:
    cid = _uuid(body.client_id, "client") if body.client_id else None
    data = body.model_dump(mode="json")
    data["client_id"] = cid
    return request.app.state.publishing_service.repo.create_template(data)


@publishing_router.delete("/api/publishing/templates/{template_id}")
def delete_metadata_template(template_id: str, request: Request) -> dict[str, Any]:
    tid = _uuid(template_id, "template")
    if not request.app.state.publishing_service.repo.delete_template(tid):
        raise HTTPException(status_code=404, detail="Metadata template not found.")
    return {"deleted": True, "id": tid}


@publishing_router.post("/api/publishing/validate")
def pre_publish_validate(body: PrePublishValidateRequest, request: Request) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "media_asset_id": _uuid(body.media_asset_id, "media asset"),
        "channel_id": _uuid(body.channel_id, "channel"),
        "client_id": _uuid(body.client_id, "client") if body.client_id else None,
        "project_id": _uuid(body.project_id, "project") if body.project_id else None,
        "work_item_id": _uuid(body.work_item_id, "work item") if body.work_item_id else None,
        "render_revision_id": _uuid(body.render_revision_id, "render revision") if body.render_revision_id else None,
        "delivery_package_id": _uuid(body.delivery_package_id, "delivery package") if body.delivery_package_id else None,
        "allow_long_form": body.allow_long_form,
    }
    try:
        return request.app.state.publishing_service.validate_publish_target(**kwargs)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@publishing_router.post("/api/publishing/metadata/suggest")
def suggest_publishing_metadata(body: MetadataSuggestionRequest, request: Request) -> dict[str, Any]:
    return request.app.state.publishing_service.suggest_metadata(
        media_asset_id=_uuid(body.media_asset_id, "media asset"),
        work_item_id=_uuid(body.work_item_id, "work item") if body.work_item_id else None,
        template_id=_uuid(body.template_id, "template") if body.template_id else None,
        use_local_ai=body.use_local_ai,
    )


# ------------------------------------------------------------------
# Publishing Queue, Upload Lifecycle & Scheduling
# ------------------------------------------------------------------
@publishing_router.get("/api/publishing/jobs")
def list_publishing_jobs(
    request: Request,
    provider: str | None = Query(default="youtube"),
    status: str | None = Query(default=None),
    client_id: str | None = Query(default=None),
    project_id: str | None = Query(default=None),
    channel_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    prov = None if provider == "all" else provider
    return {
        "items": request.app.state.publishing_service.repo.list_jobs(
            provider=prov,
            status=status,
            client_id=_uuid(client_id, "client") if client_id else None,
            project_id=_uuid(project_id, "project") if project_id else None,
            channel_id=_uuid(channel_id, "channel") if channel_id else None,
            limit=limit,
        )
    }


@publishing_router.post("/api/publishing/jobs", status_code=201)
def create_publishing_job(body: CreatePublishingJobRequest, request: Request) -> dict[str, Any]:
    try:
        job, created = request.app.state.publishing_service.create_publishing_job(
            channel_id=_uuid(body.channel_id, "channel"),
            media_asset_id=_uuid(body.media_asset_id, "media asset"),
            metadata=body.metadata,
            privacy_status=body.privacy_status,
            public_publish_confirmed=body.public_publish_confirmed,
            scheduled_publish_at=body.scheduled_publish_at,
            local_timezone=body.local_timezone,
            client_id=_uuid(body.client_id, "client") if body.client_id else None,
            project_id=_uuid(body.project_id, "project") if body.project_id else None,
            work_item_id=_uuid(body.work_item_id, "work item") if body.work_item_id else None,
            render_revision_id=_uuid(body.render_revision_id, "render revision") if body.render_revision_id else None,
            delivery_package_id=_uuid(body.delivery_package_id, "delivery package") if body.delivery_package_id else None,
            thumbnail_rel_path=body.thumbnail_rel_path,
            caption_rel_path=body.caption_rel_path,
            allow_long_form=body.allow_long_form,
            start_immediately=body.start_immediately,
            idempotency_key=body.idempotency_key,
        )
        return {"job": job, "created": created}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@publishing_router.get("/api/publishing/jobs/{job_id}")
def get_publishing_job(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "publishing job")
    job = request.app.state.publishing_service.repo.get_job(jid)
    if job is None:
        raise HTTPException(status_code=404, detail="Publishing job not found.")
    return job


@publishing_router.patch("/api/publishing/jobs/{job_id}")
def update_publishing_job(job_id: str, body: UpdatePublishingJobRequest, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "publishing job")
    svc = request.app.state.publishing_service
    job = svc.repo.get_job(jid)
    if job is None:
        raise HTTPException(status_code=404, detail="Publishing job not found.")
    if job["status"] in {"uploading", "cancelled"}:
        raise HTTPException(status_code=409, detail=f"Cannot modify job while status is '{job['status']}'.")
    updates: dict[str, Any] = {}
    if body.metadata is not None:
        updates["metadata"] = body.metadata.model_dump(mode="json")
    if body.privacy_status is not None:
        if body.privacy_status == PrivacyStatus.PUBLIC and not body.public_publish_confirmed:
            raise HTTPException(status_code=400, detail="Public publishing requires explicit public_publish_confirmed=true.")
        updates["privacy_status"] = body.privacy_status.value
        updates["public_publish_confirmed"] = body.public_publish_confirmed
    if body.scheduled_publish_at is not None:
        try:
            updates["scheduled_publish_at"] = normalize_utc_iso(body.scheduled_publish_at)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if updates["scheduled_publish_at"] and job["status"] in {"pending", "uploaded"}:
            updates["status"] = PublishingJobStatus.SCHEDULED.value
    if body.local_timezone is not None:
        updates["local_timezone"] = body.local_timezone
    return svc.repo.update_job(jid, **updates)


@publishing_router.delete("/api/publishing/jobs/{job_id}")
def remove_publishing_job(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "publishing job")
    if not request.app.state.publishing_service.repo.delete_job(jid):
        raise HTTPException(status_code=409, detail="Only failed, cancelled, or needs_attention jobs can be removed.")
    return {"deleted": True, "id": jid}


@publishing_router.post("/api/publishing/jobs/{job_id}/start")
def start_publishing_job(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "publishing job")
    try:
        return request.app.state.publishing_service.start_upload_async(jid)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@publishing_router.post("/api/publishing/jobs/{job_id}/pause")
def pause_publishing_job(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "publishing job")
    return request.app.state.publishing_service.request_pause(jid)


@publishing_router.post("/api/publishing/jobs/{job_id}/resume")
def resume_publishing_job(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "publishing job")
    try:
        return request.app.state.publishing_service.start_upload_async(jid)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@publishing_router.post("/api/publishing/jobs/{job_id}/cancel")
def cancel_publishing_job(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "publishing job")
    try:
        return request.app.state.publishing_service.request_cancel(jid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Publishing job not found.") from exc


@publishing_router.post("/api/publishing/jobs/{job_id}/retry")
def retry_publishing_job(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "publishing job")
    svc = request.app.state.publishing_service
    job = svc.repo.get_job(jid)
    if job is None:
        raise HTTPException(status_code=404, detail="Publishing job not found.")
    if job["status"] not in {"failed", "needs_attention", "paused"}:
        raise HTTPException(status_code=409, detail=f"Job in status '{job['status']}' cannot be retried.")
    svc.repo.update_job(jid, status=PublishingJobStatus.PENDING.value, error_code=None, error_message=None)
    try:
        return svc.start_upload_async(jid)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@publishing_router.post("/api/publishing/jobs/{job_id}/publish-now")
def publish_job_now(job_id: str, body: PublishNowRequest, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "publishing job")
    try:
        return request.app.state.publishing_service.publish_now(
            jid,
            privacy_status=body.privacy_status,
            public_publish_confirmed=body.public_publish_confirmed,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Publishing job not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PublishingProviderError as exc:
        raise _handle_provider_error(exc) from exc


# ------------------------------------------------------------------
# Events & Automation Policies
# ------------------------------------------------------------------
@publishing_router.get("/api/publishing/events")
def list_publishing_events(
    request: Request,
    entity_type: str | None = Query(default=None),
    entity_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    eid = _uuid(entity_id, "entity") if entity_id else None
    return {"items": request.app.state.publishing_service.repo.list_events(entity_type=entity_type, entity_id=eid, limit=limit)}


@publishing_router.get("/api/publishing/policies")
def list_publishing_policies(request: Request) -> dict[str, Any]:
    return {"items": request.app.state.publishing_service.repo.list_policies()}


@publishing_router.put("/api/publishing/policies")
def upsert_publishing_policy(body: PublishingPolicyRequest, request: Request) -> dict[str, Any]:
    data = body.model_dump(mode="json")
    data["project_id"] = _uuid(body.project_id, "project")
    data["client_id"] = _uuid(body.client_id, "client") if body.client_id else None
    data["default_channel_id"] = _uuid(body.default_channel_id, "channel") if body.default_channel_id else None
    data["default_template_id"] = _uuid(body.default_template_id, "template") if body.default_template_id else None
    # Enforce explicit confirmation guardrail on policy too.
    if data["default_privacy"] == "public":
        data["require_public_confirmation"] = True
    return request.app.state.publishing_service.repo.upsert_policy(data)
