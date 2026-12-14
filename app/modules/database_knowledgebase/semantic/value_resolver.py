"""Pre-SQL Value Resolver with Fuzzy Fallback for Database Knowledgebase.

Extracts candidate filter values from a natural-language question, probes
non-sensitive text/code columns on the target database using bounded
SELECT DISTINCT queries (with TTL caching), and falls back to fuzzy
matching when a user has a spelling mistake.
"""

import difflib
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_DB_VALUE_CACHE: Dict[Tuple[str, str, str], Tuple[float, List[str]]] = {}
_DB_FAILED_CACHE: Dict[Tuple[str, str, str, str], float] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL_SECONDS = 300.0  # 5 minutes

_SENSITIVE_COL_TOKENS = {
    "password", "passwd", "secret", "token", "hash", "salt",
    "api_key", "private_key", "credit_card", "ssn", "cvv", "auth_token",
}

_STOP_WORDS = {
    "show", "list", "get", "find", "give", "tell", "what", "which", "where",
    "who", "whom", "whose", "when", "how", "many", "much", "total", "count",
    "sum", "avg", "average", "min", "max", "all", "the", "and", "for", "with",
    "from", "into", "about", "that", "this", "these", "those", "are", "was",
    "were", "have", "has", "had", "been", "being", "their", "them", "they",
    "employees", "employee", "records", "record", "data", "table", "rows",
    "department", "departments", "status", "active", "inactive", "top",
    "order", "group", "sort", "limit", "between", "greater", "less", "than",
}


def extract_candidate_values(user_query: str) -> List[str]:
    """Extract candidate entity/filter values from a natural-language query."""
    if not user_query or not user_query.strip():
        return []

    candidates: List[str] = []
    # 1. Quoted strings first
    for q in re.findall(r"['\"]([^'\"]{2,60})['\"]", user_query):
        val = q.strip()
        if val and val not in candidates:
            candidates.append(val)

    # 2. Individual tokens (alphanumeric, hyphens, underscores) >= 3 chars
    tokens = re.findall(r"\b[A-Za-z0-9][A-Za-z0-9_-]{2,50}\b", user_query)
    for tok in tokens:
        if tok.lower() in _STOP_WORDS:
            continue
        if tok.isdigit():
            continue
        if tok not in candidates:
            candidates.append(tok)

    return candidates[:8]


def fuzzy_match_value(
    query_val: str,
    candidates: List[str],
    cutoff: float = 0.80,
) -> Optional[str]:
    """Return the best fuzzy match for query_val among candidates, or None."""
    if not query_val or not candidates:
        return None

    q_lower = query_val.lower()
    lower_map = {str(c).lower(): str(c) for c in candidates if c is not None}
    matches = difflib.get_close_matches(q_lower, list(lower_map.keys()), n=1, cutoff=cutoff)
    if matches:
        return lower_map[matches[0]]
    return None


def _is_sensitive_column(col_name: str) -> bool:
    col_lower = col_name.lower()
    return any(tok in col_lower for tok in _SENSITIVE_COL_TOKENS)


def _build_like_sql(table: str, column: str, pattern: str, dialect: str, limit: int = 25) -> str:
    safe_pat = pattern.replace("'", "''")
    d = (dialect or "").lower()
    if "sqlserver" in d or "mssql" in d:
        return (
            f"SELECT DISTINCT TOP {limit} [{column}] "
            f"FROM [{table}] "
            f"WHERE [{column}] IS NOT NULL "
            f"AND LOWER(CAST([{column}] AS NVARCHAR(MAX))) LIKE LOWER('{safe_pat}')"
        )
    if "postgres" in d:
        return (
            f'SELECT DISTINCT "{column}" '
            f'FROM "{table}" '
            f'WHERE "{column}" IS NOT NULL '
            f'AND CAST("{column}" AS TEXT) ILIKE \'{safe_pat}\' '
            f"LIMIT {limit}"
        )
    # MariaDB / MySQL
    return (
        f"SELECT DISTINCT `{column}` "
        f"FROM `{table}` "
        f"WHERE `{column}` IS NOT NULL "
        f"AND LOWER(CAST(`{column}` AS CHAR)) LIKE LOWER('{safe_pat}') "
        f"LIMIT {limit}"
    )


