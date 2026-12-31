"""Focused observability tests for Phase 4C Task 3: Cypher Generation Observability."""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
from unittest.mock import AsyncMock

from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
import pytest

import app.core.config as config_mod
from app.core.llm import cypher_generator as cypher_mod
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
def _reset_state(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    cypher_mod._cypher_cache.clear()
    config_mod.get_settings.cache_clear()
    reset_langfuse_config_cache()
    mgr = get_langfuse_manager()
    mgr.reset()
    yield
    cypher_mod._cypher_cache.clear()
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


def _meta(span, key: str) -> str:
    val = _span_attrs(span).get(f"langfuse.observation.metadata.{key}")
    if val is None:
        return ""
    return str(val).strip('"').lower()


def _all_span_blob(spans: list) -> str:
    parts = []
    for s in spans:
        parts.append(str(s.name))
        parts.append(json.dumps(_span_attrs(s), default=str))
    return "\n".join(parts)


class _StubCypherGatewayAdapter(ProviderAdapter):
    supported_operations = frozenset(AIOperationType)
    requires_output_receipt = False

    def __init__(self, cypher_response: str, *, fail_with: Exception | None = None) -> None:
        super().__init__("deepinfra")
        self.cypher_response = cypher_response
        self.fail_with = fail_with
        self.calls: list[str] = []

    async def _generate_text(self, sanitized_payload) -> AdapterTextResult:
        self.calls.append(sanitized_payload.target.model_id)
        if self.fail_with is not None:
            raise self.fail_with
        return AdapterTextResult(
            content=self.cypher_response,
            usage=UsageMetadata(prompt_tokens=30, completion_tokens=20, total_tokens=50),
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=sanitized_payload.target.model_id,
                requested_model_id=sanitized_payload.target.model_id,
                operation=AIOperationType.TEXT_GENERATION,
                finish_reason="stop",
                attempts=1,
            ),
        )


def _install_gateway(
    monkeypatch,
    cypher_response: str,
    *,
    fail_with: Exception | None = None,
) -> _StubCypherGatewayAdapter:
    adapter = _StubCypherGatewayAdapter(cypher_response, fail_with=fail_with)
    registry = ProviderRegistry()
    registry.register(adapter)
    pgw = PrivacyGateway(config=PrivacyGatewayConfig(enabled=True))
    gw = UniversalAIGatewayClient(privacy_gateway=pgw, registry=registry)
    monkeypatch.setattr("app.core.llm.deepinfra_runtime.get_deepinfra_gateway_client", lambda: gw)
    monkeypatch.setattr("app.core.llm.deepinfra.get_deepinfra_gateway_client", lambda: gw, raising=False)
    return adapter


class _FakeNeo4jSession:
    def __init__(self, *, run_error: Exception | None = None) -> None:
        self.run = AsyncMock(side_effect=run_error) if run_error else AsyncMock(return_value=None)


class _FakeNeo4jDriver:
    def __init__(self, *, run_error: Exception | None = None) -> None:
        self.last_session = _FakeNeo4jSession(run_error=run_error)

    @asynccontextmanager
    async def session(self):
        yield self.last_session


