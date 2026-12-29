"""Focused tests for Phase 2 Module 2B: RAG WebSocket & LangGraph 11-node observability."""

from __future__ import annotations

import asyncio
import json
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import WebSocketDisconnect
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest

from app.core.llm.deepinfra_llm import DeepInfraLLMClient
from app.core.llm.gateway import (
    AIOperationType,
    AdapterStreamChunk,
    ChatMessage,
    ProviderAdapter,
    ProviderRegistry,
    ProviderRequestOptions,
    ProviderResponseMetadata,
    ProviderTargetConfig,
    StreamGenerationRequest,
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
from app.modules.rag.adapters import ChannelAdapter
from app.modules.rag.graph.nodes.cleanup_node import cleanup_node
from app.modules.rag.graph.nodes.generation_node import generation_node
from app.modules.rag.graph.nodes.init_node import init_node
from app.modules.rag.graph.nodes.join_node import join_node
from app.modules.rag.graph.nodes.kb_resolution_node import kb_resolution_node
from app.modules.rag.graph.nodes.memory_node import memory_node
from app.modules.rag.graph.nodes.rerank_node import rerank_node
from app.modules.rag.graph.nodes.retrieval_node import retrieval_node
from app.modules.rag.graph.nodes.stitch_node import stitch_node
from app.modules.rag.graph.nodes.structured_db_node import structured_db_node
from app.modules.rag.graph.nodes.tabular_node import tabular_node
from app.modules.rag.pipeline import RAGContext, RetrievedChunk
from app.modules.rag.websocket_core import run_unified_rag_websocket_loop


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


_ENV_KEYS = (
    "LANGFUSE_ENABLED",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_BASE_URL",
    "LANGFUSE_ENVIRONMENT",
    "LANGFUSE_REDACT_CONTENT",
    "LANGFUSE_TRACE_EMBED",
    "LANGFUSE_TRACE_BACKGROUND_JOBS",
    "LANGFUSE_TRACE_UNPARENTED_GATEWAY",
    "LANGFUSE_SAMPLE_RATE",
)


@pytest.fixture(autouse=True)
def _clean_obs_state(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    reset_langfuse_config_cache()
    mgr = get_langfuse_manager()
    mgr.reset()
    yield
    mgr.reset()
    reset_langfuse_config_cache()


def _enable_test_langfuse(monkeypatch, *, key: str, redact_content: bool = False) -> _InMemorySpanExporter:
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://localhost:3000")
    monkeypatch.setenv("LANGFUSE_ENVIRONMENT", "test")
    monkeypatch.setenv("LANGFUSE_REDACT_CONTENT", "true" if redact_content else "false")
    reset_langfuse_config_cache()
    exporter = _InMemorySpanExporter()
    get_langfuse_manager().configure_for_testing(span_exporter=exporter)
    return exporter


def _flush_spans(exporter: _InMemorySpanExporter):
    get_langfuse_manager().flush()
    return exporter.get_finished_spans()


def _obs_name(sp) -> str:
    attrs = getattr(sp, "attributes", None) or {}
    return str(attrs.get("langfuse.observation.name") or sp.name or "")


def _obs_type(sp) -> str:
    attrs = getattr(sp, "attributes", None) or {}
    return str(attrs.get("langfuse.observation.type") or "")


@pytest.mark.asyncio
async def test_langgraph_all_nodes_emit_parent_child_spans_and_traceparent(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="lg-nodes-1")

    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    kb_id = str(uuid.uuid4())
    req_id = f"ws-{uuid.uuid4().hex[:10]}"

    root = start_trace(
        name="rag_websocket_turn",
        module="rag",
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        request_id=req_id,
        input="What is the SLA uptime?",
    )

    chunk = RetrievedChunk(
        chunk_id=str(uuid.uuid4()),
        text="Our SLA guarantees 99.95% monthly uptime.",
        kb_id=kb_id,
        position=1,
        embedding_similarity=0.91,
        graph_score=0.0,
        hybrid_score=0.91,
        reranker_score=0.93,
        final_relevance_score=0.93,
        reason="Vector",
        source="SLA.pdf",
    )
    fake_kb = types.SimpleNamespace(id=kb_id, agent_id=agent_id, name="SLA.pdf", description="pdf", dataset_schema=None, categorical_values=None)
    fake_agent = types.SimpleNamespace(id=agent_id, name="SLABot", description="helpful", base_prompt="", ontology={})

    captured_mem_headers = {}

    class _FakeMemClient:
        is_closed = False

        async def post(self, url, json=None, headers=None):
            if headers:
                captured_mem_headers.update(headers)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"guidance": "User prefers concise bullet answers."}
            return resp

    fake_db = AsyncMock()
    fake_db.expunge = MagicMock()
    fake_exec_res = MagicMock()
    fake_exec_res.scalars.return_value = []
    fake_exec_res.fetchall.return_value = []
    fake_db.execute = AsyncMock(return_value=fake_exec_res)

    class _FakeDBCtx:
        async def __aenter__(self):
            return fake_db

        async def __aexit__(self, *args):
            return False

    fake_stream_queue = asyncio.Queue()
    state = {
        "query": "What is the SLA uptime?",
        "original_query": "What is the SLA uptime?",
        "tenant_id": tenant_id,
        "agent_id": agent_id,
        "session_id": session_id,
        "user_id": user_id,
        "request_id": req_id,
        "source_module": "rag_websocket",
        "kb_ids": [kb_id],
        "top_k": 5,
        "max_depth": 1,
        "stream_queue": fake_stream_queue,
        "trace_session": root,
    }

    fake_analysis = types.SimpleNamespace(
        intent=types.SimpleNamespace(name="FACT"),
        is_tabular=False,
        metadata=types.SimpleNamespace(target_chunk_type=None),
    )

    with patch("app.modules.rag.orchestrator.query_analyzer.QueryAnalyzer.analyze_query", AsyncMock(return_value=fake_analysis)), \
         patch("app.modules.rag.graph.nodes.memory_node._memory_client", _FakeMemClient()), \
         patch("app.core.database.get_db_with_tenant", return_value=_FakeDBCtx()), \
         patch("app.modules.knowledge_bases.repository.KnowledgeBaseRepository.get_by_id", AsyncMock(return_value=fake_kb)), \
         patch("app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.UnifiedHybridExecutionService.get_agent_db_kbs", AsyncMock(return_value=[])), \
         patch("app.modules.database_knowledgebase.structured_records.hybrid_orchestrator.UnifiedHybridExecutionService.has_structured_sources", AsyncMock(return_value=False)), \
         patch("app.core.embeddings.EmbeddingGenerator.generate_embedding_with_usage", AsyncMock(return_value=([0.1, 0.2], 4))), \
         patch("app.modules.rag.pipeline.RAGPipeline.query", AsyncMock(return_value=RAGContext(query="What is the SLA uptime?", chunks=[chunk], entity_mentions={}, total_tokens=10, search_type="CHUNK_SEARCH"))), \
         patch("app.modules.agents.repository.AgentRepository.get_by_id", AsyncMock(return_value=fake_agent)), \
         patch.object(DeepInfraLLMClient, "stream_answer", side_effect=lambda *a, **kw: _async_chunks(["99.95% ", "monthly uptime."])):
        with trace_scope(root):
            state.update(await init_node(state))
            state.update(await memory_node(state))
            state.update(await kb_resolution_node(state))
            state.update(await tabular_node(state))
            state.update(await structured_db_node(state))
            state.update(await retrieval_node(state))
            state.update(await rerank_node(state))
            state.update(await stitch_node(state))
            state.update(join_node(state))
            state.update(await generation_node(state))
            state.update(cleanup_node(state))
        root.finish(status="success", output=state.get("final_answer"))

    assert state["final_answer"] == "99.95% monthly uptime."
    assert "traceparent" in captured_mem_headers

    spans = _flush_spans(exporter)
    trace_ids = {sp.context.trace_id for sp in spans}
    assert len(trace_ids) == 1
    names = {_obs_name(sp) for sp in spans}
    expected_nodes = {
        "rag_websocket_turn",
        "langgraph.init_node",
        "langgraph.memory_node",
        "langgraph.kb_resolution_node",
        "query_intent_detection",
        "langgraph.retrieval_node",
        "langgraph.rerank_node",
        "langgraph.stitch_node",
        "langgraph.join_node",
        "langgraph.generation_node",
        "llm_answer_generation",
        "langgraph.cleanup_node",
    }
    missing = expected_nodes - names
    assert not missing, f"Missing expected spans: {missing}"
    assert len([sp for sp in spans if _obs_type(sp) == "generation"]) == 1


async def _async_chunks(items):
    for item in items:
        yield item


@pytest.mark.asyncio
async def test_generation_node_avoids_double_counting_when_gateway_records_usage(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="lg-gen-single")

    registry = ProviderRegistry()

    class _FakeStreamAdapter(ProviderAdapter):
        supported_operations = frozenset(AIOperationType)
        requires_output_receipt = False

        def __init__(self) -> None:
            super().__init__("deepinfra")

        async def _stream_text(self, payload):
            yield AdapterStreamChunk(kind="delta", text_delta="Answer ")
            yield AdapterStreamChunk(kind="delta", text_delta="chunk.")
            yield AdapterStreamChunk(
                kind="usage",
                usage=UsageMetadata(prompt_tokens=30, completion_tokens=12, total_tokens=42),
            )
            yield AdapterStreamChunk(
                kind="complete",
                finish_reason="stop",
                metadata=ProviderResponseMetadata(
                    provider_id="deepinfra",
                    model_id="Qwen/Resolved-72B",
                    requested_model_id=payload.target.model_id,
                    operation=AIOperationType.STREAM_GENERATION,
                    finish_reason="stop",
                    latency_ms=19.0,
                    fallback_used=True,
                    attempts=2,
                    retry_count=1,
                    fallback_chain=(payload.target.model_id, "Qwen/Resolved-72B"),
                ),
            )

    registry.register(_FakeStreamAdapter())
    gw = UniversalAIGatewayClient(
        registry=registry,
        privacy_gateway=PrivacyGateway(PrivacyGatewayConfig(enable_presidio=False)),
    )

    fake_llm_client = DeepInfraLLMClient()
    fake_llm_client.model_answer = "Qwen/Primary-72B"

    async def _gateway_backed_stream(*, query, context, tenant_id, agent_id, agent_persona=None, enable_thinking=False, on_usage_callback=None, privacy_context=None):
        req = StreamGenerationRequest(
            context=privacy_context,
            target=ProviderTargetConfig(
                provider_id="deepinfra",
                model_id="Qwen/Primary-72B",
                options=ProviderRequestOptions(fallback_models=("Qwen/Resolved-72B",)),
            ),
            messages=[ChatMessage(role="user", content=query)],
        )
        async for ev in gw.stream_text(req):
            if ev.text_delta:
                yield ev.text_delta
        if on_usage_callback:
            on_usage_callback({"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42})

    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    trace = start_trace(
        name="rag_websocket_turn",
        module="rag",
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        request_id=f"req-{uuid.uuid4().hex[:8]}",
        input="Tell me the uptime",
    )
    state = {
        "query": "Tell me the uptime",
        "tenant_id": tenant_id,
        "user_id": user_id,
        "agent_id": agent_id,
        "session_id": session_id,
        "request_id": trace.request_id,
        "system_prompt": "Be accurate.",
        "reranked_chunks": [],
        "stream_queue": asyncio.Queue(),
        "trace_session": trace,
    }

    with patch("app.core.llm.deepinfra_llm.DeepInfraLLMClient.get_instance", return_value=fake_llm_client), \
         patch.object(fake_llm_client, "stream_answer", side_effect=_gateway_backed_stream):
        res = await generation_node(state)
    trace.finish(status="success", output=res["final_answer"])

    assert res["final_answer"] == "Answer chunk."
    spans = _flush_spans(exporter)
    gen_spans = [sp for sp in spans if _obs_type(sp) == "generation"]
    assert len(gen_spans) == 1
    assert "gateway_stream_generation" not in {_obs_name(sp) for sp in spans}
    attrs = dict(gen_spans[0].attributes or {})
    assert attrs.get("langfuse.observation.model.name") == "Qwen/Resolved-72B"
    usage_json = json.loads(str(attrs.get("langfuse.observation.usage_details") or "{}"))
    assert usage_json.get("input") == 30
    assert usage_json.get("output") == 12


@pytest.mark.asyncio
async def test_websocket_loop_creates_non_ephemeral_turn_trace_and_keeps_embed_off(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="ws-loop-1")

    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())

    class _FakeAdapter(ChannelAdapter):
        def __init__(self, channel: str):
            self.channel = channel
            self._calls = 0
            self.sent = []

        async def receive(self, websocket):
            if self._calls == 0:
                self._calls += 1
                return {"query": "What is our refund policy?", "session_id": session_id}
            raise WebSocketDisconnect(code=1000)

        async def send(self, websocket, event):
            self.sent.append(event)

        async def send_error(self, websocket, detail):
            self.sent.append(types.SimpleNamespace(type="error", error_detail=detail))

    fake_chat_repo = MagicMock()
    fake_chat_repo.add_message = AsyncMock(return_value=types.SimpleNamespace(id=str(uuid.uuid4()), position=1))
    fake_chat_repo.get_recent_messages = AsyncMock(return_value=[])
    fake_chat_svc = types.SimpleNamespace(
        chat_repo=fake_chat_repo,
        _format_memory_context=lambda history, current_query: "",
    )
    fake_rag_svc = types.SimpleNamespace(
        llm_client=types.SimpleNamespace(model_answer="Qwen/Qwen2.5-72B")
    )
    fake_db = AsyncMock()
    fake_db.commit = AsyncMock()

    async def _fake_ainvoke(initial_state):
        q = initial_state["stream_queue"]
        assert get_active_trace() is not None
        assert initial_state.get("trace_session") is get_active_trace()
        await q.put("Full refund within 30 days.")
        await q.put(None)
        return {
            "final_answer": "Full refund within 30 days.",
            "sources": ["Policy.pdf"],
            "source_documents": [{"source": "Policy.pdf", "chunk_id": "c1", "score": 0.9}],
        }

    fake_compiled = MagicMock()
    fake_compiled.ainvoke = AsyncMock(side_effect=_fake_ainvoke)
    fake_graph_builder = MagicMock()
    fake_graph_builder.compile.return_value = fake_compiled

    ws_adapter = _FakeAdapter("websocket")
    with patch("app.modules.instant_pdf.integration.conversation_adapter.ConversationPDFAdapter.should_handle", AsyncMock(return_value=False)), \
         patch("app.modules.rag.graph.workflow.build_rag_graph", return_value=fake_graph_builder), \
         patch("app.modules.analytics.repository.AnalyticsRepository.create_query_log", AsyncMock()), \
         patch("app.modules.analytics.repository.AnalyticsRepository.log_usage", AsyncMock()):
        await run_unified_rag_websocket_loop(
            websocket=MagicMock(),
            db=fake_db,
            agent_id=agent_id,
            tenant_id=tenant_id,
            user_id=user_id,
            kb_ids=[],
            adapter=ws_adapter,
            chat_service=fake_chat_svc,
            rag_service=fake_rag_svc,
            session_id=session_id,
        )

    assert any(getattr(ev, "type", None) == "done" for ev in ws_adapter.sent)
    assert get_active_trace() is None

    spans = _flush_spans(exporter)
    names = {_obs_name(sp) for sp in spans}
    assert "rag_websocket_turn" in names
    assert "final_response" in names

    # Now verify channel == "embed" produces ZERO spans while embed tracing is gated off
    before_count = len(_flush_spans(exporter))
    embed_adapter = _FakeAdapter("embed")

    async def _fake_embed_ainvoke(initial_state):
        q = initial_state["stream_queue"]
        await q.put("Embed answer.")
        await q.put(None)
        return {"final_answer": "Embed answer.", "sources": [], "source_documents": []}

    fake_compiled.ainvoke = AsyncMock(side_effect=_fake_embed_ainvoke)
    with patch("app.modules.instant_pdf.integration.conversation_adapter.ConversationPDFAdapter.should_handle", AsyncMock(return_value=False)), \
         patch("app.modules.rag.graph.workflow.build_rag_graph", return_value=fake_graph_builder), \
         patch("app.modules.analytics.repository.AnalyticsRepository.create_query_log", AsyncMock()), \
         patch("app.modules.analytics.repository.AnalyticsRepository.log_usage", AsyncMock()):
        await run_unified_rag_websocket_loop(
            websocket=MagicMock(),
            db=fake_db,
            agent_id=agent_id,
            tenant_id=tenant_id,
            user_id=user_id,
            kb_ids=[],
            adapter=embed_adapter,
            chat_service=fake_chat_svc,
            rag_service=fake_rag_svc,
            session_id=session_id,
        )

    after_count = len(_flush_spans(exporter))
    assert after_count == before_count
