"""Application-facing Universal AI Gateway Client (Stage 3.1).

Establishes the single standardized outbound AI boundary across:
- Text generation
- Generation with guaranteed usage metadata
- Streaming generation (sanitized before stream opens, incremental SHA-256, safe cancel)
- Embedding generation
- Document reranking
- Vision/OCR model inference

Zero direct SDK fallbacks, zero raw prompt/response logging, zero premature receipts.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from typing import Any, AsyncIterator, Optional

from app.modules.privacy_gateway.service import PrivacyGateway

from .context import validate_egress_context
from .contracts import (
    AIOperationType,
    EmbeddingRequest,
    EmbeddingResponse,
    GenerationWithUsageResponse,
    ProviderResponseMetadata,
    ProviderTargetConfig,
    RerankRequest,
    RerankResponse,
    StreamEvent,
    StreamGenerationRequest,
    TextGenerationRequest,
    TextGenerationResponse,
    VisionOCRRequest,
    VisionOCRResponse,
)
from .egress import PrivacyGatewayEgressEnforcer
from .exceptions import (
    AIGatewayError,
    ProviderExecutionError,
    ProviderIdentityMismatchError,
)
from .provenance import (
    PROVENANCE_PRODUCTION_READY,
    build_pre_adapter_provenance,
    compute_content_sha256,
)
from .registry import ProviderRegistry
from .telemetry import log_gateway_event


def _verify_response_identity(
    metadata: ProviderResponseMetadata,
    *,
    target: ProviderTargetConfig,
    operation: AIOperationType,
    request_id: str,
) -> None:
    """Reject responses reporting unexpected provider_id, model_id, or operation."""
    if metadata.provider_id != target.provider_id:
        raise ProviderIdentityMismatchError(
            "Provider response provider_id did not match requested adapter.",
            request_id=request_id,
            provider_id=target.provider_id,
            model_id=target.model_id,
            operation=operation.value,
        )
    allowed_models = {target.model_id, *target.options.fallback_models}
    if metadata.model_id not in allowed_models:
        raise ProviderIdentityMismatchError(
            "Provider response model_id was not authorized by target/fallback config.",
            request_id=request_id,
            provider_id=target.provider_id,
            model_id=target.model_id,
            operation=operation.value,
        )
    if metadata.operation != operation:
        raise ProviderIdentityMismatchError(
            "Provider response operation did not match invoked operation.",
            request_id=request_id,
            provider_id=target.provider_id,
            model_id=target.model_id,
            operation=operation.value,
        )


def _wrap_provider_exception(
    exc: Exception,
    *,
    request_id: str,
    target: ProviderTargetConfig,
    operation: AIOperationType,
) -> ProviderExecutionError:
    """Convert raw upstream exceptions into content-safe `ProviderExecutionError`."""
    status_code = getattr(exc, "status_code", None)
    if not isinstance(status_code, int):
        status_code = None
    retryable = bool(getattr(exc, "retryable", False))
    if status_code is not None and (status_code == 429 or status_code >= 500):
        retryable = True
    return ProviderExecutionError(
        f"External provider call failed ({type(exc).__name__}).",
        status_code=status_code,
        retryable=retryable,
        upstream_error_type=type(exc).__name__,
        request_id=request_id,
        provider_id=target.provider_id,
        model_id=target.model_id,
        operation=operation.value,
    )


class UniversalAIGatewayClient:
    """Single mandatory application-facing boundary for all external AI provider calls."""

    def __init__(
        self,
        *,
        privacy_gateway: PrivacyGateway,
        registry: ProviderRegistry,
    ) -> None:
        self.egress = PrivacyGatewayEgressEnforcer(privacy_gateway)
        self.registry = registry

    async def generate_text(
        self,
        request: TextGenerationRequest,
        *,
        db: Optional[Any] = None,
    ) -> TextGenerationResponse:
        op = AIOperationType.TEXT_GENERATION
        ctx = validate_egress_context(request.context, operation=op.value)
        adapter = self.registry.resolve(request.target.provider_id, op, request_id=ctx.request_id)
        sanitized = await self.egress.sanitize_text_request(request, operation=op, db=db)

        t0 = time.perf_counter()
        try:
            raw_result = await adapter.generate_text(sanitized)
        except AIGatewayError:
            raise
        except (asyncio.CancelledError, TimeoutError):
            log_gateway_event(
                "provider_interrupted",
                level=logging.WARNING,
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
                outcome="interrupted",
            )
            raise
        except Exception as exc:
            wrapped = _wrap_provider_exception(exc, request_id=ctx.request_id, target=request.target, operation=op)
            log_gateway_event(
                "provider_error",
                level=logging.ERROR,
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
                error_code=wrapped.code,
                error_type=wrapped.upstream_error_type,
                status_code=wrapped.status_code,
                retryable=wrapped.retryable,
                outcome="error",
            )
            raise wrapped from None

        _verify_response_identity(raw_result.metadata, target=request.target, operation=op, request_id=ctx.request_id)
        latency_ms = raw_result.metadata.latency_ms or (time.perf_counter() - t0) * 1000.0
        provenance = build_pre_adapter_provenance(
            sanitized_request_sha256=sanitized.sanitized_request_sha256,
            response_content_sha256=compute_content_sha256(raw_result.content),
            metadata=raw_result.metadata,
        )
        log_gateway_event(
            "provider_completed",
            request_id=ctx.request_id,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            session_id=ctx.session_id,
            agent_id=ctx.agent_id,
            provider_id=raw_result.metadata.provider_id,
            model_id=raw_result.metadata.model_id,
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=op.value,
            latency_ms=latency_ms,
            egress_latency_ms=sanitized.egress_summary.egress_latency_ms,
            detection_count=sanitized.egress_summary.detection_count,
            masked_count=sanitized.egress_summary.masked_count,
            redacted_count=sanitized.egress_summary.redacted_count,
            has_secrets=sanitized.egress_summary.has_secrets,
            persistent_mapping_used=sanitized.egress_summary.persistent_mapping_used,
            provenance_status=provenance.status.value,
            production_ready=PROVENANCE_PRODUCTION_READY,
            outcome="ok",
        )
        return TextGenerationResponse(
            request_id=ctx.request_id,
            content=raw_result.content,
            metadata=raw_result.metadata,
            usage=raw_result.usage,
            egress=sanitized.egress_summary,
            provenance=provenance,
        )

    async def generate_with_usage(
        self,
        request: TextGenerationRequest,
        *,
        db: Optional[Any] = None,
    ) -> GenerationWithUsageResponse:
        op = AIOperationType.TEXT_GENERATION_WITH_USAGE
        ctx = validate_egress_context(request.context, operation=op.value)
        adapter = self.registry.resolve(request.target.provider_id, op, request_id=ctx.request_id)
        sanitized = await self.egress.sanitize_text_request(request, operation=op, db=db)

        t0 = time.perf_counter()
        try:
            raw_result = await adapter.generate_with_usage(sanitized)
        except AIGatewayError:
            raise
        except (asyncio.CancelledError, TimeoutError):
            log_gateway_event(
                "provider_interrupted",
                level=logging.WARNING,
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
                outcome="interrupted",
            )
            raise
        except Exception as exc:
            wrapped = _wrap_provider_exception(exc, request_id=ctx.request_id, target=request.target, operation=op)
            log_gateway_event(
                "provider_error",
                level=logging.ERROR,
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
                error_code=wrapped.code,
                error_type=wrapped.upstream_error_type,
                status_code=wrapped.status_code,
                retryable=wrapped.retryable,
                outcome="error",
            )
            raise wrapped from None

        _verify_response_identity(raw_result.metadata, target=request.target, operation=op, request_id=ctx.request_id)
        if raw_result.usage is None:
            raise ProviderExecutionError(
                "Provider adapter did not supply required usage metadata.",
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
            )
        latency_ms = raw_result.metadata.latency_ms or (time.perf_counter() - t0) * 1000.0
        provenance = build_pre_adapter_provenance(
            sanitized_request_sha256=sanitized.sanitized_request_sha256,
            response_content_sha256=compute_content_sha256(raw_result.content),
            metadata=raw_result.metadata,
        )
        log_gateway_event(
            "provider_completed",
            request_id=ctx.request_id,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            session_id=ctx.session_id,
            agent_id=ctx.agent_id,
            provider_id=raw_result.metadata.provider_id,
            model_id=raw_result.metadata.model_id,
            operation=op.value,
            latency_ms=latency_ms,
            egress_latency_ms=sanitized.egress_summary.egress_latency_ms,
            prompt_tokens=raw_result.usage.prompt_tokens,
            completion_tokens=raw_result.usage.completion_tokens,
            total_tokens=raw_result.usage.total_tokens,
            detection_count=sanitized.egress_summary.detection_count,
            masked_count=sanitized.egress_summary.masked_count,
            redacted_count=sanitized.egress_summary.redacted_count,
            has_secrets=sanitized.egress_summary.has_secrets,
            provenance_status=provenance.status.value,
            production_ready=PROVENANCE_PRODUCTION_READY,
            outcome="ok",
        )
        return GenerationWithUsageResponse(
            request_id=ctx.request_id,
            content=raw_result.content,
            metadata=raw_result.metadata,
            usage=raw_result.usage,
            egress=sanitized.egress_summary,
            provenance=provenance,
        )

    async def stream_text(
        self,
        request: StreamGenerationRequest,
        *,
        db: Optional[Any] = None,
    ) -> AsyncIterator[StreamEvent]:
        """Sanitize complete outbound request BEFORE opening stream; preserve cancel & errors."""
        op = AIOperationType.STREAM_GENERATION
        ctx = validate_egress_context(request.context, operation=op.value)
        adapter = self.registry.resolve(request.target.provider_id, op, request_id=ctx.request_id)
        sanitized = await self.egress.sanitize_stream_request(request, db=db)

        stream_hasher = hashlib.sha256()
        last_meta: Optional[ProviderResponseMetadata] = None
        last_usage = None
        last_finish_reason: Optional[str] = None
        completed = False
        cancelled = False
        t0 = time.perf_counter()

        inner_stream = adapter.stream_text(sanitized)
        try:
            async for chunk in inner_stream:
                if chunk.metadata is not None:
                    _verify_response_identity(
                        chunk.metadata,
                        target=request.target,
                        operation=op,
                        request_id=ctx.request_id,
                    )
                    last_meta = chunk.metadata
                if chunk.usage is not None:
                    last_usage = chunk.usage
                if chunk.finish_reason is not None:
                    last_finish_reason = chunk.finish_reason

                if chunk.kind == "delta":
                    if chunk.text_delta:
                        stream_hasher.update(chunk.text_delta.encode("utf-8"))
                    yield StreamEvent(
                        request_id=ctx.request_id,
                        kind="delta",
                        text_delta=chunk.text_delta,
                        metadata=chunk.metadata,
                    )
                elif chunk.kind == "usage":
                    yield StreamEvent(
                        request_id=ctx.request_id,
                        kind="usage",
                        usage=chunk.usage,
                        metadata=chunk.metadata,
                    )
                elif chunk.kind == "complete":
                    completed = True
                    final_meta = last_meta or ProviderResponseMetadata(
                        provider_id=request.target.provider_id,
                        model_id=request.target.model_id,
                        operation=op,
                        finish_reason=last_finish_reason,
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                    provenance = build_pre_adapter_provenance(
                        sanitized_request_sha256=sanitized.sanitized_request_sha256,
                        response_content_sha256=stream_hasher.hexdigest(),
                        metadata=final_meta,
                    )
                    yield StreamEvent(
                        request_id=ctx.request_id,
                        kind="complete",
                        usage=last_usage,
                        metadata=final_meta,
                        finish_reason=last_finish_reason,
                        egress=sanitized.egress_summary,
                        provenance=provenance,
                    )
        except asyncio.CancelledError:
            cancelled = True
            log_gateway_event(
                "stream_cancelled",
                level=logging.INFO,
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
                stream_cancelled=True,
                stream_completed=False,
                outcome="cancelled",
            )
            raise
        except TimeoutError:
            log_gateway_event(
                "stream_timeout",
                level=logging.WARNING,
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
                stream_completed=False,
                outcome="timeout",
            )
            raise
        except AIGatewayError:
            raise
        except Exception as exc:
            wrapped = _wrap_provider_exception(exc, request_id=ctx.request_id, target=request.target, operation=op)
            log_gateway_event(
                "stream_error",
                level=logging.ERROR,
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
                error_code=wrapped.code,
                error_type=wrapped.upstream_error_type,
                status_code=wrapped.status_code,
                retryable=wrapped.retryable,
                stream_completed=False,
                outcome="error",
            )
            raise wrapped from None
        finally:
            aclose = getattr(inner_stream, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass
            if completed and not cancelled:
                log_gateway_event(
                    "stream_completed",
                    request_id=ctx.request_id,
                    tenant_id=ctx.tenant_id,
                    user_id=ctx.user_id,
                    session_id=ctx.session_id,
                    agent_id=ctx.agent_id,
                    provider_id=(last_meta.provider_id if last_meta else request.target.provider_id),
                    model_id=(last_meta.model_id if last_meta else request.target.model_id),
                    operation=op.value,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    egress_latency_ms=sanitized.egress_summary.egress_latency_ms,
                    stream_completed=True,
                    stream_cancelled=False,
                    provenance_status="unavailable_pre_adapter",
                    production_ready=PROVENANCE_PRODUCTION_READY,
                    outcome="ok",
                )

    async def generate_embeddings(
        self,
        request: EmbeddingRequest,
        *,
        db: Optional[Any] = None,
    ) -> EmbeddingResponse:
        op = AIOperationType.EMBEDDING
        ctx = validate_egress_context(request.context, operation=op.value)
        adapter = self.registry.resolve(request.target.provider_id, op, request_id=ctx.request_id)
        sanitized = await self.egress.sanitize_embedding_request(request, db=db)

        try:
            raw_result = await adapter.generate_embeddings(sanitized)
        except AIGatewayError:
            raise
        except (asyncio.CancelledError, TimeoutError):
            raise
        except Exception as exc:
            wrapped = _wrap_provider_exception(exc, request_id=ctx.request_id, target=request.target, operation=op)
            log_gateway_event(
                "provider_error",
                level=logging.ERROR,
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
                error_code=wrapped.code,
                error_type=wrapped.upstream_error_type,
                status_code=wrapped.status_code,
                retryable=wrapped.retryable,
                outcome="error",
            )
            raise wrapped from None

        _verify_response_identity(raw_result.metadata, target=request.target, operation=op, request_id=ctx.request_id)
        if len(raw_result.vectors) != len(request.texts):
            raise ProviderExecutionError(
                "Embedding adapter returned mismatched vector count.",
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
            )
        if request.expected_dimension is not None and raw_result.dimension != request.expected_dimension:
            raise ProviderExecutionError(
                "Embedding adapter returned unexpected vector dimension.",
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
            )
        provenance = build_pre_adapter_provenance(
            sanitized_request_sha256=sanitized.sanitized_request_sha256,
            response_content_sha256=None,
            metadata=raw_result.metadata,
        )
        log_gateway_event(
            "provider_completed",
            request_id=ctx.request_id,
            tenant_id=ctx.tenant_id,
            provider_id=raw_result.metadata.provider_id,
            model_id=raw_result.metadata.model_id,
            operation=op.value,
            vector_count=len(raw_result.vectors),
            detection_count=sanitized.egress_summary.detection_count,
            masked_count=sanitized.egress_summary.masked_count,
            redacted_count=sanitized.egress_summary.redacted_count,
            has_secrets=sanitized.egress_summary.has_secrets,
            provenance_status=provenance.status.value,
            production_ready=PROVENANCE_PRODUCTION_READY,
            outcome="ok",
        )
        return EmbeddingResponse(
            request_id=ctx.request_id,
            vectors=raw_result.vectors,
            dimension=raw_result.dimension,
            metadata=raw_result.metadata,
            usage=raw_result.usage,
            egress=sanitized.egress_summary,
            provenance=provenance,
        )

    async def rerank_documents(
        self,
        request: RerankRequest,
        *,
        db: Optional[Any] = None,
    ) -> RerankResponse:
        op = AIOperationType.RERANKING
        ctx = validate_egress_context(request.context, operation=op.value)
        adapter = self.registry.resolve(request.target.provider_id, op, request_id=ctx.request_id)
        sanitized = await self.egress.sanitize_rerank_request(request, db=db)

        try:
            raw_result = await adapter.rerank_documents(sanitized)
        except AIGatewayError:
            raise
        except (asyncio.CancelledError, TimeoutError):
            raise
        except Exception as exc:
            wrapped = _wrap_provider_exception(exc, request_id=ctx.request_id, target=request.target, operation=op)
            log_gateway_event(
                "provider_error",
                level=logging.ERROR,
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
                error_code=wrapped.code,
                error_type=wrapped.upstream_error_type,
                status_code=wrapped.status_code,
                retryable=wrapped.retryable,
                outcome="error",
            )
            raise wrapped from None

        _verify_response_identity(raw_result.metadata, target=request.target, operation=op, request_id=ctx.request_id)
        for item in raw_result.results:
            if item.original_index >= len(request.documents):
                raise ProviderExecutionError(
                    "Reranker adapter returned out-of-bounds document index.",
                    request_id=ctx.request_id,
                    provider_id=request.target.provider_id,
                    model_id=request.target.model_id,
                    operation=op.value,
                )
        provenance = build_pre_adapter_provenance(
            sanitized_request_sha256=sanitized.sanitized_request_sha256,
            response_content_sha256=None,
            metadata=raw_result.metadata,
        )
        log_gateway_event(
            "provider_completed",
            request_id=ctx.request_id,
            tenant_id=ctx.tenant_id,
            provider_id=raw_result.metadata.provider_id,
            model_id=raw_result.metadata.model_id,
            operation=op.value,
            document_count=len(request.documents),
            detection_count=sanitized.egress_summary.detection_count,
            masked_count=sanitized.egress_summary.masked_count,
            redacted_count=sanitized.egress_summary.redacted_count,
            has_secrets=sanitized.egress_summary.has_secrets,
            provenance_status=provenance.status.value,
            production_ready=PROVENANCE_PRODUCTION_READY,
            outcome="ok",
        )
        return RerankResponse(
            request_id=ctx.request_id,
            results=raw_result.results,
            metadata=raw_result.metadata,
            usage=raw_result.usage,
            egress=sanitized.egress_summary,
            provenance=provenance,
        )

    async def extract_vision_ocr(
        self,
        request: VisionOCRRequest,
        *,
        db: Optional[Any] = None,
    ) -> VisionOCRResponse:
        op = AIOperationType.VISION_OCR
        ctx = validate_egress_context(request.context, operation=op.value)
        adapter = self.registry.resolve(request.target.provider_id, op, request_id=ctx.request_id)
        sanitized = await self.egress.sanitize_vision_ocr_request(request, db=db)

        try:
            raw_result = await adapter.extract_vision_ocr(sanitized)
        except AIGatewayError:
            raise
        except (asyncio.CancelledError, TimeoutError):
            raise
        except Exception as exc:
            wrapped = _wrap_provider_exception(exc, request_id=ctx.request_id, target=request.target, operation=op)
            log_gateway_event(
                "provider_error",
                level=logging.ERROR,
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
                error_code=wrapped.code,
                error_type=wrapped.upstream_error_type,
                status_code=wrapped.status_code,
                retryable=wrapped.retryable,
                outcome="error",
            )
            raise wrapped from None

        _verify_response_identity(raw_result.metadata, target=request.target, operation=op, request_id=ctx.request_id)
        provenance = build_pre_adapter_provenance(
            sanitized_request_sha256=sanitized.sanitized_request_sha256,
            response_content_sha256=compute_content_sha256(raw_result.extracted_text),
            metadata=raw_result.metadata,
        )
        log_gateway_event(
            "provider_completed",
            request_id=ctx.request_id,
            tenant_id=ctx.tenant_id,
            provider_id=raw_result.metadata.provider_id,
            model_id=raw_result.metadata.model_id,
            operation=op.value,
            image_size_bytes=len(request.image_bytes),
            detection_count=sanitized.egress_summary.detection_count,
            masked_count=sanitized.egress_summary.masked_count,
            redacted_count=sanitized.egress_summary.redacted_count,
            has_secrets=sanitized.egress_summary.has_secrets,
            provenance_status=provenance.status.value,
            production_ready=PROVENANCE_PRODUCTION_READY,
            outcome="ok",
        )
        return VisionOCRResponse(
            request_id=ctx.request_id,
            extracted_text=raw_result.extracted_text,
            metadata=raw_result.metadata,
            usage=raw_result.usage,
            egress=sanitized.egress_summary,
            provenance=provenance,
        )
