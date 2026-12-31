"""Focused observability tests for Phase 4C Task 2: RAG Query Routing and Analysis."""

from __future__ import annotations

import json
import types

from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest

import app.core.config as config_mod
from app.core.llm.deepinfra_runtime import build_trusted_privacy_context, privacy_request_context
from app.core.llm.gateway import (
    AIOperationType,
    AdapterTextResult,
    ProviderAdapter,
    ProviderRegistry,
    ProviderResponseMetadata,
    UniversalAIGatewayClient,
    UsageMetadata,
)
from app.core.observability import (
    get_langfuse_manager,
    reset_langfuse_config_cache,
    workflow_trace,
)
from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig
from app.modules.rag.orchestrator.query_analyzer import QueryAnalyzerLegacy, QueryIntent
from app.modules.rag.query_router import QueryRouter, SearchType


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


def _enable_test_langfuse(monkeypatch, *, key: str, broken: bool = False):
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", f"sk-lf-{key}")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.com")
    monkeypatch.setenv("LANGFUSE_ENVIRONMENT", "test")
    monkeypatch.setenv("LANGFUSE_REDACT_CONTENT", "false")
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
    return str(attrs.get("langfuse.observation.name") or span.name or "")


def _obs_type(span) -> str:
    attrs = _span_attrs(span)
    return str(attrs.get("langfuse.observation.type") or "")


def _all_span_blob(spans: list) -> str:
    parts = []
    for s in spans:
        parts.append(str(s.name))
        parts.append(json.dumps(_span_attrs(s), default=str))
    return "\n".join(parts)


class _StubRouterGatewayAdapter(ProviderAdapter):
    supported_operations = frozenset(AIOperationType)
    requires_output_receipt = False

    def __init__(self, response_payload: dict) -> None:
        super().__init__("deepinfra")
        self.response_payload = response_payload
        self.calls: list[str] = []

    async def _generate_text(self, sanitized_payload) -> AdapterTextResult:
        self.calls.append(sanitized_payload.target.model_id)
        return AdapterTextResult(
            content=json.dumps(self.response_payload),
            usage=UsageMetadata(prompt_tokens=25, completion_tokens=15, total_tokens=40),
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=sanitized_payload.target.model_id,
                requested_model_id=sanitized_payload.target.model_id,
                operation=AIOperationType.TEXT_GENERATION,
                finish_reason="stop",
                attempts=1,
            ),
        )


def _install_gateway(monkeypatch, payload: dict) -> _StubRouterGatewayAdapter:
    adapter = _StubRouterGatewayAdapter(payload)
    registry = ProviderRegistry()
    registry.register(adapter)
    pgw = PrivacyGateway(config=PrivacyGatewayConfig(enabled=True))
    gw = UniversalAIGatewayClient(privacy_gateway=pgw, registry=registry)
    monkeypatch.setattr("app.core.llm.deepinfra_runtime.get_deepinfra_gateway_client", lambda: gw)
    monkeypatch.setattr("app.core.llm.deepinfra.get_deepinfra_gateway_client", lambda: gw, raising=False)
    return adapter


