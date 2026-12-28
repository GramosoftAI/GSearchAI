"""Unit tests for Phase 6 telemetry, error log, and Langfuse scrubbing."""

from __future__ import annotations

import logging

from app.modules.instant_pdf.observability.config import InstantPDFLangfuseConfig
from app.modules.instant_pdf.observability.sanitization import make_langfuse_mask
from app.modules.privacy_gateway.observability import (
    PrivacyLogFilter,
    sanitize_telemetry_payload,
    sanitize_telemetry_text,
)


def test_sanitize_telemetry_text_scrubs_secrets_and_indian_pii():
    raw = (
        "Failed query for Arun Kumar (PAN ABCPE1234F, email arun@example.com) "
        "connecting to postgresql://admin:SuperSecretPass99@db.internal:5432/prod "
        "with key sk-proj-SecretTestKey1234567890ABCDEF"
    )
    scrubbed = sanitize_telemetry_text(raw, scrub_secrets=True, scrub_pii=True)
    assert "SuperSecretPass99" not in scrubbed
    assert "SecretTestKey1234567890ABCDEF" not in scrubbed
    assert "ABCPE1234F" not in scrubbed
    assert "arun@example.com" not in scrubbed
    assert "[REDACTED_SECRET]" in scrubbed
    assert "[REDACTED_" in scrubbed


def test_sanitize_telemetry_payload_redacts_sensitive_keys_nested():
    payload = {
        "tenant_id": "11111111-1111-1111-1111-111111111111",
        "headers": {"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", "x_api_key": "secret123"},
        "nested": [{"plaintext": "sensitive", "msg": "Email test@corp.com"}],
    }
    clean = sanitize_telemetry_payload(payload)
    assert clean["headers"]["Authorization"] == "[REDACTED_CREDENTIAL]"
    assert clean["headers"]["x_api_key"] == "[REDACTED_CREDENTIAL]"
    assert clean["nested"][0]["plaintext"] == "[REDACTED_CREDENTIAL]"
    assert "test@corp.com" not in clean["nested"][0]["msg"]


def test_privacy_log_filter_strips_credentials_from_log_records():
    filt = PrivacyLogFilter(scrub_pii=False)
    record = logging.LogRecord(
        name="app.test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Upstream call failed with token %s",
        args=("ghp_0123456789abcdef0123456789abcdef012345",),
        exc_info=None,
    )
    assert filt.filter(record) is True
    assert "ghp_" not in record.getMessage()
    assert "[REDACTED_SECRET]" in record.getMessage()


def test_langfuse_mask_delegates_through_privacy_gateway_scrubber():
    cfg = InstantPDFLangfuseConfig(enabled=True, public_key="pk-lf-test", secret_key="sk-lf-test")
    mask = make_langfuse_mask(cfg)
    masked = mask(
        data={
            "input": "PAN ABCPE1234F email user@example.com",
            "api_key": "sk-proj-TestKeyValue1234567890ABCDEF",
        }
    )
    assert "ABCPE1234F" not in str(masked)
    assert "user@example.com" not in str(masked)
    assert "TestKeyValue1234567890ABCDEF" not in str(masked)
