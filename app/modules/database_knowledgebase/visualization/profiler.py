"""DataProfiler for physical type detection and analytical role classification (Phase 2A).

Uses upstream `column_types` when populated (Legacy path) and falls back to
multi-row value inspection when absent (NEW_DB default path), keeping physical
data types strictly separate from analytical roles.
"""

from datetime import date, datetime, time
from decimal import Decimal
import math
import re
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from .adapter import ResultAdapter
from .models import (
    AnalyticalRole,
    ColumnProfile,
    DatasetProfile,
    NormalizedResult,
    PhysicalDataType,
)


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$"
)
_ISO_TIME_RE = re.compile(
    r"^\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$"
)

_DECLARED_TYPE_MAP: Dict[str, PhysicalDataType] = {
    "INT": PhysicalDataType.INTEGER,
    "INTEGER": PhysicalDataType.INTEGER,
    "BIGINT": PhysicalDataType.INTEGER,
    "SMALLINT": PhysicalDataType.INTEGER,
    "TINYINT": PhysicalDataType.INTEGER,
    "MEDIUMINT": PhysicalDataType.INTEGER,
    "INT2": PhysicalDataType.INTEGER,
    "INT4": PhysicalDataType.INTEGER,
    "INT8": PhysicalDataType.INTEGER,
    "SERIAL": PhysicalDataType.INTEGER,
    "BIGSERIAL": PhysicalDataType.INTEGER,
    "DECIMAL": PhysicalDataType.DECIMAL,
    "NUMERIC": PhysicalDataType.DECIMAL,
    "MONEY": PhysicalDataType.DECIMAL,
    "SMALLMONEY": PhysicalDataType.DECIMAL,
    "FLOAT": PhysicalDataType.FLOAT,
    "FLOAT4": PhysicalDataType.FLOAT,
    "FLOAT8": PhysicalDataType.FLOAT,
    "REAL": PhysicalDataType.FLOAT,
    "DOUBLE": PhysicalDataType.FLOAT,
    "DOUBLE PRECISION": PhysicalDataType.FLOAT,
    "BOOLEAN": PhysicalDataType.BOOLEAN,
    "BOOL": PhysicalDataType.BOOLEAN,
    "BIT": PhysicalDataType.BOOLEAN,
    "DATE": PhysicalDataType.DATE,
    "DATETIME": PhysicalDataType.DATETIME,
    "DATETIME2": PhysicalDataType.DATETIME,
    "SMALLDATETIME": PhysicalDataType.DATETIME,
    "DATETIMEOFFSET": PhysicalDataType.DATETIME,
    "TIMESTAMP": PhysicalDataType.DATETIME,
    "TIMESTAMPTZ": PhysicalDataType.DATETIME,
    "TIMESTAMP WITH TIME ZONE": PhysicalDataType.DATETIME,
    "TIMESTAMP WITHOUT TIME ZONE": PhysicalDataType.DATETIME,
    "TIME": PhysicalDataType.TIME,
    "TIMETZ": PhysicalDataType.TIME,
    "TIME WITH TIME ZONE": PhysicalDataType.TIME,
    "TIME WITHOUT TIME ZONE": PhysicalDataType.TIME,
    "UUID": PhysicalDataType.UUID,
    "UNIQUEIDENTIFIER": PhysicalDataType.UUID,
    "VARCHAR": PhysicalDataType.STRING,
    "NVARCHAR": PhysicalDataType.STRING,
    "CHAR": PhysicalDataType.STRING,
    "NCHAR": PhysicalDataType.STRING,
    "TEXT": PhysicalDataType.STRING,
    "NTEXT": PhysicalDataType.STRING,
    "STRING": PhysicalDataType.STRING,
    "CHARACTER VARYING": PhysicalDataType.STRING,
    "JSON": PhysicalDataType.STRING,
    "JSONB": PhysicalDataType.STRING,
    "NULL": PhysicalDataType.NULL,
    "UNKNOWN": PhysicalDataType.UNKNOWN,
}

_NUMERIC_TYPES = frozenset({
    PhysicalDataType.INTEGER,
    PhysicalDataType.DECIMAL,
    PhysicalDataType.FLOAT,
})

_TEMPORAL_TYPES = frozenset({
    PhysicalDataType.DATE,
    PhysicalDataType.DATETIME,
    PhysicalDataType.TIME,
})

