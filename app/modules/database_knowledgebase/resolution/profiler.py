"""Setup Step 1: Table & Column Profiler

Profiles every table in a connected data source (read-only):
- Column name, data type, nullable, PK/FK
- Null rate (0.0 - 1.0)
- Number of distinct values
- 5 to 10 non-sensitive sample values

Persists results into `k2b_column_aliases` (preserving any admin-verified descriptions/synonyms)
and seeds discovered FK joins into `k2b_user_mapping` (`source='fk_discovered'`, `status='approved'`).
"""

import asyncio
import logging
import re
import uuid
from typing import Any, Dict, List, Optional, Set
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from ..models.column_alias import KBColumnAlias
from ..models.user_mapping import KBUserMapping
from ..knowledge.sensitivity import is_sensitive_column, is_sensitive_for_values

logger = logging.getLogger(__name__)

_EXTRA_SENSITIVE_TOKENS = {
    "password", "passwd", "secret", "token", "hash", "salt", "api_key",
    "private_key", "credit_card", "ssn", "cvv", "auth_token", "pin",
    "passcode", "otp", "encrypted",
}

_SKIP_SAMPLE_TYPES = (
    "bytea", "blob", "binary", "varbinary", "image", "json", "jsonb",
    "xml", "geometry", "geography", "tsvector", "array",
)


def is_column_sensitive(col_name: str) -> bool:
    """Return True if column should never have values sampled or stored."""
    if is_sensitive_column(col_name) or is_sensitive_for_values(col_name):
        return True
    low = (col_name or "").lower()
    return any(tok in low for tok in _EXTRA_SENSITIVE_TOKENS)


def _quote_pg(ident: str) -> str:
    return '"' + str(ident).replace('"', '""') + '"'


