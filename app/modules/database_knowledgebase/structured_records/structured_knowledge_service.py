"""Phase 3: StructuredKnowledgeService — Hybrid Retrieval, 3-State Live Verification &
8-Layer Resource-Bounded Analytical SQL Execution.

Enforces:
- Strict Tenant + Agent ownership verification + PostgreSQL RLS context
- Stage 1: Exact business-key lookup + pgvector/tsvector RRF + allowlisted SQL
- Stage 2: 3-state live PG verification (LIVE_VERIFIED, STALE_FALLBACK,
  SOURCE_MISSING_OR_DELETED) + TicketEvidenceVerifier resolution quality gate
- 8-layer analytical SQL resource controls (SQLSecurityPolicyEngine AST/allowlist,
  EXPLAIN cost gate, READ ONLY txn, statement_timeout, bounded pool, max_rows,
  and disconnect cancellation).
"""

import asyncio
from collections import Counter
from datetime import datetime, timezone
import logging
import math
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple
import uuid

from openai import AsyncOpenAI
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.embeddings import EmbeddingGenerator
from app.modules.database_knowledgebase.models.database_knowledgebase import DatabaseKnowledgebase
from app.modules.database_knowledgebase.models.structured_sync import (
    DBStructuredRecord,
    DBSyncCheckpoint,
)
from app.modules.database_knowledgebase.observability.logger import AuditEventNames, DatabaseAuditLogger
from app.modules.database_knowledgebase.schemas.canonical import (
    ColumnDataType,
    ColumnSchema,
    DatabaseSchema,
    PrimaryKeySchema,
    SchemaInfo,
    TableSchema,
)
from app.modules.database_knowledgebase.retrieval.retriever import SchemaRetrievalResult
from app.modules.database_knowledgebase.retrieval.scorer import TableRetrievalScore
from app.modules.database_knowledgebase.security.boundary import wrap_untrusted_metadata
from app.modules.database_knowledgebase.sql_security.policy import SQLSecurityPolicyEngine
from .html_normalizer import HTMLNormalizer, calculate_source_checksum
from .phase0_engine import _char_ngrams, _cosine_counter, tokenize_normalized
from .profile import StructuredEntityProfile, quote_sql_identifier
from .sync_engine import AsyncPGSourceAdapter, SourceDatabaseAdapter, _ensure_utc
from .verifier import (
    EffectiveTicketState,
    FreshnessStatus,
    ResolutionQuality,
    TicketEvidence,
    TicketEvidenceVerifier,
)

logger = logging.getLogger(__name__)
settings = get_settings()

EmbedOneFn = Callable[[str], Awaitable[List[float]]]
SQLGenFn = Callable[[str, str, StructuredEntityProfile], Awaitable[str]]

_TICKET_ID_RE = re.compile(r"\b((?:INC|SR|CHG|PRB)-\d+)\b", re.IGNORECASE)