_YEAR_EXACT_NAMES = frozenset({
    "year",
    "fiscal_year",
    "financial_year",
    "calendar_year",
    "yr",
})
_YEAR_SUFFIXES = ("_year", "_yr")
_QUARTER_EXACT_NAMES = frozenset({
    "quarter",
    "fiscal_quarter",
    "financial_quarter",
    "calendar_quarter",
    "quarter_number",
    "quarter_num",
    "qtr",
})
_QUARTER_SUFFIXES = ("_quarter", "_qtr")
_MONTH_NUM_EXACT_NAMES = frozenset({
    "month",
    "month_number",
    "month_num",
    "month_no",
    "fiscal_month",
    "financial_month",
    "calendar_month",
})
_MONTH_NUM_SUFFIXES = ("_month_number", "_month_num", "_month")
_WEEK_NUM_EXACT_NAMES = frozenset({
    "week",
    "week_number",
    "week_num",
    "week_no",
    "fiscal_week",
    "calendar_week",
})
_WEEK_NUM_SUFFIXES = ("_week_number", "_week_num", "_week")

_CALENDAR_DISQUALIFIER_TOKENS = frozenset({
    "sales",
    "revenue",
    "profit",
    "cost",
    "amount",
    "total",
    "sum",
    "avg",
    "average",
    "count",
    "growth",
    "delta",
    "variance",
    "rate",
    "ratio",
    "pct",
    "percent",
    "budget",
    "spend",
    "price",
    "target",
    "experience",
    "age",
    "tenure",
    "duration",
})

_MONTH_STR_NAMES = frozenset({
    "jan", "january",
    "feb", "february",
    "mar", "march",
    "apr", "april",
    "may",
    "jun", "june",
    "jul", "july",
    "aug", "august",
    "sep", "sept", "september",
    "oct", "october",
    "nov", "november",
    "dec", "december",
})
_CALENDAR_STRING_RE = re.compile(
    r"^(?:\d{4}-(?:0[1-9]|1[0-2])|\d{4}-Q[1-4]|Q[1-4](?:\s*\d{4})?|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s+\d{4})$",
    re.IGNORECASE,
)


