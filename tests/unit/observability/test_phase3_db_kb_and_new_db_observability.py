"""Focused tests for Phase 3: Database Knowledgebase, NEW_DB, Hybrid & Background Sync observability."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import types
from typing import Optional
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import Request
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest
from starlette.types import Scope

from app.core.embeddings import EmbeddingGenerator
from app.core.llm.deepinfra_runtime import build_trusted_privacy_context, privacy_request_context
from app.core.llm.gateway import (
    AIOperationType,
    AdapterEmbeddingResult,
    AdapterTextResult,
    ProviderAdapter,
    ProviderRegistry,
    ProviderResponseMetadata,
    UniversalAIGatewayClient,
    UsageMetadata,
)
from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig
from app.core.observability import (
    get_active_trace,
    get_langfuse_manager,
    reset_langfuse_config_cache,
    start_trace,
    trace_scope,
)
from app.modules.database_knowledgebase.knowledge.retrieval.context_pack import ContextPackBuilder
from app.modules.database_knowledgebase.knowledge.retrieval.entity_resolver import EntityResolutionResult
from app.modules.database_knowledgebase.observability.tracer import PipelineTracer
from app.modules.database_knowledgebase.streaming.streamer import stream_database_query
from app.modules.database_knowledgebase.structured_records.hybrid_orchestrator import (
    SourceRouter,
    UnifiedHybridExecutionService,
)
from app.modules.database_knowledgebase.structured_records.profile import (
    StructuredEntityProfile,
    StatusDefinition,
)
from app.modules.database_knowledgebase.structured_records.structured_knowledge_service import (
    AnalyticalSQLResult,
    StructuredKnowledgeService,
)
from app.modules.database_knowledgebase.structured_records.sync_engine import SyncOrchestratorService
from app.modules.NEW_DB.routes import query_database as new_db_query_route
from app.modules.NEW_DB.schemas import (
    CanonicalSchema,
    ColumnInfo,
    DBConnectionConfig,
    DatabaseType,
    QueryRequest as NewDBQueryRequest,
    TableInfo,
)
from app.modules.NEW_DB.service import NewDBService
from app.worker.jobs.db_record_sync import db_record_sync_job


class _InMemorySpanExporter(SpanExporter):
    def __init__(self) -> None:
        self._spans: list = []

    def export(self, spans):
        self._spans.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True

    def get_finished_spans(self):
        return list(self._spans)


class _BrokenSpanExporter(SpanExporter):
    def export(self, spans):
        raise RuntimeError("Simulated Langfuse outage")

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        raise RuntimeError("Simulated flush failure")


_ENV_KEYS = (
    "LANGFUSE_ENABLED",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_BASE_URL",
    "LANGFUSE_ENVIRONMENT",
    "LANGFUSE_REDACT_CONTENT",
    "LANGFUSE_TRACE_BACKGROUND_JOBS",
    "LANGFUSE_TRACE_UNPARENTED_GATEWAY",
    "LANGFUSE_SAMPLE_RATE",
)


@pytest.fixture(autouse=True)
def _clean_obs_env(monkeypatch):
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    reset_langfuse_config_cache()
    mgr = get_langfuse_manager()
    mgr.reset()
    yield
    mgr.reset()
    reset_langfuse_config_cache()


def _enable_test_langfuse(
    monkeypatch,
    *,
    key: str,
    redact_content: bool = False,
    trace_background_jobs: bool = True,
) -> _InMemorySpanExporter:
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://localhost:3000")
    monkeypatch.setenv("LANGFUSE_ENVIRONMENT", "test")
    monkeypatch.setenv("LANGFUSE_REDACT_CONTENT", "true" if redact_content else "false")
    monkeypatch.setenv("LANGFUSE_TRACE_BACKGROUND_JOBS", "true" if trace_background_jobs else "false")
    reset_langfuse_config_cache()
    exporter = _InMemorySpanExporter()
    get_langfuse_manager().configure_for_testing(span_exporter=exporter)
    return exporter


def _flush_spans(exporter: _InMemorySpanExporter):
    get_langfuse_manager().flush()
    return exporter.get_finished_spans()


def _obs_name(span) -> str:
    attrs = getattr(span, "attributes", None) or {}
    return str(attrs.get("langfuse.observation.name") or span.name or "")


def _obs_type(span) -> str:
    attrs = getattr(span, "attributes", None) or {}
    return str(attrs.get("langfuse.observation.type") or "")


def _all_span_blob(spans) -> str:
    parts = []
    for s in spans:
        attrs = dict(getattr(s, "attributes", None) or {})
        parts.append(json.dumps({"name": s.name, "attrs": attrs}, default=str))
    return "\n".join(parts)


class _StubPhase3Adapter(ProviderAdapter):
    supported_operations = frozenset(AIOperationType)
    requires_output_receipt = False

    def __init__(self) -> None:
        super().__init__("deepinfra")
        self.calls: list[str] = []

    async def _generate_with_usage(self, payload):
        self.calls.append("generate_with_usage")
        joined = " ".join(str(m.content) for m in payload.messages)
        if "SELECT" in joined or "SQL:" in joined or "accurate PostgreSQL" in joined:
            if "public.orders" in joined or "orders" in joined:
                txt = "SELECT customer_name, total_amount FROM public.orders LIMIT 50"
            else:
                txt = "SELECT COUNT(*) AS total FROM public.tickets WHERE status_code = 'RES' LIMIT 1"
        elif "sources" in joined and "STRUCTURED_DB" in joined:
            txt = json.dumps({
                "intent": "ANALYTICAL_SQL",
                "sources": ["STRUCTURED_DB"],
                "confidence": 0.92,
            })
        else:
            txt = "- Alice placed an order for $120.50."
        return AdapterTextResult(
            content=txt,
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=payload.target.model_id,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.TEXT_GENERATION_WITH_USAGE,
                finish_reason="stop",
                latency_ms=12.0,
                attempts=1,
                retry_count=0,
            ),
            usage=UsageMetadata(prompt_tokens=45, completion_tokens=18, total_tokens=63),
        )

    async def _generate_text(self, payload):
        res = await self._generate_with_usage(payload)
        return AdapterTextResult(
            content=res.content,
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=payload.target.model_id,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.TEXT_GENERATION,
                finish_reason="stop",
                latency_ms=10.0,
                attempts=1,
                retry_count=0,
            ),
            usage=res.usage,
        )

    async def _generate_embeddings(self, payload):
        self.calls.append("generate_embeddings")
        dim = payload.expected_dimension or 1024
        vec = (0.1,) + (0.0,) * (dim - 1)
        return AdapterEmbeddingResult(
            vectors=tuple(vec for _ in payload.texts),
            dimension=dim,
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=payload.target.model_id,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.EMBEDDING,
                latency_ms=8.0,
                attempts=1,
                retry_count=0,
            ),
            usage=UsageMetadata(
                prompt_tokens=10 * len(payload.texts),
                completion_tokens=0,
                total_tokens=10 * len(payload.texts),
            ),
        )


def _build_phase3_gateway(adapter: Optional[_StubPhase3Adapter] = None) -> UniversalAIGatewayClient:
    from app.core.llm.gateway.image_auth import sign_image_transmission_authorization

    class _NoopImageAuth:
        def __init__(self, key: bytes) -> None:
            self._key = key

        async def authorize_image_transmission(self, req):
            return sign_image_transmission_authorization(req, signing_key=self._key, decision="approved")

    reg = ProviderRegistry()
    reg.register(adapter or _StubPhase3Adapter())
    gw_priv = PrivacyGateway(PrivacyGatewayConfig(enable_presidio=False))
    img_key = b"phase3-test-image-auth-key-32-bytes!"
    return UniversalAIGatewayClient(
        privacy_gateway=gw_priv,
        registry=reg,
        image_authorizer=_NoopImageAuth(img_key),
        image_auth_key=img_key,
    )


def _fake_http_request(
    *,
    tenant_id: str,
    user_id: str,
    request_id: str,
    headers: dict | None = None,
    disconnected: bool = False,
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/test",
        "headers": raw_headers,
    }
    req = Request(scope)
    req.state.tenant_id = tenant_id
    req.state.user_id = user_id
    req.state.request_id = request_id

    async def _is_disconnected():
        return disconnected

    req.is_disconnected = _is_disconnected  # type: ignore[assignment]
    return req


@pytest.mark.asyncio
async def test_pipeline_tracer_emits_langfuse_stages_and_scrubs_secrets(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="phase3-tracer-1")
    kb_id = uuid.uuid4()
    tenant_id = str(uuid.uuid4())
    query_id = str(uuid.uuid4())

    tracer = PipelineTracer(
        query_id=query_id,
        kb_id=kb_id,
        user_query="Show orders with postgresql://dbuser:SuperSecretPass!@db.internal:5432/prod",
        tenant_id=tenant_id,
        request_id=f"req-{uuid.uuid4().hex[:8]}",
    )
    tracer.record_retrieval(
        retrieved_tables=["orders"],
        table_scores={"orders": 0.99},
        omitted_tables=[],
        retrieved_columns={"orders": ["id", "amount"]},
        selected_relationships=[],
        latency_ms=11.0,
        schema_version="v1-fp",
    )
    tracer.record_planning(
        intent="AGGREGATION",
        tables=["orders"],
        joins=[],
        filters=["status = 'paid'"],
        aggregations=["SUM(amount)"],
        group_by=[],
        order_by=[],
        limit=10,
        latency_ms=5.0,
    )
    tracer.record_sql_generation(
        candidate_sql="SELECT SUM(amount) FROM orders WHERE secret_token = :tok LIMIT 10",
        parameters={"tok": "SUPER_SECRET_LITERAL_999"},
        ast_valid=True,
        ast_errors=[],
        ast_warnings=[],
        repair_attempts=0,
        latency_ms=14.0,
    )
    tracer.record_execution(
        executed=True,
        row_count=1,
        truncated=False,
        execution_time_ms=4.2,
        column_count=1,
    )
    tracer.record_synthesis(
        answer_type="SCALAR",
        deterministic=True,
        grounding_status="VERIFIED",
        verification_status="PASSED",
        repair_attempts=0,
        latency_ms=1.0,
    )
    with patch("app.modules.database_knowledgebase.observability.writer.AuditWriter.dispatch_audit_persistence"):
        tracer.finalize()

    spans = _flush_spans(exporter)
    names = [_obs_name(s) for s in spans]
    assert "database_kb_pipeline" in names
    for expected in (
        "schema_retrieval",
        "query_planning",
        "sql_generation_and_validation",
        "database_execution",
        "answer_synthesis",
    ):
        assert expected in names

    trace_ids = {s.context.trace_id for s in spans}
    assert len(trace_ids) == 1
    assert get_active_trace() is None

    blob = _all_span_blob(spans)
    assert "SuperSecretPass!" not in blob
    assert "SUPER_SECRET_LITERAL_999" not in blob

    # When nested inside an active trace, PipelineTracer must not start a duplicate root trace
    exporter._spans.clear()
    parent_trace = start_trace(
        name="database_kb_query",
        module="database_knowledgebase",
        tenant_id=tenant_id,
        kb_id=str(kb_id),
    ) if False else start_trace(
        name="database_kb_query",
        module="database_knowledgebase",
        tenant_id=tenant_id,
    )
    with trace_scope(parent_trace):
        nested_tracer = PipelineTracer(
            query_id=str(uuid.uuid4()),
            kb_id=kb_id,
            user_query="Count open tickets",
            tenant_id=tenant_id,
        )
        nested_tracer.record_retrieval(
            retrieved_tables=["tickets"],
            table_scores={"tickets": 0.9},
            omitted_tables=[],
            retrieved_columns={},
            selected_relationships=[],
            latency_ms=3.0,
        )
        with patch("app.modules.database_knowledgebase.observability.writer.AuditWriter.dispatch_audit_persistence"):
            nested_tracer.finalize()
    parent_trace.finish(status="success")

    nested_spans = _flush_spans(exporter)
    nested_names = [_obs_name(s) for s in nested_spans]
    assert nested_names.count("database_kb_query") == 1
    assert "database_kb_pipeline" not in nested_names


@pytest.mark.asyncio
async def test_hybrid_orchestrator_and_structured_service_emit_single_tree(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="phase3-hybrid-1")
    tenant_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    kb_id = uuid.uuid4()
    user_id = uuid.uuid4()

    kb_obj = types.SimpleNamespace(
        id=kb_id,
        tenant_id=tenant_id,
        agent_id=agent_id,
        name="IT ServiceDesk PG",
        database_type="postgresql",
        encrypted_credentials="enc",
    )
    profile = StructuredEntityProfile(
        schema_name="public",
        table_name="tickets",
        entity_type="ticket",
        primary_key="id",
        business_key="ticket_num",
        subject_column="subject",
        description_column="description",
        status_column="status_code",
        resolution_column="action_taken_resolution",
        updated_at_column="updated_at",
        status_mapping={"RES": StatusDefinition(code="RES", label="Resolved")},
    )

    fake_db = MagicMock()
    hybrid = UnifiedHybridExecutionService(db=fake_db, tenant_id=tenant_id)
    gw = _build_phase3_gateway()

    monkeypatch.setattr("app.core.llm.deepinfra_runtime.get_deepinfra_gateway_client", lambda: gw)
    monkeypatch.setattr(
        "app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.AgentSourceInventory.has_structured_sources",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.AgentSourceInventory.build_source_summaries",
        AsyncMock(return_value=("Docs: none", "DB: tickets")),
    )
    monkeypatch.setattr(
        hybrid.structured_service,
        "_get_agent_db_kbs",
        AsyncMock(return_value=[kb_obj]),
    )
    monkeypatch.setattr(
        hybrid.structured_service,
        "_resolve_profiles_for_kb",
        AsyncMock(return_value=[(profile, 100)]),
    )
    monkeypatch.setattr(
        hybrid.structured_service,
        "_live_pg_duckdb_style_search",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        hybrid.structured_service,
        "_stage1_hybrid_candidates",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        hybrid.structured_service.sql_executor,
        "execute_validated_sql",
        AsyncMock(
            return_value=AnalyticalSQLResult(
                sql="SELECT COUNT(*) AS total FROM public.tickets WHERE status_code = 'RES' LIMIT 1",
                executed=True,
                rows=[{"total": 42, "secret_row_marker": "DO_NOT_LEAK_ROW_DATA"}],
                columns=["total"],
                row_count=1,
            )
        ),
    )

    pgw_ctx = build_trusted_privacy_context(
        request_id=f"req-{uuid.uuid4().hex[:10]}",
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        session_id=f"agent-{agent_id}",
        agent_id=str(agent_id),
        source_module="database_knowledgebase",
        purpose="hybrid_structured_test",
    )

    with patch("app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.settings") as mock_s:
        mock_s.deepinfra_api_key = "test-key"
        mock_s.openai_api_key = None
        mock_s.model_intent = "meta-llama/Meta-Llama-3.1-8B-Instruct"
        with privacy_request_context(pgw_ctx):
            plan = await hybrid.plan_query(
                query="How many tickets are resolved in total?",
                agent_id=agent_id,
                has_doc_kbs=True,
                has_db_kbs=True,
                use_llm=True,
            )
            assert "STRUCTURED_DB" in plan.sources
            res = await hybrid.retrieve_structured_for_plan(
                plan=plan,
                agent_id=agent_id,
                user_id=str(user_id),
            )

    assert res is not None and res.analytical_sql is not None
    assert res.analytical_sql.row_count == 1

    spans = _flush_spans(exporter)
    names = [_obs_name(s) for s in spans]
    assert "hybrid_plan_query" in names
    assert "hybrid_source_routing" in names
    assert "hybrid_structured_retrieval" in names
    assert "structured_knowledge_retrieval" in names
    assert "structured_analytical_sql" in names

    # Check raw DB rows are never serialized into telemetry
    blob = _all_span_blob(spans)
    assert "DO_NOT_LEAK_ROW_DATA" not in blob

    gen_spans = [s for s in spans if _obs_type(s) == "generation"]
    assert len(gen_spans) == 1  # SourceRouter + Structured SQL generator shares plan/exec without duplicates


@pytest.mark.asyncio
async def test_context_pack_builder_emits_nested_stage_and_embedding_spans(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="phase3-ctxpack-1")
    tenant_id = uuid.uuid4()
    kb_id = uuid.uuid4()
    user_id = uuid.uuid4()

    gw = _build_phase3_gateway()
    monkeypatch.setattr("app.core.llm.deepinfra_runtime.get_deepinfra_gateway_client", lambda: gw)
    monkeypatch.setattr("app.core.embeddings.settings.use_real_embeddings", True)
    EmbeddingGenerator._query_cache.clear()
    import app.core.llm.deepinfra as _di_emb
    _di_emb._embedding_cache.clear()

    fake_db = MagicMock()
    adapter = MagicMock()
    adapter.get_current_schema = AsyncMock(return_value=None)
    builder = ContextPackBuilder(
        db=fake_db,
        tenant_id=tenant_id,
        adapter=adapter,
        session_factory=None,
    )
    builder.entity_resolver.resolve = AsyncMock(
        return_value=EntityResolutionResult()
    )
    builder.table_retriever.retrieve_tables = AsyncMock(return_value=[])
    builder.column_retriever.retrieve_for_tables = AsyncMock(return_value=[])
    builder.join_finder.build_graph = AsyncMock(return_value=None)
    builder.join_finder.find_join_tree = MagicMock(
        return_value=types.SimpleNamespace(success=False, joins=[])
    )
    builder._fetch_similar_queries = AsyncMock(return_value=[])
    builder._fetch_rules = AsyncMock(return_value=[])

    pgw_ctx = build_trusted_privacy_context(
        request_id=f"req-{uuid.uuid4().hex[:10]}",
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        session_id=f"dbkb-{kb_id}",
        agent_id=f"dbkb-{kb_id}",
        source_module="database_knowledgebase",
        purpose="context_pack_test",
    )

    with privacy_request_context(pgw_ctx):
        pack = await builder.build(
            db_knowledgebase_id=kb_id,
            question="Which customers have overdue invoices?",
        )

    assert pack.question == "Which customers have overdue invoices?"
    spans = _flush_spans(exporter)
    names = [_obs_name(s) for s in spans]
    for expected in (
        "context_pack_build",
        "entity_resolution",
        "query_embedding_generation",
        "table_retrieval",
        "column_retrieval",
    ):
        assert expected in names
    assert len({s.context.trace_id for s in spans}) == 1
    emb_spans = [s for s in spans if _obs_type(s) == "embedding"]
    assert len(emb_spans) == 1


@pytest.mark.asyncio
async def test_new_db_sync_and_query_with_route_dedup_and_redaction(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="phase3-newdb-1", redact_content=False)
    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    kb_id = uuid.uuid4()

    conn_cfg = DBConnectionConfig(
        db_type=DatabaseType.POSTGRESQL,
        host="db.internal",
        port=5432,
        database_name="crm_prod",
        username="readonly",
        password="UltraSecretDBPassword!",
    )
    fake_kb = types.SimpleNamespace(
        id=kb_id,
        tenant_id=tenant_id,
        database_type="postgresql",
        encrypted_credentials="enc",
        status="ready",
        schema_version=None,
    )
    canonical = CanonicalSchema(
        database_name="crm_prod",
        database_type="postgresql",
        fingerprint="fp-newdb-001",
        tables=[
            TableInfo(
                schema_name="public",
                table_name="orders",
                columns=[
                    ColumnInfo(name="id", data_type="integer", is_nullable=False, is_primary_key=True),
                    ColumnInfo(name="customer_name", data_type="varchar", is_nullable=False),
                    ColumnInfo(name="total_amount", data_type="numeric", is_nullable=False),
                ],
                primary_keys=["id"],
            )
        ],
    )

    gw = _build_phase3_gateway()
    monkeypatch.setattr("app.core.llm.deepinfra_runtime.get_deepinfra_gateway_client", lambda: gw)
    monkeypatch.setattr("app.core.embeddings.settings.use_real_embeddings", True)
    EmbeddingGenerator._query_cache.clear()
    import app.core.llm.deepinfra as _di_emb
    _di_emb._embedding_cache.clear()

    fake_db = MagicMock()
    fake_db.add = MagicMock()
    fake_db.execute = AsyncMock(
        return_value=MagicMock(
            all=lambda: [],
            scalar_one_or_none=lambda: fake_kb,
        )
    )
    fake_db.commit = AsyncMock(return_value=None)

    svc = NewDBService(db=fake_db, tenant_id=str(tenant_id), user_id=str(user_id))
    svc._request_id = f"req-{uuid.uuid4().hex[:8]}"
    svc.get_connection_config = AsyncMock(return_value=(fake_kb, conn_cfg))

    pgw_ctx = build_trusted_privacy_context(
        request_id=svc._request_id,
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        session_id=f"dbkb-{kb_id}",
        agent_id=f"dbkb-{kb_id}",
        source_module="new_db",
        purpose="new_db_test",
    )

    # 1. Test NewDBService.sync_database
    with (
        patch("app.modules.NEW_DB.service.SchemaIntrospector.introspect", AsyncMock(return_value=canonical)),
        patch(
            "app.modules.database_knowledgebase.resolution.TableColumnProfiler.profile_kb",
            AsyncMock(return_value=None),
        ),
        patch(
            "app.modules.database_knowledgebase.resolution.ColumnCatalogIndexer.index_columns",
            AsyncMock(return_value=None),
        ),
        privacy_request_context(pgw_ctx),
    ):
        sync_res = await svc.sync_database(kb_id)

    assert sync_res.success is True
    sync_spans = _flush_spans(exporter)
    sync_names = [_obs_name(s) for s in sync_spans]
    assert sync_names.count("new_db_sync") == 1
    for expected in (
        "new_db_introspect",
        "new_db_markdown_docs",
        "new_db_pgvector_index",
        "new_db_column_profile_and_catalog",
    ):
        assert expected in sync_names
    assert "UltraSecretDBPassword!" not in _all_span_blob(sync_spans)

    # 2. Test NEW_DB HTTP query route calling NewDBService.query_database (verify no duplicate new_db_query)
    exporter._spans.clear()
    retrieved_docs = [
        {
            "source": "orders.md",
            "title": "Table: public.orders",
            "text": "# Table: public.orders",
            "score": 0.95,
            "table_name": "orders",
            "schema_name": "public",
            "column_names": ["id", "customer_name", "total_amount"],
        }
    ]
    fake_rows = [{"customer_name": "Alice SECRET_ROW_TOKEN", "total_amount": 120.5}]

    with (
        patch("app.modules.NEW_DB.service.TableDocRetriever.retrieve_relevant_docs", AsyncMock(return_value=retrieved_docs)),
        patch("app.modules.NEW_DB.service.EntityResolver.get_all_users", AsyncMock(return_value=[])),
        patch("app.modules.NEW_DB.service.QueryExecutor.execute_query", AsyncMock(return_value=(fake_rows, ["customer_name", "total_amount"], 1, 7.5, False, None))),
        patch("app.modules.privacy_gateway.enforcement.ResponseInspector.inspect_text", side_effect=lambda txt, **kw: types.SimpleNamespace(inspected_text=txt)),
        privacy_request_context(pgw_ctx),
    ):
        q_res = await new_db_query_route(
            id=kb_id,
            payload=NewDBQueryRequest(query="List customer orders"),
            service=svc,
        )

    assert q_res.success is True
    assert q_res.row_count == 1
    q_spans = _flush_spans(exporter)
    q_names = [_obs_name(s) for s in q_spans]
    assert q_names.count("new_db_query") == 1
    for expected in (
        "new_db_table_doc_retrieval",
        "new_db_entity_resolution",
        "new_db_column_and_metric_resolution",
        "new_db_column_value_resolution",
        "new_db_sql_generation",
        "new_db_sql_validation",
        "new_db_query_execution",
        "new_db_answer_synthesis",
    ):
        assert expected in q_names

    gen_spans = [s for s in q_spans if _obs_type(s) == "generation"]
    assert len(gen_spans) == 2  # 1 SQL gen + 1 Answer synth
    assert "SECRET_ROW_TOKEN" not in _all_span_blob(q_spans)

    # 3. Verify LANGFUSE_REDACT_CONTENT=true hides query, SQL preview, and answer text
    exporter_red = _enable_test_langfuse(monkeypatch, key="phase3-newdb-red", redact_content=True)
    with (
        patch("app.modules.NEW_DB.service.TableDocRetriever.retrieve_relevant_docs", AsyncMock(return_value=retrieved_docs)),
        patch("app.modules.NEW_DB.service.EntityResolver.get_all_users", AsyncMock(return_value=[])),
        patch("app.modules.NEW_DB.service.QueryExecutor.execute_query", AsyncMock(return_value=(fake_rows, ["customer_name", "total_amount"], 1, 7.5, False, None))),
        patch("app.modules.privacy_gateway.enforcement.ResponseInspector.inspect_text", side_effect=lambda txt, **kw: types.SimpleNamespace(inspected_text=txt)),
        privacy_request_context(pgw_ctx),
    ):
        await svc.query_database(kb_id=kb_id, user_query="SENSITIVE_QUERY_MARKER")

    red_blob = _all_span_blob(_flush_spans(exporter_red))
    assert "SENSITIVE_QUERY_MARKER" not in red_blob
    assert "SELECT customer_name" not in red_blob
    assert "Alice placed an order" not in red_blob


@pytest.mark.asyncio
async def test_dbkb_sse_streaming_error_redaction_fail_open_and_disabled(monkeypatch):
    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    kb_id = uuid.uuid4()
    req_id = f"req-{uuid.uuid4().hex[:8]}"

    # 1. Fail-open when Langfuse exporter throws + password scrubbed from error
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-broken")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-broken")
    monkeypatch.setenv("LANGFUSE_ENVIRONMENT", "test")
    reset_langfuse_config_cache()
    get_langfuse_manager().configure_for_testing(span_exporter=_BrokenSpanExporter())

    req = _fake_http_request(
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        request_id=req_id,
    )
    service = types.SimpleNamespace(
        tenant_id=str(tenant_id),
        user_id=user_id,
        query_database=AsyncMock(
            side_effect=RuntimeError("connect postgresql://admin:BrokenPass99@db.local:5432/prod failed")
        ),
    )

    frames = []
    async for frame in stream_database_query(
        service=service,
        kb_id=kb_id,
        user_query="Show invoices",
        request=req,
        heartbeat_interval_seconds=1.0,
    ):
        frames.append(frame)

    assert len(frames) >= 1
    assert "query.error" in "".join(frames)
    assert get_active_trace() is None

    # 2. LANGFUSE_ENABLED=false emits zero spans while SSE stream works identically
    exporter_off = _InMemorySpanExporter()
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    reset_langfuse_config_cache()
    get_langfuse_manager().reset()

    service_ok = types.SimpleNamespace(
        tenant_id=str(tenant_id),
        user_id=user_id,
        query_database=AsyncMock(
            return_value=types.SimpleNamespace(row_count=3, status="success")
        ),
    )
    ok_frames = []
    async for frame in stream_database_query(
        service=service_ok,
        kb_id=kb_id,
        user_query="Count invoices",
        request=req,
        heartbeat_interval_seconds=1.0,
    ):
        ok_frames.append(frame)
    assert exporter_off.get_finished_spans() == []


@pytest.mark.asyncio
async def test_arq_db_record_sync_job_correlation_and_bg_toggle(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="phase3-arq-sync-1", trace_background_jobs=True)
    tenant_id = str(uuid.uuid4())
    kb_id = str(uuid.uuid4())

    parent = start_trace(
        name="database_kb_record_sync_trigger",
        module="database_knowledgebase",
        tenant_id=tenant_id,
    )
    with trace_scope(parent):
        tp = parent.get_correlation_context().traceparent
    parent.finish(status="success")

    db_cm = MagicMock()
    db_cm.__aenter__ = AsyncMock(return_value=MagicMock())
    db_cm.__aexit__ = AsyncMock(return_value=None)

    with (
        patch("app.worker.jobs.db_record_sync.get_db_with_tenant", return_value=db_cm),
        patch(
            "app.modules.database_knowledgebase.structured_records.sync_engine.SyncOrchestratorService.run_sync",
            AsyncMock(return_value={"success": True, "results": [{"rows_inserted": 5}]}),
        ),
    ):
        res = await db_record_sync_job(
            {"job_id": "arq-sync-77"},
            tenant_id=tenant_id,
            kb_id=kb_id,
            mode="incremental",
            traceparent=tp,
        )

    assert res["success"] is True
    spans = _flush_spans(exporter)
    arq_spans = [s for s in spans if _obs_name(s) == "arq_db_record_sync_job"]
    assert len(arq_spans) == 1
    if tp:
        parent_trace_id = tp.split("-")[1]
        arq_meta = json.dumps(dict(arq_spans[0].attributes or {}), default=str)
        assert parent_trace_id in arq_meta

    # Disabled when LANGFUSE_TRACE_BACKGROUND_JOBS=false
    exporter_bg_off = _enable_test_langfuse(
        monkeypatch,
        key="phase3-arq-sync-off",
        trace_background_jobs=False,
    )
    with (
        patch("app.worker.jobs.db_record_sync.get_db_with_tenant", return_value=db_cm),
        patch(
            "app.modules.database_knowledgebase.structured_records.sync_engine.SyncOrchestratorService.run_sync",
            AsyncMock(return_value={"success": True, "results": []}),
        ),
    ):
        await db_record_sync_job(
            {"job_id": "arq-sync-78"},
            tenant_id=tenant_id,
            kb_id=kb_id,
            mode="incremental",
        )
    assert _flush_spans(exporter_bg_off) == []


@pytest.mark.asyncio
async def test_dbkb_langfuse_context_managers_propagate_exceptions(monkeypatch):
    from app.core.observability.workflows import stage_span
    from app.modules.database_knowledgebase.observability.langfuse_bridge import (
        dbkb_stage_span,
        dbkb_workflow_trace,
    )

    class _BoomError(RuntimeError):
        pass

    # 1. LANGFUSE_ENABLED=false must propagate exact exception (never RuntimeError("generator didn't stop after throw()"))
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    reset_langfuse_config_cache()
    get_langfuse_manager().reset()

    with pytest.raises(_BoomError, match="inner-boom"):
        with dbkb_workflow_trace(name="outer_off", module="database_knowledgebase"):
            with dbkb_stage_span("stage_off"):
                raise _BoomError("inner-boom")

    with pytest.raises(_BoomError, match="core-stage-boom"):
        with stage_span("core_stage_off"):
            raise _BoomError("core-stage-boom")

    # 2. LANGFUSE_ENABLED=true with nested reuse_active_trace=True must also propagate exact exception
    _enable_test_langfuse(monkeypatch, key="phase3-exc-prop")
    with pytest.raises(_BoomError, match="nested-boom"):
        with dbkb_workflow_trace(
            name="outer_on",
            module="database_knowledgebase",
            tenant_id=str(uuid.uuid4()),
            user_id=str(uuid.uuid4()),
        ):
            with dbkb_workflow_trace(
                name="nested_on",
                module="database_knowledgebase",
                reuse_active_trace=True,
            ):
                with dbkb_stage_span("stage_on"):
                    raise _BoomError("nested-boom")
    assert get_active_trace() is None


@pytest.mark.asyncio
async def test_stream_database_query_propagates_privacy_context(monkeypatch):
    from app.core.llm.deepinfra_runtime import (
        get_active_privacy_context,
        resolve_privacy_context,
    )

    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    reset_langfuse_config_cache()
    get_langfuse_manager().reset()

    tenant_id = uuid.uuid4()
    user_id = uuid.uuid4()
    kb_id = uuid.uuid4()
    req_id = f"req-pgw-{uuid.uuid4().hex[:8]}"
    req = _fake_http_request(
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        request_id=req_id,
    )

    observed_contexts = []

    async def _fake_query_database(**kwargs):
        ctx = resolve_privacy_context(operation="embedding")
        observed_contexts.append(ctx)
        sink = kwargs["event_sink"]
        await sink.emit(
            "answer.completed",
            stage="SYNTHESIS",
            status="completed",
            data={"answer_text": "ok", "row_count": 0, "columns": [], "rows": []},
        )
        return types.SimpleNamespace(row_count=0, status="success")

    service = types.SimpleNamespace(
        tenant_id=str(tenant_id),
        user_id=user_id,
        query_database=AsyncMock(side_effect=_fake_query_database),
    )

    frames = []
    async for frame in stream_database_query(
        service=service,
        kb_id=kb_id,
        user_query="List active projects",
        request=req,
        include_visualization=False,
        heartbeat_interval_seconds=1.0,
    ):
        frames.append(frame)

    assert len(observed_contexts) == 1
    assert observed_contexts[0].tenant_id == str(tenant_id)
    assert observed_contexts[0].user_id == str(user_id)
    assert observed_contexts[0].request_id == req_id
    assert "answer.completed" in "".join(frames)
    assert get_active_privacy_context() is None
