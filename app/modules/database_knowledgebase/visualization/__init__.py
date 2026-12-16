"""Visualization foundation package for GSearchAI (Phase 2A, 2B, 2B.1, 2C & 2D)."""

from .adapter import ResultAdapter
from .config_generator import ChartConfigurationGenerator
from .echarts_builder import EChartsBuilder
from .models import (
    AnalyticalRole,
    ChartConfiguration,
    ChartRecommendation,
    ChartSwitchRequest,
    ChartType,
    ColumnProfile,
    DatasetProfile,
    EChartsBuildResult,
    GeneratedChartConfiguration,
    KPIMetric,
    NormalizedResult,
    PhysicalDataType,
    RetainedVisualizationRecord,
    TooltipConfiguration,
    VisualizationKind,
    VisualizationResponse,
)
from .profiler import DataProfiler
from .recommender import ChartRecommender
from .service import VisualizationService
from .store import (
    UnsupportedChartSwitchError,
    VisualizationAccessDeniedError,
    VisualizationResultNotFoundError,
    VisualizationResultStore,
    VisualizationStoreUnavailableError,
)

__all__ = [
    "AnalyticalRole",
    "ChartConfiguration",
    "ChartConfigurationGenerator",
    "ChartRecommendation",
    "ChartSwitchRequest",
    "ChartType",
    "ColumnProfile",
    "DataProfiler",
    "DatasetProfile",
    "EChartsBuilder",
    "EChartsBuildResult",
    "GeneratedChartConfiguration",
    "KPIMetric",
    "NormalizedResult",
    "PhysicalDataType",
    "ResultAdapter",
    "RetainedVisualizationRecord",
    "TooltipConfiguration",
    "UnsupportedChartSwitchError",
    "VisualizationAccessDeniedError",
    "VisualizationKind",
    "VisualizationResponse",
    "VisualizationResultNotFoundError",
    "VisualizationResultStore",
    "VisualizationService",
    "VisualizationStoreUnavailableError",
]