@pytest.mark.asyncio
async def test_query_router_distinguishes_llm_cache_and_deterministic_stages(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-rag-router")
    adapter = _install_gateway(
        monkeypatch,
        {
            "intent": "ORGANIZATION_SPECIFIC",
            "confidence": 0.93,
            "reason": "Policy lookup",
            "keywords": ["leave", "policy"],
            "entities": ["ACME_SECRET_ENTITY"],
            "date_filter": "",
            "requested_entities": [],
            "requested_groups": [],
            "rewritten_query": "ACME_SECRET_QUERY leave policy",
        },
    )
    router = QueryRouter(cache_capacity=32)
    pgw_ctx = build_trusted_privacy_context(
        request_id="req-router-1",
        tenant_id="tenant-r1",
        user_id="user-r1",
        session_id="sess-r1",
        agent_id="agent-r1",
        source_module="rag",
        purpose="rag_query",
    )

    async with workflow_trace(
        name="rag_workflow",
        module="rag",
        tenant_id="tenant-r1",
        user_id="user-r1",
    ):
        with privacy_request_context(pgw_ctx):
            # 1. LLM routing path
            r_llm = await router.route_query("Explain ACME_SECRET_QUERY leave policy")
            assert r_llm.intent == SearchType.ORGANIZATION_SPECIFIC
            assert len(adapter.calls) == 1

            # 2. Cache hit path (same query -> 0 additional LLM calls)
            r_cache = await router.route_query("Explain ACME_SECRET_QUERY leave policy")
            assert r_cache.source == "cache"
            assert len(adapter.calls) == 1

            # 3. Deterministic analytics regex path (0 additional LLM calls)
            r_det = await router.route_query("Calculate average salary for ACME_SECRET_DEPT")
            assert r_det.intent == SearchType.TABLE_ANALYTICS
            assert r_det.source == "hardcoded_analytics"
            assert len(adapter.calls) == 1

            # 4. Template / benchmark mock path (0 additional LLM calls)
            mock_key = next(iter(router.benchmark_mocks.keys()))
            r_tpl = await router.route_query(mock_key)
            assert r_tpl.source == "mock"
            assert len(adapter.calls) == 1

            # 5. Query rewrite stage
            rw = await router.rewrite_query("Rewrite ACME_SECRET_QUERY for policy", tenant_id="tenant-r1", user_id="user-r1")
            assert rw["intent"] == "ORGANIZATION_SPECIFIC"
            assert len(adapter.calls) == 2

    spans = _flush_spans(exporter)
    names = [_obs_name(s) for s in spans]
    assert names.count("rag_workflow") == 1  # No duplicate root traces
    assert names.count("rag_query_routing") == 4
    assert names.count("rag_query_rewriting") == 1

    gen_spans = [s for s in spans if _obs_type(s) == "generation"]
    assert len(gen_spans) == 2  # Exactly 1 for route_query LLM + 1 for rewrite_query LLM

    routing_spans = [s for s in spans if _obs_name(s) == "rag_query_routing"]
    resolutions = [
        str(_span_attrs(s).get("langfuse.observation.metadata.resolution") or "").strip('"')
        for s in routing_spans
    ]
    assert resolutions == ["llm", "cache_hit", "deterministic_regex", "template_match"]

    blob = _all_span_blob(spans)
    assert "ACME_SECRET_QUERY" not in blob
    assert "ACME_SECRET_DEPT" not in blob


@pytest.mark.asyncio
async def test_query_analyzer_legacy_stages_and_privacy_sanitization(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-rag-analyzer")
    _install_gateway(
        monkeypatch,
        {
            "intent": "FACT",
            "metadata": {
                "keywords": ["invoice", "status"],
                "corrected_query": "Check invoice status",
            },
            "is_tabular": False,
            "confidence": 0.91,
            "reasoning": "Factual lookup",
        },
    )
    analyzer = QueryAnalyzerLegacy()
    pgw_ctx = build_trusted_privacy_context(
        request_id="req-an-1",
        tenant_id="tenant-a1",
        user_id="user-a1",
        session_id="sess-a1",
        agent_id="agent-a1",
        source_module="rag",
        purpose="rag_query",
    )

    async with workflow_trace(
        name="rag_workflow",
        module="rag",
        tenant_id="tenant-a1",
        user_id="user-a1",
    ):
        with privacy_request_context(pgw_ctx):
            greet_res = await analyzer.analyze_query("hello!")
            assert greet_res.intent == QueryIntent.FACT

            llm_res = await analyzer.analyze_query(
                "What is the SECRET_INVOICE_QUERY status?",
                chat_history="User: SECRET_CHAT_HISTORY_TOKEN",
                tenant_id="tenant-a1",
                user_id="user-a1",
            )
            assert llm_res.intent == QueryIntent.FACT
            assert llm_res.heuristic_fallback_used is False

    spans = _flush_spans(exporter)
    names = [_obs_name(s) for s in spans]
    assert names.count("rag_workflow") == 1
    assert names.count("rag_legacy_query_analysis") == 2

    gen_spans = [s for s in spans if _obs_type(s) == "generation"]
    assert len(gen_spans) == 1  # Greeting fast-path emitted 0 generations; LLM path emitted 1

    analysis_spans = [s for s in spans if _obs_name(s) == "rag_legacy_query_analysis"]
    assert str(_span_attrs(analysis_spans[0]).get("langfuse.observation.metadata.resolution") or "").strip('"') == "fast_path_greeting"
    assert _span_attrs(analysis_spans[0]).get("langfuse.observation.metadata.llm_used") in (False, "false")
    assert str(_span_attrs(analysis_spans[1]).get("langfuse.observation.metadata.resolution") or "").strip('"') == "llm"
    assert _span_attrs(analysis_spans[1]).get("langfuse.observation.metadata.llm_used") in (True, "true")

    blob = _all_span_blob(spans)
    assert "SECRET_INVOICE_QUERY" not in blob
    assert "SECRET_CHAT_HISTORY_TOKEN" not in blob


@pytest.mark.asyncio
async def test_rag_router_and_analyzer_disabled_and_fail_open(monkeypatch):
    _install_gateway(
        monkeypatch,
        {
            "intent": "FACT",
            "metadata": {"keywords": ["budget"], "corrected_query": "Check budget"},
            "is_tabular": False,
            "confidence": 0.9,
            "reasoning": "OK",
        },
    )
    pgw_ctx = build_trusted_privacy_context(
        request_id="req-failopen",
        tenant_id="tenant-fo",
        user_id="user-fo",
        session_id="sess-fo",
        agent_id="agent-fo",
        source_module="rag",
        purpose="rag_query",
    )

    # Disabled mode
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    config_mod.get_settings.cache_clear()
    reset_langfuse_config_cache()
    router = QueryRouter(cache_capacity=8)
    analyzer = QueryAnalyzerLegacy()
    with privacy_request_context(pgw_ctx):
        r1 = await router.route_query("Calculate sum of expenses")
        assert r1.intent == SearchType.TABLE_ANALYTICS
        a1 = await analyzer.analyze_query("hello")
        assert a1.intent == QueryIntent.FACT

    # Broken exporter fail-open
    _enable_test_langfuse(monkeypatch, key="4c-rag-broken", broken=True)
    async with workflow_trace(name="rag_workflow", module="rag", tenant_id="tenant-fo"):
        with privacy_request_context(pgw_ctx):
            r2 = await router.route_query("What is the budget status?", tenant_id="tenant-fo")
            assert r2.intent in (SearchType.GRAPH_COMPLETION, SearchType.ORGANIZATION_SPECIFIC, SearchType.DOCUMENT_QA)
            a2 = await analyzer.analyze_query("Check budget status", tenant_id="tenant-fo")
            assert a2.intent == QueryIntent.FACT
