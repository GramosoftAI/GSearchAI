"""Live PostgreSQL Synchronization, Recovery & Snapshot Reconciliation Engine.

Implements:
- Pluggable SyncStrategy & KeysetPollingSyncStrategy (zero OFFSET pagination)
- Dynamic SQL builders using StructuredEntityProfile (zero hardcoded 'id')
- Composite (watermark_ts, watermark_pk) cursor + overlap window
- 4-hash gated upsert (zero re-embedding on status/resolution changes)
- Snapshot-consistent (REPEATABLE READ READ ONLY) staging reconciliation with
  canonical SHA-256 source_row_checksum diffing & fail-closed delete guard
- Distributed Redis locking with in-memory fallback + sync lag telemetry
"""

from abc import ABC, abstractmethod
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple
import uuid

from sqlalchemy import and_, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.embeddings import EmbeddingGenerator
from app.modules.database_knowledgebase.models.database_knowledgebase import DatabaseKnowledgebase
from app.modules.database_knowledgebase.models.structured_sync import (
    DBReconcileStage,
    DBStructuredRecord,
    DBSyncCheckpoint,
    DBSyncRun,
)
from app.modules.database_knowledgebase.observability.langfuse_bridge import (
    dbkb_stage_span,
    dbkb_workflow_trace,
    safe_stage_update,
)
from .html_normalizer import HTMLNormalizer, compute_record_hashes, normalize_for_json
from .profile import (
    StructuredEntityProfile,
    quote_sql_identifier,
    validate_sql_identifier,
)
from .verifier import TicketEvidenceVerifier

logger = logging.getLogger(__name__)
settings = get_settings()

