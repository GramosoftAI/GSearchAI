"""Tests for Indian Identifiers (validated) and Financial PII/PCI detection."""

from app.modules.privacy_gateway import CanonicalEntityType, PrivacyGateway
from .conftest import make_synthetic_aadhaar, make_synthetic_gstin


def test_aadhaar_valid_vs_invalid_verhoeff(gateway: PrivacyGateway):
    valid_aadhaar = make_synthetic_aadhaar("23456789012")
    formatted_aadhaar = f"{valid_aadhaar[:4]} {valid_aadhaar[4:8]} {valid_aadhaar[8:]}"
    # Flip last digit -> guaranteed invalid Verhoeff checksum
    bad_last_digit = str((int(valid_aadhaar[-1]) + 1) % 10)
    invalid_aadhaar = valid_aadhaar[:-1] + bad_last_digit
    invalid_leading_zero = "034567890123"

    text = f"Valid Aadhaar: {formatted_aadhaar}. Random 12 digits: {invalid_aadhaar} and {invalid_leading_zero}."
    detections = gateway.detect(text)
    aadhaars = [text[d.start : d.end] for d in detections if d.entity_type == CanonicalEntityType.IN_AADHAAR.value]

    assert aadhaars == [formatted_aadhaar]
    assert invalid_aadhaar not in aadhaars
    assert invalid_leading_zero not in aadhaars


def test_pan_valid_vs_invalid_category_char(gateway: PrivacyGateway):
    text = "PAN ABCPE1234F is valid personal PAN, while ZZZZZ9999Z has invalid 4th char Z."
    detections = gateway.detect(text)
    pans = [text[d.start : d.end] for d in detections if d.entity_type == CanonicalEntityType.IN_PAN.value]

    assert pans == ["ABCPE1234F"]


def test_gstin_valid_absorbs_inner_pan_and_rejects_bad_checksum(gateway: PrivacyGateway):
    valid_gst = make_synthetic_gstin("29ABCPE1234F1Z")
    wrong_char = "0" if valid_gst[-1] != "0" else "1"
    invalid_gst = valid_gst[:-1] + wrong_char

    text = f"Supplier GSTIN: {valid_gst}. Invalid code: {invalid_gst}."
    detections = gateway.detect(text)
    gst_dets = [d for d in detections if d.entity_type == CanonicalEntityType.IN_GSTIN.value]
    pan_dets = [d for d in detections if d.entity_type == CanonicalEntityType.IN_PAN.value]

    assert [text[d.start : d.end] for d in gst_dets] == [valid_gst]
    # Embedded PAN inside valid GSTIN MUST be resolved cleanly (no duplicate overlap),
    # whereas invalid_gst's valid inner PAN (also ABCPE1234F) may still match standalone PAN.
    for p in pan_dets:
        assert not (p.start >= gst_dets[0].start and p.end <= gst_dets[0].end)


def test_ifsc_upi_passport_and_driving_licence(gateway: PrivacyGateway):
    text = (
        "IFSC: HDFC0001234 (ignore fake ABCD9001234), "
        "UPI: arun.kumar@okicici (and normal mail arun@example.com), "
        "Passport No: P9123456 vs bare invoice code R8765432, "
        "DL: KA0120190045678 vs fake state ZZ0120190045678."
    )
    detections = gateway.detect(text)
    by_type = {}
    for d in detections:
        by_type.setdefault(d.entity_type, []).append(text[d.start : d.end])

    assert by_type.get(CanonicalEntityType.IN_IFSC.value) == ["HDFC0001234"]
    assert by_type.get(CanonicalEntityType.IN_UPI_ID.value) == ["arun.kumar@okicici"]
    assert by_type.get(CanonicalEntityType.EMAIL_ADDRESS.value) == ["arun@example.com"]
    assert by_type.get(CanonicalEntityType.IN_PASSPORT.value) == ["P9123456"]
    assert by_type.get(CanonicalEntityType.IN_DRIVING_LICENCE.value) == ["KA0120190045678"]


def test_financial_credit_card_luhn_and_context_bank_account(gateway: PrivacyGateway):
    # Synthetic Luhn-valid test PANs only
    text = (
        "Credit card 4111-1111-1111-1111 is valid, while 4111-1111-1111-1112 fails Luhn. "
        "Bank account number: 98765432101234. Bare order ref: 887766554433."
    )
    detections = gateway.detect(text)
    cards = [text[d.start : d.end] for d in detections if d.entity_type == CanonicalEntityType.CREDIT_CARD.value]
    accts = [text[d.start : d.end] for d in detections if d.entity_type == CanonicalEntityType.BANK_ACCOUNT.value]

    assert cards == ["4111-1111-1111-1111"]
    assert accts == ["98765432101234"]
    # Bare 12-digit order ref without bank context or valid Verhoeff should not falsely become BANK_ACCOUNT
    assert "887766554433" not in accts
