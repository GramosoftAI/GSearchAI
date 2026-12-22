"""Adversarial code-review verification tests for Phase 1 guarantees."""

from concurrent.futures import ThreadPoolExecutor
import logging
import re
import time

import pytest
from pydantic import ValidationError

from app.modules.privacy_gateway import (
    CustomEntityDefinition,
    PrivacyDetectionError,
    PrivacyGateway,
    PrivacyGatewayConfig,
    PrivacyRequestContext,
    PrivacyRestorationError,
    PrivacyTransformationError,
    RestorationPolicy,
)
from app.modules.privacy_gateway.detection import presidio_detector


def test_collision_against_document_markers_and_user_supplied_tokens(gateway: PrivacyGateway):
    text = (
        "Literal user placeholders <PERSON_001>, <PERSON_0002>, <EMAIL_001>, [REDACTED_SECRET] "
        "plus markers __IMG_BASE64_PLACEHOLDER_0__ [Page 7] [Source: HR_Policy.pdf] [Chunk 2]. "
        "Real entities: Arun Kumar, Priya Nair, and arun@example.com."
    )
    res, scope = gateway.mask(text)

    # Document markers & user-supplied tokens preserved verbatim
    for preserved in (
        "<PERSON_001>",
        "<PERSON_0002>",
        "<EMAIL_001>",
        "[REDACTED_SECRET]",
        "__IMG_BASE64_PLACEHOLDER_0__",
        "[Page 7]",
        "[Source: HR_Policy.pdf]",
        "[Chunk 2]",
    ):
        assert preserved in res.sanitized_text

    # Newly masked entities allocate unpredictable opaque placeholders (not user literals)
    masked_person_toks = [tr.replacement for tr in res.transformations if tr.entity_type == "PERSON"]
    masked_email_toks = [tr.replacement for tr in res.transformations if tr.entity_type == "EMAIL_ADDRESS"]
    assert len(masked_person_toks) == 2
    assert len(masked_email_toks) == 1
    assert all(re.fullmatch(r"<PERSON_gw_[0-9a-f]{12}>", tok) for tok in masked_person_toks)
    assert re.fullmatch(r"<EMAIL_gw_[0-9a-f]{12}>", masked_email_toks[0])
    assert "Arun Kumar" not in res.sanitized_text
    assert "Priya Nair" not in res.sanitized_text
    assert "arun@example.com" not in res.sanitized_text

    # Full round-trip restoration leaves literal <PERSON_001>, <EMAIL_001>, and [REDACTED_SECRET] intact
    rest = gateway.restore(
        res.sanitized_text,
        scope,
        context=PrivacyRequestContext(request_id=scope.request_id),
        authorizer=lambda *_args: True,
    )
    assert rest.restored_text == text
    assert "<PERSON_001>" in rest.skipped_placeholders
    assert "<EMAIL_001>" in rest.skipped_placeholders
    scope.clear()


def test_restoration_validates_complete_identity_and_mapping_metadata(gateway: PrivacyGateway):
    ctx = PrivacyRequestContext(
        tenant_id="tenant-alpha",
        user_id="user-9",
        session_id="sess-42",
        agent_id="agent-7",
    )
    res, scope = gateway.mask("Contact Arun Kumar at arun@example.com.", context=ctx)
    allow_all = lambda _tok, _etype, _ctx: True

    # Mismatches on tenant, user, session, agent, or request ID all fail closed
    for bad_ctx in (
        PrivacyRequestContext(request_id="wrong-req", tenant_id="tenant-alpha", user_id="user-9", session_id="sess-42", agent_id="agent-7"),
        PrivacyRequestContext(request_id=ctx.request_id, tenant_id="tenant-beta", user_id="user-9", session_id="sess-42", agent_id="agent-7"),
        PrivacyRequestContext(request_id=ctx.request_id, tenant_id="tenant-alpha", user_id="user-other", session_id="sess-42", agent_id="agent-7"),
        PrivacyRequestContext(request_id=ctx.request_id, tenant_id="tenant-alpha", user_id="user-9", session_id="sess-wrong", agent_id="agent-7"),
        PrivacyRequestContext(request_id=ctx.request_id, tenant_id="tenant-alpha", user_id="user-9", session_id="sess-42", agent_id="agent-wrong"),
    ):
        with pytest.raises(PrivacyRestorationError):
            gateway.restore(res.sanitized_text, scope, context=bad_ctx, authorizer=allow_all)

    # Even if an internal mapping entry metadata were marked non-restorable or secret, restore skips it
    person_tok = next(tr.replacement for tr in res.transformations if tr.entity_type == "PERSON")
    scope._metadata_by_placeholder[person_tok].restoration_policy = RestorationPolicy.NEVER_RESTORE
    rest = gateway.restore(res.sanitized_text, scope, context=ctx, authorizer=allow_all)
    assert person_tok in rest.restored_text
    assert "Arun Kumar" not in rest.restored_text
    assert "arun@example.com" in rest.restored_text
    assert person_tok in rest.unauthorized_placeholders
    scope.clear()


