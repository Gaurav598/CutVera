"""Phase 11 optional local multimodal visual intelligence & evidence verification package."""

from app.vision.editorial import derive_visual_recommendation
from app.vision.schemas import (
    SamplingConfig,
    VisualAnalysisOutput,
    VisualClaimItem,
    VisualRecommendation,
    VisualVerificationStatus,
)

__all__ = [
    "SamplingConfig",
    "VisualAnalysisOutput",
    "VisualClaimItem",
    "VisualRecommendation",
    "VisualVerificationStatus",
    "derive_visual_recommendation",
]
