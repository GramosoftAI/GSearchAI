"""Pre-SQL Column-Scoped Value Resolver with Hybrid ILIKE (3-to-max) + pg_trgm + Knowledge Cache.

Architecture:
1. Checks KB-persisted value aliases (ValueAliasStore) first so previously resolved typos/shorthands
   (e.g. 'novmebr' -> 'Nov' in sales.month) resolve immediately without re-prompting.
2. Identifies target columns in the selected/retrieved tables (prioritizing columns mentioned in the
   user query or configured via column aliases, e.g. 'month').
3. Fetches distinct column values using BOTH progressive ILIKE (from full term length down to 3 chars)
   AND pg_trgm similarity (with safe Python trigram + sequence fallback for non-pg_trgm or MySQL/MSSQL DBs),
   plus App DB kb2_entity_values when available.
4. Ranks candidate distinct values by calibrated probability/closeness.
   - Clear single winner -> auto-resolves for SQL generation.
   - Close/confusing candidates -> returns structured disambiguation options to pop up to the user.
"""

import asyncio
import difflib
import logging
import re
import threading
import time
import uuid
from typing import Any, Callable, Awaitable, Dict, List, Optional, Set, Tuple

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .value_alias_store import ValueAliasStore

logger = logging.getLogger(__name__)

_DB_VALUE_CACHE: Dict[Tuple[str, str, str], Tuple[float, List[str]]] = {}
_DB_FAILED_CACHE: Dict[Tuple[str, str, str, str], float] = {}
_DISTINCT_COL_CACHE: Dict[Tuple[str, str, str], Tuple[float, List[str]]] = {}
_PG_TRGM_AVAILABLE: Dict[str, bool] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL_SECONDS = 300.0  # 5 minutes

_SENSITIVE_COL_TOKENS = {
    "password", "passwd", "secret", "token", "hash", "salt",
    "api_key", "private_key", "credit_card", "ssn", "cvv", "auth_token",
}

_NON_VALUE_COLUMN_SUFFIXES = (
    "_id", "_ids", "_pk", "_fk", "_guid", "_uuid",
    "_at", "_on", "_timestamp", "_time",
    "_count", "_cnt", "_num", "_total", "_amount", "_price", "_cost",
    "_rate", "_qty", "_quantity", "_balance", "_budget", "_pct", "_percent",
    "_url", "_path", "_flag",
)

_NON_VALUE_DATA_TYPES = (
    "int", "integer", "bigint", "smallint", "numeric", "decimal", "real",
    "double", "float", "money", "bool", "boolean", "uuid", "json", "jsonb",
    "bytea", "timestamp", "timestamptz", "date", "time", "interval",
)

_STOP_WORDS = {
    "show", "list", "get", "find", "give", "tell", "what", "which", "where",
    "who", "whom", "whose", "when", "why", "how", "many", "much", "total", "count",
    "sum", "avg", "average", "min", "max", "all", "the", "and", "or", "not",
    "for", "with", "from", "into", "about", "that", "this", "these", "those",
    "are", "is", "was", "were", "be", "been", "being", "have", "has", "had",
    "their", "them", "they", "our", "your", "his", "her", "its",
    "records", "record", "data", "table", "tables", "rows", "row", "column", "columns",
    "top", "order", "group", "sort", "limit", "between", "greater", "less", "than",
    "please", "only", "just", "each", "every", "per", "by", "in", "on", "at", "to", "of",
    "sales", "sale", "revenue", "profit", "amount", "value", "values", "report", "summary",
    "details", "detail", "info", "information", "check", "view", "fetch", "display",
    "calculate", "compute", "compare", "breakdown", "number", "numbers",
    "happened", "happen", "happens", "occurred", "occur", "done", "made", "generated",
    "achieved", "recorded", "sold", "branch", "branches", "month", "months", "year", "years",
}


def extract_candidate_values(user_query: str, exclude_tokens: Optional[Set[str]] = None) -> List[str]:
    """Extract candidate entity/filter values from a natural-language query."""
    if not user_query or not user_query.strip():
        return []

    excluded = {t.lower().strip() for t in (exclude_tokens or set()) if t and t.strip()}
    candidates: List[str] = []

    # 1. Quoted strings first
    for q in re.findall(r"['\"]([^'\"]{2,60})['\"]", user_query):
        val = q.strip()
        if val and val.lower() not in excluded and val not in candidates:
            candidates.append(val)

    # 2. Individual tokens (alphanumeric, hyphens, underscores) >= 3 chars
    tokens = re.findall(r"\b[A-Za-z0-9][A-Za-z0-9_-]{2,50}\b", user_query)
    filtered_tokens: List[str] = []
    for tok in tokens:
        t_low = tok.lower()
        if t_low in _STOP_WORDS or t_low in excluded:
            continue
        if tok.isdigit():
            continue
        filtered_tokens.append(tok)
        if tok not in candidates:
            candidates.append(tok)

    # 3. Adjacent 2-word phrases from non-excluded tokens (e.g. "red wine", "nov 2025")
    raw_words = re.findall(r"\b[A-Za-z0-9][A-Za-z0-9_-]{1,50}\b", user_query)
    for i in range(len(raw_words) - 1):
        w1, w2 = raw_words[i], raw_words[i + 1]
        if w1.lower() in _STOP_WORDS or w1.lower() in excluded:
            continue
        if w2.lower() in _STOP_WORDS or w2.lower() in excluded:
            continue
        if w1.isdigit() and w2.isdigit():
            continue
        phrase = f"{w1} {w2}"
        if phrase not in candidates:
            candidates.append(phrase)

    return candidates[:10]


