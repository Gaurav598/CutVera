"""Common abstract SourceAdapter contract for all Phase 8 acquisition paths."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from app.acquisition.schemas import (
    AdapterDiagnostics,
    AvailabilityCheckResult,
    SourceInspectionResult,
    SourceType,
    SourceValidationResult,
)


class SourceAdapter(ABC):
    """Extensible source acquisition contract keeping downstream pipelines decoupled."""

    source_type: SourceType

    @abstractmethod
    def validate_source(self, source_ref: str, **kwargs: Any) -> SourceValidationResult: ...

    @abstractmethod
    def inspect_source(self, source_ref: str, **kwargs: Any) -> SourceInspectionResult: ...

    @abstractmethod
    def check_availability(self, source_ref: str, **kwargs: Any) -> AvailabilityCheckResult: ...

    @abstractmethod
    def prepare_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]: ...

    @abstractmethod
    def start_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]: ...

    @abstractmethod
    def get_acquisition_status(self, session_id: str) -> dict[str, Any]: ...

    @abstractmethod
    def request_stop(self, session_id: str) -> dict[str, Any]: ...

    @abstractmethod
    def recover_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]: ...

    @abstractmethod
    def finalize_acquisition(self, session: dict[str, Any], **kwargs: Any) -> dict[str, Any]: ...

    @abstractmethod
    def get_diagnostics(self) -> AdapterDiagnostics: ...
