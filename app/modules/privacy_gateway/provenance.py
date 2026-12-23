"""Internal Phase 3 provider-boundary Trusted Output Receipt signer (NOT public API).

INTERNAL CAPABILITY NOTICE:
- Intentionally omitted from `app.modules.privacy_gateway` public exports (`__all__`).
- NOT production-usable for autonomous provenance until Phase 3 universal provider adapters
  enforce the trusted external-response boundary (issuing receipts ONLY after receiving and
  validating a live external provider HTTP/SDK response using the exact outbound sanitized request
  and returned response).
- Routes, user-facing services, and general application code must NEVER import or call this module.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import re
from typing import FrozenSet, List, Optional
from uuid import uuid4

from .config import PrivacyGatewayConfig
from .crypto import EnvelopeCryptoService
from .exceptions import PrivacyRestorationError
from .schemas import PrivacyRequestContext, SanitizationResult, TrustedOutputReceipt

# Intentionally empty: external `from ...provenance import *` exports nothing.
__all__: List[str] = []

RECEIPT_PROVENANCE_PRODUCTION_READY: bool = False
TRUSTED_RESPONSE_BOUNDARY_ENFORCED_IN_PHASE: int = 3

_VALID_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/-]{2,128}$")
_FORBIDDEN_PROVIDER_LABELS: FrozenSet[str] = frozenset(
    {
        "user",
        "user_input",
        "client",
        "client_input",
        "human",
        "untrusted",
        "unknown",
        "raw_input",
        "direct",
        "webhook_input",
    }
)


class _InternalProviderAdapterCapability:
    """Internal capability token reserved exclusively for Phase 3 provider adapters."""

    __slots__ = ()


_INTERNAL_PROVIDER_ADAPTER_CAPABILITY = _InternalProviderAdapterCapability()


class _InternalProviderOutputReceiptIssuer:
    """Internal provider-adapter-only signer issuing request-bound `TrustedOutputReceipt`s.

    Security contract & limitation:
    - Not publicly exported; routes, user-facing services, and general app callers must never
      instantiate or hold `_InternalProviderOutputReceiptIssuer`.
    - Because Phase 3 provider adapters are not yet wired in Phase 2, this issuer is internal
      cryptographic scaffolding and is NOT production-usable as standalone proof of external
      LLM provenance until Phase 3 adapters restrict invocation to validated external responses.
    - Requires the exact sanitized prompt dispatched externally (`sent_sanitized_text`), verifying
      its SHA-256 matches `sanitization.sanitized_text_sha256`.
    - Rejects un-sanitized input passthrough when `sanitization.has_sensitive_data` is true.
    - Signs with domain-separated `provider_receipt_key` (or dedicated HKDF purpose when split
      deployment key is not set), never permitting bare strings to masquerade as `ai_output`.
    """

    def __init__(
        self,
        config: PrivacyGatewayConfig,
        *,
        _capability: _InternalProviderAdapterCapability,
        crypto: Optional[EnvelopeCryptoService] = None,
    ) -> None:
        if not isinstance(_capability, _InternalProviderAdapterCapability):
            raise PrivacyRestorationError(
                "_InternalProviderOutputReceiptIssuer requires the internal provider-adapter capability."
            )
        self.config = config
        self.crypto = crypto or EnvelopeCryptoService(config)

    def issue_receipt(
        self,
        *,
        sanitization: SanitizationResult,
        context: PrivacyRequestContext,
        provider_id: str,
        model_id: str,
        sent_sanitized_text: str,
        provider_output_text: str,
        provider_response_id: Optional[str] = None,
        source_channel: str = "provider_adapter_response",
        now: Optional[datetime] = None,
    ) -> TrustedOutputReceipt:
        """Issue a time-bounded, request-bound `TrustedOutputReceipt` for an external AI response."""
        if not self.config.enabled:
            raise PrivacyRestorationError("Privacy Gateway is disabled; cannot issue output receipt.")
        if context is None or not context.tenant_id:
            raise PrivacyRestorationError("Output receipt requires tenant_id in PrivacyRequestContext.")
        if not isinstance(sanitization, SanitizationResult):
            raise PrivacyRestorationError("Output receipt requires a valid SanitizationResult.")
        if sanitization.request_id != context.request_id:
            raise PrivacyRestorationError("Output receipt request_id mismatch against SanitizationResult.")
        if source_channel != "provider_adapter_response":
            raise PrivacyRestorationError(
                f"Rejected untrusted output receipt source_channel '{source_channel}'."
            )

        clean_provider = (provider_id or "").strip()
        clean_model = (model_id or "").strip()
        if (
            not clean_provider
            or clean_provider.lower() in _FORBIDDEN_PROVIDER_LABELS
            or not _VALID_ID_TOKEN_RE.fullmatch(clean_provider)
        ):
            raise PrivacyRestorationError(
                "Output receipt requires an authorized external provider_id (cannot be user/untrusted)."
            )
        if not clean_model or not _VALID_ID_TOKEN_RE.fullmatch(clean_model):
            raise PrivacyRestorationError("Output receipt requires a valid external model_id.")

        if sent_sanitized_text is None or provider_output_text is None:
            raise PrivacyRestorationError("Output receipt requires non-null sent and received text.")

        sent_sha256 = hashlib.sha256(sent_sanitized_text.encode("utf-8")).hexdigest()
        expected_sanitized_sha256 = sanitization.sanitized_text_sha256 or hashlib.sha256(
            sanitization.sanitized_text.encode("utf-8")
        ).hexdigest()
        if not hmac.compare_digest(sent_sha256, expected_sanitized_sha256):
            raise PrivacyRestorationError(
                "Outbound prompt hash does not match gateway-sanitized payload; receipt denied."
            )

        # Prevent echoing raw unsanitized sensitive input verbatim as "AI output"
        out_sha256_probe = hashlib.sha256(provider_output_text.encode("utf-8")).hexdigest()
        if (
            sanitization.input_text_sha256
            and sanitization.has_sensitive_data
            and not hmac.compare_digest(sanitization.input_text_sha256, expected_sanitized_sha256)
            and hmac.compare_digest(out_sha256_probe, sanitization.input_text_sha256)
        ):
            raise PrivacyRestorationError(
                "Untrusted raw sensitive input cannot be attested as provider output."
            )

        issued_at = now or datetime.now(timezone.utc)
        if issued_at.tzinfo is None:
            issued_at = issued_at.replace(tzinfo=timezone.utc)
        else:
            issued_at = issued_at.astimezone(timezone.utc)
        expires_at = issued_at + timedelta(seconds=self.config.provider_receipt_max_age_seconds)
        receipt_id = f"rcpt_{uuid4().hex}"

        used_key_id, out_sha256, receipt_hmac = self.crypto.sign_provider_output_receipt(
            receipt_id=receipt_id,
            tenant_id=str(context.tenant_id),
            request_id=context.request_id,
            provider_id=clean_provider,
            model_id=clean_model,
            source_channel="provider_adapter_response",
            provider_response_id=provider_response_id,
            input_sanitized_sha256=expected_sanitized_sha256,
            output_text=provider_output_text,
            user_id=context.user_id,
            session_id=context.session_id,
            agent_id=context.agent_id,
            issued_at=issued_at,
            expires_at=expires_at,
            key_id=self.crypto.active_key_id,
        )
        return TrustedOutputReceipt(
            receipt_id=receipt_id,
            request_id=context.request_id,
            tenant_id=str(context.tenant_id),
            provider_id=clean_provider,
            model_id=clean_model,
            source_channel="provider_adapter_response",
            provider_response_id=provider_response_id,
            input_sanitized_sha256=expected_sanitized_sha256,
            output_sha256=out_sha256,
            user_id=context.user_id,
            session_id=context.session_id,
            agent_id=context.agent_id,
            issued_at=issued_at,
            expires_at=expires_at,
            key_id=used_key_id,
            receipt_hmac=receipt_hmac,
        )
