"""Integration tests for Phase 5 streaming guards across DeepInfra, DB KB SSE, and RAG WS."""

from __future__ import annotations

from types import SimpleNamespace
import uuid

import pytest

from app.core.llm.deepinfra_llm import DeepInfraLLMClient
from app.core.llm.deepinfra_runtime import privacy_request_context
from app.core.llm.gateway.adapter import ProviderAdapter
from app.core.llm.gateway.client import UniversalAIGatewayClient
from app.core.llm.gateway.contracts import (
    AIOperationType,
    AdapterStreamChunk,
    ProviderResponseMetadata,
    SanitizedStreamGenerationPayload,
    UsageMetadata,
)
from app.core.llm.gateway.registry import ProviderRegistry
from app.modules.database_knowledgebase.answering.grounded_synthesizer import GroundedAnswerSynthesizer
from app.modules.database_knowledgebase.streaming.sanitizer import StreamingSanitizer
from app.modules.privacy_gateway.config import PrivacyGatewayConfig
from app.modules.privacy_gateway.schemas import PrivacyRequestContext
from app.modules.privacy_gateway.service import PrivacyGateway


class _FakeAdapter(ProviderAdapter):
    supported_operations = frozenset({AIOperationType.STREAM_GENERATION})
    requires_output_receipt = False

    def __init__(self, deltas: list[str]) -> None:
        super().__init__(provider_id="deepinfra")
        self._deltas = deltas

    async def _stream_text(self, payload: SanitizedStreamGenerationPayload):
        for d in self._deltas:
            yield AdapterStreamChunk(kind="delta", text_delta=d)
        yield AdapterStreamChunk(
            kind="complete",
            finish_reason="stop",
            usage=UsageMetadata(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id="deepseek-ai/DeepSeek-V3",
                operation=AIOperationType.STREAM_GENERATION,
                finish_reason="stop",
            ),
        )


@pytest.mark.asyncio
async def test_deepinfra_stream_answer_scrubs_split_secret_leak(monkeypatch):
    reg = ProviderRegistry()
    reg.register(_FakeAdapter(["Token: ", "sk-proj-", "LeakedSecretToken1234567890", " end."]))
    gw = UniversalAIGatewayClient(
        privacy_gateway=PrivacyGateway(PrivacyGatewayConfig(enabled=True, enable_nlp_ner=False)),
        registry=reg,
    )
    client = DeepInfraLLMClient.__new__(DeepInfraLLMClient)
    client.model_answer = "deepseek-ai/DeepSeek-V3"
    client.model_answer_fallback = ""
    client.model_answer_try = 1
    client.temperature = 0.0
    client.max_tokens_answer = 256
    client._gateway_client = gw

    ctx = PrivacyRequestContext(
        request_id="req-stream-int-1",
        tenant_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        source_module="rag",
        purpose="rag_stream_answer",
    )

    tokens = []
    with privacy_request_context(ctx):
        async for tok in client.stream_answer("hello", "ctx"):
            tokens.append(tok)

    combined = "".join(tokens)
    assert "LeakedSecretToken1234567890" not in combined
    assert "[REDACTED_SECRET]" in combined


def test_db_kb_streaming_sanitizer_scrubs_gateway_secrets():
    raw = "Failed connecting with Authorization Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig1234567890abcdef"
    sanitized = StreamingSanitizer.sanitize_text(raw)
    assert "eyJhbGciOi" not in sanitized
    assert "[REDACTED" in sanitized


@pytest.mark.asyncio
async def test_grounded_synthesizer_inspects_outbound_answer_and_rejects_unowned_tokens(monkeypatch):
    class _Resp:
        choices = [
            SimpleNamespace(
                message=SimpleNamespace(
                    content="Customer <PERSON_gw_deadbeef1234> key sk-proj-SecretLeak1234567890ABCDE"
                )
            )
        ]

    class _FakeCompatClient:
        class chat:
            class completions:
                @staticmethod
                async def create(**kwargs):
                    return _Resp()

    monkeypatch.setattr(GroundedAnswerSynthesizer, "_get_client", classmethod(lambda cls: _FakeCompatClient()))

    out = await GroundedAnswerSynthesizer.synthesize_answer(
        question="Show keys",
        sql="SELECT 1",
        result={"rows": [{"a": 1}, {"a": 2}], "columns": ["a"], "row_count": 2},
    )
    assert "<PERSON_gw_deadbeef1234>" not in out
    assert "[UNVERIFIED_PLACEHOLDER]" in out
    assert "SecretLeak1234567890ABCDE" not in out
    assert "[REDACTED_SECRET]" in out
