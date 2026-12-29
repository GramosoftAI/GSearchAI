"""OpenAI-compatible provider adapter & drop-in AsyncOpenAI-free gateway client (Stage 3.3).

Eliminates direct `openai.AsyncOpenAI` and raw `httpx.AsyncClient` AI calls across
Database Knowledgebase, NEW_DB, and auxiliary modules by routing every request
through `UniversalAIGatewayClient` and `PrivacyGatewayEgressEnforcer`.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence
from urllib.parse import urlparse

import httpx

from app.modules.privacy_gateway.schemas import PrivacyRequestContext

from .adapter import ProviderAdapter
from .contracts import (
    AIOperationType,
    AdapterEmbeddingResult,
    AdapterStreamChunk,
    AdapterTextResult,
    ChatMessage,
    OutputProvenanceRecord,
    ProviderRequestOptions,
    ProviderResponseMetadata,
    ProviderTargetConfig,
    TextGenerationRequest,
    UsageMetadata,
)
from .exceptions import ProviderConfigurationError, ProviderExecutionError
from .immutability import thaw_json_value
from .telemetry import log_gateway_event

OPENAI_COMPAT_PROVIDER_ID = "openai_compatible"


def _normalize_openai_base(raw_url: str) -> str:
    clean = (raw_url or "").strip().rstrip("/")
    if not clean:
        raise ProviderConfigurationError(
            "OpenAI-compatible base URL is not configured.",
            provider_id=OPENAI_COMPAT_PROVIDER_ID,
        )
    if clean.endswith("/v1") or clean.endswith("/openai"):
        return clean
    return f"{clean}/v1"


class OpenAICompatibleProviderAdapter(ProviderAdapter):
    """Generic OpenAI-compatible HTTP transport strictly behind `UniversalAIGatewayClient`."""

    supported_operations: FrozenSet[AIOperationType] = frozenset(
        {
            AIOperationType.TEXT_GENERATION,
            AIOperationType.TEXT_GENERATION_WITH_USAGE,
            AIOperationType.EMBEDDING,
        }
    )
    requires_output_receipt: bool = True

    def __init__(
        self,
        *,
        provider_id: str = OPENAI_COMPAT_PROVIDER_ID,
        api_key_provider: Callable[[], str],
        base_url_provider: Callable[[], str],
    ) -> None:
        super().__init__(provider_id)
        self._api_key_provider = api_key_provider
        self._base_url_provider = base_url_provider

    def _headers(self, *, request_id: str, model_id: str, operation: AIOperationType) -> dict[str, str]:
        key = self._api_key_provider()
        if not isinstance(key, str) or not key.strip():
            raise ProviderExecutionError(
                "External OpenAI-compatible API key is not configured.",
                status_code=401,
                retryable=False,
                request_id=request_id,
                provider_id=self.provider_id,
                model_id=model_id,
                operation=operation.value,
            )
        return {
            "Authorization": f"Bearer {key.strip()}",
            "Content-Type": "application/json",
        }

    async def _generate_chat(
        self,
        payload: Any,
        *,
        operation: AIOperationType,
    ) -> AdapterTextResult:
        base = _normalize_openai_base(self._base_url_provider())
        url = f"{base}/chat/completions"
        headers = self._headers(
            request_id=payload.request_id,
            model_id=payload.target.model_id,
            operation=operation,
        )
        opts = payload.target.options
        body: Dict[str, Any] = {
            "model": payload.target.model_id,
            "messages": [
                {
                    "role": m.role,
                    "content": m.content,
                    **({"name": m.name} if m.name is not None else {}),
                    **({"tool_call_id": m.tool_call_id} if m.tool_call_id is not None else {}),
                }
                for m in payload.messages
            ],
            "stream": False,
        }
        if opts.temperature is not None:
            body["temperature"] = opts.temperature
        if opts.max_tokens is not None:
            body["max_tokens"] = opts.max_tokens
        if opts.stop is not None:
            body["stop"] = list(opts.stop)
        if opts.response_format_type == "json_object":
            body["response_format"] = {"type": "json_object"}
        elif opts.response_format_type == "json_schema" and opts.json_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": thaw_json_value(opts.json_schema),
            }

        t0 = time.perf_counter()
        async with httpx.AsyncClient(timeout=payload.target.timeout_seconds) as client:
            response = await client.post(url, headers=headers, json=body)
        if response.status_code >= 400:
            raise ProviderExecutionError(
                f"OpenAI-compatible provider error (HTTP {response.status_code}).",
                status_code=response.status_code,
                retryable=(response.status_code == 429 or response.status_code >= 500),
                upstream_error_type="HTTPStatusError",
                request_id=payload.request_id,
                provider_id=self.provider_id,
                model_id=payload.target.model_id,
                operation=operation.value,
            )
        data = response.json()
        choices = data.get("choices") or []
        msg = choices[0].get("message") if choices else {}
        content = msg.get("content")
        if not isinstance(content, str):
            raise ProviderExecutionError(
                "OpenAI-compatible response missing message content.",
                request_id=payload.request_id,
                provider_id=self.provider_id,
                model_id=payload.target.model_id,
                operation=operation.value,
            )
        usage_raw = data.get("usage") or {}
        usage = UsageMetadata(
            prompt_tokens=int(usage_raw.get("prompt_tokens") or 0),
            completion_tokens=int(usage_raw.get("completion_tokens") or 0),
            total_tokens=int(usage_raw.get("total_tokens") or 0),
        )
        reported_model = str(data.get("model") or payload.target.model_id)
        resp_id = str(data["id"]) if data.get("id") else None
        receipt = self._issue_response_receipt(
            payload,
            output_text=content,
            reported_model_id=reported_model,
            provider_response_id=resp_id,
        )
        return AdapterTextResult(
            content=content,
            metadata=ProviderResponseMetadata(
                provider_id=self.provider_id,
                model_id=reported_model,
                operation=operation,
                provider_response_id=resp_id,
                finish_reason=str(choices[0].get("finish_reason") or "stop"),
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                requested_model_id=payload.target.model_id,
                attempts=1,
                retry_count=0,
            ),
            usage=usage,
            receipt=receipt,
        )

    async def _generate_text(self, payload: Any) -> AdapterTextResult:
        return await self._generate_chat(payload, operation=AIOperationType.TEXT_GENERATION)

    async def _generate_with_usage(self, payload: Any) -> AdapterTextResult:
        return await self._generate_chat(payload, operation=AIOperationType.TEXT_GENERATION_WITH_USAGE)

    async def _generate_embeddings(self, payload: Any) -> AdapterEmbeddingResult:
        base = _normalize_openai_base(self._base_url_provider())
        url = f"{base}/embeddings"
        headers = self._headers(
            request_id=payload.request_id,
            model_id=payload.target.model_id,
            operation=AIOperationType.EMBEDDING,
        )
        t0 = time.perf_counter()
        async with httpx.AsyncClient(timeout=payload.target.timeout_seconds) as client:
            response = await client.post(
                url,
                headers=headers,
                json={"model": payload.target.model_id, "input": list(payload.texts)},
            )
        if response.status_code >= 400:
            raise ProviderExecutionError(
                f"OpenAI-compatible embedding error (HTTP {response.status_code}).",
                status_code=response.status_code,
                retryable=(response.status_code == 429 or response.status_code >= 500),
                request_id=payload.request_id,
                provider_id=self.provider_id,
                model_id=payload.target.model_id,
                operation=AIOperationType.EMBEDDING.value,
            )
        data = response.json()
        vectors = tuple(tuple(float(v) for v in row["embedding"]) for row in (data.get("data") or []))
        dim = len(vectors[0]) if vectors else (payload.expected_dimension or 1)
        usage_raw = data.get("usage") or {}
        return AdapterEmbeddingResult(
            vectors=vectors,
            dimension=dim,
            metadata=ProviderResponseMetadata(
                provider_id=self.provider_id,
                model_id=str(data.get("model") or payload.target.model_id),
                operation=AIOperationType.EMBEDDING,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                requested_model_id=payload.target.model_id,
                attempts=1,
                retry_count=0,
            ),
            usage=UsageMetadata(
                prompt_tokens=int(usage_raw.get("prompt_tokens") or 0),
                completion_tokens=0,
                total_tokens=int(usage_raw.get("total_tokens") or 0),
            ),
        )


class _CompatMessage:
    def __init__(self, content: str) -> None:
        self.content = content


class _CompatChoice:
    def __init__(self, content: str, finish_reason: str = "stop") -> None:
        self.message = _CompatMessage(content)
        self.finish_reason = finish_reason


class CompatChatCompletionResponse:
    """Drop-in response shape matching OpenAI chat completion consumers (`resp.choices[0].message.content`)."""

    def __init__(
        self,
        *,
        content: str,
        model: str,
        usage: UsageMetadata,
        provenance: OutputProvenanceRecord,
        finish_reason: str = "stop",
    ) -> None:
        self.choices = [_CompatChoice(content=content, finish_reason=finish_reason)]
        self.model = model
        self.usage = usage
        self.provenance = provenance


class _CompatCompletions:
    def __init__(self, parent: "GatewayOpenAICompatClient") -> None:
        self._parent = parent

    async def create(
        self,
        *,
        model: str,
        messages: Sequence[Dict[str, Any]],
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        response_format: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        privacy_context: Optional[PrivacyRequestContext] = None,
        task_label: str = "chat",
        strip_think_tags: bool = False,
        **extra_kwargs: Any,
    ) -> CompatChatCompletionResponse:
        from app.core.llm.deepinfra_runtime import get_deepinfra_gateway_client, resolve_privacy_context

        gw_client = self._parent._gateway_client or get_deepinfra_gateway_client()
        ctx = resolve_privacy_context(
            privacy_context,
            operation=AIOperationType.TEXT_GENERATION_WITH_USAGE.value,
        )

        resp_type = None
        schema_obj = None
        if isinstance(response_format, dict):
            rf_type = response_format.get("type")
            if rf_type == "json_object":
                resp_type = "json_object"
            elif rf_type == "json_schema":
                resp_type = "json_schema"
                schema_obj = response_format.get("json_schema")

        chat_msgs: List[ChatMessage] = []
        for item in messages:
            chat_msgs.append(
                ChatMessage(
                    role=item.get("role", "user"),
                    content=str(item.get("content") or ""),
                    name=item.get("name"),
                    tool_call_id=item.get("tool_call_id"),
                )
            )

        target_timeout = float(timeout or self._parent.timeout or 60.0)
        target_provider = self._parent.provider_id
        if target_provider not in gw_client.registered_providers():
            target_provider = "deepinfra"

        req = TextGenerationRequest(
            context=ctx,
            target=ProviderTargetConfig(
                provider_id=target_provider,
                model_id=model,
                timeout_seconds=min(max(target_timeout, 1.0), 600.0),
                max_retries=max(0, min(int(self._parent.max_retries), 5)),
                options=ProviderRequestOptions(
                    temperature=temperature,
                    max_tokens=max_tokens,
                    enable_thinking=False,
                    reasoning_effort="none",
                    response_format_type=resp_type,
                    json_schema=schema_obj,
                    strip_think_tags=strip_think_tags,
                    task_label=task_label,
                ),
            ),
            messages=chat_msgs,
        )
        res = await gw_client.generate_with_usage(req)
        return CompatChatCompletionResponse(
            content=res.content,
            model=res.metadata.model_id,
            usage=res.usage,
            provenance=res.provenance,
            finish_reason=res.metadata.finish_reason or "stop",
        )


class _CompatChatNamespace:
    def __init__(self, parent: "GatewayOpenAICompatClient") -> None:
        self.completions = _CompatCompletions(parent)


class GatewayOpenAICompatClient:
    """AsyncOpenAI-shaped facade enforcing UniversalAIGatewayClient on every call."""

    def __init__(
        self,
        *,
        provider_id: str = "deepinfra",
        timeout: float = 60.0,
        max_retries: int = 2,
        gateway_client: Optional[Any] = None,
    ) -> None:
        self.provider_id = provider_id
        self.timeout = timeout
        self.max_retries = max_retries
        self._gateway_client = gateway_client
        self.chat = _CompatChatNamespace(self)