@pytest.mark.asyncio
async def test_cypher_template_match_and_cache_hit_reuse_parent_trace(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-cypher-tpl")
    adapter = _install_gateway(monkeypatch, "MATCH (n) RETURN n LIMIT 1")
    gen = cypher_mod.CypherGenerator(_FakeNeo4jDriver())
    pgw_ctx = build_trusted_privacy_context(
        request_id="req-cyp-tpl",
        tenant_id="tenant-c1",
        user_id="user-c1",
        session_id="sess-c1",
        agent_id="agent-c1",
        source_module="rag",
        purpose="rag_query",
    )

    async with workflow_trace(name="rag_workflow", module="rag", tenant_id="tenant-c1", user_id="user-c1"):
        with privacy_request_context(pgw_ctx):
            # 1. Cache miss -> template match
            r1 = await gen.generate(
                question="Who is related to SECRET_ENTITY_TPL?",
                schema="Node: SECRET_SCHEMA_LABEL",
                few_shot_examples="MATCH (x:SECRET_EX) RETURN x",
                tenant_id="tenant-c1",
                user_id="user-c1",
            )
            assert r1.from_template is True
            assert r1.cache_hit is False
            assert len(adapter.calls) == 0

            # 2. Cache hit
            r2 = await gen.generate(
                question="Who is related to SECRET_ENTITY_TPL?",
                schema="Node: SECRET_SCHEMA_LABEL",
                few_shot_examples="MATCH (x:SECRET_EX) RETURN x",
                tenant_id="tenant-c1",
                user_id="user-c1",
            )
            assert r2.from_template is False
            assert r2.cache_hit is True
            assert r2.cypher == r1.cypher
            assert len(adapter.calls) == 0

    spans = _flush_spans(exporter)
    names = [_obs_name(s) for s in spans]
    assert names.count("rag_workflow") == 1
    assert names.count("cypher_cache_lookup") == 2
    assert names.count("cypher_template_resolution") == 1
    assert "cypher_llm_generation" not in names
    assert "cypher_generation_validation" not in names
    assert [s for s in spans if _obs_type(s) == "generation"] == []

    cache_spans = [s for s in spans if _obs_name(s) == "cypher_cache_lookup"]
    assert _meta(cache_spans[0], "cache_hit") == "false"
    assert _meta(cache_spans[1], "cache_hit") == "true"
    assert _meta(cache_spans[1], "resolution") == "cache_hit"

    tpl_span = next(s for s in spans if _obs_name(s) == "cypher_template_resolution")
    assert _meta(tpl_span, "template_matched") == "true"
    assert _meta(tpl_span, "resolution") == "template_match"
    assert _meta(tpl_span, "llm_used") == "false"

    blob = _all_span_blob(spans)
    assert "SECRET_ENTITY_TPL" not in blob
    assert "SECRET_SCHEMA_LABEL" not in blob
    assert "SECRET_EX" not in blob
    assert "MATCH (a)-[r]-(b)" not in blob


@pytest.mark.asyncio
async def test_cypher_llm_generation_validation_and_privacy_redaction(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-cypher-llm")
    secret_cypher = (
        "MATCH (n:SECRET_LABEL_NODE)-[:SECRET_REL]->(m:SECRET_OTHER) "
        "WHERE n.tenant_id = $tenant_id AND n.secret_prop = 'SECRET_PARAM_VAL' RETURN n LIMIT 10"
    )
    adapter = _install_gateway(monkeypatch, f"```cypher\n{secret_cypher}\n```")
    driver = _FakeNeo4jDriver()
    gen = cypher_mod.CypherGenerator(driver)
    pgw_ctx = build_trusted_privacy_context(
        request_id="req-cyp-llm",
        tenant_id="SECRET_TENANT_PARAM",
        user_id="user-c2",
        session_id="sess-c2",
        agent_id="agent-c2",
        source_module="rag",
        purpose="rag_query",
    )

    async with workflow_trace(name="rag_workflow", module="rag", tenant_id="tenant-c2", user_id="user-c2"):
        with privacy_request_context(pgw_ctx):
            res = await gen.generate(
                question="Trace multi-hop path from SECRET_QUESTION_A to SECRET_QUESTION_B",
                schema="Node labels: SECRET_SCHEMA_NODE. Props: secret_prop",
                few_shot_examples="MATCH (f:SECRET_FEW_SHOT) RETURN f",
                tenant_id="SECRET_TENANT_PARAM",
                user_id="user-c2",
            )

    assert res.from_template is False
    assert res.cache_hit is False
    assert res.cypher == secret_cypher
    assert len(adapter.calls) == 1
    driver.last_session.run.assert_awaited_once()

    spans = _flush_spans(exporter)
    names = [_obs_name(s) for s in spans]
    assert names.count("rag_workflow") == 1
    assert names.count("cypher_cache_lookup") == 1
    assert names.count("cypher_template_resolution") == 1
    assert names.count("cypher_llm_generation") == 1
    assert names.count("cypher_generation_validation") == 1

    gen_spans = [s for s in spans if _obs_type(s) == "generation"]
    assert len(gen_spans) == 1

    llm_span = next(s for s in spans if _obs_name(s) == "cypher_llm_generation")
    val_span = next(s for s in spans if _obs_name(s) == "cypher_generation_validation")
    root_span = next(s for s in spans if _obs_name(s) == "rag_workflow")

    assert llm_span.context.trace_id == root_span.context.trace_id
    assert llm_span.parent.span_id == root_span.context.span_id
    assert gen_spans[0].parent.span_id == llm_span.context.span_id
    assert _meta(llm_span, "resolution") == "llm"
    assert _meta(llm_span, "llm_used") == "true"
    assert _meta(llm_span, "success") == "true"
    assert _meta(val_span, "validation_passed") == "true"
    assert _meta(val_span, "success") == "true"

    blob = _all_span_blob(spans)
    for forbidden in (
        "SECRET_QUESTION_A",
        "SECRET_QUESTION_B",
        "SECRET_SCHEMA_NODE",
        "SECRET_FEW_SHOT",
        "SECRET_LABEL_NODE",
        "SECRET_REL",
        "SECRET_PARAM_VAL",
        "SECRET_TENANT_PARAM",
        "secret_prop",
    ):
        assert forbidden not in blob


@pytest.mark.asyncio
async def test_cypher_validation_and_llm_errors_do_not_leak_sensitive_details(monkeypatch):
    exporter = _enable_test_langfuse(monkeypatch, key="4c-cypher-err")
    secret_cypher = "MATCH (s:SENSITIVE_LABEL) WHERE s.token = 'sk-secret-999' RETURN s"
    _install_gateway(monkeypatch, secret_cypher)
    bad_driver = _FakeNeo4jDriver(
        run_error=RuntimeError("SyntaxError near SENSITIVE_LABEL and sk-secret-999")
    )
    gen = cypher_mod.CypherGenerator(bad_driver)
    pgw_ctx = build_trusted_privacy_context(
        request_id="req-cyp-err",
        tenant_id="tenant-c3",
        user_id="user-c3",
        session_id="sess-c3",
        agent_id="agent-c3",
        source_module="rag",
        purpose="rag_query",
    )

    async with workflow_trace(name="rag_workflow", module="rag", tenant_id="tenant-c3", user_id="user-c3"):
        with privacy_request_context(pgw_ctx):
            with pytest.raises(ValueError, match="Generated Cypher failed validation"):
                await gen.generate(
                    question="Find multi-hop secret path",
                    schema="SENSITIVE_SCHEMA",
                    few_shot_examples="",
                    tenant_id="tenant-c3",
                    user_id="user-c3",
                )

    spans = _flush_spans(exporter)
    val_span = next(s for s in spans if _obs_name(s) == "cypher_generation_validation")
    assert _meta(val_span, "validation_passed") == "false"
    assert _meta(val_span, "success") == "false"
    assert _meta(val_span, "error_type") == "valueerror"
    blob = _all_span_blob(spans)
    assert "SENSITIVE_LABEL" not in blob
    assert "SENSITIVE_SCHEMA" not in blob
    assert "sk-secret-999" not in blob

    # LLM failure path: validation span must not execute
    exporter_llm = _enable_test_langfuse(monkeypatch, key="4c-cypher-llmerr")
    _install_gateway(monkeypatch, "", fail_with=RuntimeError("Provider timeout SECRET_CRED"))
    gen_err = cypher_mod.CypherGenerator(_FakeNeo4jDriver())
    async with workflow_trace(name="rag_workflow", module="rag", tenant_id="tenant-c3", user_id="user-c3"):
        with privacy_request_context(pgw_ctx):
            with pytest.raises(Exception):
                await gen_err.generate(
                    question="Complex multi-hop query failing llm",
                    schema="SENSITIVE_SCHEMA_2",
                    few_shot_examples="",
                    tenant_id="tenant-c3",
                    user_id="user-c3",
                )

    err_spans = _flush_spans(exporter_llm)
    err_names = [_obs_name(s) for s in err_spans]
    assert "cypher_llm_generation" in err_names
    assert "cypher_generation_validation" not in err_names
    llm_err_span = next(s for s in err_spans if _obs_name(s) == "cypher_llm_generation")
    assert _meta(llm_err_span, "success") == "false"
    assert "SECRET_CRED" not in _all_span_blob(err_spans)


@pytest.mark.asyncio
async def test_cypher_generator_disabled_and_exporter_outage_fail_open(monkeypatch):
    _install_gateway(monkeypatch, "MATCH (n) WHERE n.tenant_id = $tenant_id RETURN n LIMIT 5")
    pgw_ctx = build_trusted_privacy_context(
        request_id="req-cyp-fo",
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
    gen = cypher_mod.CypherGenerator(_FakeNeo4jDriver())
    with privacy_request_context(pgw_ctx):
        r_tpl = await gen.generate("What is revenue?", "schema", "", tenant_id="tenant-fo")
        assert r_tpl.from_template is True

    # Broken exporter fail-open
    cypher_mod._cypher_cache.clear()
    _enable_test_langfuse(monkeypatch, key="4c-cypher-brk", broken=True)
    async with workflow_trace(name="rag_workflow", module="rag", tenant_id="tenant-fo", user_id="user-fo"):
        with privacy_request_context(pgw_ctx):
            r_llm = await gen.generate("Compare multi-hop revenue paths", "schema", "", tenant_id="tenant-fo")
            assert r_llm.from_template is False
            assert r_llm.cache_hit is False
            assert "RETURN n LIMIT 5" in r_llm.cypher
