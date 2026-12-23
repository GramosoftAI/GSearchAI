"""Embedding generation routed through the gateway-enforced DeepInfra client (Phase 3.2).

SECURITY INVARIANTS:
- Whenever `use_real_embeddings=True`, `PrivacyRequestContext` MUST be valid before cache
  lookup or provider dispatch; `AIGatewayError` exceptions are NEVER swallowed into hash vectors.
- Query cache keys are `(tenant_id, model_id, sha256(normalized_text))` — never plaintext.
- Raw embedding inputs are NEVER logged.
"""

from __future__ import annotations

import hashlib
import logging
import math
import random
import time
from typing import TYPE_CHECKING, List, Optional, Tuple

from .config import get_settings
from .llm.deepinfra import DeepInfraEmbeddingClient

if TYPE_CHECKING:
    from app.modules.privacy_gateway.schemas import PrivacyRequestContext

logger = logging.getLogger(__name__)
settings = get_settings()

_deepinfra_client: Optional[DeepInfraEmbeddingClient] = None


def _get_deepinfra_client() -> DeepInfraEmbeddingClient:
    """Get or create gateway-backed DeepInfra embedding client singleton."""
    global _deepinfra_client
    if _deepinfra_client is None:
        _deepinfra_client = DeepInfraEmbeddingClient()
    return _deepinfra_client


