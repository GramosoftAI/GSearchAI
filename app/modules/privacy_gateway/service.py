"""Standalone Privacy Gateway Phase 1 service facade.

Coordinates offline local detection, deterministic masking vs irreversible secret
redaction, request-scoped in-memory mapping, and fail-closed safety guarantees.
"""

from __future__ import annotations

import logging
import time
from typing import Iterable, List, Optional, Tuple

from .config import PrivacyGatewayConfig
from .detector import SensitiveDataDetector
from .exceptions import (
    PrivacyConfigurationError,
    PrivacyGatewayError,
    PrivacyRestorationError,
    PrivacyTransformationError,
)
from .schemas import (
    EntityDetection,
    PrivacyRequestContext,
    RestorationPolicy,
    RestorationResult,
    SanitizationResult,
    TransformMode,
    is_secret_entity,
)
from .transforms import (
    IrreversibleRedactor,
    PlaceholderMasker,
    RequestMappingScope,
    RestorationAuthorizer,
)

logger = logging.getLogger(__name__)


class PrivacyGateway:
    """Centralized, reusable Phase 1 Privacy Gateway engine."""

    def __init__(self, config: Optional[PrivacyGatewayConfig] = None) -> None:
        self.config = config or PrivacyGatewayConfig()
        self.detector = SensitiveDataDetector(self.config)
        self.redactor = IrreversibleRedactor(
            secret_label=self.config.secret_redaction_label,
            generic_template=self.config.generic_redaction_template,
        )
        self.masker = PlaceholderMasker(
            redactor=self.redactor,
            enforce_secret_redaction=self.config.enforce_secret_redaction,
        )

    def warmup(self) -> None:
        """Eagerly load offline NER models so runtime sanitization latency is minimal."""
        self.detector.warmup()

    def _require_enabled(self) -> None:
        """Fail closed whenever Privacy Gateway is disabled in configuration."""
        if not self.config.enabled:
            raise PrivacyConfigurationError(
                "Privacy Gateway is disabled; fail-closed enforcement blocks unsanitized processing."
            )

    @staticmethod
    def _validate_scope_identity(scope: RequestMappingScope, ctx: PrivacyRequestContext) -> None:
        """Ensure an existing RequestMappingScope matches all request identity attributes."""
        if scope.is_closed:
            raise PrivacyTransformationError("Cannot reuse a closed mapping scope.")
        for field in ("request_id", "tenant_id", "user_id", "session_id", "agent_id"):
            if getattr(scope, field) != getattr(ctx, field):
                raise PrivacyTransformationError(
                    f"Context {field} must match supplied RequestMappingScope."
                )

    def detect(
        self,
        text: str,
        *,
        context: Optional[PrivacyRequestContext] = None,
    ) -> List[EntityDetection]:
        """Run local sensitive entity detection only (zero external calls)."""
        self._require_enabled()
        return self.detector.detect(text, context=context)

    def new_scope(self, context: Optional[PrivacyRequestContext] = None) -> RequestMappingScope:
        """Create an isolated request-scoped in-memory mapping container."""
        ctx = context or PrivacyRequestContext()
        return RequestMappingScope(
            request_id=ctx.request_id,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            session_id=ctx.session_id,
            agent_id=ctx.agent_id,
        )

    def sanitize(
        self,
        text: str,
        *,
        context: Optional[PrivacyRequestContext] = None,
        mode: Optional[TransformMode] = None,
        scope: Optional[RequestMappingScope] = None,
    ) -> Tuple[SanitizationResult, RequestMappingScope]:
        """Detect and sanitize `text` cleanly, failing closed on any internal error.

        Returns `(SanitizationResult, RequestMappingScope)`. Caller owns the scope
        lifetime and must never persist or log its internal plaintext values.
        """
        t_start = time.perf_counter()
        self._require_enabled()
        ctx = context or PrivacyRequestContext()
        effective_mode = mode or ctx.transform_mode or self.config.default_transform_mode
        if scope is not None:
            self._validate_scope_identity(scope, ctx)
            active_scope = scope
        else:
            active_scope = self.new_scope(ctx)

        try:
            detections = self.detector.detect(text, context=ctx)
            if effective_mode == TransformMode.REDACT:
                active_scope.reserve_existing_placeholders(text)
                result = self.redactor.redact(text, detections, context=ctx)
                result = result.model_copy(update={"request_id": active_scope.request_id})
            else:
                result = self.masker.mask(text, detections, active_scope, context=ctx)

            self._verify_sanitization_invariants(detections, result, active_scope)

            elapsed_ms = (time.perf_counter() - t_start) * 1000.0
            result = result.model_copy(update={"processing_time_ms": elapsed_ms})
            logger.debug("PrivacyGateway sanitized payload: %s", result.summary())
            return result, active_scope
        except PrivacyGatewayError:
            raise
        except Exception as exc:
            # Fail closed: never leak original text after a transformation error
            logger.error("PrivacyGateway failed closed (%s).", type(exc).__name__)
            raise PrivacyTransformationError(
                f"Privacy sanitization failed closed ({type(exc).__name__})."
            ) from exc

    def mask(
        self,
        text: str,
        *,
        context: Optional[PrivacyRequestContext] = None,
        scope: Optional[RequestMappingScope] = None,
    ) -> Tuple[SanitizationResult, RequestMappingScope]:
        """Mask eligible PII with request-scoped placeholders and redact secrets."""
        return self.sanitize(text, context=context, mode=TransformMode.MASK, scope=scope)

    def redact(
        self,
        text: str,
        *,
        context: Optional[PrivacyRequestContext] = None,
    ) -> SanitizationResult:
        """Apply irreversible redaction across all detected PII and secrets."""
        result, _ = self.sanitize(text, context=context, mode=TransformMode.REDACT)
        return result

    def restore(
        self,
        text: str,
        scope: RequestMappingScope,
        *,
        context: PrivacyRequestContext,
        allowed_placeholders: Optional[Iterable[str]] = None,
        authorizer: Optional[RestorationAuthorizer] = None,
    ) -> RestorationResult:
        """Default-deny authorized restoration of non-secret placeholders inside a single request scope."""
        self._require_enabled()
        if context is None:
            raise PrivacyRestorationError("Restoration requires a valid PrivacyRequestContext.")
        if authorizer is None or not callable(authorizer):
            raise PrivacyRestorationError(
                "Explicit restoration authorizer callback is required (default-deny)."
            )
        return scope.restore_text(
            text,
            request_id=context.request_id,
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            session_id=context.session_id,
            agent_id=context.agent_id,
            allowed_placeholders=allowed_placeholders,
            authorizer=authorizer,
            context=context,
        )

    @staticmethod
    def _verify_sanitization_invariants(
        detections: List[EntityDetection],
        result: SanitizationResult,
        scope: RequestMappingScope,
    ) -> None:
        """Fail-closed post-transform verification ensuring zero unredacted secrets or corrupted spans."""
        if len(result.transformations) != len(detections):
            raise PrivacyTransformationError(
                "Sanitization cardinality invariant violated; failing closed."
            )

        prev_new_end = 0
        for det, tr in zip(detections, result.transformations):
            if tr.transformed_start < prev_new_end or tr.transformed_end <= tr.transformed_start:
                raise PrivacyTransformationError(
                    "Transformed offset invariant violated; failing closed."
                )
            if not tr.replacement or result.sanitized_text[tr.transformed_start : tr.transformed_end] != tr.replacement:
                raise PrivacyTransformationError(
                    "Transformed slice mismatch; failing closed."
                )
            if is_secret_entity(det) and (
                tr.mode != TransformMode.REDACT or tr.restoration_policy != RestorationPolicy.NEVER_RESTORE
            ):
                raise PrivacyTransformationError(
                    "Secret detection attempted reversible transform; failing closed."
                )
            prev_new_end = tr.transformed_end

        if any(is_secret_entity(m) for m in scope.metadata_list()):
            raise PrivacyTransformationError(
                "Secret entity leaked into mapping scope; failing closed."
            )
