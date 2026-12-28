"""Abstract provider adapter interface with template-method egress verification (Stage 3.1).

SECURITY INVARIANTS:
- Public methods (`generate_text`, `generate_with_usage`, `stream_text`, `generate_embeddings`,
  `rerank_documents`, `extract_vision_ocr`) ALWAYS verify the gateway-issued HMAC attestation,
  recompute the canonical v2 SHA-256 digest over the live frozen payload, and consume the
  single-use active dispatch ticket BEFORE delegating to subclass `_<operation>` hooks.
- Unbound adapters, forged/modified payloads, expired attestations, and direct calls outside an
  active `UniversalAIGatewayClient` invocation fail closed with `EgressEnforcementError`.
- NOTE: Python underscore conventions and in-process callbacks are defense-in-depth, NOT hard
  OS-level isolation against arbitrary in-process code with full memory/attribute access.
- Provider adapters must NOT depend on business modules (RAG, Instant PDF, DB KB, Embed, etc.).
- Receipt signing is NOT wired in Stage 3.1.
"""

from __future__ import annotations

from abc import ABC
from typing import Any, AsyncIterator, Callable, FrozenSet, Optional, Type

from .context import validate_provider_id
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
from .exceptions import (
    EgressEnforcementError,
    ProviderConfigurationError,
    ProviderOperationNotSupportedError,
)

EgressVerifierFn = Callable[..., None]
ReceiptIssuerFn = Callable[..., Optional[Any]]


