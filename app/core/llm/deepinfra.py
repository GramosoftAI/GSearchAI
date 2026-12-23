"""DeepInfra Embedding Client — routed strictly through the Stage 3.1 Universal AI Gateway (Phase 3.2).

SECURITY INVARIANTS:
- Zero direct DeepInfra HTTP calls exist in this module; every outbound embedding call traverses
  `UniversalAIGatewayClient` -> `PrivacyGatewayEgressEnforcer` -> `DeepInfraProviderAdapter`.
- Missing or invalid `PrivacyRequestContext` fails closed BEFORE cache lookup or dispatch.
- Caches are keyed by `(tenant_id, model, sha256(text))` — never plaintext or cross-tenant.
- Raw embedding inputs, snippets, API keys, and upstream response bodies are NEVER logged.
- Inputs are truncated to `max_text_length` BEFORE sanitization so placeholders cannot be split.
- Gateway imports are resolved lazily to avoid circular imports with `app.modules.__init__`.
"""

from __future__ import annotations

import hashlib
import logging
from typing import TYPE_CHECKING, List, Optional, Tuple

from ..config import get_settings

if TYPE_CHECKING:
    from app.core.llm.gateway import UniversalAIGatewayClient
    from app.modules.privacy_gateway.schemas import PrivacyRequestContext

logger = logging.getLogger(__name__)
settings = get_settings()

DEEPINFRA_PROVIDER_ID = "deepinfra"

# Tenant- and model-scoped LRU embedding cache: (tenant_id, model_id, text_sha256) -> vector
_embedding_cache: dict[Tuple[str, str, str], List[float]] = {}
_embedding_cache_insertion_order: list[Tuple[str, str, str]] = []
_MAX_EMBEDDING_CACHE = 5000
EXPECTED_EMBEDDING_DIMENSION = settings.embedding_dimension

_cache_hits = 0
_cache_misses = 0
_cache_evictions = 0


def _cache_put(key: Tuple[str, str, str], vector: List[float]) -> None:
    global _cache_evictions
    _embedding_cache[key] = vector
    if key in _embedding_cache_insertion_order:
        _embedding_cache_insertion_order.remove(key)
    _embedding_cache_insertion_order.append(key)
    while len(_embedding_cache) > _MAX_EMBEDDING_CACHE:
        oldest = _embedding_cache_insertion_order.pop(0)
        if oldest in _embedding_cache:
            del _embedding_cache[oldest]
            _cache_evictions += 1


def _cache_get(key: Tuple[str, str, str]) -> Optional[List[float]]:
    if key not in _embedding_cache:
        return None
    if key in _embedding_cache_insertion_order:
        _embedding_cache_insertion_order.remove(key)
        _embedding_cache_insertion_order.append(key)
    return _embedding_cache[key]


