"""Phase 15 Instagram Reels Publishing REST API routes (Instagram Login OAuth, Accounts, Media Delivery & Reels Lifecycle)."""

from __future__ import annotations

import html
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from app.publishing.instagram_schemas import (
    CreateInstagramReelJobRequest,
    CreateInstagramTemplateRequest,
    ConfirmInstagramPublishRequest,
    InstagramCaptionSuggestRequest,
    InstagramCaptionValidateRequest,
    InstagramOAuthStartRequest,
    InstagramValidateRequest,
)
from app.publishing.media_delivery import SignedHttpsOriginDeliveryProvider
from app.publishing.schemas import PublishingProviderError
from app.workspace.media_serving import build_safe_file_response

instagram_router = APIRouter(tags=["instagram-publishing"])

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
    meta_refresh = '<meta http-equiv="refresh" content="3;url=/publishing?platform=instagram">' if ok else ""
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
      max-width: 500px; width: 92%; background: #161b22;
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
    <a href="/publishing?platform=instagram">Return to Instagram Publishing</a>
  </div>
</body>
</html>"""
    return HTMLResponse(
        content=body,
        status_code=200 if ok else 400,
        headers={"Content-Security-Policy": _CALLBACK_CSP, "Cache-Control": "no-store"},
    )


def _handle_ig_error(exc: PublishingProviderError) -> HTTPException:
    if exc.code in {"instagram_oauth_not_configured", "MEDIA_DELIVERY_NOT_CONFIGURED", "vault_unavailable"}:
        code = 503
    elif exc.reauth_required:
        code = 401
    elif exc.code == "instagram_personal_account_unsupported":
        code = 400
    else:
        code = exc.http_status or 502
    if code < 400 or code >= 600:
        code = 502
    detail = f"{exc.message} {exc.recommended_action}".strip()
    return HTTPException(status_code=code, detail=detail)


# ------------------------------------------------------------------
# Overview & Configuration Readiness
# ------------------------------------------------------------------
@instagram_router.get("/api/publishing/instagram/overview")
def get_instagram_overview(request: Request) -> dict[str, Any]:
    svc = request.app.state.instagram_service
    ig = request.app.state.config.instagram
    return {
        "counts": svc.repo.get_instagram_overview_counts(),
        "oauth_config": svc.oauth_credentials_configured(),
        "specs": {
            "spec_version": ig.reels_spec_version,
            "containers": ["mp4", "mov"],
            "video_codecs": ["h264", "hevc"],
            "audio_codec": "aac",
            "audio_sample_rate_recommended_hz": 48000,
            "fps_range": [ig.reels_min_fps, ig.reels_max_fps],
            "duration_min_sec": ig.reels_min_duration_sec,
            "duration_warn_sec": ig.reels_warn_duration_sec,
            "duration_max_sec": ig.reels_max_duration_sec,
            "warn_file_size_bytes": ig.reels_warn_file_size_bytes,
            "max_file_size_bytes": ig.reels_max_file_size_bytes,
            "caption_max_chars": ig.caption_max_chars,
            "max_hashtags": ig.max_hashtags,
            "share_to_feed_default": ig.share_to_feed_default,
        },
        "policy": "REQUIRES_HUMAN_PUBLICATION_CONFIRMATION",
    }


# ------------------------------------------------------------------
# Meta OAuth 2.0 (Instagram Login — Primary)
# ------------------------------------------------------------------
@instagram_router.post("/api/publishing/instagram/oauth/start")
def start_instagram_oauth(body: InstagramOAuthStartRequest, request: Request) -> dict[str, Any]:
    cid = _uuid(body.client_id, "client") if body.client_id else None
    try:
        return request.app.state.instagram_service.start_oauth_flow(
            client_id=cid,
            connection_label=body.connection_label.strip(),
        )
    except PublishingProviderError as exc:
        raise _handle_ig_error(exc) from exc


@instagram_router.get("/api/publishing/instagram/oauth/callback", include_in_schema=False)
def instagram_oauth_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_reason: str | None = Query(default=None),
) -> HTMLResponse:
    if error:
        return _callback_html(
            ok=False,
            title="Instagram Authorization Cancelled",
            message=f"Meta returned an authorization error: {error}.",
            detail=str(error_reason or "No tokens were stored. Retry anytime from Publishing → Instagram Accounts."),
        )
    if not code or not state:
        return _callback_html(
            ok=False,
            title="Missing OAuth Parameters",
            message="Callback did not include required code and state parameters.",
        )
    try:
        res = request.app.state.instagram_service.complete_oauth_callback(code=code, state=state)
        accts = res.get("accounts") or []
        names = ", ".join(f"@{a.get('handle') or a.get('local_alias')}" for a in accts[:5])
        return _callback_html(
            ok=True,
            title="Instagram Account Connected",
            message=f"Connected {len(accts)} professional account(s).",
            detail=f"Accounts: {names}. Credentials encrypted locally with OS vault. Redirecting..." if names else "Redirecting...",
        )
    except PublishingProviderError as exc:
        return _callback_html(ok=False, title="Instagram Connection Failed", message=exc.message, detail=exc.recommended_action)
    except Exception:
        return _callback_html(
            ok=False,
            title="Connection Error",
            message="An unexpected error occurred completing Instagram OAuth.",
            detail="Check local diagnostics logs (tokens are never logged).",
        )


# ------------------------------------------------------------------
# Accounts & Connections
# ------------------------------------------------------------------
@instagram_router.get("/api/publishing/instagram/accounts")
def list_instagram_accounts(request: Request, client_id: str | None = Query(default=None)) -> dict[str, Any]:
    cid = _uuid(client_id, "client") if client_id else None
    svc = request.app.state.instagram_service
    return {
        "accounts": svc.repo.list_channels(client_id=cid, provider="instagram"),
        "connections": svc.repo.list_connections_public(client_id=cid, provider="instagram"),
    }


@instagram_router.post("/api/publishing/instagram/accounts/{account_id}/refresh")
def refresh_instagram_account(account_id: str, request: Request) -> dict[str, Any]:
    aid = _uuid(account_id, "account")
    try:
        return request.app.state.instagram_service.refresh_account(aid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PublishingProviderError as exc:
        raise _handle_ig_error(exc) from exc


@instagram_router.post("/api/publishing/instagram/connections/{connection_id}/disconnect")
def disconnect_instagram_connection(connection_id: str, request: Request) -> dict[str, Any]:
    cid = _uuid(connection_id, "connection")
    try:
        return request.app.state.instagram_service.disconnect_connection(cid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ------------------------------------------------------------------
# Temporary Media Delivery Diagnostics & Strict Single-Asset Staging Endpoint
# ------------------------------------------------------------------
@instagram_router.get("/api/publishing/instagram/media-delivery/diagnostics")
def get_media_delivery_diagnostics(request: Request) -> dict[str, Any]:
    return request.app.state.instagram_service.media_delivery.get_diagnostics()


@instagram_router.get("/api/publishing/instagram/media-delivery/records")
def list_media_delivery_records(request: Request, limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    return {"items": request.app.state.instagram_service.repo.list_media_deliveries(limit=limit)}


@instagram_router.post("/api/publishing/instagram/media-delivery/{delivery_id}/cleanup")
def cleanup_media_delivery(delivery_id: str, request: Request) -> dict[str, Any]:
    did = _uuid(delivery_id, "delivery")
    ok = request.app.state.instagram_service.media_delivery.cleanup(did)
    return {"delivery_id": did, "cleaned": ok}


@instagram_router.api_route("/api/publishing/media-staging/{token}", methods=["GET", "HEAD"], include_in_schema=False)
def serve_staged_media_asset(token: str, request: Request) -> Response:
    """Strictly serves ONE explicitly staged approved file by 256-bit token hash (GET/HEAD + Range only)."""
    delivery = request.app.state.instagram_service.media_delivery
    if not isinstance(delivery, SignedHttpsOriginDeliveryProvider):
        raise HTTPException(status_code=404, detail="Signed media staging is not enabled.")
    try:
        target_path, rec = delivery.resolve_and_verify_token(token)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Staged media token not found.") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Staged media file missing.") from exc
    resp = build_safe_file_response(request, target_path, support_range=True)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if rec.get("mime_type"):
        resp.headers["Content-Type"] = str(rec["mime_type"])
    return resp


# ------------------------------------------------------------------
# Validation, Captions & Templates
# ------------------------------------------------------------------
@instagram_router.post("/api/publishing/instagram/validate")
def validate_instagram_reel(body: InstagramValidateRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.instagram_service.validate_reel_target(
            account_id=_uuid(body.account_id, "account"),
            media_asset_id=_uuid(body.media_asset_id, "media asset"),
            client_id=_uuid(body.client_id, "client") if body.client_id else None,
            project_id=_uuid(body.project_id, "project") if body.project_id else None,
            work_item_id=_uuid(body.work_item_id, "work item") if body.work_item_id else None,
            render_revision_id=_uuid(body.render_revision_id, "render revision") if body.render_revision_id else None,
            delivery_package_id=_uuid(body.delivery_package_id, "delivery package") if body.delivery_package_id else None,
            allow_long_form=body.allow_long_form,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@instagram_router.post("/api/publishing/instagram/caption/validate")
def validate_instagram_caption(body: InstagramCaptionValidateRequest) -> dict[str, Any]:
    try:
        return {"ok": True, **body.metadata.validation_summary()}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@instagram_router.post("/api/publishing/instagram/caption/suggest")
def suggest_instagram_caption(body: InstagramCaptionSuggestRequest, request: Request) -> dict[str, Any]:
    return request.app.state.instagram_service.suggest_caption(
        media_asset_id=_uuid(body.media_asset_id, "media asset"),
        work_item_id=_uuid(body.work_item_id, "work item") if body.work_item_id else None,
        template_id=_uuid(body.template_id, "template") if body.template_id else None,
        use_local_ai=body.use_local_ai,
    )


@instagram_router.get("/api/publishing/instagram/templates")
def list_instagram_templates(request: Request, client_id: str | None = Query(default=None)) -> dict[str, Any]:
    cid = _uuid(client_id, "client") if client_id else None
    return {"items": request.app.state.instagram_service.repo.list_templates(client_id=cid, provider="instagram")}


@instagram_router.post("/api/publishing/instagram/templates", status_code=201)
def create_instagram_template(body: CreateInstagramTemplateRequest, request: Request) -> dict[str, Any]:
    cid = _uuid(body.client_id, "client") if body.client_id else None
    return request.app.state.instagram_service.repo.create_template(
        {
            "provider": "instagram",
            "client_id": cid,
            "name": body.name,
            "title_template": "",
            "description_template": body.caption_template,
            "tags": body.hashtags,
            "default_privacy": "public",
        }
    )


# ------------------------------------------------------------------
# Reels Jobs, Containers, Status Polling & Explicit Publish Confirmation
# ------------------------------------------------------------------
@instagram_router.get("/api/publishing/instagram/jobs")
def list_instagram_jobs(
    request: Request,
    status: str | None = Query(default=None),
    client_id: str | None = Query(default=None),
    account_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    return {
        "items": request.app.state.instagram_service.repo.list_jobs(
            provider="instagram",
            status=status,
            client_id=_uuid(client_id, "client") if client_id else None,
            channel_id=_uuid(account_id, "account") if account_id else None,
            limit=limit,
        )
    }


@instagram_router.post("/api/publishing/instagram/jobs", status_code=201)
def create_instagram_reel_job(body: CreateInstagramReelJobRequest, request: Request) -> dict[str, Any]:
    try:
        job, created = request.app.state.instagram_service.create_reel_job(
            account_id=_uuid(body.account_id, "account"),
            media_asset_id=_uuid(body.media_asset_id, "media asset"),
            metadata=body.metadata,
            client_id=_uuid(body.client_id, "client") if body.client_id else None,
            project_id=_uuid(body.project_id, "project") if body.project_id else None,
            work_item_id=_uuid(body.work_item_id, "work item") if body.work_item_id else None,
            render_revision_id=_uuid(body.render_revision_id, "render revision") if body.render_revision_id else None,
            delivery_package_id=_uuid(body.delivery_package_id, "delivery package") if body.delivery_package_id else None,
            allow_long_form=body.allow_long_form,
            prepare_now=body.prepare_now,
            idempotency_key=body.idempotency_key,
        )
        return {"job": job, "created": created}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@instagram_router.get("/api/publishing/instagram/jobs/{job_id}")
def get_instagram_job(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "job")
    job = request.app.state.instagram_service.repo.get_job(jid)
    if job is None or job["provider"] != "instagram":
        raise HTTPException(status_code=404, detail="Instagram Reel job not found.")
    return job


@instagram_router.post("/api/publishing/instagram/jobs/{job_id}/prepare")
def prepare_instagram_container(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "job")
    try:
        return request.app.state.instagram_service.prepare_container_sync(jid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@instagram_router.post("/api/publishing/instagram/jobs/{job_id}/status")
def check_instagram_container_status(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "job")
    try:
        return request.app.state.instagram_service.poll_container_once(jid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@instagram_router.post("/api/publishing/instagram/jobs/{job_id}/poll-async")
def poll_instagram_container_async(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "job")
    svc = request.app.state.instagram_service
    job = svc.repo.get_job(jid)
    if job is None or job["provider"] != "instagram":
        raise HTTPException(status_code=404, detail="Instagram Reel job not found.")
    svc.poll_container_async(jid)
    return {"polling": True, "job_id": jid}


@instagram_router.post("/api/publishing/instagram/jobs/{job_id}/publish")
def confirm_publish_instagram_reel(job_id: str, body: ConfirmInstagramPublishRequest, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "job")
    try:
        return request.app.state.instagram_service.confirm_and_publish_reel(
            jid,
            public_publish_confirmed=body.public_publish_confirmed,
            authorization_basis_confirmed=body.authorization_basis_confirmed,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PublishingProviderError as exc:
        raise _handle_ig_error(exc) from exc


@instagram_router.post("/api/publishing/instagram/jobs/{job_id}/retry")
def retry_instagram_reel_job(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "job")
    try:
        return request.app.state.instagram_service.retry_or_reconcile(jid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PublishingProviderError as exc:
        raise _handle_ig_error(exc) from exc


@instagram_router.post("/api/publishing/instagram/jobs/{job_id}/cancel")
def cancel_instagram_reel_job(job_id: str, request: Request) -> dict[str, Any]:
    jid = _uuid(job_id, "job")
    try:
        return request.app.state.instagram_service.cancel_job(jid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
