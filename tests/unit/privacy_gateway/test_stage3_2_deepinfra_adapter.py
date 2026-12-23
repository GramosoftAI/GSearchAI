"""Comprehensive unit tests for Phase 3.2 — DeepInfra Provider Integration.

Covers all required checks (Sections A–G, items 1–67), transport boundary instrumentation,
logging hygiene, tenant-scoped embedding cache isolation, legacy client fail-closed behavior,
remaining direct transport inspection, and mocked-provider gateway overhead benchmarks.

All network I/O is mocked via `httpx.MockTransport` — zero real API keys or external calls.
"""

from __future__ import annotations

import asyncio
import ast
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import secrets
import statistics
import time
from typing import Any, Callable, List, Optional
import uuid

import httpx
import pytest

from app.core import embeddings as embeddings_mod
from app.core.llm import deepinfra as deepinfra_embed_mod
from app.core.llm import deepinfra_llm as deepinfra_llm_mod
from app.core.llm.deepinfra import DeepInfraEmbedder, DeepInfraEmbeddingClient
from app.core.llm.deepinfra_adapter import DEEPINFRA_PROVIDER_ID, DeepInfraProviderAdapter
from app.core.llm.deepinfra_llm import (
    DeepInfraLLMClient,
    LLMAuthOrBillingError,
    LLMRequestError,
)
from app.core.llm.deepinfra_runtime import (
    build_deepinfra_gateway_client,
    privacy_request_context,
    resolve_privacy_context,
)
from app.core.llm.gateway import (
    AIOperationType,
    ChatMessage,
    EgressAttestation,
    EgressContextValidationError,
    EgressEnforcementError,
    EmbeddingRequest,
    IMAGE_TRANSMISSION_ACTION,
    ImageTransmissionAuthorization,
    ImageTransmissionAuthorizationRequest,
    PROVENANCE_PRODUCTION_READY,
    PrivacyGatewayEgressEnforcer,
    ProviderConfigurationError,
    ProviderExecutionError,
    ProviderNotRegisteredError,
    ProviderOperationNotSupportedError,
    ProviderRegistry,
    ProviderRequestOptions,
    ProviderTargetConfig,
    RerankRequest,
    SanitizedTextGenerationPayload,
    StreamGenerationRequest,
    TextGenerationRequest,
    UniversalAIGatewayClient,
    VisionOCRRequest,
)
from app.core.llm.gateway.image_auth import sign_image_transmission_authorization
from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig, PrivacyRequestContext

MOCK_BASE_URL = "https://mock.deepinfra.local/v1/openai"
MOCK_API_KEY = "di-synth-test-key-NEVER-LOG-000111"
SYNTH_API_SECRET = "sk-proj-" + "DeepInfraStage32Secret987654321"


def _make_ctx(
    *,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = "user-320",
    session_id: Optional[str] = "sess-320",
    agent_id: Optional[str] = "agent-320",
    request_id: Optional[str] = None,
    purpose: str = "deepinfra_test",
    source_module: str = "stage32_test",
) -> PrivacyRequestContext:
    return PrivacyRequestContext(
        request_id=request_id or str(uuid.uuid4()),
        tenant_id=tenant_id if tenant_id is not None else str(uuid.uuid4()),
        user_id=user_id,
        session_id=session_id,
        agent_id=agent_id,
        source_module=source_module,
        purpose=purpose,
    )


class _RecordingStream(httpx.AsyncByteStream):
    """SSE async stream tracking exact open/close lifecycle and supporting cancel/error/EOF."""

    def __init__(
        self,
        lines: List[str],
        *,
        cancel_gate: Optional[asyncio.Event] = None,
        error_after: Optional[int] = None,
        timeout_after: Optional[int] = None,
    ) -> None:
        self._lines = lines
        self._cancel_gate = cancel_gate
        self._error_after = error_after
        self._timeout_after = timeout_after
        self.closed = False

    async def __aiter__(self):
        for idx, line in enumerate(self._lines):
            if self._error_after is not None and idx == self._error_after:
                raise httpx.ReadError("Upstream stream broke sk-proj-STREAMLEAK999")
            if self._timeout_after is not None and idx == self._timeout_after:
                raise httpx.ReadTimeout("Stream read timeout")
            if self._cancel_gate is not None and idx == 1:
                await self._cancel_gate.wait()
            yield (line + "\n").encode("utf-8")

    async def aclose(self) -> None:
        self.closed = True


