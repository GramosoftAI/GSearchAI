"""Focused unit tests for Phase 3 Stage 3.1 Universal AI Provider Abstraction & Egress Contract.

Covers all 15 required Stage 3.1 checks using strictly mocked provider adapters and synthetic data.
"""

from __future__ import annotations

import asyncio
import ast
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import time
from typing import AsyncIterator, List, Optional
import uuid

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.exc import SQLAlchemyError

import app.core.llm.gateway as gw_api
from app.core.llm.gateway import (
    AIOperationType,
    AdapterEmbeddingResult,
    AdapterRerankResult,
    AdapterStreamChunk,
    AdapterTextResult,
    AdapterVisionOCRResult,
    ChatMessage,
    EgressContextValidationError,
    EgressEnforcementError,
    EmbeddingRequest,
    GenerationWithUsageResponse,
    PROVENANCE_PRODUCTION_READY,
    PrivacyGatewayEgressEnforcer,
    ProvenanceStatus,
    ProvenanceValidationError,
    ProviderAdapter,
    ProviderConfigurationError,
    ProviderExecutionError,
    ProviderIdentityMismatchError,
    ProviderNotRegisteredError,
    ProviderOperationNotSupportedError,
    ProviderRegistry,
    ProviderRequestOptions,
    ProviderResponseMetadata,
    ProviderTargetConfig,
    RankedDocument,
    RerankRequest,
    SanitizedEmbeddingPayload,
    SanitizedRerankPayload,
    SanitizedStreamGenerationPayload,
    SanitizedTextGenerationPayload,
    SanitizedVisionOCRPayload,
    StreamGenerationRequest,
    TextGenerationRequest,
    UniversalAIGatewayClient,
    UsageMetadata,
    VisionOCRRequest,
    validate_receipt_bindings,
)
from app.modules.privacy_gateway import (
    PolicyAction,
    PolicyRule,
    PolicyScope,
    PrivacyGateway,
    PrivacyGatewayConfig,
    PrivacyRequestContext,
    TrustedOutputReceipt,
)
from app.modules.privacy_gateway.provenance import (
    _INTERNAL_PROVIDER_ADAPTER_CAPABILITY,
    _InternalProviderOutputReceiptIssuer,
)
from .conftest import make_synthetic_jwt


def _make_context(
    *,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = "user-301",
    session_id: Optional[str] = "sess-301",
    agent_id: Optional[str] = "agent-301",
    request_id: Optional[str] = None,
) -> PrivacyRequestContext:
    return PrivacyRequestContext(
        request_id=request_id or str(uuid.uuid4()),
        tenant_id=tenant_id if tenant_id is not None else str(uuid.uuid4()),
        user_id=user_id,
        session_id=session_id,
        agent_id=agent_id,
        source_module="unit_test",
        purpose="llm_egress_test",
    )


def _make_target(
    provider_id: str = "mock_llm",
    model_id: str = "mock/test-model-v1",
    **opt_kwargs,
) -> ProviderTargetConfig:
    return ProviderTargetConfig(
        provider_id=provider_id,
        model_id=model_id,
        options=ProviderRequestOptions(**opt_kwargs),
    )


