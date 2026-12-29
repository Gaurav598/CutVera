"""FastAPI application factory for CutVera (loopback-only + static SPA)."""

from __future__ import annotations

import logging
import mimetypes
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response

from app import __version__
from app.api.acquisition_routes import acquisition_router
from app.api.evaluation_routes import evaluation_router
from app.api.hardening_routes import hardening_router
from app.api.extras_routes import extras_router
from app.workspace.nle_export import NleExportService
from app.api.instagram_routes import instagram_router
from app.api.operations_routes import operations_router
from app.api.pipeline_routes import pipeline_router
from app.api.publishing_routes import publishing_router
from app.api.routes import router
from app.api.vision_routes import vision_router
from app.api.workspace_routes import workspace_router
from app.acquisition.service import SourceAcquisitionService
from app.compliance.backup_restore import BackupRestoreService
from app.compliance.diagnostics import AnalyticsSyncPolicyService, OperationalDiagnosticsService
from app.compliance.privacy import ClientPrivacyService
from app.compliance.youtube_lifecycle import YouTubeDataLifecycleService
from app.evaluation.service import EvaluationService
from app.publishing.analytics import AnalyticsService
from app.publishing.campaigns import CampaignService
from app.publishing.instagram_service import InstagramPublishingService
from app.publishing.notifications import NotificationService
from app.publishing.reporting import ClientReportService
from app.publishing.schemas import PublishingProviderError
from app.publishing.service import PublishingService
from app.publishing.vault import TokenVault


class _UnavailableTokenVault(TokenVault):
    """Refuses token persistence/decryption when OS-backed DPAPI vault is unavailable."""

    scheme = "unavailable"

    def encrypt(self, plaintext: str) -> str:
        raise PublishingProviderError(
            "vault_unavailable",
            "OS-backed token vault (Windows DPAPI) is unavailable. Refusing insecure plaintext storage.",
        )

    def decrypt(self, ciphertext_b64: str) -> str:
        raise PublishingProviderError(
            "vault_unavailable",
            "OS-backed token vault (Windows DPAPI) is unavailable.",
            reauth_required=True,
        )
from app.vision.service import CandidateVisualAnalysisService, EmbeddingService, ModelBenchmarkService
from app.config import DEFAULT_APP_ROOT, AppConfig, ensure_runtime_dirs, load_config
from app.detection.repository import DetectionRepository
from app.jobs.lifecycle import JobRepository, LocalJobRunner
from app.pipeline.orchestrator import RecordedVideoPipelineOrchestrator
from app.pipeline.recovery import recover_interrupted_pipeline_runs
from app.pipeline.repositories import PipelineRepository
from app.logging_setup import configure_logging
from app.rendering.repository import RenderRepository
from app.security import LoopbackSecurityMiddleware, register_exception_handlers
from app.services.media_ingest import MediaIngestService, MediaRepository
from app.services.resources import ResourceManager
from app.storage.cache import AnalysisCache
from app.storage.database import Database
from app.storage.paths import UnsafePathError, ensure_safe_contained_path
from app.transcription.repository import TranscriptionRepository
from app.workspace.deliveries import DeliveryService
from app.workspace.editor_service import EditorService
from app.workspace.repository import WorkspaceRepository
from app.workspace.uploads import UploadService

logger = logging.getLogger("autoclipper.api")


