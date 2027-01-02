"""Domain models for the GSearchAI Visualization layer (Phase 2A).

Separates physical column data types from analytical roles and defines
canonical contracts for normalized query results and dataset profiles.
"""

from enum import Enum
from typing import Any, Dict, List, Optional
import uuid
from pydantic import BaseModel, ConfigDict, Field, field_validator


class PhysicalDataType(str, Enum):
    """Normalized physical data type of a query result column."""

    INTEGER = "INTEGER"
    DECIMAL = "DECIMAL"
    FLOAT = "FLOAT"
    BOOLEAN = "BOOLEAN"
    DATE = "DATE"
    DATETIME = "DATETIME"
    TIME = "TIME"
    STRING = "STRING"
    UUID = "UUID"
    NULL = "NULL"
    UNKNOWN = "UNKNOWN"


class AnalyticalRole(str, Enum):
    """Analytical role of a column for downstream chart recommendation."""

    DIMENSION = "DIMENSION"
    MEASURE = "MEASURE"
    TEMPORAL = "TEMPORAL"
    IDENTIFIER = "IDENTIFIER"
    UNKNOWN = "UNKNOWN"


class ChartType(str, Enum):
    """Supported deterministic chart types (Phase 2B)."""

    BAR = "BAR"
    HORIZONTAL_BAR = "HORIZONTAL_BAR"
    LINE = "LINE"
    AREA = "AREA"
    PIE = "PIE"
    DONUT = "DONUT"
    SCATTER = "SCATTER"
    GROUPED_BAR = "GROUPED_BAR"
    STACKED_BAR = "STACKED_BAR"
    MULTI_LINE = "MULTI_LINE"


class VisualizationKind(str, Enum):
    """High-level visualization suitability kind for a query result."""

    CHART = "CHART"
    KPI = "KPI"
    NONE = "NONE"


class KPIMetric(BaseModel):
    """Single-row scalar KPI metric metadata."""

    model_config = ConfigDict(extra="forbid")

    column_name: str = Field(..., description="Source column name")
    display_label: str = Field(..., description="Human-readable KPI display label")
    value: Optional[Any] = Field(default=None, description="Scalar KPI value")
    physical_type: PhysicalDataType = Field(..., description="Detected physical data type")


class NormalizedResult(BaseModel):
    """Normalized representation of a database query result across NL-to-SQL paths.

    Preserves original row values and a reference to the source result object
    without requiring `raw_result` or re-executing SQL.
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    query_id: Optional[str] = Field(default=None, description="Query execution trace ID")
    database_knowledgebase_id: Optional[uuid.UUID] = Field(
        default=None, description="Target database knowledgebase ID"
    )
    schema_version: str = Field(default="", description="Schema fingerprint or path version")
    source_path: str = Field(
        default="UNKNOWN",
        description="Originating execution path: NEW_DB, LEGACY, QUERY_RESPONSE, or UNKNOWN",
    )
    columns: List[str] = Field(default_factory=list, description="Ordered column names")
    column_types: Dict[str, str] = Field(
        default_factory=dict,
        description="Upstream column data types when populated (e.g. Legacy path)",
    )
    rows: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Original row dictionaries preserved without destructive coercion",
    )
    row_count: int = Field(default=0, ge=0, description="Number of returned rows")
    truncated: bool = Field(default=False, description="Whether the result set was truncated")
    source_result: Optional[Any] = Field(
        default=None,
        exclude=True,
        description="Reference to the original GroundedDatabaseAnswer or QueryResponse object",
    )


class ColumnProfile(BaseModel):
    """Statistical, physical, and analytical profile of a single result column."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., description="Column name")
    physical_type: PhysicalDataType = Field(..., description="Detected physical data type")
    analytical_role: AnalyticalRole = Field(..., description="Detected analytical role")
    declared_type: Optional[str] = Field(
        default=None, description="Upstream declared type from column_types, if any"
    )
    non_null_count: int = Field(default=0, ge=0)
    null_count: int = Field(default=0, ge=0)
    distinct_count: int = Field(default=0, ge=0)
    is_all_null: bool = Field(default=False)
    is_high_cardinality: bool = Field(default=False)
    is_mixed_type: bool = Field(default=False)
    observed_types: List[PhysicalDataType] = Field(default_factory=list)
    has_negative: bool = Field(default=False)
    min_value: Optional[Any] = Field(default=None)
    max_value: Optional[Any] = Field(default=None)
    sample_values: List[Any] = Field(default_factory=list)