def test_repeated_values_consistent_without_cross_entity_type_linkage(gateway: PrivacyGateway):
    # Same entity type & exact value shares token; case differences & distinct entity types stay isolated.
    scope = gateway.new_scope()
    from app.modules.privacy_gateway import EntityCategory

    p1 = scope.get_or_create_placeholder(
        entity_type="EMPLOYEE_ID",
        category=EntityCategory.CUSTOM,
        original_value="ID-998811",
    )
    p2 = scope.get_or_create_placeholder(
        entity_type="EMPLOYEE_ID",
        category=EntityCategory.CUSTOM,
        original_value="ID-998811",
    )
    p_lower = scope.get_or_create_placeholder(
        entity_type="EMPLOYEE_ID",
        category=EntityCategory.CUSTOM,
        original_value="id-998811",
    )
    p3 = scope.get_or_create_placeholder(
        entity_type="VENDOR_ID",
        category=EntityCategory.CUSTOM,
        original_value="ID-998811",
    )
    assert p1 == p2
    assert p_lower != p1
    assert re.fullmatch(r"<EMPLOYEE_ID_gw_[0-9a-f]{12}>", p1)
    assert re.fullmatch(r"<VENDOR_ID_gw_[0-9a-f]{12}>", p3)
    assert p1 != p3
    scope.clear()


def test_unicode_torture_offsets_round_trip(gateway: PrivacyGateway):
    # 'İ' expands length under .lower(); combining accent 'e\u0301' and 4-byte emoji stress offset indexing
    text = "İstanbul 🔐 Cafe\u0301 — தமிழ் அருண்: Arun Kumar (arun@example.com) और Priya Nair."
    dets = gateway.detect(text)
    assert dets
    for det in dets:
        assert text[det.start : det.end]

    res, scope = gateway.mask(text)
    for tr in res.transformations:
        assert res.sanitized_text[tr.transformed_start : tr.transformed_end] == tr.replacement

    rest = gateway.restore(
        res.sanitized_text,
        scope,
        context=PrivacyRequestContext(request_id=scope.request_id),
        authorizer=lambda *_args: True,
    )
    assert rest.restored_text == text
    scope.clear()


def test_custom_regex_runtime_timeout_blocks_redos(gateway: PrivacyGateway):
    # `(?:a|aa)+$` bypasses nested-quantifier static heuristic and triggers runtime regex timeout
    evil_def = CustomEntityDefinition(
        entity_type="ALTERNATION_REDOS",
        patterns=[r"^(?:a|aa)+$"],
    )
    gw = PrivacyGateway(PrivacyGatewayConfig(custom_regex_timeout_seconds=0.05))
    ctx = PrivacyRequestContext(custom_entities=[evil_def])

    t0 = time.perf_counter()
    with pytest.raises(PrivacyDetectionError) as exc_info:
        gw.detect("a" * 40 + "!", context=ctx)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert "timed out" in str(exc_info.value).lower()
    assert elapsed_ms < 500.0


def test_zero_sensitive_values_across_root_debug_logs_and_failures(gateway: PrivacyGateway, caplog):
    caplog.set_level(logging.DEBUG)
    api_tok = "sk-proj-" + "SuperSecretAudit99887766"
    text = f"Customer Arun Kumar (arun.audit@example.com, PAN ABCPE1234F) used {api_tok}."
    res, scope = gateway.mask(text)

    all_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    for secret_or_pii in ("Arun Kumar", "arun.audit@example.com", "ABCPE1234F", api_tok):
        assert secret_or_pii not in all_logs
        assert secret_or_pii not in repr(res)
        assert secret_or_pii not in repr(scope)
    scope.clear()


def test_fail_closed_cannot_be_disabled_or_bypassed_by_post_check(monkeypatch):
    with pytest.raises(ValidationError):
        PrivacyGatewayConfig(fail_closed=False)

    gw = PrivacyGateway(PrivacyGatewayConfig())
    # Simulate corrupt transform returning unredacted secret -> post-transform invariant must fail closed
    def _bad_mask(*args, **kwargs):
        from app.modules.privacy_gateway import SanitizationResult
        return SanitizationResult(request_id="x", sanitized_text="leaked sk-123456")

    monkeypatch.setattr(gw.masker, "mask", _bad_mask)
    with pytest.raises(PrivacyTransformationError):
        gw.mask("My name is Arun Kumar and my email is arun@example.com.")


def test_single_nlp_model_initialization_and_concurrent_thread_safety(monkeypatch):
    # Reset cache intentionally to verify strict once-only load under concurrent cold-start calls
    presidio_detector._ENGINE_CACHE.clear()
    load_count = 0
    orig_spacy_load = presidio_detector.spacy.load

    def _counting_load(name: str):
        nonlocal load_count
        load_count += 1
        return orig_spacy_load(name)

    monkeypatch.setattr(presidio_detector.spacy, "load", _counting_load)
    gw = PrivacyGateway(PrivacyGatewayConfig())

    def _worker(idx: int):
        ctx = PrivacyRequestContext(tenant_id=f"tenant-{idx}", user_id=f"user-{idx}")
        email = f"alice.{idx}@example.com"
        res, scope = gw.mask(f"Contact Arun Kumar at {email}.", context=ctx)
        rest = gw.restore(res.sanitized_text, scope, context=ctx, authorizer=lambda *_args: True)
        scope.clear()
        return idx, res.sanitized_text, rest.restored_text, email

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(16)))

    assert load_count == 1
    for idx, masked, restored, email in results:
        assert email not in masked
        assert re.search(r"<EMAIL_gw_[0-9a-f]{12}>", masked)
        assert email in restored
        assert "Arun Kumar" in restored