def create_app(
    config: AppConfig | None = None,
    *,
    base_dir: Path | None = None,
    allow_testserver: bool = False,
    setup_logging: bool = True,
) -> FastAPI:
    """Build the loopback-only FastAPI app with SQLite WAL v5, workspace services, and optional built SPA."""
    resolved_config = config if config is not None else load_config()
    resolved_base = (base_dir or DEFAULT_APP_ROOT).resolve()
    ensure_runtime_dirs(resolved_config, resolved_base)

    if setup_logging:
        configure_logging(resolved_config, resolved_base)

    db = Database.from_config(resolved_config, resolved_base)
    db.initialize()
    resources = ResourceManager.from_config(resolved_config)
    cache = AnalysisCache.from_config(resolved_config, db, resolved_base)
    media_repo = MediaRepository(db)
    job_repo = JobRepository(db, default_max_retries=resolved_config.limits.default_max_retries)
    tx_repo = TranscriptionRepository(db)
    det_repo = DetectionRepository(db)
    render_repo = RenderRepository(db)
    render_repo.seed_defaults()
    ws_repo = WorkspaceRepository(db)
    ingest_service = MediaIngestService.from_config(
        resolved_config, db, base_dir=resolved_base, resources=resources, cache=cache
    )
    upload_service = UploadService(
        config=resolved_config, db=db, ingest_service=ingest_service, base_dir=resolved_base
    )
    upload_service.cleanup_expired_sessions()
    delivery_service = DeliveryService(config=resolved_config, db=db, base_dir=resolved_base)
    editor_service = EditorService(
        config=resolved_config, db=db, base_dir=resolved_base, resources=resources
    )
    pipeline_repo = PipelineRepository(db)
    pipeline_orchestrator = RecordedVideoPipelineOrchestrator(
        config=resolved_config,
        db=db,
        base_dir=resolved_base,
        resources=resources,
        cache=cache,
        delivery_service=delivery_service,
    )
    acquisition_service = SourceAcquisitionService(
        config=resolved_config,
        db=db,
        ingest_service=ingest_service,
        media_repo=media_repo,
        base_dir=resolved_base,
        resources=resources,
    )
    recovered_acq = acquisition_service.repo.recover_interrupted_sessions()
    if recovered_acq:
        logger.warning(
            "Recovered interrupted acquisition sessions",
            extra={"count": len(recovered_acq), "session_ids": [s["id"] for s in recovered_acq[:20]]},
        )
    evaluation_service = EvaluationService(config=resolved_config, db=db)
    vision_service = CandidateVisualAnalysisService(
        config=resolved_config,
        db=db,
        base_dir=resolved_base,
        resources=resources,
    )
    vision_benchmark_service = ModelBenchmarkService(vision_service)
    embedding_service = EmbeddingService(
        config=resolved_config,
        db=db,
        adapter=vision_service.adapter,
    )
    try:
        publishing_service = PublishingService(
            config=resolved_config,
            db=db,
            base_dir=resolved_base,
        )
    except PublishingProviderError as exc:
        logger.warning("DPAPI vault unavailable; refusing plaintext storage", extra={"code": exc.code})
        publishing_service = PublishingService(
            config=resolved_config,
            db=db,
            base_dir=resolved_base,
            vault=_UnavailableTokenVault(),
        )
    recovered_pub = publishing_service.recover_on_startup()
    if recovered_pub:
        logger.warning(
            "Recovered interrupted publishing uploads from previous session",
            extra={"count": len(recovered_pub), "job_ids": recovered_pub[:20]},
        )
    try:
        instagram_service = InstagramPublishingService(
            config=resolved_config,
            db=db,
            base_dir=resolved_base,
        )
    except PublishingProviderError as exc:
        logger.warning("DPAPI vault unavailable for Instagram publishing; refusing plaintext storage", extra={"code": exc.code})
        instagram_service = InstagramPublishingService(
            config=resolved_config,
            db=db,
            base_dir=resolved_base,
            vault=_UnavailableTokenVault(),
        )
    notification_service = NotificationService(db)
    campaign_service = CampaignService(
        db=db,
        repo=publishing_service.repo,
        yt_service=publishing_service,
        ig_service=instagram_service,
        notifications=notification_service,
    )
    # Hook due Instagram local-scheduled jobs into the SINGLE existing UTC scheduler!
    publishing_service.set_instagram_due_handler(campaign_service.execute_due_instagram_job)
    analytics_service = AnalyticsService(
        db=db,
        yt_service=publishing_service,
        ig_service=instagram_service,
        notifications=notification_service,
    )
    client_report_service = ClientReportService(db)
    yt_lifecycle_service = YouTubeDataLifecycleService(db)
    client_privacy_service = ClientPrivacyService(db)
    backup_service = BackupRestoreService(db=db, config=resolved_config)
    analytics_sync_policy_service = AnalyticsSyncPolicyService(db)
    diagnostics_service = OperationalDiagnosticsService(db=db, config=resolved_config, base_dir=resolved_base)
    nle_export_service = NleExportService(db=db, data_dir=resolved_config.resolved_data_dir(resolved_base))
    recovered_pipes = recover_interrupted_pipeline_runs(
        db=db,
        pipeline_repo=pipeline_repo,
        data_dir=resolved_config.resolved_data_dir(resolved_base),
        originals_dir=resolved_config.resolved_media_originals_dir(resolved_base),
        renders_dir=resolved_config.resolved_renders_dir(resolved_base),
    )
    if recovered_pipes:
        logger.warning(
            "Recovered interrupted pipeline runs",
            extra={"count": len(recovered_pipes), "run_ids": [r["id"] for r in recovered_pipes[:20]]},
        )
    job_runner = LocalJobRunner(job_repo, max_workers=resolved_config.limits.max_concurrent_jobs)
    csrf_token = secrets.token_urlsafe(32)
    frontend_dist = resolved_config.resolved_frontend_dist_dir(resolved_base)

    recovered = job_repo.recover_interrupted_jobs()
    if recovered:
        logger.warning(
            "Recovered interrupted jobs from previous session",
            extra={"count": len(recovered), "job_ids": [j.id for j in recovered[:20]]},
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        publishing_service.start_scheduler()
        try:
            yield
        finally:
            publishing_service.stop_scheduler()
            job_runner.shutdown(wait=False)

    app = FastAPI(
        title="CutVera Local API",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.config = resolved_config
    app.state.base_dir = resolved_base
    app.state.started_at = time.monotonic()
    app.state.csrf_token = csrf_token
    app.state.db = db
    app.state.resources = resources
    app.state.cache = cache
    app.state.media_repo = media_repo
    app.state.job_repo = job_repo
    app.state.tx_repo = tx_repo
    app.state.det_repo = det_repo
    app.state.render_repo = render_repo
    app.state.ws_repo = ws_repo
    app.state.ingest_service = ingest_service
    app.state.upload_service = upload_service
    app.state.delivery_service = delivery_service
    app.state.editor_service = editor_service
    app.state.pipeline_repo = pipeline_repo
    app.state.pipeline_orchestrator = pipeline_orchestrator
    app.state.acquisition_service = acquisition_service
    app.state.evaluation_service = evaluation_service
    app.state.vision_service = vision_service
    app.state.vision_benchmark_service = vision_benchmark_service
    app.state.embedding_service = embedding_service
    app.state.publishing_service = publishing_service
    app.state.instagram_service = instagram_service
    app.state.notification_service = notification_service
    app.state.campaign_service = campaign_service
    app.state.analytics_service = analytics_service
    app.state.client_report_service = client_report_service
    app.state.yt_lifecycle_service = yt_lifecycle_service
    app.state.client_privacy_service = client_privacy_service
    app.state.backup_service = backup_service
    app.state.analytics_sync_policy_service = analytics_sync_policy_service
    app.state.diagnostics_service = diagnostics_service
    app.state.nle_export_service = nle_export_service
    app.state.job_runner = job_runner
    app.state.frontend_dist = frontend_dist

    app.add_middleware(
        LoopbackSecurityMiddleware,
        config=resolved_config,
        csrf_token=csrf_token,
        allow_testserver=allow_testserver,
    )
    register_exception_handlers(app)
    app.include_router(router)
    app.include_router(workspace_router)
    app.include_router(pipeline_router)
    app.include_router(acquisition_router)
    app.include_router(evaluation_router)
    app.include_router(vision_router)
    app.include_router(publishing_router)
    app.include_router(instagram_router)
    app.include_router(operations_router)
    app.include_router(hardening_router)
    app.include_router(extras_router)

    # Same-origin static SPA fallback (never intercepts /api/* routes!).
    @app.get("/{spa_path:path}", include_in_schema=False)
    def serve_frontend_spa(spa_path: str, request: Request) -> Response:
        if spa_path.startswith("api/") or spa_path == "api":
            raise HTTPException(status_code=404, detail="API endpoint not found.")
        dist_root = request.app.state.frontend_dist
        index_html = dist_root / "index.html"
        if not index_html.is_file():
            raise HTTPException(status_code=404, detail="Frontend bundle not built. Run npm run build in frontend/.")
        if spa_path:
            try:
                asset_path = ensure_safe_contained_path(
                    dist_root / spa_path, dist_root, label="frontend asset"
                )
                if asset_path.is_file():
                    media_type, _ = mimetypes.guess_type(asset_path.name)
                    if asset_path.suffix.lower() == ".js":
                        media_type = "application/javascript"
                    cache_hdr = (
                        "public, max-age=31536000, immutable"
                        if spa_path.startswith("assets/")
                        else "no-cache"
                    )
                    return FileResponse(
                        asset_path,
                        media_type=media_type or "application/octet-stream",
                        headers={"Cache-Control": cache_hdr},
                    )
            except UnsafePathError as exc:
                raise HTTPException(status_code=403, detail="Disallowed path.") from exc
        return FileResponse(index_html, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})

    logger.info(
        "CutVera API initialized",
        extra={
            "host": resolved_config.server.host,
            "port": resolved_config.server.port,
            "version": __version__,
            "spa_built": (frontend_dist / "index.html").is_file(),
        },
    )
    return app
