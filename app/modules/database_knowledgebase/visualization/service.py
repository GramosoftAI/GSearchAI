"""Visualization Orchestration Service (Phase 3A & 3B).

Coordinates ResultAdapter, DataProfiler, ChartRecommender,
ChartConfigurationGenerator, EChartsBuilder, and VisualizationResultStore
behind a single fault-isolated entry point for both NEW_DB and Legacy query paths.
"""

import logging
from typing import TYPE_CHECKING, List, Optional, Union

from .adapter import ResultAdapter
from .config_generator import ChartConfigurationGenerator
from .echarts_builder import EChartsBuilder
from .models import (
    ChartType,
    GeneratedChartConfiguration,
    TooltipConfiguration,
    VisualizationKind,
    VisualizationResponse,
)
from .profiler import DataProfiler
from .recommender import ChartRecommender
from .store import (
    UnsupportedChartSwitchError,
    VisualizationAccessDeniedError,
    VisualizationResultNotFoundError,
    VisualizationResultStore,
    VisualizationStoreUnavailableError,
)

if TYPE_CHECKING:
    from app.modules.NEW_DB.schemas import QueryResponse
    from ..answering.models import GroundedDatabaseAnswer

logger = logging.getLogger(__name__)


class VisualizationService:
    """Single orchestration entry point for backend query visualization & switching."""

    def __init__(
        self,
        config_generator: Optional[ChartConfigurationGenerator] = None,
        result_store: Optional[VisualizationResultStore] = None,
    ):
        self.config_generator = config_generator or ChartConfigurationGenerator()
        self.result_store = result_store or VisualizationResultStore()

    @staticmethod
    def is_enabled(
        settings: object,
        include_visualization: Optional[bool] = None,
    ) -> bool:
        """Evaluate global and request-level flags; request cannot override disabled global flag."""
        global_enabled = bool(getattr(settings, "db_kb_visualization_enabled", True))
        if not global_enabled:
            return False
        if include_visualization is None:
            return True
        return bool(include_visualization)

    @staticmethod
    def resolve_switch_http_error(exc: Exception) -> tuple[int, str]:
        """Map domain switch exceptions to safe HTTP status codes and client messages."""
        if isinstance(exc, VisualizationAccessDeniedError):
            return 403, str(exc)
        if isinstance(exc, VisualizationResultNotFoundError):
            return 404, str(exc)
        if isinstance(exc, UnsupportedChartSwitchError):
            return 400, str(exc)
        if isinstance(exc, VisualizationStoreUnavailableError):
            return 503, str(exc)
        return 500, "Failed to switch chart visualization."

    @staticmethod
    def _sanitize_fallback_reason(
        *,
        build_success: bool,
        used_fallback: bool,
        raw_reason: Optional[str],
    ) -> Optional[str]:
        """Avoid leaking raw internal exceptions or provider internals to API clients."""
        if not build_success:
            return "Visualization chart option could not be built"
        if not used_fallback:
            return None
        if raw_reason and "TimeoutError" in raw_reason:
            return "LLM presentation configuration timed out; deterministic fallback used"
        if raw_reason and "unavailable" in raw_reason.lower():
            return "LLM gateway unavailable; deterministic fallback used"
        return "Deterministic fallback presentation configuration applied"

    async def generate_visualization(
        self,
        user_question: str,
        query_result: Union["GroundedDatabaseAnswer", "QueryResponse"],
        *,
        use_llm: bool = True,
        tenant_id: Optional[str] = None,
        user_id: Optional[str] = None,
        kb_id: Optional[str] = None,
        retain_result: bool = True,
    ) -> VisualizationResponse:
        """Build VisualizationResponse from an existing query result without re-executing SQL."""
        try:
            normalized = ResultAdapter.adapt(query_result)
            profile = DataProfiler.profile(normalized)
            recommendation = ChartRecommender.recommend(normalized, profile)

            if use_llm:
                generated_cfg = await self.config_generator.generate(
                    user_question=user_question,
                    recommendation=recommendation,
                    profile=profile,
                    sample_rows=normalized.rows,
                )
            else:
                fallback_cfg = ChartConfigurationGenerator.build_fallback_configuration(
                    recommendation=recommendation,
                    profile=profile,
                )
                generated_cfg = GeneratedChartConfiguration(
                    recommendation=recommendation,
                    configuration=fallback_cfg,
                    used_fallback=False,
                    fallback_reason=None,
                )

            build_result = EChartsBuilder.build(
                result=normalized,
                profile=profile,
                generated_configuration=generated_cfg,
            )

            if not build_result.success:
                logger.warning(
                    "[Visualization] EChartsBuilder returned unsuccessful status "
                    f"(tenant={tenant_id}, query_id={normalized.query_id}): "
                    f"{build_result.error_message}"
                )
                status = "error"
            elif build_result.visualization_kind == VisualizationKind.CHART:
                status = "ready"
            elif build_result.visualization_kind == VisualizationKind.KPI:
                status = "kpi"
            elif profile.is_empty:
                status = "empty"
            else:
                status = "unavailable"

            combined_warnings = list(dict.fromkeys(build_result.warnings))
            if not build_result.success:
                combined_warnings.append(
                    "Chart option generation failed; tabular SQL results remain available."
                )

            visualization_result_id: Optional[str] = None
            if retain_result and status == "ready":
                resolved_kb_id = kb_id or (
                    str(normalized.database_knowledgebase_id)
                    if normalized.database_knowledgebase_id is not None
                    else None
                )
                visualization_result_id, store_warning = await self.result_store.save(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    kb_id=resolved_kb_id,
                    query_id=normalized.query_id,
                    user_question=user_question,
                    normalized_result=normalized,
                    profile=profile,
                    recommendation=recommendation,
                    configuration=generated_cfg.configuration,
                )
                if store_warning and store_warning not in combined_warnings:
                    combined_warnings.append(store_warning)

            safe_fallback_reason = self._sanitize_fallback_reason(
                build_success=build_result.success,
                used_fallback=generated_cfg.used_fallback,
                raw_reason=generated_cfg.fallback_reason,
            )

            return VisualizationResponse(
                status=status,
                visualization_kind=build_result.visualization_kind,
                recommended_chart_type=build_result.recommended_chart_type,
                chart_title=generated_cfg.configuration.chart_title,
                chart_subtitle=generated_cfg.configuration.chart_subtitle,
                echarts_option=build_result.echarts_option,
                kpi_metrics=build_result.kpi_metrics,
                primary_kpi_label=build_result.primary_kpi_label,
                alternatives=list(recommendation.alternative_chart_types),
                warnings=combined_warnings,
                used_fallback=generated_cfg.used_fallback or (not build_result.success),
                fallback_reason=safe_fallback_reason,
                visualization_result_id=visualization_result_id,
                recommendation=recommendation,
                configuration=generated_cfg.configuration,
            )
        except Exception as exc:
            logger.warning(
                f"[Visualization] Pipeline failed safely (tenant={tenant_id}, "
                f"user={user_id}): {type(exc).__name__}: {exc}",
                exc_info=True,
            )
            return VisualizationResponse(
                status="error",
                visualization_kind=VisualizationKind.NONE,
                warnings=["Visualization generation failed; returning SQL results only."],
                used_fallback=True,
                fallback_reason="Visualization pipeline failed safely",
            )

    async def switch_chart_type(
        self,
        *,
        result_id: str,
        requested_chart_type: ChartType,
        tenant_id: Optional[str],
        user_id: Optional[str],
        kb_id: Optional[str] = None,
    ) -> VisualizationResponse:
        """Rebuild an ECharts option for a different chart type without SQL or LLM calls."""
        record = await self.result_store.load(
            result_id=result_id,
            tenant_id=tenant_id,
            user_id=user_id,
        )

        if kb_id is not None and record.kb_id is not None and str(kb_id) != record.kb_id:
            raise VisualizationAccessDeniedError(
                "Visualization result does not belong to this database knowledgebase."
            )

        base_rec = record.recommendation
        if (
            not base_rec.can_visualize
            or base_rec.visualization_kind != VisualizationKind.CHART
            or base_rec.recommended_chart_type is None
        ):
            raise UnsupportedChartSwitchError(
                "Chart switching is not supported for non-chart visualization results."
            )

        allowed_types: List[ChartType] = list(
            dict.fromkeys(
                [base_rec.recommended_chart_type, *base_rec.alternative_chart_types]
            )
        )
        if requested_chart_type not in allowed_types:
            allowed_names = ", ".join(t.value for t in allowed_types)
            raise UnsupportedChartSwitchError(
                f"Chart type '{requested_chart_type.value}' is not supported for this result. "
                f"Allowed chart types: {allowed_names}."
            )

        # Re-profile & re-validate deterministically without calling SQL or LLM
        profile = DataProfiler.profile(record.normalized_result)
        switched_rec = base_rec.model_copy(
            update={"recommended_chart_type": requested_chart_type}
        )

        is_pie_or_scatter = requested_chart_type in (
            ChartType.PIE,
            ChartType.DONUT,
            ChartType.SCATTER,
        )
        updated_tooltip = TooltipConfiguration(
            trigger="item" if is_pie_or_scatter else "axis",
            show_percentage=requested_chart_type in (ChartType.PIE, ChartType.DONUT),
            value_prefix=record.configuration.tooltip_configuration.value_prefix,
            value_suffix=record.configuration.tooltip_configuration.value_suffix,
            decimal_places=record.configuration.tooltip_configuration.decimal_places,
        )
        switched_cfg = record.configuration.model_copy(
            update={"tooltip_configuration": updated_tooltip}
        )

        build_result = EChartsBuilder.build(
            result=record.normalized_result,
            profile=profile,
            generated_configuration=switched_cfg,
            recommendation=switched_rec,
        )
        if not build_result.success or build_result.echarts_option is None:
            raise UnsupportedChartSwitchError(
                build_result.error_message
                or f"Chart type '{requested_chart_type.value}' cannot represent this dataset."
            )

        remaining_alternatives = [t for t in allowed_types if t != requested_chart_type]
        return VisualizationResponse(
            status="ready",
            visualization_kind=VisualizationKind.CHART,
            recommended_chart_type=requested_chart_type,
            chart_title=switched_cfg.chart_title,
            chart_subtitle=switched_cfg.chart_subtitle,
            echarts_option=build_result.echarts_option,
            kpi_metrics=[],
            primary_kpi_label=None,
            alternatives=remaining_alternatives,
            warnings=list(dict.fromkeys(build_result.warnings)),
            used_fallback=False,
            fallback_reason=None,
            visualization_result_id=record.result_id,
            recommendation=switched_rec,
            configuration=switched_cfg,
        )
