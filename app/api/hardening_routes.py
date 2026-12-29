"""Phase 17 Hardening, Diagnostics, YouTube Lifecycle, Privacy, Analytics Sync Policy & Backup/Restore API routes."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.compliance.diagnostics import get_api_compatibility_matrix

hardening_router = APIRouter(tags=["hardening-compliance"])


def _uuid(raw: str, label: str) -> str:
    try:
        return str(uuid.UUID(str(raw).strip()))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid {label} identifier.") from exc


class DeleteYouTubeDataRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purge_immediately: bool = True
    disconnect_credentials: bool = True
    reason: str = Field(default="user_requested", max_length=200)


class DeleteClientRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmed: bool = False
    delete_api_data: bool = True
    reason: str = Field(default="client_deletion_request", max_length=200)


class AnalyticsSyncPolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: str = Field(min_length=1, max_length=64)
    provider: str = Field(pattern="^(youtube|instagram)$")
    enabled: bool = False
    interval_minutes: int = Field(default=1440, ge=60, le=43_200)
    daily_quota_budget: int = Field(default=100, ge=1, le=100_000)


class BackupCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dest_dir: str | None = Field(default=None, max_length=260)
    notes: str = Field(default="", max_length=240)


class BackupPathRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle_dir: str = Field(min_length=1, max_length=260)


class BackupRestoreIsolatedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle_dir: str = Field(min_length=1, max_length=260)
    isolated_target_dir: str = Field(min_length=1, max_length=260)
    confirmed: bool = False


@hardening_router.get("/api/hardening/diagnostics")
def get_operational_diagnostics(request: Request) -> dict[str, Any]:
    return request.app.state.diagnostics_service.collect()


@hardening_router.get("/api/hardening/api-versions")
def get_api_versions(request: Request) -> dict[str, Any]:
    return get_api_compatibility_matrix(request.app.state.config)


@hardening_router.get("/api/hardening/youtube-lifecycle")
def list_youtube_lifecycle(request: Request, client_id: str | None = Query(default=None)) -> dict[str, Any]:
    cid = _uuid(client_id, "client") if client_id else None
    return {"items": request.app.state.yt_lifecycle_service.list_records(client_id=cid)}


@hardening_router.post("/api/hardening/youtube-lifecycle/run-cleanup")
def run_youtube_lifecycle_cleanup(request: Request) -> dict[str, Any]:
    return request.app.state.yt_lifecycle_service.run_lifecycle_cleanup()


@hardening_router.post("/api/hardening/youtube-lifecycle/{connection_id}/request-deletion")
def request_youtube_data_deletion(connection_id: str, body: DeleteYouTubeDataRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.yt_lifecycle_service.request_user_data_deletion(
            _uuid(connection_id, "connection"),
            purge_immediately=body.purge_immediately,
            disconnect_credentials=body.disconnect_credentials,
            reason=body.reason,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@hardening_router.get("/api/hardening/analytics-policies")
def list_analytics_sync_policies(request: Request, client_id: str | None = Query(default=None)) -> dict[str, Any]:
    cid = _uuid(client_id, "client") if client_id else None
    return {"items": request.app.state.analytics_sync_policy_service.list_policies(client_id=cid)}


@hardening_router.put("/api/hardening/analytics-policies")
def upsert_analytics_sync_policy(body: AnalyticsSyncPolicyRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.analytics_sync_policy_service.upsert_policy(
            account_id=_uuid(body.account_id, "account"),
            provider=body.provider,
            enabled=body.enabled,
            interval_minutes=body.interval_minutes,
            daily_quota_budget=body.daily_quota_budget,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@hardening_router.get("/api/hardening/clients/{client_id}/deletion-preview")
def preview_client_deletion(client_id: str, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.client_privacy_service.preview_client_deletion(_uuid(client_id, "client"))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@hardening_router.post("/api/hardening/clients/{client_id}/delete")
def execute_client_deletion(client_id: str, body: DeleteClientRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.client_privacy_service.execute_client_deletion(
            _uuid(client_id, "client"),
            confirmed=body.confirmed,
            delete_api_data=body.delete_api_data,
            reason=body.reason,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@hardening_router.get("/api/hardening/deletion-audit")
def list_deletion_audit(request: Request, limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    return {"items": request.app.state.client_privacy_service.list_deletion_requests(limit=limit)}


@hardening_router.get("/api/hardening/backups")
def list_backups(request: Request) -> dict[str, Any]:
    return {"items": request.app.state.backup_service.list_backups()}


@hardening_router.post("/api/hardening/backups/create", status_code=201)
def create_backup(body: BackupCreateRequest, request: Request) -> dict[str, Any]:
    cfg = request.app.state.config
    base = request.app.state.base_dir
    dest = Path(body.dest_dir) if body.dest_dir else (cfg.resolved_data_dir(base) / "backups")
    try:
        return request.app.state.backup_service.create_verified_backup(dest, notes=body.notes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@hardening_router.post("/api/hardening/backups/verify")
def verify_backup(body: BackupPathRequest, request: Request) -> dict[str, Any]:
    return request.app.state.backup_service.verify_backup(Path(body.bundle_dir))


@hardening_router.post("/api/hardening/backups/restore-isolated")
def restore_backup_isolated(body: BackupRestoreIsolatedRequest, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.backup_service.restore_to_isolated_dir(
            Path(body.bundle_dir), Path(body.isolated_target_dir), confirmed=body.confirmed
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
