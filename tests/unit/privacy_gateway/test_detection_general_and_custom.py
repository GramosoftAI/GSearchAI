"""Tests for General PII, NER/context detection, Custom Entities, and Configuration."""

import re

import pytest

from app.modules.privacy_gateway import (
    CanonicalEntityType,
    CustomEntityDefinition,
    PrivacyConfigurationError,
    PrivacyGateway,
    PrivacyGatewayConfig,
    PrivacyRequestContext,
)


def test_general_pii_person_email_phone_dob_address(gateway: PrivacyGateway):
    text = (
        "My name is Arun Kumar and my email is arun@example.com. "
        "Call +91 98765 43210, DOB: 15/08/1992. "
        "Residence: 42 MG Road, Bengaluru 560001."
    )
    detections = gateway.detect(text)
    found_types = {d.entity_type for d in detections}

    assert CanonicalEntityType.PERSON.value in found_types
    assert CanonicalEntityType.EMAIL_ADDRESS.value in found_types
    assert CanonicalEntityType.PHONE_NUMBER.value in found_types
    assert CanonicalEntityType.DATE_OF_BIRTH.value in found_types
    assert CanonicalEntityType.PHYSICAL_ADDRESS.value in found_types

    addr_det = next(d for d in detections if d.entity_type == CanonicalEntityType.PHYSICAL_ADDRESS.value)
    addr_slice = text[addr_det.start : addr_det.end]
    assert "MG Road" in addr_slice
    assert "Bengaluru" in addr_slice
    assert "560001" in addr_slice


def test_false_positives_avoided_for_ordinary_dates_and_cities(gateway: PrivacyGateway):
    # Ordinary dates and standalone country/city mentions in prose must NOT falsely trigger DOB or ADDRESS
    text = "Q4 financial report published on 2026-12-22 confirms growth in India and Europe of 14%."
    detections = gateway.detect(text)
    found_types = {d.entity_type for d in detections}

    assert CanonicalEntityType.DATE_OF_BIRTH.value not in found_types
    assert CanonicalEntityType.PHYSICAL_ADDRESS.value not in found_types


def test_context_labeled_person_fallback_with_ner(gateway: PrivacyGateway):
    text = "Customer Name: priya nair requested an update."
    detections = gateway.detect(text)
    person_dets = [d for d in detections if d.entity_type == CanonicalEntityType.PERSON.value]
    assert person_dets
    assert any("priya nair" in text[d.start : d.end].lower() for d in person_dets)


def test_address_usa_style_and_indian_apartment_format(gateway: PrivacyGateway):
    text = (
        "Ship to Flat 402, Lotus Towers, Whitefield, Bangalore, Karnataka 560066 or "
        "123 Main Street, Austin, TX 78701."
    )
    detections = gateway.detect(text)
    addrs = [text[d.start : d.end] for d in detections if d.entity_type == CanonicalEntityType.PHYSICAL_ADDRESS.value]
    assert len(addrs) == 2
    assert any("560066" in a for a in addrs)
    assert any("78701" in a for a in addrs)


def test_custom_entity_configurable_and_context_gated(gateway: PrivacyGateway):
    custom_defs = [
        CustomEntityDefinition(
            entity_type="CUSTOMER_TOKEN_ID",
            patterns=[r"\bCUST-\d{5}\b"],
            confidence=0.90,
            placeholder_prefix="CUSTOMER_ID",
        ),
        CustomEntityDefinition(
            entity_type="INTERNAL_PROJECT_CODE",
            patterns=[r"\bPRJ-[A-Z]{3}-\d{3}\b"],
            context_keywords=["project", "internal"],
            require_context=True,
            confidence=0.80,
            context_boost=0.12,
        ),
        CustomEntityDefinition(
            entity_type="PROPRIETARY_KEY",
            patterns=[r"\bGSEARCH_PRIV_[A-Z0-9]{12}\b"],
            is_secret=True,
            confidence=0.95,
        ),
    ]
    ctx = PrivacyRequestContext(custom_entities=custom_defs)

    # Without context keyword nearby, PRJ-ABC-101 must NOT trigger; with context PRJ-XYZ-202 MUST trigger
    text_no_ctx = "Customer CUST-10025 saw code PRJ-ABC-101 on the dashboard."
    res_no_ctx, scope1 = gateway.mask(text_no_ctx, context=ctx)
    assert "CUST-10025" not in res_no_ctx.sanitized_text
    assert re.search(r"<CUSTOMER_ID_gw_[0-9a-f]{12}>", res_no_ctx.sanitized_text)
    assert "PRJ-ABC-101" in res_no_ctx.sanitized_text
    scope1.clear()

    text_with_ctx = "Our internal project PRJ-XYZ-202 uses key GSEARCH_PRIV_A1B2C3D4E5F6."
    res_ctx, scope2 = gateway.mask(text_with_ctx, context=ctx)
    assert "PRJ-XYZ-202" not in res_ctx.sanitized_text
    assert re.search(r"<INTERNAL_PROJECT_CODE_gw_[0-9a-f]{12}>", res_ctx.sanitized_text)
    assert "GSEARCH_PRIV_A1B2C3D4E5F6" not in res_ctx.sanitized_text
    assert "[REDACTED_SECRET]" in res_ctx.sanitized_text
    scope2.clear()


def test_unsafe_custom_regex_rejected_fail_closed(gateway: PrivacyGateway):
    bad_def = CustomEntityDefinition(
        entity_type="UNSAFE_PATTERN",
        patterns=[r"(a+)+$"],
    )
    ctx = PrivacyRequestContext(custom_entities=[bad_def])
    with pytest.raises(PrivacyConfigurationError):
        gateway.detect("aaaaaaab", context=ctx)


def test_configurable_entity_enablement_and_deterministic_results(gateway: PrivacyGateway):
    text = "Arun Kumar email is arun@example.com."
    ctx = PrivacyRequestContext(
        enabled_entities=[CanonicalEntityType.EMAIL_ADDRESS.value],
    )
    det1 = gateway.detect(text, context=ctx)
    det2 = gateway.detect(text, context=ctx)
    assert len(det1) == 1
    assert det1[0].entity_type == CanonicalEntityType.EMAIL_ADDRESS.value
    assert [(d.entity_type, d.start, d.end, d.confidence) for d in det1] == [
        (d.entity_type, d.start, d.end, d.confidence) for d in det2
    ]

    # Disabling EMAIL leaves only PERSON
    ctx_disabled = PrivacyRequestContext(
        disabled_entities=[CanonicalEntityType.EMAIL_ADDRESS.value]
    )
    det3 = gateway.detect(text, context=ctx_disabled)
    assert CanonicalEntityType.EMAIL_ADDRESS.value not in {d.entity_type for d in det3}
    assert CanonicalEntityType.PERSON.value in {d.entity_type for d in det3}


def test_config_from_app_settings():
    cfg = PrivacyGatewayConfig.from_app_settings()
    assert cfg.enabled is True
    assert cfg.fail_closed is True
    assert cfg.spacy_model_name == "en_core_web_sm"
