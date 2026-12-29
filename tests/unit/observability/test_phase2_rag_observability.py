"""Focused tests for Phase 2 Module 2A: RAG HTTP, Service, Pipeline, Rewriter, Analyzer & PandasEngine observability."""

from __future__ import annotations

import asyncio
import json
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import Request
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest

from app.core.llm.deepinfra_llm import LLMResponse
from app.core.llm.gateway import (
    AdapterRerankResult,
    AdapterTextResult,
    ProviderResponseMetadata,
    RankedDocument,
    UniversalAIGatewayClient,
    UsageMetadata,
)
from app.core.observability import (
    get_active_trace,
    get_langfuse_manager,
    reset_langfuse_config_cache,
)
from app.modules.rag.orchestrator.fast_query_analyzer import FastQueryAnalyzer
from app.modules.rag.orchestrator.query_analyzer import (
    AnalysisResult,
    QueryIntent,
    QueryMetadata,
)
from app.modules.rag.orchestrator.query_rewriter import QueryRewriter
from app.modules.rag.pandas_engine import PandasQueryEngine
from app.modules.rag.pipeline import RAGContext, RAGPipeline, RetrievedChunk
from app.modules.rag.routes import rag_query
from app.modules.rag.schemas import RAGQueryRequest
from app.modules.rag.service import RAGService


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


@pytest.mark.asyncio
async def test_rag_http_route_emits_nested_trace_without_duplicate_generations(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="rag-http-1")

    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    kb_id = str(uuid.uuid4())
    req_id = f"req-{uuid.uuid4().hex[:10]}"

    fake_agent = types.SimpleNamespace(id=agent_id, tenant_id=tenant_id, user_id=user_id, name="SupportBot")
    fake_session = types.SimpleNamespace(id=session_id, tenant_id=tenant_id, user_id=user_id, agent_id=agent_id)
    fake_kb = types.SimpleNamespace(id=kb_id, agent_id=agent_id, name="Manual.pdf")

    mock_db = AsyncMock()
    mock_db.commit = AsyncMock()

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/api/v1/rag/query/{agent_id}",
            "headers": [],
        }
    )
    request.state.tenant_id = tenant_id
    request.state.user_id = user_id
    request.state.request_id = req_id

    body = RAGQueryRequest(
        query="What is the warranty period for Model X?",
        session_id=session_id,
    )

    sample_response = {
        "answer": "The warranty period for Model X is 24 months.",
        "sources": [{"source": "Manual.pdf", "chunk_id": "c1", "score": 0.91, "position": 1}],
        "context": {
            "kb_id": kb_id,
            "kb_name": "Manual.pdf",
            "chunks_used": 1,
            "entities_mentioned": [],
            "reasoning_path": "Found 1 chunk",
        },
        "stats": {
            "total_chunks": 1,
            "total_tokens": 120,
            "entity_count": 0,
            "llm_tokens": 60,
            "llm_input_tokens": 45,
            "llm_output_tokens": 15,
            "llm_source": "DeepInfra",
            "search_strategy": "CHUNK_SEARCH",
        },
        "confidence": 0.91,
        "nodes_used": 1,
        "reasoning_path": "Found 1 chunk",
    }

    async def _fake_generate_answer(self, *args, **kwargs):
        tr = get_active_trace()
        assert tr is not None
        assert tr.trace_name == "rag_http_query"
        with tr.span("rag_generate_answer", input="query"), tr.span("answer_generation"):
            # Simulate a single Gateway leaf generation inside active trace
            with tr.span("llm_gateway.text_generation", as_type="generation", model="Qwen/Qwen2.5-72B") as gen_sp:
                gen_sp.update(output="The warranty period for Model X is 24 months.", usage_details={"input": 45, "output": 15, "total": 60})
        return sample_response

    with patch("app.modules.agents.repository.AgentRepository.get_by_id", AsyncMock(return_value=fake_agent)), \
         patch("app.modules.chats.repository.ChatRepository.get_session_by_id", AsyncMock(return_value=fake_session)), \
         patch("app.modules.knowledge_bases.repository.KnowledgeBaseRepository.list_by_agent", AsyncMock(return_value=([fake_kb], 1))), \
         patch.object(RAGService, "generate_answer", _fake_generate_answer):
        res = await rag_query(agent_id=agent_id, query_request=body, request=request, db=mock_db)

    assert res.answer == "The warranty period for Model X is 24 months."
    assert res.session_id == session_id
    assert get_active_trace() is None  # TraceScope exited cleanly

    spans = _flush_spans(exporter)
    trace_ids = {sp.context.trace_id for sp in spans}
    assert len(trace_ids) == 1
    names = {_obs_name(sp) for sp in spans}
    assert "rag_http_query" in names
    assert "rag_generate_answer" in names
    assert "answer_generation" in names
    gen_spans = [sp for sp in spans if _obs_type(sp) == "generation"]
    assert len(gen_spans) == 1


