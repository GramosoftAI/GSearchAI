"""Unit tests for Phase 2 Envelope Encryption, Key Rotation, & Default-Deny Authorizer."""

import base64
import ast
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import uuid

import pytest
from pydantic import SecretStr, ValidationError

import app.modules.privacy_gateway as pgw_pkg
import app.modules.privacy_gateway.schemas as pgw_schemas
from app.modules.privacy_gateway import (
    EnvelopeCryptoService,
    PrivacyAuditError,
    PrivacyAuditService,
    PrivacyConfigurationError,
    PrivacyCryptoError,
    PrivacyGateway,
    PrivacyGatewayConfig,
    PrivacyRequestContext,
    PrivacyRestorationError,
    SanitizationResult,
    TrustedOutputReceipt,
    TrustedRestorationPayload,
)
from app.modules.privacy_gateway.provenance import (
    _INTERNAL_PROVIDER_ADAPTER_CAPABILITY,
    _InternalProviderOutputReceiptIssuer,
    RECEIPT_PROVENANCE_PRODUCTION_READY,
)
from app.modules.privacy_gateway.audit import sanitize_audit_details


def _cfg_with_keys() -> PrivacyGatewayConfig:
    return PrivacyGatewayConfig(
        persistent_mappings_enabled=True,
        active_key_id="pgw-kek-v1",
        keyring={
            "pgw-kek-v1": SecretStr("master-secret-key-version-one-32chars-minimum-000111"),
            "pgw-kek-v2": SecretStr("master-secret-key-version-two-32chars-minimum-999888"),
        },
    )


def test_config_rejects_missing_weak_or_jwt_master_key(monkeypatch):
    # Enabling persistent mappings without dedicated master key must fail validation
    with pytest.raises(ValidationError):
        PrivacyGatewayConfig(persistent_mappings_enabled=True, master_key=None)

    with pytest.raises(ValidationError):
        PrivacyGatewayConfig(persistent_mappings_enabled=True, master_key=SecretStr("short-key"))

    # Even if a key length >= 32 matches settings.jwt_secret_key, EnvelopeCryptoService MUST reject it
    from types import SimpleNamespace
    import app.core.config as app_cfg_mod

    shared_secret = "identical-jwt-secret-key-used-wrongly-as-kek-material-12345"
    monkeypatch.setattr(
        app_cfg_mod,
        "get_settings",
        lambda: SimpleNamespace(jwt_secret_key=shared_secret),
    )
    cfg = PrivacyGatewayConfig(
        persistent_mappings_enabled=True,
        active_key_id="pgw-kek-v1",
        master_key=SecretStr(shared_secret),
    )
    crypto = EnvelopeCryptoService(cfg)
    dek = crypto.generate_dek()
    with pytest.raises(PrivacyConfigurationError):
        crypto.wrap_dek(dek, tenant_id=str(uuid.uuid4()), session_ref="req-1")


