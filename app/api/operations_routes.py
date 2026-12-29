"""Phase 16 Unified Operations, Campaigns, Calendar, Analytics, Client Reporting & Notifications API routes."""

from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from app.publishing.campaigns import CreateCampaignRequest, RescheduleDestinationRequest
from app.publishing.capabilities import get_provider_capabilities
from app.publishing.media_delivery import get_media_delivery_operational_summary

operations_router = APIRouter(tags=["publishing-operations"])


def _uuid(raw: str, label: str) -> str:
    try:
        return str(uuid.UUID(str(raw).strip()))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid {label} identifier.") from exc


class GenerateClientReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=1, max_length=64)
    project_id: str | None = Field(default=None, max_length=64)
    reporting_start: str = Field(min_length=8, max_length=32)
    reporting_end: str = Field(min_length=8, max_length=32)
    platforms: list[str] = Field(default_factory=lambda: ["youtube", "instagram"])
    title: str = Field(default="", max_length=160)


class AnalyticsSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reporting_start: str | None = Field(default=None, max_length=32)
    reporting_end: str | None = Field(default=None, max_length=32)


# ------------------------------------------------------------------
# Capability Registry & Operations Overview
# ------------------------------------------------------------------
@operations_router.get("/api/publishing/capabilities")
def list_provider_capabilities(request: Request) -> dict[str, Any]:
    return {"providers": get_provider_capabilities(request.app.state.config)}


@operations_router.get("/api/publishing/operations/overview")
def get_operations_overview(request: Request, client_id: str | None = Query(default=None)) -> dict[str, Any]:
    cid = _uuid(client_id, "client") if client_id else None
    return request.app.state.campaign_service.get_operations_overview(client_id=cid)


@operations_router.get("/api/publishing/media-delivery/overview")
def get_unified_media_delivery_overview(request: Request) -> dict[str, Any]:
    return {
        "provider": request.app.state.instagram_service.media_delivery.get_diagnostics(),
        "operations": get_media_delivery_operational_summary(request.app.state.db),
    }


