"""Focused observability tests for Phase 4C Task 1: Memory API Observability."""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
import types
from unittest.mock import AsyncMock, MagicMock

from fastapi import BackgroundTasks, Request
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest

import app.core.config as config_mod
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
from app.core.observability import (
    get_langfuse_manager,
    inject_traceparent,
    reset_langfuse_config_cache,
    workflow_trace,
)
from app.memory.app import main as mem_main
from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig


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
        raise RuntimeError("Simulated Langfuse OTLP outage")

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
    "LANGFUSE_TRACE_INGESTION_CHUNKS",
    "LANGFUSE_TRACE_UNPARENTED_GATEWAY",
    "LANGFUSE_SAMPLE_RATE",
)


@pytest.fixture(autouse=True)
def _reset_obs(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    config_mod.get_settings.cache_clear()
    reset_langfuse_config_cache()
    mgr = get_langfuse_manager()
    mgr.reset()
    yield
    mgr.reset()
    config_mod.get_settings.cache_clear()
    reset_langfuse_config_cache()


def _enable_test_langfuse(
    monkeypatch,
    *,
    key: str,
    redact_content: bool = False,
    trace_background_jobs: bool = True,
    broken: bool = False,
):
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.com")
    monkeypatch.setenv("LANGFUSE_ENVIRONMENT", "test")
    monkeypatch.setenv("LANGFUSE_REDACT_CONTENT", "true" if redact_content else "false")
    monkeypatch.setenv("LANGFUSE_TRACE_BACKGROUND_JOBS", "true" if trace_background_jobs else "false")
    monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "1.0")
    config_mod.get_settings.cache_clear()
    reset_langfuse_config_cache()

    exporter = _BrokenSpanExporter() if broken else _InMemorySpanExporter()
    get_langfuse_manager().configure_for_testing(span_exporter=exporter)
    return exporter


def _flush_spans(exporter: _InMemorySpanExporter) -> list:
    get_langfuse_manager().flush()
    return exporter.get_finished_spans()


def _span_attrs(span) -> dict:
    return dict(getattr(span, "attributes", {}) or {})


def _obs_name(span) -> str:
    attrs = _span_attrs(span)
    return str(attrs.get("langfuse.observation.name") or span.name)


def _obs_type(span) -> str:
    attrs = _span_attrs(span)
    return str(attrs.get("langfuse.observation.type") or "")


def _all_span_blob(spans: list) -> str:
    parts = []
    for s in spans:
        parts.append(str(s.name))
        parts.append(json.dumps(_span_attrs(s), default=str))
    return "\n".join(parts)


class _DummyMemoryGatewayAdapter(ProviderAdapter):
    supported_operations = frozenset(AIOperationType)
    requires_output_receipt = False

    def __init__(self, llm_content: str = '{"entities": ["quarterly budget"]}'):
        super().__init__("deepinfra")
        self.llm_content = llm_content
        self.calls: list = []

    async def _generate_text(self, sanitized_payload) -> AdapterTextResult:
        self.calls.append(("text", sanitized_payload.target.model_id))
        return AdapterTextResult(
            content=self.llm_content,
            usage=UsageMetadata(prompt_tokens=20, completion_tokens=10, total_tokens=30),
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=sanitized_payload.target.model_id,
                requested_model_id=sanitized_payload.target.model_id,
                operation=AIOperationType.TEXT_GENERATION,
                finish_reason="stop",
                attempts=1,
            ),
        )

    async def _generate_with_usage(self, sanitized_payload) -> AdapterTextResult:
        self.calls.append(("text_with_usage", sanitized_payload.target.model_id))
        return AdapterTextResult(
            content=self.llm_content,
            usage=UsageMetadata(prompt_tokens=20, completion_tokens=10, total_tokens=30),
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=sanitized_payload.target.model_id,
                requested_model_id=sanitized_payload.target.model_id,
                operation=AIOperationType.TEXT_GENERATION_WITH_USAGE,
                finish_reason="stop",
                attempts=1,
            ),
        )

    async def _generate_embeddings(self, sanitized_payload) -> AdapterEmbeddingResult:
        self.calls.append(("embed", sanitized_payload.target.model_id))
        dim = sanitized_payload.expected_dimension or mem_main.EMBED_DIM
        vec = (0.1,) + (0.0,) * (dim - 1)
        return AdapterEmbeddingResult(
            vectors=tuple(vec for _ in sanitized_payload.texts),
            dimension=dim,
            usage=UsageMetadata(prompt_tokens=12, completion_tokens=0, total_tokens=12),
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=sanitized_payload.target.model_id,
                requested_model_id=sanitized_payload.target.model_id,
                operation=AIOperationType.EMBEDDING,
                finish_reason="stop",
                attempts=1,
            ),
        )


