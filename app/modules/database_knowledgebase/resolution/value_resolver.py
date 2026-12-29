"""Phase 2 Question-Time Steps 1-6: Value Resolution Service

Resolves user literal values ("pending", "Chenai", "TN 09 AB 1234", "Kumar", "last month", "5 lakhs")
against:
1. Code/Value index (`kb2_entity_values`) in exact PDF order:
   a. Exact match after lower-casing and trimming spaces
   b. Synonym match from value mapping (`meaning` + `synonyms`)
   c. Fuzzy match on spelling (`pg_trgm` / `SequenceMatcher`)
   d. Meaning-based match (`pgvector`)
2. Live fuzzy lookup for high-cardinality columns (with distinguishing detail)
3. Normalized exact match for identifiers (strip spaces & symbols)
4. Code-based date & number conversions

Respects per-column configured thresholds (`auto_apply_threshold` default 0.85,
`ask_user_min_threshold` default 0.50) and `value_matching_method`.
"""

import difflib
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set
from sqlalchemy import select, func, and_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.embeddings import EmbeddingGenerator
from ..knowledge.models.knowledge_items import KB2EntityValue
from ..models.column_alias import KBColumnAlias
from .value_indexer import classify_text_column
from .value_normalizer import (
    convert_date_phrases,
    convert_number_phrases,
    normalize_identifier,
)

logger = logging.getLogger(__name__)


@dataclass
class ValueCandidate:
    table_name: str
    column_name: str
    stored_value: str
    meaning: Optional[str] = None
    synonyms: List[str] = field(default_factory=list)
    score: float = 0.0
    match_pct: int = 0
    match_type: str = "exact"  # exact | synonym | fuzzy | vector | identifier | live_lookup
    frequency_count: Optional[int] = None
    detail: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "table_name": self.table_name,
            "column_name": self.column_name,
            "stored_value": self.stored_value,
            "meaning": self.meaning,
            "synonyms": self.synonyms,
            "score": round(self.score, 4),
            "match_pct": self.match_pct,
            "match_type": self.match_type,
            "frequency_count": self.frequency_count,
            "detail": self.detail,
        }


@dataclass
class ValueResolutionOutcome:
    resolved_filters: List[Dict[str, Any]] = field(default_factory=list)
    date_ranges: List[Dict[str, Any]] = field(default_factory=list)
    converted_numbers: List[Dict[str, Any]] = field(default_factory=list)
    ambiguous_value: Optional[Dict[str, Any]] = None
    unmatched_values: List[Dict[str, Any]] = field(default_factory=list)
    notices: List[str] = field(default_factory=list)


def extract_literal_candidates(
    question: str,
    known_column_tokens: Optional[Set[str]] = None,
) -> List[str]:
    """
    Question-time Step 1: Extract candidate literal filter values from the question.
    Includes quoted strings, identifier-like codes ('TN 09 AB 1234'), capitalized names,
    and non-stopword tokens not already consumed as column/table names.
    """
    if not question or not question.strip():
        return []

    candidates: List[str] = []
    seen: Set[str] = set()

    def _add(val: str) -> None:
        v = val.strip()
        if v and v.lower() not in seen:
            seen.add(v.lower())
            candidates.append(v)

    # 1. Quoted literals
    for m in re.findall(r"['\"]([^'\"]{1,100})['\"]", question):
        _add(m)

    # 2. Vehicle/Policy-style spaced identifiers (e.g. 'TN 09 AB 1234')
    for m in re.findall(r"\b[A-Z]{2}\s*\d{2}\s*[A-Z]{1,3}\s*\d{3,4}\b", question):
        _add(m)

    # 3. Alphanumeric codes (e.g. 'CHN-01', 'TN09AB1234', 'P-102')
    for m in re.findall(r"\b[A-Za-z]{1,6}[-_]?\d{2,8}[A-Za-z0-9]*\b", question):
        if not re.fullmatch(r"\d+(?:\.\d+)?", m):
            _add(m)

    # 4. Individual content words (excluding stopwords, numbers, and known column/table names)
    ignore = {t.lower() for t in (known_column_tokens or set())}
    stop = {
        "show", "me", "all", "list", "get", "find", "how", "many", "count", "total",
        "what", "which", "where", "when", "for", "in", "of", "with", "from", "by",
        "on", "at", "to", "and", "or", "the", "a", "an", "is", "are", "was", "were",
        "last", "this", "next", "month", "quarter", "year", "week", "day", "days",
        "today", "yesterday", "above", "below", "more", "less", "than", "lakhs",
        "lakh", "crore", "crores", "branch", "city", "status", "claim", "claims",
        "request", "regarding", "issue", "problem", "error", "ticket", "tickets",
        "please", "need", "want", "help", "way", "resolve", "resolved",
        "recently", "forgotten", "forgot", "reset", "details", "info",
        "delete", "delet", "auto",
    }
    for tok in re.findall(r"[a-zA-Z0-9_]+", question):
        t_low = tok.lower()
        if len(t_low) < 2 or t_low in stop or t_low in ignore:
            continue
        if re.fullmatch(r"\d+(?:\.\d+)?", t_low):
            continue
        _add(tok)

    return candidates


