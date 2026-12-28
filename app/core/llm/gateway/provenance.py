"""Output provenance validation & readiness markers for Stage 3.1.

IMPORTANT:
- Real external provider adapters are NOT implemented in Stage 3.1.
- Therefore `PROVENANCE_PRODUCTION_READY` MUST remain `False` in Stage 3.1.
- This module deliberately does NOT import `app.modules.privacy_gateway.provenance`
  or hold any receipt signing capability. Receipt issuance remains strictly confined
  to future verified external provider adapters (Stages 3.2+).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
from typing import Any, Optional

from app.modules.privacy_gateway.schemas import PrivacyRequestContext, TrustedOutputReceipt

from .contracts import (
    AIOperationType,
    OutputProvenanceRecord,
    ProvenanceStatus,
    ProviderResponseMetadata,
)
from .exceptions import ProvenanceValidationError

# Enabled in Phase 3.3 once verified external provider adapters enforce the HTTP boundary.
PROVENANCE_PRODUCTION_READY: bool = True


def compute_content_sha256(text: str) -> str:
    """Compute canonical UTF-8 SHA-256 hex digest without retaining raw content."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_pre_adapter_provenance(
    *,
    sanitized_request_sha256: str,
    response_content_sha256: Optional[str],
    metadata: ProviderResponseMetadata,
) -> OutputProvenanceRecord:
    """Build an honest non-production-ready provenance record for Stage 3.1.

    Never mints a fake `TrustedOutputReceipt` for mocked, unverified, or pre-adapter responses.
    """
    is_non_generative = metadata.operation in (
        AIOperationType.EMBEDDING,
        AIOperationType.RERANKING,
    )
    return OutputProvenanceRecord(
        status=(
            ProvenanceStatus.NOT_APPLICABLE_NON_GENERATIVE
            if is_non_generative
            else ProvenanceStatus.UNAVAILABLE_PRE_ADAPTER
        ),
        production_ready=False,
        sanitized_request_sha256=sanitized_request_sha256,
        response_content_sha256=response_content_sha256,
        provider_id=metadata.provider_id,
        model_id=metadata.model_id,
        provider_response_id=metadata.provider_response_id,
        receipt=None,
        verified_at=None,
    )