class _DeepInfraTransportRecorder:
    """Instrumented mock DeepInfra HTTP transport capturing every outbound request."""

    def __init__(
        self,
        handler: Optional[Callable[[httpx.Request, dict[str, Any]], httpx.Response]] = None,
    ) -> None:
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.events: list[str] = []
        self.streams: list[_RecordingStream] = []
        self._handler = handler
        self._http_client = httpx.AsyncClient(transport=httpx.MockTransport(self._dispatch))

    async def _dispatch(self, request: httpx.Request) -> httpx.Response:
        body_bytes = await request.aread()
        parsed_body = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
        self.requests.append((str(request.url), dict(request.headers), parsed_body))
        self.events.append("provider_transport_called")

        if self._handler is not None:
            return self._handler(request, parsed_body)

        url = str(request.url)
        if url.endswith("/chat/completions"):
            if parsed_body.get("stream"):
                stream = _RecordingStream(
                    [
                        f'data: {json.dumps({"id": "cmpl-s1", "model": parsed_body["model"], "choices": [{"delta": {"content": "Hello "}, "finish_reason": None}]})}',
                        f'data: {json.dumps({"id": "cmpl-s1", "model": parsed_body["model"], "choices": [{"delta": {"content": "world."}, "finish_reason": "stop"}]})}',
                        f'data: {json.dumps({"id": "cmpl-s1", "model": parsed_body["model"], "choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}})}',
                        "data: [DONE]",
                    ]
                )
                self.streams.append(stream)
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)
            return httpx.Response(
                200,
                json={
                    "id": "cmpl-1",
                    "model": parsed_body["model"],
                    "choices": [{"message": {"content": "Safe mock reply."}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
                },
            )
        if url.endswith("/embeddings"):
            inp = parsed_body["input"]
            items = [inp] if isinstance(inp, str) else list(inp)
            return httpx.Response(
                200,
                json={
                    "model": parsed_body["model"],
                    "data": [
                        {"index": i, "embedding": [float(i) + 0.1, float(i) + 0.2, 0.3, 0.4]}
                        for i in range(len(items))
                    ],
                    "usage": {"prompt_tokens": len(items) * 5},
                },
            )
        if "/inference/" in url:
            docs = parsed_body.get("documents", [])
            scores = [float(idx + 1) * 0.25 for idx in range(len(docs))]
            return httpx.Response(
                200,
                json={
                    "scores": scores,
                    "input_tokens": 18,
                    # Intentionally echo raw document text to prove gateway contract drops it
                    "documents": docs,
                },
            )
        return httpx.Response(404, json={"error": "unexpected_url"})

    async def get_client(self) -> httpx.AsyncClient:
        return self._http_client

    def get_embed_client(self, _timeout: float) -> httpx.AsyncClient:
        return self._http_client

    async def aclose(self) -> None:
        await self._http_client.aclose()


class _StubImageAuthorizer:
    def __init__(
        self,
        signing_key: bytes,
        *,
        decision: str = "approved",
        return_none: bool = False,
        override_fields: Optional[dict[str, Any]] = None,
        sign_with_key: Optional[bytes] = None,
        issued_at_override: Optional[datetime] = None,
    ) -> None:
        self._key = signing_key
        self._decision = decision
        self._return_none = return_none
        self._override = override_fields or {}
        self._sign_key = sign_with_key or signing_key
        self._issued_at = issued_at_override

    async def authorize_image_transmission(
        self,
        request: ImageTransmissionAuthorizationRequest,
    ) -> Optional[ImageTransmissionAuthorization]:
        if self._return_none:
            return None
        eff = request.model_copy(update=self._override) if self._override else request
        return sign_image_transmission_authorization(
            eff,
            signing_key=self._sign_key,
            decision=self._decision,  # type: ignore[arg-type]
            policy_id="33333333-3333-3333-3333-333333333301",
            policy_version=1,
            ttl_seconds=60,
            now=self._issued_at,
        )


def _make_gw(
    gateway: PrivacyGateway,
    recorder: _DeepInfraTransportRecorder,
    *,
    api_key: str = MOCK_API_KEY,
    base_url: str = MOCK_BASE_URL,
    image_authorizer=None,
    image_auth_key: Optional[bytes] = None,
) -> UniversalAIGatewayClient:
    return build_deepinfra_gateway_client(
        privacy_gateway=gateway,
        api_key_provider=lambda: api_key,
        base_url_provider=lambda: base_url,
        http_client_getter=recorder.get_client,
        embedding_http_client_getter=recorder.get_embed_client,
        llm_concurrency=8,
        embedding_concurrency=8,
        image_authorizer=image_authorizer,
        image_auth_key=image_auth_key,
    )


def _make_llm_client(gw_client: UniversalAIGatewayClient) -> DeepInfraLLMClient:
    client = DeepInfraLLMClient(gateway_client=gw_client)
    client.model_answer = "mock/answer-model"
    client.model_answer_fallback = "mock/answer-fallback"
    client.model_extraction = "mock/extract-model"
    client.model_reranker = "mock/rerank-model"
    client.model_vision = "mock/vision-model"
    return client


def _make_embed_client(gw_client: UniversalAIGatewayClient) -> DeepInfraEmbeddingClient:
    client = DeepInfraEmbeddingClient(gateway_client=gw_client)
    client.model = "mock/embed-model"
    client.expected_dimension = 4
    return client


# =========================================================================
# A. ADAPTER REGISTRATION, VALIDATION & ATTESTATION TESTS (Items 1–8)
# =========================================================================


@pytest.mark.asyncio
async def test_section_a_adapter_registration_and_attestation_guards(gateway: PrivacyGateway):
    rec = _DeepInfraTransportRecorder()
    try:
        adapter = DeepInfraProviderAdapter(
            api_key_provider=lambda: MOCK_API_KEY,
            base_url_provider=lambda: MOCK_BASE_URL,
            http_client_getter=rec.get_client,
            embedding_http_client_getter=rec.get_embed_client,
        )
        reg = ProviderRegistry()
        # 1. Registers successfully
        reg.register(adapter)
        assert reg.registered_providers() == (DEEPINFRA_PROVIDER_ID,)

        # 2. Duplicate registration rejected
        with pytest.raises(ProviderConfigurationError):
            reg.register(adapter)

        # 3. Unsupported operation rejected
        class _ChatOnly(DeepInfraProviderAdapter):
            supported_operations = frozenset({AIOperationType.TEXT_GENERATION})

        reg_chat = ProviderRegistry()
        reg_chat.register(
            _ChatOnly(
                api_key_provider=lambda: MOCK_API_KEY,
                base_url_provider=lambda: MOCK_BASE_URL,
                http_client_getter=rec.get_client,
            )
        )
        chat_only_gw = UniversalAIGatewayClient(privacy_gateway=gateway, registry=reg_chat)
        with pytest.raises(ProviderOperationNotSupportedError):
            await chat_only_gw.generate_embeddings(
                EmbeddingRequest(
                    context=_make_ctx(),
                    target=ProviderTargetConfig(provider_id="deepinfra", model_id="mock/embed"),
                    texts=["hello"],
                )
            )

        # 4. Invalid provider/model/base URL rejected
        with pytest.raises((ProviderConfigurationError, ValueError)):
            ProviderTargetConfig(provider_id="user_input", model_id="mock/m")
        with pytest.raises((ProviderConfigurationError, ValueError)):
            ProviderTargetConfig(provider_id="deepinfra", model_id="bad model!")

        bad_url_gw = _make_gw(gateway, rec, base_url="ftp://user:pass@evil.local/openai")
        with pytest.raises(ProviderConfigurationError):
            await bad_url_gw.generate_text(
                TextGenerationRequest(
                    context=_make_ctx(),
                    target=ProviderTargetConfig(provider_id="deepinfra", model_id="mock/m"),
                    messages=[ChatMessage(role="user", content="hi")],
                )
            )

        # Bind adapter to gw_a
        gw_a = UniversalAIGatewayClient(privacy_gateway=gateway, registry=reg)
        other_enforcer = PrivacyGatewayEgressEnforcer(gateway)
        ctx = _make_ctx()
        other_payload = await other_enforcer.sanitize_text_request(
            TextGenerationRequest(
                context=ctx,
                target=ProviderTargetConfig(provider_id="deepinfra", model_id="mock/m"),
                messages=[ChatMessage(role="user", content="hi")],
            ),
            operation=AIOperationType.TEXT_GENERATION,
        )

        # 5. Different gateway's attestation rejected
        with pytest.raises(EgressEnforcementError) as cross_exc:
            await adapter.generate_text(other_payload)
        assert cross_exc.value.privacy_code == "invalid_egress_attestation"

        # 6. Direct unsanitized/forged payload rejected
        forged_att = EgressAttestation(
            gateway_instance_id=gw_a.egress.instance_id,
            attestation_id=str(uuid.uuid4()),
            request_id=ctx.request_id,
            operation=AIOperationType.TEXT_GENERATION,
            provider_id="deepinfra",
            model_id="mock/m",
            effective_request_sha256="b" * 64,
            issued_at=datetime.now(timezone.utc),
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
            signature="c" * 64,
        )
        forged = SanitizedTextGenerationPayload(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module="stage32_test",
            purpose="bypass",
            operation=AIOperationType.TEXT_GENERATION,
            target=ProviderTargetConfig(provider_id="deepinfra", model_id="mock/m"),
            sanitized_request_sha256="b" * 64,
            egress_summary=other_payload.egress_summary,
            egress_attestation=forged_att,
            messages=(ChatMessage(role="user", content=SYNTH_API_SECRET),),
        )
        with pytest.raises(EgressEnforcementError):
            await adapter.generate_text(forged)

        # 7. Tampered payload digest rejected
        legit = await gw_a.egress.sanitize_text_request(
            TextGenerationRequest(
                context=ctx,
                target=ProviderTargetConfig(provider_id="deepinfra", model_id="mock/m"),
                messages=[ChatMessage(role="user", content="clean")],
            ),
            operation=AIOperationType.TEXT_GENERATION,
        )
        tampered = legit.model_copy(update={"messages": (ChatMessage(role="user", content="tampered"),)})
        with pytest.raises(EgressEnforcementError) as tam_exc:
            with gw_a.egress._authorize_dispatch(tampered):
                await adapter.generate_text(tampered)
        assert tam_exc.value.privacy_code == "egress_digest_mismatch"

        # 8. Replayed / reused dispatch ticket rejected
        with pytest.raises(EgressEnforcementError) as direct_exc:
            await adapter.generate_text(legit)
        assert direct_exc.value.privacy_code == "direct_adapter_dispatch_denied"

        with gw_a.egress._authorize_dispatch(legit):
            await adapter.generate_text(legit)
            # Second reuse inside same window must fail because ticket was atomically popped
            with pytest.raises(EgressEnforcementError) as reuse_exc:
                await adapter.generate_text(legit)
            assert reuse_exc.value.privacy_code == "direct_adapter_dispatch_denied"

        assert len(rec.requests) == 1
        assert PROVENANCE_PRODUCTION_READY is False
    finally:
        await rec.aclose()


# =========================================================================
# B. EGRESS SANITIZATION TESTS (Items 9–20)
# =========================================================================


@pytest.mark.asyncio
async def test_section_b_all_provider_bound_fields_sanitized_in_wire_body(
    gateway: PrivacyGateway,
    monkeypatch,
):
    rec = _DeepInfraTransportRecorder()
    try:
        gw_client = _make_gw(gateway, rec)
        ctx = _make_ctx()
        sys_email = "system.owner@example.com"
        user_pan = "ABCPE1234F"
        name_email = "msg.name@example.com"
        tool_secret = "sk-proj-" + "ToolCallSecret987654321"
        stop_email = "stop.seq@example.com"
        schema_email = "schema.desc@example.com"
        schema_secret = "sk-proj-" + "SchemaOptionSecret987654"

        # 9–16. System, user, name, tool_call_id, stop, json_schema, secrets, shared scope
        call_order: list[str] = []
        orig_sanitize = gateway.sanitize_async

        async def _traced_sanitize(*args, **kwargs):
            call_order.append("sanitize")
            return await orig_sanitize(*args, **kwargs)

        monkeypatch.setattr(gateway, "sanitize_async", _traced_sanitize)

        await gw_client.generate_text(
            TextGenerationRequest(
                context=ctx,
                target=ProviderTargetConfig(
                    provider_id="deepinfra",
                    model_id="mock/chat-model",
                    options=ProviderRequestOptions(
                        stop=("END", stop_email),
                        response_format_type="json_schema",
                        json_schema={
                            "type": "object",
                            "description": f"Notify {schema_email} key {schema_secret}",
                            "properties": {
                                "summary": {"type": "string", "default": user_pan},
                            },
                        },
                        task_label="extract",
                    ),
                ),
                messages=[
                    ChatMessage(role="system", content=f"System contact {sys_email} and PAN {user_pan}"),
                    ChatMessage(role="user", content=f"Repeat PAN {user_pan} and key {SYNTH_API_SECRET}"),
                    ChatMessage(
                        role="tool",
                        content=f"Check {sys_email}",
                        name=name_email,
                        tool_call_id=tool_secret,
                    ),
                ],
            )
        )
        assert call_order and call_order[0] == "sanitize"
        wire_url, wire_headers, wire_body = rec.requests[-1]
        assert wire_url == f"{MOCK_BASE_URL}/chat/completions"
        assert wire_headers["authorization"] == f"Bearer {MOCK_API_KEY}"
        wire_str = json.dumps(wire_body)
        for forbidden in (sys_email, user_pan, name_email, tool_secret, stop_email, schema_email, schema_secret, SYNTH_API_SECRET):
            assert forbidden not in wire_str, f"Unmasked value reached wire body: {forbidden}"
        assert "[REDACTED_SECRET]" in wire_str
        # Shared request scope: identical placeholder used for repeated PAN across system & user & schema
        sys_content = wire_body["messages"][0]["content"]
        user_content = wire_body["messages"][1]["content"]
        import re as _re
        pan_tokens_sys = _re.findall(r"<[A-Z0-9_]+_gw_[0-9a-f]{12}>", sys_content)
        pan_tokens_user = _re.findall(r"<[A-Z0-9_]+_gw_[0-9a-f]{12}>", user_content)
        schema_default = wire_body["response_format"]["json_schema"]["properties"]["summary"]["default"]
        assert pan_tokens_sys and pan_tokens_sys[-1] in pan_tokens_user
        assert schema_default == pan_tokens_sys[-1]
        assert wire_body["messages"][2]["name"] != name_email
        assert "[REDACTED_SECRET]" in wire_body["messages"][2]["tool_call_id"]
        assert wire_body["stop"][0] == "END"

        # 15. Mandatory secrets stay redacted even with optional PII detection disabled
        no_pii_gw = PrivacyGateway(PrivacyGatewayConfig(enabled_entities=frozenset()))
        no_pii_client = _make_gw(no_pii_gw, rec)
        await no_pii_client.generate_text(
            TextGenerationRequest(
                context=_make_ctx(),
                target=ProviderTargetConfig(provider_id="deepinfra", model_id="mock/chat-model"),
                messages=[ChatMessage(role="user", content=f"Token {SYNTH_API_SECRET}")],
            )
        )
        assert SYNTH_API_SECRET not in json.dumps(rec.requests[-1][2])
        assert "[REDACTED_SECRET]" in json.dumps(rec.requests[-1][2])

        # 17. Embedding input sanitized in exact wire body
        emb_client = _make_embed_client(gw_client)
        await emb_client.generate_embedding(f"Embed arun@example.com secret {SYNTH_API_SECRET}", privacy_context=_make_ctx())
        emb_body = rec.requests[-1][2]
        assert "arun@example.com" not in json.dumps(emb_body)
        assert SYNTH_API_SECRET not in json.dumps(emb_body)

        # 18–19. Reranking query and EVERY document sanitized in wire body
        llm_client = _make_llm_client(gw_client)
        await llm_client.rerank_documents(
            query=f"Find PAN {user_pan}",
            documents=[f"Doc1 {sys_email}", f"Doc2 {SYNTH_API_SECRET}", "Doc3 clean"],
            top_n=3,
            privacy_context=_make_ctx(),
        )
        rr_body = rec.requests[-1][2]
        rr_str = json.dumps(rr_body)
        assert user_pan not in rr_str
        assert sys_email not in rr_str
        assert SYNTH_API_SECRET not in rr_str

        # 20. Sanitization failure prevents transport call
        before_count = len(rec.requests)

        def _boom(*_a, **_kw):
            raise RuntimeError("Detector failure leaking " + SYNTH_API_SECRET)

        monkeypatch.setattr(gateway.detector, "detect", _boom)
        with pytest.raises(EgressEnforcementError) as err:
            await llm_client.generate_cloud("Trigger crash", privacy_context=_make_ctx())
        assert SYNTH_API_SECRET not in str(err.value)
        assert len(rec.requests) == before_count
    finally:
        await rec.aclose()


# =========================================================================
# C. IDENTITY, FAIL-CLOSED & NO-SWALLOW TESTS (Items 21–31)
# =========================================================================


@pytest.mark.asyncio
async def test_section_c_identity_and_fail_closed_zero_transport_calls(
    gateway: PrivacyGateway,
    monkeypatch,
):
    rec = _DeepInfraTransportRecorder()
    try:
        gw_client = _make_gw(gateway, rec)
        llm_client = _make_llm_client(gw_client)
        emb_client = _make_embed_client(gw_client)
        embedder = DeepInfraEmbedder(gateway_client=gw_client)
        embedder.model = "mock/embed-model"
        embedder.dimension = 4

        # 21–25. Missing each required identity field blocks transmission
        for bad_ctx in (
            _make_ctx(tenant_id=""),
            _make_ctx(user_id=None),
            _make_ctx(session_id="  "),
            _make_ctx(agent_id=None),
            _make_ctx(request_id="bad id spaces"),
        ):
            with pytest.raises(EgressContextValidationError):
                await llm_client.generate_cloud("hello", privacy_context=bad_ctx)
            with pytest.raises(EgressContextValidationError):
                await emb_client.generate_embedding("hello", privacy_context=bad_ctx)
            with pytest.raises(EgressContextValidationError):
                await embedder.embed_single("hello", privacy_context=bad_ctx)

        # Missing context completely blocks ALL DeepInfra entry points
        with pytest.raises(EgressContextValidationError):
            await llm_client.generate("hello")
        with pytest.raises(EgressContextValidationError):
            await llm_client.generate_cloud("hello")
        with pytest.raises(EgressContextValidationError):
            await llm_client.generate_with_usage("hello")
        with pytest.raises(EgressContextValidationError):
            await llm_client.generate_answer("q", "ctx")
        with pytest.raises(EgressContextValidationError):
            async for _ in llm_client.stream_answer("q", "ctx"):
                pass
        with pytest.raises(EgressContextValidationError):
            await llm_client.rerank_documents("q", ["d1"])
        with pytest.raises(EgressContextValidationError):
            await llm_client.vision_ocr(b"\x89PNGdata")

        # 26. Invalid provider/model context blocks transmission
        with pytest.raises((ProviderConfigurationError, ValueError)):
            await llm_client.generate_cloud("hi", model="bad model name!", privacy_context=_make_ctx())

        # 27. Disabled enforcement blocks transmission
        disabled_gw = PrivacyGateway(PrivacyGatewayConfig(enabled=False))
        disabled_client = _make_gw(disabled_gw, rec)
        disabled_llm = _make_llm_client(disabled_client)
        with pytest.raises(EgressEnforcementError) as dis_exc:
            await disabled_llm.generate_cloud("hi", privacy_context=_make_ctx())
        assert dis_exc.value.privacy_code == "privacy_gateway_disabled"

        # 28. Missing adapter registration blocks transmission
        empty_reg = ProviderRegistry()
        unreg_gw = UniversalAIGatewayClient(privacy_gateway=gateway, registry=empty_reg)
        unreg_llm = _make_llm_client(unreg_gw)
        with pytest.raises(ProviderNotRegisteredError):
            await unreg_llm.generate_cloud("hi", privacy_context=_make_ctx())

        # 29–31. Sanitizer exception & rerank/EmbeddingGenerator NEVER swallow AIGatewayError
        def _boom(*_a, **_kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(gateway.detector, "detect", _boom)
        with pytest.raises(EgressEnforcementError):
            await llm_client.rerank_documents("q", ["doc1"], privacy_context=_make_ctx())
        with pytest.raises(EgressEnforcementError):
            async for _ in llm_client.stream_answer("q", "ctx", privacy_context=_make_ctx()):
                pass

        # EmbeddingGenerator MUST NOT fall back to hash embeddings on AIGatewayError
        monkeypatch.setattr(embeddings_mod.settings, "use_real_embeddings", True)
        monkeypatch.setattr(embeddings_mod, "_deepinfra_client", emb_client)
        with pytest.raises(EgressContextValidationError):
            await embeddings_mod.EmbeddingGenerator.generate_embedding_with_usage("secret text")
        with pytest.raises(EgressEnforcementError):
            await embeddings_mod.EmbeddingGenerator.generate_embedding_with_usage(
                "secret text",
                privacy_context=_make_ctx(),
            )
        with pytest.raises(EgressEnforcementError):
            await embeddings_mod.EmbeddingGenerator.generate_embeddings_batch_with_usage(
                ["secret text"],
                privacy_context=_make_ctx(),
            )

        assert rec.requests == []
    finally:
        await rec.aclose()


# =========================================================================
# D. STREAMING TESTS (Items 32–43)
# =========================================================================


@pytest.mark.asyncio
async def test_section_d_streaming_integration_and_failure_semantics(gateway: PrivacyGateway, monkeypatch):
    # 32–35. Sanitized before first HTTP request, preserves chunk order, usage, completion metadata
    rec = _DeepInfraTransportRecorder()
    try:
        gw_client = _make_gw(gateway, rec)
        llm_client = _make_llm_client(gw_client)
        usage_seen: list[dict[str, Any]] = []
        chunks: list[str] = []
        async for ch in llm_client.stream_answer(
            query=f"Check arun@example.com key {SYNTH_API_SECRET}",
            context="Context PAN ABCPE1234F",
            on_usage_callback=lambda u: usage_seen.append(u),
            privacy_context=_make_ctx(),
        ):
            chunks.append(ch)
        assert "".join(chunks) == "Hello world."
        assert usage_seen == [{"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}]
        assert len(rec.requests) == 1
        wire = json.dumps(rec.requests[0][2])
        assert "arun@example.com" not in wire
        assert "ABCPE1234F" not in wire
        assert SYNTH_API_SECRET not in wire
        assert rec.streams[0].closed is True

        # 36. Empty completion with [DONE] succeeds per Stage 3.1 contract
        def _empty_handler(_req, body):
            s = _RecordingStream(["data: [DONE]"])
            empty_rec.streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        empty_rec = _DeepInfraTransportRecorder(handler=_empty_handler)
        empty_llm = _make_llm_client(_make_gw(gateway, empty_rec))
        empty_chunks = [c async for c in empty_llm.stream_answer("hi", "ctx", privacy_context=_make_ctx())]
        assert empty_chunks == []
        assert empty_rec.streams[0].closed is True
        await empty_rec.aclose()

        # 37. Premature EOF (no [DONE]) rejected & closed
        def _eof_handler(_req, body):
            s = _RecordingStream(
                [f'data: {json.dumps({"id": "c1", "model": body["model"], "choices": [{"delta": {"content": "part"}}]})}' ]
            )
            eof_rec.streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        eof_rec = _DeepInfraTransportRecorder(handler=_eof_handler)
        eof_llm = _make_llm_client(_make_gw(gateway, eof_rec))
        with pytest.raises(ProviderExecutionError):
            async for _ in eof_llm.stream_answer("hi", "ctx", privacy_context=_make_ctx()):
                pass
        assert eof_rec.streams[0].closed is True
        await eof_rec.aclose()

        # 38. Duplicate usage frames rejected & closed
        def _dup_usage_handler(_req, body):
            s = _RecordingStream(
                [
                    f'data: {json.dumps({"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 1}})}',
                    f'data: {json.dumps({"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2}})}',
                    "data: [DONE]",
                ]
            )
            dup_rec.streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        dup_rec = _DeepInfraTransportRecorder(handler=_dup_usage_handler)
        dup_llm = _make_llm_client(_make_gw(gateway, dup_rec))
        with pytest.raises(ProviderExecutionError):
            async for _ in dup_llm.stream_answer("hi", "ctx", privacy_context=_make_ctx()):
                pass
        assert dup_rec.streams[0].closed is True
        await dup_rec.aclose()

        # 39. Usage in both standalone event and completion rejected by Stage 3.1 gateway contract
        from app.core.llm.gateway import AdapterStreamChunk, ProviderResponseMetadata, UsageMetadata

        class _DupCompAdapter(DeepInfraProviderAdapter):
            async def _stream_text(self, payload):
                yield AdapterStreamChunk(kind="delta", text_delta="ok")
                yield AdapterStreamChunk(kind="usage", usage=UsageMetadata(prompt_tokens=1, completion_tokens=1))
                yield AdapterStreamChunk(
                    kind="complete",
                    usage=UsageMetadata(prompt_tokens=1, completion_tokens=1),
                    metadata=ProviderResponseMetadata(
                        provider_id="deepinfra",
                        model_id=payload.target.model_id,
                        operation=AIOperationType.STREAM_GENERATION,
                        finish_reason="stop",
                    ),
                    finish_reason="stop",
                )

        dc_reg = ProviderRegistry()
        dc_reg.register(_DupCompAdapter(api_key_provider=lambda: MOCK_API_KEY, base_url_provider=lambda: MOCK_BASE_URL))
        dc_gw = UniversalAIGatewayClient(privacy_gateway=gateway, registry=dc_reg)
        with pytest.raises(ProviderExecutionError):
            async for _ in dc_gw.stream_text(
                StreamGenerationRequest(
                    context=_make_ctx(),
                    target=ProviderTargetConfig(provider_id="deepinfra", model_id="mock/m"),
                    messages=[ChatMessage(role="user", content="hi")],
                )
            ):
                pass

        # 40. Cancellation closes provider iterator
        gate = asyncio.Event()
        opened = asyncio.Event()

        def _cancel_handler(_req, body):
            opened.set()
            s = _RecordingStream(
                [
                    f'data: {json.dumps({"choices": [{"delta": {"content": "first"}}]})}',
                    f'data: {json.dumps({"choices": [{"delta": {"content": "second"}}]})}',
                    "data: [DONE]",
                ],
                cancel_gate=gate,
            )
            cancel_rec.streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        cancel_rec = _DeepInfraTransportRecorder(handler=_cancel_handler)
        cancel_llm = _make_llm_client(_make_gw(gateway, cancel_rec))

        async def _consume():
            out = []
            async for c in cancel_llm.stream_answer("hi", "ctx", privacy_context=_make_ctx()):
                out.append(c)
            return out

        task = asyncio.create_task(_consume())
        await asyncio.wait_for(opened.wait(), timeout=5.0)
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancel_rec.streams[0].closed is True
        await cancel_rec.aclose()

        # 41. Timeout closes provider iterator
        def _timeout_handler(_req, body):
            s = _RecordingStream(
                [
                    f'data: {json.dumps({"choices": [{"delta": {"content": "first"}}]})}',
                    f'data: {json.dumps({"choices": [{"delta": {"content": "second"}}]})}',
                ],
                timeout_after=1,
            )
            to_rec.streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        to_rec = _DeepInfraTransportRecorder(handler=_timeout_handler)
        to_llm = _make_llm_client(_make_gw(gateway, to_rec))
        with pytest.raises(TimeoutError):
            async for _ in to_llm.stream_answer("hi", "ctx", privacy_context=_make_ctx()):
                pass
        assert to_rec.streams[0].closed is True
        await to_rec.aclose()

        # 42. Provider exception closes provider iterator without leaking exception text
        def _err_handler(_req, body):
            s = _RecordingStream(
                [
                    f'data: {json.dumps({"choices": [{"delta": {"content": "first"}}]})}',
                    f'data: {json.dumps({"choices": [{"delta": {"content": "second"}}]})}',
                ],
                error_after=1,
            )
            err_rec.streams.append(s)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)

        err_rec = _DeepInfraTransportRecorder(handler=_err_handler)
        err_llm = _make_llm_client(_make_gw(gateway, err_rec))
        with pytest.raises(ProviderExecutionError) as st_err:
            async for _ in err_llm.stream_answer("hi", "ctx", privacy_context=_make_ctx()):
                pass
        assert "STREAMLEAK999" not in str(st_err.value)
        assert err_rec.streams[0].closed is True
        await err_rec.aclose()

        # 43. No direct fallback after gateway failure
        fail_rec = _DeepInfraTransportRecorder()
        fail_llm = _make_llm_client(_make_gw(gateway, fail_rec))
        monkeypatch.setattr(gateway.detector, "detect", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("fail")))
        with pytest.raises(EgressEnforcementError):
            async for _ in fail_llm.stream_answer("hi", "ctx", privacy_context=_make_ctx()):
                pass
        assert fail_rec.requests == []
        await fail_rec.aclose()
    finally:
        await rec.aclose()


# =========================================================================
# E. EMBEDDING TESTS (Items 44–50) & TENANT-SCOPED CACHE ISOLATION
# =========================================================================


@pytest.mark.asyncio
async def test_section_e_embeddings_sanitized_ordered_and_cache_isolated(gateway: PrivacyGateway):
    rec = _DeepInfraTransportRecorder()
    try:
        deepinfra_embed_mod._embedding_cache.clear()
        deepinfra_embed_mod._embedding_cache_insertion_order.clear()
        embeddings_mod.EmbeddingGenerator._query_cache.clear()

        gw_client = _make_gw(gateway, rec)
        emb_client = _make_embed_client(gw_client)
        embedder = DeepInfraEmbedder(gateway_client=gw_client)
        embedder.model = "mock/embed-model"
        embedder.dimension = 4

        ctx_t1 = _make_ctx(tenant_id="tenant-e1")
        ctx_t2 = _make_ctx(tenant_id="tenant-e2")

        # 44. Single embedding sanitized & dimension preserved
        v1, tok1 = await emb_client.generate_embedding_with_usage(
            f"User arun@example.com key {SYNTH_API_SECRET}",
            privacy_context=ctx_t1,
        )
        assert len(v1) == 4 and tok1 == 5
        assert "arun@example.com" not in json.dumps(rec.requests[-1][2])
        assert SYNTH_API_SECRET not in json.dumps(rec.requests[-1][2])

        # Tenant isolation: Tenant 2 must NOT hit Tenant 1 cache entry
        await emb_client.generate_embedding_with_usage(
            f"User arun@example.com key {SYNTH_API_SECRET}",
            privacy_context=ctx_t2,
        )
        assert len(rec.requests) == 2

        # 45–48. Batch sanitized, exact ordering preserved (mock reverses indices to verify sorting!)
        def _reverse_order_handler(_req, body):
            items = body["input"]
            data = [
                {"index": i, "embedding": [float(i + 1), 0.0, 0.0, 0.5]}
                for i in reversed(range(len(items)))
            ]
            return httpx.Response(200, json={"model": body["model"], "data": data, "usage": {"prompt_tokens": 20}})

        rev_rec = _DeepInfraTransportRecorder(handler=_reverse_order_handler)
        rev_client = _make_embed_client(_make_gw(gateway, rev_rec))
        batch_vecs = await rev_client.generate_embeddings_batch(
            [f"First {SYNTH_API_SECRET}", "Second arun@example.com", "Third ABCPE1234F"],
            privacy_context=_make_ctx(),
        )
        assert len(batch_vecs) == 3
        assert batch_vecs[0][0] == 1.0 and batch_vecs[1][0] == 2.0 and batch_vecs[2][0] == 3.0
        assert all(len(v) == 4 for v in batch_vecs)
        wire_batch = json.dumps(rev_rec.requests[0][2])
        assert SYNTH_API_SECRET not in wire_batch
        assert "arun@example.com" not in wire_batch
        assert "ABCPE1234F" not in wire_batch
        await rev_rec.aclose()

        # DeepInfraEmbedder routes through gateway too
        ev = await embedder.embed_single(f"Embedder {SYNTH_API_SECRET}", privacy_context=_make_ctx())
        assert len(ev) == 4
        assert SYNTH_API_SECRET not in json.dumps(rec.requests[-1][2])

        # 49–50. Malformed embedding response rejected cleanly
        def _bad_dim_handler(_req, body):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}]})

        bad_rec = _DeepInfraTransportRecorder(handler=_bad_dim_handler)
        bad_client = _make_embed_client(_make_gw(gateway, bad_rec))
        with pytest.raises(ProviderExecutionError):
            await bad_client.generate_embedding("hello", privacy_context=_make_ctx())
        await bad_rec.aclose()

        def _non_finite_handler(_req, body):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, float("nan"), 0.3, 0.4]}]})

        nf_rec = _DeepInfraTransportRecorder(handler=_non_finite_handler)
        nf_client = _make_embed_client(_make_gw(gateway, nf_rec))
        with pytest.raises(ProviderExecutionError):
            await nf_client.generate_embedding("hello", privacy_context=_make_ctx())
        await nf_rec.aclose()
    finally:
        await rec.aclose()


