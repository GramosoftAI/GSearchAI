"""Phase 7 Fail-Closed Chaos Tests: Verify faults never expose plaintext."""

from __future__ import annotations

import uuid

from pydantic import SecretStr
import pytest

from app.core.llm.deepinfra_llm import DeepInfraLLMClient
from app.core.llm.gateway.exceptions import EgressContextValidationError
from app.modules.privacy_gateway.config import PrivacyGatewayConfig
from app.modules.privacy_gateway.crypto import EnvelopeCryptoService
from app.modules.privacy_gateway.exceptions import (
    PrivacyConfigurationError,
    PrivacyCryptoError,
    PrivacyGatewayError,
)
from app.modules.privacy_gateway.schemas import PrivacyRequestContext
from app.modules.privacy_gateway.service import PrivacyGateway


def _ctx() -> PrivacyRequestContext:
    return PrivacyRequestContext(
        request_id="req-chaos-1",
        tenant_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        source_module="chaos_test",
        purpose="fail_closed",
    )


def test_disabled_gateway_never_passes_through_plaintext():
    gw = PrivacyGateway(PrivacyGatewayConfig(enabled=False, enable_nlp_ner=False))
    with pytest.raises(PrivacyConfigurationError):
        gw.sanitize("Secret ABCPE1234F", context=_ctx())


def test_detector_exception_fails_closed_without_returning_plaintext(monkeypatch):
    gw = PrivacyGateway(PrivacyGatewayConfig(enabled=True, enable_nlp_ner=False))
    monkeypatch.setattr(gw.detector, "detect", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(PrivacyGatewayError):
        gw.sanitize("Customer Arun ABCPE1234F", context=_ctx())


def test_tampered_ciphertext_fails_closed_authentication():
    import base64

    cfg = PrivacyGatewayConfig(
        persistent_mappings_enabled=True,
        active_key_id="v1",
        keyring={"v1": SecretStr("master-secret-key-version-one-32chars-minimum-000111")},
    )
    crypto = EnvelopeCryptoService(cfg)
    tid = str(uuid.uuid4())
    req_id = "sess-1"
    dek = crypto.generate_dek()
    key_id, _ = crypto.wrap_dek(dek, tenant_id=tid, session_ref=req_id)
    ct = crypto.encrypt_value(
        "arun@example.com",
        dek=dek,
        tenant_id=tid,
        request_id=req_id,
        placeholder="<EMAIL_gw_010203040506>",
        entity_type="EMAIL_ADDRESS",
        key_id=key_id,
    )
    raw_blob = bytearray(base64.urlsafe_b64decode(ct[3:].encode("ascii")))
    raw_blob[-1] ^= 0xFF
    tampered = "v1:" + base64.urlsafe_b64encode(bytes(raw_blob)).decode("ascii")
    with pytest.raises(PrivacyCryptoError):
        crypto.decrypt_value(
            tampered,
            dek=dek,
            tenant_id=tid,
            request_id=req_id,
            placeholder="<EMAIL_gw_010203040506>",
            entity_type="EMAIL_ADDRESS",
            key_id=key_id,
        )


@pytest.mark.asyncio
async def test_missing_privacy_context_never_calls_provider_transport():
    client = DeepInfraLLMClient.__new__(DeepInfraLLMClient)
    with pytest.raises(EgressContextValidationError):
        await client.generate_cloud("PAN ABCPE1234F")
