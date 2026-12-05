"""Agent-Isolated DuckDB Table Knowledgebase Service.

Handles:
1. Browsing & validating tables from connected source databases.
2. Complete, non-truncated extraction of all columns and rows from PostgreSQL / MySQL / MariaDB / SQL Server.
3. Loading extracted tables into per-agent isolated DuckDB files with exact column types, NULLs, and timestamps.
4. Direct DuckDB schema & paginated row preview.
5. Optional synchronization (inserts, updates, deletes) when explicitly enabled by the user.
6. Agent-exclusive read-only DuckDB retrieval & analytical querying for UnifiedHybridExecutionService.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import date, datetime, time as dt_time, timezone
from decimal import Decimal
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple
import uuid

import duckdb
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.agents.models import Agent
from app.modules.database_knowledgebase.models.database_knowledgebase import DatabaseKnowledgebase
from app.modules.database_knowledgebase.models.duckdb_table import DBDuckDBTable
from app.modules.database_knowledgebase.security.boundary import wrap_untrusted_metadata
from app.modules.database_knowledgebase.security.secrets import get_secret_manager
from .html_normalizer import HTMLNormalizer, normalize_for_json
from .phase0_engine import _char_ngrams, _cosine_counter, tokenize_normalized
from .profile import (
    default_ticket_profile,
    quote_sql_identifier,
    validate_sql_identifier,
)
from .verifier import (
    EffectiveTicketState,
    ResolutionQuality,
    TicketEvidenceVerifier,
)


def _stem_token(tok: str) -> str:
    """Lightweight deterministic English stemmer for ticket matching (preserves -us/-ss/-is nouns like antivirus/status)."""
    w = (tok or "").lower().strip()
    if len(w) < 4 or any(c.isdigit() for c in w) or "-" in w or "_" in w:
        return w
    if w.endswith("ations") and len(w) >= 8:
        return w[:-6]
    if w.endswith("ation") and len(w) >= 7:
        return w[:-5]
    if w.endswith("ating") and len(w) >= 7:
        return w[:-5]
    if w.endswith("ing") and len(w) >= 6:
        stem = w[:-3]
        return stem[:-1] if len(stem) >= 4 and stem[-1] == stem[-2] else stem
    if w.endswith("ied") and len(w) >= 5:
        return w[:-3] + "y"
    if w.endswith("ed") and len(w) >= 5:
        stem = w[:-2]
        if stem in {"resolv", "configur", "updat", "upgrad", "generat", "issu", "clos", "enabl", "disabl"}:
            return stem
        return stem[:-1] if len(stem) >= 4 and stem[-1] == stem[-2] else stem
    if w.endswith("ies") and len(w) >= 5:
        return w[:-3] + "y"
    if w.endswith(("ches", "shes", "xes", "ses")) and len(w) >= 6:
        return w[:-2]
    if w.endswith("e") and w[:-1] in {"resolv", "configur", "updat", "upgrad", "generat", "issu", "clos", "enabl", "disabl"}:
        return w[:-1]
    if w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) >= 5:
        return w[:-1]
    return w

logger = logging.getLogger(__name__)

_DEFAULT_DUCKDB_ROOT = Path(__file__).resolve().parents[4] / "data" / "duckdb_kbs"
_TICKET_ID_RE = re.compile(r"\b((?:INC|SR|CHG|PRB)-\d+)\b", re.IGNORECASE)
_PII_COL_SET = {c.lower() for c in default_ticket_profile().pii_blocked_columns} | {
    "password",
    "password_hash",
    "hashed_password",
    "secret",
    "api_key",
    "token",
    "aadhaar",
    "pan",
    "ssn",
}


def _map_source_type_to_duckdb(raw_type: str, udt_name: str = "") -> str:
    """Map source SQL column type string cleanly to DuckDB SQL type."""
    t = f"{raw_type or ''} {udt_name or ''}".lower().strip()
    if "bool" in t:
        return "BOOLEAN"
    if "bigint" in t or "int8" in t:
        return "BIGINT"
    if "smallint" in t or "int2" in t:
        return "SMALLINT"
    if "integer" in t or "int4" in t or re.search(r"\bint\b", t):
        return "INTEGER"
    if "double" in t or "float8" in t:
        return "DOUBLE"
    if "real" in t or "float4" in t or "float" in t:
        return "FLOAT"
    if "numeric" in t or "decimal" in t:
        m = re.search(r"(?:numeric|decimal)\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", t)
        if m:
            p, s = int(m.group(1)), int(m.group(2))
            if 1 <= p <= 38 and 0 <= s <= p:
                return f"DECIMAL({p},{s})"
        return "DOUBLE"
    if "timestamptz" in t or "timestamp with time zone" in t:
        return "TIMESTAMPTZ"
    if "timestamp" in t or "datetime" in t:
        return "TIMESTAMP"
    if re.search(r"\bdate\b", t):
        return "DATE"
    if re.search(r"\btime\b", t):
        return "TIME"
    if "uuid" in t:
        return "UUID"
    if "jsonb" in t or re.search(r"\bjson\b", t):
        return "JSON"
    if "bytea" in t or "blob" in t or "binary" in t:
        return "BLOB"
    return "VARCHAR"


def _coerce_value_for_duckdb(val: Any, duckdb_type: str) -> Any:
    """Preserve None/NULL, timestamps, numerics, booleans, UUIDs cleanly for DuckDB binding."""
    if val is None:
        return None
    if duckdb_type == "JSON":
        if isinstance(val, (dict, list)):
            return json.dumps(val, default=str, ensure_ascii=False)
        return str(val)
    if duckdb_type == "UUID":
        return str(val)
    if duckdb_type == "VARCHAR":
        if isinstance(val, (dict, list)):
            return json.dumps(val, default=str, ensure_ascii=False)
        if isinstance(val, (datetime, date, dt_time)):
            return val.isoformat()
        if isinstance(val, bytes):
            return val.decode("utf-8", errors="replace")
        return str(val) if not isinstance(val, str) else val
    if duckdb_type == "BLOB" and isinstance(val, bytearray):
        return bytes(val)
    if isinstance(val, Decimal) and duckdb_type in ("DOUBLE", "FLOAT"):
        return float(val)
    return val


def _serialize_preview_val(val: Any) -> Any:
    """Convert DuckDB query cell values to JSON-safe representation keeping None as NULL."""
    if val is None:
        return None
    if isinstance(val, (datetime, date, dt_time)):
        return val.isoformat()
    if isinstance(val, (uuid.UUID, Decimal)):
        return str(val)
    if isinstance(val, (bytes, bytearray)):
        return f"<binary {len(val)} bytes>"
    return val


def _hash_row_values(columns: List[str], row_tuple: Tuple[Any, ...]) -> str:
    payload = {col: normalize_for_json(val) for col, val in zip(columns, row_tuple)}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _pk_key_from_row(pk_indices: List[int], row_tuple: Tuple[Any, ...], row_index: int) -> str:
    if not pk_indices:
        return f"__row_{row_index}"
    if len(pk_indices) == 1:
        val = row_tuple[pk_indices[0]]
        return "" if val is None else str(val)
    return json.dumps([normalize_for_json(row_tuple[i]) for i in pk_indices], separators=(",", ":"))


class ExtractedTableDataset:
    """Container returned by SourceTableExtractor with full schema & un-truncated rows."""

    def __init__(
        self,
        *,
        schema_name: str,
        table_name: str,
        columns: List[Dict[str, Any]],
        primary_key_columns: List[str],
        rows: List[Tuple[Any, ...]],
    ):
        self.schema_name = schema_name
        self.table_name = table_name
        self.columns = columns
        self.primary_key_columns = primary_key_columns
        self.rows = rows


ExtractorFn = Callable[[DatabaseKnowledgebase, str, str], Awaitable[ExtractedTableDataset]]


class SourceTableExtractor:
    """Reads all columns, exact types, primary keys, and full rowset from source DB."""

    @staticmethod
    def _decrypt_config(encrypted_credentials: str):
        try:
            return get_secret_manager().decrypt_credentials(encrypted_credentials)
        except Exception:
            from app.modules.NEW_DB.connection import CredentialVault
            cfg = CredentialVault.decrypt_config(encrypted_credentials)
            from app.modules.database_knowledgebase.schemas.connection import DatabaseConnectionConfig, DatabaseType, SSLMode
            return DatabaseConnectionConfig(
                db_type=DatabaseType(cfg.db_type),
                host=cfg.host,
                port=cfg.port,
                database_name=cfg.database_name,
                username=cfg.username,
                password=cfg.password,
                ssl_mode=SSLMode(cfg.ssl_mode or "prefer"),
                connection_timeout=cfg.connection_timeout or 30,
            )

    @classmethod
    async def extract_full_table(
        cls,
        kb: DatabaseKnowledgebase,
        schema_name: str,
        table_name: str,
    ) -> ExtractedTableDataset:
        safe_schema = validate_sql_identifier(schema_name)
        safe_table = validate_sql_identifier(table_name)
        cfg = cls._decrypt_config(kb.encrypted_credentials)
        db_type = cfg.db_type.value

        if db_type == "postgresql":
            return await cls._extract_postgres(cfg, safe_schema, safe_table)
        if db_type in ("mysql", "mariadb"):
            return await cls._extract_mysql(cfg, safe_schema, safe_table)
        if db_type == "sqlserver":
            return await asyncio.to_thread(cls._extract_sqlserver, cfg, safe_schema, safe_table)
        raise ValueError(f"Unsupported database engine for DuckDB loading: {db_type}")

    @staticmethod
    async def _extract_postgres(cfg: Any, schema_name: str, table_name: str) -> ExtractedTableDataset:
        import asyncpg

        ssl_val = None
        if cfg.ssl_mode.value in ("require", "verify-ca", "verify-full"):
            ssl_val = "require"
        elif cfg.ssl_mode.value == "prefer":
            ssl_val = "prefer"

        timeout = float(cfg.connection_timeout) if (cfg.connection_timeout is not None and cfg.connection_timeout > 0) else 10.0
        conn = await asyncpg.connect(
            host=cfg.host,
            port=cfg.port,
            user=cfg.username,
            password=cfg.raw_password,
            database=cfg.database_name,
            ssl=ssl_val,
            timeout=timeout,
        )
        try:
            async with conn.transaction(readonly=True):
                col_rows = await conn.fetch(
                    """
                    SELECT
                        c.column_name,
                        c.data_type,
                        c.udt_name,
                        c.is_nullable,
                        c.numeric_precision,
                        c.numeric_scale
                    FROM information_schema.columns c
                    WHERE c.table_schema = $1 AND c.table_name = $2
                    ORDER BY c.ordinal_position ASC
                    """,
                    schema_name,
                    table_name,
                )
                if not col_rows:
                    raise ValueError(f"Table '{schema_name}.{table_name}' not found or has no columns.")

                pk_rows = await conn.fetch(
                    """
                    SELECT kcu.column_name
                    FROM information_schema.table_constraints tc
                    JOIN information_schema.key_column_usage kcu
                      ON tc.constraint_name = kcu.constraint_name
                     AND tc.table_schema = kcu.table_schema
                    WHERE tc.table_schema = $1
                      AND tc.table_name = $2
                      AND tc.constraint_type = 'PRIMARY KEY'
                    ORDER BY kcu.ordinal_position ASC
                    """,
                    schema_name,
                    table_name,
                )
                pks = [r["column_name"] for r in pk_rows]

                columns: List[Dict[str, Any]] = []
                select_cols: List[str] = []
                for cr in col_rows:
                    cname = validate_sql_identifier(cr["column_name"])
                    src_type = str(cr["data_type"] or "")
                    if cr["numeric_precision"] and cr["numeric_scale"] is not None and src_type in ("numeric", "decimal"):
                        src_type_full = f"{src_type}({cr['numeric_precision']},{cr['numeric_scale']})"
                    else:
                        src_type_full = src_type
                    duck_type = _map_source_type_to_duckdb(src_type_full, str(cr["udt_name"] or ""))
                    columns.append(
                        {
                            "name": cname,
                            "source_type": src_type_full,
                            "duckdb_type": duck_type,
                            "nullable": str(cr["is_nullable"]).upper() == "YES",
                            "is_primary_key": cname in pks,
                        }
                    )
                    select_cols.append(quote_sql_identifier(cname))

                sql = f"SELECT {', '.join(select_cols)} FROM {quote_sql_identifier(schema_name)}.{quote_sql_identifier(table_name)}"
                rows: List[Tuple[Any, ...]] = []
                cur = await conn.cursor(sql)
                while True:
                    batch = await cur.fetch(5000)
                    if not batch:
                        break
                    for rec in batch:
                        rows.append(
                            tuple(
                                _coerce_value_for_duckdb(rec[c["name"]], c["duckdb_type"])
                                for c in columns
                            )
                        )
                return ExtractedTableDataset(
                    schema_name=schema_name,
                    table_name=table_name,
                    columns=columns,
                    primary_key_columns=pks,
                    rows=rows,
                )
        finally:
            await conn.close()

    @staticmethod
    async def _extract_mysql(cfg: Any, schema_name: str, table_name: str) -> ExtractedTableDataset:
        import aiomysql

        db_target = schema_name if schema_name and schema_name != "public" else cfg.database_name
        timeout = float(cfg.connection_timeout) if (cfg.connection_timeout is not None and cfg.connection_timeout > 0) else 10.0
        conn = await aiomysql.connect(
            host=cfg.host,
            port=cfg.port or 3306,
            user=cfg.username,
            password=cfg.raw_password,
            db=cfg.database_name,
            connect_timeout=timeout,
            autocommit=True,
        )
        try:
            async with conn.cursor(aiomysql.DictCursor) as cur:
                await cur.execute(
                    """
                    SELECT COLUMN_NAME, COLUMN_TYPE, DATA_TYPE, IS_NULLABLE, COLUMN_KEY
                    FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
                    ORDER BY ORDINAL_POSITION ASC
                    """,
                    (db_target, table_name),
                )
                col_rows = await cur.fetchall()
                if not col_rows:
                    raise ValueError(f"Table '{db_target}.{table_name}' not found or has no columns.")
                pks = [r["COLUMN_NAME"] for r in col_rows if str(r.get("COLUMN_KEY", "")).upper() == "PRI"]
                columns = [
                    {
                        "name": validate_sql_identifier(r["COLUMN_NAME"]),
                        "source_type": str(r.get("COLUMN_TYPE") or r.get("DATA_TYPE") or ""),
                        "duckdb_type": _map_source_type_to_duckdb(str(r.get("COLUMN_TYPE") or r.get("DATA_TYPE") or "")),
                        "nullable": str(r.get("IS_NULLABLE", "YES")).upper() == "YES",
                        "is_primary_key": r["COLUMN_NAME"] in pks,
                    }
                    for r in col_rows
                ]
            quoted_cols = ", ".join(f"`{c['name']}`" for c in columns)
            rows: List[Tuple[Any, ...]] = []
            async with conn.cursor(aiomysql.SSCursor) as cur:
                await cur.execute(f"SELECT {quoted_cols} FROM `{db_target}`.`{table_name}`")
                while True:
                    batch = await cur.fetchmany(5000)
                    if not batch:
                        break
                    for rec in batch:
                        rows.append(
                            tuple(
                                _coerce_value_for_duckdb(rec[i], columns[i]["duckdb_type"])
                                for i in range(len(columns))
                            )
                        )
            return ExtractedTableDataset(
                schema_name=db_target,
                table_name=table_name,
                columns=columns,
                primary_key_columns=pks,
                rows=rows,
            )
        finally:
            conn.close()

    @staticmethod
    def _extract_sqlserver(cfg: Any, schema_name: str, table_name: str) -> ExtractedTableDataset:
        import pymssql

        timeout = 0 if (cfg.connection_timeout is not None and cfg.connection_timeout <= 0) else max(int(cfg.connection_timeout or 30), 1)
        conn = pymssql.connect(
            server=cfg.host,
            port=int(cfg.port or 1433),
            user=cfg.username,
            password=cfg.raw_password,
            database=cfg.database_name,
            login_timeout=timeout,
            timeout=timeout,
            as_dict=True,
        )
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, NUMERIC_PRECISION, NUMERIC_SCALE
                FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
                ORDER BY ORDINAL_POSITION ASC
                """,
                (schema_name, table_name),
            )
            col_rows = cur.fetchall()
            if not col_rows:
                raise ValueError(f"Table '{schema_name}.{table_name}' not found.")
            cur.execute(
                """
                SELECT kcu.COLUMN_NAME
                FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
                JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu
                  ON tc.CONSTRAINT_NAME = kcu.CONSTRAINT_NAME AND tc.TABLE_SCHEMA = kcu.TABLE_SCHEMA
                WHERE tc.TABLE_SCHEMA = %s AND tc.TABLE_NAME = %s AND tc.CONSTRAINT_TYPE = 'PRIMARY KEY'
                ORDER BY kcu.ORDINAL_POSITION ASC
                """,
                (schema_name, table_name),
            )
            pks = [r["COLUMN_NAME"] for r in cur.fetchall()]
            columns = []
            for cr in col_rows:
                cname = validate_sql_identifier(cr["COLUMN_NAME"])
                src_t = str(cr["DATA_TYPE"] or "")
                columns.append(
                    {
                        "name": cname,
                        "source_type": src_t,
                        "duckdb_type": _map_source_type_to_duckdb(src_t),
                        "nullable": str(cr.get("IS_NULLABLE", "YES")).upper() == "YES",
                        "is_primary_key": cname in pks,
                    }
                )
            sel_cols = ", ".join(f"[{c['name']}]" for c in columns)
            cur.execute(f"SELECT {sel_cols} FROM [{schema_name}].[{table_name}]")
            rows: List[Tuple[Any, ...]] = []
            while True:
                batch = cur.fetchmany(5000)
                if not batch:
                    break
                for rec in batch:
                    rows.append(
                        tuple(
                            _coerce_value_for_duckdb(rec[c["name"]], c["duckdb_type"])
                            for c in columns
                        )
                    )
            return ExtractedTableDataset(
                schema_name=schema_name,
                table_name=table_name,
                columns=columns,
                primary_key_columns=pks,
                rows=rows,
            )
        finally:
            conn.close()


