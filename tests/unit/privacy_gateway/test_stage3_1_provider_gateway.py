"""Focused unit tests for Phase 3 Stage 3.1 Universal AI Provider Abstraction & Egress Contract.

Covers all 15 original Stage 3.1 checks plus all 5 Stage 3.1 security review corrections
using strictly mocked provider adapters and synthetic data.
"""

from __future__ import annotations

import asyncio
import ast
from datetime import datetime, timedelta, timezone
import hashlib
import logging
from pathlib import Path
import secrets
import time
from types import MappingProxyType
from typing import Any, AsyncIterator, List, Optional
import uuid

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.exc import SQLAlchemyError

import app.core.llm.gateway as gw_api
from app.core.llm.gateway import (
    ALLOWED_TASK_LABELS,
    AIOperationType,
    AdapterEmbeddingResult,
    AdapterRerankResult,
    AdapterStreamChunk,
    AdapterTextResult,
    AdapterVisionOCRResult,
    ChatMessage,
    EgressAttestation,
    EgressContextValidationError,
    EgressEnforcementError,
    EmbeddingRequest,
    GenerationWithUsageResponse,
    IMAGE_TRANSMISSION_ACTION,
    ImageTransmissionAuthorization,
    ImageTransmissionAuthorizationRequest,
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
    compute_payload_digest,
    thaw_json_value,
    validate_receipt_bindings,
)
from app.core.llm.gateway.image_auth import sign_image_transmission_authorization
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
    purpose: str = "llm_egress_test",
) -> PrivacyRequestContext:
    return PrivacyRequestContext(
        request_id=request_id or str(uuid.uuid4()),
        tenant_id=tenant_id if tenant_id is not None else str(uuid.uuid4()),
        user_id=user_id,
        session_id=session_id,
        agent_id=agent_id,
        source_module="unit_test",
        purpose=purpose,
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


class _StubPolicyImageAuthorizer:
    """Test-only mock standing in for the Privacy Gateway policy/approval layer."""

    def __init__(
        self,
        signing_key: bytes,
        *,
        decision: str = "approved",
        return_none: bool = False,
        raise_exc: Optional[Exception] = None,
        override_fields: Optional[dict[str, Any]] = None,
        sign_with_key: Optional[bytes] = None,
        issued_at_override: Optional[datetime] = None,
        ttl_seconds: int = 60,
    ) -> None:
        self._signing_key = signing_key
        self._decision = decision
        self._return_none = return_none
        self._raise_exc = raise_exc
        self._override_fields = override_fields or {}
        self._sign_with_key = sign_with_key or signing_key
        self._issued_at_override = issued_at_override
        self._ttl_seconds = ttl_seconds
        self.calls: List[ImageTransmissionAuthorizationRequest] = []

    async def authorize_image_transmission(
        self,
        request: ImageTransmissionAuthorizationRequest,
    ) -> Optional[ImageTransmissionAuthorization]:
        self.calls.append(request)
        if self._raise_exc is not None:
            raise self._raise_exc
        if self._return_none:
            return None
        effective_req = request.model_copy(update=self._override_fields) if self._override_fields else request
        return sign_image_transmission_authorization(
            effective_req,
            signing_key=self._sign_with_key,
            decision=self._decision,  # type: ignore[arg-type]
            policy_id="22222222-2222-2222-2222-222222222201",
            policy_version=1,
            ttl_seconds=self._ttl_seconds,
            now=self._issued_at_override,
        )


class _RecordingMockAdapter(ProviderAdapter):
    """Mock adapter implementing subclass `_<op>` hooks behind template-method guards."""

    supported_operations = frozenset(AIOperationType)

    def __init__(
        self,
        provider_id: str = "mock_llm",
        *,
        response_provider_id: Optional[str] = None,
        response_model_id: Optional[str] = None,
        raise_on_call: Optional[BaseException] = None,
        stream_chunks: Optional[List[Any]] = None,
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

    async def _generate_text(self, payload: SanitizedTextGenerationPayload) -> AdapterTextResult:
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

    async def _generate_with_usage(self, payload: SanitizedTextGenerationPayload) -> AdapterTextResult:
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

    async def _stream_text(
        self, payload: SanitizedStreamGenerationPayload
    ) -> AsyncIterator[AdapterStreamChunk]:
        assert isinstance(payload, SanitizedStreamGenerationPayload)
        self.events.append("adapter_stream_open")
        self.received_payloads.append(payload)
        if self.raise_on_call is not None:
            raise self.raise_on_call
        chunks = (
            self.stream_chunks
            if self.stream_chunks is not None
            else [
                AdapterStreamChunk(kind="delta", text_delta="Hello "),
                AdapterStreamChunk(kind="delta", text_delta="world."),
                AdapterStreamChunk(kind="usage", usage=UsageMetadata(prompt_tokens=5, completion_tokens=2)),
                AdapterStreamChunk(
                    kind="complete",
                    metadata=self._meta(payload, AIOperationType.STREAM_GENERATION),
                    finish_reason="stop",
                ),
            ]
        )
        try:
            for idx, ch in enumerate(chunks):
                if self.stream_error_after is not None and idx == self.stream_error_after:
                    raise RuntimeError("Upstream stream broke with raw sk-proj-SECRET999")
                if self.stream_cancel_gate is not None and idx == 1:
                    await self.stream_cancel_gate.wait()
                yield ch
        finally:
            self.stream_closed = True

    async def _generate_embeddings(self, payload: SanitizedEmbeddingPayload) -> AdapterEmbeddingResult:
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

    async def _rerank_documents(self, payload: SanitizedRerankPayload) -> AdapterRerankResult:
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

    async def _extract_vision_ocr(self, payload: SanitizedVisionOCRPayload) -> AdapterVisionOCRResult:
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
    *,
    image_authorizer=None,
    image_auth_key: Optional[bytes] = None,
) -> tuple[UniversalAIGatewayClient, _RecordingMockAdapter]:
    ad = adapter or _RecordingMockAdapter()
    reg = ProviderRegistry()
    reg.register(ad)
    return (
        UniversalAIGatewayClient(
            privacy_gateway=gateway,
            registry=reg,
            image_authorizer=image_authorizer,
            image_auth_key=image_auth_key,
        ),
        ad,
    )


# 1 & 2. Context validation & missing context rejection
@pytest.mark.asyncio
async def test_request_context_validation_and_missing_context_rejection(gateway: PrivacyGateway):
    client, adapter = _build_client(gateway)
    target = _make_target()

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

    msg = ChatMessage(
        role="user",
        content="Arun Kumar PAN ABCPE1234F",
        name="arun@example.com",
        tool_call_id="sk-proj-ToolSecret999",
    )
    assert "Arun" not in repr(msg)
    assert "ABCPE1234F" not in str(msg)
    assert "arun@example.com" not in repr(msg)
    assert "ToolSecret999" not in repr(msg)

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
    img_key = secrets.token_bytes(32)
    authorizer = _StubPolicyImageAuthorizer(img_key)
    client, adapter = _build_client(gateway, image_authorizer=authorizer, image_auth_key=img_key)
    call_order: List[str] = []
    orig_sanitize = gateway.sanitize_async

    async def _wrapped_sanitize(*args, **kwargs):
        call_order.append("privacy_gateway_sanitize")
        return await orig_sanitize(*args, **kwargs)

    monkeypatch.setattr(gateway, "sanitize_async", _wrapped_sanitize)

    api_key = "sk-proj-" + "Stage31MandatorySecretKey987654"
    jwt_tok = make_synthetic_jwt("stage31")
    ctx = _make_context()

    t0 = time.perf_counter()
    res = await client.generate_text(
        TextGenerationRequest(
            context=ctx,
            target=_make_target(task_label="chat"),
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
    assert len(authorizer.calls) == 1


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

    err_adapter = _RecordingMockAdapter("mock_llm", stream_error_after=1)
    err_client, _ = _build_client(gateway, err_adapter)
    with pytest.raises(ProviderExecutionError) as err_info:
        async for _ in err_client.stream_text(req):
            pass
    assert "SECRET999" not in str(err_info.value)
    assert err_adapter.stream_closed is True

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


# 14. Receipt production enabled for verified adapters; binding checks enforced
def test_receipt_provenance_remains_disabled_pre_adapter():
    assert PROVENANCE_PRODUCTION_READY is True
    assert "ProviderOutputReceiptIssuer" not in gw_api.__all__
    assert "_InternalProviderOutputReceiptIssuer" not in gw_api.__all__
    assert not hasattr(gw_api, "ProviderOutputReceiptIssuer")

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
                    if bad == "app.modules.privacy_gateway.provenance" and py_file.name == "egress.py":
                        continue
                    if node.module == bad or node.module.startswith(f"{bad}."):
                        violations.append(f"{py_file.as_posix()}: {node.module}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    for bad in forbidden_imports:
                        if alias.name == bad or alias.name.startswith(f"{bad}."):
                            violations.append(f"{py_file.as_posix()}: {alias.name}")
    assert violations == [], f"Forbidden coupling detected in app/core/llm/gateway: {violations}"

    pgw_violations: List[str] = []
    for py_file in sorted(Path("app/modules/privacy_gateway").rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "core.llm" in node.module:
                pgw_violations.append(f"{py_file.as_posix()}: {node.module}")
    assert pgw_violations == [], f"Circular import risk from privacy_gateway -> core.llm: {pgw_violations}"


# 16. Review Correction #1: Sanitize EVERY provider-bound text field & bind into v2 digest
@pytest.mark.asyncio
async def test_all_provider_bound_text_fields_sanitized_and_in_digest(gateway: PrivacyGateway):
    client, adapter = _build_client(gateway)
    name_email = "name.field@example.com"
    content_pan = "ABCPE1234F"
    tool_secret = "sk-proj-" + "ToolCallSecretToken987654321"
    stop_secret = "sk-proj-" + "StopSequenceSecret123456789"
    stop_email = "stop.field@example.com"
    schema_title_email = "schema.title@example.com"
    schema_desc_secret = "sk-proj-" + "SchemaDescSecret987654321"
    schema_key_email = "prop.key@example.com"
    schema_default_pan = "BWZPK5678L"

    # task_label allowlist rejects arbitrary text, PII, and secrets
    for bad_label in (
        "Extract PAN ABCPE1234F",
        "arun@example.com",
        tool_secret,
        "custom_unlisted_label",
    ):
        with pytest.raises((ProviderConfigurationError, ValidationError)):
            ProviderRequestOptions(task_label=bad_label)

    # Egress also re-validates task_label even if Pydantic validation was bypassed
    bypassed_opts = ProviderRequestOptions.model_construct(
        task_label=tool_secret,
        stop=None,
        json_schema=None,
        fallback_models=(),
    )
    bypassed_target = ProviderTargetConfig.model_construct(
        provider_id="mock_llm",
        model_id="mock/test-model-v1",
        timeout_seconds=60.0,
        max_retries=2,
        options=bypassed_opts,
    )
    with pytest.raises(EgressEnforcementError) as bad_lbl_exc:
        await client.generate_text(
            TextGenerationRequest.model_construct(
                context=_make_context(),
                target=bypassed_target,
                messages=[ChatMessage(role="user", content="hello")],
                require_persistent_mapping=False,
            )
        )
    assert bad_lbl_exc.value.privacy_code == "invalid_task_label"
    assert adapter.received_payloads == []

    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "title": f"Record for {schema_title_email}",
        "description": f"Do not leak {schema_desc_secret}",
        "properties": {
            "status": {"type": "string", "format": "email", "default": schema_default_pan},
            schema_key_email: {"type": "string", "examples": [f"Owner {schema_title_email}"]},
        },
        "required": ["status"],
    }
    ctx = _make_context()
    await client.generate_text(
        TextGenerationRequest(
            context=ctx,
            target=_make_target(
                stop=("END", stop_secret, stop_email),
                response_format_type="json_schema",
                json_schema=schema,
                task_label="extract",
            ),
            messages=[
                ChatMessage(
                    role="tool",
                    content=f"Payload PAN {content_pan}",
                    name=name_email,
                    tool_call_id=tool_secret,
                )
            ],
        )
    )
    sent = adapter.received_payloads[-1]
    assert isinstance(sent, SanitizedTextGenerationPayload)
    assert sent.messages[0].content is not None and content_pan not in sent.messages[0].content
    assert sent.messages[0].name is not None and name_email not in sent.messages[0].name
    assert sent.messages[0].tool_call_id is not None and tool_secret not in sent.messages[0].tool_call_id
    assert "[REDACTED_SECRET]" in sent.messages[0].tool_call_id

    assert sent.target.options.stop is not None
    assert sent.target.options.stop[0] == "END"
    assert stop_secret not in " ".join(sent.target.options.stop)
    assert stop_email not in " ".join(sent.target.options.stop)

    sent_schema = thaw_json_value(sent.target.options.json_schema)
    assert sent_schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert sent_schema["type"] == "object"
    assert sent_schema["properties"]["status"]["type"] == "string"
    assert sent_schema["properties"]["status"]["format"] == "email"
    schema_str = str(sent_schema)
    for forbidden in (schema_title_email, schema_desc_secret, schema_key_email, schema_default_pan):
        assert forbidden not in schema_str
    assert sent.target.options.task_label == "extract"
    assert "extract" in ALLOWED_TASK_LABELS

    # Digest covers complete effective request
    assert compute_payload_digest(sent) == sent.sanitized_request_sha256
    assert sent.egress_attestation.effective_request_sha256 == sent.sanitized_request_sha256

    # Changing options produces a distinct v2 digest
    base_req = TextGenerationRequest(
        context=_make_context(request_id="req-digest-1", tenant_id="t-1"),
        target=_make_target(stop=("A",), task_label="chat"),
        messages=[ChatMessage(role="user", content="hello", name="alice", tool_call_id="call_1")],
    )
    alt_stop_req = TextGenerationRequest(
        context=_make_context(request_id="req-digest-1", tenant_id="t-1"),
        target=_make_target(stop=("B",), task_label="chat"),
        messages=[ChatMessage(role="user", content="hello", name="alice", tool_call_id="call_1")],
    )
    alt_label_req = TextGenerationRequest(
        context=_make_context(request_id="req-digest-1", tenant_id="t-1"),
        target=_make_target(stop=("A",), task_label="summarize"),
        messages=[ChatMessage(role="user", content="hello", name="alice", tool_call_id="call_1")],
    )
    alt_name_req = TextGenerationRequest(
        context=_make_context(request_id="req-digest-1", tenant_id="t-1"),
        target=_make_target(stop=("A",), task_label="chat"),
        messages=[ChatMessage(role="user", content="hello", name="bob", tool_call_id="call_1")],
    )
    d_base = (await client.egress.sanitize_text_request(base_req, operation=AIOperationType.TEXT_GENERATION)).sanitized_request_sha256
    d_stop = (await client.egress.sanitize_text_request(alt_stop_req, operation=AIOperationType.TEXT_GENERATION)).sanitized_request_sha256
    d_label = (await client.egress.sanitize_text_request(alt_label_req, operation=AIOperationType.TEXT_GENERATION)).sanitized_request_sha256
    d_name = (await client.egress.sanitize_text_request(alt_name_req, operation=AIOperationType.TEXT_GENERATION)).sanitized_request_sha256
    assert len({d_base, d_stop, d_label, d_name}) == 4


# 17. Review Correction #2: Caller boolean CANNOT bypass policy-bound image authorization
@pytest.mark.asyncio
async def test_image_transmission_requires_policy_authorization(gateway: PrivacyGateway):
    img_bytes = b"\x89PNGsynthetic-image-payload"
    img_sha = hashlib.sha256(img_bytes).hexdigest()
    key = secrets.token_bytes(32)

    def _req(ctx=None, target=None, image=img_bytes):
        return VisionOCRRequest(
            context=ctx or _make_context(),
            target=target or _make_target(),
            image_bytes=image,
            instruction="Extract text for arun@example.com",
            allow_external_image_transmission=True,
        )

    # Default client has NO image_authorizer -> default-deny even when caller sets True
    default_client, default_adapter = _build_client(gateway)
    with pytest.raises(EgressEnforcementError) as no_auth_exc:
        await default_client.extract_vision_ocr(_req())
    assert no_auth_exc.value.privacy_code == "external_image_policy_authorizer_missing"
    assert default_adapter.received_payloads == []

    # Authorizer set without >=32-byte key fails closed
    with pytest.raises(EgressEnforcementError) as no_key_exc:
        _build_client(gateway, image_authorizer=_StubPolicyImageAuthorizer(key), image_auth_key=b"short")
    assert no_key_exc.value.privacy_code == "external_image_policy_key_missing"

    # Authorizer returns None / denied / raises / wrong key / expired -> all rejected
    for label, authorizer, expected_code in (
        ("none", _StubPolicyImageAuthorizer(key, return_none=True), "external_image_transmission_denied"),
        ("denied", _StubPolicyImageAuthorizer(key, decision="denied"), "external_image_transmission_denied"),
        ("raises", _StubPolicyImageAuthorizer(key, raise_exc=RuntimeError("policy down")), "external_image_policy_error"),
        ("forged_key", _StubPolicyImageAuthorizer(key, sign_with_key=secrets.token_bytes(32)), "external_image_policy_signature_invalid"),
        (
            "expired",
            _StubPolicyImageAuthorizer(
                key,
                issued_at_override=datetime.now(timezone.utc) - timedelta(seconds=120),
                ttl_seconds=60,
            ),
            "external_image_policy_expired",
        ),
    ):
        c, ad = _build_client(gateway, image_authorizer=authorizer, image_auth_key=key)
        with pytest.raises(EgressEnforcementError) as exc_info:
            await c.extract_vision_ocr(_req())
        assert exc_info.value.privacy_code == expected_code, f"case={label}"
        assert ad.received_payloads == []

    # Every single binding mismatch must fail closed
    for field_name, bad_val in (
        ("tenant_id", "wrong-tenant"),
        ("user_id", "wrong-user"),
        ("session_id", "wrong-session"),
        ("agent_id", "wrong-agent"),
        ("request_id", "wrong-request"),
        ("provider_id", "other_provider"),
        ("model_id", "other/model-v2"),
        ("operation", "text_generation"),
        ("purpose", "other_purpose"),
        ("source_module", "other_module"),
        ("mime_type", "image/png"),
        ("image_sha256", "0" * 64),
        ("image_size_bytes", len(img_bytes) + 1),
    ):
        mismatch_auth = _StubPolicyImageAuthorizer(key, override_fields={field_name: bad_val})
        c, ad = _build_client(gateway, image_authorizer=mismatch_auth, image_auth_key=key)
        with pytest.raises(EgressEnforcementError) as exc_info:
            await c.extract_vision_ocr(_req())
        assert exc_info.value.privacy_code == "external_image_policy_mismatch", f"field={field_name}"
        assert ad.received_payloads == []

    # Tampering with newly bound fields on an otherwise validly signed decision fails signature check
    sample_auth_req = ImageTransmissionAuthorizationRequest(
        tenant_id="t-1",
        user_id="u-1",
        session_id="s-1",
        agent_id="a-1",
        request_id="r-1",
        provider_id="mock_llm",
        model_id="mock/test-model-v1",
        operation=AIOperationType.VISION_OCR.value,
        purpose="llm_egress_test",
        source_module="unit_test",
        action=IMAGE_TRANSMISSION_ACTION,
        mime_type="image/jpeg",
        image_sha256=img_sha,
        image_size_bytes=len(img_bytes),
    )
    signed_ok = sign_image_transmission_authorization(sample_auth_req, signing_key=key)
    assert signed_ok.source_module == "unit_test"
    assert signed_ok.mime_type == "image/jpeg"
    assert signed_ok.image_size_bytes == len(img_bytes)
    from app.core.llm.gateway.image_auth import verify_image_transmission_authorization

    for field_name, tampered_val in (
        ("source_module", "tampered_module"),
        ("mime_type", "image/png"),
        ("image_size_bytes", len(img_bytes) + 10),
    ):
        tampered_decision = signed_ok.model_copy(update={field_name: tampered_val})
        tampered_expected = sample_auth_req.model_copy(update={field_name: tampered_val})
        with pytest.raises(EgressEnforcementError) as sig_exc:
            verify_image_transmission_authorization(
                tampered_decision,
                expected=tampered_expected,
                verification_key=key,
            )
        assert sig_exc.value.privacy_code == "external_image_policy_signature_invalid", f"field={field_name}"

    # Valid policy-layer decision succeeds and binds image_sha256 + authorization_id
    ok_auth = _StubPolicyImageAuthorizer(key)
    ok_client, ok_adapter = _build_client(gateway, image_authorizer=ok_auth, image_auth_key=key)
    await ok_client.extract_vision_ocr(_req())
    sent = ok_adapter.received_payloads[-1]
    assert isinstance(sent, SanitizedVisionOCRPayload)
    assert sent.image_sha256 == img_sha
    assert sent.image_authorization_id
    assert "arun@example.com" not in sent.instruction
    assert ok_auth.calls[0].action == IMAGE_TRANSMISSION_ACTION


# 18. Review Correction #3: Prevent forged, modified, replayed, and direct adapter dispatch
@pytest.mark.asyncio
async def test_forged_modified_and_direct_adapter_dispatch_rejected(gateway: PrivacyGateway):
    # Public registry resolve & signing helpers removed / unexported
    reg = ProviderRegistry()
    assert not hasattr(reg, "resolve")
    assert not hasattr(gw_api, "sign_image_transmission_authorization")
    assert not hasattr(gw_api, "_GATEWAY_DISPATCH_CAPABILITY")
    assert "_GATEWAY_DISPATCH_CAPABILITY" not in gw_api.__all__
    assert "sign_image_transmission_authorization" not in gw_api.__all__

    adapter = _RecordingMockAdapter()
    reg.register(adapter)

    with pytest.raises(EgressEnforcementError) as resolve_exc:
        reg._resolve_for_gateway("mock_llm", AIOperationType.TEXT_GENERATION)
    assert resolve_exc.value.privacy_code == "direct_registry_resolve_denied"

    # Unbound adapter rejects direct dispatch
    ctx = _make_context()
    other_gw_enforcer = PrivacyGatewayEgressEnforcer(gateway)
    legit_from_other = await other_gw_enforcer.sanitize_text_request(
        TextGenerationRequest(
            context=ctx,
            target=_make_target(),
            messages=[ChatMessage(role="user", content="hello")],
        ),
        operation=AIOperationType.TEXT_GENERATION,
    )
    with pytest.raises(EgressEnforcementError) as unbound_exc:
        await adapter.generate_text(legit_from_other)
    assert unbound_exc.value.privacy_code == "adapter_not_bound_to_gateway"
    assert adapter.received_payloads == []

    # Bind adapter to client; registry attribute is not exposed publicly
    client = UniversalAIGatewayClient(privacy_gateway=gateway, registry=reg)
    assert not hasattr(client, "registry")

    # Cannot replace adapter after binding or bind registry to a second gateway
    with pytest.raises(ProviderConfigurationError):
        reg.register(_RecordingMockAdapter("mock_llm"), replace=True)
    with pytest.raises(ProviderConfigurationError):
        UniversalAIGatewayClient(privacy_gateway=gateway, registry=reg)

    # Payload minted by another gateway instance rejected
    with pytest.raises(EgressEnforcementError) as cross_gw_exc:
        await adapter.generate_text(legit_from_other)
    assert cross_gw_exc.value.privacy_code == "invalid_egress_attestation"

    # Manually constructed sanitized payload with forged attestation rejected
    forged_att = EgressAttestation(
        gateway_instance_id=client.egress.instance_id,
        attestation_id=str(uuid.uuid4()),
        request_id=ctx.request_id,
        operation=AIOperationType.TEXT_GENERATION,
        provider_id="mock_llm",
        model_id="mock/test-model-v1",
        effective_request_sha256="a" * 64,
        issued_at=datetime.now(timezone.utc),
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
        signature="f" * 64,
    )
    forged_payload = SanitizedTextGenerationPayload(
        request_id=ctx.request_id,
        tenant_id=str(ctx.tenant_id),
        user_id=str(ctx.user_id),
        session_id=str(ctx.session_id),
        agent_id=str(ctx.agent_id),
        source_module="unit_test",
        purpose="bypass",
        operation=AIOperationType.TEXT_GENERATION,
        target=_make_target(),
        sanitized_request_sha256="a" * 64,
        egress_summary=legit_from_other.egress_summary,
        egress_attestation=forged_att,
        messages=(ChatMessage(role="user", content="raw sk-proj-FORGED123456"),),
    )
    with pytest.raises(EgressEnforcementError) as forged_exc:
        await adapter.generate_text(forged_payload)
    assert forged_exc.value.privacy_code in ("egress_digest_mismatch", "invalid_egress_attestation")

    # Missing attestation via model_construct rejected
    no_att_payload = SanitizedTextGenerationPayload.model_construct(
        **{**forged_payload.model_dump(), "egress_attestation": None}
    )
    with pytest.raises(EgressEnforcementError) as missing_att_exc:
        await adapter.generate_text(no_att_payload)
    assert missing_att_exc.value.privacy_code == "missing_egress_attestation"

    # Direct dispatch using legitimately minted payload OUTSIDE active gateway call rejected
    legit_same_gw = await client.egress.sanitize_text_request(
        TextGenerationRequest(
            context=ctx,
            target=_make_target(),
            messages=[ChatMessage(role="user", content="hello")],
        ),
        operation=AIOperationType.TEXT_GENERATION,
    )
    with pytest.raises(EgressEnforcementError) as direct_exc:
        await adapter.generate_text(legit_same_gw)
    assert direct_exc.value.privacy_code == "direct_adapter_dispatch_denied"

    # Modified payload rejected even inside _authorize_dispatch
    tampered_copy = legit_same_gw.model_copy(
        update={"messages": (ChatMessage(role="user", content="TAMPERED"),)}
    )
    with pytest.raises(EgressEnforcementError) as tampered_exc:
        with client.egress._authorize_dispatch(tampered_copy):
            await adapter.generate_text(tampered_copy)
    assert tampered_exc.value.privacy_code == "egress_digest_mismatch"

    # Legitimate gateway call succeeds, then replaying captured payload directly is rejected
    await client.generate_text(
        TextGenerationRequest(
            context=_make_context(),
            target=_make_target(),
            messages=[ChatMessage(role="user", content="Legitimate request")],
        )
    )
    assert len(adapter.received_payloads) == 1
    captured = adapter.received_payloads[0]
    with pytest.raises(EgressEnforcementError) as replay_exc:
        await adapter.generate_text(captured)
    assert replay_exc.value.privacy_code == "direct_adapter_dispatch_denied"


# 19. Review Correction #4: Deep immutability and digest integrity
@pytest.mark.asyncio
async def test_deep_immutability_and_digest_integrity(gateway: PrivacyGateway):
    raw_stop = ["END"]
    raw_schema: dict[str, Any] = {
        "type": "object",
        "properties": {"note": {"type": "string", "description": "initial"}},
        "required": ["note"],
    }
    opts = ProviderRequestOptions(
        stop=raw_stop,  # type: ignore[arg-type]
        response_format_type="json_schema",
        json_schema=raw_schema,
    )
    assert isinstance(opts.json_schema, MappingProxyType)
    assert isinstance(opts.json_schema["properties"], MappingProxyType)
    assert isinstance(opts.json_schema["required"], tuple)
    assert isinstance(opts.stop, tuple)

    # JSON serialization of frozen MappingProxyType works via field_serializer
    assert '"initial"' in opts.model_dump_json()

    # Mutating original caller containers has ZERO effect on options
    raw_stop.append("EVIL_STOP")
    raw_schema["properties"]["note"]["description"] = "MUTATED_CALLER"
    raw_schema["required"].append("injected")
    assert opts.stop == ("END",)
    assert opts.json_schema["properties"]["note"]["description"] == "initial"
    assert opts.json_schema["required"] == ("note",)

    # Direct nested mutation on frozen json_schema raises TypeError
    with pytest.raises(TypeError):
        opts.json_schema["type"] = "array"  # type: ignore[index]
    with pytest.raises(TypeError):
        opts.json_schema["properties"]["note"]["description"] = "HACKED"  # type: ignore[index]

    # Reject non-JSON objects, non-string keys, and NaN/Infinity
    with pytest.raises(ValidationError):
        ProviderRequestOptions(json_schema={"bad": object()})
    with pytest.raises(ValidationError):
        ProviderRequestOptions(json_schema={1: "non-string-key"})  # type: ignore[dict-item]
    with pytest.raises(ValidationError):
        ProviderRequestOptions(json_schema={"bad": float("nan")})
    with pytest.raises(ValidationError):
        ProviderRequestOptions(temperature=float("inf"))

    client, adapter = _build_client(gateway)
    await client.generate_text(
        TextGenerationRequest(
            context=_make_context(),
            target=ProviderTargetConfig(provider_id="mock_llm", model_id="mock/test-model-v1", options=opts),
            messages=[ChatMessage(role="user", content="hello")],
        )
    )
    sent = adapter.received_payloads[0]
    assert isinstance(sent, SanitizedTextGenerationPayload)
    assert isinstance(sent.target.options.json_schema, MappingProxyType)
    # Mutating thawed copy does not affect frozen payload or digest
    thawed = thaw_json_value(sent.target.options.json_schema)
    thawed["properties"]["note"]["description"] = "THAWED_MUTATION"
    assert sent.target.options.json_schema["properties"]["note"]["description"] == "initial"
    assert compute_payload_digest(sent) == sent.sanitized_request_sha256

    # Force-swapping nested json_schema via object.__setattr__ breaks digest check on dispatch
    sanitized = await client.egress.sanitize_text_request(
        TextGenerationRequest(
            context=_make_context(),
            target=ProviderTargetConfig(provider_id="mock_llm", model_id="mock/test-model-v1", options=opts),
            messages=[ChatMessage(role="user", content="hello")],
        ),
        operation=AIOperationType.TEXT_GENERATION,
    )
    object.__setattr__(
        sanitized.target.options,
        "json_schema",
        MappingProxyType({"type": "object", "tampered": True}),
    )
    with pytest.raises(EgressEnforcementError) as mut_exc:
        with client.egress._authorize_dispatch(sanitized):
            await adapter.generate_text(sanitized)
    assert mut_exc.value.privacy_code == "egress_digest_mismatch"


# 20. Review Correction #5: Strict streaming completion state machine
@pytest.mark.asyncio
async def test_streaming_strict_completion_validation(gateway: PrivacyGateway):
    req = StreamGenerationRequest(
        context=_make_context(),
        target=_make_target(),
        messages=[ChatMessage(role="user", content="Stream check")],
    )
    meta = ProviderResponseMetadata(
        provider_id="mock_llm",
        model_id="mock/test-model-v1",
        operation=AIOperationType.STREAM_GENERATION,
        provider_response_id="resp_stream_1",
        finish_reason="stop",
        latency_ms=1.0,
    )
    usage = UsageMetadata(prompt_tokens=3, completion_tokens=4)

    bad_cases: list[tuple[str, list[Any]]] = [
        ("empty_eof", []),
        ("premature_eof", [AdapterStreamChunk(kind="delta", text_delta="partial")]),
        (
            "duplicate_complete",
            [
                AdapterStreamChunk(kind="delta", text_delta="ok"),
                AdapterStreamChunk(kind="complete", metadata=meta, finish_reason="stop"),
                AdapterStreamChunk(kind="complete", metadata=meta, finish_reason="stop"),
            ],
        ),
        (
            "trailing_delta_after_complete",
            [
                AdapterStreamChunk(kind="delta", text_delta="ok"),
                AdapterStreamChunk(kind="complete", metadata=meta, finish_reason="stop"),
                AdapterStreamChunk(kind="delta", text_delta="trailing"),
            ],
        ),
        (
            "delta_after_usage",
            [
                AdapterStreamChunk(kind="usage", usage=usage),
                AdapterStreamChunk(kind="delta", text_delta="late"),
                AdapterStreamChunk(kind="complete", metadata=meta, finish_reason="stop"),
            ],
        ),
        (
            "delta_with_usage",
            [AdapterStreamChunk(kind="delta", text_delta="x", usage=usage)],
        ),
        (
            "delta_with_finish_reason",
            [AdapterStreamChunk(kind="delta", text_delta="x", finish_reason="stop")],
        ),
        (
            "usage_missing_payload",
            [AdapterStreamChunk(kind="usage")],
        ),
        (
            "complete_missing_metadata",
            [AdapterStreamChunk(kind="complete", finish_reason="stop")],
        ),
        (
            "complete_missing_finish_reason",
            [AdapterStreamChunk(kind="complete", metadata=meta)],
        ),
        (
            "complete_unsafe_finish_reason",
            [AdapterStreamChunk(kind="complete", metadata=meta, finish_reason="stop with spaces")],
        ),
        (
            "complete_with_text_delta",
            [AdapterStreamChunk(kind="complete", text_delta="oops", metadata=meta, finish_reason="stop")],
        ),
        (
            "duplicate_usage",
            [
                AdapterStreamChunk(kind="delta", text_delta="ok"),
                AdapterStreamChunk(kind="usage", usage=usage),
                AdapterStreamChunk(kind="usage", usage=usage),
                AdapterStreamChunk(kind="complete", metadata=meta, finish_reason="stop"),
            ],
        ),
        (
            "usage_duplicated_on_complete",
            [
                AdapterStreamChunk(kind="delta", text_delta="ok"),
                AdapterStreamChunk(kind="usage", usage=usage),
                AdapterStreamChunk(kind="complete", usage=usage, metadata=meta, finish_reason="stop"),
            ],
        ),
        (
            "malformed_chunk_type",
            ["not-a-chunk"],
        ),
    ]

    for case_name, chunks in bad_cases:
        ad = _RecordingMockAdapter("mock_llm", stream_chunks=chunks)
        c, _ = _build_client(gateway, ad)
        with pytest.raises(ProviderExecutionError, match="."):
            async for _ in c.stream_text(req):
                pass
        assert ad.stream_closed is True, f"inner stream not closed for case={case_name}"

    # Valid stream with ZERO usage events succeeds cleanly
    ad_zero_usage = _RecordingMockAdapter(
        "mock_llm",
        stream_chunks=[
            AdapterStreamChunk(kind="delta", text_delta="no "),
            AdapterStreamChunk(kind="delta", text_delta="usage"),
            AdapterStreamChunk(kind="complete", metadata=meta, finish_reason="stop"),
        ],
    )
    c_zero, _ = _build_client(gateway, ad_zero_usage)
    zero_events = [ev async for ev in c_zero.stream_text(req)]
    assert [e.kind for e in zero_events] == ["delta", "delta", "complete"]
    assert zero_events[-1].usage is None
    assert ad_zero_usage.stream_closed is True

    # Valid stream with usage supplied ONLY on complete succeeds cleanly
    ad_complete_usage = _RecordingMockAdapter(
        "mock_llm",
        stream_chunks=[
            AdapterStreamChunk(kind="delta", text_delta="done"),
            AdapterStreamChunk(kind="complete", usage=usage, metadata=meta, finish_reason="stop"),
        ],
    )
    c_comp, _ = _build_client(gateway, ad_complete_usage)
    comp_events = [ev async for ev in c_comp.stream_text(req)]
    assert [e.kind for e in comp_events] == ["delta", "complete"]
    assert comp_events[-1].usage == usage
    assert ad_complete_usage.stream_closed is True

    # Early consumer break closes underlying iterator cleanly without raising
    ad_early = _RecordingMockAdapter(
        "mock_llm",
        stream_chunks=[
            AdapterStreamChunk(kind="delta", text_delta="one"),
            AdapterStreamChunk(kind="delta", text_delta="two"),
            AdapterStreamChunk(kind="complete", metadata=meta, finish_reason="stop"),
        ],
    )
    c_early, _ = _build_client(gateway, ad_early)
    gen = c_early.stream_text(req)
    first = await gen.__anext__()
    assert first.kind == "delta"
    await gen.aclose()
    assert ad_early.stream_closed is True