# ------------------------------------------------------------------
# Campaigns & Multi-Destination Operations
# ------------------------------------------------------------------
@operations_router.get("/api/publishing/campaigns")
def list_campaigns(
    request: Request,
    client_id: str | None = Query(default=None),
    project_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    cid = _uuid(client_id, "client") if client_id else None
    pid = _uuid(project_id, "project") if project_id else None
    return {"items": request.app.state.campaign_service.list_campaigns(client_id=cid, project_id=pid, limit=limit)}


@operations_router.post("/api/publishing/campaigns", status_code=201)
def create_campaign(body: CreateCampaignRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.campaign_service.create_campaign(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@operations_router.get("/api/publishing/campaigns/{campaign_id}")
def get_campaign(campaign_id: str, request: Request, client_id: str | None = Query(default=None)) -> dict[str, Any]:
    camp = request.app.state.campaign_service.get_campaign(
        _uuid(campaign_id, "campaign"),
        client_id=_uuid(client_id, "client") if client_id else None,
    )
    if camp is None:
        raise HTTPException(status_code=404, detail="Campaign not found.")
    return camp


@operations_router.post("/api/publishing/campaigns/{campaign_id}/destinations/{dest_id}/reschedule")
def reschedule_campaign_destination(
    campaign_id: str, dest_id: str, body: RescheduleDestinationRequest, request: Request
) -> dict[str, Any]:
    try:
        return request.app.state.campaign_service.reschedule_destination(
            _uuid(campaign_id, "campaign"),
            _uuid(dest_id, "destination"),
            scheduled_publish_at=body.scheduled_publish_at,
            local_timezone=body.local_timezone,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@operations_router.post("/api/publishing/campaigns/{campaign_id}/destinations/{dest_id}/cancel")
def cancel_campaign_destination(campaign_id: str, dest_id: str, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.campaign_service.cancel_destination(
            _uuid(campaign_id, "campaign"), _uuid(dest_id, "destination")
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@operations_router.post("/api/publishing/campaigns/{campaign_id}/destinations/{dest_id}/retry")
def retry_campaign_destination(campaign_id: str, dest_id: str, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.campaign_service.retry_destination(
            _uuid(campaign_id, "campaign"), _uuid(dest_id, "destination")
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ------------------------------------------------------------------
# Unified Content Calendar (UTC internal, DST-safe timezone display)
# ------------------------------------------------------------------
@operations_router.get("/api/publishing/calendar")
def get_content_calendar(
    request: Request,
    start_utc: str | None = Query(default=None),
    end_utc: str | None = Query(default=None),
    timezone: str = Query(default="UTC", max_length=64),
    client_id: str | None = Query(default=None),
    provider: str | None = Query(default=None),
) -> dict[str, Any]:
    return request.app.state.campaign_service.get_calendar_entries(
        start_utc=start_utc,
        end_utc=end_utc,
        timezone_name=timezone,
        client_id=_uuid(client_id, "client") if client_id else None,
        provider=provider if provider in {"youtube", "instagram"} else None,
    )


# ------------------------------------------------------------------
# Analytics Abstraction & Snapshots
# ------------------------------------------------------------------
@operations_router.get("/api/analytics/overview")
def get_analytics_overview(request: Request, client_id: str | None = Query(default=None)) -> dict[str, Any]:
    return request.app.state.analytics_service.get_business_overview(
        client_id=_uuid(client_id, "client") if client_id else None
    )


@operations_router.post("/api/analytics/sync/youtube/{channel_id}")
def sync_youtube_analytics(channel_id: str, body: AnalyticsSyncRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.analytics_service.sync_account(
            provider="youtube",
            account_id=_uuid(channel_id, "channel"),
            reporting_start=body.reporting_start,
            reporting_end=body.reporting_end,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@operations_router.post("/api/analytics/sync/instagram/{account_id}")
def sync_instagram_insights(account_id: str, body: AnalyticsSyncRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.analytics_service.sync_account(
            provider="instagram",
            account_id=_uuid(account_id, "account"),
            reporting_start=body.reporting_start,
            reporting_end=body.reporting_end,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@operations_router.get("/api/analytics/snapshots")
def list_analytics_snapshots(
    request: Request,
    provider: str | None = Query(default=None),
    client_id: str | None = Query(default=None),
    account_id: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
) -> dict[str, Any]:
    return {
        "items": request.app.state.analytics_service.list_snapshots(
            provider=provider if provider in {"youtube", "instagram"} else None,
            client_id=_uuid(client_id, "client") if client_id else None,
            account_id=_uuid(account_id, "account") if account_id else None,
            limit=limit,
        )
    }


@operations_router.get("/api/analytics/sync-runs")
def list_analytics_sync_runs(
    request: Request,
    client_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    return {
        "items": request.app.state.analytics_service.list_sync_runs(
            client_id=_uuid(client_id, "client") if client_id else None, limit=limit
        )
    }


@operations_router.get("/api/analytics/platform-performance")
def get_platform_performance(request: Request, client_id: str | None = Query(default=None)) -> dict[str, Any]:
    cid = _uuid(client_id, "client") if client_id else None
    svc = request.app.state.analytics_service
    return {
        "youtube_snapshots": svc.list_snapshots(provider="youtube", client_id=cid, limit=100),
        "instagram_snapshots": svc.list_snapshots(provider="instagram", client_id=cid, limit=100),
        "note": "Platform-native metrics are kept strictly separate. Missing or permission-gated values are null/unavailable, never 0.",
    }


@operations_router.get("/api/analytics/content-performance")
def get_content_performance(request: Request, client_id: str | None = Query(default=None)) -> dict[str, Any]:
    return request.app.state.analytics_service.get_content_performance_breakdown(
        client_id=_uuid(client_id, "client") if client_id else None
    )


@operations_router.get("/api/analytics/operations")
def get_operational_analytics(request: Request, client_id: str | None = Query(default=None)) -> dict[str, Any]:
    return request.app.state.analytics_service.get_operational_analytics(
        client_id=_uuid(client_id, "client") if client_id else None
    )


# ------------------------------------------------------------------
# Client-Isolated Reporting (CSV & Metadata-Only JSON)
# ------------------------------------------------------------------
@operations_router.get("/api/analytics/reports")
def list_client_reports(
    request: Request,
    client_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    return {
        "items": request.app.state.client_report_service.list_reports(
            client_id=_uuid(client_id, "client") if client_id else None, limit=limit
        )
    }


@operations_router.post("/api/analytics/reports", status_code=201)
def create_client_report(body: GenerateClientReportRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.client_report_service.generate_report(
            client_id=_uuid(body.client_id, "client"),
            project_id=_uuid(body.project_id, "project") if body.project_id else None,
            reporting_start=body.reporting_start,
            reporting_end=body.reporting_end,
            platforms=body.platforms,
            title=body.title,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@operations_router.get("/api/analytics/reports/{report_id}")
def get_client_report(report_id: str, request: Request, client_id: str | None = Query(default=None)) -> dict[str, Any]:
    rep = request.app.state.client_report_service.get_report(
        _uuid(report_id, "report"),
        client_id=_uuid(client_id, "client") if client_id else None,
    )
    if rep is None:
        raise HTTPException(status_code=404, detail="Client report not found.")
    return rep


@operations_router.get("/api/analytics/reports/{report_id}/export.csv")
def export_client_report_csv(report_id: str, request: Request, client_id: str | None = Query(default=None)) -> Response:
    rep = request.app.state.client_report_service.get_report(
        _uuid(report_id, "report"),
        client_id=_uuid(client_id, "client") if client_id else None,
    )
    if rep is None:
        raise HTTPException(status_code=404, detail="Client report not found.")
    csv_text = request.app.state.client_report_service.format_csv(rep)
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="client-report-{rep["id"][:8]}.csv"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@operations_router.get("/api/analytics/reports/{report_id}/export.json")
def export_client_report_json(report_id: str, request: Request, client_id: str | None = Query(default=None)) -> Response:
    rep = request.app.state.client_report_service.get_report(
        _uuid(report_id, "report"),
        client_id=_uuid(client_id, "client") if client_id else None,
    )
    if rep is None:
        raise HTTPException(status_code=404, detail="Client report not found.")
    return Response(
        content=json.dumps(rep, indent=2, ensure_ascii=False),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="client-report-{rep["id"][:8]}.json"',
            "X-Content-Type-Options": "nosniff",
        },
    )


# ------------------------------------------------------------------
# Persistent In-App Notifications
# ------------------------------------------------------------------
@operations_router.get("/api/notifications")
def list_notifications(
    request: Request,
    unread_only: bool = Query(default=False),
    client_id: str | None = Query(default=None),
    limit: int = Query(default=80, ge=1, le=200),
) -> dict[str, Any]:
    svc = request.app.state.notification_service
    return {
        "unread_count": svc.unread_count(),
        "items": svc.list_notifications(
            unread_only=unread_only,
            client_id=_uuid(client_id, "client") if client_id else None,
            limit=limit,
        ),
    }


@operations_router.post("/api/notifications/{notification_id}/read")
def mark_notification_read(notification_id: str, request: Request) -> dict[str, Any]:
    if not request.app.state.notification_service.mark_read(_uuid(notification_id, "notification")):
        raise HTTPException(status_code=404, detail="Notification not found.")
    return {"ok": True}


@operations_router.post("/api/notifications/read-all")
def mark_all_notifications_read(request: Request) -> dict[str, Any]:
    updated = request.app.state.notification_service.mark_all_read()
    return {"ok": True, "marked_read": updated}