# =========================================================================
# F. RERANKING TESTS (Items 51–55)
# =========================================================================


@pytest.mark.asyncio
async def test_section_f_reranking_sanitized_indexed_and_no_echo(gateway: PrivacyGateway):
    rec = _DeepInfraTransportRecorder()
    try:
        gw_client = _make_gw(gateway, rec)
        llm_client = _make_llm_client(gw_client)
        docs = [f"Doc zero {SYNTH_API_SECRET}", "Doc one arun@example.com", "Doc two clean"]

        # 51–53 & 55. Direct gateway contract returns NO raw echoed document text
        rr_res = await gw_client.rerank_documents(
            RerankRequest(
                context=_make_ctx(),
                target=ProviderTargetConfig(provider_id="deepinfra", model_id="mock/rerank-model"),
                query=f"Find PAN ABCPE1234F",
                documents=docs,
                top_n=2,
            )
        )
        wire_str = json.dumps(rec.requests[-1][2])
        assert "ABCPE1234F" not in wire_str
        assert SYNTH_API_SECRET not in wire_str
        assert "arun@example.com" not in wire_str
        assert [r.original_index for r in rr_res.results] == [2, 1]
        assert [r.relevance_score for r in rr_res.results] == [0.75, 0.5]
        assert "Doc zero" not in repr(rr_res)
        assert SYNTH_API_SECRET not in repr(rr_res)

        # Legacy wrapper reconstructs text strictly from caller's local `docs`
        wrapped = await llm_client.rerank_documents("Find ABCPE1234F", docs, top_n=2, privacy_context=_make_ctx())
        assert [w["original_index"] for w in wrapped] == [2, 1]
        assert wrapped[0]["text"] == "Doc two clean"

        # 54. Out-of-range / invalid index rejected
        def _bad_idx_handler(_req, _body):
            return httpx.Response(200, json={"results": [{"index": 99, "relevance_score": 0.9}]})

        bad_rec = _DeepInfraTransportRecorder(handler=_bad_idx_handler)
        bad_llm = _make_llm_client(_make_gw(gateway, bad_rec))
        with pytest.raises(ProviderExecutionError):
            await bad_llm.rerank_documents("q", ["only-one"], privacy_context=_make_ctx())
        await bad_rec.aclose()
    finally:
        await rec.aclose()