class DeepInfraEmbeddingClient:
    """DeepInfra embedding facade enforcing the Stage 3.1 Universal AI Gateway."""

    def __init__(self, *, gateway_client: Optional["UniversalAIGatewayClient"] = None):
        cfg = get_settings()
        self.api_key = cfg.deepinfra_api_key
        base_url = getattr(cfg, "deepinfra_api_url", "https://api.deepinfra.com/v1/openai")
        if not base_url.endswith("/embeddings"):
            if base_url.endswith("/openai"):
                base_url = f"{base_url}/embeddings"
            else:
                base_url = f"{base_url.rstrip('/')}/embeddings"
        self.base_url = base_url
        self.model = cfg.model_embedding
        self.timeout = 60.0
        self.max_retries = 3
        self.max_text_length = 1400
        self.expected_dimension = cfg.embedding_dimension

        if gateway_client is not None:
            from app.core.llm.gateway import ProviderConfigurationError, UniversalAIGatewayClient as _GW

            if not isinstance(gateway_client, _GW):
                raise ProviderConfigurationError(
                    "gateway_client must be a UniversalAIGatewayClient instance.",
                    provider_id=DEEPINFRA_PROVIDER_ID,
                )
        self._gateway_client = gateway_client

    def _gw(self) -> "UniversalAIGatewayClient":
        if self._gateway_client is not None:
            return self._gateway_client
        from .deepinfra_runtime import get_deepinfra_gateway_client

        return get_deepinfra_gateway_client()

    async def generate_embedding(
        self,
        text: str,
        *,
        privacy_context: Optional["PrivacyRequestContext"] = None,
    ) -> List[float]:
        vector, _ = await self.generate_embedding_with_usage(text, privacy_context=privacy_context)
        return vector

    async def generate_embedding_with_usage(
        self,
        text: str,
        *,
        privacy_context: Optional["PrivacyRequestContext"] = None,
    ) -> tuple[List[float], int]:
        global _cache_hits, _cache_misses

        if not text or not text.strip():
            raise ValueError("Text cannot be empty")

        from app.core.llm.gateway import (
            AIOperationType,
            EmbeddingRequest,
            ProviderRequestOptions,
            ProviderTargetConfig,
            log_gateway_event,
            validate_model_id,
        )
        from .deepinfra_runtime import resolve_privacy_context

        ctx = resolve_privacy_context(privacy_context, operation=AIOperationType.EMBEDDING.value)
        model_id = validate_model_id(self.model, provider_id=DEEPINFRA_PROVIDER_ID)

        if len(text) > self.max_text_length:
            log_gateway_event(
                "embedding_input_truncated",
                level=logging.WARNING,
                request_id=ctx.request_id,
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=model_id,
                operation=AIOperationType.EMBEDDING.value,
                outcome="truncated",
            )
        # Truncate BEFORE egress sanitization so placeholders are never cut mid-token.
        bounded_text = text[: self.max_text_length]
        cache_key = (str(ctx.tenant_id), model_id, hashlib.sha256(bounded_text.encode("utf-8")).hexdigest())

        cached = _cache_get(cache_key)
        if cached is not None:
            _cache_hits += 1
            return list(cached), 0

        _cache_misses += 1
        req = EmbeddingRequest(
            context=ctx,
            target=ProviderTargetConfig(
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=model_id,
                timeout_seconds=min(float(self.timeout), 600.0),
                max_retries=max(0, min(int(self.max_retries) - 1, 5)),
                options=ProviderRequestOptions(task_label="embedding"),
            ),
            texts=[bounded_text],
            is_query=False,
            expected_dimension=self.expected_dimension,
            max_text_length=self.max_text_length,
        )
        res = await self._gw().generate_embeddings(req)
        vector = list(res.vectors[0])
        _cache_put(cache_key, vector)
        return vector, res.usage.prompt_tokens

    async def generate_embeddings_batch(
        self,
        texts: List[str],
        *,
        privacy_context: Optional["PrivacyRequestContext"] = None,
    ) -> List[List[float]]:
        vectors, _ = await self.generate_embeddings_batch_with_usage(
            texts,
            privacy_context=privacy_context,
        )
        return vectors

    async def generate_embeddings_batch_with_usage(
        self,
        texts: List[str],
        *,
        privacy_context: Optional["PrivacyRequestContext"] = None,
    ) -> tuple[List[List[float]], int]:
        if not texts:
            return [], 0

        from app.core.llm.gateway import (
            AIOperationType,
            EmbeddingRequest,
            ProviderRequestOptions,
            ProviderTargetConfig,
            log_gateway_event,
            validate_model_id,
        )
        from .deepinfra_runtime import resolve_privacy_context

        ctx = resolve_privacy_context(privacy_context, operation=AIOperationType.EMBEDDING.value)
        model_id = validate_model_id(self.model, provider_id=DEEPINFRA_PROVIDER_ID)

        results_map: dict[int, List[float]] = {}
        to_embed_indices: list[int] = []
        to_embed_texts: list[str] = []
        to_embed_keys: list[Tuple[str, str, str]] = []

        for idx, raw_text in enumerate(texts):
            item = raw_text if raw_text and raw_text.strip() else "empty"
            if len(item) > self.max_text_length:
                log_gateway_event(
                    "embedding_input_truncated",
                    level=logging.WARNING,
                    request_id=ctx.request_id,
                    provider_id=DEEPINFRA_PROVIDER_ID,
                    model_id=model_id,
                    operation=AIOperationType.EMBEDDING.value,
                    outcome="truncated",
                )
            bounded = item[: self.max_text_length]
            cache_key = (str(ctx.tenant_id), model_id, hashlib.sha256(bounded.encode("utf-8")).hexdigest())
            cached = _cache_get(cache_key)
            if cached is not None:
                results_map[idx] = list(cached)
            else:
                to_embed_indices.append(idx)
                to_embed_texts.append(bounded)
                to_embed_keys.append(cache_key)

        if not to_embed_texts:
            return [results_map[i] for i in range(len(texts))], 0

        req = EmbeddingRequest(
            context=ctx,
            target=ProviderTargetConfig(
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=model_id,
                timeout_seconds=min(float(self.timeout), 600.0),
                max_retries=max(0, min(int(self.max_retries) - 1, 5)),
                options=ProviderRequestOptions(task_label="embedding"),
            ),
            texts=to_embed_texts,
            is_query=False,
            expected_dimension=self.expected_dimension,
            max_text_length=self.max_text_length,
        )
        res = await self._gw().generate_embeddings(req)

        for idx, key, vec in zip(to_embed_indices, to_embed_keys, res.vectors):
            vec_list = list(vec)
            _cache_put(key, vec_list)
            results_map[idx] = vec_list

        return [results_map[i] for i in range(len(texts))], res.usage.prompt_tokens


