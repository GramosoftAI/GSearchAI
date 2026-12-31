"""Mandatory fail-closed Privacy Gateway egress enforcer (Stage 3.1).

Executes the exact non-bypassable outbound pipeline before ANY provider adapter is called:
1. Validate explicit PrivacyRequestContext (all 5 identity fields required).
2. Verify Privacy Gateway is present, enabled, fail-closed, and enforcing secret redaction.
3. Enforce persistent-mapping DB requirement whenever configured or requested.
4. For vision/OCR requests, require an unexpired, HMAC-verified `ImageTransmissionAuthorization`
   from the Privacy Gateway policy/approval layer (`allow_external_image_transmission=True` alone
   is NEVER sufficient).
5. Sanitize EVERY provider-bound text field under one shared RequestMappingScope:
   - `ChatMessage.content`, `ChatMessage.name`, `ChatMessage.tool_call_id`
   - `ProviderRequestOptions.stop` sequences
   - `ProviderRequestOptions.task_label` (strict allowlist re-validation)
   - `ProviderRequestOptions.json_schema` (all nested non-keyword keys and string values)
   - `EmbeddingRequest.texts`, `RerankRequest.query` & `documents`, `VisionOCRRequest.instruction`
6. Recursively freeze nested options (`MappingProxyType` + `tuple`), compute the canonical v2
   SHA-256 digest over the COMPLETE effective provider request, and mint a short-lived HMAC
   `EgressAttestation` bound to this enforcer instance.
7. Issue single-use in-flight dispatch tickets consumed inside `ProviderAdapter` template wrappers.
8. Fail closed on ANY policy rejection, detection/transform error, or persistence failure.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets
import threading
import time
from typing import Any, Awaitable, Callable, FrozenSet, Iterator, List, Optional, Sequence, Tuple, Type
import uuid

from pydantic import SecretStr

from app.modules.privacy_gateway.config import PrivacyGatewayConfig
from app.modules.privacy_gateway.crypto import EnvelopeCryptoService
from app.modules.privacy_gateway.exceptions import (
    PrivacyApprovalRequiredError,
    PrivacyBlockedError,
    PrivacyConfigurationError,
    PrivacyGatewayError,
)
from app.modules.privacy_gateway.provenance import (
    _INTERNAL_PROVIDER_ADAPTER_CAPABILITY,
    _InternalProviderOutputReceiptIssuer,
)
from app.modules.privacy_gateway.policy.schemas import PolicyRule
from app.modules.privacy_gateway.schemas import PrivacyRequestContext, SanitizationResult, TrustedOutputReceipt
from app.modules.privacy_gateway.service import PrivacyGateway

from .context import validate_egress_context
from .contracts import (
    ALLOWED_TASK_LABELS,
    AIOperationType,
    ChatMessage,
    EgressAttestation,
    EgressSanitizationSummary,
    EmbeddingRequest,
    ProviderRequestOptions,
    ProviderTargetConfig,
    RerankRequest,
    SanitizedEmbeddingPayload,
    SanitizedRerankPayload,
    SanitizedStreamGenerationPayload,
    SanitizedTextGenerationPayload,
    SanitizedVisionOCRPayload,
    StreamGenerationRequest,
    TextGenerationRequest,
    VisionOCRRequest,
)
from .exceptions import EgressEnforcementError
from .image_auth import (
    IMAGE_TRANSMISSION_ACTION,
    MIN_AUTH_KEY_BYTES,
    ImageTransmissionAuthorizationRequest,
    ImageTransmissionAuthorizer,
    verify_image_transmission_authorization,
)
from .immutability import (
    build_effective_request_canonical_json,
    canonical_json_bytes,
    compute_effective_request_digest,
    compute_payload_digest,
    freeze_json_value,
)
from .telemetry import log_gateway_event

_MAX_ATTESTATION_TTL_SECONDS = 120
_MAX_CLOCK_SKEW_SECONDS = 5

_JSON_SCHEMA_KEYWORDS: FrozenSet[str] = frozenset(
    {
        "$schema",
        "$id",
        "$ref",
        "$defs",
        "$comment",
        "definitions",
        "type",
        "properties",
        "patternProperties",
        "additionalProperties",
        "additionalItems",
        "items",
        "prefixItems",
        "required",
        "enum",
        "const",
        "default",
        "examples",
        "title",
        "description",
        "format",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
        "uniqueItems",
        "minProperties",
        "maxProperties",
        "allOf",
        "anyOf",
        "oneOf",
        "not",
        "if",
        "then",
        "else",
        "dependentRequired",
        "dependentSchemas",
        "contains",
        "propertyNames",
        "unevaluatedProperties",
        "unevaluatedItems",
        "contentEncoding",
        "contentMediaType",
        "nullable",
        "readOnly",
        "writeOnly",
        "deprecated",
        "pattern",
    }
)

_JSON_SCHEMA_PRIMITIVE_TYPES: FrozenSet[str] = frozenset(
    {"object", "array", "string", "number", "integer", "boolean", "null"}
)

_ALLOWED_JSON_SCHEMA_URIS: FrozenSet[str] = frozenset(
    {
        "http://json-schema.org/draft-07/schema#",
        "https://json-schema.org/draft/2019-09/schema",
        "https://json-schema.org/draft/2020-12/schema",
    }
)

_ALLOWED_JSON_SCHEMA_FORMATS: FrozenSet[str] = frozenset(
    {
        "date-time",
        "date",
        "time",
        "duration",
        "email",
        "idn-email",
        "hostname",
        "idn-hostname",
        "ipv4",
        "ipv6",
        "uri",
        "uri-reference",
        "iri",
        "iri-reference",
        "uuid",
        "json-pointer",
        "relative-json-pointer",
        "regex",
    }
)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _expected_payload_cls(operation: AIOperationType) -> Type[Any]:
    if operation in (AIOperationType.TEXT_GENERATION, AIOperationType.TEXT_GENERATION_WITH_USAGE):
        return SanitizedTextGenerationPayload
    if operation == AIOperationType.STREAM_GENERATION:
        return SanitizedStreamGenerationPayload
    if operation == AIOperationType.EMBEDDING:
        return SanitizedEmbeddingPayload
    if operation == AIOperationType.RERANKING:
        return SanitizedRerankPayload
    if operation == AIOperationType.VISION_OCR:
        return SanitizedVisionOCRPayload
    raise EgressEnforcementError(
        "Unsupported operation for egress verification.",
        privacy_code="unsupported_operation",
        operation=str(operation),
    )


class _SanitizationCounters:
    """Mutable per-request accumulator spanning all sanitized fields in one scope."""

    __slots__ = (
        "detection_count",
        "masked_count",
        "redacted_count",
        "has_secrets",
        "has_sensitive",
        "persistent_ids",
    )

    def __init__(self) -> None:
        self.detection_count = 0
        self.masked_count = 0
        self.redacted_count = 0
        self.has_secrets = False
        self.has_sensitive = False
        self.persistent_ids: List[str] = []

    def add(self, res: SanitizationResult) -> None:
        self.detection_count += len(res.detections)
        self.masked_count += res.masked_count
        self.redacted_count += res.redacted_count
        self.has_secrets = self.has_secrets or res.has_secrets
        self.has_sensitive = self.has_sensitive or res.has_sensitive_data
        if res.persistent_session_id and res.persistent_session_id not in self.persistent_ids:
            self.persistent_ids.append(res.persistent_session_id)


class PrivacyGatewayEgressEnforcer:
    """Centralized, non-bypassable egress gate sitting ahead of every `ProviderAdapter`.

    NOTE: The ephemeral HMAC key and single-use dispatch-ticket table provide strong
    defense-in-depth against forged, modified, replayed, or direct adapter calls inside
    this process. Python in-process memory/attribute access is NOT hard OS-level isolation;
    see `docs/privacy_gateway/stage3_1_egress_contract.md` for residual limitations.
    """

    def __init__(
        self,
        privacy_gateway: PrivacyGateway,
        *,
        image_authorizer: Optional[ImageTransmissionAuthorizer] = None,
        image_auth_key: Optional[bytes] = None,
        attestation_ttl_seconds: int = 60,
        policy_loader: Optional[Callable[[PrivacyRequestContext], Awaitable[Sequence[PolicyRule]]]] = None,
    ) -> None:
        if privacy_gateway is None or not isinstance(privacy_gateway, PrivacyGateway):
            raise EgressEnforcementError(
                "A valid PrivacyGateway instance is required for outbound AI egress enforcement.",
                privacy_code="missing_privacy_gateway",
            )
        if attestation_ttl_seconds < 1 or attestation_ttl_seconds > _MAX_ATTESTATION_TTL_SECONDS:
            raise EgressEnforcementError(
                f"attestation_ttl_seconds must be between 1 and {_MAX_ATTESTATION_TTL_SECONDS}.",
                privacy_code="invalid_attestation_ttl",
            )
        if image_authorizer is not None:
            if not isinstance(image_auth_key, (bytes, bytearray)) or len(image_auth_key) < MIN_AUTH_KEY_BYTES:
                raise EgressEnforcementError(
                    "image_auth_key (>= 32 bytes) is required when image_authorizer is configured.",
                    privacy_code="external_image_policy_key_missing",
                )
        self._gateway = privacy_gateway
        self._policy_loader = policy_loader
        self._image_authorizer = image_authorizer
        self._image_auth_key: Optional[bytes] = bytes(image_auth_key) if image_auth_key is not None else None
        self._attestation_ttl_seconds = attestation_ttl_seconds
        self._instance_id = str(uuid.uuid4())
        self._attestation_key = secrets.token_bytes(32)
        self._dispatch_lock = threading.Lock()
        self._in_flight_dispatches: dict[str, tuple[str, str, str, str, str]] = {}
        self._pending_receipt_contexts: dict[str, tuple[PrivacyRequestContext, SanitizationResult, str, datetime]] = {}
        self._active_receipt_contexts: dict[str, tuple[PrivacyRequestContext, SanitizationResult, str]] = {}
        self._active_scopes: dict[str, Any] = {}

        gw_cfg = privacy_gateway.config
        has_configured_receipt_key = (
            gw_cfg.provider_receipt_key is not None
            or gw_cfg.resolve_key_material(gw_cfg.active_key_id) is not None
        )
        if has_configured_receipt_key:
            receipt_cfg = gw_cfg
        else:
            # Non-persistent/test configurations use an instance-scoped CSPRNG receipt key
            # so verified adapters still issue tamper-evident per-request receipts.
            receipt_cfg = gw_cfg.model_copy(
                update={"provider_receipt_key": SecretStr(secrets.token_hex(32))}
            )
        self._receipt_crypto = EnvelopeCryptoService(receipt_cfg)
        self._receipt_issuer = _InternalProviderOutputReceiptIssuer(
            receipt_cfg,
            _capability=_INTERNAL_PROVIDER_ADAPTER_CAPABILITY,
            crypto=self._receipt_crypto,
        )

    @property
    def receipt_crypto(self) -> EnvelopeCryptoService:
        return self._receipt_crypto

    @property
    def instance_id(self) -> str:
        return self._instance_id

    def _sign_attestation_payload(
        self,
        *,
        attestation_id: str,
        request_id: str,
        operation: AIOperationType,
        provider_id: str,
        model_id: str,
        effective_request_sha256: str,
        issued_at: datetime,
        expires_at: datetime,
    ) -> str:
        msg = canonical_json_bytes(
            {
                "v": 2,
                "kind": "egress_attestation",
                "gateway_instance_id": self._instance_id,
                "attestation_id": attestation_id,
                "request_id": request_id,
                "operation": operation.value,
                "provider_id": provider_id,
                "model_id": model_id,
                "effective_request_sha256": effective_request_sha256,
                "issued_at": _as_utc(issued_at).isoformat(),
                "expires_at": _as_utc(expires_at).isoformat(),
            }
        )
        return hmac.new(self._attestation_key, msg, hashlib.sha256).hexdigest()

    def _mint_attestation(
        self,
        *,
        ctx: PrivacyRequestContext,
        target: ProviderTargetConfig,
        operation: AIOperationType,
        effective_request_sha256: str,
    ) -> EgressAttestation:
        issued = datetime.now(timezone.utc)
        expires = issued + timedelta(seconds=self._attestation_ttl_seconds)
        attestation_id = str(uuid.uuid4())
        sig = self._sign_attestation_payload(
            attestation_id=attestation_id,
            request_id=ctx.request_id,
            operation=operation,
            provider_id=target.provider_id,
            model_id=target.model_id,
            effective_request_sha256=effective_request_sha256,
            issued_at=issued,
            expires_at=expires,
        )
        return EgressAttestation(
            version=2,
            gateway_instance_id=self._instance_id,
            attestation_id=attestation_id,
            request_id=ctx.request_id,
            operation=operation,
            provider_id=target.provider_id,
            model_id=target.model_id,
            effective_request_sha256=effective_request_sha256,
            issued_at=issued,
            expires_at=expires,
            signature=sig,
        )

    def _verify_attestation_and_digest(
        self,
        payload: Any,
        *,
        expected_operation: AIOperationType,
        expected_provider_id: str,
        expected_cls: Type[Any],
    ) -> tuple[EgressAttestation, str]:
        if not isinstance(payload, expected_cls):
            raise EgressEnforcementError(
                "Adapter rejected invalid sanitized payload type.",
                privacy_code="invalid_egress_payload_type",
                provider_id=expected_provider_id,
                operation=expected_operation.value,
            )
        att = getattr(payload, "egress_attestation", None)
        if not isinstance(att, EgressAttestation):
            raise EgressEnforcementError(
                "Adapter rejected sanitized payload missing gateway egress attestation.",
                privacy_code="missing_egress_attestation",
                request_id=getattr(payload, "request_id", None),
                provider_id=expected_provider_id,
                operation=expected_operation.value,
            )
        if att.gateway_instance_id != self._instance_id:
            raise EgressEnforcementError(
                "Egress attestation was not issued by the bound gateway instance.",
                privacy_code="invalid_egress_attestation",
                request_id=payload.request_id,
                provider_id=expected_provider_id,
                model_id=payload.target.model_id,
                operation=expected_operation.value,
            )
        if (
            att.request_id != payload.request_id
            or att.operation != payload.operation
            or payload.operation != expected_operation
            or att.provider_id != payload.target.provider_id
            or payload.target.provider_id != expected_provider_id
            or att.model_id != payload.target.model_id
        ):
            raise EgressEnforcementError(
                "Egress attestation bindings do not match payload envelope.",
                privacy_code="egress_attestation_mismatch",
                request_id=payload.request_id,
                provider_id=expected_provider_id,
                model_id=payload.target.model_id,
                operation=expected_operation.value,
            )

        now = datetime.now(timezone.utc)
        issued = _as_utc(att.issued_at)
        expires = _as_utc(att.expires_at)
        if issued > now + timedelta(seconds=_MAX_CLOCK_SKEW_SECONDS):
            raise EgressEnforcementError(
                "Egress attestation issued_at is in the future.",
                privacy_code="egress_attestation_invalid_time",
                request_id=payload.request_id,
                provider_id=expected_provider_id,
                model_id=payload.target.model_id,
                operation=expected_operation.value,
            )
        if expires <= now or expires <= issued or (expires - issued).total_seconds() > _MAX_ATTESTATION_TTL_SECONDS:
            raise EgressEnforcementError(
                "Egress attestation has expired or has an invalid lifetime.",
                privacy_code="egress_attestation_expired",
                request_id=payload.request_id,
                provider_id=expected_provider_id,
                model_id=payload.target.model_id,
                operation=expected_operation.value,
            )

        try:
            live_digest = compute_payload_digest(payload)
        except Exception as exc:
            raise EgressEnforcementError(
                "Failed to recompute canonical digest for outbound payload.",
                privacy_code="egress_digest_error",
                request_id=payload.request_id,
                provider_id=expected_provider_id,
                model_id=payload.target.model_id,
                operation=expected_operation.value,
            ) from exc

        if not (
            hmac.compare_digest(live_digest, payload.sanitized_request_sha256)
            and hmac.compare_digest(live_digest, att.effective_request_sha256)
        ):
            raise EgressEnforcementError(
                "Outbound payload integrity check failed (canonical digest mismatch).",
                privacy_code="egress_digest_mismatch",
                request_id=payload.request_id,
                provider_id=expected_provider_id,
                model_id=payload.target.model_id,
                operation=expected_operation.value,
            )

        expected_sig = self._sign_attestation_payload(
            attestation_id=att.attestation_id,
            request_id=att.request_id,
            operation=att.operation,
            provider_id=att.provider_id,
            model_id=att.model_id,
            effective_request_sha256=live_digest,
            issued_at=issued,
            expires_at=expires,
        )
        if not hmac.compare_digest(att.signature, expected_sig):
            raise EgressEnforcementError(
                "Egress attestation signature verification failed.",
                privacy_code="invalid_egress_attestation",
                request_id=payload.request_id,
                provider_id=expected_provider_id,
                model_id=payload.target.model_id,
                operation=expected_operation.value,
            )
        return att, live_digest

    @contextmanager
    def _authorize_dispatch(self, payload: Any) -> Iterator[None]:
        """Register a single-use in-flight ticket strictly for the active gateway dispatch."""
        expected_cls = _expected_payload_cls(payload.operation)
        att, live_digest = self._verify_attestation_and_digest(
            payload,
            expected_operation=payload.operation,
            expected_provider_id=payload.target.provider_id,
            expected_cls=expected_cls,
        )
        ticket = (
            payload.request_id,
            payload.operation.value,
            payload.target.provider_id,
            payload.target.model_id,
            live_digest,
        )
        with self._dispatch_lock:
            self._in_flight_dispatches[att.attestation_id] = ticket
            pending = self._pending_receipt_contexts.pop(att.attestation_id, None)
            if pending is not None:
                self._active_receipt_contexts[att.attestation_id] = (pending[0], pending[1], pending[2])
        try:
            yield
        finally:
            with self._dispatch_lock:
                self._in_flight_dispatches.pop(att.attestation_id, None)
                self._active_receipt_contexts.pop(att.attestation_id, None)

    def _register_pending_receipt_context(
        self,
        *,
        attestation: EgressAttestation,
        ctx: PrivacyRequestContext,
        canonical_sent_text: str,
        raw_input_sha256: str,
        sanitized_digest: str,
        counters: _SanitizationCounters,
    ) -> None:
        now = datetime.now(timezone.utc)
        sanitization = SanitizationResult(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=ctx.user_id,
            session_id=ctx.session_id,
            agent_id=ctx.agent_id,
            mode=self._gateway.config.default_transform_mode,
            sanitized_text=canonical_sent_text,
            input_text_sha256=raw_input_sha256,
            sanitized_text_sha256=sanitized_digest,
            detection_count=counters.detection_count,
            masked_count=counters.masked_count,
            redacted_count=counters.redacted_count,
            has_sensitive_data=counters.has_sensitive,
            has_secrets=counters.has_secrets,
        )
        with self._dispatch_lock:
            if len(self._pending_receipt_contexts) > 256:
                expired_ids = [
                    aid for aid, entry in self._pending_receipt_contexts.items() if entry[3] <= now
                ]
                for aid in expired_ids:
                    self._pending_receipt_contexts.pop(aid, None)
            self._pending_receipt_contexts[attestation.attestation_id] = (
                ctx,
                sanitization,
                canonical_sent_text,
                attestation.expires_at,
            )

    def _issue_receipt_for_active_dispatch(
        self,
        payload: Any,
        *,
        provider_id: str,
        model_id: str,
        provider_output_text: str,
        provider_response_id: Optional[str] = None,
    ) -> Optional[TrustedOutputReceipt]:
        att = getattr(payload, "egress_attestation", None)
        if att is None:
            return None
        with self._dispatch_lock:
            entry = self._active_receipt_contexts.pop(att.attestation_id, None)
        if entry is None:
            return None
        ctx, sanitization, canonical_sent_text = entry
        return self._receipt_issuer.issue_receipt(
            sanitization=sanitization,
            context=ctx,
            provider_id=provider_id,
            model_id=model_id,
            sent_sanitized_text=canonical_sent_text,
            provider_output_text=provider_output_text,
            provider_response_id=provider_response_id,
        )

    def _verify_and_consume_dispatch(
        self,
        payload: Any,
        *,
        expected_operation: AIOperationType,
        expected_provider_id: str,
        expected_cls: Type[Any],
    ) -> None:
        """Called by `ProviderAdapter` template guards prior to invoking subclass hooks."""
        att, live_digest = self._verify_attestation_and_digest(
            payload,
            expected_operation=expected_operation,
            expected_provider_id=expected_provider_id,
            expected_cls=expected_cls,
        )
        expected_ticket = (
            payload.request_id,
            expected_operation.value,
            expected_provider_id,
            payload.target.model_id,
            live_digest,
        )
        with self._dispatch_lock:
            active_ticket = self._in_flight_dispatches.pop(att.attestation_id, None)
        if active_ticket is None or active_ticket != expected_ticket:
            raise EgressEnforcementError(
                "Direct adapter dispatch outside an active gateway invocation is denied.",
                privacy_code="direct_adapter_dispatch_denied",
                request_id=payload.request_id,
                provider_id=expected_provider_id,
                model_id=payload.target.model_id,
                operation=expected_operation.value,
            )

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

    async def _resolve_policy_rules(
        self,
        ctx: PrivacyRequestContext,
        db: Optional[Any],
    ) -> Optional[Sequence[PolicyRule]]:
        """Load tenant/agent policy rules via `policy_loader` when no DB session was supplied."""
        if db is not None or self._policy_loader is None:
            return None
        loaded = await self._policy_loader(ctx)
        return tuple(loaded) if loaded is not None else ()

    async def _sanitize_single_text(
        self,
        raw_text: str,
        *,
        ctx: PrivacyRequestContext,
        scope: Any,
        db: Optional[Any],
        counters: _SanitizationCounters,
        policy_rules: Optional[Sequence[PolicyRule]] = None,
    ) -> Tuple[str, Any]:
        if raw_text == "":
            return "", scope
        res, scope = await self._gateway.sanitize_async(
            raw_text,
            db=db,
            context=ctx,
            scope=scope,
            policy_rules=policy_rules,
            allow_ephemeral_only=False,
        )
        counters.add(res)
        return res.sanitized_text, scope

    async def _sanitize_json_schema_value(
        self,
        value: Any,
        *,
        parent_key: Optional[str],
        ctx: PrivacyRequestContext,
        target: ProviderTargetConfig,
        operation: AIOperationType,
        scope: Any,
        db: Optional[Any],
        counters: _SanitizationCounters,
        policy_rules: Optional[Sequence[PolicyRule]] = None,
    ) -> Tuple[Any, Any]:
        if value is None or isinstance(value, (bool, int, float)):
            return value, scope
        if isinstance(value, str):
            if parent_key == "type" and value in _JSON_SCHEMA_PRIMITIVE_TYPES:
                return value, scope
            if parent_key == "$schema" and value in _ALLOWED_JSON_SCHEMA_URIS:
                return value, scope
            if parent_key == "format" and value in _ALLOWED_JSON_SCHEMA_FORMATS:
                return value, scope
            return await self._sanitize_single_text(
                value, ctx=ctx, scope=scope, db=db, counters=counters, policy_rules=policy_rules
            )
        if isinstance(value, Mapping):
            sanitized_map: dict[str, Any] = {}
            for raw_k, raw_v in value.items():
                if not isinstance(raw_k, str):
                    raise EgressEnforcementError(
                        "json_schema contains a non-string key.",
                        privacy_code="invalid_json_schema",
                        request_id=ctx.request_id,
                        provider_id=target.provider_id,
                        model_id=target.model_id,
                        operation=operation.value,
                    )
                if raw_k in _JSON_SCHEMA_KEYWORDS:
                    clean_k = raw_k
                else:
                    clean_k, scope = await self._sanitize_single_text(
                        raw_k, ctx=ctx, scope=scope, db=db, counters=counters, policy_rules=policy_rules
                    )
                if clean_k in sanitized_map:
                    raise EgressEnforcementError(
                        "Sanitizing json_schema produced colliding sibling keys; request rejected.",
                        privacy_code="sanitized_schema_key_collision",
                        request_id=ctx.request_id,
                        provider_id=target.provider_id,
                        model_id=target.model_id,
                        operation=operation.value,
                    )
                clean_v, scope = await self._sanitize_json_schema_value(
                    raw_v,
                    parent_key=raw_k if raw_k in _JSON_SCHEMA_KEYWORDS else None,
                    ctx=ctx,
                    target=target,
                    operation=operation,
                    scope=scope,
                    db=db,
                    counters=counters,
                    policy_rules=policy_rules,
                )
                sanitized_map[clean_k] = clean_v
            return sanitized_map, scope
        if isinstance(value, (list, tuple)):
            items: List[Any] = []
            for item in value:
                clean_item, scope = await self._sanitize_json_schema_value(
                    item,
                    parent_key=parent_key,
                    ctx=ctx,
                    target=target,
                    operation=operation,
                    scope=scope,
                    db=db,
                    counters=counters,
                    policy_rules=policy_rules,
                )
                items.append(clean_item)
            return items, scope
        raise EgressEnforcementError(
            "json_schema contains an unsupported non-JSON value type.",
            privacy_code="invalid_json_schema",
            request_id=ctx.request_id,
            provider_id=target.provider_id,
            model_id=target.model_id,
            operation=operation.value,
        )

    async def _sanitize_target_options(
        self,
        target: ProviderTargetConfig,
        *,
        ctx: PrivacyRequestContext,
        operation: AIOperationType,
        scope: Any,
        db: Optional[Any],
        counters: _SanitizationCounters,
        policy_rules: Optional[Sequence[PolicyRule]] = None,
    ) -> Tuple[ProviderTargetConfig, Any]:
        opts = target.options
        if opts.task_label is not None and opts.task_label not in ALLOWED_TASK_LABELS:
            raise EgressEnforcementError(
                "ProviderRequestOptions.task_label is not in the explicit allowlist.",
                privacy_code="invalid_task_label",
                request_id=ctx.request_id,
                provider_id=target.provider_id,
                model_id=target.model_id,
                operation=operation.value,
            )

        clean_stop: Optional[Tuple[str, ...]] = None
        if opts.stop is not None:
            sanitized_stop: List[str] = []
            for seq in opts.stop:
                clean_seq, scope = await self._sanitize_single_text(
                    seq, ctx=ctx, scope=scope, db=db, counters=counters, policy_rules=policy_rules
                )
                sanitized_stop.append(clean_seq)
            clean_stop = tuple(sanitized_stop)

        clean_schema: Optional[Mapping[str, Any]] = None
        if opts.json_schema is not None:
            raw_clean_schema, scope = await self._sanitize_json_schema_value(
                opts.json_schema,
                parent_key=None,
                ctx=ctx,
                target=target,
                operation=operation,
                scope=scope,
                db=db,
                counters=counters,
                policy_rules=policy_rules,
            )
            clean_schema = freeze_json_value(raw_clean_schema)

        sanitized_opts = ProviderRequestOptions(
            temperature=opts.temperature,
            max_tokens=opts.max_tokens,
            top_p=opts.top_p,
            presence_penalty=opts.presence_penalty,
            frequency_penalty=opts.frequency_penalty,
            seed=opts.seed,
            stop=clean_stop,
            enable_thinking=opts.enable_thinking,
            reasoning_effort=opts.reasoning_effort,
            response_format_type=opts.response_format_type,
            json_schema=clean_schema,
            strip_think_tags=opts.strip_think_tags,
            task_label=opts.task_label,
            fallback_models=opts.fallback_models,
        )
        sanitized_target = ProviderTargetConfig(
            provider_id=target.provider_id,
            model_id=target.model_id,
            timeout_seconds=target.timeout_seconds,
            max_retries=target.max_retries,
            options=sanitized_opts,
        )
        return sanitized_target, scope

    def _build_summary(
        self,
        *,
        ctx: PrivacyRequestContext,
        operation: AIOperationType,
        digest: str,
        counters: _SanitizationCounters,
        elapsed_ms: float,
    ) -> EgressSanitizationSummary:
        return EgressSanitizationSummary(
            request_id=ctx.request_id,
            operation=operation,
            sanitized_request_sha256=digest,
            detection_count=counters.detection_count,
            masked_count=counters.masked_count,
            redacted_count=counters.redacted_count,
            has_secrets=counters.has_secrets,
            has_sensitive_data=counters.has_sensitive,
            persistent_mapping_used=bool(counters.persistent_ids),
            persistent_session_ids=tuple(counters.persistent_ids),
            egress_latency_ms=elapsed_ms,
        )

    def _handle_egress_exception(
        self,
        exc: Exception,
        *,
        ctx: PrivacyRequestContext,
        target: ProviderTargetConfig,
        operation: AIOperationType,
    ) -> None:
        if isinstance(exc, EgressEnforcementError):
            raise exc
        if isinstance(exc, PrivacyBlockedError):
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
        if isinstance(exc, PrivacyApprovalRequiredError):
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
        if isinstance(exc, (PrivacyGatewayError, PrivacyConfigurationError)):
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

    def _store_active_scope(self, attestation: EgressAttestation, scope: Any) -> None:
        if scope is None:
            return
        if not scope.metadata_list():
            scope.clear()
            return
        with self._dispatch_lock:
            self._active_scopes[attestation.attestation_id] = scope

    def has_active_scope(self, sanitized_payload: Any) -> bool:
        att = getattr(sanitized_payload, "egress_attestation", None)
        att_id = getattr(att, "attestation_id", None)
        if not att_id:
            return False
        with self._dispatch_lock:
            scope = self._active_scopes.get(att_id)
            return scope is not None and not scope.is_closed

    def restore_for_dispatch(
        self,
        sanitized_payload: Any,
        text: str,
        *,
        ctx: PrivacyRequestContext,
    ) -> str:
        """Restore non-secret gateway placeholders owned by this exact dispatch scope."""
        if not text:
            return text
        att = getattr(sanitized_payload, "egress_attestation", None)
        att_id = getattr(att, "attestation_id", None)
        if not att_id:
            return text
        with self._dispatch_lock:
            scope = self._active_scopes.get(att_id)
        if scope is None or scope.is_closed:
            return text
        owned_tokens = {meta.placeholder for meta in scope.metadata_list()}
        if not owned_tokens:
            return text
        result = scope.restore_text(
            text,
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            allowed_placeholders=owned_tokens,
            authorizer=lambda placeholder, entity_type, req_ctx: (
                req_ctx is not None
                and placeholder in owned_tokens
                and req_ctx.request_id == ctx.request_id
                and str(req_ctx.tenant_id) == str(ctx.tenant_id)
                and str(req_ctx.user_id) == str(ctx.user_id)
                and str(req_ctx.session_id) == str(ctx.session_id)
                and str(req_ctx.agent_id) == str(ctx.agent_id)
            ),
            context=ctx,
        )
        return result.restored_text

    def release_scope(self, sanitized_payload: Any) -> None:
        """Erase and close the in-memory RequestMappingScope bound to a dispatch."""
        att = getattr(sanitized_payload, "egress_attestation", None)
        att_id = getattr(att, "attestation_id", None)
        if not att_id:
            return
        with self._dispatch_lock:
            scope = self._active_scopes.pop(att_id, None)
        if scope is not None:
            scope.clear()

    async def _sanitize_messages_and_target(
        self,
        messages: List[ChatMessage],
        target: ProviderTargetConfig,
        *,
        ctx: PrivacyRequestContext,
        operation: AIOperationType,
        require_persistent_mapping: bool,
        db: Optional[Any],
        retain_scope: bool = False,
    ) -> Tuple[Tuple[ChatMessage, ...], ProviderTargetConfig, _SanitizationCounters, float, Optional[Any]]:
        t0 = time.perf_counter()
        self._assert_gateway_fail_closed(
            ctx=ctx,
            target=target,
            operation=operation,
            require_persistent_mapping=require_persistent_mapping,
            db=db,
        )
        scope = self._gateway.new_scope(ctx)
        counters = _SanitizationCounters()
        sanitized_messages: List[ChatMessage] = []
        try:
            policy_rules = await self._resolve_policy_rules(ctx, db)
            sanitized_target, scope = await self._sanitize_target_options(
                target,
                ctx=ctx,
                operation=operation,
                scope=scope,
                db=db,
                counters=counters,
                policy_rules=policy_rules,
            )
            for orig in messages:
                clean_content, scope = await self._sanitize_single_text(
                    orig.content,
                    ctx=ctx,
                    scope=scope,
                    db=db,
                    counters=counters,
                    policy_rules=policy_rules,
                )
                clean_name: Optional[str] = None
                if orig.name is not None:
                    clean_name, scope = await self._sanitize_single_text(
                        orig.name,
                        ctx=ctx,
                        scope=scope,
                        db=db,
                        counters=counters,
                        policy_rules=policy_rules,
                    )
                clean_tool_call_id: Optional[str] = None
                if orig.tool_call_id is not None:
                    clean_tool_call_id, scope = await self._sanitize_single_text(
                        orig.tool_call_id,
                        ctx=ctx,
                        scope=scope,
                        db=db,
                        counters=counters,
                        policy_rules=policy_rules,
                    )
                sanitized_messages.append(
                    ChatMessage(
                        role=orig.role,
                        content=clean_content,
                        name=clean_name,
                        tool_call_id=clean_tool_call_id,
                    )
                )
        except Exception as exc:
            scope.clear()
            self._handle_egress_exception(exc, ctx=ctx, target=target, operation=operation)
        if not retain_scope:
            scope.clear()
            return tuple(sanitized_messages), sanitized_target, counters, (time.perf_counter() - t0) * 1000.0, None
        return tuple(sanitized_messages), sanitized_target, counters, (time.perf_counter() - t0) * 1000.0, scope

    async def sanitize_text_request(
        self,
        request: TextGenerationRequest,
        *,
        operation: AIOperationType,
        db: Optional[Any] = None,
        retain_scope: bool = False,
    ) -> SanitizedTextGenerationPayload:
        ctx = validate_egress_context(request.context, operation=operation.value)
        sanitized_messages, sanitized_target, counters, elapsed_ms, scope = await self._sanitize_messages_and_target(
            request.messages,
            request.target,
            ctx=ctx,
            operation=operation,
            require_persistent_mapping=request.require_persistent_mapping,
            db=db,
            retain_scope=retain_scope,
        )
        body_payload = {
            "messages": [
                {
                    "role": m.role,
                    "content": m.content,
                    "name": m.name,
                    "tool_call_id": m.tool_call_id,
                }
                for m in sanitized_messages
            ]
        }
        canonical_str = build_effective_request_canonical_json(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=operation,
            target=sanitized_target,
            body=body_payload,
        )
        digest = hashlib.sha256(canonical_str.encode("utf-8")).hexdigest()
        raw_input_sha256 = hashlib.sha256(
            canonical_json_bytes(
                {
                    "messages": [
                        {
                            "role": m.role,
                            "content": m.content,
                            "name": m.name,
                            "tool_call_id": m.tool_call_id,
                        }
                        for m in request.messages
                    ]
                }
            )
        ).hexdigest()
        summary = self._build_summary(
            ctx=ctx, operation=operation, digest=digest, counters=counters, elapsed_ms=elapsed_ms
        )
        attestation = self._mint_attestation(
            ctx=ctx, target=sanitized_target, operation=operation, effective_request_sha256=digest
        )
        self._register_pending_receipt_context(
            attestation=attestation,
            ctx=ctx,
            canonical_sent_text=canonical_str,
            raw_input_sha256=raw_input_sha256,
            sanitized_digest=digest,
            counters=counters,
        )
        if retain_scope and scope is not None:
            self._store_active_scope(attestation, scope)
        return SanitizedTextGenerationPayload(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=operation,
            target=sanitized_target,
            sanitized_request_sha256=digest,
            egress_summary=summary,
            egress_attestation=attestation,
            messages=sanitized_messages,
        )

    async def sanitize_stream_request(
        self,
        request: StreamGenerationRequest,
        *,
        db: Optional[Any] = None,
        retain_scope: bool = False,
    ) -> SanitizedStreamGenerationPayload:
        op = AIOperationType.STREAM_GENERATION
        ctx = validate_egress_context(request.context, operation=op.value)
        sanitized_messages, sanitized_target, counters, elapsed_ms, scope = await self._sanitize_messages_and_target(
            request.messages,
            request.target,
            ctx=ctx,
            operation=op,
            require_persistent_mapping=request.require_persistent_mapping,
            db=db,
            retain_scope=retain_scope,
        )
        body_payload = {
            "messages": [
                {
                    "role": m.role,
                    "content": m.content,
                    "name": m.name,
                    "tool_call_id": m.tool_call_id,
                }
                for m in sanitized_messages
            ]
        }
        canonical_str = build_effective_request_canonical_json(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=op,
            target=sanitized_target,
            body=body_payload,
        )
        digest = hashlib.sha256(canonical_str.encode("utf-8")).hexdigest()
        raw_input_sha256 = hashlib.sha256(
            canonical_json_bytes(
                {
                    "messages": [
                        {
                            "role": m.role,
                            "content": m.content,
                            "name": m.name,
                            "tool_call_id": m.tool_call_id,
                        }
                        for m in request.messages
                    ]
                }
            )
        ).hexdigest()
        summary = self._build_summary(
            ctx=ctx, operation=op, digest=digest, counters=counters, elapsed_ms=elapsed_ms
        )
        attestation = self._mint_attestation(
            ctx=ctx, target=sanitized_target, operation=op, effective_request_sha256=digest
        )
        self._register_pending_receipt_context(
            attestation=attestation,
            ctx=ctx,
            canonical_sent_text=canonical_str,
            raw_input_sha256=raw_input_sha256,
            sanitized_digest=digest,
            counters=counters,
        )
        if retain_scope and scope is not None:
            self._store_active_scope(attestation, scope)
        return SanitizedStreamGenerationPayload(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=op,
            target=sanitized_target,
            sanitized_request_sha256=digest,
            egress_summary=summary,
            egress_attestation=attestation,
            messages=sanitized_messages,
        )

    async def sanitize_embedding_request(
        self,
        request: EmbeddingRequest,
        *,
        db: Optional[Any] = None,
    ) -> SanitizedEmbeddingPayload:
        op = AIOperationType.EMBEDDING
        t0 = time.perf_counter()
        ctx = validate_egress_context(request.context, operation=op.value)
        self._assert_gateway_fail_closed(
            ctx=ctx,
            target=request.target,
            operation=op,
            require_persistent_mapping=request.require_persistent_mapping,
            db=db,
        )
        scope = self._gateway.new_scope(ctx)
        counters = _SanitizationCounters()
        sanitized_texts: List[str] = []
        try:
            policy_rules = await self._resolve_policy_rules(ctx, db)
            sanitized_target, scope = await self._sanitize_target_options(
                request.target,
                ctx=ctx,
                operation=op,
                scope=scope,
                db=db,
                counters=counters,
                policy_rules=policy_rules,
            )
            for item in request.texts:
                clean_item, scope = await self._sanitize_single_text(
                    item,
                    ctx=ctx,
                    scope=scope,
                    db=db,
                    counters=counters,
                    policy_rules=policy_rules,
                )
                sanitized_texts.append(clean_item)
        except Exception as exc:
            self._handle_egress_exception(exc, ctx=ctx, target=request.target, operation=op)
        finally:
            scope.clear()

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        digest = compute_effective_request_digest(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=op,
            target=sanitized_target,
            body={
                "texts": sanitized_texts,
                "is_query": request.is_query,
                "expected_dimension": request.expected_dimension,
                "max_text_length": request.max_text_length,
            },
        )
        summary = self._build_summary(
            ctx=ctx, operation=op, digest=digest, counters=counters, elapsed_ms=elapsed_ms
        )
        attestation = self._mint_attestation(
            ctx=ctx, target=sanitized_target, operation=op, effective_request_sha256=digest
        )
        return SanitizedEmbeddingPayload(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=op,
            target=sanitized_target,
            sanitized_request_sha256=digest,
            egress_summary=summary,
            egress_attestation=attestation,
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
        op = AIOperationType.RERANKING
        t0 = time.perf_counter()
        ctx = validate_egress_context(request.context, operation=op.value)
        self._assert_gateway_fail_closed(
            ctx=ctx,
            target=request.target,
            operation=op,
            require_persistent_mapping=request.require_persistent_mapping,
            db=db,
        )
        scope = self._gateway.new_scope(ctx)
        counters = _SanitizationCounters()
        sanitized_docs: List[str] = []
        try:
            policy_rules = await self._resolve_policy_rules(ctx, db)
            sanitized_target, scope = await self._sanitize_target_options(
                request.target,
                ctx=ctx,
                operation=op,
                scope=scope,
                db=db,
                counters=counters,
                policy_rules=policy_rules,
            )
            sanitized_query, scope = await self._sanitize_single_text(
                request.query,
                ctx=ctx,
                scope=scope,
                db=db,
                counters=counters,
                policy_rules=policy_rules,
            )
            for doc in request.documents:
                clean_doc, scope = await self._sanitize_single_text(
                    doc,
                    ctx=ctx,
                    scope=scope,
                    db=db,
                    counters=counters,
                    policy_rules=policy_rules,
                )
                sanitized_docs.append(clean_doc)
        except Exception as exc:
            self._handle_egress_exception(exc, ctx=ctx, target=request.target, operation=op)
        finally:
            scope.clear()

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        effective_top_n = min(request.top_n, len(sanitized_docs))
        digest = compute_effective_request_digest(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=op,
            target=sanitized_target,
            body={
                "query": sanitized_query,
                "documents": sanitized_docs,
                "top_n": effective_top_n,
            },
        )
        summary = self._build_summary(
            ctx=ctx, operation=op, digest=digest, counters=counters, elapsed_ms=elapsed_ms
        )
        attestation = self._mint_attestation(
            ctx=ctx, target=sanitized_target, operation=op, effective_request_sha256=digest
        )
        return SanitizedRerankPayload(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=op,
            target=sanitized_target,
            sanitized_request_sha256=digest,
            egress_summary=summary,
            egress_attestation=attestation,
            query=sanitized_query,
            documents=tuple(sanitized_docs),
            top_n=effective_top_n,
        )

    async def sanitize_vision_ocr_request(
        self,
        request: VisionOCRRequest,
        *,
        db: Optional[Any] = None,
    ) -> SanitizedVisionOCRPayload:
        op = AIOperationType.VISION_OCR
        t0 = time.perf_counter()
        ctx = validate_egress_context(request.context, operation=op.value)
        self._assert_gateway_fail_closed(
            ctx=ctx,
            target=request.target,
            operation=op,
            require_persistent_mapping=request.require_persistent_mapping,
            db=db,
        )

        # Caller flag is ONLY an opt-in; NEVER sufficient authorization by itself.
        if not request.allow_external_image_transmission:
            raise EgressEnforcementError(
                "External image transmission was not requested for policy review.",
                privacy_code="external_image_transmission_denied",
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
            )
        if self._image_authorizer is None:
            raise EgressEnforcementError(
                "External image transmission requires Privacy Gateway policy authorization; default-deny active.",
                privacy_code="external_image_policy_authorizer_missing",
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
            )
        if self._image_auth_key is None or len(self._image_auth_key) < MIN_AUTH_KEY_BYTES:
            raise EgressEnforcementError(
                "External image transmission authorization verification key is missing.",
                privacy_code="external_image_policy_key_missing",
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
            )

        raw_image_bytes = bytes(request.image_bytes)
        image_sha256 = hashlib.sha256(raw_image_bytes).hexdigest()
        auth_req = ImageTransmissionAuthorizationRequest(
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            request_id=ctx.request_id,
            provider_id=request.target.provider_id,
            model_id=request.target.model_id,
            operation=op.value,
            purpose=ctx.purpose,
            source_module=ctx.source_module,
            action=IMAGE_TRANSMISSION_ACTION,
            mime_type=request.mime_type,
            image_sha256=image_sha256,
            image_size_bytes=len(raw_image_bytes),
        )
        try:
            decision = await self._image_authorizer.authorize_image_transmission(auth_req)
        except Exception as exc:
            log_gateway_event(
                "image_policy_error",
                request_id=ctx.request_id,
                tenant_id=ctx.tenant_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
                privacy_code="external_image_policy_error",
                error_type=type(exc).__name__,
                outcome="denied",
            )
            raise EgressEnforcementError(
                "Privacy policy image authorization failed closed.",
                privacy_code="external_image_policy_error",
                request_id=ctx.request_id,
                provider_id=request.target.provider_id,
                model_id=request.target.model_id,
                operation=op.value,
            ) from exc

        verified_auth = verify_image_transmission_authorization(
            decision,
            expected=auth_req,
            verification_key=self._image_auth_key,
        )

        scope = self._gateway.new_scope(ctx)
        counters = _SanitizationCounters()
        try:
            policy_rules = await self._resolve_policy_rules(ctx, db)
            sanitized_target, scope = await self._sanitize_target_options(
                request.target,
                ctx=ctx,
                operation=op,
                scope=scope,
                db=db,
                counters=counters,
                policy_rules=policy_rules,
            )
            sanitized_instruction, scope = await self._sanitize_single_text(
                request.instruction,
                ctx=ctx,
                scope=scope,
                db=db,
                counters=counters,
                policy_rules=policy_rules,
            )
        except Exception as exc:
            self._handle_egress_exception(exc, ctx=ctx, target=request.target, operation=op)
        finally:
            scope.clear()

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        body_payload = {
            "instruction": sanitized_instruction,
            "mime_type": request.mime_type,
            "image_sha256": image_sha256,
            "image_size_bytes": len(raw_image_bytes),
            "image_authorization_id": verified_auth.authorization_id,
        }
        canonical_str = build_effective_request_canonical_json(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=op,
            target=sanitized_target,
            body=body_payload,
        )
        digest = hashlib.sha256(canonical_str.encode("utf-8")).hexdigest()
        raw_input_sha256 = hashlib.sha256(request.instruction.encode("utf-8")).hexdigest()
        summary = self._build_summary(
            ctx=ctx, operation=op, digest=digest, counters=counters, elapsed_ms=elapsed_ms
        )
        attestation = self._mint_attestation(
            ctx=ctx, target=sanitized_target, operation=op, effective_request_sha256=digest
        )
        self._register_pending_receipt_context(
            attestation=attestation,
            ctx=ctx,
            canonical_sent_text=canonical_str,
            raw_input_sha256=raw_input_sha256,
            sanitized_digest=digest,
            counters=counters,
        )
        return SanitizedVisionOCRPayload(
            request_id=ctx.request_id,
            tenant_id=str(ctx.tenant_id),
            user_id=str(ctx.user_id),
            session_id=str(ctx.session_id),
            agent_id=str(ctx.agent_id),
            source_module=ctx.source_module,
            purpose=ctx.purpose,
            operation=op,
            target=sanitized_target,
            sanitized_request_sha256=digest,
            egress_summary=summary,
            egress_attestation=attestation,
            image_bytes=raw_image_bytes,
            mime_type=request.mime_type,
            instruction=sanitized_instruction,
            image_sha256=image_sha256,
            image_authorization_id=verified_auth.authorization_id,
        )