EmbedBatchFn = Callable[[List[str]], Awaitable[List[List[float]]]]


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_source_dt(val: Any) -> Optional[datetime]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    s = str(val).strip()
    if not s or s.upper() == "NULL":
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(s, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _build_watermark_expr(profile: StructuredEntityProfile) -> str:
    cols = [quote_sql_identifier(c) for c in profile.watermark_ts_columns]
    if len(cols) == 1:
        return cols[0]
    return f"COALESCE({', '.join(cols)})"


def build_keyset_page_sql(
    profile: StructuredEntityProfile,
    *,
    inclusive_start: bool = False,
) -> str:
    """Build parameterized keyset pagination SELECT strictly using profile identifiers."""
    cols = ", ".join(quote_sql_identifier(c) for c in profile.allowed_non_pii_columns())
    ts_expr = _build_watermark_expr(profile)
    pk_expr = f"{quote_sql_identifier(profile.primary_key)}::text"
    op = ">=" if inclusive_start else ">"
    return (
        f"SELECT {cols} "
        f"FROM {profile.qualified_table()} "
        f"WHERE ({ts_expr}, {pk_expr}) {op} ($1, $2) "
        f"ORDER BY {ts_expr} ASC, {pk_expr} ASC "
        f"LIMIT $3"
    )


def build_fetch_by_pks_sql(profile: StructuredEntityProfile) -> str:
    """Build parameterized WHERE <primary_key>::text = ANY($1) query."""
    cols = ", ".join(quote_sql_identifier(c) for c in profile.allowed_non_pii_columns())
    pk_expr = f"{quote_sql_identifier(profile.primary_key)}::text"
    return f"SELECT {cols} FROM {profile.qualified_table()} WHERE {pk_expr} = ANY($1)"


class SyncLockManager:
    """Distributed Redis lock per DB KB with automatic in-memory asyncio.Lock fallback."""

    _local_locks: Dict[str, asyncio.Lock] = {}

    @classmethod
    def _get_local_lock(cls, key: str) -> asyncio.Lock:
        if key not in cls._local_locks:
            cls._local_locks[key] = asyncio.Lock()
        return cls._local_locks[key]

    @classmethod
    @asynccontextmanager
    async def acquire(cls, kb_id: uuid.UUID, ttl_seconds: int = 900) -> AsyncIterator[None]:
        lock_key = f"db_sync_lock:{kb_id}"
        redis_lock = None
        try:
            import redis.asyncio as aioredis
            if getattr(settings, "redis_url", None):
                client = aioredis.from_url(settings.redis_url, socket_connect_timeout=1.0, socket_timeout=1.5)
                redis_lock = client.lock(lock_key, timeout=ttl_seconds, blocking_timeout=0.5)
                acquired = await redis_lock.acquire()
                if not acquired:
                    await client.aclose()
                    raise RuntimeError(f"Synchronization already in progress for KB {kb_id}")
                try:
                    yield
                finally:
                    try:
                        await redis_lock.release()
                    except Exception:
                        pass
                    await client.aclose()
                return
        except RuntimeError:
            raise
        except Exception as e:
            logger.debug(f"[DBSync] Redis lock unavailable, falling back to local lock: {e}")

        local_lock = cls._get_local_lock(lock_key)
        if local_lock.locked():
            raise RuntimeError(f"Synchronization already in progress for KB {kb_id}")
        async with local_lock:
            yield


class SourceDatabaseAdapter(ABC):
    """Abstract read-only adapter for source PostgreSQL operations."""

    @abstractmethod
    async def fetch_keyset_page(
        self,
        profile: StructuredEntityProfile,
        cursor_ts: datetime,
        cursor_pk: str,
        limit: int,
        *,
        inclusive: bool = False,
        snapshot_conn: Any = None,
    ) -> List[Dict[str, Any]]:
        ...

    @abstractmethod
    async def fetch_by_pks(
        self,
        profile: StructuredEntityProfile,
        source_pks: List[str],
    ) -> List[Dict[str, Any]]:
        ...

    @abstractmethod
    @asynccontextmanager
    async def open_repeatable_read_snapshot(self) -> AsyncIterator[Any]:
        yield None


class AsyncPGSourceAdapter(SourceDatabaseAdapter):
    """Production read-only asyncpg adapter using encrypted DB KB credentials."""

    def __init__(self, encrypted_credentials: str, statement_timeout_ms: int = 30000):
        self.encrypted_credentials = encrypted_credentials
        self.statement_timeout_ms = statement_timeout_ms

    def _decrypt_params(self) -> Dict[str, Any]:
        from app.modules.NEW_DB.connection import CredentialVault
        try:
            cfg = CredentialVault.decrypt_config(self.encrypted_credentials)
            return {
                "host": cfg.host,
                "port": cfg.port,
                "database": cfg.database_name,
                "user": cfg.username,
                "password": cfg.password,
                "ssl_mode": cfg.ssl_mode,
                "timeout": cfg.connection_timeout,
            }
        except Exception:
            from app.modules.database_knowledgebase.security.secrets import get_secret_manager
            cfg2 = get_secret_manager().decrypt_credentials(self.encrypted_credentials)
            return {
                "host": cfg2.host,
                "port": cfg2.port,
                "database": cfg2.database_name,
                "user": cfg2.username,
                "password": cfg2.raw_password,
                "ssl_mode": cfg2.ssl_mode.value,
                "timeout": cfg2.connection_timeout,
            }

    async def _connect(self):
        import asyncpg
        params = self._decrypt_params()
        ssl_ctx = None
        if params["ssl_mode"] in ("require", "prefer"):
            import ssl
            ssl_ctx = ssl.create_default_context()
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE
        raw_timeout = params.get("timeout")
        effective_timeout = None if (raw_timeout is None or int(raw_timeout) <= 0) else float(raw_timeout)
        return await asyncpg.connect(
            host=params["host"],
            port=params["port"],
            database=params["database"],
            user=params["user"],
            password=params["password"],
            timeout=effective_timeout,
            ssl=ssl_ctx,
        )

    async def fetch_keyset_page(
        self,
        profile: StructuredEntityProfile,
        cursor_ts: datetime,
        cursor_pk: str,
        limit: int,
        *,
        inclusive: bool = False,
        snapshot_conn: Any = None,
    ) -> List[Dict[str, Any]]:
        sql = build_keyset_page_sql(profile, inclusive_start=inclusive)
        if snapshot_conn is not None:
            records = await snapshot_conn.fetch(sql, cursor_ts, cursor_pk, limit)
            return [dict(r) for r in records]

        conn = await self._connect()
        try:
            async with conn.transaction(readonly=True):
                await conn.execute(f"SET LOCAL statement_timeout = '{int(self.statement_timeout_ms)}';")
                records = await conn.fetch(sql, cursor_ts, cursor_pk, limit)
                return [dict(r) for r in records]
        finally:
            await conn.close()

    async def fetch_by_pks(
        self,
        profile: StructuredEntityProfile,
        source_pks: List[str],
    ) -> List[Dict[str, Any]]:
        if not source_pks:
            return []
        sql = build_fetch_by_pks_sql(profile)
        conn = await self._connect()
        try:
            async with conn.transaction(readonly=True):
                await conn.execute(f"SET LOCAL statement_timeout = '{int(self.statement_timeout_ms)}';")
                records = await conn.fetch(sql, source_pks)
                return [dict(r) for r in records]
        finally:
            await conn.close()

    async def discover_schema_metadata(self) -> List[Dict[str, Any]]:
        """Discover tables, columns, types, PK/FK relationships, and estimated row counts directly from PostgreSQL."""
        tables_sql = """
            SELECT
                t.table_schema,
                t.table_name,
                GREATEST(COALESCE(c.reltuples, 0)::bigint, 0) AS estimated_rows
            FROM information_schema.tables t
            LEFT JOIN pg_namespace n ON n.nspname = t.table_schema
            LEFT JOIN pg_class c ON c.relnamespace = n.oid AND c.relname = t.table_name
            WHERE t.table_type IN ('BASE TABLE', 'VIEW')
              AND t.table_schema NOT IN ('pg_catalog', 'information_schema')
            ORDER BY estimated_rows DESC, t.table_schema, t.table_name
            LIMIT 100
        """
        cols_sql = """
            SELECT
                table_schema,
                table_name,
                column_name,
                data_type,
                udt_name,
                ordinal_position
            FROM information_schema.columns
            WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
            ORDER BY table_schema, table_name, ordinal_position
        """
        constraints_sql = """
            SELECT
                tc.table_schema,
                tc.table_name,
                tc.constraint_type,
                kcu.column_name,
                ccu.table_schema AS ref_schema,
                ccu.table_name AS ref_table,
                ccu.column_name AS ref_column
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu
              ON tc.constraint_name = kcu.constraint_name
             AND tc.table_schema = kcu.table_schema
            LEFT JOIN information_schema.constraint_column_usage ccu
              ON tc.constraint_name = ccu.constraint_name
             AND tc.table_schema = ccu.table_schema
             AND tc.constraint_type = 'FOREIGN KEY'
            WHERE tc.table_schema NOT IN ('pg_catalog', 'information_schema')
              AND tc.constraint_type IN ('PRIMARY KEY', 'FOREIGN KEY')
        """
        conn = await self._connect()
        try:
            async with conn.transaction(readonly=True):
                await conn.execute(f"SET LOCAL statement_timeout = '{int(self.statement_timeout_ms)}';")
                t_rows = await conn.fetch(tables_sql)
                c_rows = await conn.fetch(cols_sql)
                k_rows = await conn.fetch(constraints_sql)
        finally:
            await conn.close()

        pk_map: Dict[Tuple[str, str], List[str]] = {}
        fk_map: Dict[Tuple[str, str], Dict[str, str]] = {}
        for kr in k_rows:
            key = (kr["table_schema"], kr["table_name"])
            if kr["constraint_type"] == "PRIMARY KEY":
                pk_map.setdefault(key, [])
                if kr["column_name"] not in pk_map[key]:
                    pk_map[key].append(kr["column_name"])
            elif kr["constraint_type"] == "FOREIGN KEY" and kr["ref_table"]:
                fk_map.setdefault(key, {})[kr["column_name"]] = (
                    f"{kr['ref_schema']}.{kr['ref_table']}.{kr['ref_column']}"
                )

        cols_by_tbl: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for cr in c_rows:
            key = (cr["table_schema"], cr["table_name"])
            pks = set(pk_map.get(key, []))
            fks = fk_map.get(key, {})
            cols_by_tbl.setdefault(key, []).append(
                {
                    "name": cr["column_name"],
                    "data_type": cr["data_type"],
                    "udt_name": cr["udt_name"],
                    "is_primary_key": cr["column_name"] in pks,
                    "fk_target": fks.get(cr["column_name"]),
                }
            )

        out: List[Dict[str, Any]] = []
        for tr in t_rows:
            key = (tr["table_schema"], tr["table_name"])
            out.append(
                {
                    "schema_name": tr["table_schema"],
                    "table_name": tr["table_name"],
                    "estimated_rows": int(tr["estimated_rows"] or 0),
                    "columns": cols_by_tbl.get(key, []),
                    "primary_keys": pk_map.get(key, []),
                    "foreign_keys": fk_map.get(key, {}),
                }
            )
        return out

    async def fetch_by_business_keys(
        self,
        profile: StructuredEntityProfile,
        business_keys: List[str],
    ) -> List[Dict[str, Any]]:
        """Fetch live rows matching normalized business keys (e.g., ticket_num = INC-0444) or PKs."""
        if not business_keys:
            return []
        allowed = profile.allowed_non_pii_columns()
        cols = ", ".join(quote_sql_identifier(c) for c in allowed)
        tbl = profile.qualified_table()
        allowed_low = {c.lower(): c for c in allowed}
        id_cols: List[str] = []
        for cand in (profile.business_key, "ticket_code", profile.primary_key):
            if cand and cand.lower() in allowed_low and allowed_low[cand.lower()] not in id_cols:
                id_cols.append(allowed_low[cand.lower()])
        if not id_cols:
            id_cols = [profile.business_key]
        norm_keys = [k.upper().strip() for k in business_keys if k and k.strip()]
        where_sql = " OR ".join(f"UPPER(CAST({quote_sql_identifier(ic)} AS VARCHAR)) = ANY($1)" for ic in id_cols)
        sql = f"SELECT {cols} FROM {tbl} WHERE {where_sql} LIMIT 25"
        conn = await self._connect()
        try:
            async with conn.transaction(readonly=True):
                await conn.execute(f"SET LOCAL statement_timeout = '{int(self.statement_timeout_ms)}';")
                records = await conn.fetch(sql, norm_keys)
                return [dict(r) for r in records]
        finally:
            await conn.close()

    async def search_live_tickets_sql(
        self,
        profile: StructuredEntityProfile,
        search_terms: List[str],
        explicit_ticket_ids: Optional[List[str]] = None,
        limit: int = 150,
        substantive_terms: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Query the external PostgreSQL table directly with SQL WHERE & relevance-ranked ORDER BY (never downloads the full table)."""
        allowed_cols = profile.allowed_non_pii_columns()
        cols = ", ".join(quote_sql_identifier(c) for c in allowed_cols)
        tbl = profile.qualified_table()
        allowed_set = {c.lower(): c for c in allowed_cols}

        order_cand = next(
            (allowed_set[w.lower()] for w in (profile.watermark_ts_columns or []) if w.lower() in allowed_set),
            profile.primary_key,
        )
        order_col = quote_sql_identifier(order_cand)
        st_col = allowed_set.get((profile.status_column or "status_code").lower())
        status_priority = (
            f"CASE WHEN UPPER(CAST({quote_sql_identifier(st_col)} AS VARCHAR)) IN ('GSLSTRES', 'RESOLVED', 'CLOSED', 'GSLSTCLS') THEN 0 ELSE 1 END, "
            if st_col
            else ""
        )

        # Build SQL WHERE clause using schema-discovered text & supporting columns
        if profile.entity_type == "generic_table":
            search_cols = list(allowed_cols[:15])
        else:
            searchable_candidates = [
                profile.business_key,
                profile.subject_column,
                profile.title_column,
                *(profile.description_columns or []),
                *(profile.resolution_columns or []),
                *(profile.category_columns or []),
                *(profile.branch_columns or []),
                profile.group_column,
                profile.priority_column,
                "reason_for_onhold_pending",
            ]
            search_cols = []
            for sc in searchable_candidates:
                if sc and sc.lower() in allowed_set and allowed_set[sc.lower()] not in search_cols:
                    search_cols.append(allowed_set[sc.lower()])

        # Prioritize substantive query terms first so short rare terms (irn, grn, stdn, pos) are never truncated
        substantive_list = [t.strip() for t in (substantive_terms or []) if t and len(t.strip()) >= 2]
        substantive_low = {t.lower() for t in substantive_list}
        extra_terms = [t.strip() for t in (search_terms or []) if t and len(t.strip()) >= 2 and t.lower() not in substantive_low]
        clean_terms = (substantive_list + extra_terms)[:18]
        norm_ids = [t.upper().strip() for t in (explicit_ticket_ids or []) if t and t.strip()]

        if not norm_ids and (not clean_terms or not search_cols):
            return []

        # Weight primary issue columns (subject + description) higher in SQL candidate ranking
        primary_issue_cols: List[str] = []
        for pc in [profile.subject_column, profile.title_column, *(profile.description_columns or [])]:
            if pc and pc.lower() in allowed_set and allowed_set[pc.lower()] not in primary_issue_cols:
                primary_issue_cols.append(allowed_set[pc.lower()])
        if not primary_issue_cols:
            primary_issue_cols = search_cols[:4]

        params: List[Any] = []
        where_parts: List[str] = []
        score_terms: List[str] = []

        if norm_ids:
            params.append(norm_ids)
            p_id = len(params)
            bkey = quote_sql_identifier(profile.business_key)
            where_parts.append(f"UPPER(CAST({bkey} AS VARCHAR)) = ANY(${p_id})")
            score_terms.append(f"CASE WHEN UPPER(CAST({bkey} AS VARCHAR)) = ANY(${p_id}) THEN 100 ELSE 0 END")

        if clean_terms and search_cols:
            term_clauses: List[str] = []
            for term in clean_terms:
                params.append(f"%{term}%")
                p_idx = len(params)
                col_ors = " OR ".join(
                    f"CAST({quote_sql_identifier(sc)} AS TEXT) ILIKE ${p_idx}"
                    for sc in search_cols
                )
                term_clauses.append(f"({col_ors})")
                is_substantive = term.lower() in substantive_low
                w_primary = 4 if is_substantive else 2
                w_any = 2 if is_substantive else 1
                prim_ors = " OR ".join(
                    f"CAST({quote_sql_identifier(pc)} AS TEXT) ILIKE ${p_idx}"
                    for pc in primary_issue_cols
                )
                score_terms.append(
                    f"CASE WHEN ({prim_ors}) THEN {w_primary} WHEN ({col_ors}) THEN {w_any} ELSE 0 END"
                )
            where_parts.append("(" + " OR ".join(term_clauses) + ")")

        where_sql = " OR ".join(where_parts)
        score_sql = " + ".join(score_terms) if score_terms else "0"
        params.append(max(1, min(int(limit), 300)))
        limit_idx = len(params)
        sql = (
            f"SELECT {cols} FROM {tbl} "
            f"WHERE {where_sql} "
            f"ORDER BY ({score_sql}) DESC, {status_priority}{order_col} DESC NULLS LAST "
            f"LIMIT ${limit_idx}"
        )

        conn = await self._connect()
        try:
            async with conn.transaction(readonly=True):
                await conn.execute(f"SET LOCAL statement_timeout = '{int(self.statement_timeout_ms)}';")
                records = await conn.fetch(sql, *params)
                return [dict(r) for r in records]
        finally:
            await conn.close()

    @asynccontextmanager
    async def open_repeatable_read_snapshot(self) -> AsyncIterator[Any]:
        conn = await self._connect()
        try:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                await conn.execute(f"SET LOCAL statement_timeout = '{int(self.statement_timeout_ms)}';")
                yield conn
        finally:
            await conn.close()


class SyncStrategy(ABC):
    """Pluggable sync interface (supports Polling v1 and future Logical CDC v2)."""

    @abstractmethod
    async def sync_initial(
        self,
        kb_id: uuid.UUID,
        profile: StructuredEntityProfile,
        *,
        batch_size: int = 500,
    ) -> Dict[str, Any]:
        ...

    @abstractmethod
    async def sync_incremental(
        self,
        kb_id: uuid.UUID,
        profile: StructuredEntityProfile,
        *,
        batch_size: int = 500,
    ) -> Dict[str, Any]:
        ...

    @abstractmethod
    async def reconcile(
        self,
        kb_id: uuid.UUID,
        profile: StructuredEntityProfile,
        *,
        batch_size: int = 1000,
    ) -> Dict[str, Any]:
        ...


@dataclass
class _PreparedRow:
    source_pk: str
    business_key: str
    record_type: Optional[str]
    status_code: str
    mapped_status: str
    is_resolved_status: bool
    effective_state: str
    resolution_quality: str
    category: Optional[str]
    sub_category: Optional[str]
    sub_sub_category: Optional[str]
    branch_code: Optional[str]
    branch_name: Optional[str]
    group_code: Optional[str]
    priority_code: Optional[str]
    company_code: Optional[str]
    source_created_at: Optional[datetime]
    source_modified_at: Optional[datetime]
    source_resolved_at: Optional[datetime]
    source_reopened_at: Optional[datetime]
    source_second_resolved_at: Optional[datetime]
    normalized_subject: str
    normalized_description: str
    normalized_resolution: str
    structured_metadata: Dict[str, Any]
    embedding_text: str
    fts_text: str
    semantic_hash: str
    fts_hash: str
    metadata_hash: str
    source_row_checksum: str
    embedding_model: str
    normalization_version: str
    status_mapping_version: str


class KeysetPollingSyncStrategy(SyncStrategy):
    """Keyset-paginated sync with overlap window, hash-gated embeddings & MVCC reconciliation."""

    _EPOCH_TS = datetime(1970, 1, 1, tzinfo=timezone.utc)

    def __init__(
        self,
        db: AsyncSession,
        tenant_id: str | uuid.UUID,
        source_adapter: SourceDatabaseAdapter,
        *,
        embed_batch_fn: Optional[EmbedBatchFn] = None,
        embedding_model: Optional[str] = None,
    ):
        self.db = db
        self.tenant_id = uuid.UUID(str(tenant_id))
        self.source = source_adapter
        self.embed_batch_fn = embed_batch_fn or EmbeddingGenerator.generate_embeddings_batch
        self.embedding_model = embedding_model or getattr(settings, "model_embedding", "BAAI/bge-m3")

    async def _get_or_create_checkpoint(
        self,
        kb_id: uuid.UUID,
        profile: StructuredEntityProfile,
    ) -> DBSyncCheckpoint:
        stmt = select(DBSyncCheckpoint).where(
            DBSyncCheckpoint.tenant_id == self.tenant_id,
            DBSyncCheckpoint.db_knowledgebase_id == kb_id,
            DBSyncCheckpoint.schema_name == profile.schema_name,
            DBSyncCheckpoint.table_name == profile.table_name,
        )
        ckpt = (await self.db.execute(stmt)).scalar_one_or_none()
        if not ckpt:
            ckpt = DBSyncCheckpoint(
                id=uuid.uuid4(),
                tenant_id=self.tenant_id,
                db_knowledgebase_id=kb_id,
                schema_name=profile.schema_name,
                table_name=profile.table_name,
                overlap_window_seconds=300,
                active_status="idle",
            )
            self.db.add(ckpt)
            await self.db.flush()
        return ckpt

    def _prepare_row(
        self,
        raw_row: Dict[str, Any],
        profile: StructuredEntityProfile,
    ) -> _PreparedRow:
        pii_blocked = {c.lower() for c in profile.pii_blocked_columns}
        sanitized_row = {k: v for k, v in raw_row.items() if k and k.lower() not in pii_blocked}

        source_pk = str(sanitized_row.get(profile.primary_key, "")).strip()
        business_key = str(sanitized_row.get(profile.business_key, "")).strip().upper() or source_pk
        subject = HTMLNormalizer._clean_plain_text(str(sanitized_row.get(profile.subject_column) or ""))
        cleaned_desc = HTMLNormalizer.coalesce_description(sanitized_row, profile)
        res_col = profile.resolution_columns[0]
        raw_res = sanitized_row.get(res_col) or ""
        cleaned_res = (
            "" if str(raw_res).strip().upper() == "NULL"
            else HTMLNormalizer._clean_plain_text(str(raw_res))
        )
        status_code = str(sanitized_row.get(profile.status_column) or "").strip()
        attachments = HTMLNormalizer.extract_attachment_filenames(sanitized_row.get("attachment_file_paths"))

        verified = TicketEvidenceVerifier.verify_record(
            profile=profile,
            source_pk=source_pk,
            ticket_num=business_key,
            subject=subject,
            cleaned_description=cleaned_desc,
            status_code=status_code,
            resolution_text=cleaned_res,
            raw_row=sanitized_row,
            attachment_filenames=attachments,
        )

        structured_meta = {
            col: normalize_for_json(sanitized_row.get(col))
            for col in profile.filter_allowlist_columns
            if col in sanitized_row
            and col.lower() not in {
                profile.primary_key.lower(),
                profile.business_key.lower(),
                profile.status_column.lower(),
            }
        }
        structured_meta["attachment_filenames_only"] = attachments

        hashes = compute_record_hashes(
            raw_row=sanitized_row,
            profile=profile,
            normalized_subject=subject,
            normalized_description=cleaned_desc,
            normalized_resolution=cleaned_res,
            mapped_status=verified.mapped_status,
            effective_state=verified.effective_state.value,
            resolution_quality=verified.resolution_quality.value,
            structured_metadata=structured_meta,
            embedding_model=self.embedding_model,
        )

        lifecycle = profile.lifecycle_date_columns
        created_dt = _parse_source_dt(sanitized_row.get(lifecycle.created_at))
        modified_dt = _parse_source_dt(sanitized_row.get(lifecycle.modified_at)) or created_dt
        resolved_dt = _parse_source_dt(sanitized_row.get(lifecycle.resolved_at)) if lifecycle.resolved_at else None
        reopened_dt = _parse_source_dt(sanitized_row.get(lifecycle.reopened_at)) if lifecycle.reopened_at else None
        second_res_dt = (
            _parse_source_dt(sanitized_row.get(lifecycle.second_resolved_at))
            if lifecycle.second_resolved_at
            else None
        )

        def _opt(col: Optional[str]) -> Optional[str]:
            if not col:
                return None
            v = sanitized_row.get(col)
            if v is None:
                return None
            s = str(v).strip()
            return None if not s or s.upper() == "NULL" else s

        branch_name = _opt("branch_name") or _opt("branch_location")
        cat = _opt("category")
        sub_cat = _opt("sub_category")

        embedding_text = "\n".join(
            p for p in [
                f"Subject: {subject}",
                f"Type: {_opt(profile.record_type_column) or ''}",
                f"Category: {cat or ''} {sub_cat or ''}".strip(),
                f"Description: {cleaned_desc}",
            ]
            if p.strip()
        )
        fts_text = " ".join(
            p for p in [business_key, subject, cleaned_desc, cleaned_res, branch_name or "", cat or "", sub_cat or ""]
            if p
        )

        status_def = profile.status_mapping.get(status_code)
        return _PreparedRow(
            source_pk=source_pk,
            business_key=business_key,
            record_type=_opt(profile.record_type_column),
            status_code=status_code,
            mapped_status=verified.mapped_status,
            is_resolved_status=bool(status_def and status_def.is_resolved),
            effective_state=verified.effective_state.value,
            resolution_quality=verified.resolution_quality.value,
            category=cat,
            sub_category=sub_cat,
            sub_sub_category=_opt("sub_sub_category"),
            branch_code=_opt("branch_code"),
            branch_name=branch_name,
            group_code=_opt(profile.group_column),
            priority_code=_opt(profile.priority_column),
            company_code=_opt(profile.company_column),
            source_created_at=created_dt,
            source_modified_at=modified_dt,
            source_resolved_at=resolved_dt,
            source_reopened_at=reopened_dt,
            source_second_resolved_at=second_res_dt,
            normalized_subject=subject,
            normalized_description=cleaned_desc,
            normalized_resolution=cleaned_res,
            structured_metadata=structured_meta,
            embedding_text=embedding_text,
            fts_text=fts_text,
            semantic_hash=hashes.semantic_hash,
            fts_hash=hashes.fts_hash,
            metadata_hash=hashes.metadata_hash,
            source_row_checksum=hashes.source_row_checksum,
            embedding_model=self.embedding_model,
            normalization_version=profile.normalization_version,
            status_mapping_version=profile.status_mapping_version,
        )

    async def _upsert_batch(
        self,
        kb_id: uuid.UUID,
        profile: StructuredEntityProfile,
        raw_rows: List[Dict[str, Any]],
        *,
        force_untimestamped: bool = False,
    ) -> Dict[str, int]:
        """Upsert a batch idempotently, calling embedder ONLY when semantic_hash changes."""
        if not raw_rows:
            return {"inserted": 0, "updated": 0, "reembedded": 0, "skipped": 0}

        prepared = [self._prepare_row(r, profile) for r in raw_rows]
        pks = [p.source_pk for p in prepared]

        existing_stmt = select(DBStructuredRecord).where(
            DBStructuredRecord.tenant_id == self.tenant_id,
            DBStructuredRecord.db_knowledgebase_id == kb_id,
            DBStructuredRecord.schema_name == profile.schema_name,
            DBStructuredRecord.table_name == profile.table_name,
            DBStructuredRecord.source_pk.in_(pks),
        )
        existing_rows = {
            r.source_pk: r
            for r in (await self.db.execute(existing_stmt)).scalars().all()
        }

        to_embed: List[_PreparedRow] = []
        to_update_no_embed: List[_PreparedRow] = []
        skipped = 0
        inserted = 0
        updated = 0

        for item in prepared:
            ex = existing_rows.get(item.source_pk)
            if ex is None:
                to_embed.append(item)
                inserted += 1
                continue

            # Guard against out-of-order stale overwrites unless reconciliation forced checksum repair
            ex_mod = _ensure_utc(ex.source_modified_at)
            item_mod = _ensure_utc(item.source_modified_at)
            if (
                not force_untimestamped
                and ex_mod is not None
                and item_mod is not None
                and item_mod < ex_mod
            ):
                skipped += 1
                continue

            hashes_equal = (
                ex.semantic_hash == item.semantic_hash
                and ex.fts_hash == item.fts_hash
                and ex.metadata_hash == item.metadata_hash
                and ex.source_row_checksum == item.source_row_checksum
                and not ex.is_deleted
            )
            if hashes_equal:
                skipped += 1
                continue

            updated += 1
            if ex.semantic_hash != item.semantic_hash or ex.embedding is None:
                to_embed.append(item)
            else:
                to_update_no_embed.append(item)

        # Batch-embed ONLY rows with new or changed semantic_hash
        embeddings_by_pk: Dict[str, List[float]] = {}
        if to_embed:
            texts = [p.embedding_text for p in to_embed]
            vectors = await self.embed_batch_fn(texts)
            for p, vec in zip(to_embed, vectors):
                embeddings_by_pk[p.source_pk] = vec

        now = datetime.now(timezone.utc)
        is_pg = self.db.bind is not None and self.db.bind.dialect.name == "postgresql"

        for item in to_embed + to_update_no_embed:
            ex = existing_rows.get(item.source_pk)
            emb_val = embeddings_by_pk.get(item.source_pk, ex.embedding if ex else None)
            if is_pg:
                stmt = pg_insert(DBStructuredRecord).values(
                    id=uuid.uuid4(),
                    tenant_id=self.tenant_id,
                    db_knowledgebase_id=kb_id,
                    schema_name=profile.schema_name,
                    table_name=profile.table_name,
                    source_pk=item.source_pk,
                    business_key=item.business_key,
                    record_type=item.record_type,
                    status_code=item.status_code,
                    mapped_status=item.mapped_status,
                    is_resolved_status=item.is_resolved_status,
                    effective_state=item.effective_state,
                    resolution_quality=item.resolution_quality,
                    category=item.category,
                    sub_category=item.sub_category,
                    sub_sub_category=item.sub_sub_category,
                    branch_code=item.branch_code,
                    branch_name=item.branch_name,
                    group_code=item.group_code,
                    priority_code=item.priority_code,
                    company_code=item.company_code,
                    source_created_at=item.source_created_at,
                    source_modified_at=item.source_modified_at,
                    source_resolved_at=item.source_resolved_at,
                    source_reopened_at=item.source_reopened_at,
                    source_second_resolved_at=item.source_second_resolved_at,
                    normalized_subject=item.normalized_subject,
                    normalized_description=item.normalized_description,
                    normalized_resolution=item.normalized_resolution,
                    structured_metadata=item.structured_metadata,
                    embedding_text=item.embedding_text,
                    search_tsv=func.to_tsvector("english", item.fts_text),
                    embedding=emb_val,
                    semantic_hash=item.semantic_hash,
                    fts_hash=item.fts_hash,
                    metadata_hash=item.metadata_hash,
                    source_row_checksum=item.source_row_checksum,
                    embedding_model=item.embedding_model,
                    normalization_version=item.normalization_version,
                    status_mapping_version=item.status_mapping_version,
                    is_deleted=False,
                    synced_at=now,
                )
                update_set = {
                    "business_key": stmt.excluded.business_key,
                    "record_type": stmt.excluded.record_type,
                    "status_code": stmt.excluded.status_code,
                    "mapped_status": stmt.excluded.mapped_status,
                    "is_resolved_status": stmt.excluded.is_resolved_status,
                    "effective_state": stmt.excluded.effective_state,
                    "resolution_quality": stmt.excluded.resolution_quality,
                    "category": stmt.excluded.category,
                    "sub_category": stmt.excluded.sub_category,
                    "sub_sub_category": stmt.excluded.sub_sub_category,
                    "branch_code": stmt.excluded.branch_code,
                    "branch_name": stmt.excluded.branch_name,
                    "group_code": stmt.excluded.group_code,
                    "priority_code": stmt.excluded.priority_code,
                    "company_code": stmt.excluded.company_code,
                    "source_created_at": stmt.excluded.source_created_at,
                    "source_modified_at": stmt.excluded.source_modified_at,
                    "source_resolved_at": stmt.excluded.source_resolved_at,
                    "source_reopened_at": stmt.excluded.source_reopened_at,
                    "source_second_resolved_at": stmt.excluded.source_second_resolved_at,
                    "normalized_subject": stmt.excluded.normalized_subject,
                    "normalized_description": stmt.excluded.normalized_description,
                    "normalized_resolution": stmt.excluded.normalized_resolution,
                    "structured_metadata": stmt.excluded.structured_metadata,
                    "embedding_text": stmt.excluded.embedding_text,
                    "search_tsv": stmt.excluded.search_tsv,
                    "embedding": stmt.excluded.embedding,
                    "semantic_hash": stmt.excluded.semantic_hash,
                    "fts_hash": stmt.excluded.fts_hash,
                    "metadata_hash": stmt.excluded.metadata_hash,
                    "source_row_checksum": stmt.excluded.source_row_checksum,
                    "embedding_model": stmt.excluded.embedding_model,
                    "normalization_version": stmt.excluded.normalization_version,
                    "status_mapping_version": stmt.excluded.status_mapping_version,
                    "is_deleted": False,
                    "synced_at": now,
                    "updated_at": now,
                }
                if force_untimestamped:
                    stmt = stmt.on_conflict_do_update(
                        constraint="uq_db_struct_rec_source_pk",
                        set_=update_set,
                    )
                else:
                    stmt = stmt.on_conflict_do_update(
                        constraint="uq_db_struct_rec_source_pk",
                        set_=update_set,
                        where=(
                            func.coalesce(stmt.excluded.source_modified_at, self._EPOCH_TS)
                            >= func.coalesce(DBStructuredRecord.source_modified_at, self._EPOCH_TS)
                        ),
                    )
                await self.db.execute(stmt)
            else:
                # Dialect-agnostic ORM upsert for non-PostgreSQL unit test sessions
                if ex is None:
                    ex = DBStructuredRecord(
                        id=uuid.uuid4(),
                        tenant_id=self.tenant_id,
                        db_knowledgebase_id=kb_id,
                        schema_name=profile.schema_name,
                        table_name=profile.table_name,
                        source_pk=item.source_pk,
                    )
                    self.db.add(ex)
                ex.business_key = item.business_key
                ex.record_type = item.record_type
                ex.status_code = item.status_code
                ex.mapped_status = item.mapped_status
                ex.is_resolved_status = item.is_resolved_status
                ex.effective_state = item.effective_state
                ex.resolution_quality = item.resolution_quality
                ex.category = item.category
                ex.sub_category = item.sub_category
                ex.sub_sub_category = item.sub_sub_category
                ex.branch_code = item.branch_code
                ex.branch_name = item.branch_name
                ex.group_code = item.group_code
                ex.priority_code = item.priority_code
                ex.company_code = item.company_code
                ex.source_created_at = item.source_created_at
                ex.source_modified_at = item.source_modified_at
                ex.source_resolved_at = item.source_resolved_at
                ex.source_reopened_at = item.source_reopened_at
                ex.source_second_resolved_at = item.source_second_resolved_at
                ex.normalized_subject = item.normalized_subject
                ex.normalized_description = item.normalized_description
                ex.normalized_resolution = item.normalized_resolution
                ex.structured_metadata = item.structured_metadata
                ex.embedding_text = item.embedding_text
                ex.embedding = emb_val
                ex.semantic_hash = item.semantic_hash
                ex.fts_hash = item.fts_hash
                ex.metadata_hash = item.metadata_hash
                ex.source_row_checksum = item.source_row_checksum
                ex.embedding_model = item.embedding_model
                ex.normalization_version = item.normalization_version
                ex.status_mapping_version = item.status_mapping_version
                ex.is_deleted = False
                ex.synced_at = now

        return {
            "inserted": inserted,
            "updated": updated,
            "reembedded": len(to_embed),
            "skipped": skipped,
        }

    def _row_cursor(self, raw_row: Dict[str, Any], profile: StructuredEntityProfile) -> Tuple[datetime, str]:
        ts_val: Optional[datetime] = None
        for col in profile.watermark_ts_columns:
            ts_val = _parse_source_dt(raw_row.get(col))
            if ts_val is not None:
                break
        pk_val = str(raw_row.get(profile.primary_key, "")).strip()
        return (ts_val or self._EPOCH_TS, pk_val)

    async def sync_initial(
        self,
        kb_id: uuid.UUID,
        profile: StructuredEntityProfile,
        *,
        batch_size: int = 500,
    ) -> Dict[str, Any]:
        """Backfill entire table using pure keyset pagination with per-batch checkpoint commits."""
        return await self._run_keyset_sync(
            kb_id=kb_id,
            profile=profile,
            mode="initial",
            batch_size=batch_size,
        )

    async def sync_incremental(
        self,
        kb_id: uuid.UUID,
        profile: StructuredEntityProfile,
        *,
        batch_size: int = 500,
    ) -> Dict[str, Any]:
        """Incremental delta sync with overlap window & composite (ts, pk) cursor."""
        return await self._run_keyset_sync(
            kb_id=kb_id,
            profile=profile,
            mode="incremental",
            batch_size=batch_size,
        )

    async def _run_keyset_sync(
        self,
        *,
        kb_id: uuid.UUID,
        profile: StructuredEntityProfile,
        mode: str,
        batch_size: int,
    ) -> Dict[str, Any]:
        ckpt = await self._get_or_create_checkpoint(kb_id, profile)
        if mode == "initial":
            cursor_ts = _ensure_utc(ckpt.watermark_ts) or self._EPOCH_TS
            cursor_pk = ckpt.watermark_pk or ""
            inclusive_first = False
        else:
            if ckpt.watermark_ts is None:
                cursor_ts = self._EPOCH_TS
                cursor_pk = ""
                inclusive_first = False
            else:
                overlap = max(int(ckpt.overlap_window_seconds or 300), 0)
                cursor_ts = _ensure_utc(ckpt.watermark_ts) - timedelta(seconds=overlap)
                cursor_pk = ""
                inclusive_first = True

        run = DBSyncRun(
            id=uuid.uuid4(),
            tenant_id=self.tenant_id,
            db_knowledgebase_id=kb_id,
            checkpoint_id=ckpt.id,
            mode=mode,
            status="running",
            cursor_start={"ts": cursor_ts.isoformat(), "pk": cursor_pk},
        )
        self.db.add(run)
        ckpt.active_status = "backfilling" if mode == "initial" else "syncing"
        await self.db.commit()

        totals = {"scanned": 0, "inserted": 0, "updated": 0, "reembedded": 0, "skipped": 0}
        first_page = True
        try:
            while True:
                rows = await self.source.fetch_keyset_page(
                    profile,
                    cursor_ts,
                    cursor_pk,
                    batch_size,
                    inclusive=(inclusive_first and first_page),
                )
                first_page = False
                if not rows:
                    break

                stats = await self._upsert_batch(kb_id, profile, rows)
                totals["scanned"] += len(rows)
                totals["inserted"] += stats["inserted"]
                totals["updated"] += stats["updated"]
                totals["reembedded"] += stats["reembedded"]
                totals["skipped"] += stats["skipped"]

                cursor_ts, cursor_pk = self._row_cursor(rows[-1], profile)

                # Persist exact batch boundary so crash resumes cleanly from last committed batch
                ckpt_ts = _ensure_utc(ckpt.watermark_ts)
                if ckpt_ts is None or (cursor_ts, cursor_pk) > (ckpt_ts, ckpt.watermark_pk or ""):
                    ckpt.watermark_ts = cursor_ts
                    ckpt.watermark_pk = cursor_pk
                run.rows_scanned = totals["scanned"]
                run.rows_inserted = totals["inserted"]
                run.rows_updated = totals["updated"]
                run.rows_reembedded = totals["reembedded"]
                run.rows_skipped_unchanged = totals["skipped"]
                run.cursor_end = {"ts": cursor_ts.isoformat(), "pk": cursor_pk}
                await self.db.commit()

                if len(rows) < batch_size:
                    break

            now = datetime.now(timezone.utc)
            ckpt.active_status = "idle"
            ckpt.last_successful_sync_at = now
            ckpt.consecutive_failures = 0
            ckpt.last_error = None
            run.status = "completed"
            run.completed_at = now
            await self.db.commit()
            return {"success": True, "mode": mode, "run_id": str(run.id), **totals}

        except Exception as exc:
            ckpt.active_status = "failed"
            ckpt.consecutive_failures = (ckpt.consecutive_failures or 0) + 1
            ckpt.last_error = str(exc)[:1000]
            run.status = "failed"
            run.error_detail = str(exc)[:1000]
            run.completed_at = datetime.now(timezone.utc)
            await self.db.commit()
            raise

    async def reconcile(
        self,
        kb_id: uuid.UUID,
        profile: StructuredEntityProfile,
        *,
        batch_size: int = 1000,
    ) -> Dict[str, Any]:
        """Snapshot-consistent MVCC reconciliation with canonical SHA-256 diff & fail-closed deletes."""
        ckpt = await self._get_or_create_checkpoint(kb_id, profile)
        reconcile_started_at = datetime.now(timezone.utc)

        run = DBSyncRun(
            id=uuid.uuid4(),
            tenant_id=self.tenant_id,
            db_knowledgebase_id=kb_id,
            checkpoint_id=ckpt.id,
            mode="reconcile",
            status="running",
            cursor_start={"reconcile_started_at": reconcile_started_at.isoformat()},
        )
        self.db.add(run)
        ckpt.active_status = "reconciling"
        await self.db.commit()

        scanned = 0
        try:
            # 1. Stream entire source snapshot inside ONE REPEATABLE READ READ ONLY transaction
            cursor_ts = self._EPOCH_TS
            cursor_pk = ""
            from .html_normalizer import calculate_source_checksum

            async with self.source.open_repeatable_read_snapshot() as snap_conn:
                while True:
                    rows = await self.source.fetch_keyset_page(
                        profile,
                        cursor_ts,
                        cursor_pk,
                        batch_size,
                        inclusive=False,
                        snapshot_conn=snap_conn,
                    )
                    if not rows:
                        break
                    for raw_row in rows:
                        src_pk = str(raw_row.get(profile.primary_key, "")).strip()
                        src_ts = self._row_cursor(raw_row, profile)[0]
                        checksum = calculate_source_checksum(raw_row, profile)
                        self.db.add(
                            DBReconcileStage(
                                id=uuid.uuid4(),
                                run_id=run.id,
                                tenant_id=self.tenant_id,
                                db_knowledgebase_id=kb_id,
                                schema_name=profile.schema_name,
                                table_name=profile.table_name,
                                source_pk=src_pk,
                                source_modified_at=src_ts,
                                source_row_checksum=checksum,
                            )
                        )
                    await self.db.flush()
                    scanned += len(rows)
                    cursor_ts, cursor_pk = self._row_cursor(rows[-1], profile)
                    if len(rows) < batch_size:
                        break

            # 2. Snapshot succeeded completely -> compute set-based diffs against mirror
            stage_rows = (
                await self.db.execute(
                    select(DBReconcileStage).where(DBReconcileStage.run_id == run.id)
                )
            ).scalars().all()
            stage_by_pk = {s.source_pk: s for s in stage_rows}

            mirror_rows = (
                await self.db.execute(
                    select(DBStructuredRecord).where(
                        DBStructuredRecord.tenant_id == self.tenant_id,
                        DBStructuredRecord.db_knowledgebase_id == kb_id,
                        DBStructuredRecord.schema_name == profile.schema_name,
                        DBStructuredRecord.table_name == profile.table_name,
                    )
                )
            ).scalars().all()
            mirror_by_pk = {m.source_pk: m for m in mirror_rows}

            missing_or_drifted_pks: List[str] = []
            for src_pk, st in stage_by_pk.items():
                mir = mirror_by_pk.get(src_pk)
                if mir is None or mir.is_deleted:
                    missing_or_drifted_pks.append(src_pk)
                elif st.source_row_checksum != mir.source_row_checksum:
                    missing_or_drifted_pks.append(src_pk)
                elif (
                    st.source_modified_at is not None
                    and mir.source_modified_at is not None
                    and _ensure_utc(st.source_modified_at) > _ensure_utc(mir.source_modified_at)
                ):
                    missing_or_drifted_pks.append(src_pk)

            # 3. Fetch full rows for missing/drifted records & force checksum repair
            repair_totals = {"inserted": 0, "updated": 0, "reembedded": 0, "skipped": 0}
            for i in range(0, len(missing_or_drifted_pks), batch_size):
                chunk_pks = missing_or_drifted_pks[i : i + batch_size]
                fetched = await self.source.fetch_by_pks(profile, chunk_pks)
                stats = await self._upsert_batch(
                    kb_id,
                    profile,
                    fetched,
                    force_untimestamped=True,
                )
                for k in repair_totals:
                    repair_totals[k] += stats[k]

            # 4. Confirmed hard-deletes with synced_at < reconcile_started_at defense-in-depth guard
            deleted_count = 0
            for src_pk, mir in mirror_by_pk.items():
                mir_synced = _ensure_utc(mir.synced_at)
                if (
                    not mir.is_deleted
                    and src_pk not in stage_by_pk
                    and mir_synced is not None
                    and mir_synced < reconcile_started_at
                ):
                    mir.is_deleted = True
                    deleted_count += 1

            # 5. Clean staging rows & finalize checkpoint
            await self.db.execute(delete(DBReconcileStage).where(DBReconcileStage.run_id == run.id))

            now = datetime.now(timezone.utc)
            ckpt.active_status = "idle"
            ckpt.last_reconciliation_at = now
            ckpt.last_successful_sync_at = now
            ckpt.consecutive_failures = 0
            ckpt.last_error = None
            run.status = "completed"
            run.rows_scanned = scanned
            run.rows_inserted = repair_totals["inserted"]
            run.rows_updated = repair_totals["updated"]
            run.rows_reembedded = repair_totals["reembedded"]
            run.rows_skipped_unchanged = repair_totals["skipped"]
            run.rows_marked_deleted = deleted_count
            run.completed_at = now
            await self.db.commit()

            return {
                "success": True,
                "mode": "reconcile",
                "run_id": str(run.id),
                "scanned": scanned,
                "marked_deleted": deleted_count,
                **repair_totals,
            }

        except Exception as exc:
            # Fail-closed: clean staging rows, apply ZERO deletes, mark failed
            await self.db.execute(delete(DBReconcileStage).where(DBReconcileStage.run_id == run.id))
            ckpt.active_status = "failed"
            ckpt.consecutive_failures = (ckpt.consecutive_failures or 0) + 1
            ckpt.last_error = str(exc)[:1000]
            run.status = "failed"
            run.rows_scanned = scanned
            run.rows_marked_deleted = 0
            run.error_detail = str(exc)[:1000]
            run.completed_at = datetime.now(timezone.utc)
            await self.db.commit()
            raise


class SyncOrchestratorService:
    """Coordinates locking, profile lookup, execution, and lag telemetry."""

    def __init__(self, db: AsyncSession, tenant_id: str | uuid.UUID):
        self.db = db
        self.tenant_id = uuid.UUID(str(tenant_id))

    async def _get_owned_kb(self, kb_id: uuid.UUID) -> DatabaseKnowledgebase:
        stmt = select(DatabaseKnowledgebase).where(
            DatabaseKnowledgebase.id == kb_id,
            DatabaseKnowledgebase.tenant_id == self.tenant_id,
            DatabaseKnowledgebase.is_active == True,  # noqa: E712
        )
        kb = (await self.db.execute(stmt)).scalar_one_or_none()
        if not kb:
            raise ValueError(f"Database knowledgebase '{kb_id}' not found.")
        return kb

    async def run_sync(
        self,
        *,
        kb_id: uuid.UUID,
        mode: str = "incremental",
        schema_name: Optional[str] = None,
        table_name: Optional[str] = None,
        source_adapter: Optional[SourceDatabaseAdapter] = None,
        embed_batch_fn: Optional[EmbedBatchFn] = None,
    ) -> Dict[str, Any]:
        from .profile_service import EntityProfileService

        with dbkb_workflow_trace(
            name="structured_record_sync",
            module="database_knowledgebase",
            entry_point="sync_engine",
            tenant_id=self.tenant_id,
            kb_id=kb_id,
            metadata={"mode": mode, "schema_name": schema_name, "table_name": table_name},
            avoid_duplicate_wrapper=True,
        ) as obs:
            kb = await self._get_owned_kb(kb_id)
            prof_svc = EntityProfileService(self.db, self.tenant_id)
            profiles = await prof_svc.get_profiles(kb_id)
            if schema_name and table_name:
                profiles = [
                    p for p in profiles
                    if p.schema_name == schema_name and p.table_name == table_name
                ]
            if not profiles:
                raise ValueError(f"No StructuredEntityProfile configured for KB '{kb_id}'.")

            adapter = source_adapter or AsyncPGSourceAdapter(kb.encrypted_credentials)
            strategy = KeysetPollingSyncStrategy(
                db=self.db,
                tenant_id=self.tenant_id,
                source_adapter=adapter,
                embed_batch_fn=embed_batch_fn,
            )

            results: List[Dict[str, Any]] = []
            async with SyncLockManager.acquire(kb_id):
                for prof in profiles:
                    with dbkb_stage_span(
                        "structured_record_sync_profile",
                        metadata={
                            "schema_name": prof.schema_name,
                            "table_name": prof.table_name,
                            "mode": mode,
                        },
                    ) as prof_sp:
                        if mode == "initial":
                            res = await strategy.sync_initial(kb_id, prof)
                        elif mode == "reconcile":
                            res = await strategy.reconcile(kb_id, prof)
                        else:
                            res = await strategy.sync_incremental(kb_id, prof)
                        safe_stage_update(prof_sp, output=res)
                    results.append({"schema_name": prof.schema_name, "table_name": prof.table_name, **res})

            agg_totals = {
                "profiles_synced": len(results),
                "rows_scanned": sum(int(r.get("rows_scanned", 0) or 0) for r in results),
                "rows_inserted": sum(int(r.get("rows_inserted", 0) or 0) for r in results),
                "rows_updated": sum(int(r.get("rows_updated", 0) or 0) for r in results),
                "rows_reembedded": sum(int(r.get("rows_reembedded", 0) or 0) for r in results),
                "rows_marked_deleted": sum(int(r.get("rows_marked_deleted", 0) or 0) for r in results),
            }
            obs.set_output({"success": True, "mode": mode, **agg_totals})
            return {"success": True, "kb_id": str(kb_id), "mode": mode, "results": results}

    async def get_sync_status(self, kb_id: uuid.UUID) -> Dict[str, Any]:
        await self._get_owned_kb(kb_id)
        ckpts = (
            await self.db.execute(
                select(DBSyncCheckpoint).where(
                    DBSyncCheckpoint.tenant_id == self.tenant_id,
                    DBSyncCheckpoint.db_knowledgebase_id == kb_id,
                )
            )
        ).scalars().all()

        runs = (
            await self.db.execute(
                select(DBSyncRun)
                .where(
                    DBSyncRun.tenant_id == self.tenant_id,
                    DBSyncRun.db_knowledgebase_id == kb_id,
                )
                .order_by(DBSyncRun.started_at.desc())
                .limit(20)
            )
        ).scalars().all()

        now = datetime.now(timezone.utc)
        ckpt_items = []
        for c in ckpts:
            lag_sec: Optional[float] = None
            if c.last_successful_sync_at:
                last_dt = (
                    c.last_successful_sync_at
                    if c.last_successful_sync_at.tzinfo
                    else c.last_successful_sync_at.replace(tzinfo=timezone.utc)
                )
                lag_sec = round(max((now - last_dt).total_seconds(), 0.0), 1)
            ckpt_items.append(
                {
                    "id": str(c.id),
                    "schema_name": c.schema_name,
                    "table_name": c.table_name,
                    "watermark_ts": c.watermark_ts.isoformat() if c.watermark_ts else None,
                    "watermark_pk": c.watermark_pk,
                    "overlap_window_seconds": c.overlap_window_seconds,
                    "last_successful_sync_at": (
                        c.last_successful_sync_at.isoformat() if c.last_successful_sync_at else None
                    ),
                    "last_reconciliation_at": (
                        c.last_reconciliation_at.isoformat() if c.last_reconciliation_at else None
                    ),
                    "sync_lag_seconds": lag_sec,
                    "active_status": c.active_status,
                    "consecutive_failures": c.consecutive_failures,
                    "last_error": c.last_error,
                }
            )

        run_items = [
            {
                "id": str(r.id),
                "mode": r.mode,
                "status": r.status,
                "rows_scanned": r.rows_scanned,
                "rows_inserted": r.rows_inserted,
                "rows_updated": r.rows_updated,
                "rows_reembedded": r.rows_reembedded,
                "rows_skipped_unchanged": r.rows_skipped_unchanged,
                "rows_marked_deleted": r.rows_marked_deleted,
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "completed_at": r.completed_at.isoformat() if r.completed_at else None,
                "error_detail": r.error_detail,
            }
            for r in runs
        ]
        return {"success": True, "kb_id": str(kb_id), "checkpoints": ckpt_items, "recent_runs": run_items}