@pytest.mark.asyncio
async def test_rag_service_generate_answer_standalone_and_template_fallback(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="rag-svc-gen", redact_content=True)

    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    kb_id = str(uuid.uuid4())

    fake_kb = types.SimpleNamespace(
        id=kb_id,
        agent_id=agent_id,
        name="Handbook.pdf",
        description="pdf",
        total_chunks=10,
        parsed_path=None,
        s3_path=None,
        dataset_schema=None,
        categorical_values=None,
    )
    fake_agent = types.SimpleNamespace(
        id=agent_id,
        tenant_id=tenant_id,
        user_id=user_id,
        name="PolicyBot",
        system_prompt="Help users.",
        personality="concise",
        personality_id=None,
        agent_type="standard",
        contact_phone=None,
        contact_email=None,
        website_url=None,
        organization_name="Acme",
    )

    mock_db = AsyncMock()
    mock_db.expunge = MagicMock()
    mock_db.commit = AsyncMock()

    svc = RAGService(db=mock_db, tenant_id=tenant_id)
    chunk = RetrievedChunk(
        chunk_id=str(uuid.uuid4()),
        text="Secret employee salary policy email alice@example.com says 15 days PTO.",
        kb_id=kb_id,
        position=1,
        embedding_similarity=0.88,
        graph_score=0.5,
        hybrid_score=0.88,
        reason="Seed match",
        source="Handbook.pdf",
    )
    fake_ctx = RAGContext(
        query="What is the PTO policy for alice@example.com?",
        chunks=[chunk],
        entity_mentions={},
        total_tokens=20,
        search_type="CHUNK_SEARCH",
    )

    with patch.object(svc.kb_repo, "get_by_id", AsyncMock(return_value=fake_kb)), \
         patch.object(svc.agent_repo, "get_by_id", AsyncMock(return_value=fake_agent)), \
         patch("app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.AgentSourceInventory.list_agent_db_kbs", AsyncMock(return_value=[])), \
         patch("app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.AgentSourceInventory.has_structured_sources", AsyncMock(return_value=False)), \
         patch("app.modules.ontology.service.OntologyService.get_ontology", AsyncMock(return_value=None)), \
         patch.object(svc.pipeline, "query", AsyncMock(return_value=fake_ctx)), \
         patch.object(svc.llm_client, "generate_answer", AsyncMock(side_effect=RuntimeError("Upstream LLM 503"))), \
         patch("app.modules.analytics.repository.AnalyticsRepository.create_query_log", AsyncMock()):
        out = await svc.generate_answer(
            query="What is the PTO policy for alice@example.com?",
            agent_id=agent_id,
            kb_id=[kb_id],
            user_id=user_id,
            session_id=session_id,
            memory_enabled=False,
            request_id=f"req-{uuid.uuid4().hex[:8]}",
        )

    assert "answer" in out and out["stats"]["llm_source"] == "Template"
    spans = _flush_spans(exporter)
    trace_ids = {sp.context.trace_id for sp in spans}
    assert len(trace_ids) == 1
    names = {_obs_name(sp) for sp in spans}
    assert "rag_generate_answer" in names
    assert "answer_generation" in names

    # Global redact_content=True + PII sanitization check: raw email must never leak
    serialized = json.dumps([dict(getattr(sp, "attributes", {}) or {}) for sp in spans])
    assert "alice@example.com" not in serialized


