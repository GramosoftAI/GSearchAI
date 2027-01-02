"""NewDBService Orchestration Layer

Coordinates connection management, fast deterministic introspection,
Markdown cheat sheet generation, pgvector indexing, and grounded execution.
Zero heavy 7-stage background jobs - pure, fast, grounded architecture.
"""

import time
import uuid
import logging
from typing import Optional, List, Dict, Any, Tuple
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update

from app.modules.database_knowledgebase.models.database_knowledgebase import (
    DatabaseKnowledgebase,
    DatabaseSchemaSnapshot,
)
from app.modules.database_knowledgebase.models.embeddings import DatabaseSchemaEmbedding
from .schemas import (
    DBConnectionConfig,
    ConnectionTestResult,
    CanonicalSchema,
    SyncResult,
    QueryResponse,
)
from .connection import DatabaseConnector, CredentialVault
from .introspector import SchemaIntrospector
from .doc_generator import MarkdownDocGenerator
from .indexer import TableDocIndexer
from .retriever import TableDocRetriever
from .entity_resolver import EntityResolver
from .sql_generator import SQLGenerator
from .validator import SQLValidator
from .executor import QueryExecutor
from .synthesizer import AnswerSynthesizer
from app.modules.database_knowledgebase.observability.langfuse_bridge import (
    dbkb_stage_span,
    dbkb_workflow_trace,
    safe_stage_update,
    sanitize_db_result_summary,
    sanitize_db_sql_summary,
)

def convert_canonical_to_database_schema(schema: Any) -> Any:
    """
    Converts NEW_DB CanonicalSchema or dictionary into standard DatabaseSchema
    so that frontend 'Explore Schema' and existing endpoints work seamlessly.
    """
    from app.modules.database_knowledgebase.schemas.canonical import (
        DatabaseSchema,
        SchemaInfo,
        TableSchema,
        ColumnSchema,
        ColumnDataType,
        PrimaryKeySchema,
        ForeignKeySchema,
        RelationshipSchema,
        RelationshipType,
    )
    from app.modules.database_knowledgebase.schema.normalizer import PG_TYPE_MAP

    if isinstance(schema, DatabaseSchema):
        return schema

    if isinstance(schema, dict):
        if "schemas" in schema and "tables" not in schema:
            return DatabaseSchema(**schema)
        from .schemas import CanonicalSchema
        schema = CanonicalSchema(**schema)

    schemas_dict: Dict[str, SchemaInfo] = {}

    for tbl in schema.tables:
        s_name = tbl.schema_name or "public"
        if s_name not in schemas_dict:
            schemas_dict[s_name] = SchemaInfo(schema_name=s_name, tables={})

        columns_dict: Dict[str, ColumnSchema] = {}
        for idx, col in enumerate(tbl.columns, start=1):
            raw_t = (col.data_type or "text").lower().strip()
            dt = PG_TYPE_MAP.get(raw_t)
            if not dt:
                for k, v in PG_TYPE_MAP.items():
                    if k in raw_t:
                        dt = v
                        break
            if not dt:
                dt = ColumnDataType.OTHER

            extra_meta = {}
            if col.sample_values:
                extra_meta["sample_values"] = col.sample_values

            columns_dict[col.name] = ColumnSchema(
                name=col.name,
                data_type=dt,
                raw_data_type=col.data_type or "text",
                is_nullable=col.is_nullable,
                default_value=col.default_value,
                is_primary_key=col.is_primary_key,
                is_foreign_key=col.is_foreign_key,
                comment=col.description,
                ordinal_position=idx,
                classification="GENERAL",
                default_projection=True,
                extra_metadata=extra_meta,
            )

        pk_schema = None
        if tbl.primary_keys:
            pk_schema = PrimaryKeySchema(
                name=f"pk_{tbl.table_name}",
                constrained_columns=tbl.primary_keys,
            )

        fk_list = []
        rel_list = []
        for fk in tbl.foreign_keys:
            fk_name = f"fk_{tbl.table_name}_{fk.column_name}"
            fk_list.append(
                ForeignKeySchema(
                    name=fk_name,
                    constrained_columns=[fk.column_name],
                    referred_schema=fk.target_schema or "public",
                    referred_table=fk.target_table,
                    referred_columns=[fk.target_column],
                )
            )
            rel_list.append(
                RelationshipSchema(
                    source_schema=s_name,
                    source_table=tbl.table_name,
                    source_columns=[fk.column_name],
                    target_schema=fk.target_schema or "public",
                    target_table=fk.target_table,
                    target_columns=[fk.target_column],
                    relationship_type=RelationshipType.MANY_TO_ONE,
                    foreign_key_name=fk_name,
                )
            )

        table_schema = TableSchema(
            schema_name=s_name,
            table_name=tbl.table_name,
            table_type="VIEW" if tbl.is_view else "TABLE",
            comment=f"Markdown cheat sheet generated: {len(tbl.markdown_doc)} chars" if tbl.markdown_doc else None,
            columns=columns_dict,
            primary_key=pk_schema,
            foreign_keys=fk_list,
            relationships=rel_list,
            indexes=[],
            row_count_estimate=tbl.row_count,
        )
        schemas_dict[s_name].tables[tbl.table_name] = table_schema

    db_schema = DatabaseSchema(
        database_name=schema.database_name,
        database_type=schema.database_type or "postgresql",
        schemas=schemas_dict,
        fingerprint=schema.fingerprint,
        introspected_at=schema.introspected_at,
        metadata={"source": "NEW_DB", "table_count": len(schema.tables)},
    )
    db_schema.compute_summary()
    return db_schema


