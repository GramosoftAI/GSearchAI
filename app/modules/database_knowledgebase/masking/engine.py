"""Request-scoped Column Masking & Demasking Engine for Database Knowledgebase.

Replaces values of user-enabled masked columns with deterministic, reversible
tokens (e.g. ``[MASKED_EMAIL_1]``) before data is sent to LLMs for
summarization or chart configuration generation, and demasks the LLM output
before returning the final response to the user.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union
import uuid

import sqlglot
from sqlglot import exp
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from ..visualization.models import ChartConfiguration

logger = logging.getLogger(__name__)


async def load_masked_column_rules(
    db: Optional[AsyncSession],
    *,
    user_id: Optional[Union[str, uuid.UUID]],
    kb_id: Optional[Union[str, uuid.UUID]],
) -> List[Tuple[str, str]]:
    """
    Fetch active ``(table_name, column_name)`` masking rules for a specific
    user account and database knowledgebase ID.

    Returns an empty list if ``user_id`` or ``kb_id`` is missing or invalid.
    """
    if db is None or user_id is None or kb_id is None:
        return []

    try:
        user_uuid = user_id if isinstance(user_id, uuid.UUID) else uuid.UUID(str(user_id))
        kb_uuid = kb_id if isinstance(kb_id, uuid.UUID) else uuid.UUID(str(kb_id))
    except (ValueError, TypeError):
        return []

    try:
        from ..models.column_masking import DBKBColumnMasking

        stmt = select(
            DBKBColumnMasking.table_name,
            DBKBColumnMasking.column_name,
        ).where(
            DBKBColumnMasking.user_id == user_uuid,
            DBKBColumnMasking.db_knowledgebase_id == kb_uuid,
            DBKBColumnMasking.is_masked.is_(True),
        )
        result = await db.execute(stmt)
        return [(str(row.table_name), str(row.column_name)) for row in result.all()]
    except Exception as exc:
        logger.warning(
            f"[ColumnMasking] Failed loading masking rules (user_id={user_id}, kb_id={kb_id}): {exc}"
        )
        return []


class ColumnMaskingContext:
    """
    Request-scoped reversible masking context.

    - Masks only columns enabled for masking by the user on the target KB.
    - Uses ``sqlglot`` when SQL is available to resolve table-qualified columns
      and SQL ``AS`` aliases accurately.
    - Produces deterministic tokens within the request so repeated values map
      to the same token (preserving grouping/references in summaries & charts).
    """

    def __init__(
        self,
        *,
        masked_rules: Optional[Iterable[Tuple[str, str]]] = None,
        masked_columns: Optional[Iterable[str]] = None,
        sql: Optional[str] = None,
    ):
        self._table_col_pairs: Set[Tuple[str, str]] = set()
        self._col_names: Set[str] = set()

        if masked_rules:
            for tbl, col in masked_rules:
                t_low = str(tbl or "").strip().lower()
                c_low = str(col or "").strip().lower()
                if c_low:
                    if t_low:
                        self._table_col_pairs.add((t_low, c_low))
                    self._col_names.add(c_low)

        if masked_columns:
            for col in masked_columns:
                c_low = str(col or "").strip().lower()
                if c_low:
                    self._col_names.add(c_low)

        self.sql = sql
        self._sql_tables, self._sql_ctes, self._sql_projections = self._analyze_sql(sql)

        self._token_to_original: Dict[str, str] = {}
        self._value_to_token: Dict[Tuple[str, str], str] = {}
        self._mapping_records: List[Dict[str, str]] = []
        self._last_masked_columns: List[str] = []
        self._counter: int = 0
        self._demask_pattern: Optional[re.Pattern[str]] = None

    @property
    def is_active(self) -> bool:
        """True when at least one masked column rule is configured."""
        return bool(self._table_col_pairs or self._col_names)

    @property
    def has_mappings(self) -> bool:
        """True when at least one value was masked in this context."""
        return bool(self._token_to_original)

    @staticmethod
    def _analyze_sql(
        sql: Optional[str],
    ) -> Tuple[Set[str], Set[str], Dict[str, List[Tuple[Optional[str], str]]]]:
        """
        Inspect SQL AST to extract referenced tables, CTE names, and map each output
        projection name/alias to its underlying ``(source_table, source_column)`` references.
        """
        tables_in_sql: Set[str] = set()
        cte_names: Set[str] = set()
        projections: Dict[str, List[Tuple[Optional[str], str]]] = {}

        if not sql or not sql.strip():
            return tables_in_sql, cte_names, projections

        parsed = None
        for dialect in ("postgres", None):
            try:
                parsed = sqlglot.parse_one(sql, read=dialect) if dialect else sqlglot.parse_one(sql)
                if parsed is not None:
                    break
            except Exception:
                continue

        if parsed is None:
            return tables_in_sql, cte_names, projections

        for cte in parsed.find_all(exp.CTE):
            cte_alias = (cte.alias or "").strip().lower()
            if cte_alias:
                cte_names.add(cte_alias)

        alias_to_table: Dict[str, str] = {}
        for tbl in parsed.find_all(exp.Table):
            t_name = (tbl.name or "").strip().lower()
            if not t_name:
                continue
            if t_name not in cte_names:
                tables_in_sql.add(t_name)
            alias_to_table[t_name] = t_name
            if tbl.alias:
                alias_to_table[tbl.alias.strip().lower()] = t_name

        select_node = parsed if isinstance(parsed, exp.Select) else parsed.find(exp.Select)
        if select_node is None:
            return tables_in_sql, cte_names, projections

        for proj in select_node.expressions:
            output_name: Optional[str] = None
            expr_node: Any = proj

            if isinstance(proj, exp.Alias):
                output_name = (proj.alias or "").strip().lower()
                expr_node = proj.this
            elif isinstance(proj, exp.Column):
                output_name = (proj.name or "").strip().lower()
                expr_node = proj

            if not output_name:
                continue

            refs: List[Tuple[Optional[str], str]] = []
            for col_node in expr_node.find_all(exp.Column):
                c_name = (col_node.name or "").strip().lower()
                if not c_name:
                    continue
                t_ref = (col_node.table or "").strip().lower()
                resolved_tbl = alias_to_table.get(t_ref, t_ref) if t_ref else None
                refs.append((resolved_tbl, c_name))

            if refs:
                projections[output_name] = refs

        return tables_in_sql, cte_names, projections

    def _is_source_ref_masked(self, src_tbl: Optional[str], src_col: str) -> bool:
        c_low = src_col.lower()
        if src_tbl and src_tbl.lower() not in self._sql_ctes:
            t_low = src_tbl.lower()
            if self._table_col_pairs:
                return (t_low, c_low) in self._table_col_pairs
            return c_low in self._col_names

        # Unqualified column or CTE reference in SQL
        if self._table_col_pairs and self._sql_tables:
            if any((t, c_low) in self._table_col_pairs for t in self._sql_tables):
                return True
            return False
        return c_low in self._col_names

    def resolve_masked_output_columns(
        self,
        columns: Optional[Sequence[str]] = None,
        sample_keys: Optional[Sequence[str]] = None,
    ) -> Set[str]:
        """Determine which output column names in query results must be masked."""
        if not self.is_active:
            return set()

        candidates: List[str] = []
        seen: Set[str] = set()
        for src in (columns or [], sample_keys or []):
            for name in src:
                s_name = str(name)
                if s_name not in seen:
                    seen.add(s_name)
                    candidates.append(s_name)

        masked_output: Set[str] = set()
        for col_name in candidates:
            c_low = col_name.strip().lower()
            if c_low in self._sql_projections:
                refs = self._sql_projections[c_low]
                if any(self._is_source_ref_masked(src_tbl, src_col) for src_tbl, src_col in refs):
                    masked_output.add(col_name)
                continue

            # Fallback when projection is not explicitly listed (e.g., SELECT * or no SQL)
            if self._table_col_pairs and self._sql_tables:
                if any((t, c_low) in self._table_col_pairs for t in self._sql_tables):
                    masked_output.add(col_name)
            elif c_low in self._col_names:
                masked_output.add(col_name)

        return masked_output

    @staticmethod
    def _sanitize_col_tag(col_name: str) -> str:
        tag = re.sub(r"[^A-Z0-9]+", "_", str(col_name).upper()).strip("_")
        return (tag[:24].strip("_")) or "VALUE"

    def _mask_value(self, col_name: str, value: Any) -> Any:
        if value is None:
            return None

        original_str = str(value)
        if not original_str.strip():
            return value

        cache_key = (col_name.lower(), original_str)
        existing = self._value_to_token.get(cache_key)
        if existing is not None:
            return existing

        self._counter += 1
        tag = self._sanitize_col_tag(col_name)
        token = f"[VAL_{tag}_{self._counter}]"
        self._value_to_token[cache_key] = token
        self._token_to_original[token] = original_str
        self._mapping_records.append(
            {
                "column": col_name,
                "placeholder": token,
                "original_value": original_str,
            }
        )
        self._demask_pattern = None  # invalidate compiled regex
        return token

    def mask_rows(
        self,
        rows: Optional[Sequence[Any]],
        columns: Optional[Sequence[str]] = None,
    ) -> List[Any]:
        """
        Return a masked shallow copy of ``rows`` without mutating the original list/dicts.
        """
        if not rows:
            return []
        if not self.is_active:
            return list(rows)

        sample_keys: Optional[List[str]] = None
        for r in rows:
            if isinstance(r, dict):
                sample_keys = [str(k) for k in r.keys()]
                break

        masked_cols = self.resolve_masked_output_columns(
            columns=columns,
            sample_keys=sample_keys,
        )
        if not masked_cols:
            return list(rows)

        for col_name in (columns or sample_keys or []):
            if str(col_name) in masked_cols and str(col_name) not in self._last_masked_columns:
                self._last_masked_columns.append(str(col_name))
        for col_name in sorted(masked_cols):
            if col_name not in self._last_masked_columns:
                self._last_masked_columns.append(col_name)

        masked_cols_lower = {c.lower() for c in masked_cols}
        masked_rows: List[Any] = []

        for row in rows:
            if isinstance(row, dict):
                new_row = dict(row)
                for k, v in row.items():
                    if str(k) in masked_cols or str(k).lower() in masked_cols_lower:
                        new_row[k] = self._mask_value(str(k), v)
                masked_rows.append(new_row)
            elif isinstance(row, (list, tuple)) and columns:
                new_seq = list(row)
                for idx, col_name in enumerate(columns):
                    if idx < len(new_seq) and (
                        str(col_name) in masked_cols or str(col_name).lower() in masked_cols_lower
                    ):
                        new_seq[idx] = self._mask_value(str(col_name), new_seq[idx])
                masked_rows.append(tuple(new_seq) if isinstance(row, tuple) else new_seq)
            else:
                masked_rows.append(row)

        return masked_rows

    def _get_demask_pattern(self) -> Optional[re.Pattern[str]]:
        if not self._token_to_original:
            return None
        if self._demask_pattern is None:
            tokens_sorted = sorted(self._token_to_original.keys(), key=len, reverse=True)
            self._demask_pattern = re.compile(
                "|".join(re.escape(tok) for tok in tokens_sorted)
            )
        return self._demask_pattern

    def demask_text(self, text: Optional[str]) -> Optional[str]:
        """Replace all masked placeholder tokens in ``text`` with their original values."""
        if not text or not isinstance(text, str) or not self._token_to_original:
            return text
        pattern = self._get_demask_pattern()
        if pattern is None:
            return text
        return pattern.sub(lambda m: self._token_to_original[m.group(0)], text)

    def demask_value(self, value: Any) -> Any:
        """Recursively demask strings inside lists, tuples, and dictionaries."""
        if not self._token_to_original:
            return value
        if isinstance(value, str):
            return self.demask_text(value)
        if isinstance(value, list):
            return [self.demask_value(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.demask_value(item) for item in value)
        if isinstance(value, dict):
            return {
                self.demask_value(k): self.demask_value(v)
                for k, v in value.items()
            }
        return value

    def demask_chart_configuration(self, config: "ChartConfiguration") -> "ChartConfiguration":
        """Demask any masked tokens in a generated ``ChartConfiguration``."""
        if not self._token_to_original:
            return config

        tooltip_cfg = config.tooltip_configuration
        if tooltip_cfg is not None:
            tooltip_cfg = tooltip_cfg.model_copy(
                update={
                    "value_prefix": self.demask_text(tooltip_cfg.value_prefix),
                    "value_suffix": self.demask_text(tooltip_cfg.value_suffix),
                }
            )

        updates: Dict[str, Any] = {
            "chart_title": self.demask_text(config.chart_title) or config.chart_title,
            "chart_subtitle": self.demask_text(config.chart_subtitle),
            "x_axis_label": self.demask_text(config.x_axis_label),
            "y_axis_label": self.demask_text(config.y_axis_label),
            "legend_title": self.demask_text(config.legend_title),
            "series_labels": {
                (self.demask_text(k) or k): (self.demask_text(v) or v)
                for k, v in (config.series_labels or {}).items()
            },
            "presentation_notes": [
                (self.demask_text(note) or note)
                for note in (config.presentation_notes or [])
            ],
            "tooltip_configuration": tooltip_cfg,
        }
        return config.model_copy(update=updates)

    @property
    def masked_columns_used(self) -> List[str]:
        """Distinct output column names masked in this context."""
        return list(self._last_masked_columns)

    def get_trace_mappings(self) -> List[Dict[str, str]]:
        """Return ordered list of {column, placeholder, original_value} mappings."""
        return [dict(item) for item in self._mapping_records]

    def build_stage_trace(
        self,
        *,
        stage: str,
        before_demask: Optional[Any] = None,
        after_demask: Optional[Any] = None,
        configured_rules: Optional[Iterable[Tuple[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Build structured masking & demasking trace payload for observability."""
        rules_list = [f"{t}.{c}" for t, c in (configured_rules or [])]
        return {
            "enabled": self.is_active,
            "stage": stage,
            "applied": self.has_mappings,
            "configured_rules": rules_list,
            "masked_columns": list(self._last_masked_columns),
            "masked_value_count": len(self._mapping_records),
            "mappings": self.get_trace_mappings(),
            "before_demask": before_demask,
            "after_demask": after_demask,
        }
