"""Application-facing Universal AI Gateway Client (Stage 3.1).

Establishes the single standardized outbound AI boundary across:
- Text generation
- Generation with guaranteed usage metadata
- Streaming generation (sanitized before stream opens, strict completion state machine,
  incremental SHA-256, guaranteed `aclose()` on all termination paths, safe cancel/timeout)
- Embedding generation
- Document reranking
- Vision/OCR model inference (policy-bound `ImageTransmissionAuthorization` required)

Zero direct SDK fallbacks, zero raw prompt/response logging, zero premature receipts.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Optional, Sequence, Tuple

from app.modules.privacy_gateway.policy.schemas import PolicyRule
from app.modules.privacy_gateway.schemas import PrivacyRequestContext
from app.modules.privacy_gateway.service import PrivacyGateway

from .context import validate_egress_context
from .contracts import (
    AIOperationType,
    AdapterStreamChunk,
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
from .image_auth import ImageTransmissionAuthorizer
from .provenance import (
    PROVENANCE_PRODUCTION_READY,
    build_pre_adapter_provenance,
    build_verified_adapter_provenance,
    compute_content_sha256,
)
from .registry import _GATEWAY_DISPATCH_CAPABILITY, ProviderRegistry
from .telemetry import log_gateway_event
from app.core.observability.gateway import start_gateway_observation
from app.core.observability.sanitization import summarize_gateway_response

_SAFE_FINISH_REASON_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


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
        image_authorizer: Optional[ImageTransmissionAuthorizer] = None,
        image_auth_key: Optional[bytes] = None,
        attestation_ttl_seconds: int = 60,
        policy_loader: Optional[Callable[[PrivacyRequestContext], Awaitable[Sequence[PolicyRule]]]] = None,
    ) -> None:
        self._egress = PrivacyGatewayEgressEnforcer(
            privacy_gateway,
            image_authorizer=image_authorizer,
            image_auth_key=image_auth_key,
            attestation_ttl_seconds=attestation_ttl_seconds,
            policy_loader=policy_loader,
        )
        self._registry = registry
        self._registry._bind_to_gateway(
            self._egress._verify_and_consume_dispatch,
            gateway_instance_id=self._egress.instance_id,
            receipt_issuer=self._egress._issue_receipt_for_active_dispatch,
        )

    @property
    def egress(self) -> PrivacyGatewayEgressEnforcer:
        return self._egress

    def registered_providers(self) -> Tuple[str, ...]:
        return self._registry.registered_providers()

    async def generate_text(
        self,
        request: TextGenerationRequest,
        *,
        db: Optional[Any] = None,
    ) -> TextGenerationResponse:
        op = AIOperationType.TEXT_GENERATION
        ctx = validate_egress_context(request.context, operation=op.value)
        adapter = self._registry._resolve_for_gateway(
            request.target.provider_id,
            op,
            _dispatch_cap=_GATEWAY_DISPATCH_CAPABILITY,
            request_id=ctx.request_id,
        )
        sanitized = await self._egress.sanitize_text_request(request, operation=op, db=db, retain_scope=True)
        obs = start_gateway_observation(
            operation=op.value,
            context=ctx,
            target=request.target,
            request=request,
            egress=sanitized.egress_summary,
        )

        t0 = time.perf_counter()
        try:
            try:
                with self._egress._authorize_dispatch(sanitized):
                    raw_result = await adapter.generate_text(sanitized)
            except AIGatewayError as exc:
                obs.record_error(exc)
                raise
            except (asyncio.CancelledError, TimeoutError) as exc:
                obs.record_error(exc, cancelled=isinstance(exc, asyncio.CancelledError))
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
                obs.record_error(wrapped)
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
            provenance = build_verified_adapter_provenance(
                receipt=raw_result.receipt,
                context=ctx,
                expected_provider_id=request.target.provider_id,
                expected_model_id=raw_result.metadata.model_id,
                expected_sanitized_request_sha256=sanitized.sanitized_request_sha256,
                expected_response_text=raw_result.content,
                metadata=raw_result.metadata,
                receipt_crypto=self._egress.receipt_crypto,
                requires_output_receipt=bool(getattr(adapter, "requires_output_receipt", False)),
            )
            obs.record_success(
                metadata=raw_result.metadata,
                usage=raw_result.usage,
                finish_reason=raw_result.metadata.finish_reason,
                latency_ms=latency_ms,
                output_summary=summarize_gateway_response(
                    raw_result, obs.config, operation=op.value, omit_content=obs._omit_content
                ),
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
            restored_content = self._egress.restore_for_dispatch(sanitized, raw_result.content, ctx=ctx)
            return TextGenerationResponse(
                request_id=ctx.request_id,
                content=restored_content,
                metadata=raw_result.metadata,
                usage=raw_result.usage,
                egress=sanitized.egress_summary,
                provenance=provenance,
            )
        except Exception as exc:
            if not obs._failed and not obs._cancelled:
                obs.record_error(exc, cancelled=isinstance(exc, asyncio.CancelledError))
            raise
        finally:
            self._egress.release_scope(sanitized)
            obs.close()

    async def generate_with_usage(
        self,
        request: TextGenerationRequest,
        *,
        db: Optional[Any] = None,
    ) -> GenerationWithUsageResponse:
        op = AIOperationType.TEXT_GENERATION_WITH_USAGE
        ctx = validate_egress_context(request.context, operation=op.value)
        adapter = self._registry._resolve_for_gateway(
            request.target.provider_id,
            op,
            _dispatch_cap=_GATEWAY_DISPATCH_CAPABILITY,
            request_id=ctx.request_id,
        )
        sanitized = await self._egress.sanitize_text_request(request, operation=op, db=db, retain_scope=True)
        obs = start_gateway_observation(
            operation=op.value,
            context=ctx,
            target=request.target,
            request=request,
            egress=sanitized.egress_summary,
        )

        t0 = time.perf_counter()
        try:
            try:
                with self._egress._authorize_dispatch(sanitized):
                    raw_result = await adapter.generate_with_usage(sanitized)
            except AIGatewayError as exc:
                obs.record_error(exc)
                raise
            except (asyncio.CancelledError, TimeoutError) as exc:
                obs.record_error(exc, cancelled=isinstance(exc, asyncio.CancelledError))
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
                obs.record_error(wrapped)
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
            provenance = build_verified_adapter_provenance(
                receipt=raw_result.receipt,
                context=ctx,
                expected_provider_id=request.target.provider_id,
                expected_model_id=raw_result.metadata.model_id,
                expected_sanitized_request_sha256=sanitized.sanitized_request_sha256,
                expected_response_text=raw_result.content,
                metadata=raw_result.metadata,
                receipt_crypto=self._egress.receipt_crypto,
                requires_output_receipt=bool(getattr(adapter, "requires_output_receipt", False)),
            )
            obs.record_success(
                metadata=raw_result.metadata,
                usage=raw_result.usage,
                finish_reason=raw_result.metadata.finish_reason,
                latency_ms=latency_ms,
                output_summary=summarize_gateway_response(
                    raw_result, obs.config, operation=op.value, omit_content=obs._omit_content
                ),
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
            restored_content = self._egress.restore_for_dispatch(sanitized, raw_result.content, ctx=ctx)
            return GenerationWithUsageResponse(
                request_id=ctx.request_id,
                content=restored_content,
                metadata=raw_result.metadata,
                usage=raw_result.usage,
                egress=sanitized.egress_summary,
                provenance=provenance,
            )
        except Exception as exc:
            if not obs._failed and not obs._cancelled:
                obs.record_error(exc, cancelled=isinstance(exc, asyncio.CancelledError))
            raise
        finally:
            self._egress.release_scope(sanitized)
            obs.close()

    async def stream_text(
        self,
        request: StreamGenerationRequest,
        *,
        db: Optional[Any] = None,
    ) -> AsyncIterator[StreamEvent]:
        """Sanitize complete outbound request BEFORE opening stream; enforce strict completion."""
        op = AIOperationType.STREAM_GENERATION
        ctx = validate_egress_context(request.context, operation=op.value)
        adapter = self._registry._resolve_for_gateway(
            request.target.provider_id,
            op,
            _dispatch_cap=_GATEWAY_DISPATCH_CAPABILITY,
            request_id=ctx.request_id,
        )
        sanitized = await self._egress.sanitize_stream_request(request, db=db, retain_scope=True)
        obs = start_gateway_observation(
            operation=op.value,
            context=ctx,
            target=request.target,
            request=request,
            egress=sanitized.egress_summary,
        )

        stream_hasher = hashlib.sha256()
        stream_text_chunks: list[str] = []
        restore_active = self._egress.has_active_scope(sanitized)
        restore_buf = ""
        last_meta: Optional[ProviderResponseMetadata] = None
        last_usage = None
        final_finish_reason: Optional[str] = None
        saw_usage = False
        completed = False
        cancelled = False
        failed = False
        t0 = time.perf_counter()
        inner_stream: Optional[AsyncIterator[AdapterStreamChunk]] = None

        with self._egress._authorize_dispatch(sanitized):
            try:
                inner_stream = adapter.stream_text(sanitized)
                async for chunk in inner_stream:
                    if not isinstance(chunk, AdapterStreamChunk):
                        raise ProviderExecutionError(
                            "Provider stream emitted a malformed chunk object.",
                            request_id=ctx.request_id,
                            provider_id=request.target.provider_id,
                            model_id=request.target.model_id,
                            operation=op.value,
                        )
                    if completed:
                        msg = (
                            "Provider stream emitted duplicate completion event."
                            if chunk.kind == "complete"
                            else "Provider stream emitted event after completion."
                        )
                        raise ProviderExecutionError(
                            msg,
                            request_id=ctx.request_id,
                            provider_id=request.target.provider_id,
                            model_id=request.target.model_id,
                            operation=op.value,
                        )

                    if chunk.metadata is not None:
                        _verify_response_identity(
                            chunk.metadata,
                            target=request.target,
                            operation=op,
                            request_id=ctx.request_id,
                        )
                        last_meta = chunk.metadata

                    if chunk.kind == "delta":
                        if saw_usage:
                            raise ProviderExecutionError(
                                "Provider stream emitted delta after usage event.",
                                request_id=ctx.request_id,
                                provider_id=request.target.provider_id,
                                model_id=request.target.model_id,
                                operation=op.value,
                            )
                        if chunk.usage is not None or chunk.finish_reason is not None:
                            raise ProviderExecutionError(
                                "Provider stream delta event cannot carry usage or finish_reason.",
                                request_id=ctx.request_id,
                                provider_id=request.target.provider_id,
                                model_id=request.target.model_id,
                                operation=op.value,
                            )
                        if chunk.text_delta:
                            obs.mark_first_token()
                            stream_hasher.update(chunk.text_delta.encode("utf-8"))
                            stream_text_chunks.append(chunk.text_delta)
                        emit_delta = chunk.text_delta
                        if restore_active and chunk.text_delta:
                            restore_buf += chunk.text_delta
                            cut = len(restore_buf)
                            last_lt = restore_buf.rfind("<")
                            if last_lt != -1:
                                last_gt = restore_buf.rfind(">", last_lt)
                                if last_gt == -1 and (len(restore_buf) - last_lt) <= 72:
                                    cut = last_lt
                            if cut > 0:
                                ready = restore_buf[:cut]
                                restore_buf = restore_buf[cut:]
                                emit_delta = self._egress.restore_for_dispatch(sanitized, ready, ctx=ctx)
                            else:
                                emit_delta = ""
                        if emit_delta or not restore_active:
                            yield StreamEvent(
                                request_id=ctx.request_id,
                                kind="delta",
                                text_delta=emit_delta,
                                metadata=chunk.metadata,
                            )
                    elif chunk.kind == "usage":
                        if saw_usage:
                            raise ProviderExecutionError(
                                "Provider stream emitted duplicate usage event.",
                                request_id=ctx.request_id,
                                provider_id=request.target.provider_id,
                                model_id=request.target.model_id,
                                operation=op.value,
                            )
                        if chunk.usage is None or chunk.text_delta != "" or chunk.finish_reason is not None:
                            raise ProviderExecutionError(
                                "Provider stream emitted malformed usage event.",
                                request_id=ctx.request_id,
                                provider_id=request.target.provider_id,
                                model_id=request.target.model_id,
                                operation=op.value,
                            )
                        saw_usage = True
                        last_usage = chunk.usage
                        yield StreamEvent(
                            request_id=ctx.request_id,
                            kind="usage",
                            usage=chunk.usage,
                            metadata=chunk.metadata,
                        )
                    elif chunk.kind == "complete":
                        if chunk.text_delta != "":
                            raise ProviderExecutionError(
                                "Provider stream completion event cannot carry text_delta.",
                                request_id=ctx.request_id,
                                provider_id=request.target.provider_id,
                                model_id=request.target.model_id,
                                operation=op.value,
                            )
                        if chunk.metadata is None:
                            raise ProviderExecutionError(
                                "Provider stream completion event requires verified metadata.",
                                request_id=ctx.request_id,
                                provider_id=request.target.provider_id,
                                model_id=request.target.model_id,
                                operation=op.value,
                            )
                        if (
                            not isinstance(chunk.finish_reason, str)
                            or not _SAFE_FINISH_REASON_RE.fullmatch(chunk.finish_reason.strip())
                        ):
                            raise ProviderExecutionError(
                                "Provider stream completion event requires a valid finish_reason token.",
                                request_id=ctx.request_id,
                                provider_id=request.target.provider_id,
                                model_id=request.target.model_id,
                                operation=op.value,
                            )
                        if chunk.usage is not None:
                            if saw_usage:
                                raise ProviderExecutionError(
                                    "Provider stream completion event cannot supply duplicate usage.",
                                    request_id=ctx.request_id,
                                    provider_id=request.target.provider_id,
                                    model_id=request.target.model_id,
                                    operation=op.value,
                                )
                            saw_usage = True
                            last_usage = chunk.usage
                        completed = True
                        final_finish_reason = chunk.finish_reason.strip()
                        full_streamed_text = "".join(stream_text_chunks)
                        provenance = build_verified_adapter_provenance(
                            receipt=chunk.receipt,
                            context=ctx,
                            expected_provider_id=request.target.provider_id,
                            expected_model_id=chunk.metadata.model_id,
                            expected_sanitized_request_sha256=sanitized.sanitized_request_sha256,
                            expected_response_text=full_streamed_text,
                            metadata=chunk.metadata,
                            receipt_crypto=self._egress.receipt_crypto,
                            requires_output_receipt=bool(getattr(adapter, "requires_output_receipt", False)),
                        )
                        obs.record_success(
                            metadata=chunk.metadata,
                            usage=last_usage,
                            finish_reason=final_finish_reason,
                            latency_ms=(time.perf_counter() - t0) * 1000.0,
                            output_summary={
                                "operation": op.value,
                                "chunk_count": len(stream_text_chunks),
                                "output_char_length": len(full_streamed_text),
                            },
                            stream_text_preview=full_streamed_text,
                        )
                        if restore_active and restore_buf:
                            flushed = self._egress.restore_for_dispatch(sanitized, restore_buf, ctx=ctx)
                            restore_buf = ""
                            if flushed:
                                yield StreamEvent(
                                    request_id=ctx.request_id,
                                    kind="delta",
                                    text_delta=flushed,
                                    metadata=chunk.metadata,
                                )
                        yield StreamEvent(
                            request_id=ctx.request_id,
                            kind="complete",
                            usage=last_usage,
                            metadata=chunk.metadata,
                            finish_reason=final_finish_reason,
                            egress=sanitized.egress_summary,
                            provenance=provenance,
                        )
                    else:
                        raise ProviderExecutionError(
                            "Provider stream emitted unknown event kind.",
                            request_id=ctx.request_id,
                            provider_id=request.target.provider_id,
                            model_id=request.target.model_id,
                            operation=op.value,
                        )

                if not completed:
                    failed = True
                    log_gateway_event(
                        "stream_incomplete",
                        level=logging.ERROR,
                        request_id=ctx.request_id,
                        provider_id=request.target.provider_id,
                        model_id=request.target.model_id,
                        operation=op.value,
                        error_code="provider_execution_error",
                        stream_completed=False,
                        outcome="error",
                    )
                    err = ProviderExecutionError(
                        "Provider stream ended prematurely without a valid completion event.",
                        request_id=ctx.request_id,
                        provider_id=request.target.provider_id,
                        model_id=request.target.model_id,
                        operation=op.value,
                    )
                    obs.record_error(err)
                    raise err
            except asyncio.CancelledError as exc:
                cancelled = True
                obs.record_error(exc, cancelled=True)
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
            except TimeoutError as exc:
                failed = True
                obs.record_error(exc)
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
            except AIGatewayError as exc:
                failed = True
                obs.record_error(exc)
                raise
            except Exception as exc:
                failed = True
                wrapped = _wrap_provider_exception(exc, request_id=ctx.request_id, target=request.target, operation=op)
                obs.record_error(wrapped)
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
                if inner_stream is not None:
                    aclose = getattr(inner_stream, "aclose", None)
                    if callable(aclose):
                        try:
                            await aclose()
                        except Exception:
                            pass
                if not completed and not failed and not cancelled:
                    cancelled = True
                    obs.record_error("StreamClosedEarly", cancelled=True)
                self._egress.release_scope(sanitized)
                obs.close()
                if completed and not failed and not cancelled:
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
                        finish_reason=final_finish_reason,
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
        adapter = self._registry._resolve_for_gateway(
            request.target.provider_id,
            op,
            _dispatch_cap=_GATEWAY_DISPATCH_CAPABILITY,
            request_id=ctx.request_id,
        )
        sanitized = await self._egress.sanitize_embedding_request(request, db=db)
        obs = start_gateway_observation(
            operation=op.value,
            context=ctx,
            target=request.target,
            request=request,
            egress=sanitized.egress_summary,
        )

        t0 = time.perf_counter()
        try:
            try:
                with self._egress._authorize_dispatch(sanitized):
                    raw_result = await adapter.generate_embeddings(sanitized)
            except AIGatewayError as exc:
                obs.record_error(exc)
                raise
            except (asyncio.CancelledError, TimeoutError) as exc:
                obs.record_error(exc, cancelled=isinstance(exc, asyncio.CancelledError))
                raise
            except Exception as exc:
                wrapped = _wrap_provider_exception(exc, request_id=ctx.request_id, target=request.target, operation=op)
                obs.record_error(wrapped)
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
            latency_ms = raw_result.metadata.latency_ms or (time.perf_counter() - t0) * 1000.0
            provenance = build_pre_adapter_provenance(
                sanitized_request_sha256=sanitized.sanitized_request_sha256,
                response_content_sha256=None,
                metadata=raw_result.metadata,
            )
            obs.record_success(
                metadata=raw_result.metadata,
                usage=raw_result.usage,
                latency_ms=latency_ms,
                output_summary=summarize_gateway_response(
                    raw_result, obs.config, operation=op.value, omit_content=obs._omit_content
                ),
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
        except Exception as exc:
            if not obs._failed and not obs._cancelled:
                obs.record_error(exc, cancelled=isinstance(exc, asyncio.CancelledError))
            raise
        finally:
            obs.close()

    async def rerank_documents(
        self,
        request: RerankRequest,
        *,
        db: Optional[Any] = None,
    ) -> RerankResponse:
        op = AIOperationType.RERANKING
        ctx = validate_egress_context(request.context, operation=op.value)
        adapter = self._registry._resolve_for_gateway(
            request.target.provider_id,
            op,
            _dispatch_cap=_GATEWAY_DISPATCH_CAPABILITY,
            request_id=ctx.request_id,
        )
        sanitized = await self._egress.sanitize_rerank_request(request, db=db)
        obs = start_gateway_observation(
            operation=op.value,
            context=ctx,
            target=request.target,
            request=request,
            egress=sanitized.egress_summary,
        )

        t0 = time.perf_counter()
        try:
            try:
                with self._egress._authorize_dispatch(sanitized):
                    raw_result = await adapter.rerank_documents(sanitized)
            except AIGatewayError as exc:
                obs.record_error(exc)
                raise
            except (asyncio.CancelledError, TimeoutError) as exc:
                obs.record_error(exc, cancelled=isinstance(exc, asyncio.CancelledError))
                raise
            except Exception as exc:
                wrapped = _wrap_provider_exception(exc, request_id=ctx.request_id, target=request.target, operation=op)
                obs.record_error(wrapped)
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
            latency_ms = raw_result.metadata.latency_ms or (time.perf_counter() - t0) * 1000.0
            provenance = build_pre_adapter_provenance(
                sanitized_request_sha256=sanitized.sanitized_request_sha256,
                response_content_sha256=None,
                metadata=raw_result.metadata,
            )
            obs.record_success(
                metadata=raw_result.metadata,
                usage=raw_result.usage,
                latency_ms=latency_ms,
                output_summary=summarize_gateway_response(
                    raw_result, obs.config, operation=op.value, omit_content=obs._omit_content
                ),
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
        except Exception as exc:
            if not obs._failed and not obs._cancelled:
                obs.record_error(exc, cancelled=isinstance(exc, asyncio.CancelledError))
            raise
        finally:
            obs.close()

    async def extract_vision_ocr(
        self,
        request: VisionOCRRequest,
        *,
        db: Optional[Any] = None,
    ) -> VisionOCRResponse:
        op = AIOperationType.VISION_OCR
        ctx = validate_egress_context(request.context, operation=op.value)
        adapter = self._registry._resolve_for_gateway(
            request.target.provider_id,
            op,
            _dispatch_cap=_GATEWAY_DISPATCH_CAPABILITY,
            request_id=ctx.request_id,
        )
        sanitized = await self._egress.sanitize_vision_ocr_request(request, db=db)
        obs = start_gateway_observation(
            operation=op.value,
            context=ctx,
            target=request.target,
            request=request,
            egress=sanitized.egress_summary,
        )

        t0 = time.perf_counter()
        try:
            try:
                with self._egress._authorize_dispatch(sanitized):
                    raw_result = await adapter.extract_vision_ocr(sanitized)
            except AIGatewayError as exc:
                obs.record_error(exc)
                raise
            except (asyncio.CancelledError, TimeoutError) as exc:
                obs.record_error(exc, cancelled=isinstance(exc, asyncio.CancelledError))
                raise
            except Exception as exc:
                wrapped = _wrap_provider_exception(exc, request_id=ctx.request_id, target=request.target, operation=op)
                obs.record_error(wrapped)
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
            provenance = build_verified_adapter_provenance(
                receipt=raw_result.receipt,
                context=ctx,
                expected_provider_id=request.target.provider_id,
                expected_model_id=raw_result.metadata.model_id,
                expected_sanitized_request_sha256=sanitized.sanitized_request_sha256,
                expected_response_text=raw_result.extracted_text,
                metadata=raw_result.metadata,
                receipt_crypto=self._egress.receipt_crypto,
                requires_output_receipt=bool(getattr(adapter, "requires_output_receipt", False)),
            )
            obs.record_success(
                metadata=raw_result.metadata,
                usage=raw_result.usage,
                finish_reason=raw_result.metadata.finish_reason,
                latency_ms=latency_ms,
                output_summary=summarize_gateway_response(
                    raw_result, obs.config, operation=op.value, omit_content=obs._omit_content
                ),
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
        except Exception as exc:
            if not obs._failed and not obs._cancelled:
                obs.record_error(exc, cancelled=isinstance(exc, asyncio.CancelledError))
            raise
        finally:
            obs.close()