class DataProfiler:
    """Profiles normalized query results for physical types and analytical roles."""

    HIGH_CARDINALITY_COUNT_THRESHOLD = 50
    HIGH_CARDINALITY_MIN_ROWS = 20
    HIGH_CARDINALITY_RATIO = 0.9

    @classmethod
    def map_declared_type(cls, raw_type: Optional[str]) -> Optional[PhysicalDataType]:
        """Map an upstream SQL or ResultValidator type name to PhysicalDataType."""
        if not raw_type:
            return None
        cleaned = raw_type.strip().upper()
        if cleaned in _DECLARED_TYPE_MAP:
            return _DECLARED_TYPE_MAP[cleaned]
        base = cleaned.split("(")[0].strip()
        return _DECLARED_TYPE_MAP.get(base, PhysicalDataType.UNKNOWN)

    @classmethod
    def _classify_string(
        cls, value: str, allow_numeric_string: bool
    ) -> PhysicalDataType:
        if _UUID_RE.match(value):
            return PhysicalDataType.UUID

        if _ISO_DATE_RE.match(value):
            try:
                date.fromisoformat(value)
                return PhysicalDataType.DATE
            except ValueError:
                pass

        if _ISO_DATETIME_RE.match(value):
            try:
                iso_val = value[:-1] + "+00:00" if value.endswith("Z") else value
                datetime.fromisoformat(iso_val)
                return PhysicalDataType.DATETIME
            except ValueError:
                pass

        if _ISO_TIME_RE.match(value):
            try:
                iso_val = value[:-1] + "+00:00" if value.endswith("Z") else value
                time.fromisoformat(iso_val)
                return PhysicalDataType.TIME
            except ValueError:
                pass

        if allow_numeric_string:
            parsed = ResultAdapter.parse_numeric_string(value)
            if parsed is not None:
                _, has_dot = parsed
                return PhysicalDataType.DECIMAL if has_dot else PhysicalDataType.INTEGER

        return PhysicalDataType.STRING

    @classmethod
    def classify_value(
        cls, value: Any, allow_numeric_string: bool = True
    ) -> PhysicalDataType:
        """Classify a single non-null Python value into a PhysicalDataType."""
        if value is None:
            return PhysicalDataType.NULL
        if isinstance(value, bool):
            return PhysicalDataType.BOOLEAN
        if isinstance(value, int):
            return PhysicalDataType.INTEGER
        if isinstance(value, Decimal):
            return PhysicalDataType.DECIMAL
        if isinstance(value, float):
            return PhysicalDataType.FLOAT
        if isinstance(value, datetime):
            return PhysicalDataType.DATETIME
        if isinstance(value, date):
            return PhysicalDataType.DATE
        if isinstance(value, time):
            return PhysicalDataType.TIME
        if isinstance(value, str):
            return cls._classify_string(value, allow_numeric_string=allow_numeric_string)
        if isinstance(value, (dict, list)):
            return PhysicalDataType.STRING
        return PhysicalDataType.STRING

    @classmethod
    def _reconcile_observed_types(
        cls,
        observed: Set[PhysicalDataType],
        declared: Optional[PhysicalDataType],
    ) -> Tuple[PhysicalDataType, bool]:
        """Determine final PhysicalDataType and whether incompatible mixing occurred."""
        if not observed:
            if declared is not None and declared not in (
                PhysicalDataType.NULL,
                PhysicalDataType.UNKNOWN,
            ):
                return declared, False
            return PhysicalDataType.NULL, False

        if len(observed) == 1:
            sole = next(iter(observed))
            if declared is not None and declared not in (
                PhysicalDataType.NULL,
                PhysicalDataType.UNKNOWN,
            ):
                # Preserve declared DECIMAL even if stringified values lack a decimal point
                if declared == PhysicalDataType.DECIMAL and sole in (
                    PhysicalDataType.INTEGER,
                    PhysicalDataType.DECIMAL,
                ):
                    return PhysicalDataType.DECIMAL, False
                if declared == PhysicalDataType.STRING and sole == PhysicalDataType.INTEGER:
                    return PhysicalDataType.STRING, False
                if declared == PhysicalDataType.FLOAT and sole in _NUMERIC_TYPES:
                    return PhysicalDataType.FLOAT, False
                return declared, False
            return sole, False

        # Compatible numeric widening
        if observed.issubset({PhysicalDataType.INTEGER, PhysicalDataType.DECIMAL}):
            if declared == PhysicalDataType.FLOAT:
                return PhysicalDataType.FLOAT, False
            return PhysicalDataType.DECIMAL, False

        if observed.issubset(_NUMERIC_TYPES):
            return PhysicalDataType.FLOAT, False

        # Compatible temporal widening
        if observed.issubset({PhysicalDataType.DATE, PhysicalDataType.DATETIME}):
            return PhysicalDataType.DATETIME, False

        # Incompatible mixed types
        return PhysicalDataType.UNKNOWN, True

    @classmethod
    def _to_numeric(cls, value: Any) -> Optional[Union[int, float]]:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        if isinstance(value, Decimal):
            return float(value) if value.is_finite() else None
        if isinstance(value, str):
            parsed = ResultAdapter.parse_numeric_string(value)
            if parsed is not None:
                dec, has_dot = parsed
                return float(dec) if has_dot else int(dec)
        return None

    @classmethod
    def _to_temporal_sort_key(
        cls, value: Any, physical_type: PhysicalDataType
    ) -> Optional[Tuple[Any, str]]:
        if isinstance(value, datetime):
            return value, value.isoformat()
        if isinstance(value, date):
            return value, value.isoformat()
        if isinstance(value, time):
            return value, value.isoformat()
        if isinstance(value, str):
            try:
                iso_val = value[:-1] + "+00:00" if value.endswith("Z") else value
                if physical_type == PhysicalDataType.DATE and _ISO_DATE_RE.match(value):
                    return date.fromisoformat(value), value
                if physical_type == PhysicalDataType.DATETIME and _ISO_DATETIME_RE.match(value):
                    return datetime.fromisoformat(iso_val), value
                if physical_type == PhysicalDataType.TIME and _ISO_TIME_RE.match(value):
                    return time.fromisoformat(iso_val), value
            except ValueError:
                return None
        return None

    @classmethod
    def _hashable_key(cls, value: Any) -> Any:
        if isinstance(value, (dict, list)):
            return repr(value)
        return value

    @classmethod
    def _matches_calendar_group(
        cls, norm_name: str, exact_names: frozenset, suffixes: Tuple[str, ...]
    ) -> bool:
        if norm_name in exact_names:
            return True
        if norm_name.endswith(suffixes):
            tokens = set(norm_name.split("_"))
            if not (tokens & _CALENDAR_DISQUALIFIER_TOKENS):
                return True
        return False

    @classmethod
    def _is_integer_calendar_column(
        cls,
        column_name: str,
        non_null_values: Optional[List[Any]] = None,
    ) -> bool:
        """Detect semantic integer calendar columns using both name and value bounds."""
        norm = column_name.strip().lower()
        if not norm:
            return False

        bounds: Optional[Tuple[int, int]] = None
        if cls._matches_calendar_group(norm, _YEAR_EXACT_NAMES, _YEAR_SUFFIXES):
            bounds = (1900, 2100)
        elif cls._matches_calendar_group(norm, _QUARTER_EXACT_NAMES, _QUARTER_SUFFIXES):
            bounds = (1, 4)
        elif cls._matches_calendar_group(norm, _MONTH_NUM_EXACT_NAMES, _MONTH_NUM_SUFFIXES):
            bounds = (1, 12)
        elif cls._matches_calendar_group(norm, _WEEK_NUM_EXACT_NAMES, _WEEK_NUM_SUFFIXES):
            bounds = (1, 53)

        if bounds is None:
            return False

        if non_null_values is None:
            return norm in (
                _YEAR_EXACT_NAMES
                | _QUARTER_EXACT_NAMES
                | _MONTH_NUM_EXACT_NAMES
                | _WEEK_NUM_EXACT_NAMES
            )

        lo, hi = bounds
        parsed_ints: List[int] = []
        for val in non_null_values:
            if isinstance(val, bool):
                return False
            if isinstance(val, int):
                iv = val
            elif isinstance(val, str):
                parsed = ResultAdapter.parse_numeric_string(val)
                if parsed is None or parsed[1]:
                    return False
                iv = int(parsed[0])
            else:
                return False
            if iv < lo or iv > hi:
                return False
            parsed_ints.append(iv)

        return len(parsed_ints) > 0

    @classmethod
    def _is_string_calendar_column(
        cls,
        column_name: str,
        non_null_values: Optional[List[Any]] = None,
    ) -> bool:
        """Detect calendar label columns (e.g. Month='Jan'/'Feb', Quarter='Q1', '2026-01')."""
        norm = column_name.strip().lower()
        if not norm or not non_null_values:
            return False

        is_calendar_name = (
            norm in {"month", "month_name", "quarter", "quarter_name", "year_month", "period", "fiscal_period"}
            or norm.endswith(("_month", "_quarter", "_period"))
        )
        if not is_calendar_name:
            return False
        tokens = set(norm.split("_"))
        if tokens & _CALENDAR_DISQUALIFIER_TOKENS:
            return False

        for val in non_null_values:
            if not isinstance(val, str):
                return False
            cleaned = val.strip()
            if not cleaned:
                return False
            if cleaned.lower() in _MONTH_STR_NAMES:
                continue
            if _CALENDAR_STRING_RE.match(cleaned):
                continue
            return False
        return True

    @classmethod
    def detect_analytical_role(
        cls,
        column_name: str,
        physical_type: PhysicalDataType,
        is_all_null: bool,
        is_mixed_type: bool,
        non_null_values: Optional[List[Any]] = None,
    ) -> AnalyticalRole:
        """Assign an analytical role separate from the column's physical type."""
        if (
            is_all_null
            or is_mixed_type
            or physical_type in (PhysicalDataType.NULL, PhysicalDataType.UNKNOWN)
        ):
            return AnalyticalRole.UNKNOWN

        if physical_type in _TEMPORAL_TYPES:
            return AnalyticalRole.TEMPORAL

        if (
            physical_type == PhysicalDataType.UUID
            or ResultAdapter.is_identifier_column_name(column_name)
        ):
            return AnalyticalRole.IDENTIFIER

        if physical_type == PhysicalDataType.INTEGER and cls._is_integer_calendar_column(
            column_name, non_null_values=non_null_values
        ):
            return AnalyticalRole.TEMPORAL

        if physical_type == PhysicalDataType.STRING and cls._is_string_calendar_column(
            column_name, non_null_values=non_null_values
        ):
            return AnalyticalRole.TEMPORAL

        if physical_type in _NUMERIC_TYPES:
            return AnalyticalRole.MEASURE

        return AnalyticalRole.DIMENSION

    @classmethod
    def _profile_column(
        cls,
        col_name: str,
        rows: List[Dict[str, Any]],
        declared_raw: Optional[str],
    ) -> ColumnProfile:
        declared_type = cls.map_declared_type(declared_raw)

        if not rows:
            phys = declared_type if declared_type is not None else PhysicalDataType.UNKNOWN
            role = (
                AnalyticalRole.UNKNOWN
                if phys in (PhysicalDataType.NULL, PhysicalDataType.UNKNOWN)
                else cls.detect_analytical_role(
                    column_name=col_name,
                    physical_type=phys,
                    is_all_null=False,
                    is_mixed_type=False,
                )
            )
            return ColumnProfile(
                name=col_name,
                physical_type=phys,
                analytical_role=role,
                declared_type=declared_raw,
                non_null_count=0,
                null_count=0,
                distinct_count=0,
                is_all_null=False,
                is_high_cardinality=False,
                is_mixed_type=False,
                observed_types=[],
            )

        is_id_name = ResultAdapter.is_identifier_column_name(col_name)
        allow_numeric_str = not is_id_name and declared_type != PhysicalDataType.STRING

        non_null_values: List[Any] = []
        null_count = 0
        observed_ordered: List[PhysicalDataType] = []
        observed_set: Set[PhysicalDataType] = set()
        distinct_keys: Set[Any] = set()

        for row in rows:
            val = row.get(col_name)
            if val is None:
                null_count += 1
                continue
            non_null_values.append(val)
            distinct_keys.add(cls._hashable_key(val))
            val_type = cls.classify_value(val, allow_numeric_string=allow_numeric_str)
            if val_type not in observed_set:
                observed_set.add(val_type)
                observed_ordered.append(val_type)

        non_null_count = len(non_null_values)
        is_all_null = non_null_count == 0
        distinct_count = len(distinct_keys)

        if is_all_null:
            phys_type = PhysicalDataType.NULL
            is_mixed = False
        else:
            phys_type, is_mixed = cls._reconcile_observed_types(
                observed=observed_set,
                declared=declared_type,
            )

        has_negative = False
        min_val: Optional[Any] = None
        max_val: Optional[Any] = None

        if not is_all_null and not is_mixed:
            if phys_type in _NUMERIC_TYPES:
                nums = [cls._to_numeric(v) for v in non_null_values]
                valid_nums = [n for n in nums if n is not None]
                if valid_nums:
                    has_negative = any(n < 0 for n in valid_nums)
                    min_val = min(valid_nums)
                    max_val = max(valid_nums)
            elif phys_type in _TEMPORAL_TYPES:
                parsed_temps = [
                    cls._to_temporal_sort_key(v, phys_type) for v in non_null_values
                ]
                valid_temps = [t for t in parsed_temps if t is not None]
                if valid_temps:
                    min_val = min(valid_temps, key=lambda item: item[0])[1]
                    max_val = max(valid_temps, key=lambda item: item[0])[1]

        is_high_cardinality = (
            distinct_count >= cls.HIGH_CARDINALITY_COUNT_THRESHOLD
            or (
                non_null_count >= cls.HIGH_CARDINALITY_MIN_ROWS
                and (distinct_count / non_null_count) >= cls.HIGH_CARDINALITY_RATIO
            )
        )

        role = cls.detect_analytical_role(
            column_name=col_name,
            physical_type=phys_type,
            is_all_null=is_all_null,
            is_mixed_type=is_mixed,
            non_null_values=non_null_values,
        )

        return ColumnProfile(
            name=col_name,
            physical_type=phys_type,
            analytical_role=role,
            declared_type=declared_raw,
            non_null_count=non_null_count,
            null_count=null_count,
            distinct_count=distinct_count,
            is_all_null=is_all_null,
            is_high_cardinality=is_high_cardinality,
            is_mixed_type=is_mixed,
            observed_types=observed_ordered,
            has_negative=has_negative,
            min_value=min_val,
            max_value=max_val,
            sample_values=non_null_values[:5],
        )

    @classmethod
    def profile(cls, normalized: NormalizedResult) -> DatasetProfile:
        """Profile every column in a NormalizedResult into a DatasetProfile."""
        col_profiles = [
            cls._profile_column(
                col_name=col,
                rows=normalized.rows,
                declared_raw=normalized.column_types.get(col),
            )
            for col in normalized.columns
        ]

        return DatasetProfile(
            query_id=normalized.query_id,
            source_path=normalized.source_path,
            row_count=normalized.row_count,
            column_count=len(col_profiles),
            truncated=normalized.truncated,
            is_empty=len(normalized.rows) == 0,
            columns=col_profiles,
            dimensions=[
                c.name for c in col_profiles if c.analytical_role == AnalyticalRole.DIMENSION
            ],
            measures=[
                c.name for c in col_profiles if c.analytical_role == AnalyticalRole.MEASURE
            ],
            temporals=[
                c.name for c in col_profiles if c.analytical_role == AnalyticalRole.TEMPORAL
            ],
            identifiers=[
                c.name for c in col_profiles if c.analytical_role == AnalyticalRole.IDENTIFIER
            ],
        )
