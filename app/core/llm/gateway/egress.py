"""Mandatory fail-closed Privacy Gateway egress enforcer (Stage 3.1).

Executes the exact non-bypassable outbound pipeline before ANY provider adapter is called:
1. Validate explicit PrivacyRequestContext (all 5 identity fields required).
2. Verify Privacy Gateway is present, enabled, fail-closed, and enforcing secret redaction.
3. Enforce persistent-mapping DB requirement whenever configured or requested.
4. Detect sensitive entities locally, evaluate deterministic policy, redact secrets,
   apply policy-approved masking/tokenization/generalization, and persist encrypted mappings
   across ALL outbound text fields under a single shared RequestMappingScope.
5. Build an immutable `Sanitized*Payload` with a canonical SHA-256 request digest.
6. Fail closed on ANY policy rejection, detection/transform error, or persistence failure.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, List, Optional, Sequence, Tuple

from app.modules.privacy_gateway.exceptions import (
    PrivacyApprovalRequiredError,
    PrivacyBlockedError,
    PrivacyConfigurationError,
    PrivacyGatewayError,
)
from app.modules.privacy_gateway.schemas import PrivacyRequestContext, SanitizationResult
from app.modules.privacy_gateway.service import PrivacyGateway

from .context import validate_egress_context
from .contracts import (
    AIOperationType,
    ChatMessage,
    EgressSanitizationSummary,
    ProviderTargetConfig,
    SanitizedEmbeddingPayload,
    SanitizedRerankPayload,
    SanitizedStreamGenerationPayload,
    SanitizedTextGenerationPayload,
    SanitizedVisionOCRPayload,
    EmbeddingRequest,
    RerankRequest,
    StreamGenerationRequest,
    TextGenerationRequest,
    VisionOCRRequest,
)
from .exceptions import EgressEnforcementError
from .telemetry import log_gateway_event


def _canonical_request_digest(
    *,
    operation: AIOperationType,
    target: ProviderTargetConfig,
    parts: Sequence[Any],
) -> str:
    canonical = json.dumps(
        {
            "v": 1,
            "operation": operation.value,
            "provider_id": target.provider_id,
            "model_id": target.model_id,
            "parts": list(parts),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class PrivacyGatewayEgressEnforcer:
    """Centralized, non-bypassable egress gate sitting ahead of every `ProviderAdapter`."""

    def __init__(self, privacy_gateway: PrivacyGateway) -> None:
        if privacy_gateway is None or not isinstance(privacy_gateway, PrivacyGateway):
            raise EgressEnforcementError(
                "A valid PrivacyGateway instance is required for outbound AI egress enforcement.",
                privacy_code="missing_privacy_gateway",
            )
        self._gateway = privacy_gateway

    def _assert_gateway_fail_closed(
        self,
        *,
        ctx: PrivacyRequestContext,
        target: ProviderTargetConfig,
        operation: AIOperationType,
        require_persistent_mapping: bool,
        db: Optional[Any],
    ) -> None:
        cfg = self._gateway.config
        if not cfg.enabled or not cfg.fail_closed or not cfg.enforce_secret_redaction:
            raise EgressEnforcementError(
                "Privacy Gateway security invariants are disabled; outbound AI request rejected.",
                privacy_code="privacy_gateway_disabled",
                request_id=ctx.request_id,
                provider_id=target.provider_id,
                model_id=target.model_id,
                operation=operation.value,
            )
        if (require_persistent_mapping or cfg.persistent_mappings_enabled) and db is None:
            raise EgressEnforcementError(
                "Persistent mapping storage is required for this outbound request but no DB session was provided.",
                privacy_code="persistent_mapping_required",
                request_id=ctx.request_id,
                provider_id=target.provider_id,
                model_id=target.model_id,
                operation=operation.value,
            )
        if require_persistent_mapping and not cfg.persistent_mappings_enabled:
            raise EgressEnforcementError(
                "Caller requested persistent mapping enforcement, but persistent_mappings_enabled is False.",
                privacy_code="persistent_mapping_disabled",
                request_id=ctx.request_id,
                provider_id=target.provider_id,
                model_id=target.model_id,
                operation=operation.value,
            )

    async def _sanitize_sequence(
        self,
        texts: Sequence[str],
        *,
        ctx: PrivacyRequestContext,
        target: ProviderTargetConfig,
        operation: AIOperationType,
        require_persistent_mapping: bool,
        db: Optional[Any],
    ) -> Tuple[List[str], EgressSanitizationSummary]:
        t0 = time.perf_counter()
        self._assert_gateway_fail_closed(
            ctx=ctx,
            target=target,
            operation=operation,
            require_persistent_mapping=require_persistent_mapping,
            db=db,
        )

        scope = self._gateway.new_scope(ctx)
        sanitized_texts: List[str] = []
        detection_count = 0
        masked_count = 0
        redacted_count = 0
        has_secrets = False
        has_sensitive = False
        persistent_ids: List[str] = []

        try:
            for raw_item in texts:
                if raw_item == "":
                    sanitized_texts.append("")
                    continue
                res: SanitizationResult
                res, scope = await self._gateway.sanitize_async(
                    raw_item,
                    db=db,
                    context=ctx,
                    scope=scope,
                    allow_ephemeral_only=False,
                )
                sanitized_texts.append(res.sanitized_text)
                detection_count += len(res.detections)
                masked_count += res.masked_count
                redacted_count += res.redacted_count
                has_secrets = has_secrets or res.has_secrets
                has_sensitive = has_sensitive or res.has_sensitive_data
                if res.persistent_session_id and res.persistent_session_id not in persistent_ids:
                    persistent_ids.append(res.persistent_session_id)
        except PrivacyBlockedError as exc:
            log_gateway_event(
                "egress_blocked",
                request_id=ctx.request_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                session_id=ctx.session_id,
                agent_id=ctx.agent_id,
                provider_id=target.provider_id,
                model_id=target.model_id,
                operation=operation.value,
                privacy_code=exc.code,
                policy_id=exc.policy_id,
                outcome="blocked",
            )
            raise EgressEnforcementError(
                "Outbound AI request blocked by privacy policy.",
                privacy_code=exc.code,
                policy_id=exc.policy_id,
                request_id=ctx.request_id,
                provider_id=target.provider_id,
                model_id=target.model_id,
                operation=operation.value,
            ) from exc
        except PrivacyApprovalRequiredError as exc:
            log_gateway_event(
                "egress_approval_required",
                request_id=ctx.request_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                session_id=ctx.session_id,
                agent_id=ctx.agent_id,
                provider_id=target.provider_id,
                model_id=target.model_id,
                operation=operation.value,
                privacy_code=exc.code,
                policy_id=exc.policy_id,
                outcome="approval_required",
            )
            raise EgressEnforcementError(
                "Outbound AI request requires explicit privacy approval.",
                privacy_code=exc.code,
                policy_id=exc.policy_id,
                required_role=exc.required_role,
                request_id=ctx.request_id,
                provider_id=target.provider_id,
                model_id=target.model_id,
                operation=operation.value,
            ) from exc
        except (PrivacyGatewayError, PrivacyConfigurationError) as exc:
            log_gateway_event(
                "egress_failed_closed",
                request_id=ctx.request_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                session_id=ctx.session_id,
                agent_id=ctx.agent_id,
                provider_id=target.provider_id,
                model_id=target.model_id,
                operation=operation.value,
                privacy_code=exc.code,
                error_type=type(exc).__name__,
                outcome="denied",
            )
            raise EgressEnforcementError(
                f"Privacy Gateway egress enforcement failed closed ({exc.code}).",
                privacy_code=exc.code,
                request_id=ctx.request_id,
                provider_id=target.provider_id,
                model_id=target.model_id,
                operation=operation.value,
            ) from exc
        except Exception as exc:
            log_gateway_event(
                "egress_failed_closed",
                request_id=ctx.request_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                session_id=ctx.session_id,
                agent_id=ctx.agent_id,
                provider_id=target.provider_id,
                model_id=target.model_id,
                operation=operation.value,
                privacy_code="unexpected_egress_error",
                error_type=type(exc).__name__,
                outcome="denied",
            )
            raise EgressEnforcementError(
                f"Privacy Gateway egress enforcement failed closed ({type(exc).__name__}).",
                privacy_code="unexpected_egress_error",
                request_id=ctx.request_id,
                provider_id=target.provider_id,
                model_id=target.model_id,
                operation=operation.value,
            ) from exc
        finally:
            scope.clear()

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        summary = EgressSanitizationSummary(
            request_id=ctx.request_id,
            operation=operation,
            sanitized_request_sha256="0" * 64,  # Replaced immediately with canonical payload hash
            detection_count=detection_count,
            masked_count=masked_count,
            redacted_count=redacted_count,
            has_secrets=has_secrets,
            has_sensitive_data=has_sensitive,
            persistent_mapping_used=bool(persistent_ids),
            persistent_session_ids=tuple(persistent_ids),
            egress_latency_ms=elapsed_ms,
        )
        return sanitized_texts, summary

    async def sanitize_text_request(
        self,
        request: TextGenerationRequest,
        *,
        operation: AIOperationType,
        db: Optional[Any] = None,
    ) -> SanitizedTextGenerationPayload:
        ctx = validate_egress_context(request.context, operation=operation.value)
        sanitized_contents, raw_summary = await self._sanitize_sequence(
            [m.content for m in request.messages],
            ctx=ctx,
            target=request.target,
            operation=operation,
            require_persistent_mapping=request.require_persistent_mapping,
            db=db,
        )
        sanitized_messages = tuple(
            ChatMessage(
                role=orig.role,
                content=clean,
                name=orig.name,
                tool_call_id=orig.tool_call_id,
            )
            for orig, clean in zip(request.messages, sanitized_contents)
        )
        digest = _canonical_request_digest(
            operation=operation,
            target=request.target,
            parts=[{"role": m.role, "content": m.content} for m in sanitized_messages],
        )
        summary = raw_summary.model_copy(update={"sanitized_request_sha256": digest})
        return SanitizedTextGenerationPayload(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=operation,
            target=request.target,
            sanitized_request_sha256=digest,
            egress_summary=summary,
            messages=sanitized_messages,
        )

    async def sanitize_stream_request(
        self,
        request: StreamGenerationRequest,
        *,
        db: Optional[Any] = None,
    ) -> SanitizedStreamGenerationPayload:
        ctx = validate_egress_context(
            request.context,
            operation=AIOperationType.STREAM_GENERATION.value,
        )
        sanitized_contents, raw_summary = await self._sanitize_sequence(
            [m.content for m in request.messages],
            ctx=ctx,
            target=request.target,
            operation=AIOperationType.STREAM_GENERATION,
            require_persistent_mapping=request.require_persistent_mapping,
            db=db,
        )
        sanitized_messages = tuple(
            ChatMessage(
                role=orig.role,
                content=clean,
                name=orig.name,
                tool_call_id=orig.tool_call_id,
            )
            for orig, clean in zip(request.messages, sanitized_contents)
        )
        digest = _canonical_request_digest(
            operation=AIOperationType.STREAM_GENERATION,
            target=request.target,
            parts=[{"role": m.role, "content": m.content} for m in sanitized_messages],
        )
        summary = raw_summary.model_copy(update={"sanitized_request_sha256": digest})
        return SanitizedStreamGenerationPayload(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=AIOperationType.STREAM_GENERATION,
            target=request.target,
            sanitized_request_sha256=digest,
            egress_summary=summary,
            messages=sanitized_messages,
        )

    async def sanitize_embedding_request(
        self,
        request: EmbeddingRequest,
        *,
        db: Optional[Any] = None,
    ) -> SanitizedEmbeddingPayload:
        ctx = validate_egress_context(request.context, operation=AIOperationType.EMBEDDING.value)
        sanitized_texts, raw_summary = await self._sanitize_sequence(
            request.texts,
            ctx=ctx,
            target=request.target,
            operation=AIOperationType.EMBEDDING,
            require_persistent_mapping=request.require_persistent_mapping,
            db=db,
        )
        digest = _canonical_request_digest(
            operation=AIOperationType.EMBEDDING,
            target=request.target,
            parts=sanitized_texts,
        )
        summary = raw_summary.model_copy(update={"sanitized_request_sha256": digest})
        return SanitizedEmbeddingPayload(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=AIOperationType.EMBEDDING,
            target=request.target,
            sanitized_request_sha256=digest,
            egress_summary=summary,
            texts=tuple(sanitized_texts),
            is_query=request.is_query,
            expected_dimension=request.expected_dimension,
            max_text_length=request.max_text_length,
        )

    async def sanitize_rerank_request(
        self,
        request: RerankRequest,
        *,
        db: Optional[Any] = None,
    ) -> SanitizedRerankPayload:
        ctx = validate_egress_context(request.context, operation=AIOperationType.RERANKING.value)
        sanitized_all, raw_summary = await self._sanitize_sequence(
            [request.query, *request.documents],
            ctx=ctx,
            target=request.target,
            operation=AIOperationType.RERANKING,
            require_persistent_mapping=request.require_persistent_mapping,
            db=db,
        )
        sanitized_query = sanitized_all[0]
        sanitized_docs = tuple(sanitized_all[1:])
        digest = _canonical_request_digest(
            operation=AIOperationType.RERANKING,
            target=request.target,
            parts=[sanitized_query, *sanitized_docs],
        )
        summary = raw_summary.model_copy(update={"sanitized_request_sha256": digest})
        return SanitizedRerankPayload(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=AIOperationType.RERANKING,
            target=request.target,
            sanitized_request_sha256=digest,
            egress_summary=summary,
            query=sanitized_query,
            documents=sanitized_docs,
            top_n=min(request.top_n, len(sanitized_docs)),
        )

    async def sanitize_vision_ocr_request(
        self,
        request: VisionOCRRequest,
        *,
        db: Optional[Any] = None,
    ) -> SanitizedVisionOCRPayload:
        ctx = validate_egress_context(request.context, operation=AIOperationType.VISION_OCR.value)
        if not request.allow_external_image_transmission:
            raise EgressEnforcementError(
                "External image transmission requires explicit policy approval (allow_external_image_transmission=True).",
                privacy_code="external_image_transmission_denied",
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=AIOperationType.VISION_OCR.value,
            )
        sanitized_instructions, raw_summary = await self._sanitize_sequence(
            [request.instruction],
            ctx=ctx,
            target=request.target,
            operation=AIOperationType.VISION_OCR,
            require_persistent_mapping=request.require_persistent_mapping,
            db=db,
        )
        image_sha256 = hashlib.sha256(request.image_bytes).hexdigest()
        digest = _canonical_request_digest(
            operation=AIOperationType.VISION_OCR,
            target=request.target,
            parts=[sanitized_instructions[0], request.mime_type, image_sha256],
        )
        summary = raw_summary.model_copy(update={"sanitized_request_sha256": digest})
        return SanitizedVisionOCRPayload(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=AIOperationType.VISION_OCR,
            target=request.target,
            sanitized_request_sha256=digest,
            egress_summary=summary,
            image_bytes=request.image_bytes,
            mime_type=request.mime_type,
            instruction=sanitized_instructions[0],
        )