def _trigrams(s: str) -> Set[str]:
    """Generate PostgreSQL pg_trgm-compatible padded 3-grams for a normalized string."""
    clean = re.sub(r"\s+", " ", (s or "").strip().lower())
    if not clean:
        return set()
    padded = f"  {clean} "
    if len(padded) < 3:
        return {padded}
    return {padded[i : i + 3] for i in range(len(padded) - 2)}


def trigram_similarity(a: str, b: str) -> float:
    """Compute pg_trgm-equivalent Jaccard similarity between two strings (0.0 - 1.0)."""
    ta = _trigrams(a)
    tb = _trigrams(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def longest_common_prefix_len(a: str, b: str) -> int:
    a_low = (a or "").lower()
    b_low = (b or "").lower()
    n = min(len(a_low), len(b_low))
    i = 0
    while i < n and a_low[i] == b_low[i]:
        i += 1
    return i


def score_candidate_value(query_term: str, db_value: str, db_trgm_sim: Optional[float] = None) -> Dict[str, Any]:
    """
    Score how closely a distinct DB value matches the user's query term using BOTH:
    - 3-to-max prefix / ILIKE containment matching (handles abbreviations like 'nov' -> 'Nov' / 'November')
    - Trigram (pg_trgm) + edit sequence similarity (handles typos like 'novmebr' -> 'Nov' / 'November')

    Returns dict with probability (0.0 - 1.0), match_type, and component scores.
    """
    q_low = " ".join((query_term or "").strip().lower().split())
    v_raw = str(db_value or "").strip()
    v_low = " ".join(v_raw.lower().split())

    if not q_low or not v_low:
        return {"value": v_raw, "probability": 0.0, "match_type": "none", "prefix_len": 0, "trigram": 0.0}

    # Exact case-insensitive match
    if q_low == v_low:
        return {"value": v_raw, "probability": 1.0, "match_type": "exact", "prefix_len": len(q_low), "trigram": 1.0}

    # Numeric/code mismatch guard: e.g. '2027-28' vs '2027-11' (both numeric codes with different numbers)
    if re.fullmatch(r"[\d\-_/]+", q_low) and re.fullmatch(r"[\d\-_/]+", v_low):
        return {"value": v_raw, "probability": 0.0, "match_type": "none", "prefix_len": 0, "trigram": 0.0}

    # Tokenize multi-word DB values (e.g. "Nov 2025", "November 2026")
    v_tokens = re.split(r"[\s_\-/]+", v_low)
    v_head = v_tokens[0] if v_tokens else v_low
    has_extra_tokens = len(v_tokens) > 1 and len(q_low.split()) == 1

    # 1. Trigram score (use max of PostgreSQL pg_trgm and Python trigram on full & head token)
    py_trgm_full = trigram_similarity(q_low, v_low)
    py_trgm_head = trigram_similarity(q_low, v_head) if has_extra_tokens else py_trgm_full
    trgm_best = max(py_trgm_full, py_trgm_head * 0.92, float(db_trgm_sim or 0.0))

    # 2. Sequence / edit similarity (handles transpositions like 'novmebr' vs 'november')
    seq_full = difflib.SequenceMatcher(None, q_low, v_low).ratio()
    seq_head = difflib.SequenceMatcher(None, q_low, v_head).ratio() if has_extra_tokens else seq_full
    seq_best = max(seq_full, seq_head * 0.92)

    # 3. Starting 3-to-max prefix & ILIKE containment score
    lcp_full = longest_common_prefix_len(q_low, v_low)
    lcp_head = longest_common_prefix_len(q_low, v_head)
    lcp = max(lcp_full, lcp_head)

    prefix_score = 0.0
    is_ilike_hit = False

    if len(q_low) >= 3:
        if v_low.startswith(q_low):
            # User typed prefix of DB value (e.g. 'nov' -> 'november' or 'nov 2025')
            is_ilike_hit = True
            prefix_score = 0.78 if has_extra_tokens else 0.88
        elif len(v_head) >= 3 and q_low.startswith(v_head):
            # DB stores short code/abbreviation (e.g. 'Nov' or 'Nov 2025') starting user's word ('novmebr')
            is_ilike_hit = True
            prefix_score = 0.74 if has_extra_tokens else 0.86
        elif q_low in v_low:
            is_ilike_hit = True
            prefix_score = 0.75 if has_extra_tokens else 0.82
        elif lcp >= 3:
            # Shared >= 3 char prefix (e.g. 'novmebr' & 'november' share 'nov')
            is_ilike_hit = True
            prefix_score = min(0.80, 0.50 + 0.30 * (lcp / max(len(q_low), len(v_head))))
        elif q_low[:3] in v_low:
            is_ilike_hit = True
            prefix_score = 0.45

    # Combine signals into a calibrated probability
    blended = 0.38 * prefix_score + 0.34 * seq_best + 0.28 * trgm_best

    # Boost clear prefix+typo combinations (e.g. 'novmebr' -> 'November' or 'Nov')
    if is_ilike_hit and seq_best >= 0.72 and lcp >= 3:
        blended = max(blended, 0.83 if not has_extra_tokens else 0.75)
    elif is_ilike_hit and (v_head == q_low[: len(v_head)] and len(v_head) >= 3):
        blended = max(blended, 0.84 if not has_extra_tokens else 0.74)
    elif is_ilike_hit and v_low.startswith(q_low) and len(q_low) >= 3:
        blended = max(blended, 0.84 if not has_extra_tokens else 0.76)
    elif trgm_best >= 0.50 or seq_best >= 0.75:
        # Pure fuzzy typo even in first 3 chars (e.g. 'nvoember' -> 'November')
        blended = max(blended, 0.55 * seq_best + 0.45 * trgm_best)

    # Slight penalty if DB value has extra unmatched words when query is a single word
    if has_extra_tokens and len(q_low.split()) == 1:
        blended = min(blended, 0.79)

    prob = round(min(0.99, max(0.0, blended)), 4)

    if is_ilike_hit and trgm_best >= 0.35:
        match_type = "hybrid"
    elif is_ilike_hit:
        match_type = "prefix_ilike"
    else:
        match_type = "trigram"

    return {
        "value": v_raw,
        "probability": prob,
        "match_type": match_type,
        "prefix_len": lcp,
        "trigram": round(trgm_best, 4),
        "sequence": round(seq_best, 4),
    }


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
    col_lower = (col_name or "").lower()
    return any(tok in col_lower for tok in _SENSITIVE_COL_TOKENS)


def _is_candidate_value_column(col_name: str, data_type: Optional[str] = None) -> bool:
    c_low = (col_name or "").strip().lower()
    if not c_low or _is_sensitive_column(c_low):
        return False
    if c_low == "id" or c_low.endswith(_NON_VALUE_COLUMN_SUFFIXES):
        return False
    if c_low.startswith(("is_", "has_")):
        return False
    if data_type:
        dt_low = data_type.lower().strip()
        if any(ndt in dt_low for ndt in _NON_VALUE_DATA_TYPES):
            return False
    return True


def select_candidate_columns_for_query(
    user_query: str,
    table_columns: Dict[str, List[str]],
    column_aliases: Optional[Dict[str, Dict[str, List[str]]]] = None,
    column_types: Optional[Dict[str, Dict[str, str]]] = None,
) -> Tuple[List[Tuple[str, str, int]], Set[str]]:
    """
    Identify candidate (table, column, priority) tuples to probe for distinct filter values.

    Priority 1: Columns explicitly mentioned in user_query (directly or via column aliases),
                e.g. 'month' in 'what is novmebr month sales'.
    Priority 2: Other non-sensitive text/categorical columns on the selected tables (used only
                if no explicit column was mentioned).

    Also returns `matched_column_tokens` so column names themselves are excluded from
    candidate filter value extraction.
    """
    q_low = (user_query or "").lower()
    q_words = set(re.findall(r"\b[a-zA-Z0-9_]+\b", q_low))

    explicit_cols: List[Tuple[str, str, int]] = []
    fallback_cols: List[Tuple[str, str, int]] = []
    matched_tokens: Set[str] = set()

    for table, cols in (table_columns or {}).items():
        t_aliases = (column_aliases or {}).get(table, {})
        t_types = (column_types or {}).get(table, {})

        for col in cols or []:
            c_low = (col or "").strip().lower()
            c_type = t_types.get(col) or t_types.get(c_low)
            if not _is_candidate_value_column(col, data_type=c_type):
                continue

            matched = False
            if c_low in q_words or (len(c_low) >= 4 and c_low in q_low):
                matched = True
                matched_tokens.add(c_low)
                for p in c_low.split("_"):
                    if len(p) >= 3:
                        matched_tokens.add(p)
            else:
                # Check split column tokens (e.g. 'sales_month' matches 'month')
                parts = [p for p in c_low.split("_") if len(p) >= 3]
                if any(p in q_words for p in parts):
                    matched = True
                    for p in parts:
                        if p in q_words:
                            matched_tokens.add(p)

            # Check user-defined column aliases
            for alias in t_aliases.get(col, []) or []:
                a_low = str(alias).strip().lower()
                if not a_low:
                    continue
                if (" " in a_low and a_low in q_low) or (a_low in q_words):
                    matched = True
                    matched_tokens.add(a_low)
                    for p in a_low.split():
                        matched_tokens.add(p)

            if matched:
                explicit_cols.append((table, col, 1))
            else:
                fallback_cols.append((table, col, 2))

    # Include table name tokens as excluded so table names aren't treated as filter values
    for t_name in (table_columns or {}).keys():
        t_low = t_name.split(".")[-1].strip().lower()
        matched_tokens.add(t_low)
        for p in t_low.split("_"):
            if len(p) >= 3:
                matched_tokens.add(p)

    if explicit_cols:
        def _col_rank(item: Tuple[str, str, int]) -> Tuple[int, int, str]:
            _, c_name, _ = item
            c_low = c_name.lower()
            exact_hit = 0 if c_low in q_words else 1
            label_hit = 0 if (c_low.endswith(("_name", "_title", "_label", "_code")) or c_low in ("month", "year_month", "status", "stage", "category")) else 1
            return (exact_hit, label_hit, c_low)
        explicit_cols.sort(key=_col_rank)
        return explicit_cols, matched_tokens
    return fallback_cols[:12], matched_tokens


def _quote_ident(ident: str, dialect: str) -> str:
    clean = str(ident or "").replace('"', "").replace("`", "").replace("[", "").replace("]", "")
    d = (dialect or "").lower()
    if "sqlserver" in d or "mssql" in d or "tsql" in d:
        return f"[{clean}]"
    if "mysql" in d or "mariadb" in d:
        return f"`{clean}`"
    return f'"{clean}"'


def _quote_table(table: str, dialect: str) -> str:
    parts = [p for p in str(table or "").split(".") if p.strip()]
    return ".".join(_quote_ident(p, dialect) for p in parts)


def _build_like_sql(table: str, column: str, pattern: str, dialect: str, limit: int = 25) -> str:
    safe_pat = pattern.replace("'", "''")
    d = (dialect or "").lower()
    q_tbl = _quote_table(table, dialect)
    q_col = _quote_ident(column, dialect)
    if "sqlserver" in d or "mssql" in d or "tsql" in d:
        return (
            f"SELECT DISTINCT TOP {limit} CAST({q_col} AS NVARCHAR(255)) AS val "
            f"FROM {q_tbl} "
            f"WHERE {q_col} IS NOT NULL "
            f"AND LOWER(CAST({q_col} AS NVARCHAR(255))) LIKE LOWER('{safe_pat}')"
        )
    if "postgres" in d:
        return (
            f"SELECT DISTINCT CAST({q_col} AS TEXT) AS val "
            f"FROM {q_tbl} "
            f"WHERE {q_col} IS NOT NULL "
            f"AND CAST({q_col} AS TEXT) ILIKE '{safe_pat}' "
            f"LIMIT {limit}"
        )
    # MariaDB / MySQL
    return (
        f"SELECT DISTINCT CAST({q_col} AS CHAR(255)) AS val "
        f"FROM {q_tbl} "
        f"WHERE {q_col} IS NOT NULL "
        f"AND LOWER(CAST({q_col} AS CHAR(255))) LIKE LOWER('{safe_pat}') "
        f"LIMIT {limit}"
    )


def _build_prefix_patterns_3_to_max(term: str, max_prefix_len: int = 12) -> List[str]:
    """Generate ILIKE patterns from max(term_len) down to 3 characters, plus 3-char substring."""
    clean = (term or "").strip()
    if len(clean) < 3:
        return [f"%{clean}%"] if clean else []

    patterns: List[str] = []
    upper_len = min(len(clean), max_prefix_len)
    for k in range(upper_len, 2, -1):
        pat = f"{clean[:k]}%"
        if pat not in patterns:
            patterns.append(pat)
    sub_pat = f"%{clean[:3]}%"
    if sub_pat not in patterns:
        patterns.append(sub_pat)
    return patterns


async def _fetch_distinct_values_hybrid(
    db_id: str,
    table: str,
    column: str,
    terms: List[str],
    dialect: str,
    query_fn: Optional[Callable[[str], Awaitable[List[Dict[str, Any]]]]] = None,
    app_session: Optional[AsyncSession] = None,
    kb_id: Optional[uuid.UUID | str] = None,
    tenant_id: Optional[uuid.UUID | str] = None,
) -> Tuple[List[str], Dict[str, float]]:
    """
    Collect distinct column values using:
    1. In-memory distinct-value cache (when full distinct list was previously fetched)
    2. App DB kb2_entity_values (pg_trgm + ILIKE) if indexed
    3. Target DB progressive ILIKE (3-to-max) + pg_trgm similarity (when Postgres pg_trgm is available)
    4. Bounded SELECT DISTINCT fallback (LIMIT 500) so typos in first 3 chars are still resolved in Python.

    Returns (distinct_values, db_trigram_scores_by_lower_val).
    """
    cache_key = (str(db_id), table.split(".")[-1].lower(), column.lower())
    now = time.time()
    db_trgm_scores: Dict[str, float] = {}
    collected: Dict[str, str] = {}

    def _add_val(v: Any, trgm_sim: Optional[float] = None) -> None:
        if v is None:
            return
        s = str(v).strip()
        if not s:
            return
        low = s.lower()
        if low not in collected:
            collected[low] = s
        if trgm_sim is not None:
            db_trgm_scores[low] = max(db_trgm_scores.get(low, 0.0), float(trgm_sim))

    # 1. Check cached full distinct set
    with _CACHE_LOCK:
        cached_entry = _DISTINCT_COL_CACHE.get(cache_key)
        if cached_entry and (now - cached_entry[0] <= _CACHE_TTL_SECONDS):
            for v in cached_entry[1]:
                _add_val(v)
            return list(collected.values()), db_trgm_scores

    # 2. Check App DB kb2_entity_values (PostgreSQL pg_trgm + ILIKE) if available
    if app_session is not None and kb_id is not None:
        try:
            t_norm = table.split(".")[-1].strip().lower()
            kb_uuid = uuid.UUID(str(kb_id))
            for term in terms[:3]:
                clean_t = term.strip().lower()
                if len(clean_t) < 2:
                    continue
                patterns = _build_prefix_patterns_3_to_max(clean_t)
                app_sql = text(
                    """
                    SELECT raw_value, similarity(normalized_value, :q) AS sim
                    FROM kb2_entity_values
                    WHERE db_knowledgebase_id = :kb_id
                      AND LOWER(SPLIT_PART(table_name, '.', array_length(string_to_array(table_name, '.'), 1))) = :tbl
                      AND LOWER(column_name) = :col
                      AND (normalized_value ILIKE ANY(:pats) OR similarity(normalized_value, :q) >= 0.22)
                    ORDER BY sim DESC
                    LIMIT 50;
                    """
                )
                res = await app_session.execute(
                    app_sql,
                    {"kb_id": kb_uuid, "tbl": t_norm, "col": column.lower(), "q": clean_t, "pats": patterns},
                )
                for row in res.fetchall():
                    _add_val(row[0], trgm_sim=float(row[1]) if row[1] is not None else None)
        except Exception as app_exc:
            logger.debug(f"[VALUE_RESOLVER] App DB kb2_entity_values probe skipped: {app_exc}")

    if query_fn is None:
        return list(collected.values()), db_trgm_scores

    d = (dialect or "postgres").lower()
    q_tbl = _quote_table(table, d)
    q_col = _quote_ident(column, d)

    # 3. Target DB progressive ILIKE (3-to-max) + pg_trgm
    # Keep per-term budget so later terms (like 'eroe') ALWAYS retain their 3-char prefix & substring patterns
    all_patterns: List[str] = []
    for term in terms[:6]:
        t_pats = _build_prefix_patterns_3_to_max(term)
        # Always keep full prefix, 3-char prefix, and %3-char% substring, plus intermediate prefixes
        compact = []
        if t_pats:
            compact.append(t_pats[0])  # max length prefix
        for p in t_pats[1:]:
            if p.startswith("%") or len(p) <= 5:
                compact.append(p)
        if len(compact) < 4:
            for p in t_pats:
                if p not in compact:
                    compact.append(p)
                if len(compact) >= 4:
                    break
        for p in compact:
            if p not in all_patterns:
                all_patterns.append(p)

    all_patterns = all_patterns[:28]

    if "postgres" in d and terms:
        primary_q = terms[0].strip().lower().replace("'", "''")
        like_clauses = " OR ".join(
            f"CAST({q_col} AS TEXT) ILIKE '{pat.replace(chr(39), chr(39)*2)}'"
            for pat in all_patterns
        )
        where_like = f"({like_clauses})" if like_clauses else "TRUE"

        # Check once per db_id whether pg_trgm is installed on the target PostgreSQL DB
        with _CACHE_LOCK:
            has_pg_trgm = _PG_TRGM_AVAILABLE.get(str(db_id))
        if has_pg_trgm is None:
            try:
                ext_rows = await query_fn(
                    "SELECT EXISTS(SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') AS has_trgm"
                )
                first_ext = ext_rows[0] if ext_rows else {}
                val_ext = first_ext.get("has_trgm") if isinstance(first_ext, dict) else (first_ext[0] if first_ext else False)
                has_pg_trgm = bool(val_ext)
            except Exception:
                has_pg_trgm = False
            with _CACHE_LOCK:
                _PG_TRGM_AVAILABLE[str(db_id)] = has_pg_trgm

        # Try combined ILIKE + pg_trgm similarity when pg_trgm is installed
        trgm_ok = False
        if has_pg_trgm:
            pg_trgm_sql = (
                f"SELECT DISTINCT CAST({q_col} AS TEXT) AS val, "
                f"similarity(LOWER(CAST({q_col} AS TEXT)), '{primary_q}') AS sim "
                f"FROM {q_tbl} "
                f"WHERE {q_col} IS NOT NULL "
                f"AND ({where_like} OR similarity(LOWER(CAST({q_col} AS TEXT)), '{primary_q}') >= 0.20) "
                f"ORDER BY sim DESC "
                f"LIMIT 80"
            )
            try:
                rows = await query_fn(pg_trgm_sql)
                trgm_ok = True
                for r in rows or []:
                    if isinstance(r, dict):
                        _add_val(r.get("val") or next(iter(r.values()), None), trgm_sim=r.get("sim"))
            except Exception as trgm_err:
                with _CACHE_LOCK:
                    _PG_TRGM_AVAILABLE[str(db_id)] = False
                logger.debug(f"[VALUE_RESOLVER] pg_trgm unavailable on target DB ({trgm_err}); falling back to ILIKE + DISTINCT")

        if not trgm_ok and all_patterns:
            ilike_sql = (
                f"SELECT DISTINCT CAST({q_col} AS TEXT) AS val "
                f"FROM {q_tbl} "
                f"WHERE {q_col} IS NOT NULL AND {where_like} "
                f"LIMIT 80"
            )
            try:
                rows = await query_fn(ilike_sql)
                for r in rows or []:
                    val = r.get("val") if isinstance(r, dict) else (r[0] if r else None)
                    _add_val(val)
            except Exception as ilike_err:
                logger.debug(f"[VALUE_RESOLVER] ILIKE probe failed for {table}.{column}: {ilike_err}")
    elif all_patterns:
        # MySQL / MariaDB / SQL Server: progressive 3-to-max LIKE probe
        if "sqlserver" in d or "mssql" in d or "tsql" in d:
            like_clauses = " OR ".join(
                f"LOWER(CAST({q_col} AS NVARCHAR(255))) LIKE LOWER('{pat.replace(chr(39), chr(39)*2)}')"
                for pat in all_patterns
            )
            sql = (
                f"SELECT DISTINCT TOP 80 CAST({q_col} AS NVARCHAR(255)) AS val "
                f"FROM {q_tbl} WHERE {q_col} IS NOT NULL AND ({like_clauses})"
            )
        else:
            like_clauses = " OR ".join(
                f"LOWER(CAST({q_col} AS CHAR(255))) LIKE LOWER('{pat.replace(chr(39), chr(39)*2)}')"
                for pat in all_patterns
            )
            sql = (
                f"SELECT DISTINCT CAST({q_col} AS CHAR(255)) AS val "
                f"FROM {q_tbl} WHERE {q_col} IS NOT NULL AND ({like_clauses}) LIMIT 80"
            )
        try:
            rows = await query_fn(sql)
            for r in rows or []:
                val = r.get("val") if isinstance(r, dict) else (r[0] if r else None)
                _add_val(val)
        except Exception as like_err:
            logger.debug(f"[VALUE_RESOLVER] LIKE probe failed for {table}.{column}: {like_err}")

    # 4. Bounded SELECT DISTINCT fallback (catches typos in first 3 chars or low-cardinality columns)
    if len(collected) < 2:
        if "sqlserver" in d or "mssql" in d or "tsql" in d:
            dist_sql = f"SELECT DISTINCT TOP 500 CAST({q_col} AS NVARCHAR(255)) AS val FROM {q_tbl} WHERE {q_col} IS NOT NULL"
        elif "postgres" in d:
            dist_sql = f"SELECT DISTINCT CAST({q_col} AS TEXT) AS val FROM {q_tbl} WHERE {q_col} IS NOT NULL LIMIT 500"
        else:
            dist_sql = f"SELECT DISTINCT CAST({q_col} AS CHAR(255)) AS val FROM {q_tbl} WHERE {q_col} IS NOT NULL LIMIT 500"
        try:
            dist_rows = await query_fn(dist_sql)
            all_dist: List[str] = []
            for r in dist_rows or []:
                val = r.get("val") if isinstance(r, dict) else (r[0] if r else None)
                if val is not None and str(val).strip():
                    s_val = str(val).strip()
                    all_dist.append(s_val)
                    _add_val(s_val)
            # If full distinct set fit under 500 rows, cache it for subsequent queries
            if 0 < len(all_dist) < 500:
                with _CACHE_LOCK:
                    _DISTINCT_COL_CACHE[cache_key] = (now, all_dist)
        except Exception as dist_err:
            logger.debug(f"[VALUE_RESOLVER] Bounded DISTINCT failed for {table}.{column}: {dist_err}")

    return list(collected.values()), db_trgm_scores


async def resolve_column_values_with_disambiguation(
    kb_id: uuid.UUID | str,
    user_query: str,
    table_columns: Dict[str, List[str]],
    dialect: str = "postgres",
    query_fn: Optional[Callable[[str], Awaitable[List[Dict[str, Any]]]]] = None,
    app_session: Optional[AsyncSession] = None,
    tenant_id: Optional[uuid.UUID | str] = None,
    column_aliases: Optional[Dict[str, Dict[str, List[str]]]] = None,
    column_types: Optional[Dict[str, Dict[str, str]]] = None,
    pre_resolved_entities: Optional[List[Dict[str, Any]]] = None,
    max_columns: int = 12,
) -> Dict[str, Any]:
    """
    Resolve user filter words against distinct column values of selected/retrieved tables.

    Flow:
    1. Check ValueAliasStore (learned KB knowledge + in-memory cache) first.
    2. Select candidate columns (prioritizing explicitly mentioned columns like 'month').
    3. Fetch distinct column values using progressive ILIKE (3-to-max) + pg_trgm / trigram fallback.
    4. Score & rank candidates:
       - Clear winner -> auto-resolved into `resolved_values`.
       - Confusing / close candidates -> returned in `disambiguation` so UI can prompt user.
    """
    result: Dict[str, Any] = {
        "resolved_values": [],
        "disambiguation": None,
        "notices": [],
    }
    if not user_query or not table_columns:
        return result

    # Track already-resolved column values passed back from user disambiguation
    already_resolved_keys: Set[Tuple[str, str, str]] = set()
    for ent in pre_resolved_entities or []:
        if not isinstance(ent, dict):
            continue
        ent_tbl = str(ent.get("table") or "").split(".")[-1].strip().lower()
        ent_col = str(ent.get("column") or "").strip().lower()
        ent_term = str(ent.get("original_term") or ent.get("user_term") or "").strip().lower()
        ent_val = ent.get("value") or ent.get("matched_value")
        if ent_tbl and ent_col and ent_val:
            if ent_term:
                already_resolved_keys.add((ent_tbl, ent_col, ent_term))
            already_resolved_keys.add((ent_tbl, ent_col, str(ent_val).strip().lower()))

    candidate_cols, excluded_tokens = select_candidate_columns_for_query(
        user_query=user_query,
        table_columns=table_columns,
        column_aliases=column_aliases,
        column_types=column_types,
    )
    if not candidate_cols:
        return result

    candidate_terms = extract_candidate_values(user_query, exclude_tokens=excluded_tokens)
    if not candidate_terms:
        return result

    logger.info(
        f"[VALUE_RESOLVER] Probing columns={[(t, c, p) for t, c, p in candidate_cols[:max_columns]]} "
        f"| terms={candidate_terms}"
    )

    best_disambig: Optional[Dict[str, Any]] = None
    resolved_terms: Set[str] = set()

    for table, column, col_priority in candidate_cols[:max_columns]:
        t_norm = table.split(".")[-1].strip().lower()
        c_norm = column.strip().lower()

        # Skip terms already resolved by user in this turn (or already cleanly resolved on a higher-priority column)
        pending_terms = [
            t for t in candidate_terms
            if (t_norm, c_norm, t.lower()) not in already_resolved_keys
            and (col_priority == 1 or t.lower() not in resolved_terms)
        ]
        if not pending_terms:
            continue

        # 1. Check KB ValueAliasStore (learned cache) for each term
        unresolved_terms: List[str] = []
        for term in pending_terms:
            learned = await ValueAliasStore.lookup_learned_values(
                session=app_session,
                kb_id=kb_id,
                tenant_id=tenant_id,
                table_name=table,
                column_name=column,
                user_term=term,
            )
            if len(learned) == 1:
                resolved_val = learned[0]["resolved_value"]
                resolved_terms.add(term.lower())
                result["resolved_values"].append({
                    "type": "column_value",
                    "table": table,
                    "column": column,
                    "original_term": term,
                    "value": resolved_val,
                    "matched_value": resolved_val,
                    "probability": 1.0,
                    "match_type": "knowledge_cache",
                    "source": "kb_value_aliases",
                })
                result["notices"].append(
                    f"Resolved '{term}' -> '{resolved_val}' in {table}.{column} (from KB cache)"
                )
            elif len(learned) > 1 and col_priority == 1 and best_disambig is None:
                # Multiple learned targets exist for this term on an explicit column -> ask user
                opts = [
                    {
                        "id": f"{table}.{column}:{entry['resolved_value']}",
                        "label": f"{entry['resolved_value']} ({table}.{column} · previously used {entry.get('hit_count', 1)}x)",
                        "value": entry["resolved_value"],
                        "name": entry["resolved_value"],
                        "table": table,
                        "column": column,
                        "original_term": term,
                        "probability": 0.95,
                        "match_type": "knowledge_cache",
                    }
                    for entry in learned[:8]
                ]
                best_disambig = {
                    "message": f"Multiple values match '{term}' in {table}.{column}. Which one did you mean?",
                    "original_term": term,
                    "table": table,
                    "column": column,
                    "options": opts,
                }
            else:
                unresolved_terms.append(term)

        if not unresolved_terms:
            continue

        # 2. Fetch distinct values using hybrid ILIKE (3-to-max) + pg_trgm
        distinct_vals, db_trgm_scores = await _fetch_distinct_values_hybrid(
            db_id=str(kb_id),
            table=table,
            column=column,
            terms=unresolved_terms,
            dialect=dialect,
            query_fn=query_fn,
            app_session=app_session,
            kb_id=kb_id,
            tenant_id=tenant_id,
        )
        if not distinct_vals:
            continue

        # 3. Score each candidate term against the column's distinct values
        for term in unresolved_terms:
            scored: List[Dict[str, Any]] = []
            for v in distinct_vals:
                db_sim = db_trgm_scores.get(v.lower())
                s = score_candidate_value(term, v, db_trgm_sim=db_sim)
                if s["probability"] >= 0.42:
                    scored.append(s)

            if not scored:
                continue

            scored.sort(key=lambda x: (x["probability"], x["prefix_len"], x["trigram"]), reverse=True)
            top = scored[0]
            second = scored[1] if len(scored) > 1 else None

            # Exact match -> auto-resolve cleanly
            if top["probability"] >= 0.999:
                resolved_terms.add(term.lower())
                result["resolved_values"].append({
                    "type": "column_value",
                    "table": table,
                    "column": column,
                    "original_term": term,
                    "value": top["value"],
                    "matched_value": top["value"],
                    "probability": 1.0,
                    "match_type": "exact",
                    "source": "distinct_probe",
                })
                continue

            # Clear non-ambiguous winner
            gap = top["probability"] - (second["probability"] if second else 0.0)
            is_clear_winner = (
                top["probability"] >= 0.80
                and (second is None or gap >= 0.12)
            )
            if is_clear_winner:
                resolved_terms.add(term.lower())
                result["resolved_values"].append({
                    "type": "column_value",
                    "table": table,
                    "column": column,
                    "original_term": term,
                    "value": top["value"],
                    "matched_value": top["value"],
                    "probability": top["probability"],
                    "match_type": top["match_type"],
                    "source": "distinct_probe",
                })
                result["notices"].append(
                    f"Matched '{term}' -> '{top['value']}' in {table}.{column} ({round(top['probability'] * 100)}%)"
                )
                continue

            # Confusing / close candidates OR moderate fuzzy confidence on explicit/plausible column -> pop up to user
            plausible = [c for c in scored if c["probability"] >= 0.45][:8]
            if len(plausible) >= 2 or (col_priority == 1 and len(plausible) >= 1 and top["probability"] >= 0.50):
                if best_disambig is None:
                    opts = [
                        {
                            "id": f"{table}.{column}:{c['value']}",
                            "label": f"{c['value']} ({table}.{column} · {round(c['probability'] * 100)}% match)",
                            "value": c["value"],
                            "name": c["value"],
                            "table": table,
                            "column": column,
                            "original_term": term,
                            "probability": c["probability"],
                            "match_type": c["match_type"],
                        }
                        for c in plausible
                    ]
                    best_disambig = {
                        "message": (
                            f"Found close matching values for '{term}' in `{table}.{column}`. "
                            f"Which value did you mean?"
                        ),
                        "original_term": term,
                        "table": table,
                        "column": column,
                        "options": opts,
                    }

    if best_disambig and not result["resolved_values"]:
        result["disambiguation"] = best_disambig
    elif best_disambig:
        # Even if another column resolved, still ask user for the genuinely ambiguous explicit term
        result["disambiguation"] = best_disambig

    return result


async def resolve_values_for_tables(
    db_id: str,
    user_query: str,
    table_columns: Dict[str, List[str]],
    connector: Any,
    dialect: str = "postgresql",
    max_probes: int = 6,
) -> List[Dict[str, Any]]:
    """Backward-compatible wrapper probing candidate (table, column) pairs for values in user_query."""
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