class DatasetProfile(BaseModel):
    """Complete dataset profile produced by DataProfiler for chart recommendation."""

    model_config = ConfigDict(extra="forbid")

    query_id: Optional[str] = Field(default=None)
    source_path: str = Field(default="UNKNOWN")
    row_count: int = Field(default=0, ge=0)
    column_count: int = Field(default=0, ge=0)
    truncated: bool = Field(default=False)
    is_empty: bool = Field(default=False)
    columns: List[ColumnProfile] = Field(default_factory=list)
    dimensions: List[str] = Field(default_factory=list)
    measures: List[str] = Field(default_factory=list)
    temporals: List[str] = Field(default_factory=list)
    identifiers: List[str] = Field(default_factory=list)


class ChartRecommendation(BaseModel):
    """Deterministic chart recommendation produced from NormalizedResult and DatasetProfile."""

    model_config = ConfigDict(extra="forbid")

    recommended_chart_type: Optional[ChartType] = Field(
        default=None, description="Primary recommended chart type, or None if not visualizable"
    )
    alternative_chart_types: List[ChartType] = Field(
        default_factory=list,
        description="Compatible alternative chart types that validly represent the same data",
    )
    dimension_columns: List[str] = Field(default_factory=list)
    measure_columns: List[str] = Field(default_factory=list)
    temporal_column: Optional[str] = Field(default=None)
    x_axis_column: Optional[str] = Field(default=None)
    y_axis_columns: List[str] = Field(default_factory=list)
    series_columns: List[str] = Field(default_factory=list)
    recommendation_reason: str = Field(default="")
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    can_visualize: bool = Field(default=False)
    visualization_kind: VisualizationKind = Field(
        default=VisualizationKind.NONE,
        description="Whether result suits a CHART, single-row KPI, or NONE",
    )
    kpi_metrics: List[KPIMetric] = Field(
        default_factory=list,
        description="Structured KPI metrics when visualization_kind == KPI",
    )
    primary_kpi_label: Optional[str] = Field(
        default=None,
        description="Human-readable label for the primary KPI metric",
    )
    is_long_format: bool = Field(
        default=False,
        description="True when multi-series data is in long format (x, series_dimension, measure)",
    )
    series_dimension: Optional[str] = Field(
        default=None,
        description="Column name representing the long-format series grouping dimension",
    )
    missing_series_combinations: int = Field(
        default=0,
        ge=0,
        description="Count of missing (x, series_dimension) pairs in a sparse long-format grid",
    )
    suggest_top_n: Optional[int] = Field(
        default=None,
        ge=1,
        description="Suggested top-N limit when a categorical dimension has high cardinality",
    )
    warnings: List[str] = Field(default_factory=list)


class TooltipConfiguration(BaseModel):
    """Strict tooltip presentation configuration."""

    model_config = ConfigDict(extra="forbid")

    trigger: str = Field(default="axis", description="Tooltip trigger mode: axis or item")
    show_percentage: bool = Field(default=False)
    value_prefix: Optional[str] = Field(default=None)
    value_suffix: Optional[str] = Field(default=None)
    decimal_places: Optional[int] = Field(default=None, ge=0, le=6)


