"""Question-Time Steps 1-3 & Cases to Plan For: Hybrid Column & Metric Resolution

1. Extract business terms from the question.
2. Search the column & metric index two ways:
   - By meaning (pgvector cosine similarity)
   - By keyword (PostgreSQL tsvector FTS + pg_trgm similarity + exact/synonym match)
   and merge the results (RRF + calibrated score 0.0 - 1.0).
3. Keep the top 10 to 15 columns and their tables, plus any matching metric definitions
   and approved joins.
4. Handle edge cases:
   - Same column name in several tables (`created_date` in claims, policies, payments):
     boosts columns belonging to tables already selected/mentioned for the question.
   - Term with no column: if nothing scores above threshold, return `no_matching_data=True`
     so the user is told the data isn't available instead of letting the LLM guess.
   - Two equally good matches: if top-2 columns for a business term are nearly tied,
     surface `ambiguous_term` so the user is asked once and their choice is saved as a synonym.
"""

import difflib
import logging
import math
import re
import time
import uuid

try:
    import numpy as np
except Exception:
    np = None  # type: ignore[assignment]
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from sqlalchemy import select, update, func, and_, or_, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.embeddings import EmbeddingGenerator
from ..models.column_alias import KBColumnAlias
from ..models.semantic_catalog import KBSemanticMetric, KBUnmatchedTerm
from ..models.user_mapping import KBUserMapping
from .indexer import ColumnCatalogIndexer

logger = logging.getLogger(__name__)

MIN_COLUMN_MATCH_THRESHOLD = 0.28
AMBIGUOUS_SCORE_FLOOR = 0.65
AMBIGUOUS_TIE_MARGIN = 0.08
RRF_K = 60

_STOP_WORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "could",
    "should", "may", "might", "can", "of", "in", "to", "for", "with", "on",
    "at", "from", "by", "about", "as", "into", "like", "through", "after",
    "over", "between", "out", "against", "during", "without", "before", "under",
    "around", "among", "and", "or", "but", "if", "while", "what", "which",
    "who", "whom", "whose", "where", "when", "why", "how", "all", "any",
    "each", "every", "both", "few", "more", "most", "other", "some", "such",
    "no", "nor", "not", "only", "own", "same", "so", "than", "too", "very",
    "show", "me", "my", "list", "get", "find", "give", "tell", "fetch",
    "display", "select", "query", "many", "much", "count", "number", "total",
    "sum", "average", "avg", "min", "max", "minimum", "maximum", "top",
    "bottom", "first", "last", "recent", "latest", "newest", "oldest",
    "today", "yesterday", "tomorrow", "week", "month", "year", "quarter",
    "day", "days", "weeks", "months", "years", "this", "that", "these",
    "those", "there", "here", "please", "records", "rows", "data", "table",
    "tables", "column", "columns", "details", "info", "information",
    "having", "group", "grouped", "order", "ordered", "sort", "sorted", "limit", "desc", "asc",
    "equal", "equals", "greater", "less", "above", "below", "between",
    "exist", "exists", "existing", "way", "anything", "something",
}


@dataclass
class ColumnMatch:
    table_name: str
    column_name: str
    business_name: Optional[str] = None
    description: Optional[str] = None
    synonyms: List[str] = field(default_factory=list)
    data_type: Optional[str] = None
    sample_values: List[Any] = field(default_factory=list)
    status: str = "needs_review"
    score: float = 0.0
    match_pct: int = 0
    vector_score: float = 0.0
    keyword_score: float = 0.0
    match_reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "table_name": self.table_name,
            "column_name": self.column_name,
            "business_name": self.business_name,
            "description": self.description,
            "synonyms": self.synonyms,
            "data_type": self.data_type,
            "sample_values": self.sample_values,
            "status": self.status,
            "score": round(self.score, 4),
            "match_pct": self.match_pct,
            "vector_score": round(self.vector_score, 4),
            "keyword_score": round(self.keyword_score, 4),
            "match_reasons": self.match_reasons,
        }


@dataclass
class MetricMatch:
    id: str
    name: str
    description: Optional[str]
    formula_sql: str
    table_name: Optional[str]
    depends_on_columns: List[str]
    filter_condition: Optional[str]
    synonyms: List[str]
    unit: Optional[str]
    status: str
    score: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "formula_sql": self.formula_sql,
            "table_name": self.table_name,
            "depends_on_columns": self.depends_on_columns,
            "filter_condition": self.filter_condition,
            "synonyms": self.synonyms,
            "unit": self.unit,
            "status": self.status,
            "score": round(self.score, 4),
        }


@dataclass
class ColumnResolutionOutcome:
    extracted_terms: List[str] = field(default_factory=list)
    shortlist_columns: List[ColumnMatch] = field(default_factory=list)
    shortlist_tables: List[str] = field(default_factory=list)
    matching_metrics: List[MetricMatch] = field(default_factory=list)
    approved_joins: List[Dict[str, Any]] = field(default_factory=list)
    ambiguous_term: Optional[Dict[str, Any]] = None
    unmatched_terms: List[str] = field(default_factory=list)
    no_matching_data: bool = False
    no_matching_reason: Optional[str] = None
    has_catalog: bool = False


