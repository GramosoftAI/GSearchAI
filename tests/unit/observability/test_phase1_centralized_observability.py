"""Comprehensive tests for Phase 1 centralized Langfuse observability & Gateway instrumentation."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import io
import json
import types
from unittest.mock import MagicMock, patch
import uuid

from fastapi import UploadFile
import httpx
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import StatusCode
import pytest

from app.core.config import Settings, get_settings
from app.core.llm.deepinfra_adapter import DeepInfraProviderAdapter
from app.core.llm.deepinfra_llm import DeepInfraLLMClient
from app.core.llm.gateway import (
    AIOperationType,
    AdapterEmbeddingResult,
    AdapterRerankResult,
    AdapterStreamChunk,
    AdapterTextResult,
    AdapterVisionOCRResult,
    ChatMessage,
    EmbeddingRequest,
    ProviderAdapter,
    ProviderRegistry,
    ProviderRequestOptions,
    ProviderResponseMetadata,
    ProviderTargetConfig,
    RankedDocument,
    RerankRequest,
    StreamGenerationRequest,
    TextGenerationRequest,
    UniversalAIGatewayClient,
    UsageMetadata,
    VisionOCRRequest,
)
from app.core.llm.gateway.image_auth import (
    ImageTransmissionAuthorizationRequest,
    sign_image_transmission_authorization,
)
from app.core.observability import (
    extract_traceparent,
    get_active_generation,
    get_active_span,
    get_active_trace,
    get_langfuse_config,
    get_langfuse_manager,
    inject_traceparent,
    reset_langfuse_config_cache,
    start_trace,
    trace_scope,
    validate_langfuse_startup,
)
from app.modules.instant_pdf.config import InstantPDFConfig, PrivacyPolicyConfig
from app.modules.instant_pdf.context.context_manager import ContextManager
from app.modules.instant_pdf.integration.conversation_adapter import ConversationPDFAdapter
from app.modules.instant_pdf.observability import (
    get_active_instant_pdf_trace,
    get_instant_pdf_langfuse_config,
    get_instant_pdf_langfuse_manager,
)
from app.modules.instant_pdf.orchestrator import InstantPDFOrchestrator
from app.modules.instant_pdf.processing.manager import ProcessingManager
from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig
from app.modules.privacy_gateway.schemas import PrivacyRequestContext


class _InMemorySpanExporter(SpanExporter):
    """Test SpanExporter compatible with OTel BatchSpanProcessor."""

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
        raise RuntimeError("Simulated flush outage")


_ENV_KEYS = (
    "LANGFUSE_ENABLED",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_BASE_URL",
    "LANGFUSE_HOST",
    "LANGFUSE_ENVIRONMENT",
    "LANGFUSE_TRACING_ENVIRONMENT",
    "LANGFUSE_RELEASE",
    "LANGFUSE_SAMPLE_RATE",
    "LANGFUSE_REDACT_CONTENT",
    "LANGFUSE_CAPTURE_FULL_TEXT",
    "LANGFUSE_TRACE_EMBED",
    "LANGFUSE_TRACE_BACKGROUND_JOBS",
    "LANGFUSE_TRACE_INGESTION_CHUNKS",
    "LANGFUSE_TRACE_UNPARENTED_GATEWAY",
    "LANGFUSE_SERVICE_NAME",
)


@pytest.fixture(autouse=True)
def _clean_observability_state(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    reset_langfuse_config_cache()
    mgr = get_langfuse_manager()
    mgr.reset()
    yield
    mgr.reset()
    reset_langfuse_config_cache()


def _enable_langfuse(
    monkeypatch,
    *,
    pub_key: str,
    redact_content: bool = False,
    unparented_gateway: bool = True,
) -> _InMemorySpanExporter:
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", pub_key)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-phase1-test-secret")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://localhost:3000")
    monkeypatch.setenv("LANGFUSE_ENVIRONMENT", "development")
    monkeypatch.setenv("LANGFUSE_REDACT_CONTENT", "true" if redact_content else "false")
    monkeypatch.setenv(
        "LANGFUSE_TRACE_UNPARENTED_GATEWAY",
        "true" if unparented_gateway else "false",
    )
    reset_langfuse_config_cache()
    exporter = _InMemorySpanExporter()
    get_langfuse_manager().configure_for_testing(span_exporter=exporter)
    return exporter


def _make_pgw_context(*, purpose: str = "unit_test", source_module: str = "rag_service") -> PrivacyRequestContext:
    return PrivacyRequestContext(
        request_id=f"req-{uuid.uuid4().hex[:12]}",
        tenant_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        source_module=source_module,
        purpose=purpose,
        operation="text_generation",
        created_at=datetime.now(timezone.utc),
    )


def _make_pdf_bytes(text: str = "Quarterly financial report net pay 55000 INR.") -> bytes:
    objects = []
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    lines = safe.splitlines() or [""]
    tj_ops = " ".join(f"({ln}) Tj T*" for ln in lines)
    stream_data = f"BT /F1 12 Tf 50 750 Td 16 TL {tj_ops} ET".encode("latin-1", errors="replace")
    objects.append((3, f"<< /Length {len(stream_data)} >>\nstream\n".encode("ascii") + stream_data + b"\nendstream"))
    objects.append(
        (
            4,
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> "
            b"/Contents 3 0 R >>",
        )
    )
    all_objs = [
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>"),
    ] + objects
    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = {}
    for num, body in all_objs:
        offsets[num] = buf.tell()
        buf.write(f"{num} 0 obj\n".encode("ascii"))
        buf.write(body)
        buf.write(b"\nendobj\n")
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(all_objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for num in range(1, len(all_objs) + 1):
        buf.write(f"{offsets[num]:010d} 00000 n \n".encode("ascii"))
    buf.write(f"trailer\n<< /Size {len(all_objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF".encode("ascii"))
    return buf.getvalue()


class _StubGatewayAdapter(ProviderAdapter):
    supported_operations = frozenset(AIOperationType)
    requires_output_receipt = False

    def __init__(self, *, model_used: str = "meta-llama/Llama-3.3-70B-Instruct-Turbo", fallback_used: bool = False):
        super().__init__("deepinfra")
        self.model_used = model_used
        self.fallback_used = fallback_used
        self.calls: list[str] = []

    async def _generate_text(self, payload):
        self.calls.append("generate_text")
        return AdapterTextResult(
            content="Stub text answer for john@example.com",
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=self.model_used,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.TEXT_GENERATION,
                finish_reason="stop",
                latency_ms=14.2,
                fallback_used=self.fallback_used,
                attempts=2 if self.fallback_used else 1,
                retry_count=1 if self.fallback_used else 0,
                fallback_chain=(payload.target.model_id, self.model_used) if self.fallback_used else (),
            ),
            usage=UsageMetadata(prompt_tokens=20, completion_tokens=8, total_tokens=28),
        )

    async def _generate_with_usage(self, payload):
        self.calls.append("generate_with_usage")
        return AdapterTextResult(
            content="Structured answer with usage metadata",
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=self.model_used,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.TEXT_GENERATION_WITH_USAGE,
                finish_reason="stop",
                latency_ms=18.5,
                fallback_used=self.fallback_used,
                attempts=2 if self.fallback_used else 1,
                retry_count=1 if self.fallback_used else 0,
                fallback_chain=(payload.target.model_id, self.model_used) if self.fallback_used else (),
            ),
            usage=UsageMetadata(prompt_tokens=110, completion_tokens=22, total_tokens=132),
        )

    async def _stream_text(self, payload):
        self.calls.append("stream_text")
        yield AdapterStreamChunk(kind="delta", text_delta="Hello ")
        yield AdapterStreamChunk(kind="delta", text_delta="world!")
        yield AdapterStreamChunk(
            kind="usage",
            usage=UsageMetadata(prompt_tokens=64, completion_tokens=12, total_tokens=76),
        )
        fb = payload.target.options.fallback_models
        eff_model = (
            fb[0]
            if (self.fallback_used and fb)
            else (self.model_used if self.model_used == payload.target.model_id else payload.target.model_id)
        )
        yield AdapterStreamChunk(
            kind="complete",
            finish_reason="stop",
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=eff_model,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.STREAM_GENERATION,
                finish_reason="stop",
                latency_ms=25.0,
                fallback_used=self.fallback_used,
                attempts=2 if self.fallback_used else 1,
                retry_count=1 if self.fallback_used else 0,
                fallback_chain=(payload.target.model_id, eff_model) if self.fallback_used else (),
            ),
        )

    async def _generate_embeddings(self, payload):
        self.calls.append("generate_embeddings")
        dim = payload.expected_dimension or 3
        vec = (0.1,) + (0.0,) * (dim - 1)
        return AdapterEmbeddingResult(
            vectors=tuple(vec for _ in payload.texts),
            dimension=dim,
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=payload.target.model_id,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.EMBEDDING,
                latency_ms=11.0,
                attempts=1,
                retry_count=0,
            ),
            usage=UsageMetadata(prompt_tokens=16 * len(payload.texts), completion_tokens=0, total_tokens=16 * len(payload.texts)),
        )

    async def _rerank_documents(self, payload):
        self.calls.append("rerank_documents")
        return AdapterRerankResult(
            results=(RankedDocument(original_index=0, relevance_score=0.91),),
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=payload.target.model_id,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.RERANKING,
                latency_ms=9.4,
                attempts=1,
                retry_count=0,
            ),
            usage=UsageMetadata(prompt_tokens=42, completion_tokens=0, total_tokens=42),
        )

    async def _extract_vision_ocr(self, payload):
        self.calls.append("extract_vision_ocr")
        return AdapterVisionOCRResult(
            extracted_text="OCR extracted text line 1",
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=payload.target.model_id,
                requested_model_id=payload.target.model_id,
                operation=AIOperationType.VISION_OCR,
                finish_reason="stop",
                latency_ms=42.0,
                attempts=1,
                retry_count=0,
            ),
            usage=UsageMetadata(prompt_tokens=1000, completion_tokens=45, total_tokens=1045),
        )


class _StubImageAuthorizer:
    def __init__(self, signing_key: bytes) -> None:
        self._signing_key = signing_key

    async def authorize_image_transmission(self, request):
        return sign_image_transmission_authorization(
            request,
            signing_key=self._signing_key,
            decision="approved",
        )


def _build_test_gateway(adapter) -> UniversalAIGatewayClient:
    registry = ProviderRegistry()
    registry.register(adapter)
    gateway_privacy = PrivacyGateway(PrivacyGatewayConfig(enable_presidio=False))
    img_key = b"phase1-test-image-auth-key-32-bytes!"
    return UniversalAIGatewayClient(
        privacy_gateway=gateway_privacy,
        registry=registry,
        image_authorizer=_StubImageAuthorizer(img_key),
        image_auth_key=img_key,
    )


# ---------------------------------------------------------------------------
# 1. Centralized Lifecycle, Config Flags, and Backward-Compat Shims
# ---------------------------------------------------------------------------


def test_centralized_config_flags_and_instant_pdf_shim_identity(monkeypatch):
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-central-1")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-central-1")
    monkeypatch.setenv("LANGFUSE_TRACE_EMBED", "true")
    monkeypatch.setenv("LANGFUSE_TRACE_BACKGROUND_JOBS", "false")
    monkeypatch.setenv("LANGFUSE_TRACE_INGESTION_CHUNKS", "true")
    monkeypatch.setenv("LANGFUSE_TRACE_UNPARENTED_GATEWAY", "false")
    monkeypatch.setenv("LANGFUSE_SERVICE_NAME", "gsearchai-worker")

    cfg = validate_langfuse_startup()
    assert cfg.is_active is True
    assert cfg.trace_embed is True
    assert cfg.trace_background_jobs is False
    assert cfg.trace_ingestion_chunks is True
    assert cfg.trace_unparented_gateway_calls is False
    assert cfg.service_name == "gsearchai-worker"

    # Instant PDF shims must share the single client manager & config cache.
    assert get_instant_pdf_langfuse_config() == cfg
    assert get_instant_pdf_langfuse_manager() is get_langfuse_manager()

    # Settings field defaults remain safe and non-breaking.
    assert Settings.model_fields["langfuse_enabled"].default is False
    assert Settings.model_fields["langfuse_trace_embed"].default is False
    assert Settings.model_fields["langfuse_trace_background_jobs"].default is True
    assert Settings.model_fields["langfuse_trace_ingestion_chunks"].default is False
    assert Settings.model_fields["langfuse_trace_unparented_gateway"].default is True
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    app_cfg = Settings(_env_file=None)
    assert app_cfg.langfuse_enabled is False


def test_client_lifecycle_startup_flush_and_shutdown(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-lifecycle-1")
    mgr = get_langfuse_manager()
    client = mgr.get_client()
    assert client is not None
    assert mgr.is_active() is True
    status_before = mgr.status()
    assert status_before["client_initialized"] is True

    trace = start_trace(
        name="lifecycle_check",
        module="rag",
        tenant_id="tenant_1",
        user_id="user_1",
    )
    trace.finish(status="success", output="ok")

    mgr.shutdown()
    assert mgr.status()["client_initialized"] is False
    assert len(exporter.get_finished_spans()) == 1


# ---------------------------------------------------------------------------
# 2. Nested Spans, Cross-Context Trace Correlation, and W3C traceparent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_nested_spans_and_w3c_traceparent_correlation(monkeypatch):
    _enable_langfuse(monkeypatch, pub_key="pk-lf-corr-1")
    mgr = get_langfuse_manager()

    root = start_trace(
        name="parent_workflow",
        module="rag",
        tenant_id="t_1",
        user_id="u_1",
        agent_id="a_1",
        session_id="s_1",
        request_id="req-parent-1",
        input={"query": "Trace hierarchy check"},
    )
    assert get_active_trace() is None

    with trace_scope(root):
        assert get_active_instant_pdf_trace() is root
        with root.span("stage_one", input={"step": 1}) as s1:
            assert get_active_span() is s1
            headers = inject_traceparent()
            assert "traceparent" in headers
            extracted = extract_traceparent(headers)
            assert extracted.trace_id == root.trace_id
            assert extracted.parent_span_id == s1.span_id

            with root.span("stage_one_sub") as s1_sub:
                assert get_active_span() is s1_sub
                s1_sub.update(output={"ok": True})
            assert get_active_span() is s1
            corr_snapshot = root.get_correlation_context()

    root.finish(status="success")

    # Remote / linked trace using extracted traceparent continues exact trace_id when link_as_child=True
    remote_corr = extract_traceparent(headers)
    linked_child = start_trace(
        name="memory_api_turn",
        module="memory_api",
        tenant_id="t_1",
        user_id="u_1",
        correlation=remote_corr,
        link_as_child=True,
    )
    linked_child.finish(status="success")

    # Detached background job gets its own trace ID linked via parent_trace_id metadata
    bg_trace = start_trace(
        name="detached_bg_job",
        module="arq_worker",
        tenant_id="t_1",
        user_id="u_1",
        correlation=corr_snapshot,
        link_as_child=False,
    )
    bg_trace.finish(status="success")

    mgr.flush()
    spans = mgr._span_exporter.get_finished_spans()
    by_name = {s.name: s for s in spans}

    assert {"parent_workflow", "stage_one", "stage_one_sub", "memory_api_turn", "detached_bg_job"}.issubset(by_name)
    assert by_name["stage_one_sub"].parent.span_id == by_name["stage_one"].context.span_id
    assert by_name["memory_api_turn"].context.trace_id == by_name["parent_workflow"].context.trace_id
    assert by_name["detached_bg_job"].context.trace_id != by_name["parent_workflow"].context.trace_id
    assert root.trace_id in str(by_name["detached_bg_job"].attributes.get("langfuse.trace.metadata.parent_trace_id"))


# ---------------------------------------------------------------------------
# 3. Gateway Generation, Embedding, Rerank, OCR, Unparented & No-Duplicate Check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gateway_instruments_all_operations_without_duplicate_generation(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-gw-ops")
    mgr = get_langfuse_manager()
    adapter = _StubGatewayAdapter(model_used="meta-llama/Llama-3.3-70B-Instruct-Turbo", fallback_used=False)
    gw = _build_test_gateway(adapter)
    ctx = _make_pgw_context(purpose="test_all_ops", source_module="rag_service")

    parent = start_trace(
        name="workflow_turn",
        module="rag",
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        agent_id=ctx.agent_id,
        session_id=ctx.session_id,
        request_id=ctx.request_id,
    )
    with trace_scope(parent):
        # 1. Text generation inside workflow span (no pre-existing generation span -> Gateway opens 1 generation)
        with parent.span("planning_step"):
            res_text = await gw.generate_with_usage(
                TextGenerationRequest(
                    context=ctx,
                    target=ProviderTargetConfig(provider_id="deepinfra", model_id="meta-llama/Llama-3.3-70B-Instruct-Turbo"),
                    messages=[ChatMessage(role="user", content="Email john@example.com about billing")],
                )
            )
            assert res_text.content == "Structured answer with usage metadata"

        # 2. Embedding
        emb_res = await gw.generate_embeddings(
            EmbeddingRequest(
                context=ctx,
                target=ProviderTargetConfig(provider_id="deepinfra", model_id="BAAI/bge-large-en-v1.5"),
                texts=["Confidential document chunk body 12345"],
            )
        )
        assert emb_res.dimension == 3

        # 3. Reranking
        rerank_res = await gw.rerank_documents(
            RerankRequest(
                context=ctx,
                target=ProviderTargetConfig(provider_id="deepinfra", model_id="Qwen/Qwen3-Reranker-0.6B"),
                query="invoice status",
                documents=["RAW_DOC_TEXT_SHOULD_NOT_BE_LOGGED_9876"],
                top_n=1,
            )
        )
        assert len(rerank_res.results) == 1

        # 4. Vision OCR (authorized by policy image authorizer)
        img_bytes = b"\x89PNG\r\n\x1a\nfakeimg"
        ocr_res = await gw.extract_vision_ocr(
            VisionOCRRequest(
                context=ctx,
                target=ProviderTargetConfig(provider_id="deepinfra", model_id="Qwen/Qwen2.5-VL-7B-Instruct"),
                image_bytes=img_bytes,
                mime_type="image/png",
                instruction="Transcribe text",
                allow_external_image_transmission=True,
            )
        )
        assert "OCR extracted" in ocr_res.extracted_text

        # 5. Caller-managed active generation span wraps stream_text -> ZERO duplicate generation spans!
        caller_gen = parent.start_generation(
            "llm_answer_generation",
            model="meta-llama/Llama-3.3-70B-Instruct-Turbo",
            input={"query": "Stream response"},
        )
        try:
            assert get_active_generation() is caller_gen
            events = [
                ev
                async for ev in gw.stream_text(
                    StreamGenerationRequest(
                        context=ctx,
                        target=ProviderTargetConfig(provider_id="deepinfra", model_id="meta-llama/Llama-3.3-70B-Instruct-Turbo"),
                        messages=[ChatMessage(role="user", content="Stream response")],
                    )
                )
            ]
            assert any(e.kind == "complete" for e in events)
        finally:
            caller_gen.end()

    parent.finish(status="success")
    mgr.flush()

    spans = exporter.get_finished_spans()
    names = [s.name for s in spans]
    assert "gateway_text_generation_with_usage" in names
    assert "gateway_embedding" in names
    assert "gateway_reranking" in names
    assert "gateway_vision_ocr" in names
    assert "llm_answer_generation" in names
    # No duplicate gateway_stream_generation alongside caller llm_answer_generation!
    assert "gateway_stream_generation" not in names

    # Check embedding & rerank didn't leak raw document chunks, and generation had TTFT + usage
    gen_spans = [s for s in spans if s.attributes.get("langfuse.observation.type") == "generation"]
    # Expected 3 generation observations: text_gen_with_usage, vision_ocr, and caller llm_answer_generation (not 4!)
    assert len(gen_spans) == 3

    caller_s = next(s for s in spans if s.name == "llm_answer_generation")
    assert caller_s.attributes.get("langfuse.observation.completion_start_time") is not None
    assert '"input": 64' in str(caller_s.attributes.get("langfuse.observation.usage_details"))

    serialized_rerank = str(dict(next(s for s in spans if s.name == "gateway_reranking").attributes))
    assert "RAW_DOC_TEXT_SHOULD_NOT_BE_LOGGED_9876" not in serialized_rerank
    serialized_emb = str(dict(next(s for s in spans if s.name == "gateway_embedding").attributes))
    assert "Confidential document chunk body 12345" not in serialized_emb

    # Check rollup on parent workflow_turn trace
    parent_span = next(s for s in spans if s.name == "workflow_turn")
    assert "usage_summary" in str(parent_span.attributes.get("langfuse.observation.metadata") or parent_span.attributes)


@pytest.mark.asyncio
async def test_unparented_gateway_call_emits_compact_content_free_trace(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-unparented", unparented_gateway=True)
    mgr = get_langfuse_manager()
    adapter = _StubGatewayAdapter()
    gw = _build_test_gateway(adapter)
    ctx = _make_pgw_context(purpose="standalone_classifier", source_module="memory_api")

    res = await gw.generate_with_usage(
        TextGenerationRequest(
            context=ctx,
            target=ProviderTargetConfig(provider_id="deepinfra", model_id="meta-llama/Llama-3.3-70B-Instruct-Turbo"),
            messages=[ChatMessage(role="user", content="SECRET_UNPARENTED_PROMPT_TEXT_9911")],
        )
    )
    assert res.content == "Structured answer with usage metadata"

    mgr.flush()
    spans = exporter.get_finished_spans()
    assert len(spans) == 2  # root gateway_text_generation_with_usage + child gateway_text_generation_with_usage_call
    serialized = "\n".join(str(dict(s.attributes)) for s in spans)
    assert "SECRET_UNPARENTED_PROMPT_TEXT_9911" not in serialized
    assert "Structured answer with usage metadata" not in serialized
    assert "standalone_classifier" in serialized
    assert "memory_api" in serialized


# ---------------------------------------------------------------------------
# 4. Retry and Model-Fallback Attribution via DeepInfraProviderAdapter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deepinfra_adapter_retry_and_fallback_attribution(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-retry-fb")
    mgr = get_langfuse_manager()
    seen_models: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_models.append(body["model"])
        if len(seen_models) == 1:
            return httpx.Response(503, json={"error": "primary overloaded"})
        return httpx.Response(
            200,
            json={
                "id": "resp-fallback-1",
                "model": body["model"],
                "choices": [{"message": {"role": "assistant", "content": "Fallback succeeded"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40},
            },
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    async def _get_http():
        return http_client

    try:
        adapter = DeepInfraProviderAdapter(
            api_key_provider=lambda: "sk-fake-deepinfra-key-for-test",
            base_url_provider=lambda: "https://api.deepinfra.com/v1/openai",
            http_client_getter=_get_http,
        )
        gw = _build_test_gateway(adapter)
        ctx = _make_pgw_context(purpose="fallback_test", source_module="rag_service")

        parent = start_trace(
            name="fallback_workflow",
            module="rag",
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            request_id=ctx.request_id,
        )
        with trace_scope(parent):
            with patch("asyncio.sleep", return_value=None):
                res = await gw.generate_with_usage(
                    TextGenerationRequest(
                        context=ctx,
                        target=ProviderTargetConfig(
                            provider_id="deepinfra",
                            model_id="meta-llama/Llama-3.3-70B-Instruct-Turbo",
                            max_retries=1,
                            options=ProviderRequestOptions(
                                fallback_models=("Qwen/Qwen2.5-72B-Instruct",),
                            ),
                        ),
                        messages=[ChatMessage(role="user", content="Trigger fallback")],
                    )
                )
        parent.finish(status="success")
    finally:
        await http_client.aclose()

    assert seen_models == ["meta-llama/Llama-3.3-70B-Instruct-Turbo", "Qwen/Qwen2.5-72B-Instruct"]
    assert res.metadata.fallback_used is True
    assert res.metadata.attempts == 2
    assert res.metadata.retry_count == 1
    assert res.metadata.requested_model_id == "meta-llama/Llama-3.3-70B-Instruct-Turbo"
    assert res.metadata.model_id == "Qwen/Qwen2.5-72B-Instruct"
    assert res.metadata.fallback_chain == ("meta-llama/Llama-3.3-70B-Instruct-Turbo", "Qwen/Qwen2.5-72B-Instruct")

    mgr.flush()
    spans = exporter.get_finished_spans()
    gen_span = next(s for s in spans if s.name == "gateway_text_generation_with_usage")
    attrs = str(dict(gen_span.attributes))
    assert "Qwen/Qwen2.5-72B-Instruct" in attrs
    assert '"fallback_used": true' in attrs.lower() or "fallback_used" in attrs
    assert "retry_count" in attrs


# ---------------------------------------------------------------------------
# 5. Global Content Redaction & Privacy Gateway Sanitization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_global_redact_content_hides_all_prompts_and_outputs(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-redact-all", redact_content=True)
    mgr = get_langfuse_manager()
    adapter = _StubGatewayAdapter()
    gw = _build_test_gateway(adapter)
    ctx = _make_pgw_context(purpose="redact_check", source_module="chats")

    parent = start_trace(
        name="redacted_workflow",
        module="chats",
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        request_id=ctx.request_id,
        input={"query": "SENSITIVE_QUERY_MARKER_4455", "secret": "Bearer topsecret123456"},
    )
    with trace_scope(parent):
        with parent.span("manual_step", input={"prompt": "SECRET_SPAN_INPUT_7788"}) as sp:
            await gw.generate_with_usage(
                TextGenerationRequest(
                    context=ctx,
                    target=ProviderTargetConfig(provider_id="deepinfra", model_id="meta-llama/Llama-3.3-70B-Instruct-Turbo"),
                    messages=[ChatMessage(role="user", content="PRIVATE_PROMPT_ABC_9900")],
                )
            )
            sp.update(output={"answer": "SECRET_SPAN_OUTPUT_6677"})
    parent.finish(status="success", output="FINAL_SECRET_ANSWER_2233")

    mgr.flush()
    spans = exporter.get_finished_spans()
    serialized = "\n".join(str(dict(s.attributes)) for s in spans)
    for forbidden in (
        "SENSITIVE_QUERY_MARKER_4455",
        "topsecret123456",
        "SECRET_SPAN_INPUT_7788",
        "PRIVATE_PROMPT_ABC_9900",
        "SECRET_SPAN_OUTPUT_6677",
        "FINAL_SECRET_ANSWER_2233",
        "Structured answer with usage metadata",
    ):
        assert forbidden not in serialized


# ---------------------------------------------------------------------------
# 6. Instant PDF Upload & Processing Pipeline Instrumentation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_instant_pdf_upload_and_processing_pipeline_traces(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-upload-proc")
    mgr = get_langfuse_manager()
    cfg = InstantPDFConfig(
        enable_ephemeral_disk_cache=False,
        privacy=PrivacyPolicyConfig(
            allow_external_embeddings=True,
            allow_external_reranking=False,
            allow_vision_ocr_fallback=False,
        ),
    )
    ctx_mgr = ContextManager(cfg, temp_store=None)
    proc_mgr = ProcessingManager(ctx_mgr, cfg)
    orch = InstantPDFOrchestrator(cfg, ctx_mgr, processing_manager=proc_mgr)
    adapter = _StubGatewayAdapter()
    gw = _build_test_gateway(adapter)
    pdf_bytes = _make_pdf_bytes("CONFIDENTIAL_PDF_BODY_XYZ Expense reimbursement threshold is 10000 INR.")

    try:
        t_id = str(uuid.uuid4())
        u_id = str(uuid.uuid4())
        with patch("app.core.llm.deepinfra_runtime.get_deepinfra_gateway_client", return_value=gw):
            up = UploadFile(filename="policy.pdf", file=io.BytesIO(pdf_bytes))
            resp = await orch.upload_and_process(
                up,
                tenant_id=t_id,
                user_id=u_id,
                session_id=str(uuid.uuid4()),
                agent_id=str(uuid.uuid4()),
                request_id="req-upload-phase1",
            )
            assert resp.doc_id.startswith("ephem_")

            # Wait for background processing task to finish
            st = None
            for _ in range(50):
                st = await ctx_mgr.get_context(resp.doc_id, tenant_id=t_id, user_id=u_id)
                if st and st.status.value in ("ready", "failed"):
                    break
                await asyncio.sleep(0.05)

            assert st.status.value == "ready"
            assert st.has_embeddings is True
    finally:
        await orch.processing_manager.shutdown()

    mgr.flush()
    spans = exporter.get_finished_spans()
    by_name = {s.name: s for s in spans}

    assert {"instant_pdf_upload", "upload_validation", "queue_submission"}.issubset(by_name)
    assert {"instant_pdf_processing", "document_parse", "document_analysis", "chunking", "embedding_generation", "gateway_embedding"}.issubset(by_name)

    # Processing trace correlates to upload trace without reopening the upload trace
    assert by_name["instant_pdf_processing"].context.trace_id != by_name["instant_pdf_upload"].context.trace_id
    upload_trace_id_hex = f"{by_name['instant_pdf_upload'].context.trace_id:032x}"
    assert upload_trace_id_hex in str(by_name["instant_pdf_processing"].attributes.get("langfuse.trace.metadata.parent_trace_id"))

    # Raw PDF contents must never leak into upload or processing spans
    serialized = "\n".join(str(dict(s.attributes)) for s in spans)
    assert "CONFIDENTIAL_PDF_BODY_XYZ" not in serialized


# ---------------------------------------------------------------------------
# 7. Fail-Open Behavior (Exporter & SDK Outage) + Disabled Parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fail_open_on_exporter_and_sdk_failures_and_disabled_mode(monkeypatch):
    # 7A. Broken OTLP exporter never interrupts gateway or workflow calls
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-broken-exp")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-broken-exp")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://localhost:3000")
    reset_langfuse_config_cache()
    mgr = get_langfuse_manager()
    mgr.configure_for_testing(span_exporter=_BrokenSpanExporter())

    adapter = _StubGatewayAdapter()
    gw = _build_test_gateway(adapter)
    ctx = _make_pgw_context(purpose="broken_exporter", source_module="rag_service")
    res = await gw.generate_with_usage(
        TextGenerationRequest(
            context=ctx,
            target=ProviderTargetConfig(provider_id="deepinfra", model_id="meta-llama/Llama-3.3-70B-Instruct-Turbo"),
            messages=[ChatMessage(role="user", content="Must still succeed")],
        )
    )
    assert res.content == "Structured answer with usage metadata"
    mgr.flush()

    # 7B. Broken SDK client (start_observation raises) also fails open
    broken_client = MagicMock()
    broken_client.start_observation.side_effect = RuntimeError("Langfuse down")
    mgr.configure_for_testing(client=broken_client)
    res2 = await gw.generate_text(
        TextGenerationRequest(
            context=ctx,
            target=ProviderTargetConfig(provider_id="deepinfra", model_id="meta-llama/Llama-3.3-70B-Instruct-Turbo"),
            messages=[ChatMessage(role="user", content="Still works")],
        )
    )
    assert "Stub text answer" in res2.content

    # 7C. LANGFUSE_ENABLED=false creates zero spans and preserves exact responses
    mgr.reset()
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    reset_langfuse_config_cache()
    assert get_langfuse_config().is_active is False
    assert mgr.get_client() is None

    res3 = await gw.generate_with_usage(
        TextGenerationRequest(
            context=ctx,
            target=ProviderTargetConfig(provider_id="deepinfra", model_id="meta-llama/Llama-3.3-70B-Instruct-Turbo"),
            messages=[ChatMessage(role="user", content="Disabled check")],
        )
    )
    assert res3.usage.total_tokens == 132


@pytest.mark.asyncio
async def test_instant_pdf_qa_and_gateway_stream_end_to_end_single_generation(monkeypatch):
    """End-to-end Instant PDF stream_turn + UniversalAIGatewayClient.stream_text with zero duplicate generation spans."""
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-qa-gw-e2e")
    mgr = get_langfuse_manager()
    cfg = InstantPDFConfig(
        enable_ephemeral_disk_cache=False,
        privacy=PrivacyPolicyConfig(allow_external_embeddings=True, allow_external_reranking=True),
    )
    ctx_mgr = ContextManager(cfg, temp_store=None)
    proc_mgr = ProcessingManager(ctx_mgr, cfg)
    orch = InstantPDFOrchestrator(cfg, ctx_mgr, processing_manager=proc_mgr)
    adapter = _StubGatewayAdapter(model_used="Qwen/Qwen2.5-72B-Instruct", fallback_used=True)
    gw = _build_test_gateway(adapter)

    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    doc_id = "doc_e2e_phase1"

    from app.modules.instant_pdf.context.lifecycle import EphemeralChunk
    from app.modules.instant_pdf.schemas import DocumentStatus

    doc = await ctx_mgr.create_context(
        doc_id=doc_id,
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
        agent_id=agent_id,
        file_hash="hash_e2e_1",
        filename="salary_slip.pdf",
        file_size_bytes=512,
        page_count=1,
    )
    dim = get_settings().embedding_dimension
    chunk = EphemeralChunk(
        chunk_id="c1",
        doc_id=doc_id,
        filename="salary_slip.pdf",
        page_number=1,
        chunk_index=0,
        content="Net pay is 55000 INR [Page 1].",
        tokens=["net", "pay", "55000", "inr"],
        embedding=[0.1] + [0.0] * (dim - 1),
    )
    await ctx_mgr.update_context(doc_id, status=DocumentStatus.READY, chunks=[chunk], has_embeddings=True)

    with (
        patch("app.modules.instant_pdf.integration.conversation_adapter.get_instant_pdf_orchestrator", return_value=orch),
        patch("app.core.llm.deepinfra_runtime.get_deepinfra_gateway_client", return_value=gw),
    ):
        tokens: list[str] = []
        sources: list = []

        async def _on_tok(t: str) -> None:
            tokens.append(t)

        async def _on_src(s: list) -> None:
            sources.extend(s)

        async def _on_err(e: str) -> None:
            pytest.fail(f"Unexpected on_error: {e}")

        res = await ConversationPDFAdapter.stream_turn(
            query="What is the net pay?",
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            ephemeral_doc_ids=[doc_id],
            chat_history=None,
            on_token=_on_tok,
            on_sources=_on_src,
            on_error=_on_err,
            agent_id=agent_id,
            request_id="req-instant-pdf-e2e-1",
        )

    assert res.error is None
    assert "Hello world!" in res.full_text
    mgr.flush()

    spans = exporter.get_finished_spans()
    names = [s.name for s in spans]
    assert "instant_pdf_question" in names
    assert "llm_answer_generation" in names
    assert "gateway_stream_generation" not in names  # enriched caller span in place, no duplicate!
    assert "gateway_embedding" in names

    gen_spans = [s for s in spans if s.attributes.get("langfuse.observation.type") == "generation"]
    assert len(gen_spans) == 1
    gen = gen_spans[0]
    assert gen.attributes.get("langfuse.observation.completion_start_time") is not None
    assert '"input": 64' in str(gen.attributes.get("langfuse.observation.usage_details"))
    assert "fallback_used" in str(gen.attributes)
    expected_fb = (
        DeepInfraLLMClient.get_instance().model_answer_fallback
        or DeepInfraLLMClient.get_instance().model_answer
    )
    assert expected_fb in str(gen.attributes)


@pytest.mark.asyncio
async def test_gateway_error_and_stream_fallback_recorded_without_swallowing_ai_gateway_error(monkeypatch):
    exporter = _enable_langfuse(monkeypatch, pub_key="pk-lf-stream-err")
    mgr = get_langfuse_manager()

    seen_models: list[str] = []

    async def _stream_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_models.append(body["model"])
        if body["model"] == "meta-llama/Llama-3.3-70B-Instruct-Turbo":
            return httpx.Response(502, json={"error": "bad gateway"})
        sse_lines = (
            'data: {"id":"str-1","model":"Qwen/Qwen2.5-72B-Instruct","choices":[{"index":0,"delta":{"content":"Recovered "}}]}\n\n'
            'data: {"id":"str-1","model":"Qwen/Qwen2.5-72B-Instruct","choices":[{"index":0,"delta":{"content":"stream"},"finish_reason":"stop"}],"usage":{"prompt_tokens":15,"completion_tokens":5,"total_tokens":20}}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")
        return httpx.Response(200, content=sse_lines, headers={"content-type": "text/event-stream"})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(_stream_handler))

    async def _get_http():
        return http_client

    try:
        adapter = DeepInfraProviderAdapter(
            api_key_provider=lambda: "sk-fake-deepinfra-key-for-test",
            base_url_provider=lambda: "https://api.deepinfra.com/v1/openai",
            http_client_getter=_get_http,
        )
        gw = _build_test_gateway(adapter)
        ctx = _make_pgw_context(purpose="stream_fallback", source_module="rag_service")

        with patch("asyncio.sleep", return_value=None):
            events = [
                ev
                async for ev in gw.stream_text(
                    StreamGenerationRequest(
                        context=ctx,
                        target=ProviderTargetConfig(
                            provider_id="deepinfra",
                            model_id="meta-llama/Llama-3.3-70B-Instruct-Turbo",
                            max_retries=0,
                            options=ProviderRequestOptions(fallback_models=("Qwen/Qwen2.5-72B-Instruct",)),
                        ),
                        messages=[ChatMessage(role="user", content="Stream retry test")],
                    )
                )
            ]
        complete_ev = next(e for e in events if e.kind == "complete")
        assert complete_ev.metadata.fallback_used is True
        assert complete_ev.metadata.attempts == 2
        assert complete_ev.metadata.retry_count == 1
        assert complete_ev.metadata.fallback_chain == ("meta-llama/Llama-3.3-70B-Instruct-Turbo", "Qwen/Qwen2.5-72B-Instruct")

        # Also test that unparented ProviderExecutionError raises cleanly and records ERROR span
        from app.core.llm.gateway.exceptions import AIGatewayError

        bad_req = TextGenerationRequest(
            context=ctx,
            target=ProviderTargetConfig(
                provider_id="nonexistent_provider",
                model_id="meta-llama/Llama-3.3-70B-Instruct-Turbo",
            ),
            messages=[ChatMessage(role="user", content="Should fail closed")],
        )
        with pytest.raises(AIGatewayError):
            await gw.generate_text(bad_req)
    finally:
        await http_client.aclose()

    mgr.flush()
    spans = exporter.get_finished_spans()
    assert any(s.name == "gateway_stream_generation_call" for s in spans)