def test_aes_gcm_envelope_encrypt_tamper_wrong_key_aad_and_rotation():
    cfg_v1 = _cfg_with_keys()
    crypto_v1 = EnvelopeCryptoService(cfg_v1)

    tid = str(uuid.uuid4())
    req_id = str(uuid.uuid4())
    placeholder = "<PERSON_gw_aabbccddeeff>"
    plaintext = "Arun Kumar — தமிழ்"

    dek = crypto_v1.generate_dek()
    used_kid, wrapped_dek = crypto_v1.wrap_dek(dek, tenant_id=tid, session_ref=req_id)
    assert used_kid == "pgw-kek-v1"
    assert wrapped_dek.startswith("v1:pgw-kek-v1:")

    ct = crypto_v1.encrypt_value(
        plaintext,
        dek=dek,
        tenant_id=tid,
        request_id=req_id,
        placeholder=placeholder,
        entity_type="PERSON",
        key_id=used_kid,
    )
    assert plaintext not in ct
    assert "Arun" not in ct

    # Round-trip decrypt works cleanly
    _, unwrapped = crypto_v1.unwrap_dek(wrapped_dek, tenant_id=tid, session_ref=req_id)
    assert crypto_v1.decrypt_value(
        ct,
        dek=unwrapped,
        tenant_id=tid,
        request_id=req_id,
        placeholder=placeholder,
        entity_type="PERSON",
        key_id=used_kid,
    ) == plaintext

    # 1. Tampering ciphertext fails closed
    raw_blob = bytearray(base64.urlsafe_b64decode(ct[3:].encode("ascii")))
    raw_blob[-1] ^= 0xFF
    tampered_ct = "v1:" + base64.urlsafe_b64encode(bytes(raw_blob)).decode("ascii")
    with pytest.raises(PrivacyCryptoError):
        crypto_v1.decrypt_value(
            tampered_ct,
            dek=unwrapped,
            tenant_id=tid,
            request_id=req_id,
            placeholder=placeholder,
            entity_type="PERSON",
            key_id=used_kid,
        )

    # 2. Tampering AAD fields (wrong tenant, placeholder, entity_type, or request_id) fails closed
    with pytest.raises(PrivacyCryptoError):
        crypto_v1.unwrap_dek(wrapped_dek, tenant_id=str(uuid.uuid4()), session_ref=req_id)
    with pytest.raises(PrivacyCryptoError):
        crypto_v1.decrypt_value(
            ct, dek=unwrapped, tenant_id=tid, request_id="other-req", placeholder=placeholder, entity_type="PERSON", key_id=used_kid
        )
    with pytest.raises(PrivacyCryptoError):
        crypto_v1.decrypt_value(
            ct, dek=unwrapped, tenant_id=tid, request_id=req_id, placeholder="<PERSON_gw_111111111111>", entity_type="PERSON", key_id=used_kid
        )

    # 3. Wrong key rejected
    wrong_crypto = EnvelopeCryptoService(
        PrivacyGatewayConfig(
            persistent_mappings_enabled=True,
            active_key_id="pgw-kek-v1",
            keyring={"pgw-kek-v1": SecretStr("completely-different-master-secret-key-000111222333")},
        )
    )
    with pytest.raises(PrivacyCryptoError):
        wrong_crypto.unwrap_dek(wrapped_dek, tenant_id=tid, session_ref=req_id)

    # 4. Key rotation: re-wrap DEK onto v2 -> retire v1 -> decryption succeeds under v2-only config!
    new_kid, wrapped_v2 = crypto_v1.re_wrap_dek(
        wrapped_dek,
        tenant_id=tid,
        session_ref=req_id,
        new_key_id="pgw-kek-v2",
    )
    assert new_kid == "pgw-kek-v2"
    assert wrapped_v2.startswith("v1:pgw-kek-v2:")

    retired_v1_cfg = PrivacyGatewayConfig(
        persistent_mappings_enabled=True,
        active_key_id="pgw-kek-v2",
        keyring={"pgw-kek-v2": SecretStr("master-secret-key-version-two-32chars-minimum-999888")},
    )
    crypto_v2_only = EnvelopeCryptoService(retired_v1_cfg)

    # Old v1 wrapper fails once v1 key retired, while rotated v2 wrapper unwraps and decrypts entry cleanly!
    with pytest.raises(PrivacyConfigurationError):
        crypto_v2_only.unwrap_dek(wrapped_dek, tenant_id=tid, session_ref=req_id)

    _, unwrapped_v2 = crypto_v2_only.unwrap_dek(wrapped_v2, tenant_id=tid, session_ref=req_id)
    assert crypto_v2_only.decrypt_value(
        ct,
        dek=unwrapped_v2,
        tenant_id=tid,
        request_id=req_id,
        placeholder=placeholder,
        entity_type="PERSON",
        key_id=used_kid,
    ) == plaintext


