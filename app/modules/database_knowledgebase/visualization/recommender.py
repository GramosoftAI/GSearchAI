"""Deterministic Chart Recommendation Engine (Phase 2B & 2B.1).

Uses NormalizedResult and DatasetProfile from Phase 2A to recommend a primary
chart type, compatible alternatives, single-row KPI metadata, and long-format
multi-series metadata without any LLM calls or SQL execution.
"""

import re
from typing import Any, Dict, List, Optional, Set, Tuple

from .adapter import ResultAdapter
from .models import (
    AnalyticalRole,
    ChartRecommendation,
    ChartType,
    ColumnProfile,
    DatasetProfile,
    KPIMetric,
    NormalizedResult,
    PhysicalDataType,
    VisualizationKind,
)


_EXPLICIT_COMPOSITION_TOKENS = frozenset({
    "share",
    "pct",
    "percent",
    "percentage",
    "proportion",
    "distribution",
    "breakdown",
    "composition",
    "mix",
})

_NON_ADDITIVE_TOKENS = frozenset({
    "avg",
    "average",
    "mean",
    "median",
    "min",
    "max",
    "rate",
    "ratio",
    "price",
    "score",
    "variance",
    "delta",
    "growth",
    "age",
    "duration",
    "temperature",
    "temp",
})

_NON_ADDITIVE_PHRASES = (
    "unit_price",
    "pct_change",
    "ratio_share",
)


