"""ResultAdapter for normalizing query results across NL-to-SQL paths (Phase 2A).

Supports both the default NEW_DB path and the legacy DatabaseKnowledgebaseService
path without requiring `raw_result` or executing SQL.
"""

from decimal import Decimal, InvalidOperation
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

from .models import NormalizedResult

if TYPE_CHECKING:
    from app.modules.NEW_DB.schemas import QueryResponse
    from ..answering.models import GroundedDatabaseAnswer


_IDENTIFIER_EXACT_NAMES = frozenset({
    "id",
    "uuid",
    "guid",
    "code",
    "key",
    "sku",
    "ssn",
    "vin",
    "zip",
    "zipcode",
    "postal_code",
    "phone",
    "mobile",
    "email",
    "identifier",
})

_IDENTIFIER_SUFFIXES = (
    "_id",
    "_uuid",
    "_guid",
    "_code",
    "_key",
    "_sku",
    "_no",
    "_num",
    "_number",
    "_zip",
    "_zipcode",
)

_IDENTIFIER_PREFIXES = ("id_", "uuid_", "guid_")

_CALENDAR_NUMBER_NAMES = frozenset({
    "month_number",
    "month_num",
    "month_no",
    "week_number",
    "week_num",
    "week_no",
    "quarter_number",
    "quarter_num",
    "quarter_no",
    "day_number",
    "day_num",
    "day_no",
    "year_number",
    "year_num",
    "year_no",
})

_NUMERIC_STRING_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?$")


class ResultAdapter:
    """Normalizes GroundedDatabaseAnswer and QueryResponse into NormalizedResult."""

    @staticmethod
    def is_identifier_column_name(column_name: str) -> bool:
        """Return True when a column name semantically represents an identifier."""
        norm = column_name.strip().lower()
        if not norm:
            return False
        if norm in _CALENDAR_NUMBER_NAMES or norm.endswith(
            ("_month_number", "_week_number", "_quarter_number", "_month_num", "_week_num")
        ):
            return False
        if norm in _IDENTIFIER_EXACT_NAMES:
            return True
        if norm.startswith(_IDENTIFIER_PREFIXES):
            return True
        if norm.endswith(_IDENTIFIER_SUFFIXES) and not norm.startswith("number_of_"):
            return True
        return False

    @staticmethod
    def parse_numeric_string(value: str) -> Optional[Tuple[Decimal, bool]]:
        """Parse a strict numeric string into (Decimal, has_decimal_point).

        Rejects leading-zero codes (e.g. '00123', '01'), whitespace-padded strings,
        NaN/Inf, and non-numeric text so identifiers/codes are never misread.
        """
        if not isinstance(value, str):
            return None
        stripped = value.strip()
        if not stripped or stripped != value:
            return None
        if not _NUMERIC_STRING_RE.match(stripped):
            return None
        try:
            dec = Decimal(stripped)
        except InvalidOperation:
            return None
        if not dec.is_finite():
            return None
        return dec, ("." in stripped)

    @classmethod
    def _extract_columns(
        cls,
        primary_cols: Optional[List[str]],
        fallback_cols: Optional[List[str]],
        source_cols: Optional[List[str]],
        rows: List[Dict[str, Any]],
    ) -> List[str]:
        """Resolve ordered column names even when upstream columns metadata is missing."""
        for candidate in (primary_cols, fallback_cols, source_cols):
            if candidate:
                return list(dict.fromkeys(str(c) for c in candidate))

        seen: Dict[str, None] = {}
        for row in rows:
            if isinstance(row, dict):
                for key in row.keys():
                    seen.setdefault(str(key), None)
        return list(seen.keys())

    @classmethod
    def _copy_rows(cls, rows: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
        """Shallow-copy row dicts to preserve original values and isolate source objects."""
        if not rows:
            return []
        return [dict(r) for r in rows if isinstance(r, dict)]

    @classmethod
    def _detect_source_path(cls, answer: "GroundedDatabaseAnswer") -> str:
        source = (answer.generation_metadata or {}).get("source")
        if source == "NEW_DB" or answer.schema_version == "new_db":
            return "NEW_DB"
        return "LEGACY"

    @classmethod
    def from_grounded_answer(cls, answer: "GroundedDatabaseAnswer") -> NormalizedResult:
        """Adapt a GroundedDatabaseAnswer from either NEW_DB or Legacy path."""
        evidence = answer.evidence
        raw_rows = answer.rows if answer.rows else (evidence.rows if evidence else [])
        rows = cls._copy_rows(raw_rows)

        columns = cls._extract_columns(
            answer.columns,
            evidence.columns if evidence else None,
            answer.source_columns,
            rows,
        )

        column_types: Dict[str, str] = {}
        if evidence and evidence.column_types:
            column_types = {str(k): str(v) for k, v in evidence.column_types.items()}

        row_count = answer.row_count
        if row_count == 0 and rows:
            row_count = len(rows)
        elif evidence and evidence.row_count and row_count == 0:
            row_count = evidence.row_count

        truncated = bool(answer.truncated or (evidence.truncated if evidence else False))

        return NormalizedResult(
            query_id=answer.query_id,
            database_knowledgebase_id=answer.database_knowledgebase_id,
            schema_version=answer.schema_version or "",
            source_path=cls._detect_source_path(answer),
            columns=columns,
            column_types=column_types,
            rows=rows,
            row_count=row_count,
            truncated=truncated,
            source_result=answer,
        )

    @classmethod
    def from_query_response(cls, response: "QueryResponse") -> NormalizedResult:
        """Adapt a NEW_DB QueryResponse directly without GroundedDatabaseAnswer wrapper."""
        rows = cls._copy_rows(response.rows)
        columns = cls._extract_columns(response.columns, None, None, rows)
        row_count = response.row_count if response.row_count or not rows else len(rows)

        return NormalizedResult(
            query_id=None,
            database_knowledgebase_id=None,
            schema_version="new_db",
            source_path="QUERY_RESPONSE",
            columns=columns,
            column_types={},
            rows=rows,
            row_count=row_count,
            truncated=bool(response.truncated),
            source_result=response,
        )

    @classmethod
    def adapt(
        cls, result: Union["GroundedDatabaseAnswer", "QueryResponse"]
    ) -> NormalizedResult:
        """Dispatch supported query response contracts to NormalizedResult."""
        from app.modules.NEW_DB.schemas import QueryResponse
        from ..answering.models import GroundedDatabaseAnswer

        if isinstance(result, GroundedDatabaseAnswer):
            return cls.from_grounded_answer(result)
        if isinstance(result, QueryResponse):
            return cls.from_query_response(result)
        raise TypeError(
            f"Unsupported result type for ResultAdapter: {type(result).__name__}"
        )
