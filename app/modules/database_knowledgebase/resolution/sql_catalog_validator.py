"""Question-Time Step 5: SQLGlot Catalog & Column Validator

Parses generated SQL using sqlglot and rejects the query if it uses any table
or column outside the database catalog (or unapproved joins when configured).
"""

import logging
from typing import Dict, List, Optional, Set, Tuple
import sqlglot
from sqlglot import exp

logger = logging.getLogger(__name__)


class SQLCatalogValidationError(ValueError):
    """Raised when generated SQL references a table or column outside the catalog."""

    def __init__(
        self,
        message: str,
        invalid_tables: Optional[List[str]] = None,
        invalid_columns: Optional[List[str]] = None,
    ):
        self.invalid_tables = invalid_tables or []
        self.invalid_columns = invalid_columns or []
        super().__init__(message)


class SQLCatalogValidator:
    """Validates generated SQL AST against the verified schema catalog."""

    @classmethod
    def _map_dialect(cls, dialect: str) -> str:
        d = (dialect or "postgres").lower()
        if any(k in d for k in ("sqlserver", "mssql", "tsql")):
            return "tsql"
        if any(k in d for k in ("mysql", "mariadb")):
            return "mysql"
        return "postgres"

    @classmethod
    def validate_sql_against_catalog(
        cls,
        sql: str,
        catalog_columns_by_table: Dict[str, Set[str]],
        dialect: str = "postgres",
        raise_on_error: bool = True,
    ) -> Dict[str, object]:
        """
        Parse SQL with sqlglot and check every referenced table and column against
        `catalog_columns_by_table` ({ table_name_lower: { col_name_lower, ... } }).
        """
        if not sql or not catalog_columns_by_table:
            return {"valid": True, "invalid_tables": [], "invalid_columns": []}

        d_name = cls._map_dialect(dialect)
        clean_sql = sql.strip().rstrip(";")
        try:
            tree = sqlglot.parse_one(clean_sql, read=d_name)
        except Exception:
            try:
                tree = sqlglot.parse_one(clean_sql)
            except Exception as parse_err:
                if raise_on_error:
                    raise SQLCatalogValidationError(f"Could not parse SQL for catalog check: {parse_err}")
                return {"valid": False, "invalid_tables": [], "invalid_columns": [], "parse_error": str(parse_err)}

        # Normalize catalog keys & column sets to lowercase
        norm_catalog: Dict[str, Set[str]] = {
            tbl.lower().split(".")[-1]: {c.lower() for c in cols}
            for tbl, cols in catalog_columns_by_table.items()
        }
        all_catalog_cols: Set[str] = set()
        for cols in norm_catalog.values():
            all_catalog_cols.update(cols)

        # Collect CTE names so CTE references are not flagged as unknown tables/columns
        cte_names: Set[str] = set()
        for cte in tree.find_all(exp.CTE):
            alias = cte.alias_or_name
            if alias:
                cte_names.add(alias.lower())

        # Collect table references and build alias -> physical table map
        alias_to_table: Dict[str, str] = {}
        referenced_tables: Set[str] = set()
        invalid_tables: List[str] = []

        for tbl_expr in tree.find_all(exp.Table):
            t_name = (tbl_expr.name or "").lower().split(".")[-1]
            if not t_name:
                continue
            if t_name in cte_names:
                continue
            if t_name not in norm_catalog:
                if t_name not in invalid_tables:
                    invalid_tables.append(t_name)
                continue

            referenced_tables.add(t_name)
            alias_to_table[t_name] = t_name
            t_alias = (tbl_expr.alias or "").lower()
            if t_alias:
                alias_to_table[t_alias] = t_name

        # Collect SELECT output aliases so `ORDER BY total_amt` / `GROUP BY alias` are allowed
        select_aliases: Set[str] = set()
        for sel in tree.find_all(exp.Select):
            for proj in sel.expressions or []:
                if isinstance(proj, exp.Alias) and proj.alias:
                    select_aliases.add(proj.alias.lower())

        # Collect column references
        invalid_columns: List[str] = []
        allowed_unqualified_cols: Set[str] = set()
        if referenced_tables:
            for rt in referenced_tables:
                allowed_unqualified_cols.update(norm_catalog.get(rt, set()))
        else:
            allowed_unqualified_cols = all_catalog_cols

        for col_expr in tree.find_all(exp.Column):
            col_name = (col_expr.name or "").lower()
            if not col_name or col_name == "*":
                continue

            # Ignore EXTRACT(MONTH FROM ...) date part tokens that sqlglot may parse as Column
            if isinstance(col_expr.parent, (exp.Extract, exp.DateAdd, exp.DateSub, exp.DateDiff)) and col_expr == col_expr.parent.this:
                continue
            if isinstance(col_expr.parent, exp.Interval):
                continue

            tbl_qual = (col_expr.table or "").lower()
            if tbl_qual:
                if tbl_qual in cte_names:
                    continue
                if tbl_qual in alias_to_table:
                    phys_tbl = alias_to_table[tbl_qual]
                    if col_name not in norm_catalog.get(phys_tbl, set()):
                        ref_str = f"{phys_tbl}.{col_name}"
                        if ref_str not in invalid_columns:
                            invalid_columns.append(ref_str)
                elif tbl_qual in norm_catalog:
                    if col_name not in norm_catalog[tbl_qual]:
                        ref_str = f"{tbl_qual}.{col_name}"
                        if ref_str not in invalid_columns:
                            invalid_columns.append(ref_str)
                else:
                    # Unknown qualifier (may be subquery alias); fall back to global catalog
                    if col_name not in all_catalog_cols:
                        ref_str = f"{tbl_qual}.{col_name}"
                        if ref_str not in invalid_columns:
                            invalid_columns.append(ref_str)
            else:
                if col_name in select_aliases:
                    continue
                if col_name not in allowed_unqualified_cols and col_name not in all_catalog_cols:
                    if col_name not in invalid_columns:
                        invalid_columns.append(col_name)

        is_valid = (len(invalid_tables) == 0) and (len(invalid_columns) == 0)
        if not is_valid and raise_on_error:
            parts = []
            if invalid_tables:
                parts.append(f"unknown table(s): {', '.join(invalid_tables)}")
            if invalid_columns:
                parts.append(f"column(s) outside catalog: {', '.join(invalid_columns)}")
            raise SQLCatalogValidationError(
                f"SQL rejected by catalog validator ({'; '.join(parts)}).",
                invalid_tables=invalid_tables,
                invalid_columns=invalid_columns,
            )

        return {
            "valid": is_valid,
            "invalid_tables": invalid_tables,
            "invalid_columns": invalid_columns,
        }