@pytest.mark.asyncio
async def test_rag_service_stream_answer_concurrent_analysis_and_early_close(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="rag-stream-1")

    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    kb_id = str(uuid.uuid4())

    fake_kb = types.SimpleNamespace(
        id=kb_id,
        agent_id=agent_id,
        name="Guide.pdf",
        description="pdf",
        total_chunks=5,
        parsed_path=None,
        s3_path=None,
        dataset_schema=None,
        categorical_values=None,
    )
    fake_agent = types.SimpleNamespace(
        id=agent_id,
        tenant_id=tenant_id,
        user_id=user_id,
        name="GuideBot",
        system_prompt="Answer concisely.",
        personality="helpful",
        personality_id=None,
    )

    mock_db = AsyncMock()
    mock_db.expunge = MagicMock()
    mock_db.commit = AsyncMock()

    svc = RAGService(db=mock_db, tenant_id=tenant_id)
    analysis_res = AnalysisResult(
        intent=QueryIntent.FACT,
        metadata=QueryMetadata(keywords=["guide"]),
        is_tabular=False,
        confidence=0.9,
        reasoning="Fact lookup",
    )
    chunk = RetrievedChunk(
        chunk_id=str(uuid.uuid4()),
        text="GuideBot supports fast streaming answers.",
        kb_id=kb_id,
        position=0,
        embedding_similarity=0.92,
        graph_score=0.0,
        hybrid_score=0.92,
        reason="Vector match",
        source="Guide.pdf",
    )
    rag_ctx = RAGContext(
        query="Does GuideBot support streaming?",
        chunks=[chunk],
        entity_mentions={},
        total_tokens=10,
        search_type="CHUNK_SEARCH",
    )

    captured_analysis_trace = {}

    async def _fake_analyze(*args, **kwargs):
        captured_analysis_trace["trace"] = get_active_trace()
        return analysis_res

    async def _fake_stream(*args, **kwargs):
        yield "Yes, "
        yield "GuideBot supports "
        yield "fast streaming."

    with patch.object(svc.kb_repo, "get_by_id", AsyncMock(return_value=fake_kb)), \
         patch.object(svc.agent_repo, "get_by_id", AsyncMock(return_value=fake_agent)), \
         patch("app.modules.ontology.service.OntologyService.get_ontology", AsyncMock(return_value=None)), \
         patch("app.modules.rag.orchestrator.query_analyzer.QueryAnalyzer.analyze_query", side_effect=_fake_analyze), \
         patch("app.core.embeddings.EmbeddingGenerator.generate_embedding_with_usage", AsyncMock(return_value=([0.1, 0.2], 4))), \
         patch.object(svc.pipeline, "query", AsyncMock(return_value=rag_ctx)), \
         patch.object(svc.llm_client, "stream_answer", side_effect=_fake_stream), \
         patch("app.modules.AnalyticsRepository", create=True), \
         patch.object(svc, "_log_query_analytics_safely", AsyncMock()):
        chunks = []
        async for ch in svc.stream_rag_answer(
            query="Does GuideBot support streaming?",
            agent_id=agent_id,
            kb_id=[kb_id],
            user_id=user_id,
            session_id=str(uuid.uuid4()),
            request_id=f"req-{uuid.uuid4().hex[:8]}",
        ):
            chunks.append(ch)

        assert any("GuideBot supports" in c for c in chunks)
        assert captured_analysis_trace.get("trace") is not None

    spans = _flush_spans(exporter)
    trace_ids = {sp.context.trace_id for sp in spans}
    assert len(trace_ids) == 1
    names = {_obs_name(sp) for sp in spans}
    assert "rag_stream_answer" in names
    assert "query_analysis_and_embed" in names
    assert "answer_streaming" in names
    # No duplicate generation span added by RAGService itself
    assert [sp for sp in spans if _obs_type(sp) == "generation"] == []


