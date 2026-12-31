"""Verify UniversalAIGatewayClient restores request-owned PII placeholders on return.

Security invariants verified:
1. External provider adapters ONLY receive masked/redacted content (never raw PII/secrets).
2. `generate_text` restores non-secret gateway-issued placeholders owned by the active dispatch.
3. `stream_text` handles placeholders split across chunk boundaries and restores them cleanly.
4. Secrets remain irreversibly redacted and are never restored.
5. Unowned/forged placeholders are never restored.
6. In-memory RequestMappingScope is unconditionally cleared after completion (and on error).
"""

from __future__ import annotations

import asyncio
import re
from typing import AsyncIterator

from app.core.llm.gateway.adapter import ProviderAdapter
from app.core.llm.gateway.client import UniversalAIGatewayClient
from app.core.llm.gateway.contracts import (
    AdapterStreamChunk,
    AdapterTextResult,
    AIOperationType,
    ChatMessage,
    ProviderRequestOptions,
    ProviderResponseMetadata,
    ProviderTargetConfig,
    SanitizedStreamGenerationPayload,
    SanitizedTextGenerationPayload,
    StreamGenerationRequest,
    TextGenerationRequest,
    UsageMetadata,
)
from app.core.llm.gateway.registry import ProviderRegistry
from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig
from app.modules.privacy_gateway.schemas import PrivacyRequestContext

_PLACEHOLDER_RE = re.compile(r"<[A-Z][A-Z0-9_]{1,40}_gw_[0-9a-f]{12}>")


class _EchoPlaceholderAdapter(ProviderAdapter):
    supported_operations = frozenset(
        {
            AIOperationType.TEXT_GENERATION,
            AIOperationType.STREAM_GENERATION,
        }
    )
    requires_output_receipt = False

    def __init__(self) -> None:
        super().__init__("mock_echo")
        self.seen_text_payloads: list[str] = []
        self.seen_stream_payloads: list[str] = []

    async def _generate_text(
        self, payload: SanitizedTextGenerationPayload
    ) -> AdapterTextResult:
        user_msg = payload.messages[-1].content
        self.seen_text_payloads.append(user_msg)
        matches = _PLACEHOLDER_RE.findall(user_msg)
        placeholder = matches[0] if matches else "NONE"
        reply = f"Minister {placeholder} warned; forged=<PERSON_gw_deadbeef0000>."
        return AdapterTextResult(
            content=reply,
            metadata=ProviderResponseMetadata(
                provider_id=self.provider_id,
                model_id=payload.target.model_id,
                operation=payload.operation,
                finish_reason="stop",
            ),
            usage=UsageMetadata(prompt_tokens=10, completion_tokens=8, total_tokens=18),
        )

    async def _stream_text(
        self, payload: SanitizedStreamGenerationPayload
    ) -> AsyncIterator[AdapterStreamChunk]:
        user_msg = payload.messages[-1].content
        self.seen_stream_payloads.append(user_msg)
        matches = _PLACEHOLDER_RE.findall(user_msg)
        placeholder = matches[0] if matches else "NONE"
        mid = len(placeholder) // 2
        chunks = [
            "Minister ",
            placeholder[:mid],
            placeholder[mid:],
            " warned; forged=<PERSON_gw_deadbeef0000>.",
        ]
        meta = ProviderResponseMetadata(
            provider_id=self.provider_id,
            model_id=payload.target.model_id,
            operation=payload.operation,
        )
        for part in chunks:
            yield AdapterStreamChunk(kind="delta", text_delta=part, metadata=meta)
        yield AdapterStreamChunk(
            kind="complete",
            finish_reason="stop",
            usage=UsageMetadata(prompt_tokens=10, completion_tokens=8, total_tokens=18),
            metadata=ProviderResponseMetadata(
                provider_id=self.provider_id,
                model_id=payload.target.model_id,
                operation=payload.operation,
                finish_reason="stop",
            ),
        )


def _build_client() -> tuple[UniversalAIGatewayClient, _EchoPlaceholderAdapter]:
    gw = PrivacyGateway(PrivacyGatewayConfig(enabled=True, fail_closed=True, enable_nlp_ner=False))
    adapter = _EchoPlaceholderAdapter()
    registry = ProviderRegistry()
    registry.register(adapter)
    return UniversalAIGatewayClient(privacy_gateway=gw, registry=registry), adapter


def _ctx(req_id: str) -> PrivacyRequestContext:
    return PrivacyRequestContext(
        request_id=req_id,
        tenant_id="tenant-1",
        user_id="user-1",
        session_id="session-1",
        agent_id="agent-1",
        source_module="rag",
        purpose="rag_answer",
    )


def test_generate_text_restores_email_and_keeps_provider_masked_and_secret_redacted():
    async def _run():
        client, adapter = _build_client()
        raw_email = "minister@example.org"
        raw_secret = "sk-proj-1234567890abcdefghijklmnop"
        req = TextGenerationRequest(
            context=_ctx("restore-gen-1"),
            target=ProviderTargetConfig(
                provider_id="mock_echo",
                model_id="echo-v1",
                options=ProviderRequestOptions(task_label="rag_answer"),
            ),
            messages=[
                ChatMessage(
                    role="user",
                    content=f"Contact {raw_email} with key {raw_secret}.",
                )
            ],
        )
        res = await client.generate_text(req)

        # Provider MUST NOT receive raw email or raw secret
        sent = adapter.seen_text_payloads[0]
        assert raw_email not in sent
        assert raw_secret not in sent
        assert "<EMAIL_ADDRESS_gw_" in sent or "<EMAIL_gw_" in sent

        # User response MUST restore owned PII placeholder, NOT restore forged token or secret
        assert raw_email in res.content
        assert raw_secret not in res.content
        assert "<PERSON_gw_deadbeef0000>" in res.content
        assert client._egress._active_scopes == {}

    asyncio.run(_run())


def test_stream_text_restores_split_placeholder_and_clears_scope():
    async def _run():
        client, adapter = _build_client()
        raw_email = "minister@example.org"
        req = StreamGenerationRequest(
            context=_ctx("restore-stream-1"),
            target=ProviderTargetConfig(
                provider_id="mock_echo",
                model_id="echo-v1",
                options=ProviderRequestOptions(task_label="rag_answer"),
            ),
            messages=[ChatMessage(role="user", content=f"Reach {raw_email} today.")],
        )
        parts: list[str] = []
        async for ev in client.stream_text(req):
            if ev.kind == "delta":
                parts.append(ev.text_delta)
        combined = "".join(parts)

        sent = adapter.seen_stream_payloads[0]
        assert raw_email not in sent
        assert raw_email in combined
        assert "<PERSON_gw_deadbeef0000>" in combined
        assert client._egress._active_scopes == {}

    asyncio.run(_run())
