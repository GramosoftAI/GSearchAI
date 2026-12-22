"""Tests for Masking/Redaction transforms, Collisions, Citations, Isolation, Restoration & Performance."""

import logging
import re
import time

import pytest

from app.modules.privacy_gateway import (
    EntityDetection,
    PrivacyDetectionError,
    PrivacyGateway,
    PrivacyGatewayConfig,
    PrivacyRequestContext,
    PrivacyRestorationError,
    PrivacyTransformationError,
    TransformMode,
)
from app.modules.privacy_gateway.detection.base import get_entity_profile


def test_exact_prompt_masking_and_redaction_examples(gateway: PrivacyGateway):
    pii_text = "My name is Arun and my email is arun@example.com."
    masked_res, scope = gateway.mask(pii_text)
    assert "Arun" not in masked_res.sanitized_text
    assert "arun@example.com" not in masked_res.sanitized_text
    assert re.fullmatch(
        r"My name is <PERSON_gw_[0-9a-f]{12}> and my email is <EMAIL_gw_[0-9a-f]{12}>\.",
        masked_res.sanitized_text,
    )
    assert masked_res.masked_count == 2
    assert masked_res.redacted_count == 0
    restored = gateway.restore(
        masked_res.sanitized_text,
        scope,
        context=PrivacyRequestContext(request_id=scope.request_id),
        authorizer=lambda *_args: True,
    )
    assert restored.restored_text == pii_text
    scope.clear()

    api_tok = "sk-" + "syntheticMaskCheck1234567890abcd"
    secret_text = f"My API key is {api_tok}."
    redacted_res = gateway.redact(secret_text)
    assert redacted_res.sanitized_text == "My API key is [REDACTED_SECRET]."
    assert redacted_res.has_secrets is True
    assert redacted_res.redacted_count == 1

    # Secrets in mask mode STILL produce irreversible [REDACTED_SECRET]
    mixed_mask_res, mixed_scope = gateway.mask(secret_text)
    assert mixed_mask_res.sanitized_text == "My API key is [REDACTED_SECRET]."
    mixed_scope.clear()


def test_repeated_occurrences_consistent_within_request_only(gateway: PrivacyGateway):
    text = (
        "Arun Kumar emailed arun@example.com. Later, Arun Kumar confirmed "
        "replying to ARUN@EXAMPLE.COM."
    )
    res, scope = gateway.mask(text)
    person_tok = next(tr.replacement for tr in res.transformations if tr.entity_type == "PERSON")
    email_tok = next(tr.replacement for tr in res.transformations if tr.entity_type == "EMAIL_ADDRESS")
    assert res.sanitized_text.count(person_tok) == 2
    assert res.sanitized_text.count(email_tok) == 2
    assert "Arun Kumar" not in res.sanitized_text
    assert "arun@example.com" not in res.sanitized_text.lower()
    scope.clear()


def test_placeholder_collision_avoidance(gateway: PrivacyGateway):
    text = "Existing token <PERSON_001> and <EMAIL_002> appear literally. Contact Arun Kumar at arun@example.com."
    res, scope = gateway.mask(text)

    # Pre-existing literal tokens MUST remain untouched and NOT collide with new assignments
    assert "Existing token <PERSON_001>" in res.sanitized_text
    assert "<EMAIL_002>" in res.sanitized_text
    person_tok = next(tr.replacement for tr in res.transformations if tr.entity_type == "PERSON")
    email_tok = next(tr.replacement for tr in res.transformations if tr.entity_type == "EMAIL_ADDRESS")
    assert person_tok != "<PERSON_001>"
    assert email_tok != "<EMAIL_002>"
    assert person_tok in res.sanitized_text
    assert email_tok in res.sanitized_text
    assert "Arun Kumar" not in res.sanitized_text
    assert "arun@example.com" not in res.sanitized_text

    # Restoring must restore ONLY newly masked entities, leaving pre-existing literal <PERSON_001> alone
    ctx = PrivacyRequestContext(request_id=scope.request_id)
    restored = gateway.restore(
        res.sanitized_text,
        scope,
        context=ctx,
        authorizer=lambda *_args: True,
    )
    assert restored.restored_text == text
    assert "<PERSON_001>" in restored.skipped_placeholders
    assert "<EMAIL_002>" in restored.skipped_placeholders
    scope.clear()


def test_existing_document_markers_and_citations_preserved(gateway: PrivacyGateway):
    text = (
        "See __IMG_BASE64_PLACEHOLDER_0__ on [Page 12] [Source: Financial_Report_2026.pdf] "
        "[Chunk 4]. Reported by Arun Kumar (arun@example.com)."
    )
    res, scope = gateway.mask(text)

    assert "__IMG_BASE64_PLACEHOLDER_0__" in res.sanitized_text
    assert "[Page 12]" in res.sanitized_text
    assert "[Source: Financial_Report_2026.pdf]" in res.sanitized_text
    assert "[Chunk 4]" in res.sanitized_text
    assert re.search(r"<PERSON_gw_[0-9a-f]{12}>", res.sanitized_text)
    assert re.search(r"<EMAIL_gw_[0-9a-f]{12}>", res.sanitized_text)
    scope.clear()