def extract_business_terms(
    question: str,
    ignored_terms: Optional[Set[str]] = None,
) -> List[str]:
    """
    Question-time Step 1: Extract business terms and multi-word noun/attribute phrases
    from the user's natural language question.
    """
    if not question or not question.strip():
        return []

    ignored = {t.strip().lower() for t in (ignored_terms or set()) if t and t.strip()}
    # Remove quoted literal values (e.g., 'Chennai', "Pending") before extracting column concepts
    q_clean = re.sub(r"['\"][^'\"]*['\"]", " ", question)
    raw_tokens = re.findall(r"[a-zA-Z0-9_]+", q_clean.lower())

    content_tokens: List[str] = []
    for tok in raw_tokens:
        if tok in _STOP_WORDS or tok in ignored:
            continue
        if re.fullmatch(r"\d+(?:\.\d+)?", tok):
            continue
        if len(tok) <= 1:
            continue
        content_tokens.append(tok)

    terms: List[str] = []
    seen: Set[str] = set()

    def _add(t: str) -> None:
        t_clean = t.strip()
        if t_clean and t_clean not in seen:
            seen.add(t_clean)
            terms.append(t_clean)

    # 3-grams and 2-grams first (preserve multi-word concepts like "customer mobile number")
    for n in (3, 2):
        for i in range(len(content_tokens) - n + 1):
            phrase = " ".join(content_tokens[i : i + n])
            _add(phrase)

    for tok in content_tokens:
        _add(tok)

    return terms


def _token_overlap_score(query_phrase: str, target_text: str, allow_fuzzy: bool = True) -> float:
    """Normalized lexical token overlap + fuzzy substring score in [0.0, 1.0]."""
    q_low = (query_phrase or "").strip().lower()
    t_low = (target_text or "").strip().lower()
    if not q_low or not t_low:
        return 0.0
    if q_low == t_low:
        return 1.0

    q_toks = set(re.findall(r"[a-z0-9]+", q_low))
    t_toks = set(re.findall(r"[a-z0-9]+", t_low))
    if not q_toks or not t_toks:
        return 0.0

    overlap = len(q_toks & t_toks) / max(len(q_toks), 1)
    # Partial prefix / stem match (e.g. "phone" vs "ph", "claim" vs "claimed")
    stem_hits = 0.0
    for qt in q_toks:
        if qt in t_toks:
            stem_hits += 1.0
        elif any(tt.startswith(qt) or qt.startswith(tt) for tt in t_toks if len(qt) >= 3 and len(tt) >= 3):
            stem_hits += 0.75
        elif allow_fuzzy and len(qt) >= 3:
            # Skip SequenceMatcher on obviously dissimilar lengths
            q_len = len(qt)
            best_ratio = max(
                (
                    difflib.SequenceMatcher(None, qt, tt).ratio()
                    for tt in t_toks
                    if len(tt) >= 3 and abs(len(tt) - q_len) <= max(2, q_len // 3)
                ),
                default=0.0,
            )
            if best_ratio >= 0.80:
                stem_hits += best_ratio * 0.85

    stem_score = stem_hits / len(q_toks)
    substr_bonus = 0.15 if (len(q_low) >= 4 and q_low in t_low) else 0.0
    return min(1.0, max(overlap, stem_score) + substr_bonus)


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if np is not None:
        va = np.asarray(a, dtype=np.float32)
        vb = np.asarray(b, dtype=np.float32)
        na = float(np.linalg.norm(va))
        nb = float(np.linalg.norm(vb))
        if na == 0.0 or nb == 0.0:
            return 0.0
        return max(0.0, min(1.0, float(np.dot(va, vb) / (na * nb))))
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (na * nb)))


def _build_normalized_embedding_matrix(
    rows: List[KBColumnAlias],
) -> Optional[Tuple[List[tuple[str, str]], Any]]:
    """Precompute L2-normalized numpy matrix of catalog embeddings for <1ms batch cosine scoring."""
    if np is None or not rows:
        return None
    keys: List[tuple[str, str]] = []
    vecs: List[Any] = []
    expected_dim: Optional[int] = None
    for r in rows:
        emb = getattr(r, "embedding", None)
        if emb is None:
            continue
        try:
            arr = np.asarray(emb, dtype=np.float32)
            if arr.ndim != 1 or arr.size == 0:
                continue
            if expected_dim is None:
                expected_dim = arr.size
            elif arr.size != expected_dim:
                continue
            keys.append((r.table_name.lower(), r.column_name.lower()))
            vecs.append(arr)
        except Exception:
            continue
    if not vecs:
        return None
    mat = np.vstack(vecs)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.where(norms == 0.0, 1.0, norms)
    return keys, mat / norms