class ProviderAdapter(ABC):
    """Base contract for all external AI provider adapters (Stages 3.2+)."""

    supported_operations: FrozenSet[AIOperationType] = frozenset()
    requires_output_receipt: bool = False

    def __init__(self, provider_id: str) -> None:
        self._provider_id = validate_provider_id(provider_id)
        self._egress_verifier: Optional[EgressVerifierFn] = None
        self._receipt_issuer: Optional[ReceiptIssuerFn] = None
        self._bound_gateway_instance_id: Optional[str] = None

    @property
    def provider_id(self) -> str:
        return self._provider_id

    def supports(self, operation: AIOperationType) -> bool:
        return operation in self.supported_operations

    def _bind_egress_verifier(
        self,
        verifier: EgressVerifierFn,
        *,
        gateway_instance_id: str,
        receipt_issuer: Optional[ReceiptIssuerFn] = None,
    ) -> None:
        if self._bound_gateway_instance_id is not None:
            if self._bound_gateway_instance_id != gateway_instance_id:
                raise ProviderConfigurationError(
                    f"Provider adapter '{self._provider_id}' is already bound to a different gateway instance.",
                    provider_id=self._provider_id,
                )
            if receipt_issuer is not None and self._receipt_issuer is None:
                self._receipt_issuer = receipt_issuer
            return
        self._egress_verifier = verifier
        self._receipt_issuer = receipt_issuer
        self._bound_gateway_instance_id = gateway_instance_id

    def _issue_response_receipt(
        self,
        payload: Any,
        *,
        output_text: str,
        reported_model_id: str,
        provider_response_id: Optional[str] = None,
    ) -> Optional[Any]:
        """Mint a gateway-signed TrustedOutputReceipt immediately after upstream response receipt."""
        if self._receipt_issuer is None:
            return None
        return self._receipt_issuer(
            payload,
            provider_id=self._provider_id,
            model_id=reported_model_id,
            provider_output_text=output_text,
            provider_response_id=provider_response_id,
        )

    def _require_verified_egress_payload(
        self,
        payload: Any,
        *,
        expected_operation: AIOperationType,
        expected_cls: Type[Any],
    ) -> None:
        if self._egress_verifier is None:
            raise EgressEnforcementError(
                f"Provider adapter '{self._provider_id}' is not bound to a UniversalAIGatewayClient.",
                privacy_code="adapter_not_bound_to_gateway",
                request_id=getattr(payload, "request_id", None),
                provider_id=self._provider_id,
                operation=expected_operation.value,
            )
        self._egress_verifier(
            payload,
            expected_operation=expected_operation,
            expected_provider_id=self._provider_id,
            expected_cls=expected_cls,
        )

    # ------------------------------------------------------------------
    # Guarded template dispatch methods (subclasses override _* hooks)
    # ------------------------------------------------------------------

    async def generate_text(
        self,
        payload: SanitizedTextGenerationPayload,
    ) -> AdapterTextResult:
        self._require_verified_egress_payload(
            payload,
            expected_operation=AIOperationType.TEXT_GENERATION,
            expected_cls=SanitizedTextGenerationPayload,
        )
        return await self._generate_text(payload)

    async def generate_with_usage(
        self,
        payload: SanitizedTextGenerationPayload,
    ) -> AdapterTextResult:
        self._require_verified_egress_payload(
            payload,
            expected_operation=AIOperationType.TEXT_GENERATION_WITH_USAGE,
            expected_cls=SanitizedTextGenerationPayload,
        )
        return await self._generate_with_usage(payload)

    async def stream_text(
        self,
        payload: SanitizedStreamGenerationPayload,
    ) -> AsyncIterator[AdapterStreamChunk]:
        self._require_verified_egress_payload(
            payload,
            expected_operation=AIOperationType.STREAM_GENERATION,
            expected_cls=SanitizedStreamGenerationPayload,
        )
        inner = self._stream_text(payload)
        try:
            async for chunk in inner:
                yield chunk
        finally:
            aclose = getattr(inner, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass

    async def generate_embeddings(
        self,
        payload: SanitizedEmbeddingPayload,
    ) -> AdapterEmbeddingResult:
        self._require_verified_egress_payload(
            payload,
            expected_operation=AIOperationType.EMBEDDING,
            expected_cls=SanitizedEmbeddingPayload,
        )
        return await self._generate_embeddings(payload)

    async def rerank_documents(
        self,
        payload: SanitizedRerankPayload,
    ) -> AdapterRerankResult:
        self._require_verified_egress_payload(
            payload,
            expected_operation=AIOperationType.RERANKING,
            expected_cls=SanitizedRerankPayload,
        )
        return await self._rerank_documents(payload)

    async def extract_vision_ocr(
        self,
        payload: SanitizedVisionOCRPayload,
    ) -> AdapterVisionOCRResult:
        self._require_verified_egress_payload(
            payload,
            expected_operation=AIOperationType.VISION_OCR,
            expected_cls=SanitizedVisionOCRPayload,
        )
        return await self._extract_vision_ocr(payload)

    # ------------------------------------------------------------------
    # Subclass provider-implementation hooks (Stages 3.2+)
    # ------------------------------------------------------------------

    async def _generate_text(
        self,
        payload: SanitizedTextGenerationPayload,
    ) -> AdapterTextResult:
        raise ProviderOperationNotSupportedError(
            self._provider_id,
            AIOperationType.TEXT_GENERATION.value,
            request_id=payload.request_id,
        )

    async def _generate_with_usage(
        self,
        payload: SanitizedTextGenerationPayload,
    ) -> AdapterTextResult:
        raise ProviderOperationNotSupportedError(
            self._provider_id,
            AIOperationType.TEXT_GENERATION_WITH_USAGE.value,
            request_id=payload.request_id,
        )

    async def _stream_text(
        self,
        payload: SanitizedStreamGenerationPayload,
    ) -> AsyncIterator[AdapterStreamChunk]:
        raise ProviderOperationNotSupportedError(
            self._provider_id,
            AIOperationType.STREAM_GENERATION.value,
            request_id=payload.request_id,
        )
        yield  # pragma: no cover - keeps method typed as async generator

    async def _generate_embeddings(
        self,
        payload: SanitizedEmbeddingPayload,
    ) -> AdapterEmbeddingResult:
        raise ProviderOperationNotSupportedError(
            self._provider_id,
            AIOperationType.EMBEDDING.value,
            request_id=payload.request_id,
        )

    async def _rerank_documents(
        self,
        payload: SanitizedRerankPayload,
    ) -> AdapterRerankResult:
        raise ProviderOperationNotSupportedError(
            self._provider_id,
            AIOperationType.RERANKING.value,
            request_id=payload.request_id,
        )

    async def _extract_vision_ocr(
        self,
        payload: SanitizedVisionOCRPayload,
    ) -> AdapterVisionOCRResult:
        raise ProviderOperationNotSupportedError(
            self._provider_id,
            AIOperationType.VISION_OCR.value,
            request_id=payload.request_id,
        )
