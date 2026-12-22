"""Centralized Privacy Gateway facade (Phases 1 & 2).

Coordinates:
- Offline local detection (Regex, Secrets, Presidio/spaCy NER, Custom)
- Deterministic Policy Engine with immutable mandatory global floor
- Request-scoped CSPRNG masking, irreversible redaction, scoped tokenization & generalization
- Optional envelope-encrypted PostgreSQL mapping persistence with TTL, key rotation & RLS
- Default-deny controlled restoration & plaintext-free audit events
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import re
import time
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy.ext.asyncio import AsyncSession

from .audit import PrivacyAuditService
from .config import PrivacyGatewayConfig
from .crypto import EnvelopeCryptoService
from .detector import SensitiveDataDetector
from .exceptions import (
    PrivacyApprovalRequiredError,
    PrivacyBlockedError,
    PrivacyConfigurationError,
    PrivacyGatewayError,
    PrivacyMappingError,
    PrivacyRestorationError,
    PrivacyTransformationError,
)
from .mapping import (
    AuthorizerCallback,
    PersistentMappingRepository,
    PolicyRepository,
    UnmaskAuthorizer,
)
from .mapping.repository import PersistentMappingInput
from .policy import PolicyAction, PolicyEngine, PolicyEvaluationResult, PolicyRule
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
    PolicyAwareTransformer,
    RequestMappingScope,
    RestorationAuthorizer,
)

logger = logging.getLogger(__name__)

_LITERAL_GW_TOKEN_RE = re.compile(r"<([A-Z][A-Z0-9_]{1,40})_gw_[0-9a-f]{12}>")


class PrivacyGateway:
    """Centralized, reusable Enterprise LLM Privacy Gateway engine (Phases 1 & 2)."""

    def __init__(
        self,
        config: Optional[PrivacyGatewayConfig] = None,
        *,
        policy_engine: Optional[PolicyEngine] = None,
        global_mandatory_rules: Sequence[PolicyRule] = (),
    ) -> None:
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
        self.crypto = EnvelopeCryptoService(self.config)
        self.policy_engine = policy_engine or PolicyEngine(
            global_mandatory_rules=global_mandatory_rules
        )
        self.policy_transformer = PolicyAwareTransformer(
            redactor=self.redactor,
            crypto=self.crypto,
        )
        self.policy_repository = PolicyRepository()
        self.mapping_repository = PersistentMappingRepository(self.config, crypto=self.crypto)
        self.audit_service = PrivacyAuditService()
        self.unmask_authorizer = UnmaskAuthorizer(
            self.config,
            repository=self.mapping_repository,
            crypto=self.crypto,
            audit_service=self.audit_service,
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
        policy_rules: Sequence[PolicyRule] = (),
    ) -> Tuple[SanitizationResult, RequestMappingScope]:
        """Synchronous Phase 1 & 2 policy-aware detect + sanitize (zero DB persistence).

        Preserves exact Phase 1 API while honoring any `policy_rules` or mandatory global rules.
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
            result, _ = self._evaluate_and_transform(
                text=text,
                detections=detections,
                ctx=ctx,
                effective_mode=effective_mode,
                active_scope=active_scope,
                tenant_rules=policy_rules,
            )

            self._verify_sanitization_invariants(detections, result, active_scope)
            elapsed_ms = (time.perf_counter() - t_start) * 1000.0
            result = result.model_copy(update={"processing_time_ms": elapsed_ms})
            logger.debug("PrivacyGateway sanitized payload: %s", result.summary())
            return result, active_scope
        except PrivacyGatewayError:
            raise
        except Exception as exc:
            logger.error("PrivacyGateway failed closed (%s).", type(exc).__name__)
            raise PrivacyTransformationError(
                f"Privacy sanitization failed closed ({type(exc).__name__})."
            ) from exc

    async def sanitize_async(
        self,
        text: str,
        *,
        db: Optional[AsyncSession] = None,
        context: Optional[PrivacyRequestContext] = None,
        mode: Optional[TransformMode] = None,
        scope: Optional[RequestMappingScope] = None,
        policy_rules: Optional[Sequence[PolicyRule]] = None,
        now: Optional[datetime] = None,
    ) -> Tuple[SanitizationResult, RequestMappingScope]:
        """Async Phase 2 sanitization with DB policy loading, encrypted mappings & auditing.

        Detection runs off the event loop via `asyncio.to_thread` to keep FastAPI async
        request handling non-blocking. Fails closed on any policy, crypto, or DB failure.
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
            # 1. Run local detection without blocking event loop
            detections = await asyncio.to_thread(self.detector.detect, text, context=ctx)

            # 2. Load tenant policies (1 indexed query) unless explicit rules injected
            loaded_rules: List[PolicyRule] = []
            if policy_rules is not None:
                loaded_rules.extend(policy_rules)
            elif db is not None and ctx.tenant_id:
                loaded_rules.extend(
                    await self.policy_repository.get_active_policies(db, tenant_id=ctx.tenant_id)
                )

            # 3. Evaluate policies & fail closed on BLOCK / REQUIRE_APPROVAL
            try:
                eval_res = self.policy_engine.evaluate(
                    detections,
                    context=ctx,
                    tenant_rules=loaded_rules,
                    default_mode=effective_mode,
                    now=now,
                )
            except PrivacyGatewayError:
                raise

            if eval_res.blocked:
                if db is not None and ctx.tenant_id and self.config.audit_enabled:
                    await self.audit_service.record_event(
                        db,
                        context=ctx,
                        event_type="policy_blocked",
                        outcome="blocked",
                        policy_id=eval_res.blocking_policy_id,
                        action=PolicyAction.BLOCK.value,
                        details={"action_counts": eval_res.action_counts},
                    )
                raise PrivacyBlockedError(
                    "Payload blocked by privacy policy.",
                    policy_id=eval_res.blocking_policy_id,
                )

            if eval_res.approval_required:
                if db is not None and ctx.tenant_id and self.config.audit_enabled:
                    await self.audit_service.record_event(
                        db,
                        context=ctx,
                        event_type="approval_required",
                        outcome="approval_required",
                        policy_id=eval_res.blocking_policy_id,
                        action=PolicyAction.REQUIRE_APPROVAL.value,
                        details={
                            "required_role": eval_res.required_approval_role,
                            "action_counts": eval_res.action_counts,
                        },
                    )
                raise PrivacyApprovalRequiredError(
                    "Payload transmission requires explicit privacy approval.",
                    policy_id=eval_res.blocking_policy_id,
                    required_role=eval_res.required_approval_role,
                )

            # 4. Transform text according to deterministic policy decisions
            result, persistent_entries = self.policy_transformer.apply(
                text,
                detections,
                eval_res.decisions,
                active_scope,
                context=ctx,
            )
            result = result.model_copy(update={"policy_action_counts": eval_res.action_counts})
            self._verify_sanitization_invariants(detections, result, active_scope)

            # 5. Quarantine any replayed literal gateway tokens + persist encrypted reversible entries
            persistent_session_id: Optional[str] = None
            if db is not None and ctx.tenant_id:
                literal_gw_tokens = {
                    m.group(0) for m in _LITERAL_GW_TOKEN_RE.finditer(text or "")
                }
                all_replayed = literal_gw_tokens | active_scope._replayed_literal_tokens
                if all_replayed:
                    await self.mapping_repository.quarantine_replayed_tokens(
                        db,
                        tenant_id=ctx.tenant_id,
                        request_id=active_scope.request_id,
                        placeholders=sorted(all_replayed),
                    )

                if self.config.persistent_mappings_enabled and persistent_entries:
                    sess_row = await self.mapping_repository.persist_entries(
                        db,
                        context=ctx,
                        entries=persistent_entries,
                        now=now,
                    )
                    persistent_session_id = str(sess_row.id)
                    result = result.model_copy(
                        update={"persistent_session_id": persistent_session_id}
                    )
                    if self.config.audit_enabled:
                        await self.audit_service.record_event(
                            db,
                            context=ctx,
                            event_type="mapping_created",
                            outcome="masked",
                            action=PolicyAction.MASK.value,
                            details={
                                "persistent_session_id": persistent_session_id,
                                "entry_count": len(persistent_entries),
                            },
                        )

                if self.config.audit_enabled and result.transformations:
                    await self.audit_service.record_event(
                        db,
                        context=ctx,
                        event_type="policy_decision",
                        outcome="sanitized",
                        details={
                            "action_counts": eval_res.action_counts,
                            "entity_counts": result.entity_counts,
                            "has_secrets": result.has_secrets,
                            "mandatory_floors": sum(
                                1 for d in eval_res.decisions if d.mandatory_floor_applied
                            ),
                        },
                    )

            elapsed_ms = (time.perf_counter() - t_start) * 1000.0
            result = result.model_copy(update={"processing_time_ms": elapsed_ms})
            logger.debug("PrivacyGateway async sanitized payload: %s", result.summary())
            return result, active_scope
        except PrivacyGatewayError:
            raise
        except Exception as exc:
            logger.error("PrivacyGateway async failed closed (%s).", type(exc).__name__)
            if self.config.persistent_mappings_enabled:
                raise PrivacyMappingError(
                    f"Privacy sanitization/persistence failed closed ({type(exc).__name__})."
                ) from exc
            raise PrivacyTransformationError(
                f"Privacy sanitization failed closed ({type(exc).__name__})."
            ) from exc

    def _evaluate_and_transform(
        self,
        *,
        text: str,
        detections: List[EntityDetection],
        ctx: PrivacyRequestContext,
        effective_mode: TransformMode,
        active_scope: RequestMappingScope,
        tenant_rules: Sequence[PolicyRule],
    ) -> Tuple[SanitizationResult, List[PersistentMappingInput]]:
        """Shared policy + transform dispatcher preserving Phase 1 `masker`/`redactor` hooks."""
        has_custom_globals = len(self.policy_engine.global_mandatory_rules) > 1
        use_policy_pipeline = bool(tenant_rules) or has_custom_globals or effective_mode not in (
            TransformMode.MASK,
            TransformMode.REDACT,
        )

        if not use_policy_pipeline:
            if effective_mode == TransformMode.REDACT:
                active_scope.reserve_existing_placeholders(text)
                result = self.redactor.redact(text, detections, context=ctx)
                result = result.model_copy(
                    update={
                        "request_id": active_scope.request_id,
                        "policy_action_counts": (
                            {PolicyAction.REDACT.value: len(detections)} if detections else {}
                        ),
                    }
                )
            else:
                result = self.masker.mask(text, detections, active_scope, context=ctx)
                action_counts: Dict[str, int] = {}
                if result.masked_count:
                    action_counts[PolicyAction.MASK.value] = result.masked_count
                if result.redacted_count:
                    action_counts[PolicyAction.REDACT.value] = result.redacted_count
                result = result.model_copy(update={"policy_action_counts": action_counts})
            return result, []

        eval_res = self.policy_engine.evaluate(
            detections,
            context=ctx,
            tenant_rules=tenant_rules,
            default_mode=effective_mode,
        )
        if eval_res.blocked:
            raise PrivacyBlockedError(
                "Payload blocked by privacy policy.",
                policy_id=eval_res.blocking_policy_id,
            )
        if eval_res.approval_required:
            raise PrivacyApprovalRequiredError(
                "Payload transmission requires explicit privacy approval.",
                policy_id=eval_res.blocking_policy_id,
                required_role=eval_res.required_approval_role,
            )

        res, persistent_entries = self.policy_transformer.apply(
            text,
            detections,
            eval_res.decisions,
            active_scope,
            context=ctx,
        )
        return res.model_copy(update={"policy_action_counts": eval_res.action_counts}), persistent_entries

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

    async def restore_async(
        self,
        text: str,
        *,
        db: AsyncSession,
        context: PrivacyRequestContext,
        authorizer: Optional[AuthorizerCallback] = None,
        principal: Optional[object] = None,
        allow_admin_override: bool = False,
        allowed_placeholders: Optional[Iterable[str]] = None,
        now: Optional[datetime] = None,
    ) -> RestorationResult:
        """Default-deny persistent restoration backed by `UnmaskAuthorizer` & AES-GCM verification."""
        self._require_enabled()
        return await self.unmask_authorizer.restore_from_db(
            db,
            text=text,
            context=context,
            authorizer=authorizer,
            principal=principal,
            allow_admin_override=allow_admin_override,
            allowed_placeholders=allowed_placeholders,
            now=now,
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
