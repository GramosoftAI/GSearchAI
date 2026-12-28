"""Unit tests for Phase 5 ResponseInspector outbound scrubbing and receipt-attested unmasking."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib

from pydantic import SecretStr
import pytest

from app.modules.privacy_gateway.config import PrivacyGatewayConfig
from app.modules.privacy_gateway.crypto import EnvelopeCryptoService
from app.modules.privacy_gateway.enforcement import (
    ResponseInspector,
    UNVERIFIED_PLACEHOLDER_MARKER,
)
from app.modules.privacy_gateway.exceptions import PrivacyRestorationError
from app.modules.privacy_gateway.provenance import (
    _INTERNAL_PROVIDER_ADAPTER_CAPABILITY,
    _InternalProviderOutputReceiptIssuer,
)
from app.modules.privacy_gateway.schemas import PrivacyRequestContext, TrustedOutputReceipt
from app.modules.privacy_gateway.service import PrivacyGateway


def _ctx(req_id: str = "req-resp-1") -> PrivacyRequestContext:
    return PrivacyRequestContext(
        request_id=req_id,
        tenant_id="11111111-1111-1111-1111-111111111111",
        user_id="22222222-2222-2222-2222-222222222222",
        session_id="33333333-3333-3333-3333-333333333333",
        agent_id="44444444-4444-4444-4444-444444444444",
        source_module="rag",
        purpose="generate_answer",
    )


def _crypto_cfg() -> PrivacyGatewayConfig:
    return PrivacyGatewayConfig(
        persistent_mappings_enabled=True,
        active_key_id="k1",
        keyring={"k1": SecretStr("test-master-secret-key-at-least-32-chars-0001")},
    )


def _issue_receipt(
    *,
    ctx: PrivacyRequestContext,
    sanitization,
    raw_output: str,
    crypto: EnvelopeCryptoService,
) -> TrustedOutputReceipt:
    issuer = _InternalProviderOutputReceiptIssuer(
        _crypto_cfg(),
        _capability=_INTERNAL_PROVIDER_ADAPTER_CAPABILITY,
    )
    return issuer.issue_receipt(
        sanitization=sanitization,
        context=ctx,
        provider_id="deepinfra",
        model_id="deepseek-ai/DeepSeek-V3",
        sent_sanitized_text=sanitization.sanitized_text,
        provider_output_text=raw_output,
        provider_response_id="resp-123",
    )


def test_response_inspector_denies_restoration_without_receipt_or_authorizer():
    gw = PrivacyGateway(PrivacyGatewayConfig(enabled=True, enable_nlp_ner=False))
    inspector = ResponseInspector(gateway=gw)
    ctx = _ctx("req-no-receipt")
    san, scope = gw.sanitize("Contact arun@example.com", context=ctx)
    tok = scope.metadata_list()[0].placeholder

    with pytest.raises(PrivacyRestorationError, match="TrustedOutputReceipt"):
        inspector.inspect_text(
            f"Reply to {tok}",
            context=ctx,
            sanitization=san,
            scope=scope,
            authorizer=lambda tok, etype, c: True,
            allow_restoration=True,
        )

    with pytest.raises(PrivacyRestorationError, match="authorizer"):
        inspector.inspect_text(
            f"Reply to {tok}",
            context=ctx,
            sanitization=san,
            scope=scope,
            allow_restoration=True,
        )


def test_response_inspector_restores_authorized_pii_only_and_scrubs_secrets_and_forged_tokens():
    cfg = _crypto_cfg().model_copy(update={"enable_nlp_ner": False})
    crypto = EnvelopeCryptoService(cfg)
    gw = PrivacyGateway(cfg)
    inspector = ResponseInspector(gateway=gw)
    ctx = _ctx("req-attested")

    san, scope = gw.sanitize("User arun@example.com owns card 4532015112830366", context=ctx)
    email_tok = next(m.placeholder for m in scope.metadata_list() if m.entity_type == "EMAIL_ADDRESS")
    card_tok = next(m.placeholder for m in scope.metadata_list() if m.entity_type == "CREDIT_CARD")

    raw_llm_output = (
        f"Emailed {email_tok}, skipped {card_tok}, bogus <PERSON_gw_000011112222>, "
        f"and secret ghp_0123456789abcdef0123456789abcdef012345."
    )
    receipt = _issue_receipt(ctx=ctx, sanitization=san, raw_output=raw_llm_output, crypto=crypto)

    # Selective policy: allow EMAIL_ADDRESS restore, deny CREDIT_CARD restore
    res = inspector.inspect_text(
        raw_llm_output,
        context=ctx,
        sanitization=san,
        receipt=receipt,
        scope=scope,
        authorizer=lambda tok, etype, c: etype == "EMAIL_ADDRESS",
        allow_restoration=True,
        scrub_leaked_secrets=True,
        scrub_leaked_pii=False,
    )

    assert res.provenance_verified is True
    assert res.restoration_applied is True
    assert res.had_leaked_secrets is True
    assert res.had_untrusted_placeholders is True
    assert "arun@example.com" in res.inspected_text
    assert card_tok in res.inspected_text  # Unauthorized entity remains masked
    assert "4532015112830366" not in res.inspected_text
    assert "ghp_" not in res.inspected_text
    assert "[REDACTED_SECRET]" in res.inspected_text
    assert UNVERIFIED_PLACEHOLDER_MARKER in res.inspected_text
    assert "arun@example.com" not in repr(res)


def test_response_inspector_rejects_tampered_receipt_digest():
    cfg = _crypto_cfg().model_copy(update={"enable_nlp_ner": False})
    crypto = EnvelopeCryptoService(cfg)
    gw = PrivacyGateway(cfg)
    inspector = ResponseInspector(gateway=gw)
    ctx = _ctx("req-tampered")
    san, scope = gw.sanitize("Email arun@example.com", context=ctx)
    tok = scope.metadata_list()[0].placeholder

    receipt = _issue_receipt(
        ctx=ctx,
        sanitization=san,
        raw_output=f"Original {tok}",
        crypto=crypto,
    )
    # Tamper output text after receipt issuance
    with pytest.raises(PrivacyRestorationError):
        inspector.inspect_text(
            f"Tampered {tok}",
            context=ctx,
            sanitization=san,
            receipt=receipt,
            scope=scope,
            authorizer=lambda tok, etype, c: True,
            allow_restoration=True,
        )