class ColumnResolutionService:
    """Resolves user business phrases and questions against the column & metric catalog."""

    def __init__(self, db: AsyncSession, tenant_id: uuid.UUID):
        self.db = db
        self.tenant_id = tenant_id

    async def _fetch_catalog_rows(
        self,
        kb_id: uuid.UUID,
        table_name: Optional[str] = None,
    ) -> List[KBColumnAlias]:
        conditions = [KBColumnAlias.db_knowledgebase_id == kb_id]
        if table_name:
            conditions.append(func.lower(KBColumnAlias.table_name) == table_name.lower())
        res = await self.db.execute(select(KBColumnAlias).where(and_(*conditions)))
        return list(res.scalars().all())

    async def search_columns_hybrid(
        self,
        kb_id: uuid.UUID,
        query_text: str,
        limit: int = 15,
        table_name: Optional[str] = None,
        active_tables: Optional[Set[str]] = None,
        query_embedding: Optional[List[float]] = None,
        cached_rows: Optional[List[KBColumnAlias]] = None,
        run_db_fts: bool = True,
        norm_emb_matrix: Optional[Tuple[List[tuple[str, str]], Any]] = None,
    ) -> List[ColumnMatch]:
        """
        Question-time Step 2: Search column index two ways (pgvector + keyword/trgm/aliases)
        and merge the results.
        """
        rows = (
            cached_rows
            if cached_rows is not None
            else await self._fetch_catalog_rows(kb_id=kb_id, table_name=table_name)
        )
        if not rows:
            return []

        q_clean = (query_text or "").strip()
        if not q_clean:
            return []
        q_lower = q_clean.lower()
        active_lower = {t.lower().split(".")[-1] for t in (active_tables or set()) if t}

        # Way 1: Vector cosine similarity
        # When `cached_rows` is already in memory (with embeddings loaded), compute
        # cosine similarity in-process instead of issuing repeated pgvector SQL queries
        # (which previously cost ~5-14s per term).
        vec_scores: Dict[tuple[str, str], float] = {}
        has_any_vec = any(getattr(r, "embedding", None) is not None for r in rows)
        if has_any_vec:
            q_vec = query_embedding
            if q_vec is None:
                try:
                    q_vec = await EmbeddingGenerator.generate_embedding(q_clean, is_query=True)
                except Exception as emb_err:
                    logger.debug(f"[ColumnResolver] Query embedding skipped: {emb_err}")
                    q_vec = None

            if q_vec is not None:
                if norm_emb_matrix is not None and np is not None:
                    keys, mat = norm_emb_matrix
                    qv = np.asarray(q_vec, dtype=np.float32)
                    q_norm = float(np.linalg.norm(qv))
                    if q_norm > 0.0 and qv.size == mat.shape[1]:
                        sims = np.clip(mat @ (qv / q_norm), 0.0, 1.0)
                        for key_item, sim_val in zip(keys, sims.tolist()):
                            vec_scores[key_item] = sim_val
                elif cached_rows is not None:
                    for r in rows:
                        emb = getattr(r, "embedding", None)
                        if emb is not None:
                            try:
                                vec_scores[(r.table_name.lower(), r.column_name.lower())] = _cosine_similarity(q_vec, emb)
                            except Exception:
                                pass
                else:
                    try:
                        dist_expr = KBColumnAlias.embedding.cosine_distance(q_vec).label("dist")
                        vec_conds = [
                            KBColumnAlias.db_knowledgebase_id == kb_id,
                            KBColumnAlias.embedding.isnot(None),
                        ]
                        if table_name:
                            vec_conds.append(func.lower(KBColumnAlias.table_name) == table_name.lower())

                        vec_stmt = (
                            select(KBColumnAlias.table_name, KBColumnAlias.column_name, dist_expr)
                            .where(and_(*vec_conds))
                            .order_by(dist_expr)
                            .limit(max(limit * 3, 30))
                        )
                        async with self.db.begin_nested():
                            vec_res = await self.db.execute(vec_stmt)
                            for vr in vec_res.all():
                                sim = max(0.0, 1.0 - float(vr.dist)) if vr.dist is not None else 0.0
                                vec_scores[(vr.table_name.lower(), vr.column_name.lower())] = sim
                    except Exception as vec_err:
                        logger.warning(
                            f"[ColumnResolver] pgvector SQL query fallback to python cosine "
                            f"({type(vec_err).__name__}): {vec_err}"
                        )
                        for r in rows:
                            emb = getattr(r, "embedding", None)
                            if emb is not None:
                                try:
                                    vec_scores[(r.table_name.lower(), r.column_name.lower())] = _cosine_similarity(q_vec, list(emb))
                                except Exception:
                                    pass

        # Way 2: PostgreSQL FTS (tsvector) + pg_trgm keyword search
        fts_scores: Dict[tuple[str, str], float] = {}
        tokens = [re.sub(r"[^a-zA-Z0-9_]", "", t) for t in q_lower.split()]
        tokens = [t for t in tokens if t and t not in _STOP_WORDS]
        if tokens and run_db_fts:
            try:
                prefix_expr = " | ".join(f"{t}:*" for t in tokens)
                ts_q = func.to_tsquery("simple", prefix_expr)
                rank_expr = func.ts_rank(KBColumnAlias.tsv, ts_q).label("rank")
                fts_conds = [
                    KBColumnAlias.db_knowledgebase_id == kb_id,
                    KBColumnAlias.tsv.isnot(None),
                    KBColumnAlias.tsv.op("@@")(ts_q),
                ]
                if table_name:
                    fts_conds.append(func.lower(KBColumnAlias.table_name) == table_name.lower())

                async with self.db.begin_nested():
                    fts_res = await self.db.execute(
                        select(KBColumnAlias.table_name, KBColumnAlias.column_name, rank_expr)
                        .where(and_(*fts_conds))
                        .order_by(rank_expr.desc())
                        .limit(max(limit * 3, 30))
                    )
                    for fr in fts_res.all():
                        fts_scores[(fr.table_name.lower(), fr.column_name.lower())] = min(1.0, float(fr.rank or 0.0) * 2.0)
            except Exception as fts_err:
                logger.warning(
                    f"[ColumnResolver] FTS SQL search skipped ({type(fts_err).__name__}): {fts_err}"
                )

        # Merge Way 1 (vector) + Way 2 (keyword/FTS/synonyms/exact) + Table Affinity
        matches: List[ColumnMatch] = []
        for r in rows:
            key = (r.table_name.lower(), r.column_name.lower())
            col_clean = r.column_name.lower()
            col_human = col_clean.replace("_", " ")
            b_name = (r.business_name or "").strip()
            desc = (r.description or "").strip()
            aliases = [str(a).strip() for a in (r.aliases if isinstance(r.aliases, list) else []) if str(a).strip()]

            v_score = vec_scores.get(key, 0.0)
            f_score = fts_scores.get(key, 0.0)

            reasons: List[str] = []
            exact_syn_score = 0.0
            if q_lower == col_clean or q_lower == col_human:
                exact_syn_score = 1.0
                reasons.append("exact_column")
            elif b_name and q_lower == b_name.lower():
                exact_syn_score = 0.98
                reasons.append("exact_business_name")
            elif any(q_lower == a.lower() for a in aliases):
                exact_syn_score = 0.96
                reasons.append("exact_synonym")

            # Lexical similarity across business_name, aliases, column_name, description, and combined metadata
            combined_meta = " ".join(p for p in [b_name, *aliases, col_human] if p)
            lex_candidates = [
                _token_overlap_score(q_lower, col_human),
                _token_overlap_score(q_lower, b_name) if b_name else 0.0,
                max((_token_overlap_score(q_lower, a) for a in aliases), default=0.0),
                (_token_overlap_score(q_lower, combined_meta, allow_fuzzy=False) * 0.96) if combined_meta else 0.0,
                (_token_overlap_score(q_lower, desc, allow_fuzzy=False) * 0.85) if desc else 0.0,
            ]
            lex_score = max(lex_candidates)
            if lex_score >= 0.45 and not reasons:
                reasons.append("keyword_overlap")

            kw_score = max(exact_syn_score, f_score, lex_score)

            if v_score >= 0.45:
                reasons.append("vector_semantic")
            if f_score > 0.05 and "fts_match" not in reasons:
                reasons.append("fts_match")

            # Merge vector + keyword signals
            if exact_syn_score >= 0.95:
                merged = max(exact_syn_score, 0.50 * v_score + 0.50 * kw_score)
            elif v_score > 0.0 and kw_score > 0.0:
                merged = 0.52 * v_score + 0.48 * kw_score
                if v_score >= 0.60 and kw_score >= 0.50:
                    merged = min(1.0, merged + 0.12)
            elif v_score > 0.0:
                merged = v_score * 0.92
            else:
                merged = kw_score * 0.94

            # Status boost (Client-reviewed verified columns rank higher)
            status_val = r.status or "needs_review"
            if status_val == "verified" and merged > 0.20:
                merged = min(1.0, merged + 0.04)
            elif status_val == "ai_draft" and merged > 0.20:
                merged = min(1.0, merged + 0.01)

            # Table context affinity ("Same column name in several tables"):
            # Prefer tables already selected/mentioned for the question without
            # clamping partial matches to 1.0 (which hides real score differences
            # and breaks exact-match disambiguation bypass).
            in_active_table = bool(active_lower and r.table_name.lower() in active_lower)
            is_exact_hit = exact_syn_score >= 0.95
            if in_active_table and merged >= 0.22:
                if is_exact_hit:
                    merged = min(1.0, merged)
                else:
                    merged = min(0.94, merged + 0.12)
                reasons.append("active_table_preference")
            elif active_lower and not in_active_table and merged > 0.80:
                merged = merged * 0.85

            if merged <= 0.05:
                continue

            matches.append(
                ColumnMatch(
                    table_name=r.table_name,
                    column_name=r.column_name,
                    business_name=r.business_name,
                    description=r.description,
                    synonyms=aliases,
                    data_type=r.data_type,
                    sample_values=r.sample_values if isinstance(r.sample_values, list) else [],
                    status=status_val,
                    score=merged,
                    match_pct=int(round(min(1.0, merged) * 100)),
                    vector_score=v_score,
                    keyword_score=kw_score,
                    match_reasons=reasons,
                )
            )

        matches.sort(
            key=lambda m: (
                m.score,
                1 if (active_lower and m.table_name.lower() in active_lower) else 0,
                1 if m.status == "verified" else 0,
            ),
            reverse=True,
        )
        return matches[:limit]

    async def search_metrics_hybrid(
        self,
        kb_id: uuid.UUID,
        query_text: str,
        limit: int = 5,
        active_tables: Optional[Set[str]] = None,
        query_embedding: Optional[List[float]] = None,
    ) -> List[MetricMatch]:
        """Search named metrics (`k2b_semantic_metrics`) by vector + keyword + synonyms."""
        res = await self.db.execute(
            select(KBSemanticMetric).where(KBSemanticMetric.db_knowledgebase_id == kb_id)
        )
        rows = list(res.scalars().all())
        if not rows or not (query_text or "").strip():
            return []

        q_lower = query_text.strip().lower()
        active_lower = {t.lower().split(".")[-1] for t in (active_tables or set()) if t}

        q_vec = query_embedding
        if q_vec is None and any(getattr(r, "embedding", None) is not None for r in rows):
            try:
                q_vec = await EmbeddingGenerator.generate_embedding(query_text, is_query=True)
            except Exception:
                q_vec = None

        matches: List[MetricMatch] = []
        for m in rows:
            syns = [str(s).strip() for s in (m.synonyms if isinstance(m.synonyms, list) else []) if str(s).strip()]
            kw_score = max(
                1.0 if q_lower == m.name.lower() else 0.0,
                0.96 if any(q_lower == s.lower() for s in syns) else 0.0,
                _token_overlap_score(q_lower, m.name),
                max((_token_overlap_score(q_lower, s) for s in syns), default=0.0),
                (_token_overlap_score(q_lower, m.description or "") * 0.85),
            )
            vec_score = 0.0
            if q_vec is not None and getattr(m, "embedding", None) is not None:
                try:
                    vec_score = _cosine_similarity(q_vec, list(m.embedding))
                except Exception:
                    vec_score = 0.0

            score = max(kw_score, 0.55 * vec_score + 0.45 * kw_score)
            if active_lower and m.table_name and m.table_name.lower() in active_lower and score >= 0.25:
                score = min(1.0, score + 0.15)

            if score >= 0.30:
                matches.append(
                    MetricMatch(
                        id=str(m.id),
                        name=m.name,
                        description=m.description,
                        formula_sql=m.formula_sql,
                        table_name=m.table_name,
                        depends_on_columns=m.depends_on_columns if isinstance(m.depends_on_columns, list) else [],
                        filter_condition=m.filter_condition,
                        synonyms=syns,
                        unit=m.unit,
                        status=m.status,
                        score=score,
                    )
                )

        matches.sort(key=lambda x: x.score, reverse=True)
        return matches[:limit]

    async def resolve_phrase(
        self,
        kb_id: uuid.UUID,
        phrase: str,
        table_name: Optional[str] = None,
        limit: int = 5,
    ) -> Dict[str, Any]:
        """
        Live 'Test a phrase' endpoint backend (Screen 1).
        Example: 'customer contact' -> cust_ph_no (91% match), next: agent_ph_no (64%).
        """
        col_matches = await self.search_columns_hybrid(
            kb_id=kb_id,
            query_text=phrase,
            limit=limit,
            table_name=table_name,
        )
        metric_matches = await self.search_metrics_hybrid(
            kb_id=kb_id,
            query_text=phrase,
            limit=3,
        )
        best = col_matches[0] if col_matches else None
        below_threshold = not best or best.score < MIN_COLUMN_MATCH_THRESHOLD
        return {
            "phrase": phrase,
            "matches": [m.to_dict() for m in col_matches],
            "metrics": [m.to_dict() for m in metric_matches],
            "below_threshold": below_threshold,
            "threshold_pct": int(MIN_COLUMN_MATCH_THRESHOLD * 100),
        }

    async def get_approved_joins(
        self,
        kb_id: uuid.UUID,
        table_names: Optional[Set[str]] = None,
        canonical_schema: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """
        Setup Step 5: Fetch approved joins between tables so the LLM never invents one.
        Combines `k2b_user_mapping` (where status='approved' and is_active=True)
        with canonical schema FKs that were NOT explicitly rejected.
        """
        res = await self.db.execute(
            select(KBUserMapping).where(KBUserMapping.db_knowledgebase_id == kb_id)
        )
        db_joins = list(res.scalars().all())

        rejected_keys: Set[tuple[str, str, str, str]] = set()
        approved: List[Dict[str, Any]] = []
        seen_keys: Set[tuple[str, str, str, str]] = set()

        t_filter = {t.lower().split(".")[-1] for t in table_names} if table_names else None

        for j in db_joins:
            j_key = (
                j.source_table.lower(),
                j.source_column.lower(),
                j.target_table.lower(),
                j.target_column.lower(),
            )
            j_status = getattr(j, "status", "approved") or "approved"
            if not j.is_active or j_status == "rejected":
                rejected_keys.add(j_key)
                continue
            if j_status != "approved":
                continue
            if t_filter and not (j.source_table.lower() in t_filter and j.target_table.lower() in t_filter):
                continue
            seen_keys.add(j_key)
            approved.append({
                "id": str(j.id),
                "source_table": j.source_table,
                "source_column": j.source_column,
                "target_table": j.target_table,
                "target_column": j.target_column,
                "relationship_type": j.relationship_type,
                "description": j.description,
                "source": getattr(j, "source", "user"),
                "status": j_status,
            })

        # Fallback: include canonical FKs not yet in k2b_user_mapping unless rejected
        if canonical_schema and hasattr(canonical_schema, "all_tables"):
            for tbl in canonical_schema.all_tables:
                src_tbl = tbl.table_name
                for fk in getattr(tbl, "foreign_keys", []) or []:
                    src_col = (fk.constrained_columns or [None])[0]
                    tgt_tbl = fk.referred_table
                    tgt_col = (fk.referred_columns or [None])[0]
                    if not (src_col and tgt_tbl and tgt_col):
                        continue
                    j_key = (src_tbl.lower(), src_col.lower(), tgt_tbl.lower(), tgt_col.lower())
                    if j_key in rejected_keys or j_key in seen_keys:
                        continue
                    if t_filter and not (src_tbl.lower() in t_filter and tgt_tbl.lower() in t_filter):
                        continue
                    seen_keys.add(j_key)
                    approved.append({
                        "id": None,
                        "source_table": src_tbl,
                        "source_column": src_col,
                        "target_table": tgt_tbl,
                        "target_column": tgt_col,
                        "relationship_type": "many_to_one",
                        "description": f"Foreign key join: {src_tbl}.{src_col} = {tgt_tbl}.{tgt_col}",
                        "source": "fk_discovered",
                        "status": "approved",
                    })

        return approved

    async def save_learned_synonym(
        self,
        kb_id: uuid.UUID,
        table_name: str,
        column_name: str,
        phrase: str,
    ) -> bool:
        """
        Learning loop / Case 3: When a user resolves an ambiguous match in chat,
        save their chosen phrase as a synonym on that column and re-index it.
        """
        clean_phrase = (phrase or "").strip()
        if not clean_phrase:
            return False

        stmt = select(KBColumnAlias).where(
            KBColumnAlias.db_knowledgebase_id == kb_id,
            func.lower(KBColumnAlias.table_name) == table_name.lower(),
            func.lower(KBColumnAlias.column_name) == column_name.lower(),
        )
        res = await self.db.execute(stmt)
        rec = res.scalar_one_or_none()
        if rec is None:
            rec = KBColumnAlias(
                id=uuid.uuid4(),
                db_knowledgebase_id=kb_id,
                tenant_id=self.tenant_id,
                table_name=table_name,
                column_name=column_name,
                aliases=[clean_phrase],
                status="verified",
            )
            self.db.add(rec)
        else:
            existing = list(rec.aliases) if isinstance(rec.aliases, list) else []
            if not any(str(a).strip().lower() == clean_phrase.lower() for a in existing):
                existing.append(clean_phrase)
                rec.aliases = existing

        await self.db.commit()
        try:
            await ColumnCatalogIndexer.index_columns(
                session=self.db,
                kb_id=kb_id,
                table_name=table_name,
                column_names=[column_name],
            )
        except Exception as idx_err:
            logger.warning(f"[ColumnResolver] Failed to re-index learned synonym: {idx_err}")
        return True

    async def log_unmatched_term(
        self,
        kb_id: uuid.UUID,
        term: str,
        sample_question: str,
    ) -> None:
        """Log a business term that scored below threshold for weekly admin review."""
        clean_term = (term or "").strip()[:250]
        if not clean_term:
            return
        try:
            stmt = pg_insert(KBUnmatchedTerm).values(
                id=uuid.uuid4(),
                db_knowledgebase_id=kb_id,
                tenant_id=self.tenant_id,
                term=clean_term,
                sample_question=(sample_question or "")[:1000],
                occurrence_count=1,
                status="pending",
            ).on_conflict_do_update(
                constraint="uq_k2b_unmatched_terms_kb_term",
                set_={
                    "occurrence_count": KBUnmatchedTerm.occurrence_count + 1,
                    "sample_question": (sample_question or "")[:1000],
                    "updated_at": func.now(),
                },
            )
            await self.db.execute(stmt)
            await self.db.commit()
        except Exception as e:
            logger.warning(
                f"[ColumnResolver] Failed to log unmatched term '{clean_term}' ({type(e).__name__}): {e}"
            )
            if not getattr(self.db, "is_active", True):
                try:
                    await self.db.rollback()
                except Exception:
                    pass

    async def resolve_question_columns(
        self,
        kb_id: uuid.UUID,
        question: str,
        active_tables: Optional[Set[str]] = None,
        resolved_column_choices: Optional[List[Dict[str, Any]]] = None,
        known_entity_tokens: Optional[Set[str]] = None,
        canonical_schema: Optional[Any] = None,
        top_k_columns: int = 15,
    ) -> ColumnResolutionOutcome:
        """
        Full Question-time Steps 1-3 + all 3 edge cases:
        1. Extract business terms.
        2. Search column & metric indexes two ways (vector + keyword) and merge.
        3. Keep top 10-15 columns and their tables + matching metrics + approved joins.
        """
        _t0 = time.perf_counter()
        catalog_rows = await self._fetch_catalog_rows(kb_id=kb_id)
        _t_fetch_ms = (time.perf_counter() - _t0) * 1000.0
        if not catalog_rows:
            return ColumnResolutionOutcome(has_catalog=False)

        norm_emb_matrix = _build_normalized_embedding_matrix(catalog_rows)
        _t_mat_ms = (time.perf_counter() - _t0) * 1000.0 - _t_fetch_ms

        active_lower = {t.lower().split(".")[-1] for t in (active_tables or set()) if t}
        ignored = set(known_entity_tokens or set())
        # Don't treat explicit active table names as unresolved attribute terms
        for t in active_lower:
            ignored.add(t)
            ignored.add(t.rstrip("s"))

        terms = extract_business_terms(question, ignored_terms=ignored)

        # Resolve any explicit user column disambiguation choices first
        resolved_by_term: Dict[str, Tuple[str, str]] = {}
        for choice in resolved_column_choices or []:
            if choice.get("type") == "column" or (choice.get("column") and choice.get("table")):
                c_tbl = str(choice.get("table") or "")
                c_col = str(choice.get("column") or "")
                m_term = str(choice.get("matched_term") or "").strip().lower()
                if c_tbl and c_col:
                    if m_term:
                        resolved_by_term[m_term] = (c_tbl.lower(), c_col.lower())
                        if choice.get("save_synonym", True):
                            await self.save_learned_synonym(kb_id, c_tbl, c_col, m_term)

        # Embed the whole question once for fast reuse across searches
        q_emb: Optional[List[float]] = None
        try:
            q_emb = await EmbeddingGenerator.generate_embedding(question, is_query=True)
        except Exception:
            q_emb = None

        merged_columns: Dict[tuple[str, str], ColumnMatch] = {}

        # Search full question
        _t_full_start = time.perf_counter()
        full_hits = await self.search_columns_hybrid(
            kb_id=kb_id,
            query_text=question,
            limit=top_k_columns,
            active_tables=active_lower,
            query_embedding=q_emb,
            cached_rows=catalog_rows,
            run_db_fts=True,
            norm_emb_matrix=norm_emb_matrix,
        )
        _t_full_ms = (time.perf_counter() - _t_full_start) * 1000.0
        for h in full_hits:
            merged_columns[(h.table_name.lower(), h.column_name.lower())] = h

        # Batch-embed all uncached extracted terms in a single API request (instead of 6 sequential calls)
        target_terms = terms[:6]
        term_embeddings: Dict[str, Optional[List[float]]] = {}
        has_any_vec = any(getattr(r, "embedding", None) is not None for r in catalog_rows)
        if has_any_vec and target_terms:
            from app.core.config import get_settings as _get_settings
            _settings = _get_settings()
            _use_bge_prefix = "bge" in getattr(_settings, "model_embedding", "").lower()
            _cache = getattr(EmbeddingGenerator, "_query_cache", {})
            uncached_terms: List[str] = []
            uncached_texts: List[str] = []
            for t in target_terms:
                prefixed = (
                    f"Represent this sentence for searching relevant passages: {t}"
                    if _use_bge_prefix and not t.startswith("Represent this sentence")
                    else t
                )
                cache_key = prefixed.lower().strip()
                if cache_key in _cache:
                    term_embeddings[t] = _cache[cache_key][0]
                else:
                    uncached_terms.append(t)
                    uncached_texts.append(prefixed)

            if uncached_texts:
                try:
                    batch_vecs = await EmbeddingGenerator.generate_embeddings_batch(uncached_texts)
                    for t, txt, vec in zip(uncached_terms, uncached_texts, batch_vecs):
                        term_embeddings[t] = vec
                        if isinstance(_cache, dict):
                            _cache[txt.lower().strip()] = (vec, 0)
                except Exception as batch_err:
                    logger.warning(
                        f"[ColumnResolver] Batch term embedding failed ({type(batch_err).__name__}): {batch_err}"
                    )

        # Search each extracted business term in-process using cached_rows + batched embeddings + normalized matrix
        _t_terms_start = time.perf_counter()
        term_hits_map: Dict[str, List[ColumnMatch]] = {}
        for term in target_terms:
            hits = await self.search_columns_hybrid(
                kb_id=kb_id,
                query_text=term,
                limit=5,
                active_tables=active_lower,
                query_embedding=term_embeddings.get(term),
                cached_rows=catalog_rows,
                run_db_fts=False,
                norm_emb_matrix=norm_emb_matrix,
            )
            term_hits_map[term] = hits
            for h in hits:
                k = (h.table_name.lower(), h.column_name.lower())
                if k not in merged_columns or h.score > merged_columns[k].score:
                    merged_columns[k] = h
        _t_terms_ms = (time.perf_counter() - _t_terms_start) * 1000.0

        # Search matching metrics
        metric_hits = await self.search_metrics_hybrid(
            kb_id=kb_id,
            query_text=question,
            limit=5,
            active_tables=active_lower,
            query_embedding=q_emb,
        )

        # Case 3: Check for "Two equally good matches" on a single business term
        _exact_match_reasons = {"exact_column", "exact_business_name", "exact_synonym"}
        covered_tokens: Set[str] = set()
        exact_or_resolved_phrase_tokens: Set[str] = set()

        # Pass 1: Apply user-resolved choices and collect tokens covered by
        # resolved terms or unique exact column matches (so overlapping n-grams
        # like 'different ticket', 'ticket', 'type' don't re-prompt after
        # 'ticket type' already uniquely matched or was chosen by the user).
        for r_term, (chosen_tbl, chosen_col) in resolved_by_term.items():
            if (chosen_tbl, chosen_col) in merged_columns:
                merged_columns[(chosen_tbl, chosen_col)].score = 1.0
                merged_columns[(chosen_tbl, chosen_col)].match_pct = 100
            r_toks = set(re.findall(r"[a-zA-Z0-9_]+", r_term.lower()))
            covered_tokens.update(r_toks)
            if len(r_toks) >= 2:
                exact_or_resolved_phrase_tokens.update(r_toks)

        for term, hits in term_hits_map.items():
            if not hits or len(term.split()) > 2:
                continue
            top1 = hits[0]
            top2 = hits[1] if len(hits) >= 2 else None
            top1_exact = bool(_exact_match_reasons.intersection(top1.match_reasons))
            top2_exact = bool(top2 and _exact_match_reasons.intersection(top2.match_reasons))
            if top1_exact and not top2_exact:
                t_toks = set(re.findall(r"[a-zA-Z0-9_]+", term.lower()))
                covered_tokens.update(t_toks)
                if len(t_toks) >= 2:
                    exact_or_resolved_phrase_tokens.update(t_toks)

        # Pass 2: Prompt only for genuine, uncovered ambiguities
        ambiguous_term_payload: Optional[Dict[str, Any]] = None
        for term, hits in term_hits_map.items():
            if term in resolved_by_term:
                continue

            # Only prompt for ambiguity on concise 1-2 word business terms (never noisy 3-grams or table-name mentions)
            term_tokens = set(re.findall(r"[a-zA-Z0-9_]+", term.lower()))
            if len(term.split()) > 2:
                continue

            # Skip terms already covered by a user-resolved or exact-matched column phrase
            if term_tokens and term_tokens.issubset(covered_tokens):
                continue
            # Skip overlapping 2-word n-grams that borrow a token from a resolved/exact-matched phrase
            if len(term_tokens) >= 2 and exact_or_resolved_phrase_tokens.intersection(term_tokens):
                continue

            if len(hits) >= 2:
                top1, top2 = hits[0], hits[1]
                top1_exact = bool(_exact_match_reasons.intersection(top1.match_reasons))
                top2_exact = bool(_exact_match_reasons.intersection(top2.match_reasons))

                # If top1 was an exact match (column/business name/synonym) and top2 was not, no ambiguity
                if top1_exact and not top2_exact:
                    continue

                # Only prompt if BOTH are strong candidates, nearly tied, and not already identical column in active table
                if (
                    top1.score >= AMBIGUOUS_SCORE_FLOOR
                    and top2.score >= AMBIGUOUS_SCORE_FLOOR
                    and abs(top1.score - top2.score) <= AMBIGUOUS_TIE_MARGIN
                    and (top1.table_name.lower(), top1.column_name.lower()) != (top2.table_name.lower(), top2.column_name.lower())
                ):
                    # If active_tables already picks top1 over top2, no ambiguity!
                    if active_lower and (top1.table_name.lower() in active_lower) and (top2.table_name.lower() not in active_lower):
                        continue
                    # Also guard on raw post-merge score gap if exact metadata wasn't set
                    if top1.score >= 0.96 and top2.score < 0.90:
                        continue

                    ambiguous_term_payload = {
                        "term": term,
                        "message": f"Multiple columns match '{term}'. Which one did you mean?",
                        "candidates": [top1.to_dict(), top2.to_dict()],
                    }
                    break

        # Sort and keep top 10-15 columns (ensure PKs of shortlisted tables are also included for joins!)
        ranked = sorted(merged_columns.values(), key=lambda m: m.score, reverse=True)
        shortlist = ranked[:top_k_columns]

        # Case 2: "Term with no column"
        # If there are extracted business terms, no metric matched, no active table matched via table name,
        # OR overall max column score is below MIN_COLUMN_MATCH_THRESHOLD -> data isn't available!
        max_col_score = shortlist[0].score if shortlist else 0.0
        max_metric_score = metric_hits[0].score if metric_hits else 0.0
        best_overall = max(max_col_score, max_metric_score)

        unmatched: List[str] = []
        for term in terms[:6]:
            t_hits = term_hits_map.get(term, [])
            t_best = t_hits[0].score if t_hits else 0.0
            m_best = max((m.score for m in metric_hits if _token_overlap_score(term, m.name) >= 0.5), default=0.0)
            if max(t_best, m_best) < MIN_COLUMN_MATCH_THRESHOLD:
                unmatched.append(term)

        no_matching_data = False
        no_matching_reason: Optional[str] = None
        if terms and best_overall < MIN_COLUMN_MATCH_THRESHOLD and not active_lower:
            # Guard against partial catalogs (e.g. only 1 manual column alias row
            # exists while canonical_schema has all real table columns).
            is_partial_catalog = False
            schema_matches_term = False
            if canonical_schema and hasattr(canonical_schema, "all_tables"):
                all_schema_col_names: Set[str] = set()
                total_schema_cols = 0
                for t_obj in canonical_schema.all_tables:
                    t_cols = getattr(t_obj, "columns", None) or {}
                    total_schema_cols += len(t_cols)
                    for c_name in t_cols.keys():
                        all_schema_col_names.add(str(c_name).lower().replace("_", " "))
                if total_schema_cols > 0 and len(catalog_rows) < int(total_schema_cols * 0.8):
                    is_partial_catalog = True
                elif all_schema_col_names:
                    for term in terms[:6]:
                        if any(_token_overlap_score(term, cn, allow_fuzzy=False) >= 0.5 for cn in all_schema_col_names):
                            schema_matches_term = True
                            break

            if is_partial_catalog or schema_matches_term:
                logger.info(
                    f"[ColumnResolver] Bypassing no_matching_data gate "
                    f"(catalog_rows={len(catalog_rows)}, partial={is_partial_catalog}, "
                    f"schema_matches_term={schema_matches_term})"
                )
            else:
                no_matching_data = True
                display_terms = ", ".join(f"'{t}'" for t in (unmatched[:3] or terms[:3]))
                no_matching_reason = (
                    f"Data not available: no columns or metrics in the catalog match {display_terms} "
                    f"above the {int(MIN_COLUMN_MATCH_THRESHOLD * 100)}% confidence threshold."
                )
                for ut in (unmatched[:3] or terms[:2]):
                    await self.log_unmatched_term(kb_id=kb_id, term=ut, sample_question=question)

        shortlist_tables = list(dict.fromkeys([c.table_name for c in shortlist]))
        for m in metric_hits:
            if m.table_name and m.table_name not in shortlist_tables:
                shortlist_tables.append(m.table_name)

        approved_joins = await self.get_approved_joins(
            kb_id=kb_id,
            table_names=set(shortlist_tables) if shortlist_tables else None,
            canonical_schema=canonical_schema,
        )
        logger.info(
            f"[ColumnResolver] Timing: rows={len(catalog_rows)} fetch={_t_fetch_ms:.0f}ms "
            f"matrix={_t_mat_ms:.0f}ms full={_t_full_ms:.0f}ms terms={_t_terms_ms:.0f}ms "
            f"total={(time.perf_counter() - _t0) * 1000.0:.0f}ms"
        )

        return ColumnResolutionOutcome(
            extracted_terms=terms,
            shortlist_columns=shortlist,
            shortlist_tables=shortlist_tables,
            matching_metrics=metric_hits,
            approved_joins=approved_joins,
            ambiguous_term=ambiguous_term_payload,
            unmatched_terms=unmatched,
            no_matching_data=no_matching_data,
            no_matching_reason=no_matching_reason,
            has_catalog=True,
        )