class DuckDBTableKBService:
    """Service managing agent-isolated DuckDB tables, previews, optional sync, and queries."""

    def __init__(
        self,
        db: AsyncSession,
        tenant_id: str | uuid.UUID,
        *,
        user_id: Optional[str | uuid.UUID] = None,
        storage_root: Optional[Path] = None,
        extractor_fn: Optional[ExtractorFn] = None,
    ):
        self.db = db
        self.tenant_id = uuid.UUID(str(tenant_id))
        self.user_id = uuid.UUID(str(user_id)) if user_id else None
        self.storage_root = Path(storage_root) if storage_root else _DEFAULT_DUCKDB_ROOT
        self.extractor_fn = extractor_fn or SourceTableExtractor.extract_full_table

    async def _verify_kb_and_agent(
        self,
        kb_id: uuid.UUID,
        agent_id: uuid.UUID,
    ) -> Tuple[DatabaseKnowledgebase, Agent]:
        kb_stmt = select(DatabaseKnowledgebase).where(
            DatabaseKnowledgebase.id == kb_id,
            DatabaseKnowledgebase.tenant_id == self.tenant_id,
            DatabaseKnowledgebase.is_active == True,  # noqa: E712
        )
        if self.user_id is not None:
            kb_stmt = kb_stmt.where(DatabaseKnowledgebase.user_id == self.user_id)
        kb = (await self.db.execute(kb_stmt)).scalar_one_or_none()
        if not kb:
            raise ValueError(f"Database knowledgebase '{kb_id}' not found for tenant.")

        agent_stmt = select(Agent).where(
            Agent.id == agent_id,
            Agent.tenant_id == self.tenant_id,
            Agent.is_active == True,  # noqa: E712
        )
        agent = (await self.db.execute(agent_stmt)).scalar_one_or_none()
        if not agent:
            raise ValueError(f"Agent '{agent_id}' not found for tenant.")
        return kb, agent

    @staticmethod
    def _write_full_duckdb_file(
        duckdb_path: Path,
        dataset: ExtractedTableDataset,
    ) -> int:
        """Write extracted dataset + row hash manifest atomically into an isolated DuckDB file."""
        duckdb_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = duckdb_path.with_suffix(".duckdb.tmp")
        if tmp_path.exists():
            tmp_path.unlink()

        col_names = [c["name"] for c in dataset.columns]
        pk_indices = [
            col_names.index(pk)
            for pk in dataset.primary_key_columns
            if pk in col_names
        ]
        safe_tbl = quote_sql_identifier(validate_sql_identifier(dataset.table_name))
        col_defs = ", ".join(
            f"{quote_sql_identifier(c['name'])} {c['duckdb_type']}" for c in dataset.columns
        )
        placeholders = ", ".join(["?"] * len(col_names))
        insert_sql = f"INSERT INTO {safe_tbl} VALUES ({placeholders})"

        manifest_rows: List[Tuple[str, str]] = [
            (
                _pk_key_from_row(pk_indices, row, idx),
                _hash_row_values(col_names, row),
            )
            for idx, row in enumerate(dataset.rows)
        ]

        con = duckdb.connect(str(tmp_path))
        try:
            con.execute("BEGIN TRANSACTION;")
            con.execute(f"CREATE TABLE {safe_tbl} ({col_defs});")
            con.execute(
                "CREATE TABLE __gsearch_row_hashes (pk_key VARCHAR PRIMARY KEY, row_hash VARCHAR NOT NULL);"
            )
            if dataset.rows:
                con.executemany(insert_sql, dataset.rows)
                con.executemany(
                    "INSERT INTO __gsearch_row_hashes (pk_key, row_hash) VALUES (?, ?);",
                    manifest_rows,
                )
            total_loaded = con.execute(f"SELECT COUNT(*) FROM {safe_tbl};").fetchone()[0]
            con.execute("COMMIT;")
        finally:
            con.close()

        os.replace(tmp_path, duckdb_path)
        return int(total_loaded)

    @staticmethod
    def _apply_diff_sync_to_duckdb(
        duckdb_path: Path,
        dataset: ExtractedTableDataset,
    ) -> Tuple[int, int, int, int]:
        """Compute & apply inserts, updates, and deletes against existing DuckDB snapshot."""
        if not duckdb_path.exists() or not dataset.primary_key_columns:
            total = DuckDBTableKBService._write_full_duckdb_file(duckdb_path, dataset)
            return total, total, 0, 0

        col_names = [c["name"] for c in dataset.columns]
        pk_cols = [pk for pk in dataset.primary_key_columns if pk in col_names]
        if not pk_cols:
            total = DuckDBTableKBService._write_full_duckdb_file(duckdb_path, dataset)
            return total, total, 0, 0

        pk_indices = [col_names.index(pk) for pk in pk_cols]
        safe_tbl = quote_sql_identifier(validate_sql_identifier(dataset.table_name))

        con = duckdb.connect(str(duckdb_path))
        try:
            # Verify schema matches; if column names/types shifted, perform atomic rebuild
            existing_desc = con.execute(f"DESCRIBE {safe_tbl};").fetchall()
            existing_cols = [r[0] for r in existing_desc]
            if existing_cols != col_names:
                con.close()
                total = DuckDBTableKBService._write_full_duckdb_file(duckdb_path, dataset)
                return total, 0, total, 0

            existing_hashes: Dict[str, str] = {
                r[0]: r[1]
                for r in con.execute("SELECT pk_key, row_hash FROM __gsearch_row_hashes;").fetchall()
            }

            live_by_pk: Dict[str, Tuple[Tuple[Any, ...], str]] = {}
            for idx, row in enumerate(dataset.rows):
                pk_key = _pk_key_from_row(pk_indices, row, idx)
                live_by_pk[pk_key] = (row, _hash_row_values(col_names, row))

            deleted_keys = [k for k in existing_hashes.keys() if k not in live_by_pk]
            inserted_keys = [k for k in live_by_pk.keys() if k not in existing_hashes]
            updated_keys = [
                k for k, (_, rh) in live_by_pk.items()
                if k in existing_hashes and existing_hashes[k] != rh
            ]

            placeholders = ", ".join(["?"] * len(col_names))
            insert_sql = f"INSERT INTO {safe_tbl} VALUES ({placeholders})"

            def _pk_where(key_str: str) -> Tuple[str, List[Any]]:
                if len(pk_cols) == 1:
                    return f"CAST({quote_sql_identifier(pk_cols[0])} AS VARCHAR) = ?", [key_str]
                vals = json.loads(key_str)
                clause = " AND ".join(f"CAST({quote_sql_identifier(pc)} AS VARCHAR) = ?" for pc in pk_cols)
                return clause, ["" if v is None else str(v) for v in vals]

            con.execute("BEGIN TRANSACTION;")
            for dk in deleted_keys:
                w_sql, w_args = _pk_where(dk)
                con.execute(f"DELETE FROM {safe_tbl} WHERE {w_sql};", w_args)
                con.execute("DELETE FROM __gsearch_row_hashes WHERE pk_key = ?;", [dk])

            for uk in updated_keys:
                w_sql, w_args = _pk_where(uk)
                row_vals, rh = live_by_pk[uk]
                con.execute(f"DELETE FROM {safe_tbl} WHERE {w_sql};", w_args)
                con.execute(insert_sql, row_vals)
                con.execute(
                    "UPDATE __gsearch_row_hashes SET row_hash = ? WHERE pk_key = ?;",
                    [rh, uk],
                )

            if inserted_keys:
                con.executemany(insert_sql, [live_by_pk[ik][0] for ik in inserted_keys])
                con.executemany(
                    "INSERT INTO __gsearch_row_hashes (pk_key, row_hash) VALUES (?, ?);",
                    [(ik, live_by_pk[ik][1]) for ik in inserted_keys],
                )

            total = int(con.execute(f"SELECT COUNT(*) FROM {safe_tbl};").fetchone()[0])
            con.execute("COMMIT;")
            return total, len(inserted_keys), len(updated_keys), len(deleted_keys)
        finally:
            try:
                con.close()
            except Exception:
                pass

    async def load_table_for_agent(
        self,
        *,
        kb_id: uuid.UUID,
        agent_id: uuid.UUID,
        schema_name: str,
        table_name: str,
        sync_enabled: bool = False,
    ) -> DBDuckDBTable:
        """Extract all rows & columns from source table and load into agent-exclusive DuckDB."""
        kb, _ = await self._verify_kb_and_agent(kb_id, agent_id)
        safe_schema = validate_sql_identifier(schema_name or "public")
        safe_table = validate_sql_identifier(table_name)

        dataset = await self.extractor_fn(kb, safe_schema, safe_table)

        stmt = select(DBDuckDBTable).where(
            DBDuckDBTable.tenant_id == self.tenant_id,
            DBDuckDBTable.agent_id == agent_id,
            DBDuckDBTable.db_knowledgebase_id == kb_id,
            DBDuckDBTable.schema_name == dataset.schema_name,
            DBDuckDBTable.table_name == dataset.table_name,
        )
        existing = (await self.db.execute(stmt)).scalar_one_or_none()

        record_id = existing.id if existing else uuid.uuid4()
        duckdb_path = (
            Path(existing.duckdb_file_path)
            if existing and existing.duckdb_file_path
            else self.storage_root / str(self.tenant_id) / str(agent_id) / f"tbl_{record_id.hex}.duckdb"
        )

        total_rows = await asyncio.to_thread(self._write_full_duckdb_file, duckdb_path, dataset)
        now = datetime.now(timezone.utc)

        if existing:
            existing.duckdb_file_path = str(duckdb_path)
            existing.duckdb_table_name = dataset.table_name
            existing.primary_key_columns = list(dataset.primary_key_columns)
            existing.column_schema = list(dataset.columns)
            existing.row_count = total_rows
            existing.sync_status = "loaded"
            existing.last_loaded_at = now
            existing.last_error = None
            await self.db.flush()
            return existing

        rec = DBDuckDBTable(
            id=record_id,
            tenant_id=self.tenant_id,
            agent_id=agent_id,
            db_knowledgebase_id=kb_id,
            schema_name=dataset.schema_name,
            table_name=dataset.table_name,
            duckdb_file_path=str(duckdb_path),
            duckdb_table_name=dataset.table_name,
            primary_key_columns=list(dataset.primary_key_columns),
            column_schema=list(dataset.columns),
            row_count=total_rows,
            sync_enabled=sync_enabled,
            sync_status="loaded",
            last_loaded_at=now,
            last_sync_inserted=total_rows,
            last_sync_updated=0,
            last_sync_deleted=0,
        )
        self.db.add(rec)
        await self.db.flush()
        return rec

    async def list_duckdb_tables(
        self,
        *,
        kb_id: Optional[uuid.UUID] = None,
        agent_id: Optional[uuid.UUID] = None,
    ) -> List[DBDuckDBTable]:
        stmt = select(DBDuckDBTable).where(DBDuckDBTable.tenant_id == self.tenant_id)
        if kb_id is not None:
            stmt = stmt.where(DBDuckDBTable.db_knowledgebase_id == kb_id)
        if agent_id is not None:
            stmt = stmt.where(DBDuckDBTable.agent_id == agent_id)
        stmt = stmt.order_by(DBDuckDBTable.created_at.desc())
        return list((await self.db.execute(stmt)).scalars().all())

    async def _get_owned_duckdb_table(
        self,
        *,
        table_id: uuid.UUID,
        kb_id: Optional[uuid.UUID] = None,
    ) -> DBDuckDBTable:
        stmt = select(DBDuckDBTable).where(
            DBDuckDBTable.id == table_id,
            DBDuckDBTable.tenant_id == self.tenant_id,
        )
        if kb_id is not None:
            stmt = stmt.where(DBDuckDBTable.db_knowledgebase_id == kb_id)
        rec = (await self.db.execute(stmt)).scalar_one_or_none()
        if not rec:
            raise ValueError(f"DuckDB table '{table_id}' not found.")
        return rec

    async def get_table_preview(
        self,
        *,
        kb_id: uuid.UUID,
        table_id: uuid.UUID,
        limit: int = 25,
        offset: int = 0,
    ) -> Dict[str, Any]:
        rec = await self._get_owned_duckdb_table(table_id=table_id, kb_id=kb_id)
        duckdb_path = Path(rec.duckdb_file_path)
        if not duckdb_path.exists():
            raise FileNotFoundError(f"DuckDB file not found at '{duckdb_path}'. Reload the table.")

        def _read() -> Dict[str, Any]:
            safe_tbl = quote_sql_identifier(validate_sql_identifier(rec.duckdb_table_name))
            con = duckdb.connect(str(duckdb_path), read_only=True)
            try:
                desc_rows = con.execute(f"DESCRIBE {safe_tbl};").fetchall()
                cols = [{"name": r[0], "type": r[1], "nullable": r[2] == "YES"} for r in desc_rows]
                total_rows = int(con.execute(f"SELECT COUNT(*) FROM {safe_tbl};").fetchone()[0])
                sample_raw = con.execute(
                    f"SELECT * FROM {safe_tbl} LIMIT ? OFFSET ?;",
                    [limit, offset],
                ).fetchall()
                col_names = [c["name"] for c in cols]
                sample_rows = [
                    {col_names[i]: _serialize_preview_val(row[i]) for i in range(len(col_names))}
                    for row in sample_raw
                ]
                return {
                    "columns": cols,
                    "total_rows": total_rows,
                    "sample_rows": sample_rows,
                }
            finally:
                con.close()

        preview = await asyncio.to_thread(_read)
        return {
            "id": str(rec.id),
            "agent_id": str(rec.agent_id),
            "db_knowledgebase_id": str(rec.db_knowledgebase_id),
            "schema_name": rec.schema_name,
            "table_name": rec.table_name,
            "primary_key_columns": rec.primary_key_columns or [],
            "column_schema": rec.column_schema or preview["columns"],
            "row_count": preview["total_rows"],
            "sync_enabled": bool(rec.sync_enabled),
            "sync_status": rec.sync_status,
            "last_loaded_at": rec.last_loaded_at.isoformat() if rec.last_loaded_at else None,
            "last_synced_at": rec.last_synced_at.isoformat() if rec.last_synced_at else None,
            "last_sync_inserted": rec.last_sync_inserted,
            "last_sync_updated": rec.last_sync_updated,
            "last_sync_deleted": rec.last_sync_deleted,
            "last_error": rec.last_error,
            "limit": limit,
            "offset": offset,
            **preview,
        }

    async def set_sync_enabled(
        self,
        *,
        kb_id: uuid.UUID,
        table_id: uuid.UUID,
        sync_enabled: bool,
    ) -> DBDuckDBTable:
        rec = await self._get_owned_duckdb_table(table_id=table_id, kb_id=kb_id)
        rec.sync_enabled = bool(sync_enabled)
        await self.db.flush()
        return rec

    async def sync_table_now(
        self,
        *,
        kb_id: uuid.UUID,
        table_id: uuid.UUID,
    ) -> DBDuckDBTable:
        """Synchronize inserts, updates, and deletes from source table into agent's DuckDB file."""
        rec = await self._get_owned_duckdb_table(table_id=table_id, kb_id=kb_id)
        kb_stmt = select(DatabaseKnowledgebase).where(
            DatabaseKnowledgebase.id == rec.db_knowledgebase_id,
            DatabaseKnowledgebase.tenant_id == self.tenant_id,
        )
        kb = (await self.db.execute(kb_stmt)).scalar_one_or_none()
        if not kb:
            raise ValueError(f"Database knowledgebase '{rec.db_knowledgebase_id}' not found.")

        rec.sync_status = "syncing"
        await self.db.flush()

        try:
            dataset = await self.extractor_fn(kb, rec.schema_name, rec.table_name)
            total, ins, upd, dlt = await asyncio.to_thread(
                self._apply_diff_sync_to_duckdb,
                Path(rec.duckdb_file_path),
                dataset,
            )
            now = datetime.now(timezone.utc)
            rec.column_schema = list(dataset.columns)
            rec.primary_key_columns = list(dataset.primary_key_columns)
            rec.row_count = total
            rec.sync_status = "synced"
            rec.last_synced_at = now
            rec.last_sync_inserted = ins
            rec.last_sync_updated = upd
            rec.last_sync_deleted = dlt
            rec.last_error = None
            await self.db.flush()
            return rec
        except Exception as exc:
            rec.sync_status = "error"
            rec.last_error = str(exc)[:1000]
            await self.db.flush()
            raise

    async def delete_duckdb_table(
        self,
        *,
        kb_id: uuid.UUID,
        table_id: uuid.UUID,
    ) -> bool:
        rec = await self._get_owned_duckdb_table(table_id=table_id, kb_id=kb_id)
        duckdb_path = Path(rec.duckdb_file_path)
        await self.db.delete(rec)
        await self.db.flush()
        if duckdb_path.exists():
            try:
                duckdb_path.unlink()
            except Exception as e:
                logger.warning(f"Failed removing DuckDB file '{duckdb_path}': {e}")
        return True

    async def query_agent_duckdb_tables(
        self,
        *,
        query: str,
        agent_id: str | uuid.UUID,
        operations: Optional[Sequence[str]] = None,
        ticket_ids: Optional[Sequence[str]] = None,
        top_k: int = 8,
    ) -> Dict[str, Any]:
        """Search and/or aggregate ONLY DuckDB tables bound exclusively to (tenant_id, agent_id)."""
        agent_uuid = uuid.UUID(str(agent_id))
        tables = await self.list_duckdb_tables(agent_id=agent_uuid)
        if not tables:
            return {"context_text": "", "citations": [], "rows": []}

        ops = set(operations or [])
        explicit_ids = [t.upper() for t in (ticket_ids or _TICKET_ID_RE.findall(query))]
        ticket_profile = default_ticket_profile()

        def _query_one_table(rec: DBDuckDBTable) -> Dict[str, Any]:
            duckdb_path = Path(rec.duckdb_file_path)
            if not duckdb_path.exists():
                return {"rows": [], "agg": None, "columns": []}

            safe_tbl = quote_sql_identifier(validate_sql_identifier(rec.duckdb_table_name))
            col_names = [c["name"] for c in (rec.column_schema or [])]
            safe_cols = [c for c in col_names if c.lower() not in _PII_COL_SET]
            if not safe_cols:
                return {"rows": [], "agg": None, "columns": []}

            sel_sql_cols = ", ".join(quote_sql_identifier(c) for c in safe_cols)
            con = duckdb.connect(str(duckdb_path), read_only=True)
            try:
                agg_info = None
                if "RUN_SQL_AGGREGATION" in ops:
                    total_count = int(con.execute(f"SELECT COUNT(*) FROM {safe_tbl};").fetchone()[0])
                    group_col = next(
                        (c for c in safe_cols if any(k in c.lower() for k in ("status", "branch", "category", "type", "state"))),
                        None,
                    )
                    if group_col:
                        q_grp = quote_sql_identifier(group_col)
                        grp_rows = con.execute(
                            f"SELECT {q_grp}, COUNT(*) AS cnt FROM {safe_tbl} GROUP BY {q_grp} ORDER BY cnt DESC LIMIT 25;"
                        ).fetchall()
                        agg_info = {
                            "table": f"{rec.schema_name}.{rec.table_name}",
                            "total_rows": total_count,
                            "grouped_by": group_col,
                            "groups": [{group_col: _serialize_preview_val(r[0]), "count": r[1]} for r in grp_rows],
                        }
                    else:
                        agg_info = {"table": f"{rec.schema_name}.{rec.table_name}", "total_rows": total_count}

                # Exact Ticket / ID lookup first, OR full-dataset semantic + priority-column lexical search
                matched_raw: List[Tuple[Any, ...]] = []
                if explicit_ids:
                    id_cols = [c for c in safe_cols if any(k in c.lower() for k in ("ticket_num", "ticket_code", "id", "code", "num"))] or safe_cols[:3]
                    or_clauses = []
                    args: List[Any] = []
                    for tid in explicit_ids:
                        for ic in id_cols:
                            or_clauses.append(f"UPPER(CAST({quote_sql_identifier(ic)} AS VARCHAR)) = ?")
                            args.append(tid)
                    where_sql = " OR ".join(or_clauses)
                    matched_raw = con.execute(
                        f"SELECT {sel_sql_cols} FROM {safe_tbl} WHERE {where_sql} LIMIT ?;",
                        [*args, top_k],
                    ).fetchall()

                if not matched_raw:
                    # Stream/scan ALL rows in the DuckDB table (never limited to preview pagination!)
                    # and score priority ticket columns (subject, cleaned description,
                    # action_taken_resolution, ticket_num) using smooth BM25-style IDF,
                    # morphological stems, paraphrase expansion, concept coverage & resolution priority.
                    all_table_rows = con.execute(f"SELECT {sel_sql_cols} FROM {safe_tbl};").fetchall()
                    q_norm_tokens = set(tokenize_normalized(query))
                    q_norm_stems = {_stem_token(t) for t in q_norm_tokens}
                    # Expand common operational support synonyms/stems lightly for paraphrased queries
                    _PARAPHRASE_EXPANSIONS = {
                        "unable": {"error", "issue", "failed", "failing", "not", "blocked"},
                        "release": {"released", "unreleased", "pending", "irn", "invoice"},
                        "invoice": {"irn", "grn", "billing"},
                        "irn": {"invoice", "generated", "pending"},
                        "grn": {"pending", "duplicate", "shipping", "invoice"},
                        "monitor": {"thinclient", "display", "screen", "lines", "power"},
                        "turning": {"power", "off"},
                        "black": {"off", "display", "monitor"},
                        "signage": {"win", "windows", "dep", "upgrade"},
                        "bin": {"stock", "location", "grid", "inventory"},
                        "email": {"mail", "transfer", "copy", "datas"},
                        "mail": {"email", "transfer", "copy", "datas"},
                    }
                    q_expanded_tokens = set(q_norm_tokens)
                    for t in q_norm_tokens:
                        q_expanded_tokens.update(_PARAPHRASE_EXPANSIONS.get(t, set()))
                    q_expanded_stems = {_stem_token(t) for t in q_expanded_tokens}
                    q_ngrams = _char_ngrams(query)

                    col_index = {c.lower(): idx for idx, c in enumerate(safe_cols)}
                    subj_col = next((col_index[k] for k in ("subject", "title") if k in col_index), None)
                    desc_col = next((col_index[k] for k in ("description_plain_text", "desc_text", "description") if k in col_index), None)
                    desc_html_col = col_index.get("description") if "description" in col_index and col_index["description"] != desc_col else None
                    res_col = next((col_index[k] for k in ("action_taken_resolution", "resolution") if k in col_index), None)
                    tnum_col = next((col_index[k] for k in ("ticket_num", "ticket_code") if k in col_index), None)
                    status_col = next((col_index[k] for k in ("status_code", "ticket_status") if k in col_index), None)
                    support_indices = [
                        col_index[k]
                        for k in ("status_code", "ticket_status", "category", "sub_category", "branch_name", "reason_for_onhold_pending", "group_code", "priority_code")
                        if k in col_index
                    ]

                    is_generic_table = subj_col is None and desc_col is None and res_col is None
                    total_docs = max(len(all_table_rows), 1)
                    doc_freq: Counter = Counter()
                    prepared_rows: List[Dict[str, Any]] = []

                    def _clean_cell_text(val: Any) -> str:
                        s = str(_serialize_preview_val(val) or "").strip()
                        return "" if not s or s.upper() == "NULL" else s

                    for raw_row in all_table_rows:
                        if is_generic_table:
                            row_all_txt = " ".join(_clean_cell_text(v) for v in raw_row if v is not None)
                            row_toks = set(tokenize_normalized(row_all_txt))
                            row_stems = {_stem_token(t) for t in row_toks}
                            for st in row_stems:
                                doc_freq[st] += 1
                            prepared_rows.append({
                                "raw": raw_row,
                                "all_txt": row_all_txt,
                                "row_toks": row_toks,
                                "row_stems": row_stems,
                            })
                        else:
                            raw_subj = _clean_cell_text(raw_row[subj_col]) if subj_col is not None else ""
                            subj_str = HTMLNormalizer.clean_html(raw_subj) if raw_subj and "<" in raw_subj and ">" in raw_subj else raw_subj
                            raw_desc = _clean_cell_text(raw_row[desc_col]) if desc_col is not None else ""
                            if not raw_desc and desc_html_col is not None:
                                raw_desc = _clean_cell_text(raw_row[desc_html_col])
                            clean_desc = HTMLNormalizer.clean_html(raw_desc) if raw_desc else ""
                            raw_res = _clean_cell_text(raw_row[res_col]) if res_col is not None else ""
                            clean_res = HTMLNormalizer.clean_html(raw_res) if raw_res else ""
                            tnum_str = _clean_cell_text(raw_row[tnum_col]) if tnum_col is not None else ""
                            st_str = _clean_cell_text(raw_row[status_col]) if status_col is not None else ""

                            subj_toks = set(tokenize_normalized(subj_str))
                            desc_toks = set(tokenize_normalized(clean_desc))
                            res_toks = set(tokenize_normalized(clean_res))
                            supp_toks = set()
                            for si in support_indices:
                                sv = _clean_cell_text(raw_row[si])
                                if sv:
                                    supp_toks.update(tokenize_normalized(sv))

                            subj_stems = {_stem_token(t) for t in subj_toks}
                            desc_stems = {_stem_token(t) for t in desc_toks}
                            res_stems = {_stem_token(t) for t in res_toks}
                            supp_stems = {_stem_token(t) for t in supp_toks}
                            union_stems = subj_stems | desc_stems | res_stems | supp_stems
                            for st in union_stems:
                                doc_freq[st] += 1

                            prepared_rows.append({
                                "raw": raw_row,
                                "subj_str": subj_str,
                                "clean_desc": clean_desc,
                                "clean_res": clean_res,
                                "tnum_str": tnum_str,
                                "status_code": st_str,
                                "subj_toks": subj_toks,
                                "desc_toks": desc_toks,
                                "res_toks": res_toks,
                                "supp_toks": supp_toks,
                                "subj_stems": subj_stems,
                                "desc_stems": desc_stems,
                                "res_stems": res_stems,
                                "supp_stems": supp_stems,
                            })

                    idf_map: Dict[str, float] = {
                        st: max(0.15, math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5)))
                        for st, df in doc_freq.items()
                    }
                    default_rare_idf = math.log(1.0 + (total_docs + 0.5) / 0.5)

                    def _idf_field_score(toks_exact: set[str], toks_stem: set[str]) -> float:
                        sc = 0.0
                        matched_stems: set[str] = set()
                        for qt in q_norm_tokens:
                            qst = _stem_token(qt)
                            w = idf_map.get(qst, default_rare_idf)
                            if qt in toks_exact and qst not in matched_stems:
                                sc += 1.0 * w
                                matched_stems.add(qst)
                        for qst in q_norm_stems:
                            if qst not in matched_stems and qst in toks_stem:
                                sc += 0.85 * idf_map.get(qst, default_rare_idf)
                                matched_stems.add(qst)
                        return sc

                    _LOW_SIGNAL_MODIFIERS = {
                        "current", "revised", "new", "old", "same", "greater", "less",
                        "equal", "following", "mentioned", "regarding", "between",
                        "detail", "details", "value", "values", "compared", "respectively",
                    }
                    substantive_q_stems = {
                        qst for qst in q_norm_stems if qst not in _LOW_SIGNAL_MODIFIERS
                    } or set(q_norm_stems)
                    total_q_idf = max(sum(idf_map.get(st, default_rare_idf) for st in q_norm_stems), 1e-6)
                    rare_q_stems = {
                        qst for qst in substantive_q_stems
                        if idf_map.get(qst, default_rare_idf) >= 0.45
                    }
                    # Track per-row deep match telemetry so shortlisting filters subject-only traps
                    scored_meta: Dict[int, Dict[str, Any]] = {}
                    scored_rows: List[Tuple[float, Tuple[Any, ...]]] = []

                    for item in prepared_rows:
                        raw_row = item["raw"]
                        if is_generic_table:
                            row_toks = item["row_toks"]
                            row_stems = item["row_stems"]
                            overlap = sum(
                                idf_map.get(_stem_token(t), 1.0)
                                for t in q_expanded_tokens
                                if t in row_toks or _stem_token(t) in row_stems
                            ) * 2.0
                            ngram_sim = _cosine_counter(q_ngrams, _char_ngrams(item["all_txt"][:800])) * 4.0
                            total_score = overlap + ngram_sim
                            if (overlap > 0 or ngram_sim >= 0.65) and total_score > 0.25:
                                scored_rows.append((total_score, raw_row))
                        else:
                            subj_idf = _idf_field_score(item["subj_toks"], item["subj_stems"])
                            desc_idf = _idf_field_score(item["desc_toks"], item["desc_stems"])
                            res_idf = _idf_field_score(item["res_toks"], item["res_stems"])
                            supp_idf = _idf_field_score(item["supp_toks"], item["supp_stems"])

                            # Analyze Description alignment specifically vs Subject-only similarity
                            matched_desc_stems = {qst for qst in q_norm_stems if qst in item["desc_stems"]}
                            matched_subj_stems = {qst for qst in q_norm_stems if qst in item["subj_stems"]}
                            desc_cov = (
                                sum(idf_map.get(qst, default_rare_idf) for qst in matched_desc_stems)
                                / total_q_idf
                            )
                            rare_desc_bonus = sum(
                                idf_map.get(qst, default_rare_idf)
                                for qst in rare_q_stems
                                if qst in item["desc_stems"]
                            ) * 2.5
                            is_subject_only = bool(
                                subj_idf > 0
                                and desc_idf == 0
                                and res_idf == 0
                                and bool(item["clean_desc"])
                            )

                            # Paraphrase coverage across priority fields
                            union_toks = item["subj_toks"] | item["desc_toks"] | item["res_toks"]
                            union_stems = item["subj_stems"] | item["desc_stems"] | item["res_stems"]
                            para_score = sum(
                                0.7 * idf_map.get(_stem_token(pt), 0.5)
                                for pt in q_expanded_tokens
                                if pt in union_toks or _stem_token(pt) in union_stems
                            )

                            # Distinct query concept coverage weighted by IDF across subject + description + resolution
                            matched_q_idf = sum(
                                idf_map.get(qst, default_rare_idf)
                                for qst in q_norm_stems
                                if qst in union_stems
                            )
                            concept_cov = matched_q_idf / total_q_idf

                            tnum_str = item["tnum_str"]
                            tnum_boost = 10.0 if (tnum_str and tnum_str.lower() in query.lower()) else 0.0
                            combined_issue_text = f"{item['subj_str']} {item['clean_desc'][:1500]} {item['clean_res'][:500]}".strip()
                            ngram_sim = _cosine_counter(q_ngrams, _char_ngrams(combined_issue_text)) * 1.5

                            # Description is weighted >2x higher than Subject so deep problem context
                            # dominates broad or similar-looking subjects.
                            base_relevance = (
                                tnum_boost
                                + (desc_idf * 5.5)
                                + (desc_cov * 6.0)
                                + rare_desc_bonus
                                + (subj_idf * 2.5)
                                + (res_idf * 2.5)
                                + (supp_idf * 1.0)
                                + para_score
                                + (concept_cov * 4.0)
                                + ngram_sim
                            )

                            # Strict penalty when subject matches but non-empty description discusses a different problem
                            if is_subject_only and not tnum_boost:
                                base_relevance *= 0.35

                            # Resolution & Resolved-State ranking priority ONLY when issue description or exact ID aligns:
                            # prevents subject-only unrelated tickets with GSLSTRES from outranking true matches.
                            quality_bonus = 0.0
                            if not is_subject_only and base_relevance >= 0.45 and (desc_idf > 0 or tnum_boost > 0 or subj_idf > 0):
                                clean_res = item["clean_res"]
                                st_code = item["status_code"].upper()
                                st_def = ticket_profile.status_mapping.get(st_code)
                                is_res_st = bool(
                                    (st_def and st_def.is_resolved)
                                    or st_code in {"RESOLVED", "CLOSED", "GSLSTRES", "GSLSTCLS"}
                                )
                                rq = TicketEvidenceVerifier.classify_resolution_quality(clean_res, is_res_st)
                                cov_gate = min(1.0, 0.35 + max(desc_cov, concept_cov))
                                if rq == ResolutionQuality.ACTIONABLE_SPECIFIC:
                                    quality_bonus = (2.25 if is_res_st else 1.5) * cov_gate
                                elif rq == ResolutionQuality.CONFIRMATION_ONLY:
                                    quality_bonus = (1.15 if is_res_st else 0.75) * cov_gate
                                elif is_res_st and rq != ResolutionQuality.CONTRADICTORY:
                                    quality_bonus = 0.25 * cov_gate

                            total_score = base_relevance + quality_bonus
                            matched_substantive = substantive_q_stems & union_stems
                            max_substantive_idf = max(
                                (idf_map.get(st, 0.0) for st in matched_substantive),
                                default=0.0,
                            )
                            sufficient_substantive_match = (
                                tnum_boost > 0
                                or (
                                    len(substantive_q_stems) <= 2
                                    and len(matched_substantive) >= 1
                                    and total_score >= 1.25
                                )
                                or (
                                    len(matched_substantive) >= 2
                                    and total_score >= 1.5
                                )
                                or (
                                    len(matched_substantive) == 1
                                    and max_substantive_idf >= 1.6
                                    and total_score >= 3.0
                                )
                            )

                            has_lexical_evidence = (
                                tnum_boost > 0
                                or desc_idf > 0
                                or subj_idf > 0
                                or res_idf > 0
                                or para_score > 0
                            )
                            if has_lexical_evidence and sufficient_substantive_match:
                                matched_fields = []
                                if subj_idf > 0:
                                    matched_fields.append("subject")
                                if desc_idf > 0:
                                    matched_fields.append("description")
                                if res_idf > 0:
                                    matched_fields.append("action_taken_resolution")
                                if not matched_fields:
                                    matched_fields.append("metadata_or_ngram")
                                missing_rare = sorted(
                                    qst for qst in rare_q_stems
                                    if qst not in union_stems
                                )
                                scored_meta[id(raw_row)] = {
                                    "score": round(total_score, 3),
                                    "desc_cov": round(desc_cov, 3),
                                    "desc_hits": len(matched_desc_stems),
                                    "is_subject_only": is_subject_only,
                                    "matched_fields": matched_fields,
                                    "description_matched_terms": sorted(matched_desc_stems),
                                    "missing_rare_terms": missing_rare,
                                }
                                scored_rows.append((total_score, raw_row))

                    scored_rows.sort(key=lambda pair: pair[0], reverse=True)
                    if is_generic_table or not scored_rows:
                        matched_raw = [pair[1] for pair in scored_rows[:top_k]]
                    else:
                        top_score = scored_rows[0][0]
                        strong_desc_exists = any(
                            scored_meta.get(id(r), {}).get("desc_hits", 0) > 0
                            and not scored_meta.get(id(r), {}).get("is_subject_only", False)
                            for _, r in scored_rows[:top_k]
                        )
                        shortlisted: List[Tuple[Any, ...]] = []
                        if strong_desc_exists:
                            # Stage 1.5 Contextual Shortlist: exclude subject-only false positives and
                            # weakly-overlapping noise (< 55% of top contextual score).
                            for sc, r in scored_rows:
                                meta = scored_meta.get(id(r), {})
                                if meta.get("is_subject_only") and not (
                                    meta.get("tnum_str") and meta["tnum_str"].lower() in query.lower()
                                ):
                                    continue
                                if sc >= top_score * 0.55 or len(shortlisted) == 0:
                                    shortlisted.append(r)
                                if len(shortlisted) >= min(top_k, 5):
                                    break
                        else:
                            # Only weak/subject-level candidates found: keep at most 3 and surface warning metadata
                            shortlisted = [r for _, r in scored_rows[:min(top_k, 3)]]
                        matched_raw = shortlisted

                rows_dicts = [
                    {safe_cols[i]: _serialize_preview_val(row[i]) for i in range(len(safe_cols))}
                    for row in matched_raw
                ]
                match_diagnostics = [
                    scored_meta.get(id(row), {}) for row in matched_raw
                ] if not explicit_ids and "scored_meta" in locals() else [{} for _ in matched_raw]
                return {"rows": rows_dicts, "agg": agg_info, "columns": safe_cols, "diagnostics": match_diagnostics}
            finally:
                con.close()

        all_parts: List[str] = []
        all_citations: List[Dict[str, Any]] = []
        all_rows: List[Dict[str, Any]] = []

        for rec in tables:
            res = await asyncio.to_thread(_query_one_table, rec)
            if res["agg"]:
                all_parts.append(
                    f"[DUCKDB ANALYTICAL RESULT - {rec.schema_name}.{rec.table_name}]\n"
                    + wrap_untrusted_metadata(json.dumps(res["agg"], default=str, ensure_ascii=False))
                )
                all_citations.append(
                    {
                        "id": f"duckdb_agg_{rec.id}",
                        "source_type": "duckdb_table",
                        "kb_id": str(rec.db_knowledgebase_id),
                        "duckdb_table_id": str(rec.id),
                        "source": f"DuckDB Table {rec.table_name}",
                        "table_name": f"{rec.schema_name}.{rec.table_name}",
                        "row_count": rec.row_count,
                        "last_synced_at": (rec.last_synced_at or rec.last_loaded_at).isoformat() if (rec.last_synced_at or rec.last_loaded_at) else None,
                        "supporting_text": json.dumps(res["agg"], default=str, ensure_ascii=False),
                    }
                )

            if res["rows"]:
                ticket_evidence_blocks: List[str] = []
                generic_rows: List[str] = []
                for idx, row in enumerate(res["rows"]):
                    # Clean HTML/Word CSS noise cleanly across text fields
                    cleaned_row: Dict[str, Any] = {}
                    for k, v in row.items():
                        if isinstance(v, str) and (("<" in v and ">" in v) or "mso-" in v.lower()):
                            cleaned_row[k] = HTMLNormalizer.clean_html(v)
                        else:
                            cleaned_row[k] = v

                    tnum = cleaned_row.get("ticket_num") or cleaned_row.get("ticket_code")
                    if tnum and (
                        "status_code" in cleaned_row
                        or "ticket_status" in cleaned_row
                        or "action_taken_resolution" in cleaned_row
                        or "subject" in cleaned_row
                    ):
                        st_code = str(cleaned_row.get("status_code") or cleaned_row.get("ticket_status") or "")
                        res_raw = str(cleaned_row.get("action_taken_resolution") or "").strip()
                        res_txt = "" if res_raw.upper() == "NULL" else res_raw
                        subj_txt = str(cleaned_row.get("subject") or "")
                        desc_txt = ""
                        for dc in ("description_plain_text", "desc_text", "description"):
                            cand = str(cleaned_row.get(dc) or "").strip()
                            if cand and cand.upper() != "NULL":
                                desc_txt = cand
                                break
                        ver = TicketEvidenceVerifier.verify_record(
                            profile=ticket_profile,
                            source_pk=str(cleaned_row.get("id") or cleaned_row.get("ticket_id") or idx),
                            ticket_num=str(tnum),
                            subject=subj_txt,
                            cleaned_description=desc_txt[:3000],
                            status_code=st_code,
                            resolution_text=res_txt,
                            raw_row=cleaned_row,
                            attachment_filenames=HTMLNormalizer.extract_attachment_filenames(
                                cleaned_row.get("attachment_file_paths")
                            ),
                        )
                        row_diag = (res.get("diagnostics") or [])[idx] if idx < len(res.get("diagnostics") or []) else {}
                        all_citations.append(
                            {
                                "id": f"duckdb_ticket_{ver.ticket_num}",
                                "source_type": "duckdb_table",
                                "kb_id": str(rec.db_knowledgebase_id),
                                "duckdb_table_id": str(rec.id),
                                "source": f"Ticket {ver.ticket_num}",
                                "ticket_num": ver.ticket_num,
                                "table_name": f"{rec.schema_name}.{rec.table_name}",
                                "status_code": ver.status_code,
                                "mapped_status": ver.mapped_status,
                                "effective_state": ver.effective_state.value,
                                "resolution_quality": ver.resolution_quality.value,
                                "freshness_status": "DUCKDB_SNAPSHOT",
                                "last_synced_at": (rec.last_synced_at or rec.last_loaded_at).isoformat() if (rec.last_synced_at or rec.last_loaded_at) else None,
                                "subject": ver.subject,
                                "cleaned_description": ver.cleaned_description,
                                "action_taken_resolution": ver.action_taken_resolution,
                                "branch_name": ver.branch_name,
                                "resolve_date": ver.resolve_date,
                                "supporting_text": f"[{ver.ticket_num}] {ver.subject} | Status: {ver.mapped_status} | Resolution: {ver.action_taken_resolution or 'None recorded'}",
                            }
                        )
                        priority_payload = {
                            "rank": idx + 1,
                            "ticket_num": ver.ticket_num,
                            "action_taken_resolution": ver.action_taken_resolution or None,
                            "resolution_quality": ver.resolution_quality.value,
                            "effective_state": ver.effective_state.value,
                            "status_code": ver.status_code,
                            "mapped_status": ver.mapped_status,
                            "subject": ver.subject,
                            "cleaned_description": ver.cleaned_description,
                            "matched_fields": row_diag.get("matched_fields") or ["subject", "description"],
                            "description_matched_terms": row_diag.get("description_matched_terms") or [],
                            "missing_rare_terms_in_description": row_diag.get("missing_rare_terms") or [],
                            "relevance_warning": (
                                "Matched on subject only; ticket description covers a different issue — verify relevance carefully and do NOT treat similar subject alone as proof."
                                if row_diag.get("is_subject_only")
                                else None
                            ),
                            "verification_notes": ver.verification_notes,
                            "supporting_metadata": {
                                k: cleaned_row.get(k)
                                for k in (
                                    "category",
                                    "sub_category",
                                    "sub_sub_category",
                                    "branch_name",
                                    "branch_code",
                                    "priority_code",
                                    "reason_for_onhold_pending",
                                    "entered_on",
                                    "resolve_date",
                                    "reopen_date",
                                )
                                if cleaned_row.get(k) not in (None, "")
                            },
                            "source_table": f"{rec.schema_name}.{rec.table_name}",
                        }
                        ticket_evidence_blocks.append(json.dumps(priority_payload, default=str, ensure_ascii=False))
                    else:
                        all_citations.append(
                            {
                                "id": f"duckdb_row_{rec.id}_{idx}",
                                "source_type": "duckdb_table",
                                "kb_id": str(rec.db_knowledgebase_id),
                                "duckdb_table_id": str(rec.id),
                                "source": f"DuckDB Table {rec.table_name}",
                                "table_name": f"{rec.schema_name}.{rec.table_name}",
                                "last_synced_at": (rec.last_synced_at or rec.last_loaded_at).isoformat() if (rec.last_synced_at or rec.last_loaded_at) else None,
                                "supporting_text": json.dumps(cleaned_row, default=str, ensure_ascii=False)[:800],
                            }
                        )
                        compact = {k: v for k, v in cleaned_row.items() if v is not None and v != ""}
                        generic_rows.append(json.dumps(compact, default=str, ensure_ascii=False))

                    all_rows.append(cleaned_row)

                if ticket_evidence_blocks:
                    all_parts.append(
                        f"[STRUCTURED TICKET EVIDENCE]\n"
                        + f"(Source: DuckDB {rec.schema_name}.{rec.table_name} | Total Indexed Rows: {rec.row_count})\n"
                        + wrap_untrusted_metadata("\n".join(ticket_evidence_blocks))
                    )
                if generic_rows:
                    all_parts.append(
                        f"[DUCKDB TABLE EVIDENCE - {rec.schema_name}.{rec.table_name} | Total Rows: {rec.row_count}]\n"
                        + wrap_untrusted_metadata("\n".join(generic_rows))
                    )

        return {
            "context_text": "\n\n".join(all_parts).strip(),
            "citations": all_citations,
            "rows": all_rows,
        }