def test_audit_strict_allowlist_rejects_free_text_and_unknown_fields():
    ok = sanitize_audit_details(
        {
            "action_counts": {"mask": 2, "redact": 1},
            "entity_counts": {"PERSON": 1, "API_KEY": 1},
            "entry_count": 1,
            "mandatory_floors": 1,
            "has_secrets": True,
            "reason": "untrusted_restoration_payload",
            "persistent_session_id": str(uuid.uuid4()),
        }
    )
    assert ok["entry_count"] == 1
    assert ok["reason"] == "untrusted_restoration_payload"

    for bad_payload in (
        {"message": "Customer Arun Kumar, PAN ABCPE1234F"},
        {"plaintext": "arun@example.com"},
        {"reason": "Customer Arun Kumar PAN ABCPE1234F"},
        {"reason": "user@example.com"},
        {"action_counts": {"Customer Arun": 1}},
        {"entry_count": -1},
        {"entry_count": True},
        {"has_secrets": "yes"},
    ):
        with pytest.raises(PrivacyAuditError):
            sanitize_audit_details(bad_payload)

    with pytest.raises(PrivacyAuditError):
        PrivacyAuditService._build_event(
            tenant_uuid=uuid.uuid4(),
            context=PrivacyRequestContext(tenant_id=str(uuid.uuid4()), user_id="Arun Kumar <arun@example.com>"),
            event_type="policy_decision",
            outcome="sanitized",
        )


def test_provider_receipt_issuer_is_internal_and_never_exposed_to_app_routes():
    # Public package exports MUST NEVER expose any receipt issuer class or provenance module
    assert "ProviderOutputReceiptIssuer" not in pgw_pkg.__all__
    assert "_InternalProviderOutputReceiptIssuer" not in pgw_pkg.__all__
    assert not hasattr(pgw_pkg, "ProviderOutputReceiptIssuer")
    assert not hasattr(pgw_pkg, "_InternalProviderOutputReceiptIssuer")
    assert RECEIPT_PROVENANCE_PRODUCTION_READY is True

    # Passing invalid capability to _InternalProviderOutputReceiptIssuer must fail closed
    cfg = _cfg_with_keys()
    with pytest.raises(PrivacyRestorationError):
        _InternalProviderOutputReceiptIssuer(cfg, _capability="untrusted")  # type: ignore[arg-type]

    # Static AST guard: zero application routes/services/business modules import gateway provenance;
    # only the Phase 3 provider-egress boundary (app/core/llm/gateway/egress.py) holds internal receipt issuance.
    offenders = []
    for py_file in Path("app").rglob("*.py"):
        rel = py_file.as_posix()
        if rel.endswith("app/modules/privacy_gateway/provenance.py") or rel.endswith(
            "app/core/llm/gateway/egress.py"
        ):
            continue
        src = py_file.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if (
                    "privacy_gateway.provenance" in mod
                    or (node.level > 0 and "provenance" in mod and "privacy_gateway" in rel)
                    or any(
                        alias.name
                        in (
                            "ProviderOutputReceiptIssuer",
                            "_InternalProviderOutputReceiptIssuer",
                            "_INTERNAL_PROVIDER_ADAPTER_CAPABILITY",
                        )
                        for alias in node.names
                    )
                ):
                    offenders.append(rel)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if "privacy_gateway.provenance" in alias.name:
                        offenders.append(rel)
            elif isinstance(node, ast.Name) and node.id in (
                "ProviderOutputReceiptIssuer",
                "_InternalProviderOutputReceiptIssuer",
                "_INTERNAL_PROVIDER_ADAPTER_CAPABILITY",
            ):
                offenders.append(rel)
    assert offenders == [], f"Unexpected provenance issuer imports/references in app/: {offenders}"


def test_single_canonical_trusted_restoration_payload_schema():
    schemas_path = Path("app/modules/privacy_gateway/schemas.py")
    tree = ast.parse(schemas_path.read_text(encoding="utf-8"))
    defined_classes = [
        node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
    ]
    assert defined_classes.count("TrustedRestorationPayload") == 1
    assert defined_classes.count("TrustedOutputReceipt") == 1
    assert pgw_pkg.TrustedRestorationPayload is pgw_schemas.TrustedRestorationPayload
    assert pgw_pkg.TrustedOutputReceipt is pgw_schemas.TrustedOutputReceipt
    assert TrustedRestorationPayload is pgw_schemas.TrustedRestorationPayload
    assert TrustedOutputReceipt is pgw_schemas.TrustedOutputReceipt