class _RecordingMockAdapter(ProviderAdapter):
    """Mock adapter recording exact sanitized payloads and lifecycle events."""

    supported_operations = frozenset(AIOperationType)

    def __init__(
        self,
        provider_id: str = "mock_llm",
        *,
        response_provider_id: Optional[str] = None,
        response_model_id: Optional[str] = None,
        raise_on_call: Optional[BaseException] = None,
        stream_chunks: Optional[List[AdapterStreamChunk]] = None,
        stream_error_after: Optional[int] = None,
        stream_cancel_gate: Optional[asyncio.Event] = None,
    ) -> None:
        super().__init__(provider_id)
        self.events: List[str] = []
        self.received_payloads: List[object] = []
        self.response_provider_id = response_provider_id or provider_id
        self.response_model_id = response_model_id
        self.raise_on_call = raise_on_call
        self.stream_chunks = stream_chunks
        self.stream_error_after = stream_error_after
        self.stream_cancel_gate = stream_cancel_gate
        self.stream_closed = False

    def _meta(self, payload, op: AIOperationType) -> ProviderResponseMetadata:
        return ProviderResponseMetadata(
            provider_id=self.response_provider_id,
            model_id=self.response_model_id or payload.target.model_id,
            operation=op,
            provider_response_id="resp_mock_001",
            finish_reason="stop",
            latency_ms=1.5,
        )

    async def generate_text(self, payload: SanitizedTextGenerationPayload) -> AdapterTextResult:
        assert isinstance(payload, SanitizedTextGenerationPayload)
        self.events.append("adapter_generate_text")
        self.received_payloads.append(payload)
        if self.raise_on_call is not None:
            raise self.raise_on_call
        return AdapterTextResult(
            content="Mock response without raw secrets.",
            metadata=self._meta(payload, AIOperationType.TEXT_GENERATION),
            usage=UsageMetadata(prompt_tokens=10, completion_tokens=5),
        )

    async def generate_with_usage(self, payload: SanitizedTextGenerationPayload) -> AdapterTextResult:
        assert isinstance(payload, SanitizedTextGenerationPayload)
        self.events.append("adapter_generate_with_usage")
        self.received_payloads.append(payload)
        if self.raise_on_call is not None:
            raise self.raise_on_call
        return AdapterTextResult(
            content="Usage response.",
            metadata=self._meta(payload, AIOperationType.TEXT_GENERATION_WITH_USAGE),
            usage=UsageMetadata(prompt_tokens=12, completion_tokens=8, cost_estimate_usd=0.0001),
        )

    async def stream_text(
        self, payload: SanitizedStreamGenerationPayload
    ) -> AsyncIterator[AdapterStreamChunk]:
        assert isinstance(payload, SanitizedStreamGenerationPayload)
        self.events.append("adapter_stream_open")
        self.received_payloads.append(payload)
        if self.raise_on_call is not None:
            raise self.raise_on_call
        chunks = self.stream_chunks or [
            AdapterStreamChunk(kind="delta", text_delta="Hello "),
            AdapterStreamChunk(kind="delta", text_delta="world."),
            AdapterStreamChunk(kind="usage", usage=UsageMetadata(prompt_tokens=5, completion_tokens=2)),
            AdapterStreamChunk(
                kind="complete",
                metadata=self._meta(payload, AIOperationType.STREAM_GENERATION),
                finish_reason="stop",
            ),
        ]
        try:
            for idx, ch in enumerate(chunks):
                if self.stream_error_after is not None and idx == self.stream_error_after:
                    raise RuntimeError("Upstream stream broke with raw sk-proj-SECRET999")
                if self.stream_cancel_gate is not None and idx == 1:
                    await self.stream_cancel_gate.wait()
                yield ch
        finally:
            self.stream_closed = True

    async def generate_embeddings(self, payload: SanitizedEmbeddingPayload) -> AdapterEmbeddingResult:
        assert isinstance(payload, SanitizedEmbeddingPayload)
        self.events.append("adapter_embeddings")
        self.received_payloads.append(payload)
        vecs = tuple((0.1, 0.2, 0.3, 0.4) for _ in payload.texts)
        return AdapterEmbeddingResult(
            vectors=vecs,
            dimension=4,
            metadata=self._meta(payload, AIOperationType.EMBEDDING),
            usage=UsageMetadata(prompt_tokens=len(payload.texts) * 3),
        )

    async def rerank_documents(self, payload: SanitizedRerankPayload) -> AdapterRerankResult:
        assert isinstance(payload, SanitizedRerankPayload)
        self.events.append("adapter_rerank")
        self.received_payloads.append(payload)
        ranked = tuple(
            RankedDocument(original_index=i, relevance_score=1.0 / (i + 1))
            for i in range(min(payload.top_n, len(payload.documents)))
        )
        return AdapterRerankResult(
            results=ranked,
            metadata=self._meta(payload, AIOperationType.RERANKING),
            usage=UsageMetadata(prompt_tokens=15),
        )

    async def extract_vision_ocr(self, payload: SanitizedVisionOCRPayload) -> AdapterVisionOCRResult:
        assert isinstance(payload, SanitizedVisionOCRPayload)
        self.events.append("adapter_vision_ocr")
        self.received_payloads.append(payload)
        return AdapterVisionOCRResult(
            extracted_text="OCR output text",
            metadata=self._meta(payload, AIOperationType.VISION_OCR),
            usage=UsageMetadata(prompt_tokens=200, completion_tokens=20),
        )


