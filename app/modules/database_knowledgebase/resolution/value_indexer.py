"""Phase 2 Setup Steps 1-4: Value Classification, Value Indexer & Code Meaning Drafter

1. Classify each text column by its number of distinct values:
   - Low (<= 2000, e.g. status, branch, product): index every value in `kb2_entity_values`.
   - High (customer names, addresses): don't index; use live lookup on the column.
   - Identifiers (policy number, vehicle number, phone): exact match after normalizing.
2. Build the value index with row counts (`frequency_count`) and index for fuzzy (`pg_trgm`) + semantic (`pgvector`).
3. Record code meanings (`meaning` + `synonyms`) drafted by LLM from samples and confirmed by client.
4. Flag new values (`is_new=True`) when a value first appears in a sync.
"""

import json
import logging
import re
import uuid
from typing import Any, Dict, List, Optional, Set
from openai import AsyncOpenAI
from sqlalchemy import select, update, and_, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.embeddings import EmbeddingGenerator
from ..knowledge.models.knowledge_items import KB2EntityValue
from ..models.column_alias import KBColumnAlias
from .profiler import is_column_sensitive

logger = logging.getLogger(__name__)
settings = get_settings()

LOW_CARDINALITY_THRESHOLD = 2000

_IDENTIFIER_TOKENS = (
    "policy_no", "policy_num", "policy_number", "vehicle_no", "vehicle_num", "vehicle_number",
    "reg_no", "registration_no", "phone", "ph_no", "mobile", "aadhaar", "pan_no", "gst",
    "chassis", "vin", "license", "licence", "account_no", "acct_no", "card_no", "invoice_no",
    "ticket_no", "claim_no", "clm_no", "ref_no", "code_id", "uuid", "guid",
)

_HIGH_CARDINALITY_TOKENS = (
    "customer_name", "cust_name", "full_name", "first_name", "last_name", "firstname",
    "lastname", "address", "street", "email", "mail", "description", "notes", "comment",
    "remarks", "subject", "body", "message",
)


def classify_text_column(
    column_name: str,
    data_type: Optional[str] = None,
    distinct_count: Optional[int] = None,
    override_method: Optional[str] = None,
) -> str:
    """
    Classify a column into: 'value_index' | 'live_lookup' | 'identifier' | 'code_mapping'.
    Respects explicit admin override if not 'auto'.
    """
    if override_method and override_method != "auto":
        return override_method

    c_low = (column_name or "").lower()
    if any(tok in c_low for tok in _IDENTIFIER_TOKENS) or c_low.endswith("_id"):
        return "identifier"

    if any(tok in c_low for tok in _HIGH_CARDINALITY_TOKENS):
        return "live_lookup"

    if distinct_count is not None:
        if distinct_count <= 25:
            return "code_mapping" if any(k in c_low for k in ("cd", "code", "st_", "status", "flg", "flag", "type", "tier")) else "value_index"
        if distinct_count <= LOW_CARDINALITY_THRESHOLD:
            return "value_index"
        return "live_lookup"

    return "value_index"


def _quote_pg(ident: str) -> str:
    return '"' + str(ident).replace('"', '""') + '"'