def _make_memory_gateway(llm_content: str) -> UniversalAIGatewayClient:
    registry = ProviderRegistry()
    registry.register(_DummyMemoryGatewayAdapter(llm_content=llm_content))
    pgw = PrivacyGateway(config=PrivacyGatewayConfig(enabled=True))
    return UniversalAIGatewayClient(privacy_gateway=pgw, registry=registry)


def _make_request(headers: dict | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    return Request({"type": "http", "method": "POST", "path": "/", "headers": raw_headers})


def _fake_db_session(scalars_list: list[str]):
    class _ScalarRes:
        def __init__(self, vals):
            self._vals = vals

        def all(self):
            return list(self._vals)

    class _ExecRes:
        def __init__(self, vals):
            self._vals = vals

        def scalars(self):
            return _ScalarRes(self._vals)

    @asynccontextmanager
    async def _ctx():
        db = types.SimpleNamespace(
            execute=AsyncMock(return_value=_ExecRes(scalars_list)),
            add=MagicMock(),
            commit=AsyncMock(),
        )
        yield db

    return _ctx


@pytest.mark.asyncio
async def test_memory_process_turn_trace_stages_gateway_and_sanitization(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-mem-proc")
    gw = _make_memory_gateway('{"entities": ["Project Phoenix"]}')
    monkeypatch.setattr("app.core.llm.deepinfra_runtime.get_deepinfra_gateway_client", lambda: gw)
    monkeypatch.setattr("app.core.llm.deepinfra.get_deepinfra_gateway_client", lambda: gw, raising=False)
    monkeypatch.setattr(
        mem_main,
        "AsyncSessionLocal",
        _fake_db_session(["SECRET_EPISODIC_SUMMARY_DO_NOT_LEAK"]),
    )
    monkeypatch.setattr(
        mem_main,
        "_query_graph_relations",
        AsyncMock(return_value=["SECRET_GRAPH_FACT_DO_NOT_LEAK"]),
    )
    monkeypatch.setattr(
        mem_main,
        "get_user_preferences",
        AsyncMock(return_value=[{"key": "tone", "value": "SECRET_PREF_DO_NOT_LEAK"}]),
    )
    monkeypatch.setattr(mem_main, "log_telemetry_to_backend", AsyncMock())

    req = _make_request({"Authorization": "Bearer super-secret-jwt-token-999"})
    payload = mem_main.MemoryProcessRequest(
        query="What is the status of Project Phoenix? sk-live-secret-api-key-123456",
        session_id="sess-mem-1",
        agent_id="agent-mem-1",
        user_id="user-mem-1",
        tenant_id="tenant-mem-1",
        request_id="req-mem-1",
    )

    res = await mem_main.process_turn(payload, req)
    assert res["status"] == "success"
    assert res["is_feedback_only"] is False
    assert res["is_history_query"] is False
    assert "SECRET_EPISODIC_SUMMARY_DO_NOT_LEAK" in res["guidance_context"]
    assert "SECRET_GRAPH_FACT_DO_NOT_LEAK" in res["guidance_context"]
    assert "SECRET_PREF_DO_NOT_LEAK" in res["guidance_context"]

    spans = _flush_spans(exporter)
    names = [_obs_name(s) for s in spans]
    assert names.count("memory_api_process_turn") == 1
    assert "memory_context_processing" in names
    assert "memory_query_embedding" in names
    assert "memory_vector_search" in names
    assert "memory_llm_summarization" in names
    assert "memory_graph_lookup" in names

    gen_spans = [s for s in spans if _obs_type(s) == "generation"]
    assert len(gen_spans) == 1  # Exactly 1 Gateway generation span for entity extraction

    root_span = next(s for s in spans if _obs_name(s) == "memory_api_process_turn")
    emb_stage = next(s for s in spans if _obs_name(s) == "memory_query_embedding")
    assert emb_stage.context.trace_id == root_span.context.trace_id
    assert emb_stage.parent.span_id == root_span.context.span_id

    blob = _all_span_blob(spans)
    assert "Project Phoenix" not in blob
    assert "SECRET_EPISODIC_SUMMARY_DO_NOT_LEAK" not in blob
    assert "SECRET_GRAPH_FACT_DO_NOT_LEAK" not in blob
    assert "SECRET_PREF_DO_NOT_LEAK" not in blob
    assert "super-secret-jwt-token-999" not in blob
    assert "sk-live-secret-api-key-123456" not in blob


@pytest.mark.asyncio
async def test_memory_process_turn_history_query_skips_artificial_embedding_spans(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-mem-hist")
    gw = _make_memory_gateway("NORMAL_QUERY")
    monkeypatch.setattr("app.core.llm.deepinfra_runtime.get_deepinfra_gateway_client", lambda: gw)
    monkeypatch.setattr("app.core.llm.deepinfra.get_deepinfra_gateway_client", lambda: gw, raising=False)
    monkeypatch.setattr(mem_main, "log_telemetry_to_backend", AsyncMock())
    monkeypatch.setattr(
        mem_main,
        "AsyncSessionLocal",
        _fake_db_session(["Last session covered Q4 budget"]),
    )
    monkeypatch.setattr(
        mem_main,
        "query_session_history_graph",
        AsyncMock(return_value=["Session discussed Q4 budget"]),
    )
    monkeypatch.setattr(mem_main, "get_user_preferences", AsyncMock(return_value=[]))

    payload = mem_main.MemoryProcessRequest(
        query="Summarize the last 2 conversations we had",
        session_id="sess-hist-1",
        agent_id="agent-hist-1",
        user_id="user-hist-1",
        tenant_id="tenant-hist-1",
    )
    res = await mem_main.process_turn(payload, _make_request())
    assert res["is_history_query"] is True
    assert "Last session covered Q4 budget" in res["guidance_context"]

    spans = _flush_spans(exporter)
    names = [_obs_name(s) for s in spans]
    assert names.count("memory_api_process_turn") == 1
    assert "memory_graph_lookup" in names
    assert "memory_query_embedding" not in names
    assert "memory_vector_search" not in names


@pytest.mark.asyncio
async def test_memory_api_traceparent_correlation_and_detached_background_ingest(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-mem-corr", trace_background_jobs=True)
    gw = _make_memory_gateway(
        '{"summary": "SECRET_SUMMARY_TEXT_99", "triplets": [{"subject": "user", "relation": "PREFERS", "object": "SECRET_OBJ"}]}'
    )
    monkeypatch.setattr("app.core.llm.deepinfra_runtime.get_deepinfra_gateway_client", lambda: gw)
    monkeypatch.setattr("app.core.llm.deepinfra.get_deepinfra_gateway_client", lambda: gw, raising=False)
    monkeypatch.setattr(mem_main, "_is_no_answer_found", AsyncMock(return_value=False))
    monkeypatch.setattr(mem_main, "AsyncSessionLocal", _fake_db_session([]))
    monkeypatch.setattr(mem_main, "push_triplets_to_isolated_graph", AsyncMock())
    monkeypatch.setattr(mem_main, "get_user_preferences", AsyncMock(return_value=[]))
    monkeypatch.setattr(mem_main, "_query_graph_relations", AsyncMock(return_value=[]))
    monkeypatch.setattr(mem_main, "log_telemetry_to_backend", AsyncMock())

    # 1. Originating GSearchAI workflow injects traceparent into Memory API calls
    async with workflow_trace(
        name="chats_workflow",
        module="chats",
        tenant_id="tenant-corr",
        user_id="user-corr",
    ) as parent_obs:
        tp_headers = inject_traceparent()
        assert "traceparent" in tp_headers
        parent_trace_id = parent_obs.trace.trace_id

        proc_res = await mem_main.process_turn(
            mem_main.MemoryProcessRequest(
                query="What did we agree on for deployment?",
                session_id="sess-corr",
                agent_id="agent-corr",
                user_id="user-corr",
                tenant_id="tenant-corr",
            ),
            _make_request(tp_headers),
        )
        assert proc_res["status"] == "success"

        bg_tasks = BackgroundTasks()
        save_res = await mem_main.save_turn(
            mem_main.MemorySaveRequest(
                query="My preferred region is ap-south-1.",
                ai_response="Noted, ap-south-1 will be used.",
                session_id="sess-corr",
                agent_id="agent-corr",
                user_id="user-corr",
                tenant_id="tenant-corr",
                request_id="req-save-corr",
            ),
            bg_tasks,
            _make_request(tp_headers),
        )
        assert save_res == {"status": "queued"}
        assert len(bg_tasks.tasks) == 1

    # 2. Execute scheduled background task AFTER parent workflow trace has ended (detached)
    scheduled_task = bg_tasks.tasks[0]
    await scheduled_task.func(*scheduled_task.args, **scheduled_task.kwargs)

    spans = _flush_spans(exporter)
    proc_root = next(s for s in spans if _obs_name(s) == "memory_api_process_turn")
    save_root = next(s for s in spans if _obs_name(s) == "memory_api_save_turn")
    bg_root = next(s for s in spans if _obs_name(s) == "memory_api_async_ingest_turn")

    # process_turn and save_turn continue the originating trace
    assert format(proc_root.context.trace_id, "032x") == parent_trace_id
    assert format(save_root.context.trace_id, "032x") == parent_trace_id

    # async_ingest_turn runs detached on its own trace with parent_trace_id correlation metadata
    assert format(bg_root.context.trace_id, "032x") != parent_trace_id
    bg_attrs = _span_attrs(bg_root)
    assert parent_trace_id in str(bg_attrs.get("langfuse.trace.metadata.parent_trace_id") or "")

    bg_trace_spans = [s for s in spans if s.context.trace_id == bg_root.context.trace_id]
    bg_names = [_obs_name(s) for s in bg_trace_spans]
    assert "memory_classification" in bg_names
    assert "memory_llm_summarization" in bg_names
    assert "memory_embedding_generation" in bg_names
    assert "memory_persistence_preparation" in bg_names

    # 1 Gateway generation span in async_ingest_turn (+ 1 in process_turn = 2 total across both)
    bg_gens = [s for s in bg_trace_spans if _obs_type(s) == "generation"]
    assert len(bg_gens) == 1

    blob = _all_span_blob(spans)
    assert "SECRET_SUMMARY_TEXT_99" not in blob
    assert "SECRET_OBJ" not in blob
    assert "ap-south-1" not in blob


@pytest.mark.asyncio
async def test_memory_async_ingest_suppressed_when_background_tracing_disabled(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-mem-bgoff", trace_background_jobs=False)
    gw = _make_memory_gateway('{"summary": "Should not trace", "triplets": []}')
    monkeypatch.setattr("app.core.llm.deepinfra_runtime.get_deepinfra_gateway_client", lambda: gw)
    monkeypatch.setattr("app.core.llm.deepinfra.get_deepinfra_gateway_client", lambda: gw, raising=False)
    monkeypatch.setattr(mem_main, "_is_no_answer_found", AsyncMock(return_value=False))
    monkeypatch.setattr(mem_main, "AsyncSessionLocal", _fake_db_session([]))
    monkeypatch.setattr(mem_main, "push_triplets_to_isolated_graph", AsyncMock())

    await mem_main.async_ingest_turn(
        mem_main.MemorySaveRequest(
            query="Remember my favorite color is teal.",
            ai_response="Got it.",
            session_id="sess-bgoff",
            agent_id="agent-bgoff",
            user_id="user-bgoff",
            tenant_id="tenant-bgoff",
        )
    )
    spans = _flush_spans(exporter)
    assert spans == []


@pytest.mark.asyncio
async def test_memory_api_disabled_mode_and_exporter_outage_fail_open_and_lifecycle(monkeypatch):
    # 1. Langfuse disabled mode preserves behavior with 0 spans
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    config_mod.get_settings.cache_clear()
    reset_langfuse_config_cache()
    monkeypatch.setattr(mem_main, "init_db", AsyncMock())
    monkeypatch.setattr(mem_main.neo4j_driver, "close", AsyncMock())
    monkeypatch.setattr(mem_main, "get_user_preferences", AsyncMock(return_value=[]))

    await mem_main.startup_event()
    res_disabled = await mem_main.process_turn(
        mem_main.MemoryProcessRequest(
            query="Forget my preferences",
            session_id="sess-dis",
            agent_id="agent-dis",
            user_id="user-dis",
            tenant_id="tenant-dis",
        )
    )
    assert res_disabled["status"] == "success"
    assert res_disabled["is_feedback_only"] is True
    await mem_main.shutdown_event()

    # 2. Exporter outage never interrupts process_turn, save_turn, async_ingest_turn, or lifecycle
    _enable_test_langfuse(monkeypatch, key="4c-mem-broken", broken=True)
    gw = _make_memory_gateway('{"entities": []}')
    monkeypatch.setattr("app.core.llm.deepinfra_runtime.get_deepinfra_gateway_client", lambda: gw)
    monkeypatch.setattr("app.core.llm.deepinfra.get_deepinfra_gateway_client", lambda: gw, raising=False)
    monkeypatch.setattr(mem_main, "AsyncSessionLocal", _fake_db_session(["Saved summary"]))
    monkeypatch.setattr(mem_main, "_is_no_answer_found", AsyncMock(return_value=True))
    monkeypatch.setattr(mem_main, "log_telemetry_to_backend", AsyncMock())

    await mem_main.startup_event()
    res_outage = await mem_main.process_turn(
        mem_main.MemoryProcessRequest(
            query="What did I ask earlier about invoices?",
            session_id="sess-brk",
            agent_id="agent-brk",
            user_id="user-brk",
            tenant_id="tenant-brk",
        ),
        _make_request(),
    )
    assert res_outage["status"] == "success"
    assert "Saved summary" in res_outage["guidance_context"]

    bg_tasks = BackgroundTasks()
    save_outage = await mem_main.save_turn(
        mem_main.MemorySaveRequest(
            query="Hello",
            ai_response="I could not find any information.",
            session_id="sess-brk",
            agent_id="agent-brk",
            user_id="user-brk",
            tenant_id="tenant-brk",
        ),
        bg_tasks,
        _make_request(),
    )
    assert save_outage == {"status": "queued"}
    await bg_tasks.tasks[0].func(*bg_tasks.tasks[0].args, **bg_tasks.tasks[0].kwargs)
    await mem_main.shutdown_event()