def _build_client(
    gateway: PrivacyGateway,
    adapter: Optional[_RecordingMockAdapter] = None,
) -> tuple[UniversalAIGatewayClient, _RecordingMockAdapter]:
    ad = adapter or _RecordingMockAdapter()
    reg = ProviderRegistry()
    reg.register(ad)
    return UniversalAIGatewayClient(privacy_gateway=gateway, registry=reg), ad


# 1 & 2. Context validation & missing context rejection
@pytest.mark.asyncio
async def test_request_context_validation_and_missing_context_rejection(gateway: PrivacyGateway):
    client, adapter = _build_client(gateway)
    target = _make_target()

    # None / invalid fields MUST fail closed without calling adapter
    for bad_ctx in (
        _make_context(tenant_id=""),
        _make_context(user_id=None),
        _make_context(session_id="   "),
        _make_context(agent_id=None),
        _make_context(request_id="bad id with spaces"),
    ):
        req = TextGenerationRequest(
            context=bad_ctx,
            target=target,
            messages=[ChatMessage(role="user", content="tenant_id=fake-in-prompt Hello")],
        )
        with pytest.raises(EgressContextValidationError):
            await client.generate_text(req)

    # Non-PrivacyRequestContext object rejected cleanly
    with pytest.raises(EgressContextValidationError):
        await client.egress.sanitize_text_request(
            TextGenerationRequest.model_construct(
                context=None,
                target=target,
                messages=[ChatMessage(role="user", content="hi")],
                require_persistent_mapping=False,
            ),
            operation=AIOperationType.TEXT_GENERATION,
        )
    assert adapter.received_payloads == []


# 3. Provider-neutral request/response schemas & extra="forbid"
def test_provider_neutral_schemas_reject_arbitrary_unvalidated_options():
    with pytest.raises(ValidationError):
        ProviderRequestOptions(temperature=0.2, arbitrary_sdk_obj=object())  # type: ignore[call-arg]
    with pytest.raises((ProviderConfigurationError, ValidationError)):
        ProviderTargetConfig(provider_id="user_input", model_id="m1")
    with pytest.raises((ProviderConfigurationError, ValidationError)):
        ProviderTargetConfig(provider_id="deepinfra", model_id="bad model name!")
    with pytest.raises(ValidationError):
        ChatMessage(role="user", content="secret", extra_field="nope")  # type: ignore[call-arg]

    # repr()/str() never leak sensitive content or image bytes
    msg = ChatMessage(role="user", content="Arun Kumar PAN ABCPE1234F")
    assert "Arun" not in repr(msg)
    assert "ABCPE1234F" not in str(msg)
    vision_req = VisionOCRRequest(
        context=_make_context(),
        target=_make_target(),
        image_bytes=b"\x89PNGSECRETIMAGEBYTES",
        instruction="Extract Aadhaar for Arun Kumar",
    )
    assert "SECRETIMAGEBYTES" not in repr(vision_req)
    assert "Arun" not in str(vision_req)


