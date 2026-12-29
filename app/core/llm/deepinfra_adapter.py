"""DeepInfra ProviderAdapter integrated strictly behind the Stage 3.1 Universal AI Gateway.

SECURITY INVARIANTS:
- Inherits `ProviderAdapter` template-method guards: every public operation verifies the
  gateway-issued HMAC `EgressAttestation`, recomputes the canonical `v: 2` SHA-256 digest
  over the live frozen payload, and atomically consumes a single-use active dispatch ticket
  before any subclass `_<operation>` hook runs.
- Sends ONLY attested sanitized payload fields to DeepInfra endpoints.
- Never logs API keys, Authorization headers, raw prompts, embedding inputs, rerank documents,
  image bytes, base64 payloads, or raw upstream response bodies.
- Never emits inline error strings into streams or falls back to an unguarded transport.
- Receipt signing is NOT wired in Phase 3.2 (`PROVENANCE_PRODUCTION_READY` stays `False`).
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import random
import re
import time
from typing import Any, AsyncIterator, Awaitable, Callable, FrozenSet, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from app.core.llm.gateway import (
    AIOperationType,
    AdapterEmbeddingResult,
    AdapterRerankResult,
    AdapterStreamChunk,
    AdapterTextResult,
    AdapterVisionOCRResult,
    ProviderAdapter,
    ProviderConfigurationError,
    ProviderExecutionError,
    ProviderResponseMetadata,
    RankedDocument,
    SanitizedEmbeddingPayload,
    SanitizedRerankPayload,
    SanitizedStreamGenerationPayload,
    SanitizedTextGenerationPayload,
    SanitizedVisionOCRPayload,
    UsageMetadata,
    log_gateway_event,
    thaw_json_value,
    validate_model_id,
)

DEEPINFRA_PROVIDER_ID = "deepinfra"
_EMBEDDING_BATCH_SIZE = 50
_SAFE_FINISH_REASON_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SAFE_RESPONSE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

# Shared lazy HTTP pools (used strictly inside DeepInfraProviderAdapter)
_llm_http_clients: dict[Any, httpx.AsyncClient] = {}
_embed_http_clients: dict[Any, httpx.AsyncClient] = {}
_llm_semaphores: dict[tuple[Any, int], asyncio.Semaphore] = {}
_embed_semaphores: dict[tuple[Any, int], asyncio.Semaphore] = {}


def _current_loop_key() -> Any:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _get_shared_llm_http_client() -> httpx.AsyncClient:
    loop = _current_loop_key()
    client = _llm_http_clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=30.0),
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
        _llm_http_clients[loop] = client
    return client


def _get_shared_embed_http_client(timeout: float = 60.0) -> httpx.AsyncClient:
    loop = _current_loop_key()
    client = _embed_http_clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=timeout,
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
        )
        _embed_http_clients[loop] = client
    return client


def _get_semaphore(pool: dict[tuple[Any, int], asyncio.Semaphore], limit: int) -> asyncio.Semaphore:
    bounded = max(1, int(limit))
    key = (_current_loop_key(), bounded)
    sem = pool.get(key)
    if sem is None:
        sem = asyncio.Semaphore(bounded)
        pool[key] = sem
    return sem


def _validate_base_url(raw_url: str) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ProviderConfigurationError("DeepInfra base URL must be a non-empty string.", provider_id=DEEPINFRA_PROVIDER_ID)
    cleaned = raw_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ProviderConfigurationError("DeepInfra base URL must use http or https with a valid host.", provider_id=DEEPINFRA_PROVIDER_ID)
    if parsed.username or parsed.password or "\r" in cleaned or "\n" in cleaned:
        raise ProviderConfigurationError("DeepInfra base URL cannot contain credentials or control characters.", provider_id=DEEPINFRA_PROVIDER_ID)
    return cleaned


def _normalize_openai_base(raw_url: str) -> str:
    base = _validate_base_url(raw_url)
    for suffix in ("/chat/completions", "/embeddings"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
    return base


def _derive_inference_base(raw_url: str) -> str:
    openai_base = _normalize_openai_base(raw_url)
    if openai_base.endswith("/openai"):
        return openai_base[: -len("/openai")].rstrip("/")
    return openai_base


def _safe_finish_reason(raw: Any, default: str = "stop") -> str:
    if isinstance(raw, str):
        cleaned = raw.strip()
        if _SAFE_FINISH_REASON_RE.fullmatch(cleaned):
            return cleaned
    return default


def _safe_response_id(raw: Any) -> Optional[str]:
    if isinstance(raw, str):
        cleaned = raw.strip()
        if _SAFE_RESPONSE_ID_RE.fullmatch(cleaned):
            return cleaned
    return None


def _safe_nonneg_int(raw: Any, default: int = 0) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return default
    return raw


def _compute_retry_delay(response: Optional[httpx.Response], attempt: int, max_delay: float = 15.0) -> float:
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if isinstance(retry_after, str):
            try:
                val = float(retry_after)
                if math.isfinite(val) and val > 0:
                    return min(val, max_delay)
            except ValueError:
                pass
    return min(max_delay, (1.0 * (2 ** attempt)) + random.uniform(0.1, 0.5))


def _raise_for_http_status(
    status: int,
    *,
    request_id: str,
    model_id: str,
    operation: AIOperationType,
) -> None:
    """Fail fast with content-safe metadata (never includes upstream response text)."""
    if status in (401, 402, 403):
        raise ProviderExecutionError(
            f"DeepInfra auth or billing error (HTTP {status}).",
            status_code=status,
            retryable=False,
            upstream_error_type="LLMAuthOrBillingError",
            request_id=request_id,
            provider_id=DEEPINFRA_PROVIDER_ID,
            model_id=model_id,
            operation=operation.value,
        )
    if 400 <= status < 500 and status != 429:
        raise ProviderExecutionError(
            f"DeepInfra client request error (HTTP {status}).",
            status_code=status,
            retryable=False,
            upstream_error_type="LLMRequestError",
            request_id=request_id,
            provider_id=DEEPINFRA_PROVIDER_ID,
            model_id=model_id,
            operation=operation.value,
        )


def _extract_response_model(data: Any, fallback_model: str) -> str:
    raw = data.get("model") if isinstance(data, dict) else None
    if isinstance(raw, str) and raw.strip():
        try:
            return validate_model_id(raw.strip(), provider_id=DEEPINFRA_PROVIDER_ID)
        except ProviderConfigurationError:
            return fallback_model
    return fallback_model


def _build_chat_body(
    *,
    model_id: str,
    messages: Tuple[Any, ...],
    options: Any,
    stream: bool = False,
) -> dict[str, Any]:
    wire_messages: list[dict[str, Any]] = []
    for msg in messages:
        entry: dict[str, Any] = {"role": msg.role, "content": msg.content}
        if msg.name is not None:
            entry["name"] = msg.name
        if msg.tool_call_id is not None:
            entry["tool_call_id"] = msg.tool_call_id
        wire_messages.append(entry)

    body: dict[str, Any] = {"model": model_id, "messages": wire_messages}
    if options.temperature is not None:
        body["temperature"] = options.temperature
    if options.max_tokens is not None:
        body["max_tokens"] = options.max_tokens
    if options.top_p is not None:
        body["top_p"] = options.top_p
    if options.presence_penalty is not None:
        body["presence_penalty"] = options.presence_penalty
    if options.frequency_penalty is not None:
        body["frequency_penalty"] = options.frequency_penalty
    if options.seed is not None:
        body["seed"] = options.seed
    if options.stop is not None:
        body["stop"] = list(options.stop)
    if options.enable_thinking is not None:
        body["enable_thinking"] = options.enable_thinking
    if options.reasoning_effort is not None:
        body["reasoning_effort"] = options.reasoning_effort
    if options.response_format_type == "json_object":
        body["response_format"] = {"type": "json_object"}
    elif options.response_format_type == "json_schema":
        if options.json_schema is None:
            raise ProviderConfigurationError(
                "response_format_type='json_schema' requires a validated json_schema mapping.",
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=model_id,
            )
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": thaw_json_value(options.json_schema),
        }
    elif options.response_format_type == "text":
        body["response_format"] = {"type": "text"}

    if stream:
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
    return body


def _parse_usage(data: Any) -> UsageMetadata:
    usage_raw = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage_raw, dict):
        return UsageMetadata(prompt_tokens=0, completion_tokens=0, total_tokens=0)
    prompt_t = _safe_nonneg_int(usage_raw.get("prompt_tokens"), 0)
    comp_t = _safe_nonneg_int(usage_raw.get("completion_tokens"), 0)
    total_t = _safe_nonneg_int(usage_raw.get("total_tokens"), prompt_t + comp_t)
    return UsageMetadata(prompt_tokens=prompt_t, completion_tokens=comp_t, total_tokens=total_t)


def _validate_vector(vec: Any, *, expected_dim: Optional[int], request_id: str, model_id: str) -> Tuple[float, ...]:
    if not isinstance(vec, list) or len(vec) == 0:
        raise ProviderExecutionError(
            "DeepInfra embedding response contained an empty or invalid vector.",
            request_id=request_id,
            provider_id=DEEPINFRA_PROVIDER_ID,
            model_id=model_id,
            operation=AIOperationType.EMBEDDING.value,
        )
    out: list[float] = []
    for val in vec:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ProviderExecutionError(
                "DeepInfra embedding response contained a non-numeric element.",
                request_id=request_id,
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=model_id,
                operation=AIOperationType.EMBEDDING.value,
            )
        fval = float(val)
        if not math.isfinite(fval):
            raise ProviderExecutionError(
                "DeepInfra embedding response contained a non-finite float.",
                request_id=request_id,
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=model_id,
                operation=AIOperationType.EMBEDDING.value,
            )
        out.append(fval)
    if expected_dim is not None and len(out) != expected_dim:
        raise ProviderExecutionError(
            "DeepInfra embedding response dimension mismatch.",
            request_id=request_id,
            provider_id=DEEPINFRA_PROVIDER_ID,
            model_id=model_id,
            operation=AIOperationType.EMBEDDING.value,
        )
    return tuple(out)


class DeepInfraProviderAdapter(ProviderAdapter):
    """Concrete DeepInfra adapter accepting ONLY attested Stage 3.1 `Sanitized*Payload`s."""

    supported_operations: FrozenSet[AIOperationType] = frozenset(AIOperationType)
    requires_output_receipt: bool = True

    def __init__(
        self,
        *,
        api_key_provider: Callable[[], str],
        base_url_provider: Callable[[], str],
        http_client_getter: Optional[Callable[[], Awaitable[httpx.AsyncClient]]] = None,
        embedding_http_client_getter: Optional[Callable[[float], httpx.AsyncClient]] = None,
        llm_concurrency: int = 8,
        embedding_concurrency: int = 25,
    ) -> None:
        super().__init__(DEEPINFRA_PROVIDER_ID)
        self._api_key_provider = api_key_provider
        self._base_url_provider = base_url_provider
        self._http_client_getter = http_client_getter
        self._embedding_http_client_getter = embedding_http_client_getter
        self._llm_concurrency = max(1, int(llm_concurrency))
        self._embedding_concurrency = max(1, int(embedding_concurrency))

    def _auth_headers(self, *, request_id: str, model_id: str, operation: AIOperationType) -> dict[str, str]:
        key = self._api_key_provider()
        if not isinstance(key, str) or not key.strip():
            raise ProviderExecutionError(
                "DeepInfra API key is not configured.",
                status_code=401,
                retryable=False,
                upstream_error_type="LLMAuthOrBillingError",
                request_id=request_id,
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=model_id,
                operation=operation.value,
            )
        return {
            "Authorization": f"Bearer {key.strip()}",
            "Content-Type": "application/json",
        }

    async def _llm_client(self) -> httpx.AsyncClient:
        if self._http_client_getter is not None:
            return await self._http_client_getter()
        return _get_shared_llm_http_client()

    def _embed_client(self, timeout: float) -> httpx.AsyncClient:
        if self._embedding_http_client_getter is not None:
            return self._embedding_http_client_getter(timeout)
        return _get_shared_embed_http_client(timeout)

    async def _generate_chat_common(
        self,
        payload: SanitizedTextGenerationPayload,
        *,
        operation: AIOperationType,
    ) -> AdapterTextResult:
        openai_base = _normalize_openai_base(self._base_url_provider())
        url = f"{openai_base}/chat/completions"
        headers = self._auth_headers(
            request_id=payload.request_id,
            model_id=payload.target.model_id,
            operation=operation,
        )
        models = [payload.target.model_id, *payload.target.options.fallback_models]
        max_attempts = max(1, payload.target.max_retries + 1)
        req_timeout = payload.target.timeout_seconds
        last_error: Optional[Exception] = None
        client = await self._llm_client()
        sem = _get_semaphore(_llm_semaphores, self._llm_concurrency)

        t0 = time.perf_counter()
        attempts_count = 0
        tried_models: list[str] = []
        for attempt in range(max_attempts):
            target_model = models[min(attempt, len(models) - 1)]
            attempts_count += 1
            if target_model not in tried_models:
                tried_models.append(target_model)
            body = _build_chat_body(
                model_id=target_model,
                messages=payload.messages,
                options=payload.target.options,
                stream=False,
            )
            try:
                async with sem:
                    response = await client.post(url, headers=headers, json=body, timeout=req_timeout)

                _raise_for_http_status(
                    response.status_code,
                    request_id=payload.request_id,
                    model_id=target_model,
                    operation=operation,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    last_error = ProviderExecutionError(
                        f"DeepInfra transient error (HTTP {response.status_code}).",
                        status_code=response.status_code,
                        retryable=True,
                        upstream_error_type="HTTPStatusError",
                        request_id=payload.request_id,
                        provider_id=DEEPINFRA_PROVIDER_ID,
                        model_id=target_model,
                        operation=operation.value,
                    )
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(_compute_retry_delay(response, attempt))
                        continue
                    raise last_error

                response.raise_for_status()
                data = response.json()
                choices = data.get("choices") if isinstance(data, dict) else None
                if not isinstance(choices, list) or not choices:
                    raise ProviderExecutionError(
                        "DeepInfra chat response missing choices.",
                        request_id=payload.request_id,
                        provider_id=DEEPINFRA_PROVIDER_ID,
                        model_id=target_model,
                        operation=operation.value,
                    )
                choice0 = choices[0]
                message_obj = choice0.get("message") if isinstance(choice0, dict) else None
                content = message_obj.get("content") if isinstance(message_obj, dict) else None
                if not isinstance(content, str):
                    raise ProviderExecutionError(
                        "DeepInfra chat response missing text content.",
                        request_id=payload.request_id,
                        provider_id=DEEPINFRA_PROVIDER_ID,
                        model_id=target_model,
                        operation=operation.value,
                    )
                reported_model = _extract_response_model(data, target_model)
                usage = _parse_usage(data)
                resp_id = _safe_response_id(data.get("id"))
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                receipt = self._issue_response_receipt(
                    payload,
                    output_text=content,
                    reported_model_id=reported_model,
                    provider_response_id=resp_id,
                )
                return AdapterTextResult(
                    content=content,
                    metadata=ProviderResponseMetadata(
                        provider_id=DEEPINFRA_PROVIDER_ID,
                        model_id=reported_model,
                        operation=operation,
                        provider_response_id=resp_id,
                        finish_reason=_safe_finish_reason(choice0.get("finish_reason")),
                        latency_ms=elapsed_ms,
                        fallback_used=(target_model != payload.target.model_id),
                        requested_model_id=payload.target.model_id,
                        attempts=attempts_count,
                        retry_count=max(0, attempts_count - 1),
                        fallback_chain=tuple(tried_models) if len(tried_models) > 1 else (),
                    ),
                    usage=usage,
                    receipt=receipt,
                )
            except (ProviderExecutionError, ProviderConfigurationError):
                raise
            except asyncio.CancelledError:
                raise
            except (httpx.TimeoutException, TimeoutError):
                last_error = TimeoutError("DeepInfra request timed out.")
                if attempt < max_attempts - 1 and req_timeout >= 10.0:
                    await asyncio.sleep(_compute_retry_delay(None, attempt))
                    continue
                raise last_error from None
            except (ValueError, KeyError, json.JSONDecodeError):
                raise ProviderExecutionError(
                    "DeepInfra returned malformed JSON response.",
                    request_id=payload.request_id,
                    provider_id=DEEPINFRA_PROVIDER_ID,
                    model_id=target_model,
                    operation=operation.value,
                ) from None
            except httpx.HTTPError as exc:
                last_error = ProviderExecutionError(
                    f"DeepInfra transport error ({type(exc).__name__}).",
                    retryable=True,
                    upstream_error_type=type(exc).__name__,
                    request_id=payload.request_id,
                    provider_id=DEEPINFRA_PROVIDER_ID,
                    model_id=target_model,
                    operation=operation.value,
                )
                if attempt < max_attempts - 1:
                    await asyncio.sleep(_compute_retry_delay(None, attempt))
                    continue
                raise last_error from None

        raise last_error or ProviderExecutionError(
            "DeepInfra request exhausted all retry attempts.",
            request_id=payload.request_id,
            provider_id=DEEPINFRA_PROVIDER_ID,
            model_id=payload.target.model_id,
            operation=operation.value,
        )

    async def _generate_text(self, payload: SanitizedTextGenerationPayload) -> AdapterTextResult:
        return await self._generate_chat_common(payload, operation=AIOperationType.TEXT_GENERATION)

    async def _generate_with_usage(self, payload: SanitizedTextGenerationPayload) -> AdapterTextResult:
        return await self._generate_chat_common(payload, operation=AIOperationType.TEXT_GENERATION_WITH_USAGE)

    async def _stream_text(
        self,
        payload: SanitizedStreamGenerationPayload,
    ) -> AsyncIterator[AdapterStreamChunk]:
        op = AIOperationType.STREAM_GENERATION
        openai_base = _normalize_openai_base(self._base_url_provider())
        url = f"{openai_base}/chat/completions"
        headers = self._auth_headers(
            request_id=payload.request_id,
            model_id=payload.target.model_id,
            operation=op,
        )
        models_to_try = [payload.target.model_id, *payload.target.options.fallback_models]
        client = await self._llm_client()
        stream_timeout = httpx.Timeout(
            connect=10.0,
            read=payload.target.timeout_seconds,
            write=30.0,
            pool=30.0,
        )
        max_attempts_primary = max(1, min(payload.target.max_retries + 1, 2))
        t0 = time.perf_counter()
        total_attempts = 0
        tried_models: list[str] = []

        for model_idx, target_model in enumerate(models_to_try):
            is_fallback = model_idx > 0
            max_attempts = 1 if is_fallback else max_attempts_primary
            if target_model not in tried_models:
                tried_models.append(target_model)
            body = _build_chat_body(
                model_id=target_model,
                messages=payload.messages,
                options=payload.target.options,
                stream=True,
            )

            for attempt in range(max_attempts):
                total_attempts += 1
                chunk_yielded = False
                saw_done = False
                pending_usage: Optional[UsageMetadata] = None
                finish_reason: Optional[str] = None
                response_id: Optional[str] = None
                reported_model = target_model
                accumulated_text: list[str] = []
                try:
                    async with client.stream("POST", url, headers=headers, json=body, timeout=stream_timeout) as response:
                        if response.status_code != 200:
                            await response.aread()
                            if response.status_code in (400, 401, 402, 403, 404, 413, 422):
                                _raise_for_http_status(
                                    response.status_code,
                                    request_id=payload.request_id,
                                    model_id=target_model,
                                    operation=op,
                                )
                            if attempt < max_attempts - 1:
                                await asyncio.sleep(_compute_retry_delay(response, attempt))
                                continue
                            if not is_fallback and len(models_to_try) > 1:
                                break
                            raise ProviderExecutionError(
                                f"DeepInfra stream error (HTTP {response.status_code}).",
                                status_code=response.status_code,
                                retryable=(response.status_code == 429 or response.status_code >= 500),
                                upstream_error_type="HTTPStatusError",
                                request_id=payload.request_id,
                                provider_id=DEEPINFRA_PROVIDER_ID,
                                model_id=target_model,
                                operation=op.value,
                            )

                        async for line in response.aiter_lines():
                            if not line or not line.strip():
                                continue
                            if not line.startswith("data: "):
                                continue
                            data_str = line[6:].strip()
                            if data_str == "[DONE]":
                                saw_done = True
                                break
                            try:
                                data = json.loads(data_str)
                            except json.JSONDecodeError:
                                log_gateway_event(
                                    "stream_parse_warning",
                                    request_id=payload.request_id,
                                    provider_id=DEEPINFRA_PROVIDER_ID,
                                    model_id=target_model,
                                    operation=op.value,
                                    error_type="JSONDecodeError",
                                    outcome="warning",
                                )
                                continue
                            if not isinstance(data, dict):
                                continue
                            if data.get("id") and response_id is None:
                                response_id = _safe_response_id(data.get("id"))
                            if data.get("model"):
                                reported_model = _extract_response_model(data, reported_model)
                            if "usage" in data and data["usage"] is not None:
                                if pending_usage is not None:
                                    raise ProviderExecutionError(
                                        "DeepInfra stream emitted duplicate usage frames.",
                                        request_id=payload.request_id,
                                        provider_id=DEEPINFRA_PROVIDER_ID,
                                        model_id=reported_model,
                                        operation=op.value,
                                    )
                                pending_usage = _parse_usage(data)
                            choices = data.get("choices")
                            if not isinstance(choices, list) or not choices:
                                continue
                            choice0 = choices[0]
                            if not isinstance(choice0, dict):
                                continue
                            raw_fr = choice0.get("finish_reason")
                            if isinstance(raw_fr, str) and raw_fr.strip():
                                finish_reason = _safe_finish_reason(raw_fr, "stop")
                            delta_obj = choice0.get("delta")
                            text_delta = delta_obj.get("content") if isinstance(delta_obj, dict) else None
                            if isinstance(text_delta, str) and text_delta:
                                chunk_yielded = True
                                accumulated_text.append(text_delta)
                                yield AdapterStreamChunk(kind="delta", text_delta=text_delta)

                    if not saw_done:
                        # Return without emitting `complete` so Stage 3.1 rejects premature EOF.
                        return

                    if pending_usage is not None:
                        yield AdapterStreamChunk(kind="usage", usage=pending_usage)

                    final_fr = finish_reason or "stop"
                    stream_receipt = self._issue_response_receipt(
                        payload,
                        output_text="".join(accumulated_text),
                        reported_model_id=reported_model,
                        provider_response_id=response_id,
                    )
                    yield AdapterStreamChunk(
                        kind="complete",
                        metadata=ProviderResponseMetadata(
                            provider_id=DEEPINFRA_PROVIDER_ID,
                            model_id=reported_model,
                            operation=op,
                            provider_response_id=response_id,
                            finish_reason=final_fr,
                            latency_ms=(time.perf_counter() - t0) * 1000.0,
                            fallback_used=is_fallback,
                            requested_model_id=payload.target.model_id,
                            attempts=max(1, total_attempts),
                            retry_count=max(0, total_attempts - 1),
                            fallback_chain=tuple(tried_models) if len(tried_models) > 1 else (),
                        ),
                        finish_reason=final_fr,
                        receipt=stream_receipt,
                    )
                    return

                except asyncio.CancelledError:
                    raise
                except (ProviderExecutionError, ProviderConfigurationError):
                    raise
                except (httpx.ReadTimeout, httpx.TimeoutException, TimeoutError):
                    if chunk_yielded:
                        raise TimeoutError("DeepInfra stream timed out after partial output.") from None
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(_compute_retry_delay(None, attempt))
                        continue
                    if not is_fallback and len(models_to_try) > 1:
                        break
                    raise TimeoutError("DeepInfra stream timed out.") from None
                except httpx.HTTPError as exc:
                    if chunk_yielded:
                        raise ProviderExecutionError(
                            f"DeepInfra stream interrupted ({type(exc).__name__}).",
                            retryable=False,
                            upstream_error_type=type(exc).__name__,
                            request_id=payload.request_id,
                            provider_id=DEEPINFRA_PROVIDER_ID,
                            model_id=target_model,
                            operation=op.value,
                        ) from None
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(_compute_retry_delay(None, attempt))
                        continue
                    if not is_fallback and len(models_to_try) > 1:
                        break
                    raise ProviderExecutionError(
                        f"DeepInfra stream failed ({type(exc).__name__}).",
                        retryable=True,
                        upstream_error_type=type(exc).__name__,
                        request_id=payload.request_id,
                        provider_id=DEEPINFRA_PROVIDER_ID,
                        model_id=target_model,
                        operation=op.value,
                    ) from None

        raise ProviderExecutionError(
            "All configured DeepInfra stream models failed.",
            request_id=payload.request_id,
            provider_id=DEEPINFRA_PROVIDER_ID,
            model_id=payload.target.model_id,
            operation=op.value,
        )

    async def _generate_embeddings(self, payload: SanitizedEmbeddingPayload) -> AdapterEmbeddingResult:
        op = AIOperationType.EMBEDDING
        openai_base = _normalize_openai_base(self._base_url_provider())
        url = f"{openai_base}/embeddings"
        headers = self._auth_headers(
            request_id=payload.request_id,
            model_id=payload.target.model_id,
            operation=op,
        )
        if not payload.texts:
            raise ProviderExecutionError(
                "Embedding payload contains no input texts.",
                request_id=payload.request_id,
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=payload.target.model_id,
                operation=op.value,
            )
        if payload.max_text_length is not None:
            for item in payload.texts:
                if len(item) > payload.max_text_length:
                    raise ProviderExecutionError(
                        "Sanitized embedding input exceeded configured max_text_length.",
                        request_id=payload.request_id,
                        provider_id=DEEPINFRA_PROVIDER_ID,
                        model_id=payload.target.model_id,
                        operation=op.value,
                    )

        client = self._embed_client(payload.target.timeout_seconds)
        sem = _get_semaphore(_embed_semaphores, self._embedding_concurrency)
        max_attempts = max(1, payload.target.max_retries + 1)
        all_vectors: list[Tuple[float, ...]] = []
        total_prompt_tokens = 0
        reported_model = payload.target.model_id
        expected_dim = payload.expected_dimension
        total_attempts = 0
        total_retries = 0
        t0 = time.perf_counter()

        chunks = [
            payload.texts[i : i + _EMBEDDING_BATCH_SIZE]
            for i in range(0, len(payload.texts), _EMBEDDING_BATCH_SIZE)
        ]

        for chunk in chunks:
            wire_input: Any = chunk[0] if len(payload.texts) == 1 else list(chunk)
            body = {"model": payload.target.model_id, "input": wire_input}
            last_error: Optional[Exception] = None
            chunk_done = False

            for attempt in range(max_attempts):
                total_attempts += 1
                if attempt > 0:
                    total_retries += 1
                try:
                    async with sem:
                        response = await client.post(url, headers=headers, json=body, timeout=payload.target.timeout_seconds)
                    _raise_for_http_status(
                        response.status_code,
                        request_id=payload.request_id,
                        model_id=payload.target.model_id,
                        operation=op,
                    )
                    if response.status_code == 429 or response.status_code >= 500:
                        last_error = ProviderExecutionError(
                            f"DeepInfra embedding transient error (HTTP {response.status_code}).",
                            status_code=response.status_code,
                            retryable=True,
                            upstream_error_type="HTTPStatusError",
                            request_id=payload.request_id,
                            provider_id=DEEPINFRA_PROVIDER_ID,
                            model_id=payload.target.model_id,
                            operation=op.value,
                        )
                        if attempt < max_attempts - 1:
                            await asyncio.sleep(_compute_retry_delay(response, attempt))
                            continue
                        raise last_error
                    response.raise_for_status()
                    data = response.json()
                    items = data.get("data") if isinstance(data, dict) else None
                    if not isinstance(items, list) or len(items) != len(chunk):
                        raise ProviderExecutionError(
                            "DeepInfra embedding response count did not match input count.",
                            request_id=payload.request_id,
                            provider_id=DEEPINFRA_PROVIDER_ID,
                            model_id=payload.target.model_id,
                            operation=op.value,
                        )
                    ordered: dict[int, Tuple[float, ...]] = {}
                    for fallback_idx, item in enumerate(items):
                        if not isinstance(item, dict):
                            raise ProviderExecutionError(
                                "DeepInfra embedding response item is malformed.",
                                request_id=payload.request_id,
                                provider_id=DEEPINFRA_PROVIDER_ID,
                                model_id=payload.target.model_id,
                                operation=op.value,
                            )
                        raw_idx = item.get("index", fallback_idx)
                        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int) or not (0 <= raw_idx < len(chunk)):
                            raise ProviderExecutionError(
                                "DeepInfra embedding response contained out-of-range index.",
                                request_id=payload.request_id,
                                provider_id=DEEPINFRA_PROVIDER_ID,
                                model_id=payload.target.model_id,
                                operation=op.value,
                            )
                        if raw_idx in ordered:
                            raise ProviderExecutionError(
                                "DeepInfra embedding response contained duplicate index.",
                                request_id=payload.request_id,
                                provider_id=DEEPINFRA_PROVIDER_ID,
                                model_id=payload.target.model_id,
                                operation=op.value,
                            )
                        vec = _validate_vector(
                            item.get("embedding"),
                            expected_dim=expected_dim,
                            request_id=payload.request_id,
                            model_id=payload.target.model_id,
                        )
                        if expected_dim is None:
                            expected_dim = len(vec)
                        ordered[raw_idx] = vec

                    all_vectors.extend(ordered[i] for i in range(len(chunk)))
                    usage_obj = _parse_usage(data)
                    if usage_obj.prompt_tokens > 0:
                        total_prompt_tokens += usage_obj.prompt_tokens
                    else:
                        total_prompt_tokens += sum(max(1, len(t) // 4) for t in chunk)
                    reported_model = _extract_response_model(data, reported_model)
                    chunk_done = True
                    break
                except (ProviderExecutionError, ProviderConfigurationError):
                    raise
                except asyncio.CancelledError:
                    raise
                except (httpx.TimeoutException, TimeoutError):
                    last_error = TimeoutError("DeepInfra embedding request timed out.")
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(_compute_retry_delay(None, attempt))
                        continue
                    raise last_error from None
                except (ValueError, KeyError, json.JSONDecodeError):
                    raise ProviderExecutionError(
                        "DeepInfra embedding returned malformed JSON response.",
                        request_id=payload.request_id,
                        provider_id=DEEPINFRA_PROVIDER_ID,
                        model_id=payload.target.model_id,
                        operation=op.value,
                    ) from None
                except httpx.HTTPError as exc:
                    last_error = ProviderExecutionError(
                        f"DeepInfra embedding transport error ({type(exc).__name__}).",
                        retryable=True,
                        upstream_error_type=type(exc).__name__,
                        request_id=payload.request_id,
                        provider_id=DEEPINFRA_PROVIDER_ID,
                        model_id=payload.target.model_id,
                        operation=op.value,
                    )
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(_compute_retry_delay(None, attempt))
                        continue
                    raise last_error from None

            if not chunk_done:
                raise last_error or ProviderExecutionError(
                    "DeepInfra embedding request exhausted all retries.",
                    request_id=payload.request_id,
                    provider_id=DEEPINFRA_PROVIDER_ID,
                    model_id=payload.target.model_id,
                    operation=op.value,
                )

        if not all_vectors or expected_dim is None:
            raise ProviderExecutionError(
                "DeepInfra embedding response returned no vectors.",
                request_id=payload.request_id,
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=payload.target.model_id,
                operation=op.value,
            )

        return AdapterEmbeddingResult(
            vectors=tuple(all_vectors),
            dimension=expected_dim,
            metadata=ProviderResponseMetadata(
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=reported_model,
                operation=op,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                requested_model_id=payload.target.model_id,
                attempts=max(1, total_attempts),
                retry_count=total_retries,
            ),
            usage=UsageMetadata(
                prompt_tokens=total_prompt_tokens,
                completion_tokens=0,
                total_tokens=total_prompt_tokens,
            ),
        )

    async def _rerank_documents(self, payload: SanitizedRerankPayload) -> AdapterRerankResult:
        op = AIOperationType.RERANKING
        inference_base = _derive_inference_base(self._base_url_provider())
        url = f"{inference_base}/inference/{payload.target.model_id}"
        headers = self._auth_headers(
            request_id=payload.request_id,
            model_id=payload.target.model_id,
            operation=op,
        )
        body = {
            "queries": [payload.query],
            "documents": list(payload.documents),
        }
        client = await self._llm_client()
        t0 = time.perf_counter()
        try:
            response = await client.post(url, headers=headers, json=body, timeout=payload.target.timeout_seconds)
            _raise_for_http_status(
                response.status_code,
                request_id=payload.request_id,
                model_id=payload.target.model_id,
                operation=op,
            )
            if response.status_code == 429 or response.status_code >= 500:
                raise ProviderExecutionError(
                    f"DeepInfra rerank error (HTTP {response.status_code}).",
                    status_code=response.status_code,
                    retryable=True,
                    upstream_error_type="HTTPStatusError",
                    request_id=payload.request_id,
                    provider_id=DEEPINFRA_PROVIDER_ID,
                    model_id=payload.target.model_id,
                    operation=op.value,
                )
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ProviderExecutionError(
                    "DeepInfra rerank response was not a JSON object.",
                    request_id=payload.request_id,
                    provider_id=DEEPINFRA_PROVIDER_ID,
                    model_id=payload.target.model_id,
                    operation=op.value,
                )

            ranked: list[RankedDocument] = []
            if "scores" in data:
                scores = data.get("scores")
                if not isinstance(scores, list) or len(scores) != len(payload.documents):
                    raise ProviderExecutionError(
                        "DeepInfra rerank scores length did not match document count.",
                        request_id=payload.request_id,
                        provider_id=DEEPINFRA_PROVIDER_ID,
                        model_id=payload.target.model_id,
                        operation=op.value,
                    )
                for idx, score in enumerate(scores):
                    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score)):
                        raise ProviderExecutionError(
                            "DeepInfra rerank response contained an invalid score.",
                            request_id=payload.request_id,
                            provider_id=DEEPINFRA_PROVIDER_ID,
                            model_id=payload.target.model_id,
                            operation=op.value,
                        )
                    ranked.append(RankedDocument(original_index=idx, relevance_score=float(score)))
            elif "results" in data:
                results_raw = data.get("results")
                if not isinstance(results_raw, list):
                    raise ProviderExecutionError(
                        "DeepInfra rerank results field is malformed.",
                        request_id=payload.request_id,
                        provider_id=DEEPINFRA_PROVIDER_ID,
                        model_id=payload.target.model_id,
                        operation=op.value,
                    )
                seen_idx: set[int] = set()
                for entry in results_raw:
                    if not isinstance(entry, dict):
                        raise ProviderExecutionError(
                            "DeepInfra rerank result item is malformed.",
                            request_id=payload.request_id,
                            provider_id=DEEPINFRA_PROVIDER_ID,
                            model_id=payload.target.model_id,
                            operation=op.value,
                        )
                    idx = entry.get("index", entry.get("original_index"))
                    score = entry.get("relevance_score", entry.get("score"))
                    if (
                        isinstance(idx, bool)
                        or not isinstance(idx, int)
                        or not (0 <= idx < len(payload.documents))
                        or idx in seen_idx
                    ):
                        raise ProviderExecutionError(
                            "DeepInfra rerank response contained invalid or duplicate index.",
                            request_id=payload.request_id,
                            provider_id=DEEPINFRA_PROVIDER_ID,
                            model_id=payload.target.model_id,
                            operation=op.value,
                        )
                    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score)):
                        raise ProviderExecutionError(
                            "DeepInfra rerank response contained an invalid score.",
                            request_id=payload.request_id,
                            provider_id=DEEPINFRA_PROVIDER_ID,
                            model_id=payload.target.model_id,
                            operation=op.value,
                        )
                    seen_idx.add(idx)
                    ranked.append(RankedDocument(original_index=idx, relevance_score=float(score)))
            else:
                raise ProviderExecutionError(
                    "DeepInfra rerank response missing scores/results.",
                    request_id=payload.request_id,
                    provider_id=DEEPINFRA_PROVIDER_ID,
                    model_id=payload.target.model_id,
                    operation=op.value,
                )

            ranked.sort(key=lambda item: item.relevance_score, reverse=True)
            input_tokens = _safe_nonneg_int(data.get("input_tokens"), 0)
            return AdapterRerankResult(
                results=tuple(ranked[: payload.top_n]),
                metadata=ProviderResponseMetadata(
                    provider_id=DEEPINFRA_PROVIDER_ID,
                    model_id=payload.target.model_id,
                    operation=op,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    requested_model_id=payload.target.model_id,
                    attempts=1,
                    retry_count=0,
                ),
                usage=UsageMetadata(
                    prompt_tokens=input_tokens,
                    completion_tokens=0,
                    total_tokens=input_tokens,
                ),
            )
        except (ProviderExecutionError, ProviderConfigurationError):
            raise
        except asyncio.CancelledError:
            raise
        except (httpx.TimeoutException, TimeoutError):
            raise TimeoutError("DeepInfra rerank request timed out.") from None
        except (ValueError, KeyError, json.JSONDecodeError):
            raise ProviderExecutionError(
                "DeepInfra rerank returned malformed JSON response.",
                request_id=payload.request_id,
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=payload.target.model_id,
                operation=op.value,
            ) from None
        except httpx.HTTPError as exc:
            raise ProviderExecutionError(
                f"DeepInfra rerank transport error ({type(exc).__name__}).",
                retryable=True,
                upstream_error_type=type(exc).__name__,
                request_id=payload.request_id,
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=payload.target.model_id,
                operation=op.value,
            ) from None

    async def _extract_vision_ocr(self, payload: SanitizedVisionOCRPayload) -> AdapterVisionOCRResult:
        op = AIOperationType.VISION_OCR
        openai_base = _normalize_openai_base(self._base_url_provider())
        url = f"{openai_base}/chat/completions"
        headers = self._auth_headers(
            request_id=payload.request_id,
            model_id=payload.target.model_id,
            operation=op,
        )
        b64_image = base64.b64encode(payload.image_bytes).decode("ascii")
        opts = payload.target.options
        body: dict[str, Any] = {
            "model": payload.target.model_id,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": payload.instruction},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{payload.mime_type};base64,{b64_image}"},
                        },
                    ],
                }
            ],
            "enable_thinking": opts.enable_thinking if opts.enable_thinking is not None else False,
            "reasoning_effort": opts.reasoning_effort or "none",
        }
        if opts.max_tokens is not None:
            body["max_tokens"] = opts.max_tokens

        client = await self._llm_client()
        sem = _get_semaphore(_llm_semaphores, self._llm_concurrency)
        t0 = time.perf_counter()
        try:
            async with sem:
                response = await client.post(url, headers=headers, json=body, timeout=payload.target.timeout_seconds)
            _raise_for_http_status(
                response.status_code,
                request_id=payload.request_id,
                model_id=payload.target.model_id,
                operation=op,
            )
            if response.status_code == 429 or response.status_code >= 500:
                raise ProviderExecutionError(
                    f"DeepInfra vision OCR error (HTTP {response.status_code}).",
                    status_code=response.status_code,
                    retryable=True,
                    upstream_error_type="HTTPStatusError",
                    request_id=payload.request_id,
                    provider_id=DEEPINFRA_PROVIDER_ID,
                    model_id=payload.target.model_id,
                    operation=op.value,
                )
            response.raise_for_status()
            data = response.json()
            choices = data.get("choices") if isinstance(data, dict) else None
            if not isinstance(choices, list) or not choices:
                raise ProviderExecutionError(
                    "DeepInfra vision OCR response missing choices.",
                    request_id=payload.request_id,
                    provider_id=DEEPINFRA_PROVIDER_ID,
                    model_id=payload.target.model_id,
                    operation=op.value,
                )
            choice0 = choices[0]
            msg_obj = choice0.get("message") if isinstance(choice0, dict) else None
            text = msg_obj.get("content") if isinstance(msg_obj, dict) else None
            if not isinstance(text, str):
                raise ProviderExecutionError(
                    "DeepInfra vision OCR response missing extracted text.",
                    request_id=payload.request_id,
                    provider_id=DEEPINFRA_PROVIDER_ID,
                    model_id=payload.target.model_id,
                    operation=op.value,
                )
            reported_model = _extract_response_model(data, payload.target.model_id)
            usage = _parse_usage(data)
            if usage.total_tokens == 0:
                usage = UsageMetadata(prompt_tokens=1000, completion_tokens=0, total_tokens=1000)
            ocr_resp_id = _safe_response_id(data.get("id"))
            ocr_receipt = self._issue_response_receipt(
                payload,
                output_text=text,
                reported_model_id=reported_model,
                provider_response_id=ocr_resp_id,
            )
            return AdapterVisionOCRResult(
                extracted_text=text,
                metadata=ProviderResponseMetadata(
                    provider_id=DEEPINFRA_PROVIDER_ID,
                    model_id=reported_model,
                    operation=op,
                    provider_response_id=ocr_resp_id,
                    finish_reason=_safe_finish_reason(choice0.get("finish_reason")),
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    requested_model_id=payload.target.model_id,
                    attempts=1,
                    retry_count=0,
                ),
                usage=usage,
                receipt=ocr_receipt,
            )
        except (ProviderExecutionError, ProviderConfigurationError):
            raise
        except asyncio.CancelledError:
            raise
        except (httpx.TimeoutException, TimeoutError):
            raise TimeoutError("DeepInfra vision OCR request timed out.") from None
        except (ValueError, KeyError, json.JSONDecodeError):
            raise ProviderExecutionError(
                "DeepInfra vision OCR returned malformed JSON response.",
                request_id=payload.request_id,
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=payload.target.model_id,
                operation=op.value,
            ) from None
        except httpx.HTTPError as exc:
            raise ProviderExecutionError(
                f"DeepInfra vision OCR transport error ({type(exc).__name__}).",
                retryable=True,
                upstream_error_type=type(exc).__name__,
                request_id=payload.request_id,
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=payload.target.model_id,
                operation=op.value,
            ) from None
