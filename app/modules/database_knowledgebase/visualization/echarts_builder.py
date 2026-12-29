"""Deterministic Apache ECharts Option Builder (Phase 2D).

Converts NormalizedResult, DatasetProfile, ChartRecommendation, and
ChartConfiguration into a JSON-serializable Apache ECharts option structure
without SQL execution, LLM calls, or mutation of source query results.
"""

from datetime import date, datetime, time
from decimal import Decimal
import json
import math
import re
from typing import Any, Dict, List, Optional, Tuple, Union
import uuid

from .adapter import ResultAdapter
from .models import (
    AnalyticalRole,
    ChartConfiguration,
    ChartRecommendation,
    ChartType,
    ColumnProfile,
    DatasetProfile,
    EChartsBuildResult,
    GeneratedChartConfiguration,
    NormalizedResult,
    PhysicalDataType,
    VisualizationKind,
)
from .recommender import ChartRecommender


_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_FISCAL_TOKEN_RE = re.compile(r"(?:^|_)fy(?:_|\d|$)", re.IGNORECASE)

_MONTH_INDEX: Dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_MONTH_YEAR_RE = re.compile(
    r"^(jan|january|feb|february|mar|march|apr|april|may|jun|june|jul|july|"
    r"aug|august|sep|sept|september|oct|october|nov|november|dec|december)"
    r"[\s\-]+(\d{4})$",
    re.IGNORECASE,
)
_YEAR_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
_QUARTER_ONLY_RE = re.compile(r"^Q([1-4])$", re.IGNORECASE)
_YEAR_QUARTER_RE = re.compile(r"^(\d{4})[- ]?Q([1-4])$", re.IGNORECASE)
_QUARTER_YEAR_RE = re.compile(r"^Q([1-4])[\s\-]+(\d{4})$", re.IGNORECASE)


