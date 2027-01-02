"""LLM-Assisted Chart Configuration Generator (Phase 2C).

Reuses the existing GSearchAI LLMGateway (`app/core/multi_llm`) to generate
presentation metadata (`ChartConfiguration`) while keeping `ChartRecommendation`
and original query results strictly authoritative.
"""

import asyncio
import json
import logging
import os
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set
import yaml

if TYPE_CHECKING:
    from ..masking import ColumnMaskingContext

from pydantic import ValidationError

from app.core.config import get_settings
from app.core.multi_llm.config.schema import LLMConfigModel
from app.core.multi_llm.factory import LLMProviderFactory
from app.core.multi_llm.gateway.gateway import LLMGateway
from app.core.multi_llm.router.router import LLMRouter
from app.core.multi_llm.types import LLMRequest, Message, TaskType
from ..observability.langfuse_bridge import dbkb_stage_span, safe_stage_update

from .models import (
    AnalyticalRole,
    ChartConfiguration,
    ChartRecommendation,
    ChartType,
    DatasetProfile,
    GeneratedChartConfiguration,
    PhysicalDataType,
    TooltipConfiguration,
    VisualizationKind,
)

logger = logging.getLogger(__name__)

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z0-9_]+)\}")
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)


def _humanize_label(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name.strip())
    spaced = spaced.replace("_", " ").replace("-", " ")
    words = [w for w in spaced.split() if w]
    return " ".join(w.capitalize() for w in words) if words else name