async def resolve_values_for_tables(
    db_id: str,
    user_query: str,
    table_columns: Dict[str, List[str]],
    connector: Any,
    dialect: str = "postgresql",
    max_probes: int = 6,
) -> List[Dict[str, Any]]:
    """Probe candidate (table, column) pairs for values in user_query.

    Tries exact/LIKE first, then falls back to prefix + fuzzy matching on 0 rows.
    """
    candidates = extract_candidate_values(user_query)
    if not candidates or not table_columns or connector is None:
        return []

    resolved: List[Dict[str, Any]] = []
    probes_run = 0
    now = time.time()

    for table, cols in table_columns.items():
        for col in cols:
            if _is_sensitive_column(col):
                continue

            cache_key = (str(db_id), table.lower(), col.lower())
            cached_vals: Optional[List[str]] = None
            with _CACHE_LOCK:
                entry = _DB_VALUE_CACHE.get(cache_key)
                if entry and (now - entry[0] <= _CACHE_TTL_SECONDS):
                    cached_vals = entry[1]

            for val in candidates:
                val_lower = val.lower()

                if cached_vals is not None:
                    exact = [v for v in cached_vals if v.lower() == val_lower]
                    if exact:
                        resolved.append({
                            "entity": val,
                            "table": table,
                            "column": col,
                            "matched_value": exact[0],
                            "match_type": "exact",
                        })
                        continue
                    fuzzy = fuzzy_match_value(val, cached_vals)
                    if fuzzy:
                        resolved.append({
                            "entity": val,
                            "table": table,
                            "column": col,
                            "matched_value": fuzzy,
                            "match_type": "fuzzy",
                        })
                    continue

                if probes_run >= max_probes:
                    continue

                fail_key = (str(db_id), table.lower(), col.lower(), val_lower)
                with _CACHE_LOCK:
                    fail_ts = _DB_FAILED_CACHE.get(fail_key)
                    if fail_ts and (now - fail_ts <= _CACHE_TTL_SECONDS):
                        continue

                # 1. Try LIKE probe
                probes_run += 1
                try:
                    sql = _build_like_sql(table, col, f"%{val}%", dialect, limit=25)
                    rows = await connector.execute_query(sql)
                    raw_vals = [str(list(r.values())[0]) for r in (rows or []) if r and list(r.values())[0] is not None]

                    if raw_vals:
                        exact = [v for v in raw_vals if v.lower() == val_lower]
                        matched = exact[0] if exact else raw_vals[0]
                        resolved.append({
                            "entity": val,
                            "table": table,
                            "column": col,
                            "matched_value": matched,
                            "match_type": "exact" if exact else "like",
                        })
                        continue

                    # 2. Fuzzy fallback on 0 rows using 3-char prefix
                    if len(val) >= 3 and probes_run < max_probes:
                        probes_run += 1
                        prefix_sql = _build_like_sql(table, col, f"{val[:3]}%", dialect, limit=50)
                        prefix_rows = await connector.execute_query(prefix_sql)
                        prefix_vals = [
                            str(list(r.values())[0])
                            for r in (prefix_rows or [])
                            if r and list(r.values())[0] is not None
                        ]
                        fuzzy = fuzzy_match_value(val, prefix_vals)
                        if fuzzy:
                            resolved.append({
                                "entity": val,
                                "table": table,
                                "column": col,
                                "matched_value": fuzzy,
                                "match_type": "fuzzy",
                            })
                            continue

                    with _CACHE_LOCK:
                        _DB_FAILED_CACHE[fail_key] = now
                except Exception as exc:
                    logger.debug(f"[VALUE_RESOLVER] Probe failed for {table}.{col}='{val}': {exc}")

    return resolved