class ValueIndexBuilder:
    """Builds and refreshes `kb2_entity_values` for low-cardinality & coded columns."""

    @classmethod
    async def sync_value_index(
        cls,
        session: AsyncSession,
        tenant_id: uuid.UUID,
        kb_id: uuid.UUID,
        conn_config: Any,
        target_table: Optional[str] = None,
        target_column: Optional[str] = None,
        max_distinct: int = LOW_CARDINALITY_THRESHOLD,
    ) -> Dict[str, Any]:
        """
        Sync distinct values + row counts for low-cardinality text columns into `kb2_entity_values`.
        Flags newly discovered values with `is_new=True`.
        """
        conds = [KBColumnAlias.db_knowledgebase_id == kb_id]
        if target_table:
            conds.append(func.lower(KBColumnAlias.table_name) == target_table.lower())
        if target_column:
            conds.append(func.lower(KBColumnAlias.column_name) == target_column.lower())

        res = await session.execute(select(KBColumnAlias).where(and_(*conds)))
        col_records = list(res.scalars().all())
        if not col_records:
            return {"columns_indexed": 0, "values_synced": 0, "new_values_flagged": 0}

        # Filter to text/code columns classified as value_index or code_mapping
        candidate_cols: List[KBColumnAlias] = []
        for r in col_records:
            if r.is_sensitive or is_column_sensitive(r.column_name) or r.is_primary_key:
                continue
            dtype = (r.data_type or "").lower()
            is_text_like = any(k in dtype for k in ("char", "text", "varchar", "enum", "citext", "smallint", "int2")) or not dtype
            if not is_text_like:
                continue
            method = classify_text_column(
                column_name=r.column_name,
                data_type=r.data_type,
                distinct_count=r.distinct_count,
                override_method=getattr(r, "value_matching_method", "auto"),
            )
            if method in ("value_index", "code_mapping"):
                candidate_cols.append(r)

        if not candidate_cols or conn_config is None:
            return {"columns_indexed": 0, "values_synced": 0, "new_values_flagged": 0}

        # Fetch existing values to detect newly appearing values
        existing_res = await session.execute(
            select(
                KB2EntityValue.table_name,
                KB2EntityValue.column_name,
                KB2EntityValue.normalized_value,
            ).where(KB2EntityValue.db_knowledgebase_id == kb_id)
        )
        existing_keys: Set[tuple[str, str, str]] = {
            (r.table_name.lower(), r.column_name.lower(), r.normalized_value.lower())
            for r in existing_res.all()
        }

        values_synced = 0
        new_values_flagged = 0
        columns_indexed = 0
        texts_to_embed: List[tuple[uuid.UUID, str]] = []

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
            for col_rec in candidate_cols:
                q_tbl = _quote_pg(col_rec.table_name)
                q_col = _quote_pg(col_rec.column_name)
                try:
                    rows = await conn.fetch(
                        f"SELECT {q_col}::text AS val, COUNT(*)::int AS cnt "
                        f"FROM {q_tbl} WHERE {q_col} IS NOT NULL "
                        f"GROUP BY {q_col} ORDER BY cnt DESC LIMIT {int(max_distinct) + 1}",
                        timeout=3.0,
                    )
                except Exception as q_err:
                    logger.debug(f"[ValueIndexer] Skipped {col_rec.table_name}.{col_rec.column_name}: {q_err}")
                    continue

                if len(rows) > max_distinct:
                    continue

                columns_indexed += 1
                for r in rows:
                    raw_val = str(r["val"]).strip()
                    if not raw_val:
                        continue
                    norm_val = raw_val.lower()[:250]
                    cnt = int(r["cnt"] or 0)
                    is_new_val = (col_rec.table_name.lower(), col_rec.column_name.lower(), norm_val) not in existing_keys

                    val_id = uuid.uuid4()
                    stmt = pg_insert(KB2EntityValue).values(
                        id=val_id,
                        tenant_id=tenant_id,
                        db_knowledgebase_id=kb_id,
                        table_name=col_rec.table_name,
                        column_name=col_rec.column_name,
                        raw_value=raw_val,
                        normalized_value=norm_val,
                        frequency_count=cnt,
                        is_new=is_new_val,
                        status="new" if is_new_val else "verified",
                    ).on_conflict_do_update(
                        constraint="uq_kb2_entity_val",
                        set_={
                            "raw_value": raw_val,
                            "frequency_count": cnt,
                            "last_seen_at": func.now(),
                        },
                    ).returning(KB2EntityValue.id)
                    ins_res = await session.execute(stmt)
                    persisted_id = ins_res.scalar_one()
                    values_synced += 1
                    if is_new_val:
                        new_values_flagged += 1
                        texts_to_embed.append((persisted_id, f"{col_rec.table_name}.{col_rec.column_name}: {raw_val}"))
        finally:
            await conn.close()

        # Batch embed new values into pgvector
        if texts_to_embed:
            for i in range(0, len(texts_to_embed), 32):
                chunk = texts_to_embed[i : i + 32]
                try:
                    vecs = await EmbeddingGenerator.generate_embeddings_batch([t[1] for t in chunk])
                    for (vid, _), vec in zip(chunk, vecs):
                        await session.execute(
                            update(KB2EntityValue).where(KB2EntityValue.id == vid).values(embedding=vec)
                        )
                except Exception as emb_err:
                    logger.debug(f"[ValueIndexer] Embedding batch skipped: {emb_err}")

        await session.commit()
        return {
            "columns_indexed": columns_indexed,
            "values_synced": values_synced,
            "new_values_flagged": new_values_flagged,
        }

    @staticmethod
    def _heuristic_draft_value(raw_value: str) -> Optional[tuple[str, List[str]]]:
        """Deterministic fallback to draft meaning and synonyms when LLM is unavailable."""
        val = (raw_value or "").strip()
        if not val:
            return None

        _COMMON_CODES = {
            "P": ("Pending", ["open", "in progress", "not settled"]),
            "A": ("Approved", ["settled", "passed", "cleared"]),
            "R": ("Rejected", ["declined", "denied"]),
            "Y": ("Yes", ["true", "active"]),
            "N": ("No", ["false", "inactive"]),
            "1": ("Active / Yes", ["true", "enabled"]),
            "0": ("Inactive / No", ["false", "disabled"]),
        }
        if val.upper() in _COMMON_CODES:
            return _COMMON_CODES[val.upper()]

        # Email or comma-separated email list
        if "@" in val:
            parts = [p.strip() for p in val.split(",") if p.strip()]
            names: List[str] = []
            syns: List[str] = []
            for p in parts:
                local = p.split("@", 1)[0]
                tokens = [t for t in re.split(r"[._\-+]+", local) if t]
                if tokens:
                    pretty = " ".join(t.capitalize() if len(t) > 1 else t.upper() for t in tokens)
                    names.append(pretty)
                    syns.append(" ".join(t.lower() for t in tokens))
                    if len(tokens[0]) > 2:
                        syns.append(tokens[0].lower())
            if names:
                meaning = ", ".join(names[:3]) + (f" (+{len(names) - 3} more)" if len(names) > 3 else "")
                return (meaning[:250], list(dict.fromkeys(syns))[:5])

        # snake_case / kebab-case / delimited text
        cleaned = re.sub(r"[_\-]+", " ", val).strip()
        if cleaned and cleaned != val:
            pretty = cleaned.title()
            syns = [cleaned.lower()]
            return (pretty[:250], syns)

        # Plain text fallback
        if len(val) > 2:
            return (val[:250], [val.lower()])
        return None

    @classmethod
    async def draft_code_meanings(
        cls,
        session: AsyncSession,
        kb_id: uuid.UUID,
        table_name: str,
        column_name: str,
    ) -> List[Dict[str, Any]]:
        """Draft human-readable meanings and user synonyms for coded or unverified values."""
        res = await session.execute(
            select(KB2EntityValue).where(
                KB2EntityValue.db_knowledgebase_id == kb_id,
                func.lower(KB2EntityValue.table_name) == table_name.lower(),
                func.lower(KB2EntityValue.column_name) == column_name.lower(),
            ).order_by(KB2EntityValue.frequency_count.desc().nullslast())
        )
        rows = list(res.scalars().all())
        if not rows:
            return []

        unverified_rows = [r for r in rows if r.status != "verified"]
        raw_vals = [r.raw_value for r in unverified_rows[:30]]
        drafted_map: Dict[str, Dict[str, Any]] = {}

        api_key = getattr(settings, "deepinfra_api_key", None)
        if api_key and raw_vals:
            client = AsyncOpenAI(
                api_key=api_key,
                base_url=getattr(settings, "deepinfra_api_url", None) or "https://api.deepinfra.com/v1/openai",
                timeout=30.0,
            )
            models_to_try = [
                getattr(settings, "model_extraction", None),
                getattr(settings, "model_extraction_fallback", None),
                getattr(settings, "sql_generation_model_fallback", "deepseek-ai/DeepSeek-V3"),
            ]
            models_to_try = [m for i, m in enumerate(models_to_try) if m and m not in models_to_try[:i]]

            prompt = (
                f"For column `{table_name}.{column_name}`, explain what each stored code/value means and list 2-3 short synonyms users might type.\n"
                f"Stored values: {json.dumps(raw_vals, ensure_ascii=False)}\n"
                "Return strict JSON with key `values`: list of `{stored, meaning, synonyms}`."
            )
            for model in models_to_try:
                try:
                    resp = await client.chat.completions.create(
                        model=model,
                        temperature=0.1,
                        max_tokens=1500,
                        response_format={"type": "json_object"},
                        messages=[
                            {"role": "system", "content": "Return valid JSON only."},
                            {"role": "user", "content": prompt},
                        ],
                    )
                    content = (resp.choices[0].message.content or "").strip()
                    if content.startswith("```"):
                        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.DOTALL).strip()
                    parsed = json.loads(content)
                    items = parsed.get("values") if isinstance(parsed, dict) else parsed
                    for item in (items or []):
                        if not isinstance(item, dict):
                            continue
                        key = item.get("stored") or item.get("raw_value") or item.get("value") or item.get("code")
                        if key is not None:
                            k_str = str(key).strip()
                            drafted_map[k_str] = item
                            drafted_map[k_str.lower()] = item
                    if drafted_map:
                        break
                except Exception as llm_err:
                    logger.warning(f"[ValueIndexer] LLM code meaning draft attempt ({model}) failed: {llm_err}")

        updated_items: List[Dict[str, Any]] = []
        for r in unverified_rows:
            d = drafted_map.get(r.raw_value.strip()) or drafted_map.get(r.raw_value.strip().lower())
            if d and (d.get("meaning") or d.get("synonyms")):
                r.meaning = str(d.get("meaning") or r.raw_value).strip()[:250]
                r.synonyms = [str(s).strip() for s in (d.get("synonyms") or []) if str(s).strip()][:6]
                r.status = "ai_draft"
                r.is_new = False
            else:
                heur = cls._heuristic_draft_value(r.raw_value)
                if heur:
                    r.meaning, r.synonyms = heur
                    r.status = "ai_draft"
                    r.is_new = False
                else:
                    continue
            updated_items.append({
                "raw_value": r.raw_value,
                "meaning": r.meaning,
                "synonyms": r.synonyms,
                "status": r.status,
            })

        await session.commit()
        return updated_items