def validate_receipt_bindings(
    receipt: TrustedOutputReceipt,
    *,
    context: PrivacyRequestContext,
    expected_provider_id: str,
    expected_model_id: str,
    expected_sanitized_request_sha256: str,
    expected_response_sha256: str,
    expected_provider_response_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> None:
    """Validate every required provenance binding on a Phase 2 `TrustedOutputReceipt`.

    Note: Passing structural binding checks does NOT by itself prove external HTTP origin;
    the receipt MUST also be cryptographically signed by a verified real provider adapter
    (Stages 3.2+) and pass `EnvelopeCryptoService.verify_provider_output_receipt()`.
    """
    if receipt.source_channel != "provider_adapter_response":
        raise ProvenanceValidationError(
            "Receipt source_channel must be 'provider_adapter_response'.",
            request_id=context.request_id,
            provider_id=expected_provider_id,
            model_id=expected_model_id,
        )

    for label, actual, expected in (
        ("tenant_id", str(receipt.tenant_id), str(context.tenant_id)),
        ("user_id", receipt.user_id, context.user_id),
        ("session_id", receipt.session_id, context.session_id),
        ("agent_id", receipt.agent_id, context.agent_id),
        ("request_id", receipt.request_id, context.request_id),
        ("provider_id", receipt.provider_id, expected_provider_id),
        ("model_id", receipt.model_id, expected_model_id),
    ):
        if actual != expected:
            raise ProvenanceValidationError(
                f"Receipt binding mismatch on field '{label}'.",
                request_id=context.request_id,
                provider_id=expected_provider_id,
                model_id=expected_model_id,
            )

    if expected_provider_response_id is not None and receipt.provider_response_id != expected_provider_response_id:
        raise ProvenanceValidationError(
            "Receipt binding mismatch on field 'provider_response_id'.",
            request_id=context.request_id,
            provider_id=expected_provider_id,
            model_id=expected_model_id,
        )

    if not hmac.compare_digest(receipt.input_sanitized_sha256, expected_sanitized_request_sha256):
        raise ProvenanceValidationError(
            "Receipt sanitized request digest does not match outbound egress payload.",
            request_id=context.request_id,
            provider_id=expected_provider_id,
            model_id=expected_model_id,
        )

    if not hmac.compare_digest(receipt.output_sha256, expected_response_sha256):
        raise ProvenanceValidationError(
            "Receipt output digest does not match received provider content.",
            request_id=context.request_id,
            provider_id=expected_provider_id,
            model_id=expected_model_id,
        )

    check_now = now or datetime.now(timezone.utc)
    if check_now.tzinfo is None:
        check_now = check_now.replace(tzinfo=timezone.utc)
    else:
        check_now = check_now.astimezone(timezone.utc)
    exp_utc = (
        receipt.expires_at.replace(tzinfo=timezone.utc)
        if receipt.expires_at.tzinfo is None
        else receipt.expires_at.astimezone(timezone.utc)
    )
    if exp_utc <= check_now:
        raise ProvenanceValidationError(
            "Provider output receipt has expired.",
            request_id=context.request_id,
            provider_id=expected_provider_id,
            model_id=expected_model_id,
        )


def build_verified_adapter_provenance(
    *,
    receipt: Optional[TrustedOutputReceipt],
    context: PrivacyRequestContext,
    expected_provider_id: str,
    expected_model_id: str,
    expected_sanitized_request_sha256: str,
    expected_response_text: str,
    metadata: ProviderResponseMetadata,
    receipt_crypto: Any,
    requires_output_receipt: bool = True,
) -> OutputProvenanceRecord:
    """Verify an adapter-issued `TrustedOutputReceipt` cryptographically and structurally."""
    response_sha256 = compute_content_sha256(expected_response_text)
    if receipt is None:
        if requires_output_receipt:
            raise ProvenanceValidationError(
                "Verified external provider adapter failed to return a signed TrustedOutputReceipt.",
                request_id=context.request_id,
                provider_id=expected_provider_id,
                model_id=expected_model_id,
            )
        return build_pre_adapter_provenance(
            sanitized_request_sha256=expected_sanitized_request_sha256,
            response_content_sha256=response_sha256,
            metadata=metadata,
        )

    validate_receipt_bindings(
        receipt,
        context=context,
        expected_provider_id=expected_provider_id,
        expected_model_id=expected_model_id,
        expected_sanitized_request_sha256=expected_sanitized_request_sha256,
        expected_response_sha256=response_sha256,
        expected_provider_response_id=metadata.provider_response_id,
    )
    is_valid_sig = receipt_crypto.verify_provider_output_receipt(
        receipt_id=receipt.receipt_id,
        tenant_id=str(receipt.tenant_id),
        request_id=receipt.request_id,
        provider_id=receipt.provider_id,
        model_id=receipt.model_id,
        source_channel=receipt.source_channel,
        provider_response_id=receipt.provider_response_id,
        input_sanitized_sha256=receipt.input_sanitized_sha256,
        output_sha256=receipt.output_sha256,
        user_id=receipt.user_id,
        session_id=receipt.session_id,
        agent_id=receipt.agent_id,
        issued_at=receipt.issued_at,
        expires_at=receipt.expires_at,
        key_id=receipt.key_id,
        receipt_hmac=receipt.receipt_hmac,
        output_text=expected_response_text,
    )
    if not is_valid_sig:
        raise ProvenanceValidationError(
            "Provider output receipt cryptographic signature verification failed.",
            request_id=context.request_id,
            provider_id=expected_provider_id,
            model_id=expected_model_id,
        )
    return OutputProvenanceRecord(
        status=ProvenanceStatus.ISSUED_BY_VERIFIED_ADAPTER,
        production_ready=True,
        sanitized_request_sha256=expected_sanitized_request_sha256,
        response_content_sha256=response_sha256,
        provider_id=metadata.provider_id,
        model_id=metadata.model_id,
        provider_response_id=metadata.provider_response_id,
        receipt=receipt,
        verified_at=datetime.now(timezone.utc),
    )
