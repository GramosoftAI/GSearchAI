import os
from typing import AsyncIterator, List

from ..base import LLMProvider
from ..types import LLMRequest, LLMResponse, HealthStatus, ProviderCapabilities, StreamChunk
from ..config.schema import ProviderConfig

class DeepInfraProvider(LLMProvider):
    capabilities = ProviderCapabilities(
        chat=True, embeddings=True, streaming=True,
        json_mode=True, vision=False, tools=True,
    )

    def __init__(self, config: ProviderConfig):
        self.config = config
        self.base_url = config.base_url or "https://api.deepinfra.com/v1/openai"
        self.api_key = os.environ.get(config.api_key_env, "") if config.api_key_env else ""

    async def chat(self, request: LLMRequest) -> LLMResponse:
        from app.core.llm.deepinfra_runtime import get_deepinfra_gateway_client, resolve_privacy_context
        from app.core.llm.gateway import (
            AIOperationType,
            ChatMessage,
            ProviderRequestOptions,
            ProviderTargetConfig,
            TextGenerationRequest,
        )

        ctx = resolve_privacy_context(operation=AIOperationType.TEXT_GENERATION_WITH_USAGE.value)
        req = TextGenerationRequest(
            context=ctx,
            target=ProviderTargetConfig(
                provider_id="deepinfra",
                model_id=request.model or "deepseek-ai/DeepSeek-V3",
                options=ProviderRequestOptions(
                    temperature=request.temperature,
                    max_tokens=request.max_tokens,
                    enable_thinking=False,
                    reasoning_effort="none",
                    response_format_type="json_object" if request.json_schema else None,
                    task_label="chat",
                ),
            ),
            messages=[ChatMessage(role=m.role, content=m.content) for m in request.messages],
        )
        res = await get_deepinfra_gateway_client().generate_with_usage(req)
        return LLMResponse(
            text=res.content,
            provider=res.metadata.provider_id,
            model=res.metadata.model_id,
            latency_ms=int(res.metadata.latency_ms or 0),
            tokens_prompt=res.usage.prompt_tokens,
            tokens_completion=res.usage.completion_tokens,
            total_tokens=res.usage.total_tokens,
            finish_reason=res.metadata.finish_reason or "stop",
            cached=False,
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        return await self.chat(request)

    async def stream(self, request: LLMRequest) -> AsyncIterator[StreamChunk]:
        from app.core.llm.deepinfra_runtime import get_deepinfra_gateway_client, resolve_privacy_context
        from app.core.llm.gateway import (
            AIOperationType,
            ChatMessage,
            ProviderRequestOptions,
            ProviderTargetConfig,
            StreamGenerationRequest,
        )

        ctx = resolve_privacy_context(operation=AIOperationType.STREAM_GENERATION.value)
        req = StreamGenerationRequest(
            context=ctx,
            target=ProviderTargetConfig(
                provider_id="deepinfra",
                model_id=request.model or "deepseek-ai/DeepSeek-V3",
                options=ProviderRequestOptions(
                    temperature=request.temperature,
                    max_tokens=request.max_tokens,
                    enable_thinking=False,
                    reasoning_effort="none",
                    task_label="chat",
                ),
            ),
            messages=[ChatMessage(role=m.role, content=m.content) for m in request.messages],
        )
        async for ev in get_deepinfra_gateway_client().stream_text(req):
            if ev.kind == "delta":
                yield StreamChunk(text=ev.text_delta, finish_reason=None)
            elif ev.kind == "complete":
                yield StreamChunk(text="", finish_reason=ev.finish_reason)

    async def embed(self, texts: List[str]) -> List[List[float]]:
        from app.core.llm.deepinfra import DeepInfraEmbeddingClient

        client = DeepInfraEmbeddingClient()
        return await client.generate_embeddings_batch(texts)

    async def health_check(self) -> HealthStatus:
        return HealthStatus(
            is_healthy=bool(self.api_key),
            details="Configured for Privacy Gateway dispatch" if self.api_key else "Missing API key",
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        # We could close the client here if we wanted a new one per request, 
        # but usually factory manages the singleton pool.
        pass