class DeepInfraEmbedder:
    """Batch embedder facade enforcing the Stage 3.1 Universal AI Gateway (no raw HTTP client)."""

    def __init__(self, *, gateway_client: Optional["UniversalAIGatewayClient"] = None):
        cfg = get_settings()
        self.api_key = cfg.deepinfra_api_key
        base_url = getattr(cfg, "deepinfra_api_url", "https://api.deepinfra.com/v1/openai")
        if not base_url.endswith("/embeddings"):
            if base_url.endswith("/openai"):
                base_url = f"{base_url}/embeddings"
            else:
                base_url = f"{base_url.rstrip('/')}/embeddings"
        self.base_url = base_url
        self.model = cfg.model_embedding
        self.dimension = cfg.embedding_dimension

        if gateway_client is not None:
            from app.core.llm.gateway import ProviderConfigurationError, UniversalAIGatewayClient as _GW

            if not isinstance(gateway_client, _GW):
                raise ProviderConfigurationError(
                    "gateway_client must be a UniversalAIGatewayClient instance.",
                    provider_id=DEEPINFRA_PROVIDER_ID,
                )
        self._gateway_client = gateway_client

    def _gw(self) -> "UniversalAIGatewayClient":
        if self._gateway_client is not None:
            return self._gateway_client
        from .deepinfra_runtime import get_deepinfra_gateway_client

        return get_deepinfra_gateway_client()

    async def embed(
        self,
        texts: List[str],
        *,
        privacy_context: Optional["PrivacyRequestContext"] = None,
    ) -> List[List[float]]:
        if not texts:
            return []
        from app.core.llm.gateway import (
            AIOperationType,
            EmbeddingRequest,
            ProviderRequestOptions,
            ProviderTargetConfig,
            validate_model_id,
        )
        from .deepinfra_runtime import resolve_privacy_context

        ctx = resolve_privacy_context(privacy_context, operation=AIOperationType.EMBEDDING.value)
        req = EmbeddingRequest(
            context=ctx,
            target=ProviderTargetConfig(
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=validate_model_id(self.model, provider_id=DEEPINFRA_PROVIDER_ID),
                timeout_seconds=60.0,
                max_retries=2,
                options=ProviderRequestOptions(task_label="embedding"),
            ),
            texts=list(texts),
            expected_dimension=self.dimension,
        )
        res = await self._gw().generate_embeddings(req)
        return [list(vec) for vec in res.vectors]

    async def embed_single(
        self,
        text: str,
        *,
        privacy_context: Optional["PrivacyRequestContext"] = None,
    ) -> List[float]:
        results = await self.embed([text], privacy_context=privacy_context)
        return results[0]

    async def close(self) -> None:
        return None