def test_request_tenant_user_isolation_and_controlled_restoration(gateway: PrivacyGateway):
    ctx_a = PrivacyRequestContext(tenant_id="tenant-a", user_id="user-1")
    ctx_b = PrivacyRequestContext(tenant_id="tenant-b", user_id="user-2")

    res_a, scope_a = gateway.mask("My name is Arun Kumar.", context=ctx_a)
    res_b, scope_b = gateway.mask("My name is Priya Nair.", context=ctx_b)

    tok_a = res_a.transformations[0].replacement
    tok_b = res_b.transformations[0].replacement
    assert re.fullmatch(r"<PERSON_gw_[0-9a-f]{12}>", tok_a)
    assert re.fullmatch(r"<PERSON_gw_[0-9a-f]{12}>", tok_b)
    assert tok_a != tok_b

    allow_all = lambda _tok, _etype, _ctx: True

    # Cross-request / cross-tenant / cross-user restoration MUST fail closed
    with pytest.raises(PrivacyRestorationError):
        gateway.restore(res_a.sanitized_text, scope_a, context=ctx_b, authorizer=allow_all)

    wrong_user_ctx = PrivacyRequestContext(request_id=ctx_a.request_id, tenant_id="tenant-a", user_id="user-other")
    with pytest.raises(PrivacyRestorationError):
        gateway.restore(res_a.sanitized_text, scope_a, context=wrong_user_ctx, authorizer=allow_all)

    # Authorized restoration within matching context succeeds, never touching redacted secrets
    ok = gateway.restore(
        f"Hello {tok_a} [REDACTED_SECRET]",
        scope_a,
        context=ctx_a,
        allowed_placeholders=[tok_a, "[REDACTED_SECRET]"],
        authorizer=allow_all,
    )
    assert ok.restored_text == "Hello Arun Kumar [REDACTED_SECRET]"
    assert ok.restored_placeholders == [tok_a]

    # Selective allowlist & Phase 2 authorizer hook leaves blocked placeholders masked
    selective = gateway.restore(
        f"Hello {tok_a}",
        scope_a,
        context=ctx_a,
        authorizer=lambda tok, etype, _ctx: etype != "PERSON",
    )
    assert selective.restored_text == f"Hello {tok_a}"
    assert selective.unauthorized_placeholders == [tok_a]

    # After close/clear, scope must refuse further use
    scope_a.clear()
    scope_b.clear()
    with pytest.raises(PrivacyRestorationError):
        gateway.restore(f"Hello {tok_a}", scope_a, context=ctx_a, authorizer=allow_all)


def test_no_sensitive_plaintext_in_logs_repr_or_exceptions(gateway: PrivacyGateway, caplog):
    caplog.set_level(logging.DEBUG, logger="app.modules.privacy_gateway")
    secret_tok = "sk-proj-" + "DoNotLogThisSecret987654321"
    raw_pii = "Customer name is Arun Kumar, PAN ABCPE1234F, email arun.secret@example.com"
    text = f"{raw_pii}, key {secret_tok}."

    res, scope = gateway.mask(text)

    combined_logs = "\n".join(r.getMessage() for r in caplog.records)
    assert "Arun Kumar" not in combined_logs
    assert "ABCPE1234F" not in combined_logs
    assert "arun.secret@example.com" not in combined_logs
    assert secret_tok not in combined_logs

    # Summary, detection reprs, and scope repr must also hide sensitive plaintext
    summary_str = str(res.summary()) + " " + repr(res.detections) + " " + repr(scope)
    for sensitive in ("Arun Kumar", "ABCPE1234F", "arun.secret@example.com", secret_tok):
        assert sensitive not in summary_str
    scope.clear()


def test_fail_closed_behavior_never_returns_original_text(monkeypatch):
    cfg = PrivacyGatewayConfig(enable_presidio=True, presidio_required=True, fail_closed=True)
    gw = PrivacyGateway(cfg)

    def _boom(*args, **kwargs):
        raise RuntimeError("Simulated NLP crash with secret sk-123456")

    monkeypatch.setattr(gw.detector.regex_detector, "detect", _boom)

    with pytest.raises(PrivacyDetectionError):
        gw.mask("Sensitive PAN ABCPE1234F")

    # Masker rejects invalid overlapping span directly with PrivacyTransformationError
    cat, sens, prio, is_sec = get_entity_profile("IN_PAN")
    bad_spans = [
        EntityDetection(entity_type="IN_PAN", category=cat, sensitivity=sens, start=0, end=10, confidence=0.9, source="t", priority=prio, is_secret=is_sec),
        EntityDetection(entity_type="IN_PAN", category=cat, sensitivity=sens, start=5, end=12, confidence=0.9, source="t", priority=prio, is_secret=is_sec),
    ]
    scope = gw.new_scope()
    with pytest.raises(PrivacyTransformationError):
        gw.masker.mask("ABCPE1234F12345", bad_spans, scope)
    scope.clear()


def test_large_input_performance_and_bounds(gateway: PrivacyGateway):
    paragraph = (
        "Employee Arun Kumar (email arun@example.com, PAN ABCPE1234F, IFSC HDFC0001234) "
        "submitted ticket summary on [Page 3].\n"
    )
    large_text = paragraph * 500  # ~56 KB input

    t0 = time.perf_counter()
    res, scope = gateway.mask(large_text)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert "ABCPE1234F" not in res.sanitized_text
    assert "arun@example.com" not in res.sanitized_text
    assert "[Page 3]" in res.sanitized_text
    assert elapsed_ms < 5000.0  # Generous CI guard; normal warm run is well under 1s
    scope.clear()