class TableColumnProfiler:
    """Profiles tables and columns for a connected database knowledgebase."""

    @classmethod
    async def profile_from_postgres(
        cls,
        conn: Any,
        tables_info: List[Dict[str, Any]],
        target_table: Optional[str] = None,
        sample_limit: int = 8,
    ) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """
        Profile PostgreSQL tables using pg_stats + fast bounded sample queries.
        Returns { table_name: { column_name: { null_rate, distinct_count, sample_values } } }.
        """
        results: Dict[str, Dict[str, Dict[str, Any]]] = {}

        # 1. Batch fetch pg_stats & pg_class row estimates across schemas
        schemas = list({t.get("schema_name") or "public" for t in tables_info})
        pg_stats_map: Dict[tuple[str, str, str], Dict[str, Any]] = {}
        reltuples_map: Dict[tuple[str, str], int] = {}

        try:
            rel_rows = await conn.fetch(
                """
                SELECT n.nspname AS schema_name, c.relname AS table_name,
                       GREATEST(c.reltuples::bigint, 0) AS row_est
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = ANY($1::text[]) AND c.relkind IN ('r', 'v', 'm', 'p')
                """,
                schemas,
            )
            for r in rel_rows:
                reltuples_map[(r["schema_name"], r["table_name"])] = int(r["row_est"] or 0)
        except Exception as e:
            logger.debug(f"[Profiler] pg_class row estimate lookup skipped: {e}")

        try:
            stat_rows = await conn.fetch(
                """
                SELECT schemaname, tablename, attname, null_frac, n_distinct, most_common_vals::text AS mcv
                FROM pg_catalog.pg_stats
                WHERE schemaname = ANY($1::text[])
                """,
                schemas,
            )
            for r in stat_rows:
                key = (r["schemaname"], r["tablename"], r["attname"])
                row_est = reltuples_map.get((r["schemaname"], r["tablename"]), 0)
                n_dist_raw = float(r["n_distinct"] or 0.0)
                if n_dist_raw < 0 and row_est > 0:
                    distinct_est = max(1, int(round(abs(n_dist_raw) * row_est)))
                elif n_dist_raw > 0:
                    distinct_est = int(round(n_dist_raw))
                else:
                    distinct_est = None

                pg_stats_map[key] = {
                    "null_rate": round(float(r["null_frac"]), 4) if r["null_frac"] is not None else None,
                    "distinct_count": distinct_est,
                }
        except Exception as e:
            logger.debug(f"[Profiler] pg_stats lookup skipped: {e}")

        # 2. Sample 5-10 distinct non-null values (bounded with statement timeout)
        sem = asyncio.Semaphore(4)

        async def _profile_table(tbl: Dict[str, Any]) -> None:
            t_schema = tbl.get("schema_name") or "public"
            t_name = tbl["table_name"]
            if target_table and t_name.lower() != target_table.lower():
                return

            cols = tbl.get("columns") or []
            tbl_res: Dict[str, Dict[str, Any]] = {}
            row_est = reltuples_map.get((t_schema, t_name), 0)

            async with sem:
                for col in cols:
                    c_name = col["name"]
                    c_type = (col.get("data_type") or "").lower()
                    sensitive = is_column_sensitive(c_name)
                    stat = pg_stats_map.get((t_schema, t_name, c_name), {})
                    null_rate = stat.get("null_rate")
                    distinct_count = stat.get("distinct_count")
                    samples: List[str] = []

                    skip_samples = sensitive or any(st in c_type for st in _SKIP_SAMPLE_TYPES)
                    if not skip_samples:
                        q_tbl = f"{_quote_pg(t_schema)}.{_quote_pg(t_name)}"
                        q_col = _quote_pg(c_name)
                        try:
                            # Fetch 8 distinct non-null sample values with bounded scan
                            sample_sql = (
                                f"SELECT DISTINCT {q_col}::text AS val "
                                f"FROM (SELECT {q_col} FROM {q_tbl} WHERE {q_col} IS NOT NULL LIMIT 500) sub "
                                f"LIMIT {int(sample_limit)}"
                            )
                            s_rows = await conn.fetch(sample_sql, timeout=1.5)
                            for sr in s_rows:
                                val = sr["val"]
                                if val is not None:
                                    s_val = str(val).strip()
                                    if len(s_val) > 80:
                                        s_val = s_val[:77] + "..."
                                    samples.append(s_val)

                            # Fallback null_rate & distinct_count if pg_stats didn't have them
                            if null_rate is None or distinct_count is None:
                                sample_cap = 2000 if row_est == 0 or row_est > 5000 else 5000
                                agg_sql = (
                                    f"SELECT COUNT(*)::int AS total_n, "
                                    f"COUNT({q_col})::int AS non_null_n, "
                                    f"COUNT(DISTINCT {q_col})::int AS dist_n "
                                    f"FROM (SELECT {q_col} FROM {q_tbl} LIMIT {sample_cap}) s"
                                )
                                agg_row = await conn.fetchrow(agg_sql, timeout=1.5)
                                if agg_row and agg_row["total_n"] > 0:
                                    tot = agg_row["total_n"]
                                    if null_rate is None:
                                        null_rate = round((tot - agg_row["non_null_n"]) / tot, 4)
                                    if distinct_count is None:
                                        distinct_count = int(agg_row["dist_n"])
                        except Exception as col_err:
                            logger.debug(f"[Profiler] Sample fetch skipped for {t_name}.{c_name}: {col_err}")

                    tbl_res[c_name] = {
                        "null_rate": null_rate,
                        "distinct_count": distinct_count,
                        "sample_values": samples,
                        "is_sensitive": sensitive,
                    }
            results[t_name] = tbl_res

        await asyncio.gather(*[_profile_table(t) for t in tables_info])
        return results

    @classmethod
    async def profile_kb(
        cls,
        session: AsyncSession,
        tenant_id: uuid.UUID,
        kb_id: uuid.UUID,
        tables_info: List[Dict[str, Any]],
        conn_config: Optional[Any] = None,
        target_table: Optional[str] = None,
        sample_limit: int = 8,
    ) -> Dict[str, Any]:
        """
        Profile tables from live connection (when available) and persist metadata
        into `k2b_column_aliases` + seed discovered FKs into `k2b_user_mapping`.
        """
        live_profiles: Dict[str, Dict[str, Dict[str, Any]]] = {}

        if conn_config is not None:
            db_type = str(getattr(conn_config, "db_type", getattr(conn_config, "database_type", "postgresql"))).lower()
            if hasattr(db_type, "value"):
                db_type = str(db_type.value).lower()

            if "postgres" in db_type:
                try:
                    from ...NEW_DB.connection import DatabaseConnector
                    from ...NEW_DB.schemas import DBConnectionConfig, DatabaseType, SSLMode

                    if isinstance(conn_config, DBConnectionConfig):
                        pg_cfg = conn_config
                    else:
                        pwd = conn_config.password.get_secret_value() if hasattr(conn_config.password, "get_secret_value") else str(conn_config.password)
                        pg_cfg = DBConnectionConfig(
                            db_type=DatabaseType.POSTGRESQL,
                            host=conn_config.host,
                            port=int(conn_config.port),
                            database_name=conn_config.database_name,
                            username=conn_config.username,
                            password=pwd,
                            ssl_mode=SSLMode(getattr(conn_config, "ssl_mode", "prefer") or "prefer"),
                        )
                    conn = await DatabaseConnector.get_asyncpg_connection(pg_cfg)
                    try:
                        live_profiles = await cls.profile_from_postgres(
                            conn=conn,
                            tables_info=tables_info,
                            target_table=target_table,
                            sample_limit=sample_limit,
                        )
                    finally:
                        await conn.close()
                except Exception as pg_err:
                    logger.warning(f"[Profiler] Live PostgreSQL profiling fallback to structural only: {pg_err}")

        # Fetch existing column mappings to preserve verified descriptions & aliases
        existing_stmt = select(KBColumnAlias).where(
            KBColumnAlias.db_knowledgebase_id == kb_id,
        )
        existing_res = await session.execute(existing_stmt)
        existing_map: Dict[tuple[str, str], KBColumnAlias] = {
            (r.table_name.lower(), r.column_name.lower()): r
            for r in existing_res.scalars().all()
        }

        columns_profiled = 0
        tables_profiled = 0

        for tbl in tables_info:
            t_name = tbl["table_name"]
            if target_table and t_name.lower() != target_table.lower():
                continue
            tables_profiled += 1
            t_live = live_profiles.get(t_name, {})

            for col in tbl.get("columns") or []:
                c_name = col["name"]
                c_live = t_live.get(c_name, {})
                existing = existing_map.get((t_name.lower(), c_name.lower()))

                sensitive = bool(c_live.get("is_sensitive", is_column_sensitive(c_name)))
                samples = [] if sensitive else (c_live.get("sample_values") or col.get("sample_values") or [])
                if existing and existing.sample_values and not samples:
                    samples = existing.sample_values

                null_rate = c_live.get("null_rate")
                if null_rate is None and existing is not None:
                    null_rate = existing.null_rate

                distinct_count = c_live.get("distinct_count")
                if distinct_count is None and existing is not None:
                    distinct_count = existing.distinct_count

                existing_desc = (existing.description if existing else None) or col.get("description")
                existing_bname = existing.business_name if existing else None
                existing_aliases = existing.aliases if (existing and isinstance(existing.aliases, list)) else []
                existing_status = existing.status if existing else ("needs_review")

                insert_stmt = pg_insert(KBColumnAlias).values(
                    id=uuid.uuid4(),
                    db_knowledgebase_id=kb_id,
                    tenant_id=tenant_id,
                    table_name=t_name,
                    column_name=c_name,
                    aliases=existing_aliases,
                    business_name=existing_bname,
                    description=existing_desc,
                    status=existing_status,
                    data_type=col.get("data_type"),
                    is_nullable=col.get("is_nullable", True),
                    is_primary_key=bool(col.get("is_primary_key", False)),
                    is_foreign_key=bool(col.get("is_foreign_key", False)),
                    null_rate=null_rate,
                    distinct_count=distinct_count,
                    sample_values=samples[:10],
                    is_sensitive=sensitive,
                )
                upsert_stmt = insert_stmt.on_conflict_do_update(
                    constraint="uq_k2b_column_aliases_kb_tbl_col",
                    set_={
                        "tenant_id": tenant_id,
                        "data_type": col.get("data_type"),
                        "is_nullable": col.get("is_nullable", True),
                        "is_primary_key": bool(col.get("is_primary_key", False)),
                        "is_foreign_key": bool(col.get("is_foreign_key", False)),
                        "null_rate": null_rate,
                        "distinct_count": distinct_count,
                        "sample_values": samples[:10],
                        "is_sensitive": sensitive,
                        "updated_at": func.now(),
                    },
                )
                await session.execute(upsert_stmt)
                columns_profiled += 1

        # Seed discovered FK joins into k2b_user_mapping (Setup Step 5)
        joins_seeded = 0
        existing_joins_stmt = select(KBUserMapping).where(
            KBUserMapping.db_knowledgebase_id == kb_id,
        )
        existing_joins_res = await session.execute(existing_joins_stmt)
        existing_join_keys: Set[tuple[str, str, str, str]] = {
            (
                j.source_table.lower(),
                j.source_column.lower(),
                j.target_table.lower(),
                j.target_column.lower(),
            )
            for j in existing_joins_res.scalars().all()
        }

        for tbl in tables_info:
            src_tbl = tbl["table_name"]
            for fk in tbl.get("foreign_keys") or []:
                src_col = fk.get("column_name") or (fk.get("constrained_columns") or [None])[0]
                tgt_tbl = fk.get("target_table") or fk.get("referred_table")
                tgt_col = fk.get("target_column") or (fk.get("referred_columns") or [None])[0]
                if not (src_col and tgt_tbl and tgt_col):
                    continue
                j_key = (src_tbl.lower(), src_col.lower(), tgt_tbl.lower(), tgt_col.lower())
                if j_key not in existing_join_keys:
                    existing_join_keys.add(j_key)
                    session.add(
                        KBUserMapping(
                            id=uuid.uuid4(),
                            db_knowledgebase_id=kb_id,
                            tenant_id=tenant_id,
                            source_table=src_tbl,
                            source_column=src_col,
                            target_table=tgt_tbl,
                            target_column=tgt_col,
                            relationship_type="many_to_one",
                            is_active=True,
                            status="approved",
                            source="fk_discovered",
                            description=f"Foreign key join: {src_tbl}.{src_col} = {tgt_tbl}.{tgt_col}",
                        )
                    )
                    joins_seeded += 1

        await session.commit()
        return {
            "tables_profiled": tables_profiled,
            "columns_profiled": columns_profiled,
            "joins_seeded": joins_seeded,
        }
