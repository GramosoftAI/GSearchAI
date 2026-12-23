"""Abstract provider adapter interface for Stage 3.1.

SECURITY INVARIANT:
- Provider adapters receive ONLY immutable `Sanitized*Payload` models emitted by
  `PrivacyGatewayEgressEnforcer` — never raw request objects or unsanitized prompts.
- Provider adapters must NOT depend on business modules (RAG, Instant PDF, DB KB, Embed, etc.).
- Receipt signing is NOT wired in Stage 3.1; adapters return raw `Adapter*Result` records
  carrying verified provider/model metadata.
"""

from __future__ import annotations

from abc import ABC
from typing import AsyncIterator, FrozenSet

from .contracts import (
    AIOperationType,
    AdapterEmbeddingResult,
    AdapterRerankResult,
    AdapterStreamChunk,
    AdapterTextResult,
    AdapterVisionOCRResult,
    SanitizedEmbeddingPayload,
    SanitizedRerankPayload,
    SanitizedStreamGenerationPayload,
    SanitizedTextGenerationPayload,
    SanitizedVisionOCRPayload,
)
from .context import validate_provider_id
from .exceptions import ProviderOperationNotSupportedError


class ProviderAdapter(ABC):
    """Base contract for all external AI provider adapters (Stages 3.2+)."""

    provider_id: str
    supported_operations: FrozenSet[AIOperationType] = frozenset()

    def __init__(self, provider_id: str) -> None:
        self.provider_id = validate_provider_id(provider_id)

    def supports(self, operation: AIOperationType) -> bool:
        return operation in self.supported_operations

    async def generate_text(
        self,
        payload: SanitizedTextGenerationPayload,
    ) -> AdapterTextResult:
        raise ProviderOperationNotSupportedError(
            self.provider_id,
            AIOperationType.TEXT_GENERATION.value,
            request_id=payload.request_id,
        )

    async def generate_with_usage(
        self,
        payload: SanitizedTextGenerationPayload,
    ) -> AdapterTextResult:
        raise ProviderOperationNotSupportedError(
            self.provider_id,
            AIOperationType.TEXT_GENERATION_WITH_USAGE.value,
            request_id=payload.request_id,
        )

    async def stream_text(
        self,
        payload: SanitizedStreamGenerationPayload,
    ) -> AsyncIterator[AdapterStreamChunk]:
        raise ProviderOperationNotSupportedError(
            self.provider_id,
            AIOperationType.STREAM_GENERATION.value,
            request_id=payload.request_id,
        )
        yield  # pragma: no cover - keeps method typed as async generator

    async def generate_embeddings(
        self,
        payload: SanitizedEmbeddingPayload,
    ) -> AdapterEmbeddingResult:
        raise ProviderOperationNotSupportedError(
            self.provider_id,
            AIOperationType.EMBEDDING.value,
            request_id=payload.request_id,
        )

    async def rerank_documents(
        self,
        payload: SanitizedRerankPayload,
    ) -> AdapterRerankResult:
        raise ProviderOperationNotSupportedError(
            self.provider_id,
            AIOperationType.RERANKING.value,
            request_id=payload.request_id,
        )

    async def extract_vision_ocr(
        self,
        payload: SanitizedVisionOCRPayload,
    ) -> AdapterVisionOCRResult:
        raise ProviderOperationNotSupportedError(
            self.provider_id,
            AIOperationType.VISION_OCR.value,
            request_id=payload.request_id,
        )