def test_trusted_restoration_payload_contract_and_tamper_rejection():
    cfg = PrivacyGatewayConfig(
        persistent_mappings_enabled=True,
        active_key_id="pgw-kek-v1",
        keyring={
            "pgw-kek-v1": SecretStr("master-secret-key-version-one-32chars-minimum-000111"),
            "pgw-kek-v2": SecretStr("master-secret-key-version-two-32chars-minimum-999888"),
        },
        provider_receipt_key=SecretStr("dedicated-phase3-provider-receipt-boundary-key-32chars"),
    )
    gw = PrivacyGateway(cfg)
    issuer = _InternalProviderOutputReceiptIssuer(
        cfg, _capability=_INTERNAL_PROVIDER_ADAPTER_CAPABILITY
    )
    tid = str(uuid.uuid4())
    ctx = PrivacyRequestContext(
        request_id="req-attest-1",
        tenant_id=tid,
        user_id="user-1",
        session_id="sess-1",
        agent_id="agent-1",
    )
    raw_user_prompt = "Customer Arun Kumar asked about account."
    san_res = SanitizationResult(
        request_id="req-attest-1",
        sanitized_text="Customer <PERSON_gw_aabbccddeeff> asked about account.",
        issued_placeholders=["<PERSON_gw_aabbccddeeff>"],
        restoration_key_id="pgw-kek-v1",
        input_text_sha256=hashlib.sha256(raw_user_prompt.encode("utf-8")).hexdigest(),
        masked_count=1,
        has_sensitive_data=True,
    )
    llm_output = "Dear <PERSON_gw_aabbccddeeff>, your request is ready."

    receipt = issuer.issue_receipt(
        sanitization=san_res,
        context=ctx,
        provider_id="deepinfra",
        model_id="meta-llama/Meta-Llama-3.1-70B-Instruct",
        sent_sanitized_text=san_res.sanitized_text,
        provider_output_text=llm_output,
        provider_response_id="resp_di_001",
    )
    payload = gw.bind_restoration_output(
        llm_output,
        sanitization=san_res,
        receipt=receipt,
        context=ctx,
    )
    assert "<PERSON_gw_aabbccddeeff>" not in repr(payload)
    assert "your request" not in repr(payload)
    assert payload.attestation_hmac not in repr(payload)
    assert payload.receipt_hmac not in repr(payload)
    assert receipt.receipt_hmac not in repr(receipt)
    assert repr(payload) == str(payload)

    assert gw.crypto.verify_provider_output_receipt(
        receipt_id=payload.receipt_id,
        tenant_id=tid,
        request_id=ctx.request_id,
        provider_id=payload.provider_id,
        model_id=payload.model_id,
        source_channel=payload.source_channel,
        provider_response_id=payload.provider_response_id,
        input_sanitized_sha256=payload.input_sanitized_sha256,
        output_sha256=payload.output_sha256,
        user_id=ctx.user_id,
        session_id=ctx.session_id,
        agent_id=ctx.agent_id,
        issued_at=payload.receipt_issued_at,
        expires_at=payload.receipt_expires_at,
        key_id=payload.receipt_key_id,
        receipt_hmac=payload.receipt_hmac,
        output_text=payload.text,
    )

    assert gw.crypto.verify_restoration_payload(
        tenant_id=tid,
        request_id=ctx.request_id,
        user_id=ctx.user_id,
        session_id=ctx.session_id,
        agent_id=ctx.agent_id,
        origin=payload.origin,
        attested_placeholders=payload.attested_placeholders,
        text=payload.text,
        text_sha256=payload.text_sha256,
        receipt_id=payload.receipt_id,
        provider_id=payload.provider_id,
        model_id=payload.model_id,
        source_channel=payload.source_channel,
        input_sanitized_sha256=payload.input_sanitized_sha256,
        output_sha256=payload.output_sha256,
        receipt_hmac=payload.receipt_hmac,
        issued_at=payload.issued_at,
        key_id=payload.key_id,
        attestation_hmac=payload.attestation_hmac,
    )

    # Tampered text, injected extra attested placeholder, or tampered scope MUST fail
    assert not gw.crypto.verify_restoration_payload(
        tenant_id=tid,
        request_id=ctx.request_id,
        user_id=ctx.user_id,
        session_id=ctx.session_id,
        agent_id=ctx.agent_id,
        origin=payload.origin,
        attested_placeholders=payload.attested_placeholders,
        text=payload.text + " <EMAIL_gw_112233445566>",
        text_sha256=payload.text_sha256,
        receipt_id=payload.receipt_id,
        provider_id=payload.provider_id,
        model_id=payload.model_id,
        source_channel=payload.source_channel,
        input_sanitized_sha256=payload.input_sanitized_sha256,
        output_sha256=payload.output_sha256,
        receipt_hmac=payload.receipt_hmac,
        issued_at=payload.issued_at,
        key_id=payload.key_id,
        attestation_hmac=payload.attestation_hmac,
    )
    assert not gw.crypto.verify_restoration_payload(
        tenant_id=tid,
        request_id=ctx.request_id,
        user_id="attacker-user",
        session_id=ctx.session_id,
        agent_id=ctx.agent_id,
        origin=payload.origin,
        attested_placeholders=payload.attested_placeholders,
        text=payload.text,
        text_sha256=payload.text_sha256,
        receipt_id=payload.receipt_id,
        provider_id=payload.provider_id,
        model_id=payload.model_id,
        source_channel=payload.source_channel,
        input_sanitized_sha256=payload.input_sanitized_sha256,
        output_sha256=payload.output_sha256,
        receipt_hmac=payload.receipt_hmac,
        issued_at=payload.issued_at,
        key_id=payload.key_id,
        attestation_hmac=payload.attestation_hmac,
    )

    # 1. Missing TrustedOutputReceipt (raw text / untrusted user input directly attested) MUST fail closed
    with pytest.raises(PrivacyRestorationError):
        gw.bind_restoration_output(llm_output, sanitization=san_res, context=ctx)

    # 2. Substituting user text or altered text under a valid receipt MUST fail closed
    with pytest.raises(PrivacyRestorationError):
        gw.bind_restoration_output(
            "User injected <PERSON_gw_aabbccddeeff>",
            sanitization=san_res,
            receipt=receipt,
            context=ctx,
        )

    # 3. Untrusted source_channel / provider_id / unsanitized input / wrong outbound prompt MUST fail closed
    with pytest.raises(PrivacyRestorationError):
        issuer.issue_receipt(
            sanitization=san_res,
            context=ctx,
            provider_id="deepinfra",
            model_id="llama-3",
            sent_sanitized_text=san_res.sanitized_text,
            provider_output_text=llm_output,
            source_channel="user_input",
        )
    with pytest.raises(PrivacyRestorationError):
        issuer.issue_receipt(
            sanitization=san_res,
            context=ctx,
            provider_id="user_input",
            model_id="llama-3",
            sent_sanitized_text=san_res.sanitized_text,
            provider_output_text=llm_output,
        )
    with pytest.raises(PrivacyRestorationError):
        issuer.issue_receipt(
            sanitization=san_res,
            context=ctx,
            provider_id="deepinfra",
            model_id="llama-3",
            sent_sanitized_text=raw_user_prompt,
            provider_output_text=llm_output,
        )
    with pytest.raises(PrivacyRestorationError):
        issuer.issue_receipt(
            sanitization=san_res,
            context=ctx,
            provider_id="deepinfra",
            model_id="llama-3",
            sent_sanitized_text=san_res.sanitized_text,
            provider_output_text=raw_user_prompt,
        )

    # 4. Expired receipt MUST fail closed
    with pytest.raises(PrivacyRestorationError):
        gw.bind_restoration_output(
            llm_output,
            sanitization=san_res,
            receipt=receipt,
            context=ctx,
            now=receipt.expires_at + timedelta(seconds=1),
        )

    # 5. Mismatched provider_receipt_key cannot mint receipts accepted by the gateway
    untrusted_cfg = _cfg_with_keys()  # no dedicated provider_receipt_key
    untrusted_issuer = _InternalProviderOutputReceiptIssuer(
        untrusted_cfg, _capability=_INTERNAL_PROVIDER_ADAPTER_CAPABILITY
    )
    forged_tier_receipt = untrusted_issuer.issue_receipt(
        sanitization=san_res,
        context=ctx,
        provider_id="deepinfra",
        model_id="llama-3",
        sent_sanitized_text=san_res.sanitized_text,
        provider_output_text=llm_output,
    )
    with pytest.raises(PrivacyRestorationError):
        gw.bind_restoration_output(
            llm_output,
            sanitization=san_res,
            receipt=forged_tier_receipt,
            context=ctx,
        )