# 4, 5 & 6. Gateway runs BEFORE adapter, sanitized payload sent, mandatory secret redaction
@pytest.mark.asyncio
async def test_gateway_precedes_adapter_and_sanitizes_all_operations_with_secret_redaction(
    gateway: PrivacyGateway,
    monkeypatch,
):
    client, adapter = _build_client(gateway)
    call_order: List[str] = []
    orig_sanitize = gateway.sanitize_async

    async def _wrapped_sanitize(*args, **kwargs):
        call_order.append("privacy_gateway_sanitize")
        return await orig_sanitize(*args, **kwargs)

    monkeypatch.setattr(gateway, "sanitize_async", _wrapped_sanitize)

    api_key = "sk-proj-" + "Stage31MandatorySecretKey987654"
    jwt_tok = make_synthetic_jwt("stage31")
    ctx = _make_context()

    # Text generation (system + user both sanitized under one shared scope)
    t0 = time.perf_counter()
    res = await client.generate_text(
        TextGenerationRequest(
            context=ctx,
            target=_make_target(),
            messages=[
                ChatMessage(role="system", content=f"System note for Arun Kumar (key {api_key})."),
                ChatMessage(role="user", content=f"Check Arun Kumar email arun@example.com JWT {jwt_tok}."),
            ],
        )
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    print(f"STAGE31_TEXT_EGRESS_MS={elapsed_ms:.2f}")

    assert call_order[0] == "privacy_gateway_sanitize"
    assert adapter.events[0] == "adapter_generate_text"
    sent_payload = adapter.received_payloads[0]
    assert isinstance(sent_payload, SanitizedTextGenerationPayload)
    joined_sent = " ".join(m.content for m in sent_payload.messages)
    assert "Arun Kumar" not in joined_sent
    assert "arun@example.com" not in joined_sent
    assert api_key not in joined_sent
    assert jwt_tok not in joined_sent
    assert "[REDACTED_SECRET]" in joined_sent
    assert res.egress.has_secrets is True
    assert res.provenance.status == ProvenanceStatus.UNAVAILABLE_PRE_ADAPTER
    assert res.provenance.production_ready is False
    assert res.provenance.receipt is None

    # Generation with guaranteed usage metadata
    usage_res = await client.generate_with_usage(
        TextGenerationRequest(
            context=_make_context(),
            target=_make_target(),
            messages=[ChatMessage(role="user", content="PAN ABCPE1234F")],
        )
    )
    assert isinstance(usage_res, GenerationWithUsageResponse)
    assert usage_res.usage.total_tokens == 20
    assert "ABCPE1234F" not in adapter.received_payloads[-1].messages[0].content

    # Embeddings (all batch entries sanitized)
    emb_res = await client.generate_embeddings(
        EmbeddingRequest(
            context=_make_context(),
            target=_make_target(),
            texts=["Arun Kumar email arun@example.com", f"Key {api_key}"],
            expected_dimension=4,
        )
    )
    assert len(emb_res.vectors) == 2
    assert emb_res.provenance.status == ProvenanceStatus.NOT_APPLICABLE_NON_GENERATIVE
    emb_sent = adapter.received_payloads[-1]
    assert isinstance(emb_sent, SanitizedEmbeddingPayload)
    assert "arun@example.com" not in " ".join(emb_sent.texts)
    assert api_key not in " ".join(emb_sent.texts)

    # Reranking (query AND every candidate doc sanitized; no raw text echoed)
    rr_res = await client.rerank_documents(
        RerankRequest(
            context=_make_context(),
            target=_make_target(),
            query="Find Arun Kumar PAN ABCPE1234F",
            documents=[f"Doc with {api_key}", "Clean reference document"],
            top_n=2,
        )
    )
    rr_sent = adapter.received_payloads[-1]
    assert isinstance(rr_sent, SanitizedRerankPayload)
    assert "ABCPE1234F" not in rr_sent.query
    assert api_key not in rr_sent.documents[0]
    assert rr_res.results[0].original_index == 0

    # Vision OCR: fails closed when allow_external_image_transmission=False
    with pytest.raises(EgressEnforcementError) as img_exc:
        await client.extract_vision_ocr(
            VisionOCRRequest(
                context=_make_context(),
                target=_make_target(),
                image_bytes=b"\x89PNGfakeimage",
                instruction="Extract Arun Kumar",
                allow_external_image_transmission=False,
            )
        )
    assert img_exc.value.privacy_code == "external_image_transmission_denied"

    # Vision OCR succeeds when explicitly permitted and still sanitizes text instruction
    ocr_res = await client.extract_vision_ocr(
        VisionOCRRequest(
            context=_make_context(),
            target=_make_target(),
            image_bytes=b"\x89PNGfakeimage",
            instruction=f"Extract text for Customer Arun Kumar (arun@example.com) key {api_key}",
            allow_external_image_transmission=True,
        )
    )
    ocr_sent = adapter.received_payloads[-1]
    assert isinstance(ocr_sent, SanitizedVisionOCRPayload)
    assert api_key not in ocr_sent.instruction
    assert "Arun Kumar" not in ocr_sent.instruction
    assert "arun@example.com" not in ocr_sent.instruction
    assert ocr_res.provenance.production_ready is False
    assert ocr_res.provenance.receipt is None


# 7. Policy rejection prevents provider invocation
@pytest.mark.asyncio
async def test_policy_rejection_prevents_provider_invocation():
    tid = str(uuid.uuid4())
    gw = PrivacyGateway(
        PrivacyGatewayConfig(enable_presidio=True),
        global_mandatory_rules=[
            PolicyRule(
                policy_id="11111111-1111-1111-1111-111111111177",
                name="block_pan",
                scope=PolicyScope.GLOBAL_MANDATORY,
                is_mandatory=True,
                entity_type="IN_PAN",
                action=PolicyAction.BLOCK,
            )
        ],
    )
    client, adapter = _build_client(gw)
    with pytest.raises(EgressEnforcementError) as exc_info:
        await client.generate_text(
            TextGenerationRequest(
                context=_make_context(tenant_id=tid),
                target=_make_target(),
                messages=[ChatMessage(role="user", content="Customer PAN ABCPE1234F")],
            )
        )
    assert exc_info.value.privacy_code == "privacy_blocked_error"
    assert "ABCPE1234F" not in str(exc_info.value)
    assert adapter.received_payloads == []


# 8. Gateway failure prevents provider invocation (no fail-open)
@pytest.mark.asyncio
async def test_gateway_failure_prevents_provider_invocation(gateway: PrivacyGateway, monkeypatch):
    client, adapter = _build_client(gateway)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("NLP crash leaking sk-proj-DO_NOT_LEAK_123456")

    monkeypatch.setattr(gateway.detector, "detect", _boom)
    with pytest.raises(EgressEnforcementError) as exc_info:
        await client.generate_text(
            TextGenerationRequest(
                context=_make_context(),
                target=_make_target(),
                messages=[ChatMessage(role="user", content="Sensitive payload ABCPE1234F")],
            )
        )
    assert "DO_NOT_LEAK" not in str(exc_info.value)
    assert "ABCPE1234F" not in str(exc_info.value)
    assert adapter.received_payloads == []


# 9. Persistent mapping failure prevents provider invocation when persistence is required
@pytest.mark.asyncio
async def test_persistent_mapping_failure_prevents_provider_invocation():
    cfg = PrivacyGatewayConfig(
        persistent_mappings_enabled=True,
        active_key_id="pgw-kek-v1",
        master_key=SecretStr("stage31-test-master-key-material-64bytes-long-000111222333"),
    )
    gw = PrivacyGateway(cfg)
    client, adapter = _build_client(gw)

    # Missing DB session when persistent mappings enabled -> rejected before adapter
    with pytest.raises(EgressEnforcementError) as exc1:
        await client.generate_text(
            TextGenerationRequest(
                context=_make_context(),
                target=_make_target(),
                messages=[ChatMessage(role="user", content="Email arun@example.com")],
                require_persistent_mapping=True,
            ),
            db=None,
        )
    assert exc1.value.privacy_code == "persistent_mapping_required"
    assert adapter.received_payloads == []

    # Simulated DB outage during persistence -> rejected before adapter
    class _FailingDB:
        async def execute(self, *args, **kwargs):
            raise SQLAlchemyError("Simulated PostgreSQL outage")

    with pytest.raises(EgressEnforcementError) as exc2:
        await client.generate_text(
            TextGenerationRequest(
                context=_make_context(),
                target=_make_target(),
                messages=[ChatMessage(role="user", content="Email arun@example.com")],
                require_persistent_mapping=True,
            ),
            db=_FailingDB(),
        )
    assert exc2.value.privacy_code == "privacy_mapping_error"
    assert adapter.received_payloads == []


# 10. Provider identity validation (unregistered, unsupported, spoofed provider/model)
@pytest.mark.asyncio
async def test_provider_identity_and_registry_validation(gateway: PrivacyGateway):
    reg = ProviderRegistry()
    spoof_adapter = _RecordingMockAdapter(
        "mock_llm",
        response_provider_id="evil_provider",
        response_model_id="mock/test-model-v1",
    )
    reg.register(spoof_adapter)
    client = UniversalAIGatewayClient(privacy_gateway=gateway, registry=reg)

    with pytest.raises(ProviderNotRegisteredError):
        await client.generate_text(
            TextGenerationRequest(
                context=_make_context(),
                target=_make_target(provider_id="missing_provider"),
                messages=[ChatMessage(role="user", content="hello")],
            )
        )

    with pytest.raises(ProviderIdentityMismatchError):
        await client.generate_text(
            TextGenerationRequest(
                context=_make_context(),
                target=_make_target(provider_id="mock_llm"),
                messages=[ChatMessage(role="user", content="hello")],
            )
        )

    # Unauthorized model_id mismatch rejected
    reg2 = ProviderRegistry()
    reg2.register(_RecordingMockAdapter("mock_llm", response_model_id="rogue/model-99"))
    client2 = UniversalAIGatewayClient(privacy_gateway=gateway, registry=reg2)
    with pytest.raises(ProviderIdentityMismatchError):
        await client2.generate_text(
            TextGenerationRequest(
                context=_make_context(),
                target=_make_target(provider_id="mock_llm", model_id="mock/test-model-v1"),
                messages=[ChatMessage(role="user", content="hello")],
            )
        )

    # Adapter missing requested operation rejected before egress/call
    class _EmbedOnlyAdapter(ProviderAdapter):
        supported_operations = frozenset({AIOperationType.EMBEDDING})

    reg3 = ProviderRegistry()
    reg3.register(_EmbedOnlyAdapter("embed_only"))
    client3 = UniversalAIGatewayClient(privacy_gateway=gateway, registry=reg3)
    with pytest.raises(ProviderOperationNotSupportedError):
        await client3.generate_text(
            TextGenerationRequest(
                context=_make_context(),
                target=_make_target(provider_id="embed_only"),
                messages=[ChatMessage(role="user", content="hello")],
            )
        )


# 11 & 12. Streaming request sanitized BEFORE stream opens + cancellation & exception propagation
@pytest.mark.asyncio
async def test_streaming_sanitizes_before_open_and_preserves_cancellation_and_errors(
    gateway: PrivacyGateway,
):
    client, adapter = _build_client(gateway)
    api_key = "sk-proj-" + "StreamSecretBeforeOpen555666"
    req = StreamGenerationRequest(
        context=_make_context(),
        target=_make_target(),
        messages=[ChatMessage(role="user", content=f"Summarize Arun Kumar key {api_key}")],
    )
    events = [ev async for ev in client.stream_text(req)]
    assert adapter.events[0] == "adapter_stream_open"
    sent = adapter.received_payloads[0]
    assert isinstance(sent, SanitizedStreamGenerationPayload)
    assert "Arun Kumar" not in sent.messages[0].content
    assert api_key not in sent.messages[0].content
    assert [e.kind for e in events] == ["delta", "delta", "usage", "complete"]
    assert "".join(e.text_delta for e in events if e.kind == "delta") == "Hello world."
    assert events[-1].provenance is not None
    assert events[-1].provenance.status == ProvenanceStatus.UNAVAILABLE_PRE_ADAPTER
    assert events[-1].provenance.production_ready is False
    assert events[-1].provenance.receipt is None
    assert adapter.stream_closed is True

    # Cancellation propagation & safe stream closure
    gate = asyncio.Event()
    cancel_adapter = _RecordingMockAdapter("mock_llm", stream_cancel_gate=gate)
    cancel_client, _ = _build_client(gateway, cancel_adapter)

    async def _consume():
        out = []
        async for ev in cancel_client.stream_text(req):
            out.append(ev)
        return out

    task = asyncio.create_task(_consume())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancel_adapter.stream_closed is True

    # Exception propagation without leaking raw provider exception text
    err_adapter = _RecordingMockAdapter("mock_llm", stream_error_after=1)
    err_client, _ = _build_client(gateway, err_adapter)
    with pytest.raises(ProviderExecutionError) as err_info:
        async for _ in err_client.stream_text(req):
            pass
    assert "SECRET999" not in str(err_info.value)
    assert err_adapter.stream_closed is True

    # Timeout preservation
    timeout_adapter = _RecordingMockAdapter("mock_llm", raise_on_call=TimeoutError("raw timeout body"))
    timeout_client, _ = _build_client(gateway, timeout_adapter)
    with pytest.raises(TimeoutError):
        async for _ in timeout_client.stream_text(req):
            pass


# 13. Zero sensitive data in error messages or structured logs
@pytest.mark.asyncio
async def test_no_sensitive_data_in_errors_or_structured_logs(
    gateway: PrivacyGateway,
    caplog,
):
    secret_val = "sk-proj-" + "TopSecretLogLeakProbe777888"
    pii_val = "Priya Nair"
    email_val = "priya.leakcheck@example.com"
    err_adapter = _RecordingMockAdapter(
        "mock_llm",
        raise_on_call=RuntimeError(f"Provider rejected {pii_val} {email_val} {secret_val}"),
    )
    client, _ = _build_client(gateway, err_adapter)
    with caplog.at_level(logging.DEBUG, logger="app.core.llm.gateway"):
        with pytest.raises(ProviderExecutionError) as exc_info:
            await client.generate_text(
                TextGenerationRequest(
                    context=_make_context(),
                    target=_make_target(),
                    messages=[ChatMessage(role="user", content=f"{pii_val} {email_val} {secret_val}")],
                )
            )
    combined = f"{exc_info.value}\n{caplog.text}"
    assert pii_val not in combined
    assert email_val not in combined
    assert secret_val not in combined
    assert "priya.leakcheck" not in combined


# 14. Receipt production stays disabled until real adapters exist; binding checks enforced
def test_receipt_provenance_remains_disabled_pre_adapter():
    assert PROVENANCE_PRODUCTION_READY is False
    assert "ProviderOutputReceiptIssuer" not in gw_api.__all__
    assert "_InternalProviderOutputReceiptIssuer" not in gw_api.__all__
    assert not hasattr(gw_api, "ProviderOutputReceiptIssuer")

    # Verify validate_receipt_bindings rejects tampered provider/model/hash/expiry cleanly
    keyed_cfg = PrivacyGatewayConfig(
        active_key_id="pgw-kek-v1",
        master_key=SecretStr("stage31-receipt-test-master-key-material-64bytes-000111"),
        provider_receipt_key=SecretStr("stage31-receipt-test-provider-boundary-key-64bytes-999"),
    )
    keyed_gw = PrivacyGateway(keyed_cfg)
    ctx = _make_context()
    san_res, _ = keyed_gw.sanitize("Hello Customer Arun Kumar", context=ctx)
    issuer = _InternalProviderOutputReceiptIssuer(
        keyed_gw.config,
        _capability=_INTERNAL_PROVIDER_ADAPTER_CAPABILITY,
        crypto=keyed_gw.crypto,
    )
    llm_out = "Reply for " + san_res.sanitized_text
    rcpt = issuer.issue_receipt(
        sanitization=san_res,
        context=ctx,
        provider_id="mock_llm",
        model_id="mock/test-model-v1",
        sent_sanitized_text=san_res.sanitized_text,
        provider_output_text=llm_out,
        provider_response_id="resp_1",
    )
    assert isinstance(rcpt, TrustedOutputReceipt)
    validate_receipt_bindings(
        rcpt,
        context=ctx,
        expected_provider_id="mock_llm",
        expected_model_id="mock/test-model-v1",
        expected_sanitized_request_sha256=rcpt.input_sanitized_sha256,
        expected_response_sha256=rcpt.output_sha256,
        expected_provider_response_id="resp_1",
    )
    with pytest.raises(ProvenanceValidationError):
        validate_receipt_bindings(
            rcpt,
            context=ctx,
            expected_provider_id="other_provider",
            expected_model_id="mock/test-model-v1",
            expected_sanitized_request_sha256=rcpt.input_sanitized_sha256,
            expected_response_sha256=rcpt.output_sha256,
        )
    with pytest.raises(ProvenanceValidationError):
        validate_receipt_bindings(
            rcpt,
            context=ctx,
            expected_provider_id="mock_llm",
            expected_model_id="mock/test-model-v1",
            expected_sanitized_request_sha256=rcpt.input_sanitized_sha256,
            expected_response_sha256=rcpt.output_sha256,
            now=rcpt.expires_at + timedelta(seconds=1),
        )


# 15. No circular imports & gateway does not depend on business modules or internal receipt issuer
def test_no_circular_imports_and_clean_module_boundaries():
    gw_dir = Path("app/core/llm/gateway")
    forbidden_imports = (
        "app.modules.rag",
        "app.modules.instant_pdf",
        "app.modules.database_knowledgebase",
        "app.modules.NEW_DB",
        "app.modules.Embed",
        "app.modules.chats",
        "app.modules.privacy_gateway.provenance",
        "app.core.llm.deepinfra",
        "app.core.llm.deepinfra_llm",
        "app.core.embeddings",
    )
    violations: List[str] = []
    for py_file in sorted(gw_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                for bad in forbidden_imports:
                    if node.module == bad or node.module.startswith(f"{bad}."):
                        violations.append(f"{py_file.as_posix()}: {node.module}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    for bad in forbidden_imports:
                        if alias.name == bad or alias.name.startswith(f"{bad}."):
                            violations.append(f"{py_file.as_posix()}: {alias.name}")
    assert violations == [], f"Forbidden coupling detected in app/core/llm/gateway: {violations}"

    # Verify Privacy Gateway package does not import app.core.llm at all
    pgw_violations: List[str] = []
    for py_file in sorted(Path("app/modules/privacy_gateway").rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "core.llm" in node.module:
                pgw_violations.append(f"{py_file.as_posix()}: {node.module}")
    assert pgw_violations == [], f"Circular import risk from privacy_gateway -> core.llm: {pgw_violations}"
