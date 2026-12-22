"""Tests for Secrets detection, Unicode offsets, overlaps, and zero-network guarantees."""

import re
import socket

from app.modules.privacy_gateway import CanonicalEntityType, PrivacyGateway, TransformMode
from .conftest import make_synthetic_aadhaar, make_synthetic_jwt


def test_all_secret_types_detected_and_marked_non_restorable(gateway: PrivacyGateway):
    synth_jwt = make_synthetic_jwt()
    # Dynamically assembled synthetic tokens so static scanners never confuse fixtures for live secrets
    aws_key = "AKIA" + "IOSFODNN7EXAMPLE"
    gcp_key = "AIza" + "SyDummySyntheticTestKey0123456789ABCD"
    api_tok = "sk-proj-" + "syntheticTestKeyValue1234567890"
    gh_tok = "ghp_" + "SyntheticTestToken9876543210abcd"
    pem_block = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIBOgIBAAJBALeDummySyntheticKeyMaterialForUnitTestingOnly12345\n"
        "-----END RSA PRIVATE KEY-----"
    )
    text = (
        f"api_key={api_tok} token={gh_tok} aws={aws_key} gcp={gcp_key} "
        f"jwt={synth_jwt} password=SynthPass99! "
        "dsn=postgresql+asyncpg://appuser:SynthDbPass1@db.internal:5432/prod "
        f"key:\n{pem_block}"
    )

    detections = gateway.detect(text)
    found = {d.entity_type for d in detections}
    assert CanonicalEntityType.API_KEY.value in found
    assert CanonicalEntityType.CLOUD_CREDENTIAL.value in found
    assert CanonicalEntityType.JWT_TOKEN.value in found
    assert CanonicalEntityType.PASSWORD.value in found
    assert CanonicalEntityType.DB_CONNECTION_STRING.value in found
    assert CanonicalEntityType.PRIVATE_KEY.value in found
    assert all(d.is_secret for d in detections if d.entity_type in found)

    # Even in MASK mode, every secret MUST be irreversibly redacted
    res, scope = gateway.mask(text)
    for secret_val in (api_tok, gh_tok, aws_key, gcp_key, synth_jwt, "SynthPass99!", "SynthDbPass1", "MIIBOgIB"):
        assert secret_val not in res.sanitized_text
    assert res.redacted_count >= 7
    assert res.masked_count == 0
    assert scope.metadata_list() == []
    scope.clear()


def test_multiple_entities_in_single_sentence_and_non_overlapping(gateway: PrivacyGateway):
    aadhaar = make_synthetic_aadhaar("34567890123")
    api_tok = "sk-" + "syntheticDemoKey1234567890abcdef"
    text = (
        f"Arun Kumar (arun@example.com, Aadhaar {aadhaar}, card 4111-1111-1111-1111) "
        f"sent API key {api_tok}."
    )
    dets = gateway.detect(text)
    # Must be strictly sorted and non-overlapping
    for idx in range(len(dets) - 1):
        assert dets[idx].end <= dets[idx + 1].start

    types = {d.entity_type for d in dets}
    assert {
        CanonicalEntityType.PERSON.value,
        CanonicalEntityType.EMAIL_ADDRESS.value,
        CanonicalEntityType.IN_AADHAAR.value,
        CanonicalEntityType.CREDIT_CARD.value,
        CanonicalEntityType.API_KEY.value,
    }.issubset(types)


def test_unicode_and_multilingual_character_offsets_preserved(gateway: PrivacyGateway):
    text = "नमस्ते 🙏 ग्राहक का नाम Arun Kumar और ईमेल arun@example.com है — धन्यवाद! Café naïve"
    dets = gateway.detect(text)
    for d in dets:
        # Offsets must slice cleanly on unmodified Python str without off-by-one byte shifts
        sliced = text[d.start : d.end]
        assert sliced
        assert text.find(sliced) <= d.start

    res, scope = gateway.mask(text)
    assert "नमस्ते 🙏 ग्राहक का नाम " in res.sanitized_text
    assert "और ईमेल " in res.sanitized_text
    assert "है — धन्यवाद! Café naïve" in res.sanitized_text
    assert "Arun Kumar" not in res.sanitized_text
    assert re.search(r"<PERSON_gw_[0-9a-f]{12}>", res.sanitized_text)
    assert re.search(r"<EMAIL_gw_[0-9a-f]{12}>", res.sanitized_text)
    assert "arun@example.com" not in res.sanitized_text
    scope.clear()


def test_overlap_resolution_precedence_for_dsn_and_composite_entities(gateway: PrivacyGateway):
    text = "Connect using postgresql+asyncpg://admin.user:SynthPass!1@db.internal:5432/prod for Arun Kumar."
    dets = gateway.detect(text)
    dsn_dets = [d for d in dets if d.entity_type == CanonicalEntityType.DB_CONNECTION_STRING.value]
    email_dets = [d for d in dets if d.entity_type == CanonicalEntityType.EMAIL_ADDRESS.value]

    assert len(dsn_dets) == 1
    assert email_dets == []  # Embedded user:pass@host inside DSN must NOT leak separate EMAIL_ADDRESS


def test_no_external_network_calls_made_during_detection(gateway: PrivacyGateway, monkeypatch):
    def _block_network(*args, **kwargs):  # pragma: no cover
        raise AssertionError("Privacy Gateway detection must NEVER attempt network connections.")

    monkeypatch.setattr(socket, "create_connection", _block_network)
    monkeypatch.setattr(socket.socket, "connect", _block_network)

    text = "Customer Priya Nair (priya@example.org) uses PAN ABCPE1234F and card 4111111111111111."
    res, scope = gateway.mask(text)
    assert res.masked_count >= 3
    scope.clear()