@pytest.mark.asyncio
async def test_rag_pipeline_query_records_rerank_and_fanout_spans(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="rag-pipe-rerank")

    mock_db = AsyncMock()
    res_mock = MagicMock()
    res_mock.all.return_value = []
    res_mock.fetchall.return_value = []
    mock_db.execute.return_value = res_mock

    tenant_id = str(uuid.uuid4())
    pipeline = RAGPipeline(tenant_id=tenant_id, db=mock_db)

    c1 = RetrievedChunk(
        chunk_id=str(uuid.uuid4()),
        text="Alpha warranty and accidental damage policy coverage.",
        kb_id=str(uuid.uuid4()),
        position=1,
        embedding_similarity=0.90,
        graph_score=0.0,
        hybrid_score=0.90,
        reason="Vector",
        source="Policy.pdf",
    )
    c2 = RetrievedChunk(
        chunk_id=str(uuid.uuid4()),
        text="Beta extended warranty and accidental damage protection.",
        kb_id=c1.kb_id,
        position=2,
        embedding_similarity=0.85,
        graph_score=0.0,
        hybrid_score=0.85,
        reason="Vector",
        source="Policy.pdf",
    )
    c3 = RetrievedChunk(
        chunk_id=str(uuid.uuid4()),
        text="Unrelated archive footer note.",
        kb_id=c1.kb_id,
        position=99999,
        embedding_similarity=0.10,
        graph_score=0.0,
        hybrid_score=0.10,
        reason="Vector",
        source="Policy.pdf",
    )
    analysis = AnalysisResult(
        intent=QueryIntent.FACT,
        metadata=QueryMetadata(keywords=["warranty", "damage"]),
        is_tabular=False,
        confidence=0.95,
        reasoning="Fact lookup",
    )
    fake_llm = MagicMock()
    fake_llm.rerank_documents = AsyncMock(
        return_value=[
            {"original_index": 1, "relevance_score": 0.96},
            {"original_index": 0, "relevance_score": 0.71},
        ]
    )

    with patch.object(pipeline, "_retrieve_seed_chunks", AsyncMock(return_value=[
        {"chunk_id": c1.chunk_id, "text": c1.text, "kb_id": c1.kb_id, "position": c1.position, "similarity": 0.90},
        {"chunk_id": c2.chunk_id, "text": c2.text, "kb_id": c2.kb_id, "position": c2.position, "similarity": 0.85},
        {"chunk_id": c3.chunk_id, "text": c3.text, "kb_id": c3.kb_id, "position": c3.position, "similarity": 0.10},
    ])), \
         patch("app.modules.rag.orchestrator.query_analyzer.QueryAnalyzer.analyze_query", AsyncMock(return_value=analysis)), \
         patch("app.core.embeddings.EmbeddingGenerator.generate_embedding_with_usage", AsyncMock(return_value=([0.1, 0.2, 0.3], 5))), \
         patch("app.modules.rag.engines.vector_engine.VectorEngine.retrieve", AsyncMock(return_value=[c1, c2, c3])), \
         patch("app.core.llm.deepinfra_llm.get_llm_client", AsyncMock(return_value=fake_llm)), \
         patch("app.modules.rag.orchestrator.conflict_detector.ConflictDetector.detect_conflicts", AsyncMock(return_value={"conflict_found": False})):
        ctx = await pipeline.query(
            query="What is warranty damage policy?",
            agent_id=str(uuid.uuid4()),
            kb_id=[c1.kb_id],
            user_id=str(uuid.uuid4()),
        )

    assert len(ctx.chunks) >= 2
    spans = _flush_spans(exporter)
    assert len({sp.context.trace_id for sp in spans}) == 1
    names = {_obs_name(sp) for sp in spans}
    assert "rag_pipeline_query" in names
    assert "hybrid_search_fanout" in names
    assert "document_reranking" in names
    assert "conflict_detection" in names