class EmbeddingGenerator:
    """Generate text embeddings via the gateway-enforced DeepInfra client."""

    @staticmethod
    def get_dimension() -> int:
        return settings.embedding_dimension

    EMBEDDING_API = getattr(settings, "deepinfra_api_url", "https://api.deepinfra.com/v1/openai")
    _mode_logged = False
    _query_cache: dict[Tuple[str, str, str], tuple[List[float], int]] = {}
    _cache_max_size: int = 1000

    @staticmethod
    async def generate_embedding(
        text: str,
        is_query: bool = False,
        *,
        privacy_context: Optional[PrivacyRequestContext] = None,
    ) -> List[float]:
        vector, _ = await EmbeddingGenerator.generate_embedding_with_usage(
            text,
            is_query=is_query,
            privacy_context=privacy_context,
        )
        return vector

    @staticmethod
    async def generate_embedding_with_usage(
        text: str,
        request_id: str = "unknown",
        is_query: bool = False,
        *,
        privacy_context: Optional[PrivacyRequestContext] = None,
    ) -> tuple[List[float], int]:
        if not EmbeddingGenerator._mode_logged:
            mode = "REAL (DeepInfra API via Privacy Gateway)" if settings.use_real_embeddings else "HASH (Phase 2)"
            logger.info(f"Using embedding mode: {mode}")
            EmbeddingGenerator._mode_logged = True

        if not text or len(text.strip()) == 0:
            return [0.0] * settings.embedding_dimension, 0

        if is_query and "bge" in getattr(settings, "model_embedding", "").lower():
            if not text.startswith("Represent this sentence"):
                text = f"Represent this sentence for searching relevant passages: {text}"

        if not settings.use_real_embeddings:
            return EmbeddingGenerator._hash_to_embedding(text), 0

        # Resolve and validate trusted identity BEFORE cache lookup or outbound call.
        from app.core.llm.gateway import AIGatewayError, AIOperationType, log_gateway_event
        from .llm.deepinfra_runtime import resolve_privacy_context

        ctx = resolve_privacy_context(privacy_context, operation=AIOperationType.EMBEDDING.value)
        client = _get_deepinfra_client()
        normalized = text.lower().strip()
        cache_key = (
            str(ctx.tenant_id),
            str(client.model),
            hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
        )
        if cache_key in EmbeddingGenerator._query_cache:
            log_gateway_event(
                "embedding_cache_hit",
                request_id=ctx.request_id,
                tenant_id=str(ctx.tenant_id),
                provider_id="deepinfra",
                model_id=str(client.model),
                operation=AIOperationType.EMBEDDING.value,
                outcome="cache_hit",
            )
            return EmbeddingGenerator._query_cache[cache_key]

        try:
            t0 = time.perf_counter()
            result = await client.generate_embedding_with_usage(text, privacy_context=ctx)
            dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            log_gateway_event(
                "embedding_completed",
                request_id=ctx.request_id,
                tenant_id=str(ctx.tenant_id),
                provider_id="deepinfra",
                model_id=str(client.model),
                operation=AIOperationType.EMBEDDING.value,
                latency_ms=dur_ms,
                outcome="ok",
            )
            if len(EmbeddingGenerator._query_cache) >= EmbeddingGenerator._cache_max_size:
                EmbeddingGenerator._query_cache.clear()
            EmbeddingGenerator._query_cache[cache_key] = result
            return result
        except AIGatewayError:
            # Fail closed: NEVER swallow gateway/context/policy/enforcement errors into hash fallback.
            raise
        except Exception as exc:
            log_gateway_event(
                "embedding_hash_fallback",
                level=logging.WARNING,
                request_id=ctx.request_id,
                provider_id="deepinfra",
                operation=AIOperationType.EMBEDDING.value,
                error_type=type(exc).__name__,
                outcome="fallback",
            )
            return EmbeddingGenerator._hash_to_embedding(text), 0

    @staticmethod
    def _hash_to_embedding(text: str) -> List[float]:
        hash_obj = hashlib.sha256(text.encode())
        rng = random.Random(int(hash_obj.hexdigest(), 16))
        return [rng.uniform(-1.0, 1.0) for _ in range(settings.embedding_dimension)]

    @staticmethod
    async def generate_embeddings_batch(
        texts: List[str],
        *,
        privacy_context: Optional[PrivacyRequestContext] = None,
    ) -> List[List[float]]:
        vectors, _ = await EmbeddingGenerator.generate_embeddings_batch_with_usage(
            texts,
            privacy_context=privacy_context,
        )
        return vectors

    @staticmethod
    async def generate_embeddings_batch_with_usage(
        texts: List[str],
        *,
        privacy_context: Optional[PrivacyRequestContext] = None,
    ) -> tuple[List[List[float]], int]:
        if not texts:
            return [], 0

        if not settings.use_real_embeddings:
            return [EmbeddingGenerator._hash_to_embedding(text) for text in texts], 0

        from app.core.llm.gateway import AIGatewayError, AIOperationType, log_gateway_event
        from .llm.deepinfra_runtime import resolve_privacy_context

        ctx = resolve_privacy_context(privacy_context, operation=AIOperationType.EMBEDDING.value)
        try:
            client = _get_deepinfra_client()
            t0 = time.perf_counter()
            result = await client.generate_embeddings_batch_with_usage(texts, privacy_context=ctx)
            dur_s = time.perf_counter() - t0
            if dur_s > 10.0:
                log_gateway_event(
                    "embedding_batch_high_latency",
                    level=logging.WARNING,
                    request_id=ctx.request_id,
                    provider_id="deepinfra",
                    operation=AIOperationType.EMBEDDING.value,
                    latency_ms=dur_s * 1000.0,
                    outcome="ok",
                )
            return result
        except AIGatewayError:
            # Fail closed: NEVER swallow gateway/context/policy/enforcement errors into hash fallback.
            raise
        except Exception as exc:
            log_gateway_event(
                "embedding_batch_hash_fallback",
                level=logging.WARNING,
                request_id=ctx.request_id,
                provider_id="deepinfra",
                operation=AIOperationType.EMBEDDING.value,
                error_type=type(exc).__name__,
                outcome="fallback",
            )
            return [EmbeddingGenerator._hash_to_embedding(text) for text in texts], 0

    @staticmethod
    def cosine_similarity(embedding1: List[float], embedding2: List[float]) -> float:
        if embedding1 is None or embedding2 is None or len(embedding1) == 0 or len(embedding2) == 0:
            return 0.0
        dot_product = sum(a * b for a, b in zip(embedding1, embedding2))
        magnitude1 = math.sqrt(sum(a * a for a in embedding1))
        magnitude2 = math.sqrt(sum(b * b for b in embedding2))
        if magnitude1 == 0 or magnitude2 == 0:
            return 0.0
        normalized = ((dot_product / (magnitude1 * magnitude2)) + 1) / 2.0
        return max(0.0, min(1.0, normalized))