class EChartsBuilder:
    """Deterministic builder converting recommendation + data into Apache ECharts options."""

    @staticmethod
    def _sanitize_text(value: Any, fallback: str = "") -> str:
        if value is None:
            return fallback
        if not isinstance(value, str):
            text = str(value)
        else:
            text = value
        cleaned = _CONTROL_CHARS_RE.sub(" ", text).strip()
        return cleaned if cleaned else fallback

    @classmethod
    def _resolve_display_label(
        cls,
        raw_key: str,
        config: ChartConfiguration,
    ) -> str:
        candidate = config.series_labels.get(raw_key)
        if isinstance(candidate, str):
            cleaned = cls._sanitize_text(candidate)
            if cleaned:
                return cleaned
        return cls._sanitize_text(raw_key, fallback="Series")

    @classmethod
    def _to_json_safe(cls, value: Any) -> Any:
        """Convert Python/NumPy/DB scalar values into strict JSON-safe primitives."""
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return int(value)
        if isinstance(value, float):
            return float(value) if math.isfinite(value) else None
        if isinstance(value, Decimal):
            return float(value) if value.is_finite() else None
        if isinstance(value, (datetime, date, time)):
            return value.isoformat()
        if isinstance(value, uuid.UUID):
            return str(value)
        # NumPy scalar fallback without importing numpy directly
        if hasattr(value, "item") and callable(value.item):
            return cls._to_json_safe(value.item())
        if isinstance(value, dict):
            return {str(k): cls._to_json_safe(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [cls._to_json_safe(v) for v in value]
        return cls._sanitize_text(value)

    @classmethod
    def _extract_numeric(
        cls,
        value: Any,
        col_profile: Optional[ColumnProfile],
        col_name: str,
        warnings: List[str],
        seen_warnings: set,
    ) -> Optional[Union[int, float]]:
        if value is None:
            return None
        if isinstance(value, bool):
            msg = f"Ignored boolean value in numeric column '{col_name}'."
            if msg not in seen_warnings:
                seen_warnings.add(msg)
                warnings.append(msg)
            return None
        if hasattr(value, "item") and callable(value.item):
            value = value.item()

        if isinstance(value, int):
            return int(value)
        if isinstance(value, float):
            if math.isfinite(value):
                return float(value)
            msg = f"Excluded non-finite numeric value (NaN/Infinity) in column '{col_name}' as null."
            if msg not in seen_warnings:
                seen_warnings.add(msg)
                warnings.append(msg)
            return None
        if isinstance(value, Decimal):
            if value.is_finite():
                return float(value)
            msg = f"Excluded non-finite Decimal value in column '{col_name}' as null."
            if msg not in seen_warnings:
                seen_warnings.add(msg)
                warnings.append(msg)
            return None
        if isinstance(value, str):
            stripped = value.strip().lower()
            if stripped in {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "-infinity"}:
                msg = f"Excluded non-finite numeric string '{value}' in column '{col_name}' as null."
                if msg not in seen_warnings:
                    seen_warnings.add(msg)
                    warnings.append(msg)
                return None

            is_numeric_col = (
                col_profile is not None
                and col_profile.analytical_role != AnalyticalRole.IDENTIFIER
                and col_profile.physical_type
                in (PhysicalDataType.INTEGER, PhysicalDataType.DECIMAL, PhysicalDataType.FLOAT)
            )
            if is_numeric_col:
                parsed = ResultAdapter.parse_numeric_string(value)
                if parsed is not None:
                    dec, has_dot = parsed
                    if has_dot or col_profile.physical_type != PhysicalDataType.INTEGER:
                        return float(dec)
                    return int(dec)

            msg = f"Excluded non-numeric value in numeric column '{col_name}' as null."
            if msg not in seen_warnings:
                seen_warnings.add(msg)
                warnings.append(msg)
            return None

        return None

    @classmethod
    def _extract_category_label(cls, value: Any) -> Optional[str]:
        if value is None:
            return None
        if hasattr(value, "item") and callable(value.item):
            value = value.item()
        if isinstance(value, (datetime, date, time)):
            return value.isoformat()
        if isinstance(value, uuid.UUID):
            return str(value)
        return cls._sanitize_text(value)

    @classmethod
    def _has_ambiguous_fiscal_months(
        cls,
        x_col_name: str,
        x_profile: Optional[ColumnProfile],
        profile: DatasetProfile,
        categories: List[str],
    ) -> bool:
        """Detect fiscal-year month ambiguity where Jan is not necessarily month 1."""
        all_names = [c.name.lower() for c in profile.columns]
        has_fiscal_context = any(
            "fiscal" in name
            or "financial" in name
            or bool(_FISCAL_TOKEN_RE.search(name))
            for name in all_names
        )
        if not has_fiscal_context:
            return False

        x_lower = x_col_name.lower()
        if "year" in x_lower or "quarter" in x_lower or "qtr" in x_lower:
            return False

        # Bare month names ("Jan", "Feb") or integer month numbers (1..12) in fiscal context
        if x_profile and x_profile.physical_type == PhysicalDataType.INTEGER:
            return "month" in x_lower
        return any(cat.strip().lower() in _MONTH_INDEX for cat in categories)

    @classmethod
    def _chronological_sort_key(
        cls,
        label: str,
        x_profile: Optional[ColumnProfile],
    ) -> Optional[Tuple[int, Any]]:
        cleaned = label.strip()
        lower = cleaned.lower()

        # 1. Integer calendar (year, quarter, month_number, week_number)
        if x_profile and x_profile.physical_type == PhysicalDataType.INTEGER:
            parsed = ResultAdapter.parse_numeric_string(cleaned)
            if parsed is not None and not parsed[1]:
                return (0, int(parsed[0]))

        # 2. ISO Date / Datetime / Time
        if x_profile and x_profile.physical_type == PhysicalDataType.DATE:
            try:
                return (1, date.fromisoformat(cleaned).toordinal())
            except ValueError:
                pass
        if x_profile and x_profile.physical_type == PhysicalDataType.DATETIME:
            try:
                iso_val = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
                dt = datetime.fromisoformat(iso_val)
                return (2, dt.timestamp() if dt.tzinfo else dt.replace(tzinfo=None).timestamp())
            except ValueError:
                pass
        if x_profile and x_profile.physical_type == PhysicalDataType.TIME:
            try:
                iso_val = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
                t = time.fromisoformat(iso_val)
                return (3, t.hour * 3600 + t.minute * 60 + t.second + t.microsecond / 1e6)
            except ValueError:
                pass

        # 3. Calendar strings: "YYYY-MM", "Jan", "January", "Jan 2026", "Q1", "2026-Q1"
        ym_match = _YEAR_MONTH_RE.match(cleaned)
        if ym_match:
            return (4, int(ym_match.group(1)), int(ym_match.group(2)))

        my_match = _MONTH_YEAR_RE.match(cleaned)
        if my_match:
            return (4, int(my_match.group(2)), _MONTH_INDEX[my_match.group(1).lower()])

        if lower in _MONTH_INDEX:
            return (5, _MONTH_INDEX[lower])

        yq_match = _YEAR_QUARTER_RE.match(cleaned)
        if yq_match:
            return (6, int(yq_match.group(1)), int(yq_match.group(2)))

        qy_match = _QUARTER_YEAR_RE.match(cleaned)
        if qy_match:
            return (6, int(qy_match.group(2)), int(qy_match.group(1)))

        q_match = _QUARTER_ONLY_RE.match(cleaned)
        if q_match:
            return (7, int(q_match.group(1)))

        return None

    @classmethod
    def _sort_categories_chronologically(
        cls,
        categories: List[str],
        x_col_name: str,
        x_profile: Optional[ColumnProfile],
        profile: DatasetProfile,
        warnings: List[str],
    ) -> List[str]:
        if len(categories) <= 1:
            return list(categories)

        if cls._has_ambiguous_fiscal_months(x_col_name, x_profile, profile, categories):
            warnings.append(
                "Fiscal calendar context detected without explicit fiscal start month; preserving source order."
            )
            return list(categories)

        keyed: List[Tuple[Tuple[int, ...], int, str]] = []
        key_kinds = set()
        for idx, cat in enumerate(categories):
            sk = cls._chronological_sort_key(cat, x_profile)
            if sk is None:
                return list(categories)
            key_kinds.add(sk[0])
            keyed.append((sk, idx, cat))

        # Only sort when every label resolved into the same chronological family
        if len(key_kinds) != 1:
            return list(categories)

        keyed.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in keyed]

    @classmethod
    def _build_base_option(
        cls,
        config: ChartConfiguration,
        *,
        is_pie_or_scatter: bool,
        show_legend: bool,
    ) -> Dict[str, Any]:
        title_obj: Dict[str, Any] = {
            "text": cls._sanitize_text(config.chart_title, fallback="Chart"),
            "left": "center",
        }
        if config.chart_subtitle:
            sub = cls._sanitize_text(config.chart_subtitle)
            if sub:
                title_obj["subtext"] = sub

        tooltip_trigger = (
            "item"
            if is_pie_or_scatter
            else (
                config.tooltip_configuration.trigger
                if config.tooltip_configuration.trigger in {"axis", "item"}
                else "axis"
            )
        )
        tooltip_obj: Dict[str, Any] = {
            "trigger": tooltip_trigger,
            "confine": True,
        }

        option: Dict[str, Any] = {
            "title": title_obj,
            "tooltip": tooltip_obj,
        }

        if show_legend:
            legend_obj: Dict[str, Any] = {"bottom": 0, "type": "scroll"}
            option["legend"] = legend_obj

        if not is_pie_or_scatter:
            option["grid"] = {
                "left": "6%",
                "right": "4%",
                "top": 64 if config.chart_subtitle else 48,
                "bottom": 56 if show_legend else 36,
                "containLabel": True,
            }

        return option

    @classmethod
    def _build_cartesian_single_or_multi(
        cls,
        *,
        chart_type: ChartType,
        result: NormalizedResult,
        profile: DatasetProfile,
        rec: ChartRecommendation,
        config: ChartConfiguration,
        profile_map: Dict[str, ColumnProfile],
        warnings: List[str],
        seen_warnings: set,
    ) -> EChartsBuildResult:
        x_col = rec.x_axis_column
        y_cols = list(rec.y_axis_columns)
        if not x_col or not y_cols:
            return EChartsBuildResult(
                success=False,
                visualization_kind=VisualizationKind.CHART,
                recommended_chart_type=chart_type,
                warnings=warnings,
                error_message=f"ChartRecommendation for {chart_type.value} is missing x_axis_column or y_axis_columns.",
            )

        x_profile = profile_map.get(x_col)
        is_temporal_x = (
            rec.temporal_column == x_col
            or (x_profile is not None and x_profile.analytical_role == AnalyticalRole.TEMPORAL)
        )

        # Long-format pivoting (e.g. Month | Branch | Sales)
        if rec.is_long_format and rec.series_dimension:
            s_col = rec.series_dimension
            y_col = y_cols[0]
            y_profile = profile_map.get(y_col)

            x_categories: List[str] = []
            x_seen = set()
            series_keys: List[str] = []
            s_seen = set()
            grid: Dict[Tuple[str, str], Optional[Union[int, float]]] = {}

            for row in result.rows:
                x_label = cls._extract_category_label(row.get(x_col))
                s_label = cls._extract_category_label(row.get(s_col))
                if x_label is None or s_label is None:
                    continue
                if x_label not in x_seen:
                    x_seen.add(x_label)
                    x_categories.append(x_label)
                if s_label not in s_seen:
                    s_seen.add(s_label)
                    series_keys.append(s_label)

                num_val = cls._extract_numeric(
                    row.get(y_col), y_profile, y_col, warnings, seen_warnings
                )
                key = (x_label, s_label)
                if key in grid:
                    dup_msg = f"Duplicate ({x_col}, {s_col}) combination detected; keeping latest value."
                    if dup_msg not in seen_warnings:
                        seen_warnings.add(dup_msg)
                        warnings.append(dup_msg)
                grid[key] = num_val

            if is_temporal_x:
                x_categories = cls._sort_categories_chronologically(
                    x_categories, x_col, x_profile, profile, warnings
                )

            if (
                rec.suggest_top_n is not None
                and chart_type
                in (
                    ChartType.BAR,
                    ChartType.HORIZONTAL_BAR,
                    ChartType.GROUPED_BAR,
                    ChartType.STACKED_BAR,
                )
                and len(x_categories) > rec.suggest_top_n
            ):
                top_n = rec.suggest_top_n

                def _category_rank(cat_label: str) -> Tuple[bool, float]:
                    vals = [
                        grid.get((cat_label, sk))
                        for sk in series_keys
                        if grid.get((cat_label, sk)) is not None
                    ]
                    if not vals:
                        return (False, float("-inf"))
                    return (True, float(sum(vals)))

                ranked = sorted(
                    enumerate(x_categories),
                    key=lambda item: (_category_rank(item[1]), -item[0]),
                    reverse=True,
                )
                kept_cats = [cat_label for _, cat_label in ranked[:top_n]]
                omitted = len(x_categories) - top_n
                x_categories = kept_cats
                warnings.append(
                    f"Applied top-{top_n} filter on '{x_col}'; {omitted} lower-ranked category(ies) omitted."
                )

            if chart_type == ChartType.STACKED_BAR:
                has_neg = any(v is not None and v < 0 for v in grid.values())
                if has_neg:
                    return EChartsBuildResult(
                        success=False,
                        visualization_kind=VisualizationKind.CHART,
                        recommended_chart_type=chart_type,
                        warnings=warnings,
                        error_message="STACKED_BAR cannot safely stack negative values.",
                    )

            series_list: List[Dict[str, Any]] = []
            for s_key in series_keys:
                aligned_data = [grid.get((xv, s_key), None) for xv in x_categories]
                display_name = cls._resolve_display_label(s_key, config)
                series_item: Dict[str, Any] = {
                    "name": display_name,
                    "data": aligned_data,
                }
                if chart_type in (ChartType.LINE, ChartType.AREA, ChartType.MULTI_LINE):
                    series_item["type"] = "line"
                    series_item["connectNulls"] = False
                    if chart_type == ChartType.AREA:
                        series_item["areaStyle"] = {"opacity": 0.25}
                else:
                    series_item["type"] = "bar"
                    if chart_type == ChartType.STACKED_BAR:
                        series_item["stack"] = "total"
                series_list.append(series_item)

            option = cls._build_base_option(
                config,
                is_pie_or_scatter=False,
                show_legend=True,
            )
            x_axis_name = cls._sanitize_text(config.x_axis_label, fallback=x_col)
            y_axis_name = cls._sanitize_text(config.y_axis_label, fallback=y_col)
            option["xAxis"] = {"type": "category", "data": x_categories, "name": x_axis_name}
            option["yAxis"] = {"type": "value", "name": y_axis_name}
            option["series"] = series_list
            return cls._finalize_option(
                option, chart_type=chart_type, warnings=warnings
            )

        # Wide-format (1 or multiple measures aligned on x_col)
        categories: List[str] = []
        rows_for_categories: List[Dict[str, Any]] = []
        for row in result.rows:
            cat = cls._extract_category_label(row.get(x_col))
            if cat is None:
                null_cat_msg = f"Excluded row(s) with null category in '{x_col}'."
                if null_cat_msg not in seen_warnings:
                    seen_warnings.add(null_cat_msg)
                    warnings.append(null_cat_msg)
                continue
            categories.append(cat)
            rows_for_categories.append(row)

        # Build aligned series lists before optional sorting or top-N
        series_values: Dict[str, List[Optional[Union[int, float]]]] = {yc: [] for yc in y_cols}
        for row in rows_for_categories:
            for yc in y_cols:
                val = cls._extract_numeric(
                    row.get(yc), profile_map.get(yc), yc, warnings, seen_warnings
                )
                series_values[yc].append(val)

        # Chronological ordering for temporal axes
        if is_temporal_x and len(categories) > 1:
            sorted_cats = cls._sort_categories_chronologically(
                categories, x_col, x_profile, profile, warnings
            )
            if sorted_cats != categories:
                # Reorder rows preserving original index mapping for duplicate categories
                cat_indices: Dict[str, List[int]] = {}
                for i, c in enumerate(categories):
                    cat_indices.setdefault(c, []).append(i)
                new_order: List[int] = []
                for c in sorted_cats:
                    if cat_indices.get(c):
                        new_order.append(cat_indices[c].pop(0))
                categories = [categories[i] for i in new_order]
                for yc in y_cols:
                    series_values[yc] = [series_values[yc][i] for i in new_order]

        # Top-N slicing ONLY when explicitly requested by ChartRecommendation
        if (
            rec.suggest_top_n is not None
            and chart_type in (ChartType.BAR, ChartType.HORIZONTAL_BAR)
            and len(categories) > rec.suggest_top_n
        ):
            top_n = rec.suggest_top_n
            primary_y = y_cols[0]
            indexed = list(enumerate(series_values[primary_y]))
            indexed.sort(
                key=lambda item: (item[1] is not None, item[1] if item[1] is not None else float("-inf")),
                reverse=True,
            )
            kept_indices = [idx for idx, _ in indexed[:top_n]]
            omitted = len(categories) - top_n
            categories = [categories[i] for i in kept_indices]
            for yc in y_cols:
                series_values[yc] = [series_values[yc][i] for i in kept_indices]
            warnings.append(
                f"Applied top-{top_n} filter on '{x_col}'; {omitted} lower-ranked category(ies) omitted."
            )

        if chart_type == ChartType.STACKED_BAR:
            for yc in y_cols:
                if any(v is not None and v < 0 for v in series_values[yc]):
                    return EChartsBuildResult(
                        success=False,
                        visualization_kind=VisualizationKind.CHART,
                        recommended_chart_type=chart_type,
                        warnings=warnings,
                        error_message="STACKED_BAR cannot safely stack negative values.",
                    )

        series_list = []
        for yc in y_cols:
            display_name = cls._resolve_display_label(yc, config)
            item: Dict[str, Any] = {
                "name": display_name,
                "data": series_values[yc],
            }
            if chart_type in (ChartType.LINE, ChartType.AREA, ChartType.MULTI_LINE):
                item["type"] = "line"
                item["connectNulls"] = False
                if chart_type == ChartType.AREA:
                    item["areaStyle"] = {"opacity": 0.25}
            else:
                item["type"] = "bar"
                if chart_type == ChartType.STACKED_BAR:
                    item["stack"] = "total"
            series_list.append(item)

        show_legend = len(series_list) > 1 or chart_type in (
            ChartType.GROUPED_BAR,
            ChartType.STACKED_BAR,
            ChartType.MULTI_LINE,
        )
        option = cls._build_base_option(
            config,
            is_pie_or_scatter=False,
            show_legend=show_legend,
        )

        x_axis_label = cls._sanitize_text(config.x_axis_label, fallback=x_col)
        y_axis_label = cls._sanitize_text(
            config.y_axis_label, fallback=", ".join(y_cols)
        )

        if chart_type == ChartType.HORIZONTAL_BAR:
            option["xAxis"] = {"type": "value", "name": y_axis_label}
            option["yAxis"] = {
                "type": "category",
                "data": categories,
                "inverse": True,
                "name": x_axis_label,
            }
        else:
            option["xAxis"] = {"type": "category", "data": categories, "name": x_axis_label}
            option["yAxis"] = {"type": "value", "name": y_axis_label}

        option["series"] = series_list
        return cls._finalize_option(option, chart_type=chart_type, warnings=warnings)

    @classmethod
    def _build_pie_or_donut(
        cls,
        *,
        chart_type: ChartType,
        result: NormalizedResult,
        rec: ChartRecommendation,
        config: ChartConfiguration,
        profile_map: Dict[str, ColumnProfile],
        warnings: List[str],
        seen_warnings: set,
    ) -> EChartsBuildResult:
        x_col = rec.x_axis_column
        y_cols = list(rec.y_axis_columns)
        if not x_col or len(y_cols) != 1:
            return EChartsBuildResult(
                success=False,
                visualization_kind=VisualizationKind.CHART,
                recommended_chart_type=chart_type,
                warnings=warnings,
                error_message=f"{chart_type.value} requires 1 category column and 1 measure column.",
            )

        y_col = y_cols[0]
        y_profile = profile_map.get(y_col)
        if (
            ChartRecommender._is_non_additive_measure(y_col)
            and not ChartRecommender._is_explicit_composition_name(y_col)
        ):
            return EChartsBuildResult(
                success=False,
                visualization_kind=VisualizationKind.CHART,
                recommended_chart_type=chart_type,
                warnings=warnings,
                error_message=f"Measure '{y_col}' is non-additive and unsuitable for {chart_type.value}.",
            )

        pie_data: List[Dict[str, Any]] = []
        total_val = 0.0
        for row in result.rows:
            cat = cls._extract_category_label(row.get(x_col))
            num = cls._extract_numeric(
                row.get(y_col), y_profile, y_col, warnings, seen_warnings
            )
            if cat is None or num is None:
                msg = f"Excluded null/invalid slice(s) from {chart_type.value}."
                if msg not in seen_warnings:
                    seen_warnings.add(msg)
                    warnings.append(msg)
                continue
            if num < 0:
                return EChartsBuildResult(
                    success=False,
                    visualization_kind=VisualizationKind.CHART,
                    recommended_chart_type=chart_type,
                    warnings=warnings,
                    error_message=f"{chart_type.value} cannot represent negative values (found {num} in '{y_col}').",
                )
            total_val += float(num)
            pie_data.append(
                {
                    "name": cls._resolve_display_label(cat, config),
                    "value": num,
                }
            )

        if not pie_data or total_val <= 0:
            return EChartsBuildResult(
                success=False,
                visualization_kind=VisualizationKind.CHART,
                recommended_chart_type=chart_type,
                warnings=warnings,
                error_message=f"{chart_type.value} requires positive total measure values.",
            )

        option = cls._build_base_option(
            config,
            is_pie_or_scatter=True,
            show_legend=True,
        )
        option["series"] = [
            {
                "name": cls._resolve_display_label(y_col, config),
                "type": "pie",
                "radius": ["40%", "70%"] if chart_type == ChartType.DONUT else "60%",
                "center": ["50%", "48%"],
                "data": pie_data,
            }
        ]
        return cls._finalize_option(option, chart_type=chart_type, warnings=warnings)

    @classmethod
    def _build_scatter(
        cls,
        *,
        result: NormalizedResult,
        rec: ChartRecommendation,
        config: ChartConfiguration,
        profile_map: Dict[str, ColumnProfile],
        warnings: List[str],
        seen_warnings: set,
    ) -> EChartsBuildResult:
        x_col = rec.x_axis_column
        y_cols = list(rec.y_axis_columns)
        if not x_col or not y_cols:
            return EChartsBuildResult(
                success=False,
                visualization_kind=VisualizationKind.CHART,
                recommended_chart_type=ChartType.SCATTER,
                warnings=warnings,
                error_message="SCATTER requires x_axis_column and y_axis_columns.",
            )

        y_col = y_cols[0]
        x_profile = profile_map.get(x_col)
        y_profile = profile_map.get(y_col)

        points: List[List[Union[int, float]]] = []
        excluded_pairs = 0

        for row in result.rows:
            xv = cls._extract_numeric(
                row.get(x_col), x_profile, x_col, warnings, seen_warnings
            )
            yv = cls._extract_numeric(
                row.get(y_col), y_profile, y_col, warnings, seen_warnings
            )
            if xv is None or yv is None:
                excluded_pairs += 1
                continue
            points.append([xv, yv])

        if excluded_pairs > 0:
            warnings.append(
                f"Excluded {excluded_pairs} incomplete or invalid (x, y) pair(s) from SCATTER plot."
            )

        if not points:
            return EChartsBuildResult(
                success=False,
                visualization_kind=VisualizationKind.CHART,
                recommended_chart_type=ChartType.SCATTER,
                warnings=warnings,
                error_message="No valid numeric (x, y) pairs available for SCATTER plot.",
            )

        option = cls._build_base_option(
            config,
            is_pie_or_scatter=True,
            show_legend=False,
        )
        option["grid"] = {
            "left": "6%",
            "right": "4%",
            "top": 64 if config.chart_subtitle else 48,
            "bottom": 44,
            "containLabel": True,
        }
        option["xAxis"] = {
            "type": "value",
            "name": cls._sanitize_text(config.x_axis_label, fallback=x_col),
        }
        option["yAxis"] = {
            "type": "value",
            "name": cls._sanitize_text(config.y_axis_label, fallback=y_col),
        }
        option["series"] = [
            {
                "name": cls._resolve_display_label(y_col, config),
                "type": "scatter",
                "data": points,
            }
        ]
        return cls._finalize_option(
            option, chart_type=ChartType.SCATTER, warnings=warnings
        )

    @classmethod
    def _finalize_option(
        cls,
        option: Dict[str, Any],
        *,
        chart_type: ChartType,
        warnings: List[str],
    ) -> EChartsBuildResult:
        safe_option = cls._to_json_safe(option)
        # Strict validation: forbid NaN/Infinity in JSON
        json.dumps(safe_option, allow_nan=False)
        return EChartsBuildResult(
            success=True,
            visualization_kind=VisualizationKind.CHART,
            recommended_chart_type=chart_type,
            echarts_option=safe_option,
            warnings=warnings,
        )

    @classmethod
    def build(
        cls,
        result: NormalizedResult,
        profile: DatasetProfile,
        generated_configuration: Union[GeneratedChartConfiguration, ChartConfiguration],
        recommendation: Optional[ChartRecommendation] = None,
    ) -> EChartsBuildResult:
        """Build a deterministic JSON-serializable Apache ECharts option or KPI payload."""
        if isinstance(generated_configuration, GeneratedChartConfiguration):
            rec = recommendation or generated_configuration.recommendation
            config = generated_configuration.configuration
        else:
            if recommendation is None:
                return EChartsBuildResult(
                    success=False,
                    visualization_kind=VisualizationKind.NONE,
                    error_message="ChartRecommendation is required when passing ChartConfiguration directly.",
                )
            rec = recommendation
            config = generated_configuration

        warnings: List[str] = list(rec.warnings)
        seen_warnings = set(warnings)

        if rec.visualization_kind == VisualizationKind.KPI:
            return EChartsBuildResult(
                success=True,
                visualization_kind=VisualizationKind.KPI,
                recommended_chart_type=None,
                echarts_option=None,
                kpi_metrics=list(rec.kpi_metrics),
                primary_kpi_label=rec.primary_kpi_label,
                warnings=warnings,
            )

        if rec.visualization_kind == VisualizationKind.NONE or not rec.can_visualize:
            return EChartsBuildResult(
                success=True,
                visualization_kind=VisualizationKind.NONE,
                recommended_chart_type=None,
                echarts_option=None,
                warnings=warnings,
            )

        if rec.recommended_chart_type is None:
            return EChartsBuildResult(
                success=False,
                visualization_kind=VisualizationKind.CHART,
                warnings=warnings,
                error_message="Invalid ChartRecommendation: can_visualize is True but recommended_chart_type is None.",
            )

        if profile.is_empty or not result.rows:
            return EChartsBuildResult(
                success=True,
                visualization_kind=VisualizationKind.NONE,
                recommended_chart_type=None,
                echarts_option=None,
                warnings=warnings + ["Dataset is empty; no chart option generated."],
            )

        chart_type = rec.recommended_chart_type
        profile_map: Dict[str, ColumnProfile] = {c.name: c for c in profile.columns}
        valid_cols = set(result.columns)

        # Ensure structural columns referenced by recommendation exist in result
        structural_cols = [
            c
            for c in [rec.x_axis_column, rec.series_dimension, *rec.y_axis_columns]
            if c is not None
        ]
        missing_cols = [c for c in structural_cols if c not in valid_cols]
        if missing_cols:
            return EChartsBuildResult(
                success=False,
                visualization_kind=VisualizationKind.CHART,
                recommended_chart_type=chart_type,
                warnings=warnings,
                error_message=f"Recommendation references missing dataset column(s): {missing_cols}",
            )

        try:
            if chart_type in (
                ChartType.BAR,
                ChartType.HORIZONTAL_BAR,
                ChartType.LINE,
                ChartType.AREA,
                ChartType.GROUPED_BAR,
                ChartType.STACKED_BAR,
                ChartType.MULTI_LINE,
            ):
                return cls._build_cartesian_single_or_multi(
                    chart_type=chart_type,
                    result=result,
                    profile=profile,
                    rec=rec,
                    config=config,
                    profile_map=profile_map,
                    warnings=warnings,
                    seen_warnings=seen_warnings,
                )

            if chart_type in (ChartType.PIE, ChartType.DONUT):
                return cls._build_pie_or_donut(
                    chart_type=chart_type,
                    result=result,
                    rec=rec,
                    config=config,
                    profile_map=profile_map,
                    warnings=warnings,
                    seen_warnings=seen_warnings,
                )

            if chart_type == ChartType.SCATTER:
                return cls._build_scatter(
                    result=result,
                    rec=rec,
                    config=config,
                    profile_map=profile_map,
                    warnings=warnings,
                    seen_warnings=seen_warnings,
                )

            return EChartsBuildResult(
                success=False,
                visualization_kind=VisualizationKind.CHART,
                recommended_chart_type=chart_type,
                warnings=warnings,
                error_message=f"Unsupported chart type: {chart_type}",
            )
        except Exception as exc:
            return EChartsBuildResult(
                success=False,
                visualization_kind=VisualizationKind.CHART,
                recommended_chart_type=chart_type,
                warnings=warnings,
                error_message=f"Failed to build ECharts option: {type(exc).__name__}: {exc}",
            )