class NewDBService:
    """Service implementing the streamlined Grounded Docs architecture for NEW_DB."""

    def __init__(self, db: AsyncSession, tenant_id: str, user_id: Optional[Any] = None):
        self.db = db
        self.tenant_id = uuid.UUID(str(tenant_id))
        self.user_id = str(user_id) if user_id is not None else None
        self._request_id: Optional[str] = None
        self._trace_correlation: Optional[Any] = None

    async def test_adhoc_connection(self, config: DBConnectionConfig) -> ConnectionTestResult:
        """Test a database connection before saving."""
        return await DatabaseConnector.test_connection(config)

    async def register_database(
        self, user_id: uuid.UUID, name: str, config: DBConnectionConfig, description: Optional[str] = None
    ) -> Dict[str, Any]:
        """Save encrypted credentials and register database knowledgebase."""
        encrypted = CredentialVault.encrypt_config(config)
        kb_id = uuid.uuid4()

        kb = DatabaseKnowledgebase(
            id=kb_id,
            tenant_id=self.tenant_id,
            user_id=user_id,
            name=name,
            description=description,
            database_type=config.db_type.value,
            encrypted_credentials=encrypted,
            status="connected",
        )
        self.db.add(kb)
        await self.db.commit()

        return {
            "id": str(kb.id),
            "name": kb.name,
            "database_type": kb.database_type,
            "masked_dsn": config.masked_dsn,
            "status": kb.status,
        }

    async def get_connection_config(self, kb_id: uuid.UUID) -> Tuple[DatabaseKnowledgebase, DBConnectionConfig]:
        """Retrieve and decrypt credentials for a registered knowledgebase."""
        stmt = select(DatabaseKnowledgebase).where(
            DatabaseKnowledgebase.id == kb_id,
            DatabaseKnowledgebase.tenant_id == self.tenant_id,
        )
        res = await self.db.execute(stmt)
        kb = res.scalar_one_or_none()
        if not kb:
            raise ValueError(f"Database knowledgebase '{kb_id}' not found.")

        config = CredentialVault.decrypt_config(kb.encrypted_credentials)
        return kb, config

    async def sync_database(self, kb_id: uuid.UUID) -> SyncResult:
        """
        FAST SYNC PIPELINE:
        1. Deterministic Schema Introspection (tables, columns, PK, FK).
        2. Generate Markdown Cheat Sheets for each table.
        3. Vector Embed & Store Cheat Sheets in PostgreSQL pgvector.
        Completed in seconds without any heavy 7-stage profiling queue!
        """
        with dbkb_workflow_trace(
            name="new_db_sync",
            module="new_db",
            entry_point="new_db_service",
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            kb_id=kb_id,
            request_id=self._request_id,
            correlation=self._trace_correlation,
            avoid_duplicate_wrapper=True,
        ) as obs:
            res = await self._sync_database_impl(kb_id)
            obs.set_output(
                {
                    "success": res.success,
                    "schema_version": res.schema_version,
                    "table_count": res.table_count,
                    "column_count": res.column_count,
                    "docs_generated": res.docs_generated,
                    "embeddings_indexed": res.embeddings_indexed,
                    "elapsed_seconds": res.elapsed_seconds,
                }
            )
            return res

    async def _sync_database_impl(self, kb_id: uuid.UUID) -> SyncResult:
        start_time = time.perf_counter()
        kb, config = await self.get_connection_config(kb_id)

        # 1. Deterministic Introspection
        with dbkb_stage_span("new_db_introspect") as intr_sp:
            canonical_schema = await SchemaIntrospector.introspect(config)
            safe_stage_update(
                intr_sp,
                output={
                    "schema_version": canonical_schema.fingerprint,
                    "table_count": len(canonical_schema.tables),
                },
            )

        # 2. Generate Markdown Cheat Sheets for each table
        with dbkb_stage_span("new_db_markdown_docs", metadata={"table_count": len(canonical_schema.tables)}) as doc_sp:
            for table in canonical_schema.tables:
                table.markdown_doc = MarkdownDocGenerator.generate_table_markdown_deterministic(
                    table=table,
                    all_tables=canonical_schema.tables,
                )
            safe_stage_update(doc_sp, output={"docs_generated": len(canonical_schema.tables)})

        # 3. Store Snapshot (in standard DatabaseSchema format for UI and endpoint compatibility)
        db_canonical_schema = convert_canonical_to_database_schema(canonical_schema)
        snapshot_data = db_canonical_schema.model_dump(mode="json")
        total_cols = sum(len(t.columns) for t in canonical_schema.tables)

        snapshot = DatabaseSchemaSnapshot(
            id=uuid.uuid4(),
            tenant_id=self.tenant_id,
            db_knowledgebase_id=kb_id,
            schema_version=canonical_schema.fingerprint,
            schema_data=snapshot_data,
            table_count=len(canonical_schema.tables),
            column_count=total_cols,
            relationship_count=sum(len(t.foreign_keys) for t in canonical_schema.tables),
        )
        self.db.add(snapshot)

        # 4. Embed into pgvector
        with dbkb_stage_span("new_db_pgvector_index", metadata={"schema_version": canonical_schema.fingerprint}) as idx_sp:
            indexed_count = await TableDocIndexer.index_canonical_schema_docs(
                session=self.db,
                tenant_id=self.tenant_id,
                kb_id=kb_id,
                schema=canonical_schema,
            )
            safe_stage_update(idx_sp, output={"embeddings_indexed": indexed_count})

        # 4.1 Profile columns (null rate, distinct count, 5-10 samples) & seed approved joins + index column catalog
        with dbkb_stage_span("new_db_column_profile_and_catalog") as prof_sp:
            try:
                from app.modules.database_knowledgebase.resolution import TableColumnProfiler, ColumnCatalogIndexer
                tables_payload = [
                    {
                        "schema_name": t.schema_name,
                        "table_name": t.table_name,
                        "columns": [
                            {
                                "name": c.name,
                                "data_type": c.data_type,
                                "is_nullable": c.is_nullable,
                                "is_primary_key": c.is_primary_key,
                                "is_foreign_key": c.is_foreign_key,
                                "description": c.description,
                                "sample_values": c.sample_values or [],
                            }
                            for c in t.columns
                        ],
                        "foreign_keys": [
                            {
                                "column_name": fk.column_name,
                                "target_table": fk.target_table,
                                "target_column": fk.target_column,
                            }
                            for fk in t.foreign_keys
                        ],
                    }
                    for t in canonical_schema.tables
                ]
                await TableColumnProfiler.profile_kb(
                    session=self.db,
                    tenant_id=self.tenant_id,
                    kb_id=kb_id,
                    tables_info=tables_payload,
                    conn_config=config,
                )
                await ColumnCatalogIndexer.index_columns(
                    session=self.db,
                    kb_id=kb_id,
                )
                safe_stage_update(prof_sp, output={"profiled": True})
            except Exception as prof_err:
                logger.warning(f"[NEW_DB] Column profiling/indexing warning (non-fatal): {prof_err}")
                safe_stage_update(prof_sp, output={"profiled": False})

        # 5. Update KB state
        kb.status = "ready"
        kb.schema_version = canonical_schema.fingerprint
        await self.db.commit()

        elapsed = round(time.perf_counter() - start_time, 2)
        return SyncResult(
            success=True,
            kb_id=kb_id,
            schema_version=canonical_schema.fingerprint,
            table_count=len(canonical_schema.tables),
            column_count=total_cols,
            docs_generated=len(canonical_schema.tables),
            embeddings_indexed=indexed_count,
            elapsed_seconds=elapsed,
            message=f"Successfully synced and indexed {len(canonical_schema.tables)} tables in {elapsed}s",
        )

    async def query_database(
        self,
        kb_id: uuid.UUID,
        user_query: str,
        top_k: int = 6,
        model: Optional[str] = None,
        resolved_entities: Optional[List[Dict[str, Any]]] = None,
        selected_tables: Optional[List[str]] = None,
        conversation_history: Optional[List[Dict[str, Any]]] = None,
        user_id: Optional[uuid.UUID] = None,
    ) -> QueryResponse:
        """
        GROUNDED QUERY PIPELINE:
        1. Retrieve top-K table Markdown cheat sheets via pgvector cosine distance.
        2. Resolve live concrete entities (e.g. Arun -> User ID 113) + column distinct values.
        3. Generate grounded PostgreSQL via DeepSeek / OpenAI.
        4. Validate read-only AST safety via sqlglot.
        5. Execute query on client database with statement timeout and Zero-Row recovery.
        6. Synthesize executive natural-language answer with evidence rows.
        """
        with dbkb_workflow_trace(
            name="new_db_query",
            module="new_db",
            entry_point="new_db_service",
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            kb_id=kb_id,
            request_id=self._request_id,
            query=user_query,
            correlation=self._trace_correlation,
            metadata={"top_k": top_k, "model": model, "selected_tables": selected_tables or []},
            avoid_duplicate_wrapper=True,
        ) as obs:
            res = await self._query_database_impl(
                kb_id=kb_id,
                user_query=user_query,
                top_k=top_k,
                model=model,
                resolved_entities=resolved_entities,
                selected_tables=selected_tables,
                conversation_history=conversation_history,
            )
            disambig_req = bool(getattr(res, "disambiguation_options", None))
            obs.set_output(
                {
                    **sanitize_db_result_summary(
                        row_count=res.row_count,
                        columns=res.columns,
                        truncated=res.truncated,
                        execution_time_ms=res.execution_time_ms,
                        answer_preview=res.answer,
                        disambiguation_required=disambig_req,
                        disambiguation_entity_type=getattr(res, "disambiguation_entity_type", None),
                    ),
                    **sanitize_db_sql_summary(res.sql),
                }
            )
            return res

    async def _query_database_impl(
        self,
        kb_id: uuid.UUID,
        user_query: str,
        top_k: int = 6,
        model: Optional[str] = None,
        resolved_entities: Optional[List[Dict[str, Any]]] = None,
        selected_tables: Optional[List[str]] = None,
        conversation_history: Optional[List[Dict[str, Any]]] = None,
    ) -> QueryResponse:
        kb, config = await self.get_connection_config(kb_id)

        # 1. Check 1-turn short memory (continue vs different topic) and retrieve top-K table markdown docs
        from app.modules.database_knowledgebase.services.chat_session_service import (
            DBKBChatSessionService,
        )

        db_type_str = getattr(config.db_type, "value", str(config.db_type or "postgresql")).lower()
        effective_dialect = "postgres" if "post" in db_type_str else db_type_str
        followup_res = await DBKBChatSessionService.resolve_followup_with_last_turn(
            user_query=user_query,
            history=conversation_history,
            dialect=effective_dialect,
            model=model,
        )
        effective_query = followup_res.effective_query or user_query
        active_history = (
            [followup_res.previous_turn]
            if (followup_res.is_followup and followup_res.previous_turn)
            else None
        )

        with dbkb_stage_span("new_db_table_doc_retrieval", metadata={"top_k": top_k}) as ret_sp:
            retrieved_docs = await TableDocRetriever.retrieve_relevant_docs(
                session=self.db,
                tenant_id=self.tenant_id,
                kb_id=kb_id,
                user_query=effective_query,
                top_k=top_k,
            )

            effective_selected_tables = selected_tables or (
                followup_res.target_tables if (followup_res.is_followup and followup_res.target_tables) else None
            )
            if effective_selected_tables:
                sel_set = {t.split(".")[-1].strip().lower() for t in effective_selected_tables if t and t.strip()}
                if sel_set:
                    matched_docs = [
                        d for d in (retrieved_docs or [])
                        if d.get("table_name", "").split(".")[-1].lower() in sel_set
                    ]
                    found_names = {d.get("table_name", "").split(".")[-1].lower() for d in matched_docs}
                    for missing_t in sel_set - found_names:
                        emb_stmt = select(
                            DatabaseSchemaEmbedding.entity_key,
                            DatabaseSchemaEmbedding.document_text,
                            DatabaseSchemaEmbedding.metadata_json,
                        ).where(
                            DatabaseSchemaEmbedding.tenant_id == self.tenant_id,
                            DatabaseSchemaEmbedding.db_knowledgebase_id == kb_id,
                            DatabaseSchemaEmbedding.entity_type == "table_doc",
                            DatabaseSchemaEmbedding.entity_key.ilike(f"%{missing_t}%"),
                        ).limit(1)
                        emb_row = (await self.db.execute(emb_stmt)).first()
                        if emb_row:
                            meta = emb_row.metadata_json or {}
                            matched_docs.append({
                                "source": meta.get("source", f"{emb_row.entity_key}.md"),
                                "title": meta.get("title", emb_row.entity_key),
                                "text": emb_row.document_text,
                                "score": 1.0,
                                "table_name": meta.get("table_name", missing_t),
                                "schema_name": meta.get("schema_name", "public"),
                                "column_names": meta.get("column_names", []),
                            })
                    if matched_docs:
                        retrieved_docs = matched_docs

            if not retrieved_docs:
                safe_stage_update(ret_sp, output={"docs_count": 0})
                raise ValueError("No schema context found. Please run sync on this database first.")

            candidate_table_names = [d.get("table_name", "") for d in retrieved_docs]
            safe_stage_update(
                ret_sp,
                output={"docs_count": len(retrieved_docs), "candidate_tables": candidate_table_names[:15]},
            )

        # 2. Dynamic Entity & Column-Value Resolution
        resolved_users_list: List[Dict[str, Any]] = []
        resolved_col_values: List[Dict[str, Any]] = []
        disambiguation_notice = None
        disambig_options = None
        disambig_entity_type = None
        disambig_context = None

        with dbkb_stage_span("new_db_entity_resolution") as ent_sp:
            if resolved_entities:
                from app.modules.database_knowledgebase.semantic.value_alias_store import ValueAliasStore
                for ent in resolved_entities:
                    if not isinstance(ent, dict):
                        continue
                    is_col_val = (
                        ent.get("type") == "column_value"
                        or (
                            ent.get("column")
                            and (ent.get("value") is not None or ent.get("matched_value") is not None)
                            and (not ent.get("id") or not str(ent.get("id")).isdigit())
                        )
                    )
                    if is_col_val:
                        resolved_col_values.append(ent)
                        tbl = ent.get("table", "")
                        col = ent.get("column", "")
                        val = ent.get("value") if ent.get("value") is not None else ent.get("matched_value")
                        orig = ent.get("original_term") or ent.get("user_term") or ""
                        if orig and tbl and col and val is not None and ent.get("save_to_knowledge", True):
                            await ValueAliasStore.record_learned_value(
                                session=self.db,
                                kb_id=kb_id,
                                tenant_id=self.tenant_id,
                                table_name=tbl,
                                column_name=col,
                                user_term=orig,
                                resolved_value=str(val),
                                source="user_disambiguation",
                            )
                            try:
                                await self.db.commit()
                            except Exception:
                                pass
                    elif ent.get("id"):
                        resolved_users_list.append({
                            "id": ent.get("id"),
                            "name": ent.get("name") or ent.get("label"),
                            "role": ent.get("role"),
                            "suggested_columns": ent.get("suggested_columns", ["user_id", "author_id", "assigned_to_id"]),
                        })
            if not resolved_users_list:
                try:
                    users = await EntityResolver.get_all_users(config)
                    resolution_res = EntityResolver.resolve_all_user_entities(effective_query, users)
                    ambiguous = resolution_res.get("ambiguous_entities", [])
                    if ambiguous:
                        first_amb = ambiguous[0]
                        disambig_options = [
                            {
                                "id": c.get("id"),
                                "name": f"{c.get('firstname', '')} {c.get('lastname', '')}".strip() or c.get("login"),
                                "login": c.get("login", ""),
                            }
                            for c in first_amb.get("candidates", [])[:8]
                        ]
                        disambiguation_notice = f"Found multiple matching users for '{first_amb.get('matched_term')}'"
                        disambig_entity_type = "user"
                    else:
                        resolved_users_list = resolution_res.get("resolved_users", [])
                        if resolution_res.get("notices"):
                            disambiguation_notice = "; ".join(resolution_res.get("notices"))
                except Exception as e:
                    logger.debug(f"[NEW_DB] User entity resolution skipped: {e}")
            safe_stage_update(
                ent_sp,
                output={
                    "resolved_users_count": len(resolved_users_list),
                    "pre_resolved_col_values_count": len(resolved_col_values),
                    "ambiguous_user_candidates": len(disambig_options or []),
                },
            )

        # 2.5 Hybrid Column & Metric Resolution (Steps 1-3 + Edge Cases)
        shortlist_columns_dicts: Optional[List[Dict[str, Any]]] = None
        matching_metrics_dicts: Optional[List[Dict[str, Any]]] = None
        approved_joins_list: Optional[List[Dict[str, Any]]] = None
        with dbkb_stage_span("new_db_column_and_metric_resolution") as col_sp:
            try:
                from app.modules.database_knowledgebase.resolution import ColumnResolutionService
                col_resolver = ColumnResolutionService(db=self.db, tenant_id=self.tenant_id)
                active_tbls = {
                    d.get("table_name", "")
                    for d in retrieved_docs
                    if d.get("table_name") and d.get("table_name", "").lower() in user_query.lower()
                }
                col_outcome = await col_resolver.resolve_question_columns(
                    kb_id=kb_id,
                    question=user_query,
                    active_tables=active_tbls or None,
                    resolved_column_choices=resolved_entities,
                    top_k_columns=15,
                )
                if col_outcome.has_catalog:
                    if col_outcome.ambiguous_term and not disambig_options:
                        amb = col_outcome.ambiguous_term
                        safe_stage_update(col_sp, output={"has_catalog": True, "disambiguation_required": True})
                        return QueryResponse(
                            success=False,
                            query=user_query,
                            answer=amb["message"],
                            sql="",
                            rows=[],
                            columns=[],
                            row_count=0,
                            truncated=False,
                            execution_time_ms=0.0,
                            candidate_tables=candidate_table_names,
                            disambiguation_notice=amb["message"],
                            disambiguation_entity_type="column",
                            disambiguation_options=[
                                {
                                    "id": f"{c['table_name']}.{c['column_name']}",
                                    "type": "column",
                                    "table": c["table_name"],
                                    "column": c["column_name"],
                                    "matched_term": amb["term"],
                                    "save_synonym": True,
                                    "label": f"{c['table_name']}.{c['column_name']} — {c.get('business_name') or c['column_name']} ({c['match_pct']}% match)",
                                    "description": c.get("description"),
                                    "match_pct": c.get("match_pct"),
                                }
                                for c in amb.get("candidates", [])
                            ],
                        )
                    if col_outcome.no_matching_data:
                        safe_stage_update(col_sp, output={"has_catalog": True, "no_matching_data": True})
                        return QueryResponse(
                            success=True,
                            query=user_query,
                            answer=col_outcome.no_matching_reason or "The requested data is not available in the connected database catalog.",
                            sql="",
                            rows=[],
                            columns=[],
                            row_count=0,
                            truncated=False,
                            execution_time_ms=0.0,
                            candidate_tables=candidate_table_names,
                            disambiguation_notice=col_outcome.no_matching_reason,
                        )
                    if col_outcome.shortlist_columns:
                        shortlist_columns_dicts = [c.to_dict() for c in col_outcome.shortlist_columns]
                    if col_outcome.matching_metrics:
                        matching_metrics_dicts = [m.to_dict() for m in col_outcome.matching_metrics]
                    if col_outcome.approved_joins:
                        approved_joins_list = col_outcome.approved_joins
                safe_stage_update(
                    col_sp,
                    output={
                        "has_catalog": bool(col_outcome.has_catalog),
                        "shortlist_columns_count": len(shortlist_columns_dicts or []),
                        "matching_metrics_count": len(matching_metrics_dicts or []),
                        "approved_joins_count": len(approved_joins_list or []),
                    },
                )
            except Exception as col_res_err:
                from app.core.llm.gateway.exceptions import AIGatewayError
                if isinstance(col_res_err, AIGatewayError):
                    raise
                logger.debug("[NEW_DB] Column resolution skipped (%s)", type(col_res_err).__name__)
                safe_stage_update(col_sp, output={"skipped": True})

        # 2b. Column-Scoped Distinct Value Resolution (Hybrid ILIKE 3-to-max + pg_trgm + KB Cache)
        if not disambig_options:
            with dbkb_stage_span("new_db_column_value_resolution") as val_sp:
                try:
                    import re as _re
                    from app.modules.database_knowledgebase.semantic.value_resolver import resolve_column_values_with_disambiguation
                    from app.modules.database_knowledgebase.models.column_alias import KBColumnAlias

                    probe_table_cols: Dict[str, List[str]] = {}
                    for d in retrieved_docs[:4]:
                        t_n = d.get("table_name")
                        if not t_n:
                            continue
                        cols = list(d.get("column_names") or [])
                        if not cols and d.get("text"):
                            parsed_cols = _re.findall(r"^\|\s*([a-zA-Z0-9_]+)\s*\|", d.get("text", ""), _re.MULTILINE)
                            cols = [c for c in parsed_cols if c.lower() not in ("column", "column_name", "name", "---")]
                        if cols:
                            probe_table_cols[t_n] = cols

                    col_aliases_map: Dict[str, Dict[str, List[str]]] = {}
                    try:
                        ca_stmt = select(KBColumnAlias).where(KBColumnAlias.db_knowledgebase_id == kb_id)
                        ca_rows = (await self.db.execute(ca_stmt)).scalars().all()
                        for ca in ca_rows:
                            col_aliases_map.setdefault(ca.table_name, {})[ca.column_name] = ca.aliases if isinstance(ca.aliases, list) else []
                    except Exception:
                        pass

                    db_type_str = getattr(config.db_type, "value", str(config.db_type or "postgresql")).lower()

                    async def _newdb_probe_query(sql_str: str) -> List[Dict[str, Any]]:
                        rows, _, _, _ = await DatabaseConnector.execute_readonly_query(
                            config=config,
                            sql=sql_str,
                            timeout_seconds=5.0,
                            max_rows=100,
                        )
                        return rows or []

                    val_outcome = await resolve_column_values_with_disambiguation(
                        kb_id=kb_id,
                        user_query=effective_query,
                        table_columns=probe_table_cols,
                        dialect=db_type_str,
                        query_fn=_newdb_probe_query,
                        app_session=self.db,
                        tenant_id=self.tenant_id,
                        column_aliases=col_aliases_map if col_aliases_map else None,
                        pre_resolved_entities=resolved_entities,
                    )
                    if val_outcome.get("disambiguation"):
                        disambig = val_outcome["disambiguation"]
                        safe_stage_update(val_sp, output={"disambiguation_required": True})
                        return QueryResponse(
                            success=False,
                            query=user_query,
                            answer=disambig["message"],
                            sql="",
                            candidate_tables=candidate_table_names,
                            disambiguation_notice=disambig["message"],
                            disambiguation_options=disambig["options"],
                            disambiguation_entity_type="column_value",
                            disambiguation_context={
                                "original_term": disambig.get("original_term"),
                                "table": disambig.get("table"),
                                "column": disambig.get("column"),
                            },
                        )
                    if val_outcome.get("resolved_values"):
                        resolved_col_values.extend(val_outcome["resolved_values"])
                    if val_outcome.get("notices"):
                        joined = "; ".join(val_outcome["notices"])
                        disambiguation_notice = f"{disambiguation_notice} | {joined}" if disambiguation_notice else joined
                    safe_stage_update(
                        val_sp,
                        output={"resolved_values_count": len(val_outcome.get("resolved_values") or [])},
                    )
                except Exception as vr_exc:
                    logger.debug(f"[NEW_DB] Column value resolution skipped: {vr_exc}")
                    safe_stage_update(val_sp, output={"skipped": True})

        # 3. Grounded SQL Generation
        with dbkb_stage_span("new_db_sql_generation", metadata={"model": model}) as sql_sp:
            generated_sql_raw = await SQLGenerator.generate_sql(
                question=effective_query,
                retrieved_docs=retrieved_docs,
                resolved_users=resolved_users_list,
                resolved_column_values=resolved_col_values if resolved_col_values else None,
                conversation_history=active_history,
                model=model,
                shortlist_columns=shortlist_columns_dicts,
                matching_metrics=matching_metrics_dicts,
                approved_joins=approved_joins_list,
            )
            safe_stage_update(sql_sp, output=sanitize_db_sql_summary(generated_sql_raw))

        # 4. AST Validation & Read-Only Policy Enforcement + Catalog Validation (Step 5)
        with dbkb_stage_span("new_db_sql_validation") as val_sp:
            validated_sql = SQLValidator.validate_and_sanitize(generated_sql_raw)
            try:
                from app.modules.database_knowledgebase.resolution import SQLCatalogValidator
                from app.modules.database_knowledgebase.models.column_alias import KBColumnAlias
                cat_res = await self.db.execute(
                    select(KBColumnAlias.table_name, KBColumnAlias.column_name).where(
                        KBColumnAlias.db_knowledgebase_id == kb_id
                    )
                )
                catalog_by_table: Dict[str, set] = {}
                for r_tbl, r_col in cat_res.all():
                    catalog_by_table.setdefault(r_tbl.lower(), set()).add(r_col.lower())
                # Also include columns from retrieved_docs
                for d in retrieved_docs:
                    t_n = (d.get("table_name") or "").lower()
                    if t_n:
                        catalog_by_table.setdefault(t_n, set()).update(c.lower() for c in (d.get("column_names") or []))
                if catalog_by_table:
                    SQLCatalogValidator.validate_sql_against_catalog(
                        sql=validated_sql,
                        catalog_columns_by_table=catalog_by_table,
                        dialect=kb.database_type or "postgres",
                    )
            except ValueError:
                raise
            except Exception as cat_err:
                logger.debug(f"[NEW_DB] Catalog check notice: {cat_err}")
            safe_stage_update(val_sp, output=sanitize_db_sql_summary(validated_sql))

        # 5. Read-Only Database Execution (with Zero-Row recovery)
        with dbkb_stage_span("new_db_query_execution") as exec_sp:
            rows, columns, row_count, exec_ms, truncated, temporal_notice = await QueryExecutor.execute_query(
                config=config,
                sql=validated_sql,
                timeout_seconds=30.0,
                max_rows=200,
            )
            safe_stage_update(
                exec_sp,
                output=sanitize_db_result_summary(
                    row_count=row_count,
                    columns=columns,
                    truncated=truncated,
                    execution_time_ms=exec_ms,
                    temporal_notice=temporal_notice,
                ),
            )

        if temporal_notice:
            disambiguation_notice = (
                f"{disambiguation_notice} | {temporal_notice}" if disambiguation_notice else temporal_notice
            )

        # 6. Natural Language Answer Synthesis (with per-user, per-KB reversible column masking; omit_content=True prevents raw DB rows in synthesis prompt from entering telemetry)
        from app.modules.database_knowledgebase.masking import (
            ColumnMaskingContext,
            load_masked_column_rules,
        )

        masked_rules = await load_masked_column_rules(
            self.db, user_id=user_id, kb_id=kb_id
        )
        mask_ctx = ColumnMaskingContext(masked_rules=masked_rules, sql=validated_sql)
        synth_rows = (
            mask_ctx.mask_rows(rows, columns=columns)
            if mask_ctx.is_active
            else rows
        )

        with dbkb_stage_span("new_db_answer_synthesis", metadata={"row_count": row_count}, omit_content=True) as syn_sp:
            raw_llm_answer = await AnswerSynthesizer.synthesize(
                question=effective_query,
                sql=validated_sql,
                rows=synth_rows,
                columns=columns,
                row_count=row_count,
                truncated=truncated,
                model=model,
            )
            answer_text = (
                mask_ctx.demask_text(raw_llm_answer) or raw_llm_answer
                if mask_ctx.has_mappings
                else raw_llm_answer
            )
            masking_trace = (
                mask_ctx.build_stage_trace(
                    stage="summarization",
                    before_demask=raw_llm_answer,
                    after_demask=answer_text,
                    configured_rules=masked_rules,
                )
                if mask_ctx.is_active
                else None
            )
            safe_stage_update(
                syn_sp,
                output=sanitize_db_result_summary(
                    row_count=row_count,
                    columns=columns,
                    truncated=truncated,
                    answer_preview=answer_text,
                ),
            )

        return QueryResponse(
            success=True,
            query=user_query,
            answer=answer_text,
            sql=validated_sql,
            rows=rows,
            columns=columns,
            row_count=row_count,
            truncated=truncated,
            execution_time_ms=exec_ms,
            candidate_tables=candidate_table_names,
            disambiguation_notice=disambiguation_notice,
            disambiguation_options=disambig_options,
            disambiguation_entity_type=disambig_entity_type,
            disambiguation_context=disambig_context,
            masking_trace=masking_trace,
        )

    async def get_table_docs(self, kb_id: uuid.UUID, table_name: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetch generated Markdown cheat sheets for review."""
        stmt = select(
            DatabaseSchemaEmbedding.entity_key,
            DatabaseSchemaEmbedding.document_text,
            DatabaseSchemaEmbedding.metadata_json,
        ).where(
            DatabaseSchemaEmbedding.tenant_id == self.tenant_id,
            DatabaseSchemaEmbedding.db_knowledgebase_id == kb_id,
            DatabaseSchemaEmbedding.entity_type == "table_doc",
        )
        if table_name:
            stmt = stmt.where(DatabaseSchemaEmbedding.entity_key.ilike(f"%{table_name}"))

        res = await self.db.execute(stmt)
        rows = res.all()
        return [
            {
                "table_name": r.entity_key,
                "text": r.document_text,
                "metadata": r.metadata_json,
            }
            for r in rows
        ]