# =========================================================================
# G. VISION OCR AUTHORIZATION TESTS (Items 56–67)
# =========================================================================


@pytest.mark.asyncio
async def test_section_g_vision_ocr_policy_bound_authorization(gateway: PrivacyGateway):
    rec = _DeepInfraTransportRecorder()
    img = b"\x89PNGdeepinfra-ocr-synthetic-bytes"
    img_sha = hashlib.sha256(img).hexdigest()
    key = secrets.token_bytes(32)
    try:
        # 56–57. Default-deny & boolean opt-in without authorizer rejected (0 calls)
        default_llm = _make_llm_client(_make_gw(gateway, rec))
        with pytest.raises(EgressEnforcementError) as e1:
            await default_llm.vision_ocr(img, privacy_context=_make_ctx())
        assert e1.value.privacy_code == "external_image_transmission_denied"

        with pytest.raises(EgressEnforcementError) as e2:
            await default_llm.vision_ocr(
                img,
                allow_external_image_transmission=True,
                privacy_context=_make_ctx(),
            )
        assert e2.value.privacy_code == "external_image_policy_authorizer_missing"

        # 58–66. Missing / denied / expired / wrong key / every field mismatch rejected (0 calls)
        for label, authorizer, code in (
            ("missing", _StubImageAuthorizer(key, return_none=True), "external_image_transmission_denied"),
            ("denied", _StubImageAuthorizer(key, decision="denied"), "external_image_transmission_denied"),
            (
                "expired",
                _StubImageAuthorizer(key, issued_at_override=datetime.now(timezone.utc) - timedelta(seconds=120)),
                "external_image_policy_expired",
            ),
            ("tampered_hmac", _StubImageAuthorizer(key, sign_with_key=secrets.token_bytes(32)), "external_image_policy_signature_invalid"),
            ("wrong_tenant", _StubImageAuthorizer(key, override_fields={"tenant_id": "t-other"}), "external_image_policy_mismatch"),
            ("wrong_user", _StubImageAuthorizer(key, override_fields={"user_id": "u-other"}), "external_image_policy_mismatch"),
            ("wrong_session", _StubImageAuthorizer(key, override_fields={"session_id": "s-other"}), "external_image_policy_mismatch"),
            ("wrong_agent", _StubImageAuthorizer(key, override_fields={"agent_id": "a-other"}), "external_image_policy_mismatch"),
            ("wrong_request", _StubImageAuthorizer(key, override_fields={"request_id": "r-other"}), "external_image_policy_mismatch"),
            ("wrong_source_module", _StubImageAuthorizer(key, override_fields={"source_module": "other_mod"}), "external_image_policy_mismatch"),
            ("wrong_mime", _StubImageAuthorizer(key, override_fields={"mime_type": "image/png"}), "external_image_policy_mismatch"),
            ("wrong_size", _StubImageAuthorizer(key, override_fields={"image_size_bytes": len(img) + 1}), "external_image_policy_mismatch"),
            ("wrong_sha", _StubImageAuthorizer(key, override_fields={"image_sha256": "0" * 64}), "external_image_policy_mismatch"),
            ("wrong_provider", _StubImageAuthorizer(key, override_fields={"provider_id": "other_prov"}), "external_image_policy_mismatch"),
            ("wrong_model", _StubImageAuthorizer(key, override_fields={"model_id": "other/model"}), "external_image_policy_mismatch"),
            ("wrong_op", _StubImageAuthorizer(key, override_fields={"operation": "text_generation"}), "external_image_policy_mismatch"),
            ("wrong_purpose", _StubImageAuthorizer(key, override_fields={"purpose": "other_purpose"}), "external_image_policy_mismatch"),
        ):
            llm = _make_llm_client(_make_gw(gateway, rec, image_authorizer=authorizer, image_auth_key=key))
            with pytest.raises(EgressEnforcementError) as exc:
                await llm.vision_ocr(
                    img,
                    mime_type="image/jpeg",
                    allow_external_image_transmission=True,
                    privacy_context=_make_ctx(),
                )
            assert exc.value.privacy_code == code, f"case={label}"

        # 67. Every single rejection above sent zero transport calls
        assert rec.requests == []

        # Authorized call succeeds and sanitizes instruction
        ok_llm = _make_llm_client(
            _make_gw(gateway, rec, image_authorizer=_StubImageAuthorizer(key), image_auth_key=key)
        )
        out = await ok_llm.vision_ocr(
            img,
            mime_type="image/jpeg",
            instruction=f"Extract text for arun@example.com key {SYNTH_API_SECRET}",
            allow_external_image_transmission=True,
            privacy_context=_make_ctx(),
        )
        assert out == "Safe mock reply."
        assert len(rec.requests) == 1
        sent_text = rec.requests[0][2]["messages"][0]["content"][0]["text"]
        assert "arun@example.com" not in sent_text
        assert SYNTH_API_SECRET not in sent_text
        assert rec.requests[0][2]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        assert img_sha
    finally:
        await rec.aclose()


