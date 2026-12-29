"""Local file source adapter delegating directly to Phase 2 MediaIngestService (zero duplication)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.acquisition.adapter_base import SourceAdapter
from app.acquisition.repository import AcquisitionRepository
from app.acquisition.schemas import (
    AcquisitionState,
    AdapterDiagnostics,
    AvailabilityCheckResult,
    SegmentStatus,
    SourceInspectionResult,
    SourceType,
    SourceValidationResult,
)
from app.services.media_ingest import MediaImportError, MediaIngestService, MediaRepository
from app.storage.paths import UnsafePathError, is_unc_or_network_string, validate_local_source_path


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class LocalFileAdapter(SourceAdapter):
    """Wraps existing Phase 2 local import, hashing, deduplication & FFprobe services."""

    source_type = SourceType.LOCAL_FILE

    def __init__(
        self,
        *,
        ingest_service: MediaIngestService,
        media_repo: MediaRepository,
        acq_repo: AcquisitionRepository,
    ) -> None:
        self.ingest_service = ingest_service
        self.media_repo = media_repo
        self.acq_repo = acq_repo

    def validate_source(self, source_ref: str, **kwargs: Any) -> SourceValidationResult:
        raw = str(source_ref or "").strip()
        if not raw:
            return SourceValidationResult(
                valid=False, source_type=self.source_type, error_code="empty_path", message="File path is empty."
            )
        # Allow referencing an already-imported managed media UUID directly.
        existing = self.media_repo.get_by_id(raw)
        if existing is not None:
            return SourceValidationResult(
                valid=True,
                source_type=self.source_type,
                source_identifier=existing.id,
                normalized_ref_redacted=existing.original_filename,
                acquirable=True,
                message="Existing imported media asset verified.",
                metadata={"media_asset_id": existing.id, "sha256": existing.sha256},
            )
        if is_unc_or_network_string(raw):
            return SourceValidationResult(
                valid=False,
                source_type=self.source_type,
                error_code="network_path_blocked",
                message="Network/UNC paths are rejected by local ingestion security policy.",
            )
        try:
            validated = validate_local_source_path(raw)
        except UnsafePathError as exc:
            return SourceValidationResult(
                valid=False, source_type=self.source_type, error_code="invalid_local_path", message=str(exc)
            )
        return SourceValidationResult(
            valid=True,
            source_type=self.source_type,
            source_identifier=validated.name,
            normalized_ref_redacted=validated.name,
            acquirable=True,
            message="Local media file passed path and readability checks.",
            metadata={"size_bytes": validated.stat().st_size, "extension": validated.suffix.lower()},
        )

    def inspect_source(self, source_ref: str, **kwargs: Any) -> SourceInspectionResult:
        val = self.validate_source(source_ref)
        if not val.valid:
            return SourceInspectionResult(
                source_type=self.source_type,
                source_identifier="",
                original_ref_redacted=Path(source_ref).name if source_ref else "",
                availability_state=AcquisitionState.FAILED.value,
                acquirable=False,
                explanation=val.message,
            )
        existing = self.media_repo.get_by_id(source_ref.strip())
        if existing is not None:
            return SourceInspectionResult(
                source_type=self.source_type,
                source_identifier=existing.id,
                original_ref_redacted=existing.original_filename,
                title=existing.original_filename,
                availability_state=AcquisitionState.READY.value,
                expected_format=existing.container_format,
                expected_size_bytes=existing.file_size_bytes,
                acquirable=True,
                explanation="Already imported in managed Media Library.",
                metadata={"duration_sec": existing.duration_sec, "width": existing.width, "height": existing.height},
            )
        return SourceInspectionResult(
            source_type=self.source_type,
            source_identifier=val.source_identifier,
            original_ref_redacted=val.normalized_ref_redacted,
            title=val.source_identifier,
            availability_state=AcquisitionState.READY.value,
            expected_format=str(val.metadata.get("extension", "")).lstrip("."),
            expected_size_bytes=val.metadata.get("size_bytes"),
            acquirable=True,
            explanation="Ready to import via existing Phase 2 local media ingestion service.",
            metadata=val.metadata,
        )

    def check_availability(self, source_ref: str, **kwargs: Any) -> AvailabilityCheckResult:
        val = self.validate_source(source_ref)
        return AvailabilityCheckResult(
            source_type=self.source_type,
            availability_state=AcquisitionState.READY.value if val.valid else AcquisitionState.FAILED.value,
            reachable=val.valid,
            acquirable=val.valid,
            resumable=False,
            content_length=val.metadata.get("size_bytes"),
            message=val.message,
        )

    def prepare_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.acq_repo.update_session(
            session["id"], status=AcquisitionState.READY.value, event_type="prepared", event_message="Local source ready."
        )

    def start_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        source_ref = str(kwargs.get("source_ref") or session["source_ref_redacted"])
        now = _utc_now()
        self.acq_repo.update_session(
            session["id"], status=AcquisitionState.CAPTURING.value, started_at=now,
            event_type="import_started", event_message="Delegating to Phase 2 MediaIngestService.",
        )
        existing = self.media_repo.get_by_id(source_ref.strip())
        if existing is not None:
            asset = existing
        else:
            try:
                res = self.ingest_service.import_local_file(source_ref)
                asset = res.asset
            except MediaImportError as exc:
                return self.acq_repo.update_session(
                    session["id"],
                    status=AcquisitionState.FAILED.value,
                    error_code=exc.code,
                    error_message=exc.message,
                    ended_at=_utc_now(),
                )
        self.acq_repo.upsert_segment(
            session_id=session["id"],
            sequence_number=1,
            filename=Path(asset.managed_rel_path).name,
            rel_path=asset.managed_rel_path,
            status=SegmentStatus.FINALIZED.value,
            capture_utc_start=now,
            capture_utc_end=_utc_now(),
            duration_sec=float(asset.duration_sec or 0.0),
            size_bytes=asset.file_size_bytes,
            sha256=asset.sha256,
            probe_status="valid",
            video_codec=asset.video_codec,
            audio_stream_count=asset.audio_stream_count,
            finalized_at=_utc_now(),
        )
        return self.acq_repo.update_session(
            session["id"],
            status=AcquisitionState.COMPLETED.value,
            media_asset_id=asset.id,
            ended_at=_utc_now(),
            event_type="completed",
            event_message="Local media registered and verified via Phase 2 ingestion.",
        )

    def get_acquisition_status(self, session_id: str) -> dict[str, Any]:
        return self.acq_repo.get_session(session_id) or {}

    def request_stop(self, session_id: str) -> dict[str, Any]:
        return self.acq_repo.get_session(session_id) or {}

    def recover_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.acq_repo.get_session(session["id"]) or {}

    def finalize_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return self.acq_repo.get_session(session["id"]) or {}

    def get_diagnostics(self) -> AdapterDiagnostics:
        return AdapterDiagnostics(
            adapter_id="local_file",
            source_type=self.source_type,
            available=True,
            status="OK",
            summary="Delegates directly to Phase 2 MediaIngestService (streaming SHA-256 + FFprobe).",
            capabilities={"supports_managed_media_id": True, "supports_local_cli_import": True},
            limitations=["Browser UI uploads continue through chunked /api/uploads protocol (no raw server paths)."],
        )