class ChartConfiguration(BaseModel):
    """Strict LLM-assisted chart presentation configuration (Phase 2C).

    Intentionally excludes structural fields (recommended_chart_type, x_axis_column,
    y_axis_columns, series_dimension, source data) so the LLM cannot override them.
    """

    model_config = ConfigDict(extra="forbid")

    chart_title: str = Field(..., min_length=1, max_length=160)
    chart_subtitle: Optional[str] = Field(default=None, max_length=240)

    @field_validator("chart_title")
    @classmethod
    def _validate_non_blank_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("chart_title must not be empty or whitespace")
        return cleaned
    x_axis_label: Optional[str] = Field(default=None, max_length=120)
    y_axis_label: Optional[str] = Field(default=None, max_length=120)
    legend_title: Optional[str] = Field(default=None, max_length=120)
    series_labels: Dict[str, str] = Field(default_factory=dict)
    number_format: Optional[str] = Field(default=None, max_length=64)
    date_format: Optional[str] = Field(default=None, max_length=64)
    tooltip_configuration: TooltipConfiguration = Field(
        default_factory=TooltipConfiguration
    )
    presentation_notes: List[str] = Field(default_factory=list)


class GeneratedChartConfiguration(BaseModel):
    """Result envelope pairing authoritative recommendation with presentation config."""

    model_config = ConfigDict(extra="forbid")

    recommendation: ChartRecommendation
    configuration: ChartConfiguration
    used_fallback: bool = Field(default=False)
    fallback_reason: Optional[str] = Field(default=None)
    model_used: Optional[str] = Field(default=None)
    latency_ms: Optional[int] = Field(default=None, ge=0)
    masking_trace: Optional[Dict[str, Any]] = Field(default=None)


class EChartsBuildResult(BaseModel):
    """Structured output returned by EChartsBuilder (Phase 2D)."""

    model_config = ConfigDict(extra="forbid")

    success: bool = Field(..., description="Whether visualization payload was built safely")
    visualization_kind: VisualizationKind = Field(
        ..., description="CHART, KPI, or NONE"
    )
    recommended_chart_type: Optional[ChartType] = Field(
        default=None, description="Authoritative chart type from ChartRecommendation"
    )
    echarts_option: Optional[Dict[str, Any]] = Field(
        default=None,
        description="JSON-serializable Apache ECharts option dictionary for CHART results",
    )
    kpi_metrics: List[KPIMetric] = Field(
        default_factory=list,
        description="Structured KPI metrics for KPI results",
    )
    primary_kpi_label: Optional[str] = Field(default=None)
    warnings: List[str] = Field(default_factory=list)
    error_message: Optional[str] = Field(default=None)


class VisualizationResponse(BaseModel):
    """API-facing visualization payload attached optionally to query responses (Phase 3A)."""

    model_config = ConfigDict(extra="forbid")

    status: str = Field(
        ...,
        description="Visualization status: ready, kpi, empty, unavailable, or error",
    )
    visualization_kind: VisualizationKind = Field(
        default=VisualizationKind.NONE,
        description="CHART, KPI, or NONE",
    )
    recommended_chart_type: Optional[ChartType] = Field(default=None)
    chart_title: Optional[str] = Field(default=None)
    chart_subtitle: Optional[str] = Field(default=None)
    echarts_option: Optional[Dict[str, Any]] = Field(default=None)
    kpi_metrics: List[KPIMetric] = Field(default_factory=list)
    primary_kpi_label: Optional[str] = Field(default=None)
    alternatives: List[ChartType] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    used_fallback: bool = Field(default=False)
    fallback_reason: Optional[str] = Field(default=None)
    visualization_result_id: Optional[str] = Field(
        default=None,
        description="Opaque short-lived ID for backend chart switching",
    )
    recommendation: Optional[ChartRecommendation] = Field(default=None)
    configuration: Optional[ChartConfiguration] = Field(default=None)
    masking_trace: Optional[Dict[str, Any]] = Field(default=None)


class ChartSwitchRequest(BaseModel):
    """Strict request payload for backend chart switching (Phase 3B)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    result_id: str = Field(..., min_length=8, max_length=128, alias="resultId")
    chart_type: ChartType = Field(..., alias="chartType")


class RetainedVisualizationRecord(BaseModel):
    """Tenant- and user-scoped retained query result + visualization state."""

    model_config = ConfigDict(extra="forbid")

    result_id: str
    tenant_id: str
    user_id: str
    kb_id: Optional[str] = None
    query_id: Optional[str] = None
    user_question: str
    normalized_result: NormalizedResult
    profile: DatasetProfile
    recommendation: ChartRecommendation
    configuration: ChartConfiguration
    created_at_epoch: float