# =========================================================================
# LEGACY ERROR MAPPING, LOGGING HYGIENE & STATIC TRANSPORT AUDIT
# =========================================================================


@pytest.mark.asyncio
async def test_legacy_error_mapping_and_zero_sensitive_logging(gateway: PrivacyGateway, caplog):
    def _auth_handler(_req, _body):
        return httpx.Response(401, text=f"Invalid key {MOCK_API_KEY} echo {SYNTH_API_SECRET}")

    def _bad_req_handler(_req, _body):
        return httpx.Response(400, text=f"Bad prompt arun@example.com {SYNTH_API_SECRET}")

    rec_401 = _DeepInfraTransportRecorder(handler=_auth_handler)
    rec_400 = _DeepInfraTransportRecorder(handler=_bad_req_handler)
    try:
        llm_401 = _make_llm_client(_make_gw(gateway, rec_401))
        llm_400 = _make_llm_client(_make_gw(gateway, rec_400))
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(LLMAuthOrBillingError) as e401:
                await llm_401.generate(f"Prompt arun@example.com {SYNTH_API_SECRET}", privacy_context=_make_ctx())
            assert e401.value.status_code == 401
            assert e401.value.raw_response is None

            with pytest.raises(LLMRequestError) as e400:
                await llm_400.generate(f"Prompt arun@example.com {SYNTH_API_SECRET}", privacy_context=_make_ctx())
            assert e400.value.status_code == 400
            assert e400.value.raw_response is None

            # generate_cloud + generate_with_usage + generate_answer happy path
            ok_rec = _DeepInfraTransportRecorder()
            ok_llm = _make_llm_client(_make_gw(gateway, ok_rec))
            await ok_llm.generate_cloud(
                f"Cloud arun@example.com {SYNTH_API_SECRET}",
                model="mock/override-model",
                privacy_context=_make_ctx(),
            )
            assert ok_rec.requests[-1][2]["model"] == "mock/override-model"
            usage_dict = await ok_llm.generate_with_usage("Hello", privacy_context=_make_ctx())
            assert usage_dict["prompt_tokens"] == 10 and usage_dict["completion_tokens"] == 4
            ans = await ok_llm.generate_answer("What?", "Context text", privacy_context=_make_ctx())
            assert ans.source == "DeepInfra" and ans.answer == "Safe mock reply."
            await ok_rec.aclose()

        combined = f"{caplog.text}\n{e401.value}\n{e400.value}"
        for forbidden in (MOCK_API_KEY, SYNTH_API_SECRET, "arun@example.com", "RAW_PROMPT_DUMP"):
            assert forbidden not in combined
    finally:
        await rec_401.aclose()
        await rec_400.aclose()