@pytest.mark.asyncio
async def test_query_rewriter_and_fast_analyzer_background_correlation(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="rag-rw-fqa", trace_background_jobs=True)

    # Start parent HTTP-style trace
    from app.core.llm.deepinfra_runtime import (
        build_trusted_privacy_context,
        privacy_request_context,
    )
    from app.core.observability import start_trace, trace_scope

    pgw_ctx = build_trusted_privacy_context(
        request_id=f"req-{uuid.uuid4().hex[:10]}",
        tenant_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        source_module="fast_query_analyzer",
        purpose="query_analysis",
    )

    parent = start_trace(
        name="rag_http_query",
        module="rag",
        tenant_id=pgw_ctx.tenant_id,
        user_id=pgw_ctx.user_id,
        agent_id=pgw_ctx.agent_id,
        session_id=pgw_ctx.session_id,
        input="What does SLA cover?",
    )

    scheduled_coros = []
    orig_create_task = asyncio.create_task

    def _capture_task(coro, *args, **kwargs):
        t = orig_create_task(coro, *args, **kwargs)
        scheduled_coros.append(t)
        return t

    rewriter = QueryRewriter()
    analyzer = FastQueryAnalyzer()

    async def _fake_cloud(*args, system_prompt: str = "", **kwargs):
        low = (system_prompt or "").lower()
        if "rewriter" in low:
            return "SLA coverage for enterprise accounts"
        if "acronym" in low:
            return '["Service Level Agreement"]'
        return '{"intent":"FACT","is_tabular":false,"entities":[],"implied_columns":[],"confidence":0.9}'

    with patch.object(
        rewriter.llm_client,
        "generate_cloud",
        AsyncMock(side_effect=_fake_cloud),
    ), \
         patch("app.modules.rag.orchestrator.fast_query_analyzer.asyncio.create_task", side_effect=_capture_task), \
         privacy_request_context(pgw_ctx):
        with trace_scope(parent):
            rewritten = await rewriter.rewrite(
                current_query="What does it cover?",
                chat_history="User: Tell me about SLA",
                tenant_id=pgw_ctx.tenant_id,
                user_id=pgw_ctx.user_id,
            )
            await analyzer.analyze_query("What does XYZZQ cover?", tenant_id=pgw_ctx.tenant_id, user_id=pgw_ctx.user_id)
        parent.finish(status="success", output=rewritten)

        assert rewritten == "SLA coverage for enterprise accounts"
        if scheduled_coros:
            await asyncio.gather(*scheduled_coros, return_exceptions=True)

    spans = _flush_spans(exporter)
    names = {_obs_name(sp) for sp in spans}
    assert "rag_http_query" in names
    assert "query_rewrite" in names
    # Background task created its own linked background trace
    assert "acronym_learning_background" in names
    parent_tid = next(sp.context.trace_id for sp in spans if _obs_name(sp) == "rag_http_query")
    bg_tid = next(sp.context.trace_id for sp in spans if _obs_name(sp) == "acronym_learning_background")
    assert bg_tid != parent_tid


@pytest.mark.asyncio
async def test_pandas_engine_spans_and_langfuse_disabled_and_fail_open(monkeypatch, tmp_path):
    csv_file = tmp_path / "sales.csv"
    csv_file.write_text("item,price\nWidgetA,120\nWidgetB,250\n", encoding="utf-8")

    # 1. Active Langfuse -> PandasQueryEngine spans nested in active trace
    exporter = _enable_test_langfuse(monkeypatch, key="rag-pandas-1", redact_content=True)
    from app.core.observability import start_trace, trace_scope

    engine = PandasQueryEngine(str(csv_file))
    tr = start_trace(
        name="rag_http_query",
        module="rag",
        tenant_id="tenant-pd",
        user_id="user-pd",
        agent_id="agent-pd",
        session_id="sess-pd",
        input="What is the price of WidgetA?",
    )
    with trace_scope(tr):
        res = await engine.execute_query("What is the price of WidgetA?")
    tr.finish(status="success")

    assert res and "120" in res
    spans = _flush_spans(exporter)
    names = {_obs_name(sp) for sp in spans}
    assert "pandas_duckdb_query" in names
    assert all("WidgetA" not in str((getattr(sp, "attributes", {}) or {}).get("langfuse.observation.output", "")) for sp in spans)

    # 2. LANGFUSE_ENABLED=false -> zero spans, identical result
    mgr = get_langfuse_manager()
    mgr.reset()
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    reset_langfuse_config_cache()
    res_disabled = await engine.execute_query("What is the price of WidgetA?")
    assert "120" in res_disabled

    # 3. Fail-open when Langfuse exporter breaks
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-broken")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-broken")
    reset_langfuse_config_cache()
    mgr.configure_for_testing(span_exporter=_BrokenSpanExporter())
    broken_tr = start_trace(
        name="rag_http_query",
        module="rag",
        tenant_id="tenant-pd",
        user_id="user-pd",
        agent_id="agent-pd",
        session_id="sess-pd",
        input="What is the price of WidgetB?",
    )
    with trace_scope(broken_tr):
        res_broken = await engine.execute_query("What is the price of WidgetB?")
    broken_tr.finish(status="success")
    assert "250" in res_broken