class ChartRecommender:
    """Deterministic rule-based chart and KPI recommender."""

    MIN_ROWS_FOR_CHART = 2
    MAX_PIE_CATEGORIES = 7
    MAX_PIE_SWITCH_CATEGORIES = 12
    LARGE_DIMENSION_THRESHOLD = 12
    DEFAULT_TOP_N = 10
    MAX_SERIES_CARDINALITY = 12

    @staticmethod
    def _append_unique(target: List[ChartType], candidates: List[ChartType], exclude: Optional[ChartType] = None) -> List[ChartType]:
        out: List[ChartType] = []
        seen: Set[ChartType] = {exclude} if exclude is not None else set()
        for ct in [*target, *candidates]:
            if ct not in seen:
                seen.add(ct)
                out.append(ct)
        return out

    @classmethod
    def _select_primary_additive_measure(
        cls,
        measures: List[ColumnProfile],
        normalized: NormalizedResult,
        *,
        require_additive: bool = True,
    ) -> Optional[ColumnProfile]:
        """Select the best single measure when collapsing multi-measure data (e.g. for PIE/DONUT)."""
        if not measures:
            return None

        _priority_tokens = ("total", "revenue", "sales", "amount", "value", "sum", "count", "qty", "quantity")
        eligible: List[Tuple[int, int, ColumnProfile]] = []
        for idx, m in enumerate(measures):
            if require_additive:
                if m.has_negative or (m.min_value is not None and m.min_value < 0):
                    continue
                if cls._is_non_additive_measure(m.name) and not cls._is_explicit_composition_name(m.name):
                    continue
                if not cls._measure_sum_positive(m.name, normalized):
                    continue
            norm = m.name.strip().lower()
            tokens = set(re.split(r"[^a-z0-9]+", norm))
            score = 0
            for rank, kw in enumerate(_priority_tokens):
                if kw in tokens or kw in norm:
                    score = max(score, len(_priority_tokens) - rank)
                    break
            eligible.append((score, idx, m))

        if not eligible:
            return None
        eligible.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return eligible[0][2]

    @classmethod
    def _is_pie_switch_eligible(
        cls,
        dim: ColumnProfile,
        measures: List[ColumnProfile],
        normalized: NormalizedResult,
    ) -> bool:
        """Broader manual-switch eligibility for PIE/DONUT (allows multi-measure via primary metric)."""
        if dim.distinct_count < 2 or dim.distinct_count > cls.MAX_PIE_SWITCH_CATEGORIES:
            return False
        if normalized.row_count != dim.distinct_count:
            return False
        return cls._select_primary_additive_measure(measures, normalized, require_additive=True) is not None

    @staticmethod
    def _format_display_label(column_name: str) -> str:
        spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", column_name.strip())
        spaced = spaced.replace("_", " ").replace("-", " ")
        words = [w for w in spaced.split() if w]
        return " ".join(w.capitalize() for w in words) if words else column_name

    @classmethod
    def _is_explicit_composition_name(cls, col_name: str) -> bool:
        norm = col_name.strip().lower()
        tokens = set(norm.split("_"))
        return bool(tokens & _EXPLICIT_COMPOSITION_TOKENS)

    @classmethod
    def _is_non_additive_measure(cls, col_name: str) -> bool:
        norm = col_name.strip().lower()
        tokens = set(norm.split("_"))
        if tokens & _NON_ADDITIVE_TOKENS:
            return True
        return any(phrase in norm for phrase in _NON_ADDITIVE_PHRASES)

    @classmethod
    def _measure_sum_positive(
        cls, col_name: str, normalized: NormalizedResult
    ) -> bool:
        total = 0.0
        has_val = False
        for row in normalized.rows:
            val = row.get(col_name)
            if val is None or isinstance(val, bool):
                continue
            if isinstance(val, (int, float)):
                total += float(val)
                has_val = True
            elif isinstance(val, str):
                parsed = ResultAdapter.parse_numeric_string(val)
                if parsed is not None:
                    total += float(parsed[0])
                    has_val = True
        return has_val and total > 0.0

    @classmethod
    def _is_pie_eligible(
        cls,
        dim: ColumnProfile,
        measure: ColumnProfile,
        normalized: NormalizedResult,
    ) -> bool:
        """PIE/DONUT require single non-negative additive measure and 2..7 distinct 1:1 categories."""
        if dim.distinct_count < 2 or dim.distinct_count > cls.MAX_PIE_CATEGORIES:
            return False
        if normalized.row_count != dim.distinct_count:
            return False
        if measure.has_negative or (
            measure.min_value is not None and measure.min_value < 0
        ):
            return False
        if cls._is_non_additive_measure(measure.name) and not cls._is_explicit_composition_name(measure.name):
            return False
        return cls._measure_sum_positive(measure.name, normalized)

    @classmethod
    def _select_primary_temporal(
        cls, temporals: List[ColumnProfile]
    ) -> Optional[ColumnProfile]:
        """Prefer DATE/DATETIME, then calendar INTEGER/STRING, then TIME."""
        usable = [t for t in temporals if t.distinct_count >= 2]
        if not usable:
            return None
        for preferred in (
            PhysicalDataType.DATE,
            PhysicalDataType.DATETIME,
            PhysicalDataType.INTEGER,
            PhysicalDataType.STRING,
            PhysicalDataType.TIME,
        ):
            for t in usable:
                if t.physical_type == preferred:
                    return t
        return usable[0]

    @classmethod
    def _select_primary_dimension(
        cls, dimensions: List[ColumnProfile]
    ) -> Optional[ColumnProfile]:
        """Prefer non-high-cardinality dimension with >= 2 distinct values."""
        multi = [d for d in dimensions if d.distinct_count >= 2]
        if not multi:
            return dimensions[0] if dimensions else None
        low_card = [d for d in multi if not d.is_high_cardinality]
        return low_card[0] if low_card else multi[0]

    @classmethod
    def _analyze_long_format(
        cls,
        x_col: ColumnProfile,
        series_col: ColumnProfile,
        normalized: NormalizedResult,
    ) -> Tuple[bool, int]:
        """Detect long-format (x, series, measure) shape and count missing grid pairs."""
        if (
            x_col.distinct_count < 2
            or series_col.distinct_count < 2
            or series_col.distinct_count > cls.MAX_SERIES_CARDINALITY
        ):
            return False, 0

        if normalized.row_count <= x_col.distinct_count:
            return False, 0

        observed_pairs: Set[Tuple[Any, Any]] = set()
        x_vals: Set[Any] = set()
        s_vals: Set[Any] = set()

        for row in normalized.rows:
            xv = row.get(x_col.name)
            sv = row.get(series_col.name)
            if xv is None or sv is None:
                continue
            x_vals.add(xv)
            s_vals.add(sv)
            observed_pairs.add((xv, sv))

        if len(x_vals) < 2 or len(s_vals) < 2:
            return False, 0

        expected_pairs = len(x_vals) * len(s_vals)
        missing_count = max(0, expected_pairs - len(observed_pairs))
        return True, missing_count

    @classmethod
    def _collect_warnings(
        cls,
        profile: DatasetProfile,
        selected_cols: List[ColumnProfile],
        high_card_dim: Optional[ColumnProfile] = None,
        long_format_info: Optional[Tuple[str, str, int]] = None,
    ) -> List[str]:
        warnings: List[str] = []
        if profile.truncated:
            warnings.append(
                "Result set is truncated; visualization reflects only the returned rows."
            )
        for col in selected_cols:
            if col.null_count > 0:
                warnings.append(
                    f"Column '{col.name}' contains {col.null_count} null value(s) that may appear as gaps or be omitted."
                )
        if high_card_dim is not None:
            warnings.append(
                f"Dimension '{high_card_dim.name}' has {high_card_dim.distinct_count} distinct values; "
                f"consider displaying top-{cls.DEFAULT_TOP_N} categories."
            )
        if long_format_info is not None:
            x_name, s_name, missing_combos = long_format_info
            if missing_combos > 0:
                warnings.append(
                    f"Long-format multi-series dataset has {missing_combos} missing "
                    f"({x_name}, {s_name}) combination(s); missing values remain unset and must not be converted to zero."
                )
        return warnings

    @classmethod
    def _adjust_confidence(
        cls,
        base: float,
        profile: DatasetProfile,
        selected_cols: List[ColumnProfile],
        high_card_dim: Optional[ColumnProfile] = None,
    ) -> float:
        score = base
        if profile.truncated:
            score -= 0.10
        if any(c.null_count > 0 for c in selected_cols):
            score -= 0.05
        if high_card_dim is not None:
            score -= 0.05
        return round(max(0.1, min(1.0, score)), 2)

    @classmethod
    def _verify_columns_exist(
        cls,
        recommendation: ChartRecommendation,
        valid_columns: Set[str],
    ) -> ChartRecommendation:
        """Safety check ensuring every referenced column exists in normalized.columns."""
        referenced: List[str] = []
        referenced.extend(recommendation.dimension_columns)
        referenced.extend(recommendation.measure_columns)
        referenced.extend(recommendation.y_axis_columns)
        referenced.extend(recommendation.series_columns)
        if recommendation.temporal_column is not None:
            referenced.append(recommendation.temporal_column)
        if recommendation.x_axis_column is not None:
            referenced.append(recommendation.x_axis_column)
        if recommendation.series_dimension is not None:
            referenced.append(recommendation.series_dimension)
        for metric in recommendation.kpi_metrics:
            referenced.append(metric.column_name)

        missing = [c for c in referenced if c not in valid_columns]
        if missing:
            raise ValueError(
                f"ChartRecommendation references unknown columns not in dataset: {missing}"
            )
        return recommendation

    @classmethod
    def _recommend_single_row_kpi(
        cls,
        normalized: NormalizedResult,
        profile: DatasetProfile,
        measures: List[ColumnProfile],
        dimensions: List[ColumnProfile],
        temporals: List[ColumnProfile],
        valid_columns: Set[str],
    ) -> ChartRecommendation:
        if not measures:
            return ChartRecommendation(
                can_visualize=False,
                visualization_kind=VisualizationKind.NONE,
                dimension_columns=[d.name for d in dimensions],
                temporal_column=temporals[0].name if temporals else None,
                confidence=0.0,
                recommendation_reason=(
                    "Single-row result has no numeric measure columns suitable for a KPI or chart."
                ),
                warnings=["Result set is truncated."] if profile.truncated else [],
            )

        row = normalized.rows[0]
        kpi_metrics = [
            KPIMetric(
                column_name=m.name,
                display_label=cls._format_display_label(m.name),
                value=row.get(m.name),
                physical_type=m.physical_type,
            )
            for m in measures
        ]

        rec = ChartRecommendation(
            recommended_chart_type=None,
            alternative_chart_types=[],
            dimension_columns=[d.name for d in dimensions],
            measure_columns=[m.name for m in measures],
            temporal_column=temporals[0].name if temporals else None,
            can_visualize=False,
            visualization_kind=VisualizationKind.KPI,
            kpi_metrics=kpi_metrics,
            primary_kpi_label=kpi_metrics[0].display_label,
            confidence=cls._adjust_confidence(0.90, profile, measures),
            recommendation_reason=(
                f"Single-row result with {len(kpi_metrics)} numeric measure(s) is suited for a KPI summary "
                "rather than a multi-point chart."
            ),
            warnings=cls._collect_warnings(profile, measures),
        )
        return cls._verify_columns_exist(rec, valid_columns)

    @classmethod
    def recommend(
        cls,
        normalized: NormalizedResult,
        profile: DatasetProfile,
    ) -> ChartRecommendation:
        """Recommend a primary chart or KPI metadata deterministically."""
        valid_columns = set(normalized.columns)
        profile_by_name: Dict[str, ColumnProfile] = {
            c.name: c for c in profile.columns if c.name in valid_columns
        }

        if profile.is_empty or normalized.row_count == 0 or not normalized.rows:
            return ChartRecommendation(
                can_visualize=False,
                visualization_kind=VisualizationKind.NONE,
                confidence=0.0,
                recommendation_reason="Dataset is empty; no rows available to visualize.",
            )

        usable_cols = [
            c
            for c in profile_by_name.values()
            if not c.is_all_null
            and not c.is_mixed_type
            and c.non_null_count > 0
            and c.analytical_role not in (AnalyticalRole.IDENTIFIER, AnalyticalRole.UNKNOWN)
        ]

        temporals = [
            c for c in usable_cols if c.analytical_role == AnalyticalRole.TEMPORAL
        ]
        dimensions = [
            c for c in usable_cols if c.analytical_role == AnalyticalRole.DIMENSION
        ]
        measures = [
            c for c in usable_cols if c.analytical_role == AnalyticalRole.MEASURE
        ]

        # Promote grouped/categorical alphanumeric business code columns (e.g. product_code='045AIR',
        # branch_code='MAS01') as fallback dimensions when no explicit text DIMENSION/TEMPORAL exists.
        # Strictly exclude surrogate IDs (*_id, *_pk, *_fk, UUID) and numeric/pure-digit codes.
        if normalized.row_count >= cls.MIN_ROWS_FOR_CHART and not dimensions and not temporals and measures:
            promoted_code_dims: List[ColumnProfile] = []
            for c in profile_by_name.values():
                if (
                    c.analytical_role != AnalyticalRole.IDENTIFIER
                    or c.physical_type != PhysicalDataType.STRING
                    or c.is_all_null
                    or c.is_mixed_type
                    or c.is_high_cardinality
                    or c.distinct_count < 2
                    or c.distinct_count > cls.LARGE_DIMENSION_THRESHOLD
                ):
                    continue
                c_low = c.name.strip().lower()
                if c_low in ("id", "uuid") or c_low.endswith(
                    ("_id", "_ids", "_pk", "_fk", "_uuid", "_guid", "_key", "_token")
                ):
                    continue
                col_vals = [
                    str(r.get(c.name)).strip()
                    for r in normalized.rows
                    if r.get(c.name) is not None
                ]
                if col_vals and all(re.search(r"[A-Za-z]", v) for v in col_vals):
                    promoted_code_dims.append(c)
            if promoted_code_dims:
                dimensions = promoted_code_dims

        if normalized.row_count == 1:
            return cls._recommend_single_row_kpi(
                normalized=normalized,
                profile=profile,
                measures=measures,
                dimensions=dimensions,
                temporals=temporals,
                valid_columns=valid_columns,
            )

        if not measures:
            return ChartRecommendation(
                can_visualize=False,
                visualization_kind=VisualizationKind.NONE,
                confidence=0.0,
                dimension_columns=[d.name for d in dimensions],
                temporal_column=temporals[0].name if temporals else None,
                recommendation_reason=(
                    "No usable numeric measure columns found "
                    "(columns may be identifiers, null, mixed-type, or categorical only)."
                ),
                warnings=["Result set is truncated."] if profile.truncated else [],
            )

        primary_temporal = cls._select_primary_temporal(temporals)
        primary_dim = cls._select_primary_dimension(dimensions)

        # Case 1 & 2: Temporal axis + 1 or more measures
        if primary_temporal is not None:
            selected_cols = [primary_temporal, *measures, *dimensions]
            if len(measures) == 1:
                measure = measures[0]
                is_long_format = False
                series_dim_name: Optional[str] = None
                missing_combos = 0
                long_format_info: Optional[Tuple[str, str, int]] = None

                if primary_dim is not None:
                    is_long_format, missing_combos = cls._analyze_long_format(
                        primary_temporal, primary_dim, normalized
                    )
                    if is_long_format:
                        series_dim_name = primary_dim.name
                        long_format_info = (
                            primary_temporal.name,
                            primary_dim.name,
                            missing_combos,
                        )

                series_cols = (
                    [series_dim_name]
                    if series_dim_name is not None
                    else (
                        [primary_dim.name]
                        if primary_dim is not None and primary_dim.distinct_count >= 2
                        else [measure.name]
                    )
                )

                alternatives: List[ChartType] = [ChartType.BAR, ChartType.HORIZONTAL_BAR]
                if not (is_long_format and measure.has_negative):
                    alternatives.append(ChartType.AREA)
                if not is_long_format and cls._is_pie_switch_eligible(
                    primary_temporal, [measure], normalized
                ):
                    alternatives.extend([ChartType.PIE, ChartType.DONUT])
                alternatives = cls._append_unique(alternatives, [], exclude=ChartType.LINE)

                reason = (
                    f"Temporal column '{primary_temporal.name}' with long-format series "
                    f"'{series_dim_name}' and measure '{measure.name}' suits a LINE chart."
                    if is_long_format and series_dim_name
                    else f"Temporal column '{primary_temporal.name}' with numeric measure "
                    f"'{measure.name}' is best represented as a trend LINE chart."
                )

                rec = ChartRecommendation(
                    recommended_chart_type=ChartType.LINE,
                    alternative_chart_types=alternatives,
                    dimension_columns=[d.name for d in dimensions],
                    measure_columns=[measure.name],
                    temporal_column=primary_temporal.name,
                    x_axis_column=primary_temporal.name,
                    y_axis_columns=[measure.name],
                    series_columns=series_cols,
                    is_long_format=is_long_format,
                    series_dimension=series_dim_name,
                    missing_series_combinations=missing_combos,
                    recommendation_reason=reason,
                    confidence=cls._adjust_confidence(0.92, profile, selected_cols),
                    can_visualize=True,
                    visualization_kind=VisualizationKind.CHART,
                    warnings=cls._collect_warnings(
                        profile, selected_cols, long_format_info=long_format_info
                    ),
                )
                return cls._verify_columns_exist(rec, valid_columns)

            # Temporal + multiple measures -> MULTI_LINE
            all_non_negative = all(not m.has_negative for m in measures)
            alternatives: List[ChartType] = [ChartType.GROUPED_BAR]
            if all_non_negative:
                alternatives.append(ChartType.STACKED_BAR)
            extra_alts: List[ChartType] = [ChartType.BAR, ChartType.HORIZONTAL_BAR, ChartType.LINE]
            if cls._select_primary_additive_measure(measures, normalized, require_additive=True) is not None or all_non_negative:
                extra_alts.append(ChartType.AREA)
            if cls._is_pie_switch_eligible(primary_temporal, measures, normalized):
                extra_alts.extend([ChartType.PIE, ChartType.DONUT])
            if len(measures) >= 2:
                extra_alts.append(ChartType.SCATTER)
            alternatives = cls._append_unique(alternatives, extra_alts, exclude=ChartType.MULTI_LINE)

            rec = ChartRecommendation(
                recommended_chart_type=ChartType.MULTI_LINE,
                alternative_chart_types=alternatives,
                dimension_columns=[d.name for d in dimensions],
                measure_columns=[m.name for m in measures],
                temporal_column=primary_temporal.name,
                x_axis_column=primary_temporal.name,
                y_axis_columns=[m.name for m in measures],
                series_columns=[m.name for m in measures],
                recommendation_reason=(
                    f"Temporal column '{primary_temporal.name}' with {len(measures)} measures "
                    "is best represented as a MULTI_LINE chart."
                ),
                confidence=cls._adjust_confidence(0.90, profile, selected_cols),
                can_visualize=True,
                visualization_kind=VisualizationKind.CHART,
                warnings=cls._collect_warnings(profile, selected_cols),
            )
            return cls._verify_columns_exist(rec, valid_columns)

        # Case 3 & 4: Categorical dimension + 1 or more measures
        if primary_dim is not None and primary_dim.distinct_count >= 2:
            is_large_dim = (
                primary_dim.is_high_cardinality
                or primary_dim.distinct_count > cls.LARGE_DIMENSION_THRESHOLD
            )
            high_card_ref = primary_dim if is_large_dim else None
            suggest_top_n = cls.DEFAULT_TOP_N if is_large_dim else None
            selected_cols = [primary_dim, *measures]

            if len(measures) == 1:
                measure = measures[0]

                # Long-format categorical multi-series (e.g. Category, Branch, Sales)
                secondary_dims = [
                    d for d in dimensions if d.name != primary_dim.name and d.distinct_count >= 2
                ]
                long_match: Optional[Tuple[ColumnProfile, ColumnProfile, int]] = None
                for s_cand in secondary_dims:
                    is_long, missing_combos = cls._analyze_long_format(
                        primary_dim, s_cand, normalized
                    )
                    if is_long:
                        long_match = (primary_dim, s_cand, missing_combos)
                        break
                if long_match is None:
                    # If the primary dimension has low cardinality, it can serve as
                    # the series column when a secondary dimension fits as X-axis.
                    for x_cand in secondary_dims:
                        is_long, missing_combos = cls._analyze_long_format(
                            x_cand, primary_dim, normalized
                        )
                        if is_long:
                            long_match = (x_cand, primary_dim, missing_combos)
                            break

                if long_match is not None:
                    x_dim, series_dim, missing_combos = long_match
                    x_is_large = (
                        x_dim.is_high_cardinality
                        or x_dim.distinct_count > cls.LARGE_DIMENSION_THRESHOLD
                    )
                    x_high_card = x_dim if x_is_large else None
                    x_top_n = cls.DEFAULT_TOP_N if x_is_large else None
                    long_info = (x_dim.name, series_dim.name, missing_combos)
                    alternatives = (
                        [ChartType.STACKED_BAR] if not measure.has_negative else []
                    )
                    rec = ChartRecommendation(
                        recommended_chart_type=ChartType.GROUPED_BAR,
                        alternative_chart_types=alternatives,
                        dimension_columns=[d.name for d in dimensions],
                        measure_columns=[measure.name],
                        temporal_column=None,
                        x_axis_column=x_dim.name,
                        y_axis_columns=[measure.name],
                        series_columns=[series_dim.name],
                        is_long_format=True,
                        series_dimension=series_dim.name,
                        missing_series_combinations=missing_combos,
                        recommendation_reason=(
                            f"Categorical dimension '{x_dim.name}' with long-format series "
                            f"'{series_dim.name}' and measure '{measure.name}' suits a GROUPED_BAR chart."
                        ),
                        confidence=cls._adjust_confidence(
                            0.87, profile, [x_dim, series_dim, measure], x_high_card
                        ),
                        can_visualize=True,
                        visualization_kind=VisualizationKind.CHART,
                        suggest_top_n=x_top_n,
                        warnings=cls._collect_warnings(
                            profile,
                            [x_dim, series_dim, measure],
                            x_high_card,
                            long_format_info=long_info,
                        ),
                    )
                    return cls._verify_columns_exist(rec, valid_columns)

                pie_eligible = cls._is_pie_eligible(primary_dim, measure, normalized)
                explicit_comp = cls._is_explicit_composition_name(measure.name)

                if pie_eligible and explicit_comp:
                    primary_type = ChartType.DONUT
                    alternatives = [
                        ChartType.PIE,
                        ChartType.BAR,
                        ChartType.HORIZONTAL_BAR,
                        ChartType.LINE,
                    ]
                    if not measure.has_negative:
                        alternatives.append(ChartType.AREA)
                    reason = (
                        f"Categorical dimension '{primary_dim.name}' ({primary_dim.distinct_count} categories) "
                        f"with non-negative composition measure '{measure.name}' suits a DONUT chart."
                    )
                    base_conf = 0.88
                else:
                    primary_type = ChartType.BAR
                    alternatives = [ChartType.HORIZONTAL_BAR, ChartType.LINE]
                    if not measure.has_negative:
                        alternatives.append(ChartType.AREA)
                    if pie_eligible or cls._is_pie_switch_eligible(primary_dim, [measure], normalized):
                        alternatives.extend([ChartType.PIE, ChartType.DONUT])
                    alternatives = cls._append_unique(alternatives, [], exclude=primary_type)
                    if is_large_dim:
                        reason = (
                            f"Large categorical dimension '{primary_dim.name}' ({primary_dim.distinct_count} categories) "
                            f"with measure '{measure.name}' recommends top-{cls.DEFAULT_TOP_N} BAR."
                        )
                        base_conf = 0.78
                    else:
                        reason = (
                            f"Categorical dimension '{primary_dim.name}' with measure "
                            f"'{measure.name}' is best represented as a BAR chart."
                        )
                        base_conf = 0.90

                rec = ChartRecommendation(
                    recommended_chart_type=primary_type,
                    alternative_chart_types=alternatives,
                    dimension_columns=[d.name for d in dimensions],
                    measure_columns=[measure.name],
                    temporal_column=None,
                    x_axis_column=primary_dim.name,
                    y_axis_columns=[measure.name],
                    series_columns=[measure.name],
                    recommendation_reason=reason,
                    confidence=cls._adjust_confidence(
                        base_conf, profile, selected_cols, high_card_ref
                    ),
                    can_visualize=True,
                    visualization_kind=VisualizationKind.CHART,
                    suggest_top_n=suggest_top_n,
                    warnings=cls._collect_warnings(
                        profile, selected_cols, high_card_ref
                    ),
                )
                return cls._verify_columns_exist(rec, valid_columns)

            # Categorical dimension + multiple measures -> GROUPED_BAR
            all_non_negative = all(not m.has_negative for m in measures)
            alternatives: List[ChartType] = [ChartType.STACKED_BAR] if all_non_negative else []
            extra_alts: List[ChartType] = [ChartType.MULTI_LINE, ChartType.BAR, ChartType.HORIZONTAL_BAR, ChartType.LINE]
            if all_non_negative:
                extra_alts.append(ChartType.AREA)
            if cls._is_pie_switch_eligible(primary_dim, measures, normalized):
                extra_alts.extend([ChartType.PIE, ChartType.DONUT])
            if len(measures) >= 2:
                extra_alts.append(ChartType.SCATTER)
            alternatives = cls._append_unique(alternatives, extra_alts, exclude=ChartType.GROUPED_BAR)

            rec = ChartRecommendation(
                recommended_chart_type=ChartType.GROUPED_BAR,
                alternative_chart_types=alternatives,
                dimension_columns=[d.name for d in dimensions],
                measure_columns=[m.name for m in measures],
                temporal_column=None,
                x_axis_column=primary_dim.name,
                y_axis_columns=[m.name for m in measures],
                series_columns=[m.name for m in measures],
                recommendation_reason=(
                    f"Categorical dimension '{primary_dim.name}' with {len(measures)} measures "
                    "is best represented as a GROUPED_BAR chart."
                ),
                confidence=cls._adjust_confidence(
                    0.86, profile, selected_cols, high_card_ref
                ),
                can_visualize=True,
                visualization_kind=VisualizationKind.CHART,
                suggest_top_n=suggest_top_n,
                warnings=cls._collect_warnings(profile, selected_cols, high_card_ref),
            )
            return cls._verify_columns_exist(rec, valid_columns)

        # Case 5: No usable categorical/temporal dimension, >= 2 numeric measures -> SCATTER
        if len(measures) >= 2:
            x_col, y_col = measures[0], measures[1]
            selected_cols = [x_col, y_col]
            rec = ChartRecommendation(
                recommended_chart_type=ChartType.SCATTER,
                alternative_chart_types=[],
                dimension_columns=[],
                measure_columns=[m.name for m in measures],
                temporal_column=None,
                x_axis_column=x_col.name,
                y_axis_columns=[y_col.name],
                series_columns=[y_col.name],
                recommendation_reason=(
                    f"Two numeric measures ('{x_col.name}' and '{y_col.name}') without a "
                    "categorical or temporal axis are best represented as a SCATTER plot."
                ),
                confidence=cls._adjust_confidence(0.84, profile, selected_cols),
                can_visualize=True,
                visualization_kind=VisualizationKind.CHART,
                warnings=cls._collect_warnings(profile, selected_cols),
            )
            return cls._verify_columns_exist(rec, valid_columns)

        return ChartRecommendation(
            can_visualize=False,
            visualization_kind=VisualizationKind.NONE,
            confidence=0.0,
            dimension_columns=[d.name for d in dimensions],
            measure_columns=[m.name for m in measures],
            temporal_column=temporals[0].name if temporals else None,
            recommendation_reason=(
                "A single numeric measure without a multi-value categorical or temporal dimension "
                "cannot be plotted meaningfully as a chart."
            ),
            warnings=["Result set is truncated."] if profile.truncated else [],
        )