class ValueResolutionService:
    """Resolves user filter values against indexed values, live DB lookups, and rules."""

    def __init__(self, db: AsyncSession, tenant_id: uuid.UUID):
        self.db = db
        self.tenant_id = tenant_id

    async def get_column_value_configs(
        self,
        kb_id: uuid.UUID,
        target_columns: Optional[List[tuple[str, str]]] = None,
    ) -> Dict[tuple[str, str], Dict[str, Any]]:
        """Fetch per-column value resolution configuration from `k2b_column_aliases`."""
        res = await self.db.execute(
            select(KBColumnAlias).where(KBColumnAlias.db_knowledgebase_id == kb_id)
        )
        cfg_map: Dict[tuple[str, str], Dict[str, Any]] = {}
        target_set = {(t.lower(), c.lower()) for t, c in (target_columns or [])}

        for r in res.scalars().all():
            key = (r.table_name.lower(), r.column_name.lower())
            if target_set and key not in target_set:
                continue
            method = classify_text_column(
                column_name=r.column_name,
                data_type=r.data_type,
                distinct_count=r.distinct_count,
                override_method=getattr(r, "value_matching_method", "auto"),
            )
            cfg_map[key] = {
                "table_name": r.table_name,
                "column_name": r.column_name,
                "method": method,
                "auto_apply_threshold": float(getattr(r, "auto_apply_threshold", 0.85) or 0.85),
                "ask_user_min_threshold": float(getattr(r, "ask_user_min_threshold", 0.50) or 0.50),
                "business_name": r.business_name,
            }
        return cfg_map

    async def search_value_index(
        self,
        kb_id: uuid.UUID,
        literal: str,
        table_name: Optional[str] = None,
        column_name: Optional[str] = None,
        limit: int = 5,
    ) -> List[ValueCandidate]:
        """
        Search `kb2_entity_values` in exact PDF order:
        a. Exact match (lowercased & trimmed)
        b. Synonym match (`meaning` or `synonyms`)
        c. Fuzzy match on spelling (`SequenceMatcher` / `pg_trgm`)
        d. Meaning-based match (`pgvector`)
        """
        lit_clean = (literal or "").strip()
        if not lit_clean:
            return []
        lit_low = lit_clean.lower()

        conds = [KB2EntityValue.db_knowledgebase_id == kb_id]
        if table_name:
            conds.append(func.lower(KB2EntityValue.table_name) == table_name.lower())
        if column_name:
            conds.append(func.lower(KB2EntityValue.column_name) == column_name.lower())

        res = await self.db.execute(select(KB2EntityValue).where(and_(*conds)))
        rows = list(res.scalars().all())
        if not rows:
            return []

        candidates: List[ValueCandidate] = []
        # a. Exact match
        for r in rows:
            if r.normalized_value.strip().lower() == lit_low or r.raw_value.strip().lower() == lit_low:
                candidates.append(
                    ValueCandidate(
                        table_name=r.table_name,
                        column_name=r.column_name,
                        stored_value=r.raw_value,
                        meaning=r.meaning,
                        synonyms=r.synonyms if isinstance(r.synonyms, list) else [],
                        score=1.0,
                        match_pct=100,
                        match_type="exact",
                        frequency_count=r.frequency_count,
                    )
                )
        if candidates:
            return candidates[:limit]

        # b. Synonym match from value mapping (`meaning` or `synonyms`)
        for r in rows:
            syns = [str(s).strip().lower() for s in (r.synonyms if isinstance(r.synonyms, list) else []) if str(s).strip()]
            meaning_low = (r.meaning or "").strip().lower()
            if lit_low == meaning_low or lit_low in syns:
                candidates.append(
                    ValueCandidate(
                        table_name=r.table_name,
                        column_name=r.column_name,
                        stored_value=r.raw_value,
                        meaning=r.meaning,
                        synonyms=r.synonyms if isinstance(r.synonyms, list) else [],
                        score=0.96,
                        match_pct=96,
                        match_type="synonym",
                        frequency_count=r.frequency_count,
                    )
                )
        if candidates:
            return candidates[:limit]

        # c. Fuzzy match on spelling (raw_value, meaning, synonyms)
        for r in rows:
            targets = [r.raw_value.lower()]
            if r.meaning:
                targets.append(r.meaning.lower())
            if isinstance(r.synonyms, list):
                targets.extend(str(s).lower() for s in r.synonyms if s)
            best_ratio = max((difflib.SequenceMatcher(None, lit_low, t).ratio() for t in targets), default=0.0)
            if best_ratio >= 0.45:
                candidates.append(
                    ValueCandidate(
                        table_name=r.table_name,
                        column_name=r.column_name,
                        stored_value=r.raw_value,
                        meaning=r.meaning,
                        synonyms=r.synonyms if isinstance(r.synonyms, list) else [],
                        score=best_ratio,
                        match_pct=int(round(best_ratio * 100)),
                        match_type="fuzzy",
                        frequency_count=r.frequency_count,
                    )
                )

        if candidates:
            candidates.sort(key=lambda c: c.score, reverse=True)
            if candidates[0].score >= 0.75:
                return candidates[:limit]

        # d. Meaning-based match (`pgvector`) if available
        if any(getattr(r, "embedding", None) is not None for r in rows):
            try:
                q_vec = await EmbeddingGenerator.generate_embedding(lit_clean, is_query=True)
                if q_vec:
                    dist_expr = KB2EntityValue.embedding.cosine_distance(q_vec).label("dist")
                    async with self.db.begin_nested():
                        vec_res = await self.db.execute(
                            select(KB2EntityValue, dist_expr)
                            .where(and_(*conds, KB2EntityValue.embedding.isnot(None)))
                            .order_by(dist_expr)
                            .limit(limit)
                        )
                        vec_rows = vec_res.all()
                    for vr, dist in vec_rows:
                        sim = max(0.0, 1.0 - float(dist)) if dist is not None else 0.0
                        if sim >= 0.45:
                            candidates.append(
                                ValueCandidate(
                                    table_name=vr.table_name,
                                    column_name=vr.column_name,
                                    stored_value=vr.raw_value,
                                    meaning=vr.meaning,
                                    synonyms=vr.synonyms if isinstance(vr.synonyms, list) else [],
                                    score=sim,
                                    match_pct=int(round(sim * 100)),
                                    match_type="vector",
                                    frequency_count=vr.frequency_count,
                                )
                            )
            except Exception as vec_err:
                logger.warning(
                    f"[ValueResolver] Vector search skipped ({type(vec_err).__name__}): {vec_err}"
                )

        candidates.sort(key=lambda c: c.score, reverse=True)
        # Deduplicate by (table, column, stored_value)
        deduped: List[ValueCandidate] = []
        seen_c: Set[tuple[str, str, str]] = set()
        for c in candidates:
            k = (c.table_name.lower(), c.column_name.lower(), c.stored_value.lower())
            if k not in seen_c:
                seen_c.add(k)
                deduped.append(c)
        return deduped[:limit]

    async def save_learned_value_synonym(
        self,
        kb_id: uuid.UUID,
        table_name: str,
        column_name: str,
        stored_value: str,
        phrase: str,
    ) -> bool:
        """Save confirmed spelling/choice as a synonym on `kb2_entity_values`."""
        clean_phrase = (phrase or "").strip()
        if not clean_phrase:
            return False
        res = await self.db.execute(
            select(KB2EntityValue).where(
                KB2EntityValue.db_knowledgebase_id == kb_id,
                func.lower(KB2EntityValue.table_name) == table_name.lower(),
                func.lower(KB2EntityValue.column_name) == column_name.lower(),
                func.lower(KB2EntityValue.raw_value) == stored_value.strip().lower(),
            )
        )
        rec = res.scalar_one_or_none()
        if rec is None:
            return False
        syns = list(rec.synonyms) if isinstance(rec.synonyms, list) else []
        if not any(str(s).strip().lower() == clean_phrase.lower() for s in syns):
            syns.append(clean_phrase)
            rec.synonyms = syns
            rec.status = "verified"
            rec.is_new = False
            await self.db.commit()
        return True

    async def resolve_question_values(
        self,
        kb_id: uuid.UUID,
        question: str,
        shortlist_columns: Optional[List[Dict[str, Any]]] = None,
        resolved_value_choices: Optional[List[Dict[str, Any]]] = None,
    ) -> ValueResolutionOutcome:
        """
        Question-time Steps 1-6:
        - Convert dates & numbers in code
        - Extract literal values
        - Search value index / identifier / live lookup
        - Apply configured auto_apply_threshold & ask_user_min_threshold
        - Disambiguate same value in two columns using adjacent word in question
        """
        outcome = ValueResolutionOutcome()
        outcome.date_ranges = [d.to_dict() for d in convert_date_phrases(question)]
        outcome.converted_numbers = [n.to_dict() for n in convert_number_phrases(question)]

        # Apply any pre-resolved user value choice (and save as synonym)
        resolved_by_literal: Dict[str, Dict[str, Any]] = {}
        for choice in resolved_value_choices or []:
            if choice.get("type") == "value":
                lit = str(choice.get("matched_term") or "").strip().lower()
                if lit:
                    resolved_by_literal[lit] = choice
                    outcome.resolved_filters.append({
                        "literal": choice.get("matched_term"),
                        "table_name": choice.get("table"),
                        "column_name": choice.get("column"),
                        "stored_value": choice.get("stored_value"),
                        "score": 1.0,
                        "match_type": "user_confirmed",
                    })
                    if choice.get("save_synonym", True) and choice.get("stored_value"):
                        await self.save_learned_value_synonym(
                            kb_id=kb_id,
                            table_name=str(choice.get("table") or ""),
                            column_name=str(choice.get("column") or ""),
                            stored_value=str(choice.get("stored_value") or ""),
                            phrase=str(choice.get("matched_term") or ""),
                        )

        col_pairs = [
            (c.get("table_name", ""), c.get("column_name", ""))
            for c in (shortlist_columns or [])
            if c.get("table_name") and c.get("column_name")
        ]
        cfg_map = await self.get_column_value_configs(kb_id=kb_id, target_columns=col_pairs or None)

        known_tokens: Set[str] = set()
        for c in (shortlist_columns or []):
            known_tokens.add(str(c.get("table_name", "")).lower())
            known_tokens.add(str(c.get("column_name", "")).lower())

        literals = extract_literal_candidates(question, known_column_tokens=known_tokens)
        q_lower = question.lower()

        for lit in literals[:6]:
            if lit.lower() in resolved_by_literal:
                continue

            # Check identifier normalization if literal looks like a spaced/coded identifier
            norm_id = normalize_identifier(lit)
            if len(norm_id) >= 6 and any(ch.isdigit() for ch in norm_id):
                id_cols = [cfg for cfg in cfg_map.values() if cfg["method"] == "identifier"]
                if id_cols:
                    outcome.resolved_filters.append({
                        "literal": lit,
                        "table_name": id_cols[0]["table_name"],
                        "column_name": id_cols[0]["column_name"],
                        "stored_value": norm_id,
                        "normalized_identifier": True,
                        "score": 1.0,
                        "match_type": "identifier",
                    })
                    continue

            hits = await self.search_value_index(kb_id=kb_id, literal=lit, limit=5)
            if not hits:
                continue

            # Check if same value exists in two different columns (e.g. "Chennai" in branch vs city)
            distinct_cols = {(h.table_name.lower(), h.column_name.lower()) for h in hits if h.score >= 0.75}
            if len(distinct_cols) > 1:
                # Use adjacent word in question (e.g. "Chennai branch")
                adj_match = next(
                    (
                        h for h in hits
                        if (
                            h.column_name.lower().replace("_name", "") in q_lower
                            and re.search(rf"\b{re.escape(lit.lower())}\s+{re.escape(h.column_name.lower().replace('_name', ''))}\b", q_lower)
                        )
                    ),
                    None,
                )
                if adj_match:
                    hits = [adj_match]
                else:
                    outcome.ambiguous_value = {
                        "literal": lit,
                        "message": f"'{lit}' matches multiple columns. Which one did you mean?",
                        "candidates": [h.to_dict() for h in hits[:4]],
                    }
                    break

            best = hits[0]
            col_cfg = cfg_map.get((best.table_name.lower(), best.column_name.lower()), {})
            auto_thresh = col_cfg.get("auto_apply_threshold", 0.85)
            ask_thresh = col_cfg.get("ask_user_min_threshold", 0.50)

            if best.score >= auto_thresh:
                outcome.resolved_filters.append({
                    "literal": lit,
                    "table_name": best.table_name,
                    "column_name": best.column_name,
                    "stored_value": best.stored_value,
                    "meaning": best.meaning,
                    "score": best.score,
                    "match_type": best.match_type,
                })
                label = f"{best.meaning} ('{best.stored_value}')" if best.meaning else f"'{best.stored_value}'"
                outcome.notices.append(f"{lit} -> {best.table_name}.{best.column_name}: {label}")
            elif best.score >= ask_thresh:
                outcome.ambiguous_value = {
                    "literal": lit,
                    "message": f"Did you mean one of these values for '{lit}'?",
                    "candidates": [h.to_dict() for h in hits[:4]],
                }
                break
            else:
                outcome.unmatched_values.append({
                    "literal": lit,
                    "closest": [h.to_dict() for h in hits[:3]],
                })

        return outcome