def test_no_direct_deepinfra_http_calls_in_migrated_modules():
    for rel_path in (
        "app/core/llm/deepinfra_llm.py",
        "app/core/llm/deepinfra.py",
        "app/core/embeddings.py",
    ):
        tree = ast.parse(Path(rel_path).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in ("post", "stream"), (
                    f"Direct HTTP call '.{node.func.attr}()' remains in {rel_path}:{node.lineno}"
                )


# =========================================================================
# STAGE 3.2 GATEWAY OVERHEAD BENCHMARKS (MOCKED TRANSPORT)
# =========================================================================


@pytest.mark.asyncio
async def test_stage3_2_mocked_gateway_overhead_benchmarks(gateway: PrivacyGateway):
    rec = _DeepInfraTransportRecorder()
    img_key = secrets.token_bytes(32)
    ocr_rec = _DeepInfraTransportRecorder()
    try:
        gw_client = _make_gw(gateway, rec)
        ocr_gw = _make_gw(gateway, ocr_rec, image_authorizer=_StubImageAuthorizer(img_key), image_auth_key=img_key)
        llm_client = _make_llm_client(gw_client)
        ocr_llm = _make_llm_client(ocr_gw)
        emb_client = _make_embed_client(gw_client)

        async def _bench(label: str, fn, runs: int = 5):
            samples = []
            for _ in range(runs):
                t0 = time.perf_counter()
                await fn()
                samples.append((time.perf_counter() - t0) * 1000.0)
            print(f"STAGE32_BENCH_{label}_MEDIAN_MS={statistics.median(samples):.2f}|MAX_MS={max(samples):.2f}")

        await _bench(
            "TEXT_GEN",
            lambda: llm_client.generate_cloud("Customer arun@example.com summary", privacy_context=_make_ctx()),
        )

        async def _stream_once():
            async for _ in llm_client.stream_answer("Hello arun@example.com", "Short context", privacy_context=_make_ctx()):
                pass

        await _bench("STREAM_SETUP_AND_RUN", _stream_once)
        await _bench(
            "EMBED_SINGLE",
            lambda: emb_client.generate_embedding(f"Query {uuid.uuid4()} arun@example.com", privacy_context=_make_ctx()),
        )
        await _bench(
            "EMBED_BATCH_5",
            lambda: emb_client.generate_embeddings_batch(
                [f"Doc {uuid.uuid4()} {i}" for i in range(5)],
                privacy_context=_make_ctx(),
            ),
        )
        await _bench(
            "RERANK_3",
            lambda: llm_client.rerank_documents(
                "Find arun@example.com",
                ["Doc A", "Doc B arun@example.com", "Doc C"],
                top_n=2,
                privacy_context=_make_ctx(),
            ),
        )
        await _bench(
            "VISION_OCR_AUTH",
            lambda: ocr_llm.vision_ocr(
                b"\x89PNGbenchimage",
                allow_external_image_transmission=True,
                privacy_context=_make_ctx(),
            ),
        )
    finally:
        await rec.aclose()
        await ocr_rec.aclose()