class AnalyticalSQLResult(BaseModel):
    """Structured result from resource-bounded analytical SQL execution."""

    executed: bool = False
    sql: Optional[str] = None
    columns: List[str] = Field(default_factory=list)
    rows: List[Dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    estimated_cost: Optional[float] = None
    error: Optional[str] = None


class StructuredEvidenceResult(BaseModel):
    """Standardized output contract returned by StructuredKnowledgeService."""

    query: str
    agent_id: str
    tenant_id: str
    db_kb_ids: List[str] = Field(default_factory=list)
    ticket_evidence: List[TicketEvidence] = Field(default_factory=list)
    analytical_sql: Optional[AnalyticalSQLResult] = None
    freshness_warnings: List[str] = Field(default_factory=list)
    missing_ticket_notices: List[str] = Field(default_factory=list)
    source_citations: List[Dict[str, Any]] = Field(default_factory=list)
    duckdb_context_text: str = ""


def _profile_to_canonical_and_retrieval(
    profile: StructuredEntityProfile,
) -> Tuple[DatabaseSchema, SchemaRetrievalResult]:
    """Build strict allowlist DatabaseSchema & SchemaRetrievalResult from entity profile."""
    allowed_cols = profile.allowed_non_pii_columns()
    all_known_cols = list(dict.fromkeys(allowed_cols + list(profile.pii_blocked_columns)))
    cols_map: Dict[str, ColumnSchema] = {}
    for idx, col in enumerate(all_known_cols, start=1):
        is_pk = col.lower() == profile.primary_key.lower()
        is_pii = col.lower() in {p.lower() for p in profile.pii_blocked_columns}
        cols_map[col] = ColumnSchema(
            name=col,
            data_type=ColumnDataType.TEXT,
            raw_data_type="text",
            is_nullable=not is_pk,
            is_primary_key=is_pk,
            ordinal_position=idx,
            classification="RESTRICTED" if is_pii else "GENERAL",
            default_projection=not is_pii,
        )

    tbl_schema = TableSchema(
        schema_name=profile.schema_name,
        table_name=profile.table_name,
        table_type="TABLE",
        columns=cols_map,
        primary_key=PrimaryKeySchema(
            name=f"pk_{profile.table_name}",
            constrained_columns=[profile.primary_key],
        ),
    )
    db_schema = DatabaseSchema(
        database_name="client_db",
        database_type="postgresql",
        schemas={
            profile.schema_name: SchemaInfo(
                schema_name=profile.schema_name,
                tables={profile.table_name: tbl_schema},
            )
        },
        fingerprint="profile-allowlist",
    )
    retrieval_res = SchemaRetrievalResult(
        database_name="client_db",
        database_type="postgresql",
        schema_version="profile-allowlist",
        retrieved_tables=[tbl_schema],
        retrieval_scores={
            profile.table_name: TableRetrievalScore(
                schema_name=profile.schema_name,
                table_name=profile.table_name,
                final_score=1.0,
            )
        },
        join_paths=[],
        overall_confidence=1.0,
        untrusted_boundary_text="",
    )
    return db_schema, retrieval_res


class ResourceBoundedSQLExecutor:
    """8-layer safeguarded SQL validator and bounded-pool executor."""

    _pools: Dict[str, Any] = {}
    _pool_lock = asyncio.Lock()

    def __init__(
        self,
        *,
        statement_timeout_ms: int = 5000,
        exec_timeout_seconds: float = 6.0,
        max_rows: int = 200,
        max_explain_cost: float = 250000.0,
        max_explain_rows: int = 500000,
    ):
        self.statement_timeout_ms = statement_timeout_ms
        self.exec_timeout_seconds = exec_timeout_seconds
        self.max_rows = max_rows
        self.max_explain_cost = max_explain_cost
        self.max_explain_rows = max_explain_rows

    @classmethod
    async def get_bounded_pool(cls, kb_id: str, params: Dict[str, Any]):
        import asyncpg
        async with cls._pool_lock:
            pool = cls._pools.get(kb_id)
            if pool is None or getattr(pool, "_closed", False):
                ssl_ctx = None
                if params.get("ssl_mode") in ("require", "prefer"):
                    import ssl
                    ssl_ctx = ssl.create_default_context()
                    ssl_ctx.check_hostname = False
                    ssl_ctx.verify_mode = ssl.CERT_NONE
                pool = await asyncpg.create_pool(
                    host=params["host"],
                    port=params["port"],
                    database=params["database"],
                    user=params["user"],
                    password=params["password"],
                    min_size=1,
                    max_size=5,
                    timeout=2.5,
                    max_inactive_connection_lifetime=300.0,
                    ssl=ssl_ctx,
                )
                cls._pools[kb_id] = pool
            return pool

    @staticmethod
    def validate_sql_against_profile(
        *,
        sql_text: str,
        profile: StructuredEntityProfile,
        tenant_id: str,
        kb_id: str,
        query_id: str,
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """Validate SQL via SQLSecurityPolicyEngine with per-KB table/column allowlists & PII denylist."""
        import sqlglot
        from sqlglot import exp as sg_exp

        # Rewrite COUNT(*) -> COUNT(<primary_key>) in AST so SQLSecurityPolicyEngine's
        # wildcard PII guard blocks SELECT * while allowing COUNT(*) aggregations.
        rewritten_sql = sql_text
        try:
            parsed = sqlglot.parse_one(sql_text, read="postgres")
            changed = False
            for count_node in parsed.find_all(sg_exp.Count):
                if isinstance(count_node.this, sg_exp.Star):
                    count_node.set("this", sg_exp.column(profile.primary_key))
                    changed = True
            if changed:
                rewritten_sql = parsed.sql(dialect="postgres")
        except Exception:
            rewritten_sql = sql_text

        canonical_schema, retrieval_res = _profile_to_canonical_and_retrieval(profile)
        overrides = {
            "allowed_tables": [profile.table_name],
            "allowed_columns": profile.allowed_non_pii_columns(),
            "denied_columns": profile.pii_blocked_columns,
        }
        validation = SQLSecurityPolicyEngine.validate_sql(
            sql_text=rewritten_sql,
            canonical_schema=canonical_schema,
            retrieval_result=retrieval_res,
            security_overrides=overrides,
            audit_context={
                "query_id": query_id,
                "tenant_id": tenant_id,
                "knowledgebase_id": kb_id,
            },
            dialect="postgres",
        )
        if not validation.is_valid:
            msg = "; ".join(e.message for e in validation.errors)
            return False, None, msg
        return True, validation.sanitized_sql, None

    async def execute_validated_sql(
        self,
        *,
        kb_id: str,
        encrypted_credentials: str,
        profile: StructuredEntityProfile,
        sql_text: str,
        tenant_id: str,
        query_id: str,
    ) -> AnalyticalSQLResult:
        """Validate AST + EXPLAIN cost ceiling + READ ONLY bounded execution."""
        is_valid, sanitized_sql, err_msg = self.validate_sql_against_profile(
            sql_text=sql_text,
            profile=profile,
            tenant_id=tenant_id,
            kb_id=kb_id,
            query_id=query_id,
        )
        if not is_valid or not sanitized_sql:
            return AnalyticalSQLResult(executed=False, sql=sql_text, error=f"Security policy rejected SQL: {err_msg}")

        params = AsyncPGSourceAdapter(encrypted_credentials)._decrypt_params()
        pool = await self.get_bounded_pool(kb_id, params)

        async def _run() -> AnalyticalSQLResult:
            async with pool.acquire(timeout=2.5) as conn:
                backend_pid = conn.get_server_pid() if hasattr(conn, "get_server_pid") else None
                try:
                    async with conn.transaction(readonly=True):
                        await conn.execute(
                            f"SET LOCAL statement_timeout = '{int(self.statement_timeout_ms)}';"
                        )
                        # Pre-execution EXPLAIN cost & row-scan ceiling
                        explain_raw = await conn.fetchval(f"EXPLAIN (FORMAT JSON) {sanitized_sql}")
                        est_cost = None
                        if explain_raw:
                            import json
                            plan_list = json.loads(explain_raw) if isinstance(explain_raw, str) else explain_raw
                            root_plan = (plan_list[0] or {}).get("Plan", {}) if plan_list else {}
                            est_cost = float(root_plan.get("Total Cost", 0.0) or 0.0)
                            est_rows = float(root_plan.get("Plan Rows", 0.0) or 0.0)
                            if est_cost > self.max_explain_cost or est_rows > self.max_explain_rows:
                                return AnalyticalSQLResult(
                                    executed=False,
                                    sql=sanitized_sql,
                                    estimated_cost=est_cost,
                                    error=(
                                        "Query exceeds safe analytical scan ceiling. "
                                        "Please narrow by date range, branch, status, or category."
                                    ),
                                )

                        records = await conn.fetch(sanitized_sql)
                        truncated = len(records) > self.max_rows
                        capped = records[: self.max_rows]
                        cols = list(capped[0].keys()) if capped else []
                        rows = [
                            {
                                k: (v if isinstance(v, (int, float, bool, type(None))) else str(v))
                                for k, v in dict(r).items()
                            }
                            for r in capped
                        ]
                        return AnalyticalSQLResult(
                            executed=True,
                            sql=sanitized_sql,
                            columns=cols,
                            rows=rows,
                            row_count=len(rows),
                            truncated=truncated,
                            estimated_cost=est_cost,
                        )
                except asyncio.CancelledError:
                    # Propagate cancellation to terminate active backend query cleanly
                    if backend_pid:
                        try:
                            await conn.terminate()
                        except Exception:
                            pass
                    raise

        try:
            return await asyncio.wait_for(_run(), timeout=self.exec_timeout_seconds)
        except asyncio.TimeoutError:
            return AnalyticalSQLResult(
                executed=False,
                sql=sanitized_sql,
                error="Analytical database query timed out; please narrow your filter criteria.",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return AnalyticalSQLResult(
                executed=False,
                sql=sanitized_sql,
                error=f"Analytical SQL execution unavailable: {exc}",
            )


class StructuredKnowledgeService:
    """Two-stage structured ticket retriever + 3-state live verifier + analytical SQL."""

    def __init__(
        self,
        db: AsyncSession,
        tenant_id: str | uuid.UUID,
        *,
        embed_one_fn: Optional[EmbedOneFn] = None,
        source_adapter_factory: Optional[Callable[[DatabaseKnowledgebase], SourceDatabaseAdapter]] = None,
        sql_gen_fn: Optional[SQLGenFn] = None,
        sql_executor: Optional[ResourceBoundedSQLExecutor] = None,
        live_verify_timeout_seconds: float = 2.5,
    ):
        self.db = db
        self.tenant_id = uuid.UUID(str(tenant_id))
        self.embed_one_fn = embed_one_fn or (lambda q: EmbeddingGenerator.generate_embedding(q, is_query=True))
        self.source_adapter_factory = source_adapter_factory or (
            lambda kb: AsyncPGSourceAdapter(kb.encrypted_credentials)
        )
        self.sql_gen_fn = sql_gen_fn or self._default_generate_sql
        self.sql_executor = sql_executor or ResourceBoundedSQLExecutor()
        self.live_verify_timeout_seconds = live_verify_timeout_seconds

    async def _ensure_rls_context(self) -> None:
        """Apply transaction-scoped SET LOCAL app.current_tenant on pooled PostgreSQL."""
        if self.db.bind is not None and self.db.bind.dialect.name == "postgresql":
            await self.db.execute(
                text("SELECT set_config('app.current_tenant', :tid, true)"),
                {"tid": str(self.tenant_id)},
            )

    async def _get_agent_db_kbs(self, agent_id: str | uuid.UUID) -> List[DatabaseKnowledgebase]:
        """Strictly verify tenant_id AND agent_id ownership at the service layer."""
        await self._ensure_rls_context()
        agent_uuid = uuid.UUID(str(agent_id))
        stmt = select(DatabaseKnowledgebase).where(
            DatabaseKnowledgebase.tenant_id == self.tenant_id,
            DatabaseKnowledgebase.agent_id == agent_uuid,
            DatabaseKnowledgebase.is_active == True,  # noqa: E712
        )
        return list((await self.db.execute(stmt)).scalars().all())

    @staticmethod
    def _default_profile_for_kb(kb: DatabaseKnowledgebase) -> StructuredEntityProfile:
        raw_settings = kb.settings if isinstance(kb.settings, dict) else {}
        profiles = raw_settings.get("structured_profiles", [])
        if profiles:
            return StructuredEntityProfile(**profiles[0])
        from .profile import default_ticket_profile
        return default_ticket_profile()

    @staticmethod
    def _record_to_verified_evidence(
        rec: DBStructuredRecord,
        profile: StructuredEntityProfile,
        *,
        freshness: FreshnessStatus,
        score: float,
    ) -> TicketEvidence:
        meta = rec.structured_metadata or {}
        raw_row = {
            profile.lifecycle_date_columns.resolved_at: rec.source_resolved_at,
            profile.lifecycle_date_columns.reopened_at: rec.source_reopened_at,
            profile.lifecycle_date_columns.second_resolved_at: rec.source_second_resolved_at,
            profile.record_type_column: rec.record_type,
            profile.group_column: rec.group_code,
            profile.priority_column: rec.priority_code,
            "category": rec.category,
            "sub_category": rec.sub_category,
            "branch_name": rec.branch_name,
        }
        ev = TicketEvidenceVerifier.verify_record(
            profile=profile,
            source_pk=rec.source_pk,
            ticket_num=rec.business_key,
            subject=rec.normalized_subject,
            cleaned_description=rec.normalized_description,
            status_code=rec.status_code,
            resolution_text=rec.normalized_resolution,
            raw_row=raw_row,
            freshness_status=freshness,
            last_synced_at=_ensure_utc(rec.synced_at),
            attachment_filenames=list(meta.get("attachment_filenames_only", [])),
            similarity_score=score,
        )
        ev.db_knowledgebase_id = str(rec.db_knowledgebase_id)
        ev.table_name = rec.table_name
        return ev

    async def _stage1_hybrid_candidates(
        self,
        *,
        kb_ids: List[uuid.UUID],
        query: str,
        ticket_ids: List[str],
        top_n: int = 12,
    ) -> List[Tuple[DBStructuredRecord, float]]:
        """Stage 1 Issue Identification (Exact lookup, PG pgvector+tsvector RRF, or portable fallback)."""
        if ticket_ids:
            upper_ids = [t.upper() for t in ticket_ids]
            stmt = select(DBStructuredRecord).where(
                DBStructuredRecord.tenant_id == self.tenant_id,
                DBStructuredRecord.db_knowledgebase_id.in_(kb_ids),
                DBStructuredRecord.is_deleted == False,  # noqa: E712
                func.upper(DBStructuredRecord.business_key).in_(upper_ids),
            )
            exact_rows = list((await self.db.execute(stmt)).scalars().all())
            if exact_rows:
                return [(r, 1.0) for r in exact_rows]

        is_pg = self.db.bind is not None and self.db.bind.dialect.name == "postgresql"
        if is_pg:
            try:
                q_vec = await self.embed_one_fn(query)
                vec_stmt = (
                    select(
                        DBStructuredRecord,
                        (1 - DBStructuredRecord.embedding.cosine_distance(q_vec)).label("vec_score"),
                    )
                    .where(
                        DBStructuredRecord.tenant_id == self.tenant_id,
                        DBStructuredRecord.db_knowledgebase_id.in_(kb_ids),
                        DBStructuredRecord.is_deleted == False,  # noqa: E712
                        DBStructuredRecord.embedding.isnot(None),
                    )
                    .order_by(DBStructuredRecord.embedding.cosine_distance(q_vec))
                    .limit(20)
                )
                vec_hits = (await self.db.execute(vec_stmt)).all()

                ts_q = func.websearch_to_tsquery("english", query)
                fts_stmt = (
                    select(
                        DBStructuredRecord,
                        func.ts_rank_cd(DBStructuredRecord.search_tsv, ts_q).label("fts_score"),
                    )
                    .where(
                        DBStructuredRecord.tenant_id == self.tenant_id,
                        DBStructuredRecord.db_knowledgebase_id.in_(kb_ids),
                        DBStructuredRecord.is_deleted == False,  # noqa: E712
                        DBStructuredRecord.search_tsv.op("@@")(ts_q),
                    )
                    .order_by(func.ts_rank_cd(DBStructuredRecord.search_tsv, ts_q).desc())
                    .limit(20)
                )
                fts_hits = (await self.db.execute(fts_stmt)).all()

                rrf_k = 10.0
                scores: Dict[uuid.UUID, float] = {}
                rec_map: Dict[uuid.UUID, DBStructuredRecord] = {}
                for rank, (rec, sc) in enumerate(vec_hits, start=1):
                    rec_map[rec.id] = rec
                    scores[rec.id] = scores.get(rec.id, 0.0) + 1.0 / (rrf_k + rank) + 0.1 * float(sc or 0.0)
                for rank, (rec, sc) in enumerate(fts_hits, start=1):
                    rec_map[rec.id] = rec
                    scores[rec.id] = scores.get(rec.id, 0.0) + 1.0 / (rrf_k + rank) + 0.05 * float(sc or 0.0)

                if scores:
                    ranked_ids = sorted(scores.keys(), key=lambda rid: scores[rid], reverse=True)[:top_n]
                    return [(rec_map[rid], scores[rid]) for rid in ranked_ids]
            except Exception as pg_err:
                logger.warning(f"[StructuredKnowledgeService] PG hybrid query fallback to in-memory scorer: {pg_err}")

        # Portable SQLite/in-memory RRF scorer over active mirror records
        stmt = select(DBStructuredRecord).where(
            DBStructuredRecord.tenant_id == self.tenant_id,
            DBStructuredRecord.db_knowledgebase_id.in_(kb_ids),
            DBStructuredRecord.is_deleted == False,  # noqa: E712
        )
        all_records = list((await self.db.execute(stmt)).scalars().all())
        if not all_records:
            return []

        q_tokens = Counter(tokenize_normalized(query))
        q_ngrams = _char_ngrams(query)
        doc_freq: Counter = Counter()
        rec_sem_tokens: Dict[uuid.UUID, Counter] = {}
        rec_fts_tokens: Dict[uuid.UUID, Counter] = {}
        for r in all_records:
            sem_txt = r.embedding_text or f"{r.normalized_subject} {r.normalized_description}"
            fts_txt = f"{r.business_key} {r.normalized_subject} {r.normalized_description} {r.normalized_resolution} {r.branch_name or ''} {r.category or ''}"
            st = Counter(tokenize_normalized(sem_txt))
            ft = Counter(tokenize_normalized(fts_txt))
            rec_sem_tokens[r.id] = st
            rec_fts_tokens[r.id] = ft
            for tok in set(ft.keys()):
                doc_freq[tok] += 1

        total_docs = max(len(all_records), 1)
        idf = {tok: math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5)) for tok, df in doc_freq.items()}
        q_vec = Counter({t: c * idf.get(t, 1.0) for t, c in q_tokens.items()})

        sem_scores: List[Tuple[DBStructuredRecord, float]] = []
        fts_scores: List[Tuple[DBStructuredRecord, float]] = []
        for r in all_records:
            r_vec = Counter({t: c * idf.get(t, 1.0) for t, c in rec_sem_tokens[r.id].items()})
            tok_sim = _cosine_counter(q_vec, r_vec)
            ng_sim = _cosine_counter(q_ngrams, _char_ngrams(f"{r.normalized_subject} {r.normalized_description}"))
            sem_sc = 0.75 * tok_sim + 0.25 * ng_sim
            sem_scores.append((r, sem_sc))

            fts_sc = sum(min(rec_fts_tokens[r.id][t], 3) * idf.get(t, 1.0) for t in q_tokens if t in rec_fts_tokens[r.id])
            if r.branch_name and r.branch_name.lower() in query.lower():
                fts_sc += 1.5
            fts_scores.append((r, fts_sc))

        sem_ranked = sorted(sem_scores, key=lambda x: x[1], reverse=True)
        fts_ranked = sorted(fts_scores, key=lambda x: x[1], reverse=True)
        rrf_k = 10.0
        rrf_map: Dict[uuid.UUID, float] = {}
        sem_map = {r.id: s for r, s in sem_ranked}
        fts_map = {r.id: s for r, s in fts_ranked}
        for rank, (r, s) in enumerate(sem_ranked, start=1):
            if s > 0:
                rrf_map[r.id] = rrf_map.get(r.id, 0.0) + 1.0 / (rrf_k + rank)
        for rank, (r, s) in enumerate(fts_ranked, start=1):
            if s > 0:
                rrf_map[r.id] = rrf_map.get(r.id, 0.0) + 1.0 / (rrf_k + rank)

        rec_by_id = {r.id: r for r in all_records}
        filtered_ids = [
            rid for rid, score in rrf_map.items()
            if score > 0 and (sem_map.get(rid, 0.0) >= 0.04 or fts_map.get(rid, 0.0) >= 0.5)
        ]
        ranked_ids = sorted(filtered_ids, key=lambda rid: rrf_map[rid] + 0.35 * sem_map[rid], reverse=True)[:top_n]
        return [(rec_by_id[rid], rrf_map[rid] + 0.35 * sem_map[rid]) for rid in ranked_ids]

    async def _stage2_live_verify(
        self,
        *,
        kb: DatabaseKnowledgebase,
        profile: StructuredEntityProfile,
        candidates: List[Tuple[DBStructuredRecord, float]],
        explicit_ticket_ids: List[str],
    ) -> Tuple[List[TicketEvidence], List[str], List[str]]:
        """Stage 2: 3-state live read-through check against client PG + TicketEvidenceVerifier."""
        if not candidates:
            return [], [], []

        source_pks = [rec.source_pk for rec, _ in candidates]
        adapter = self.source_adapter_factory(kb)
        live_rows_by_pk: Dict[str, Dict[str, Any]] = {}
        live_ok = False
        freshness_warnings: List[str] = []
        missing_notices: List[str] = []

        try:
            fetched = await asyncio.wait_for(
                adapter.fetch_by_pks(profile, source_pks),
                timeout=self.live_verify_timeout_seconds,
            )
            live_ok = True
            for row in fetched:
                pk_val = str(row.get(profile.primary_key, "")).strip()
                if pk_val:
                    live_rows_by_pk[pk_val] = row
        except Exception as live_err:
            logger.warning(f"[StructuredKnowledgeService] Live PG verification unavailable for KB {kb.id}: {live_err}")
            live_ok = False

        verified_list: List[TicketEvidence] = []
        explicit_set = {t.upper() for t in explicit_ticket_ids}

        if not live_ok:
            # STALE_FALLBACK: must explicitly warn with last_synced_at
            sync_timestamps = [
                _ensure_utc(rec.synced_at) for rec, _ in candidates if rec.synced_at is not None
            ]
            latest_sync = max(sync_timestamps) if sync_timestamps else None
            ts_str = latest_sync.isoformat() if latest_sync else "unknown timestamp"
            freshness_warnings.append(
                f"Live database verification is currently unavailable; showing cached ticket data last synchronized at {ts_str}."
            )
            for rec, score in candidates:
                verified_list.append(
                    self._record_to_verified_evidence(
                        rec,
                        profile,
                        freshness=FreshnessStatus.STALE_FALLBACK,
                        score=score,
                    )
                )
            return verified_list, freshness_warnings, missing_notices

        # LIVE_VERIFIED or SOURCE_MISSING_OR_DELETED
        now = datetime.now(timezone.utc)
        for rec, score in candidates:
            live_row = live_rows_by_pk.get(rec.source_pk)
            if live_row is None:
                # Ticket missing/hard-deleted in authoritative source PG
                rec.is_deleted = True
                if rec.business_key.upper() in explicit_set:
                    missing_notices.append(
                        f"Ticket {rec.business_key} is no longer active or was deleted in the live source database."
                    )
                continue

            # Re-verify using LIVE fields from client PostgreSQL
            pii_blocked = {c.lower() for c in profile.pii_blocked_columns}
            sanitized_live = {k: v for k, v in live_row.items() if k and k.lower() not in pii_blocked}
            raw_subj = str(sanitized_live.get(profile.subject_column) or "")
            subject = HTMLNormalizer.clean_html(raw_subj) if ("<" in raw_subj and ">" in raw_subj) else HTMLNormalizer._clean_plain_text(raw_subj)
            cleaned_desc = HTMLNormalizer.coalesce_description(sanitized_live, profile)
            res_col = profile.resolution_columns[0]
            raw_res = sanitized_live.get(res_col) or ""
            raw_res_str = str(raw_res)
            cleaned_res = (
                "" if raw_res_str.strip().upper() == "NULL"
                else (HTMLNormalizer.clean_html(raw_res_str) if ("<" in raw_res_str and ">" in raw_res_str) else HTMLNormalizer._clean_plain_text(raw_res_str))
            )
            status_code = str(sanitized_live.get(profile.status_column) or "").strip()
            attachments = HTMLNormalizer.extract_attachment_filenames(sanitized_live.get("attachment_file_paths"))

            ev = TicketEvidenceVerifier.verify_record(
                profile=profile,
                source_pk=rec.source_pk,
                ticket_num=str(sanitized_live.get(profile.business_key) or rec.business_key).strip().upper(),
                subject=subject,
                cleaned_description=cleaned_desc,
                status_code=status_code,
                resolution_text=cleaned_res,
                raw_row=sanitized_live,
                freshness_status=FreshnessStatus.LIVE_VERIFIED,
                last_synced_at=now,
                attachment_filenames=attachments,
                similarity_score=score,
            )
            ev.db_knowledgebase_id = str(kb.id)
            ev.table_name = profile.table_name

            # Patch mirror record asynchronously/in-session if live source drifted
            live_checksum = calculate_source_checksum(sanitized_live, profile)
            if live_checksum != rec.source_row_checksum:
                rec.status_code = status_code
                rec.mapped_status = ev.mapped_status
                rec.effective_state = ev.effective_state.value
                rec.resolution_quality = ev.resolution_quality.value
                rec.normalized_subject = subject
                rec.normalized_description = cleaned_desc
                rec.normalized_resolution = cleaned_res
                rec.source_row_checksum = live_checksum
                rec.synced_at = now

            verified_list.append(ev)

        if any(live_rows_by_pk.get(rec.source_pk) is None or calculate_source_checksum(
            {k: v for k, v in live_rows_by_pk[rec.source_pk].items() if k and k.lower() not in {c.lower() for c in profile.pii_blocked_columns}},
            profile,
        ) != rec.source_row_checksum for rec, _ in candidates if rec.source_pk in live_rows_by_pk or True):
            try:
                await self.db.commit()
            except Exception:
                await self.db.rollback()

        return verified_list, freshness_warnings, missing_notices

    @staticmethod
    async def _default_generate_sql(
        question: str,
        profile_context: str,
        profile: StructuredEntityProfile,
    ) -> str:
        """Dynamic profile-driven PostgreSQL SQL generator (no hardcoded OpenProject assumptions)."""
        client = AsyncOpenAI(
            api_key=settings.deepinfra_api_key or "anonymous",
            base_url=settings.deepinfra_api_url or "https://api.deepinfra.com/v1/openai",
            timeout=30.0,
        )
        status_hint = ", ".join(
            f"{code}={defn.label}" for code, defn in profile.status_mapping.items()
        )
        system_prompt = (
            "Generate a single read-only PostgreSQL SELECT query.\n"
            "Rules:\n"
            "1. Query ONLY the allowlisted table and columns inside <untrusted_database_schema>.\n"
            "2. Never select PII columns, never use SELECT *, and always include LIMIT 50 (unless single scalar COUNT).\n"
            "3. Status mapping reference: " + (status_hint or "use exact status_code values") + ".\n"
            "4. Return raw SQL only with no markdown fences or commentary."
        )
        resp = await client.chat.completions.create(
            model=getattr(settings, "sql_generation_model", "deepseek-ai/DeepSeek-V4-Flash"),
            temperature=0.0,
            max_tokens=256,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"{profile_context}\n\nQuestion: {question}\nSQL:"},
            ],
        )
        sql = (resp.choices[0].message.content or "").strip()
        if sql.startswith("```"):
            sql = re.sub(r"^```(?:sql|postgresql)?\s*", "", sql, flags=re.IGNORECASE)
            sql = re.sub(r"\s*```$", "", sql).strip()
        return sql

    async def retrieve(
        self,
        *,
        query: str,
        agent_id: str | uuid.UUID,
        user_id: Optional[str] = None,
        operations: Optional[List[str]] = None,
        ticket_ids: Optional[List[str]] = None,
        top_k: int = 5,
    ) -> StructuredEvidenceResult:
        """Execute Stage 1 retrieval, Stage 2 live verification, and audit logging."""
        query_id = str(uuid.uuid4())
        ops = set(operations or ["SEARCH_SIMILAR_TICKETS", "CHECK_RESOLUTION"])
        explicit_ids = [t.upper() for t in (ticket_ids or _TICKET_ID_RE.findall(query))]

        db_kbs = await self._get_agent_db_kbs(agent_id)
        if not db_kbs:
            return StructuredEvidenceResult(
                query=query,
                agent_id=str(agent_id),
                tenant_id=str(self.tenant_id),
            )

        primary_kb = db_kbs[0]
        DatabaseAuditLogger.emit_event(
            event_name=AuditEventNames.QUERY_STARTED,
            query_id=query_id,
            tenant_id=self.tenant_id,
            knowledgebase_id=primary_kb.id,
            data={"agent_id": str(agent_id), "operations": list(ops)},
        )

        # Path C: Analytical SQL when requested
        analytical_result: Optional[AnalyticalSQLResult] = None
        if "RUN_SQL_AGGREGATION" in ops:
            profile = self._default_profile_for_kb(primary_kb)
            allowed_cols = ", ".join(profile.allowed_non_pii_columns())
            schema_doc = wrap_untrusted_metadata(
                f"Table: {profile.qualified_table()}\n"
                f"Primary Key: {profile.primary_key}\n"
                f"Business Key: {profile.business_key}\n"
                f"Allowed Columns: {allowed_cols}"
            )
            candidate_sql = await self.sql_gen_fn(query, schema_doc, profile)
            analytical_result = await self.sql_executor.execute_validated_sql(
                kb_id=str(primary_kb.id),
                encrypted_credentials=primary_kb.encrypted_credentials,
                profile=profile,
                sql_text=candidate_sql,
                tenant_id=str(self.tenant_id),
                query_id=query_id,
            )

        # Stage 1 + Stage 2: Issue Matching + Live Verification
        all_verified: List[TicketEvidence] = []
        all_warnings: List[str] = []
        all_missing: List[str] = []

        if ops & {"EXACT_TICKET_LOOKUP", "SEARCH_SIMILAR_TICKETS", "CHECK_RESOLUTION"} or not analytical_result:
            kb_map = {kb.id: kb for kb in db_kbs}
            candidates = await self._stage1_hybrid_candidates(
                kb_ids=list(kb_map.keys()),
                query=query,
                ticket_ids=explicit_ids,
                top_n=max(top_k * 2, 6),
            )

            # Group candidates by KB for per-KB live verification
            by_kb: Dict[uuid.UUID, List[Tuple[DBStructuredRecord, float]]] = {}
            for rec, sc in candidates:
                by_kb.setdefault(rec.db_knowledgebase_id, []).append((rec, sc))

            for kb_uuid, kb_cands in by_kb.items():
                kb_obj = kb_map[kb_uuid]
                prof = self._default_profile_for_kb(kb_obj)
                verified, warns, missing = await self._stage2_live_verify(
                    kb=kb_obj,
                    profile=prof,
                    candidates=kb_cands[:5],  # Cap live verification at Top-5 per KB
                    explicit_ticket_ids=explicit_ids,
                )
                all_verified.extend(verified)
                all_warnings.extend(warns)
                all_missing.extend(missing)

        # Two-stage ranking: issue relevance primary, verified usable outcome tie-breaker
        def _rank_key(ev: TicketEvidence) -> float:
            bonus = 0.0
            if ev.effective_state == EffectiveTicketState.VERIFIED_RESOLVED:
                if ev.resolution_quality == ResolutionQuality.ACTIONABLE_SPECIFIC:
                    bonus = 0.025
                elif ev.resolution_quality == ResolutionQuality.CONFIRMATION_ONLY:
                    bonus = 0.015
            ev.combined_rank_score = round(ev.similarity_score + bonus, 4)
            return ev.combined_rank_score

        all_verified.sort(key=_rank_key, reverse=True)
        final_tickets = all_verified[:top_k]

        citations = [
            {
                "id": f"ticket_{ev.ticket_num}",
                "source_type": "database_record",
                "kb_id": ev.db_knowledgebase_id,
                "source": f"Ticket {ev.ticket_num}",
                "ticket_num": ev.ticket_num,
                "status_code": ev.status_code,
                "mapped_status": ev.mapped_status,
                "effective_state": ev.effective_state.value,
                "resolution_quality": ev.resolution_quality.value,
                "freshness_status": ev.freshness_status.value,
                "last_synced_at": ev.last_synced_at.isoformat() if ev.last_synced_at else None,
                "subject": ev.subject,
                "cleaned_description": ev.cleaned_description,
                "action_taken_resolution": ev.action_taken_resolution,
                "branch_name": ev.branch_name,
                "resolve_date": ev.resolve_date,
                "supporting_text": f"[{ev.ticket_num}] {ev.subject} | Status: {ev.mapped_status} | Resolution: {ev.action_taken_resolution or 'None recorded'}",
            }
            for ev in final_tickets
        ]

        DatabaseAuditLogger.emit_event(
            event_name=AuditEventNames.QUERY_COMPLETED,
            query_id=query_id,
            tenant_id=self.tenant_id,
            knowledgebase_id=primary_kb.id,
            data={
                "agent_id": str(agent_id),
                "user_id": user_id,
                "tickets_returned": [t.ticket_num for t in final_tickets],
                "freshness": [t.freshness_status.value for t in final_tickets],
            },
        )

        return StructuredEvidenceResult(
            query=query,
            agent_id=str(agent_id),
            tenant_id=str(self.tenant_id),
            db_kb_ids=[str(kb.id) for kb in db_kbs],
            ticket_evidence=final_tickets,
            analytical_sql=analytical_result,
            freshness_warnings=list(dict.fromkeys(all_warnings)),
            missing_ticket_notices=list(dict.fromkeys(all_missing)),
            source_citations=citations,
        )