class ChartConfigurationGenerator:
    """Generates strict presentation metadata via the existing LLMGateway with safe fallback."""

    MAX_SAMPLE_ROWS = 5
    MAX_CELL_CHARS = 80
    MAX_OUTPUT_TOKENS = 512
    DEFAULT_TIMEOUT_SECONDS = 12.0

    _default_gateway: Optional[LLMGateway] = None

    def __init__(
        self,
        gateway: Optional[LLMGateway] = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ):
        self._gateway = gateway
        self.timeout_seconds = timeout_seconds

    @classmethod
    def _resolve_env_placeholders(cls, obj: Any, env_fallback: Dict[str, str]) -> Any:
        if isinstance(obj, str):
            def _replace(match: re.Match) -> str:
                var_name = match.group(1)
                return os.environ.get(var_name) or env_fallback.get(var_name, "")

            return _ENV_VAR_RE.sub(_replace, obj)
        if isinstance(obj, dict):
            return {
                k: cls._resolve_env_placeholders(v, env_fallback)
                for k, v in obj.items()
            }
        if isinstance(obj, list):
            return [cls._resolve_env_placeholders(item, env_fallback) for item in obj]
        return obj

    @classmethod
    def _get_or_create_default_gateway(cls) -> Optional[LLMGateway]:
        if cls._default_gateway is not None:
            return cls._default_gateway

        routing_path = (
            Path(__file__).resolve().parents[3] / "core" / "multi_llm" / "config" / "routing.yaml"
        )
        if not routing_path.exists():
            logger.warning(f"[Visualization] routing.yaml not found at {routing_path}")
            return None

        try:
            settings = get_settings()
            env_fallback = {
                "DEEPINFRA_API_URL": getattr(
                    settings, "deepinfra_api_url", "https://api.deepinfra.com/v1/openai"
                ),
                "DEEPINFRA_API_KEY": getattr(settings, "deepinfra_api_key", ""),
                "MODEL_ANSWER": getattr(settings, "model_answer", "deepseek-ai/DeepSeek-V3"),
                "MODEL_INTENT": getattr(settings, "model_intent", "deepseek-ai/DeepSeek-V3"),
                "MODEL_EXTRACTION": getattr(settings, "model_extraction", "deepseek-ai/DeepSeek-V3"),
                "MODEL_EMBEDDING": getattr(settings, "model_embedding", ""),
                "MODEL_NL_TO_CYPHER": getattr(settings, "model_nl_to_cypher", ""),
                "MODEL_RERANKER": getattr(settings, "model_reranker", ""),
                "MODEL_MEMORY": getattr(settings, "model_memory", ""),
                "MODEL_VISION": getattr(settings, "model_vision", ""),
            }
            raw_yaml = yaml.safe_load(routing_path.read_text(encoding="utf-8")) or {}
            resolved = cls._resolve_env_placeholders(raw_yaml, env_fallback)
            config = LLMConfigModel.model_validate(resolved)
            factory = LLMProviderFactory(config)
            router = LLMRouter(config, factory)
            cls._default_gateway = LLMGateway(config, router)
            return cls._default_gateway
        except Exception as exc:
            logger.warning(f"[Visualization] Unable to initialize default LLMGateway: {exc}")
            return None

    def _get_gateway(self) -> Optional[LLMGateway]:
        if self._gateway is not None:
            return self._gateway
        return self._get_or_create_default_gateway()

    @classmethod
    def _sanitize_sample_rows(
        cls,
        sample_rows: Optional[List[Dict[str, Any]]],
        recommendation: ChartRecommendation,
        profile: DatasetProfile,
    ) -> List[Dict[str, Any]]:
        """Limit row count, drop identifier columns, and bound cell sizes before LLM calls."""
        if not sample_rows:
            return []

        identifier_cols = {
            c.name
            for c in profile.columns
            if c.analytical_role == AnalyticalRole.IDENTIFIER
        }

        allowed_cols: List[str] = []
        for col in [
            recommendation.x_axis_column,
            recommendation.temporal_column,
            recommendation.series_dimension,
            *recommendation.y_axis_columns,
            *recommendation.dimension_columns,
            *recommendation.measure_columns,
        ]:
            if col and col not in identifier_cols and col not in allowed_cols:
                allowed_cols.append(col)

        sanitized: List[Dict[str, Any]] = []
        for row in sample_rows[: cls.MAX_SAMPLE_ROWS]:
            if not isinstance(row, dict):
                continue
            clean_row: Dict[str, Any] = {}
            for col in allowed_cols:
                if col not in row:
                    continue
                val = row[col]
                if isinstance(val, str) and len(val) > cls.MAX_CELL_CHARS:
                    val = val[: cls.MAX_CELL_CHARS] + "..."
                clean_row[col] = val
            if clean_row:
                sanitized.append(clean_row)
        return sanitized

    @classmethod
    def build_fallback_configuration(
        cls,
        recommendation: ChartRecommendation,
        profile: DatasetProfile,
    ) -> ChartConfiguration:
        """Build deterministic presentation metadata without an LLM."""
        if recommendation.visualization_kind == VisualizationKind.KPI:
            title = recommendation.primary_kpi_label or "KPI Summary"
            series_labels = {
                m.column_name: m.display_label for m in recommendation.kpi_metrics
            }
            return ChartConfiguration(
                chart_title=title,
                chart_subtitle="Single-row KPI summary",
                series_labels=series_labels,
                number_format=cls._infer_number_format(recommendation, profile),
                tooltip_configuration=TooltipConfiguration(trigger="item"),
                presentation_notes=list(recommendation.warnings),
            )

        if not recommendation.can_visualize or recommendation.recommended_chart_type is None:
            return ChartConfiguration(
                chart_title="No Visualization Available",
                chart_subtitle=recommendation.recommendation_reason or None,
                tooltip_configuration=TooltipConfiguration(trigger="item"),
                presentation_notes=list(recommendation.warnings),
            )

        x_label = _humanize_label(recommendation.x_axis_column)
        y_labels = [
            _humanize_label(c) or c for c in recommendation.y_axis_columns
        ]
        y_joined = ", ".join(y_labels) if y_labels else "Value"

        if x_label and recommendation.series_dimension:
            s_label = _humanize_label(recommendation.series_dimension)
            title = f"{y_joined} by {x_label} and {s_label}"
        elif x_label:
            title = f"{y_joined} by {x_label}"
        else:
            title = y_joined

        subtitle = (
            f"Showing {profile.row_count} returned rows (truncated)"
            if profile.truncated
            else None
        )

        legend_title: Optional[str] = None
        if recommendation.series_dimension:
            legend_title = _humanize_label(recommendation.series_dimension)
        elif len(recommendation.y_axis_columns) > 1:
            legend_title = "Metrics"

        chart_type = recommendation.recommended_chart_type
        is_pie_or_scatter = chart_type in (
            ChartType.PIE,
            ChartType.DONUT,
            ChartType.SCATTER,
        )

        return ChartConfiguration(
            chart_title=title[:160],
            chart_subtitle=subtitle,
            x_axis_label=x_label,
            y_axis_label=y_joined[:120] if y_joined else None,
            legend_title=legend_title,
            series_labels={
                c: (_humanize_label(c) or c) for c in recommendation.y_axis_columns
            },
            number_format=cls._infer_number_format(recommendation, profile),
            date_format=cls._infer_date_format(recommendation, profile),
            tooltip_configuration=TooltipConfiguration(
                trigger="item" if is_pie_or_scatter else "axis",
                show_percentage=chart_type in (ChartType.PIE, ChartType.DONUT),
            ),
            presentation_notes=list(recommendation.warnings),
        )

    @classmethod
    def _infer_number_format(
        cls,
        recommendation: ChartRecommendation,
        profile: DatasetProfile,
    ) -> Optional[str]:
        profile_map = {c.name: c for c in profile.columns}
        measure_types = [
            profile_map[m].physical_type
            for m in recommendation.measure_columns
            if m in profile_map
        ]
        if any(
            t in (PhysicalDataType.DECIMAL, PhysicalDataType.FLOAT)
            for t in measure_types
        ):
            return "decimal"
        if any(t == PhysicalDataType.INTEGER for t in measure_types):
            return "integer"
        return None

    @classmethod
    def _infer_date_format(
        cls,
        recommendation: ChartRecommendation,
        profile: DatasetProfile,
    ) -> Optional[str]:
        if not recommendation.temporal_column:
            return None
        profile_map = {c.name: c for c in profile.columns}
        col = profile_map.get(recommendation.temporal_column)
        if not col:
            return None
        if col.physical_type == PhysicalDataType.DATE:
            return "YYYY-MM-DD"
        if col.physical_type == PhysicalDataType.DATETIME:
            return "YYYY-MM-DD HH:mm"
        if col.physical_type == PhysicalDataType.TIME:
            return "HH:mm:ss"
        if col.physical_type == PhysicalDataType.INTEGER and "year" in col.name.lower():
            return "YYYY"
        return None

    @classmethod
    def _build_messages(
        cls,
        user_question: str,
        recommendation: ChartRecommendation,
        profile: DatasetProfile,
        sanitized_rows: List[Dict[str, Any]],
    ) -> List[Message]:
        col_metadata = [
            {
                "name": c.name,
                "physical_type": c.physical_type.value,
                "analytical_role": c.analytical_role.value,
                "distinct_count": c.distinct_count,
                "has_negative": c.has_negative,
            }
            for c in profile.columns
            if c.analytical_role != AnalyticalRole.IDENTIFIER
        ]

        context_payload = {
            "user_question": user_question,
            "locked_recommendation": {
                "chart_type": recommendation.recommended_chart_type.value
                if recommendation.recommended_chart_type
                else None,
                "x_axis_column": recommendation.x_axis_column,
                "y_axis_columns": recommendation.y_axis_columns,
                "temporal_column": recommendation.temporal_column,
                "is_long_format": recommendation.is_long_format,
                "series_dimension": recommendation.series_dimension,
                "missing_series_combinations": recommendation.missing_series_combinations,
                "suggest_top_n": recommendation.suggest_top_n,
            },
            "dataset_summary": {
                "row_count": profile.row_count,
                "truncated": profile.truncated,
                "columns": col_metadata,
            },
            "sample_rows": sanitized_rows,
            "output_schema": ChartConfiguration.model_json_schema(),
        }

        system_prompt = (
            "You are a data visualization presentation designer for GSearchAI.\n"
            "Generate ONLY a JSON object matching `ChartConfiguration` with human-friendly labels and formatting.\n"
            "STRICT RULES:\n"
            "1. Output ONLY valid JSON matching the exact schema keys: chart_title, chart_subtitle, "
            "x_axis_label, y_axis_label, legend_title, series_labels, number_format, date_format, "
            "tooltip_configuration, presentation_notes.\n"
            "2. Do NOT include or override chart_type, recommended_chart_type, x_axis_column, "
            "y_axis_columns, series_dimension, or source data.\n"
            "3. Keys in series_labels must ONLY reference existing column names or observed series values.\n"
            "4. Do NOT invent data values or SQL.\n"
            "5. If any sample cell contains a placeholder token such as `[VAL_...]`, preserve that exact token verbatim if referenced—do NOT add privacy disclaimers."
        )

        return [
            Message(role="system", content=system_prompt),
            Message(
                role="user",
                content=json.dumps(context_payload, default=str, ensure_ascii=False),
            ),
        ]

    @classmethod
    def _strip_json_fences(cls, raw_text: str) -> str:
        match = _CODE_FENCE_RE.match(raw_text or "")
        return match.group(1) if match else (raw_text or "").strip()

    @classmethod
    def _allowed_series_keys(
        cls,
        recommendation: ChartRecommendation,
        profile: DatasetProfile,
        sample_rows: Optional[List[Dict[str, Any]]],
    ) -> Set[str]:
        allowed: Set[str] = {
            c.name
            for c in profile.columns
            if c.analytical_role != AnalyticalRole.IDENTIFIER
        }
        if recommendation.is_long_format and recommendation.series_dimension and sample_rows:
            s_col = recommendation.series_dimension
            for row in sample_rows:
                if isinstance(row, dict) and row.get(s_col) is not None:
                    allowed.add(str(row[s_col]))
        return allowed

    @classmethod
    def _parse_and_validate(
        cls,
        raw_text: str,
        recommendation: ChartRecommendation,
        profile: DatasetProfile,
        sample_rows: Optional[List[Dict[str, Any]]],
    ) -> ChartConfiguration:
        cleaned = cls._strip_json_fences(raw_text)
        parsed = json.loads(cleaned)
        if not isinstance(parsed, dict):
            raise ValueError("LLM output JSON must be an object")

        config = ChartConfiguration.model_validate(parsed)

        if config.series_labels:
            allowed_keys = cls._allowed_series_keys(recommendation, profile, sample_rows)
            unknown_keys = [k for k in config.series_labels.keys() if k not in allowed_keys]
            if unknown_keys:
                raise ValueError(
                    f"series_labels references unknown columns/series: {unknown_keys}"
                )

        return config

    async def generate(
        self,
        user_question: str,
        recommendation: ChartRecommendation,
        profile: DatasetProfile,
        sample_rows: Optional[List[Dict[str, Any]]] = None,
        mask_context: Optional["ColumnMaskingContext"] = None,
    ) -> GeneratedChartConfiguration:
        """Generate presentation metadata via LLMGateway with deterministic fallback."""
        with dbkb_stage_span(
            "dbkb_visualization_request",
            metadata={
                "can_visualize": bool(recommendation.can_visualize),
                "is_chart_kind": recommendation.visualization_kind == VisualizationKind.CHART,
            },
            omit_content=True,
        ) as req_sp:
            if (
                not recommendation.can_visualize
                or recommendation.visualization_kind != VisualizationKind.CHART
            ):
                fallback_cfg = self.build_fallback_configuration(recommendation, profile)
                safe_stage_update(
                    req_sp,
                    metadata={
                        "success": True,
                        "resolution": "deterministic",
                        "llm_used": False,
                        "used_fallback": False,
                        "configuration_generated": True,
                    },
                )
                return GeneratedChartConfiguration(
                    recommendation=recommendation,
                    configuration=fallback_cfg,
                    used_fallback=False,
                    fallback_reason=None,
                )

            gateway = self._get_gateway()
            if gateway is None:
                fallback_cfg = self.build_fallback_configuration(recommendation, profile)
                safe_stage_update(
                    req_sp,
                    metadata={
                        "success": True,
                        "resolution": "fallback",
                        "llm_used": False,
                        "used_fallback": True,
                        "configuration_generated": True,
                        "error_type": "GatewayUnavailable",
                    },
                )
                return GeneratedChartConfiguration(
                    recommendation=recommendation,
                    configuration=fallback_cfg,
                    used_fallback=True,
                    fallback_reason="LLMGateway unavailable",
                )

            effective_sample_rows = (
                mask_context.mask_rows(sample_rows)
                if (mask_context is not None and mask_context.is_active and sample_rows)
                else sample_rows
            )

            with dbkb_stage_span(
                "dbkb_visualization_context_preparation",
                omit_content=True,
            ) as prep_sp:
                sanitized_rows = self._sanitize_sample_rows(
                    effective_sample_rows, recommendation, profile
                )
                messages = self._build_messages(
                    user_question=user_question,
                    recommendation=recommendation,
                    profile=profile,
                    sanitized_rows=sanitized_rows,
                )
                request = LLMRequest(
                    messages=messages,
                    temperature=0.0,
                    max_tokens=self.MAX_OUTPUT_TOKENS,
                    json_schema=ChartConfiguration.model_json_schema(),
                    stream=False,
                    task_type=TaskType.DEFAULT,
                )
                safe_stage_update(
                    prep_sp,
                    metadata={
                        "success": True,
                        "sample_row_count": len(sanitized_rows),
                        "message_count": len(messages),
                    },
                )

            gen_exc: Optional[BaseException] = None
            llm_response = None
            with dbkb_stage_span(
                "dbkb_visualization_generation",
                metadata={"resolution": "llm", "llm_used": True},
                omit_content=True,
            ) as gen_sp:
                try:
                    llm_response = await asyncio.wait_for(
                        gateway.chat(TaskType.DEFAULT, request),
                        timeout=self.timeout_seconds,
                    )
                    safe_stage_update(
                        gen_sp,
                        metadata={
                            "success": True,
                            "resolution": "llm",
                            "llm_used": True,
                        },
                    )
                except Exception as exc:
                    gen_exc = exc
                    safe_stage_update(
                        gen_sp,
                        metadata={
                            "success": False,
                            "resolution": "fallback",
                            "llm_used": True,
                            "error_type": type(exc).__name__,
                        },
                    )

            if gen_exc is not None:
                logger.warning(
                    f"[Visualization] {'ChartConfiguration fallback triggered' if isinstance(gen_exc, asyncio.TimeoutError) else 'LLMGateway failed for ChartConfiguration'} ({type(gen_exc).__name__}): {gen_exc}"
                )
                fallback_cfg = self.build_fallback_configuration(recommendation, profile)
                safe_stage_update(
                    req_sp,
                    metadata={
                        "success": True,
                        "resolution": "fallback",
                        "llm_used": True,
                        "used_fallback": True,
                        "configuration_generated": True,
                        "error_type": type(gen_exc).__name__,
                    },
                )
                return GeneratedChartConfiguration(
                    recommendation=recommendation,
                    configuration=fallback_cfg,
                    used_fallback=True,
                    fallback_reason=f"{type(gen_exc).__name__}: {gen_exc}",
                )

            val_exc: Optional[BaseException] = None
            config = None
            with dbkb_stage_span(
                "dbkb_visualization_validation",
                metadata={"resolution": "llm", "llm_used": True},
                omit_content=True,
            ) as val_sp:
                try:
                    config = self._parse_and_validate(
                        raw_text=llm_response.text,
                        recommendation=recommendation,
                        profile=profile,
                        sample_rows=effective_sample_rows,
                    )
                    safe_stage_update(
                        val_sp,
                        metadata={
                            "success": True,
                            "validation_passed": True,
                            "resolution": "llm",
                            "llm_used": True,
                        },
                    )
                except Exception as exc:
                    val_exc = exc
                    safe_stage_update(
                        val_sp,
                        metadata={
                            "success": False,
                            "validation_passed": False,
                            "resolution": "fallback",
                            "llm_used": True,
                            "error_type": type(exc).__name__,
                        },
                    )

            if val_exc is not None:
                logger.warning(
                    f"[Visualization] ChartConfiguration fallback triggered ({type(val_exc).__name__}): {val_exc}"
                )
                fallback_cfg = self.build_fallback_configuration(recommendation, profile)
                safe_stage_update(
                    req_sp,
                    metadata={
                        "success": True,
                        "resolution": "fallback",
                        "llm_used": True,
                        "used_fallback": True,
                        "validation_passed": False,
                        "configuration_generated": True,
                        "error_type": type(val_exc).__name__,
                    },
                )
                return GeneratedChartConfiguration(
                    recommendation=recommendation,
                    configuration=fallback_cfg,
                    used_fallback=True,
                    fallback_reason=f"{type(val_exc).__name__}: {val_exc}",
                )

            safe_stage_update(
                req_sp,
                metadata={
                    "success": True,
                    "resolution": "llm",
                    "llm_used": True,
                    "used_fallback": False,
                    "validation_passed": True,
                    "configuration_generated": True,
                },
            )
            stage_trace: Optional[Dict[str, Any]] = None
            if mask_context is not None and mask_context.is_active:
                raw_config_dump = config.model_dump(mode="json")
                if mask_context.has_mappings:
                    config = mask_context.demask_chart_configuration(config)
                stage_trace = mask_context.build_stage_trace(
                    stage="chart_generation",
                    before_demask=raw_config_dump,
                    after_demask=config.model_dump(mode="json"),
                )
            return GeneratedChartConfiguration(
                recommendation=recommendation,
                configuration=config,
                used_fallback=False,
                model_used=llm_response.model,
                latency_ms=llm_response.latency_ms,
                masking_trace=stage_trace,
            )
