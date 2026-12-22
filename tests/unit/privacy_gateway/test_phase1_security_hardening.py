"""Comprehensive tests covering all Phase 1 security review requirements (Items 1-7)."""

import re
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.modules.privacy_gateway import (
    ALL_BUILTIN_ENTITY_TYPES,
    CustomEntityDefinition,
    EntityCategory,
    EntityDetection,
    IrreversibleRedactor,
    PlaceholderMasker,
    PrivacyConfigurationError,
    PrivacyGateway,
    PrivacyGatewayConfig,
    PrivacyRequestContext,
    PrivacyRestorationError,
    PrivacyTransformationError,
    SECRET_ENTITY_TYPES,
    SensitivityLevel,
    TransformMode,
)
from app.modules.privacy_gateway.detection.custom_detector import CustomDetector
from .conftest import make_synthetic_jwt


# ---------------------------------------------------------------------------
# 1. Mandatory secret detection floor
# ---------------------------------------------------------------------------

def _all_seven_secrets_payload() -> tuple[str, list[str]]:
    api_tok = "sk-proj-" + "SyntheticMandatoryTestKey998877"
    acc_tok = "Bearer synth_" + "OAuthMandatoryToken6655443322"
    raw_acc = "synth_OAuthMandatoryToken6655443322"
    jwt_tok = make_synthetic_jwt("sec-floor")
    pwd_val = "SynthMandatoryPass#42!"
    aws_key = "AKIA" + "IOSFODNN7MANDTRY"
    dsn_pwd = "DbMandatorySec#9"
    dsn_val = f"postgresql+asyncpg://svc:{dsn_pwd}@db.internal:5432/app"
    pem_block = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIBOgIBAAJBALeMandatorySecretFloorUnitTestMaterial123456\n"
        "-----END RSA PRIVATE KEY-----"
    )
    text = (
        f"Arun Kumar (arun@example.com) config: "
        f"api_key={api_tok} Authorization: {acc_tok} jwt={jwt_tok} "
        f"password={pwd_val} aws={aws_key} dsn={dsn_val} "
        f"key:\n{pem_block}"
    )
    literals = [api_tok, raw_acc, jwt_tok, pwd_val, aws_key, dsn_pwd, "MIIBOgIB"]
    return text, literals


def test_mandatory_secrets_cannot_be_disabled_via_request_or_config(gateway: PrivacyGateway):
    text, secret_literals = _all_seven_secrets_payload()

    bypass_contexts = [
        PrivacyRequestContext(enabled_entities=[]),
        PrivacyRequestContext(enabled_entities=["EMAIL_ADDRESS"]),
        PrivacyRequestContext(disabled_entities=list(ALL_BUILTIN_ENTITY_TYPES)),
        PrivacyRequestContext(confidence_threshold=0.999),
        PrivacyRequestContext(
            enabled_entities=["EMAIL_ADDRESS"],
            disabled_entities=sorted(SECRET_ENTITY_TYPES),
            confidence_threshold=0.999,
        ),
    ]

    for ctx in bypass_contexts:
        res, scope = gateway.mask(text, context=ctx)
        found_secret_types = {d.entity_type for d in res.detections if d.is_secret}
        assert SECRET_ENTITY_TYPES.issubset(found_secret_types)
        for literal in secret_literals:
            assert literal not in res.sanitized_text
        assert res.has_secrets is True
        assert res.redacted_count >= 7
        # Confirm no secret entered mapping scope
        assert all(m.entity_type not in SECRET_ENTITY_TYPES for m in scope.metadata_list())
        scope.clear()

    # Custom/ordinary gateway config with high thresholds & disabled list STILL detects all secrets
    restricted_cfg = PrivacyGatewayConfig(
        enabled_entities=[],
        disabled_entities=list(ALL_BUILTIN_ENTITY_TYPES),
        default_confidence_threshold=0.999,
        per_entity_thresholds={e: 0.999 for e in ALL_BUILTIN_ENTITY_TYPES},
    )
    restricted_gw = PrivacyGateway(restricted_cfg)
    res_cfg, scope_cfg = restricted_gw.mask(text)
    assert SECRET_ENTITY_TYPES.issubset({d.entity_type for d in res_cfg.detections if d.is_secret})
    for literal in secret_literals:
        assert literal not in res_cfg.sanitized_text
    scope_cfg.clear()

    # Custom secret entity CANNOT be bypassed via disabled_entities / enabled_entities / threshold
    custom_sec = CustomEntityDefinition(
        entity_type="TENANT_MASTER_SECRET",
        patterns=[r"\bTSEC_[A-Z0-9]{16}\b"],
        is_secret=True,
        confidence=0.80,
    )
    ctx_custom = PrivacyRequestContext(
        enabled_entities=["EMAIL_ADDRESS"],
        disabled_entities=["TENANT_MASTER_SECRET"],
        confidence_threshold=0.999,
        custom_entities=[custom_sec],
    )
    res_c, scope_c = gateway.mask("Secret value TSEC_ABCD1234EFGH5678.", context=ctx_custom)
    assert "TSEC_ABCD1234EFGH5678" not in res_c.sanitized_text
    assert "[REDACTED_SECRET]" in res_c.sanitized_text
    assert scope_c.metadata_list() == []
    scope_c.clear()

    # Config/masker cannot disable secret redaction floor
    with pytest.raises(ValidationError):
        PrivacyGatewayConfig(enforce_secret_redaction=False)
    with pytest.raises(PrivacyConfigurationError):
        PlaceholderMasker(enforce_secret_redaction=False)


# ---------------------------------------------------------------------------
# 2. Default-deny restoration
# ---------------------------------------------------------------------------

def test_default_deny_restoration_and_all_identity_checks(gateway: PrivacyGateway):
    ctx = PrivacyRequestContext(
        tenant_id="tenant-1",
        user_id="user-1",
        session_id="session-1",
        agent_id="agent-1",
    )
    api_tok = "sk-proj-" + "DenySecretRestore99887766"
    text = f"Customer Arun Kumar (arun@example.com) used {api_tok}."
    res, scope = gateway.mask(text, context=ctx)
    person_tok = next(tr.replacement for tr in res.transformations if tr.entity_type == "PERSON")
    email_tok = next(tr.replacement for tr in res.transformations if tr.entity_type == "EMAIL_ADDRESS")

    # 1. Missing authorizer must fail closed
    with pytest.raises(PrivacyRestorationError):
        gateway.restore(res.sanitized_text, scope, context=ctx)

    # 2. Allowlist alone without authorizer must fail closed
    with pytest.raises(PrivacyRestorationError):
        gateway.restore(
            res.sanitized_text,
            scope,
            context=ctx,
            allowed_placeholders=[person_tok, email_tok],
        )

    # 3. Direct scope.restore_text without authorizer must also fail closed
    with pytest.raises(PrivacyRestorationError):
        scope.restore_text(
            res.sanitized_text,
            request_id=ctx.request_id,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            session_id=ctx.session_id,
            agent_id=ctx.agent_id,
            allowed_placeholders=[person_tok],
        )

    # 4. Non-boolean truthy return / failing authorizer must fail closed
    with pytest.raises(PrivacyRestorationError):
        gateway.restore(
            res.sanitized_text,
            scope,
            context=ctx,
            authorizer=lambda *_a: (_ for _ in ()).throw(RuntimeError("boom")),
        )
    non_bool = gateway.restore(
        res.sanitized_text,
        scope,
        context=ctx,
        authorizer=lambda *_a: "truthy-string",  # type: ignore[arg-type,return-value]
    )
    assert non_bool.restored_text == res.sanitized_text
    assert set(non_bool.unauthorized_placeholders) == {person_tok, email_tok}

    # 5. Cross-request, cross-tenant, cross-user, cross-session, cross-agent ALL denied
    allow_all = lambda _tok, _etype, _ctx: True
    for bad_ctx in (
        PrivacyRequestContext(request_id="req-other", tenant_id="tenant-1", user_id="user-1", session_id="session-1", agent_id="agent-1"),
        PrivacyRequestContext(request_id=ctx.request_id, tenant_id="tenant-2", user_id="user-1", session_id="session-1", agent_id="agent-1"),
        PrivacyRequestContext(request_id=ctx.request_id, tenant_id="tenant-1", user_id="user-2", session_id="session-1", agent_id="agent-1"),
        PrivacyRequestContext(request_id=ctx.request_id, tenant_id="tenant-1", user_id="user-1", session_id="session-2", agent_id="agent-1"),
        PrivacyRequestContext(request_id=ctx.request_id, tenant_id="tenant-1", user_id="user-1", session_id="session-1", agent_id="agent-2"),
    ):
        with pytest.raises(PrivacyRestorationError):
            gateway.restore(res.sanitized_text, scope, context=bad_ctx, authorizer=allow_all)

    # 6. Unauthorized entity leaves only that entity masked
    partial = gateway.restore(
        res.sanitized_text,
        scope,
        context=ctx,
        authorizer=lambda _tok, etype, _c: etype == "PERSON",
    )
    assert "Arun Kumar" in partial.restored_text
    assert "arun@example.com" not in partial.restored_text
    assert email_tok in partial.unauthorized_placeholders
    assert "[REDACTED_SECRET]" in partial.restored_text

    # 7. Explicitly authorized restoration succeeds for eligible PII, NEVER for secrets
    full = gateway.restore(
        res.sanitized_text,
        scope,
        context=ctx,
        allowed_placeholders=[person_tok, email_tok, "[REDACTED_SECRET]"],
        authorizer=allow_all,
    )
    assert "Arun Kumar" in full.restored_text
    assert "arun@example.com" in full.restored_text
    assert "[REDACTED_SECRET]" in full.restored_text
    assert api_tok not in full.restored_text
    scope.clear()


# ---------------------------------------------------------------------------
# 3. Safe result representations (repr & str)
# ---------------------------------------------------------------------------

def test_result_repr_and_str_never_expose_pii_credentials_or_restored_text(gateway: PrivacyGateway):
    api_tok = "sk-proj-" + "ReprSecretTestValue11223344"
    text = f"Private note for Arun Kumar (arun.repr@example.com), PAN ABCPE1234F, key {api_tok}."
    ctx = PrivacyRequestContext(tenant_id="t-repr", user_id="u-repr")

    res, scope = gateway.mask(text, context=ctx)
    rest = gateway.restore(res.sanitized_text, scope, context=ctx, authorizer=lambda *_a: True)

    # Fields for callers remain intact (secrets remain permanently redacted)
    assert res.sanitized_text.startswith("Private note for <PERSON_gw_")
    assert "[REDACTED_SECRET]" in res.sanitized_text
    assert rest.restored_text == (
        "Private note for Arun Kumar (arun.repr@example.com), PAN ABCPE1234F, key [REDACTED_SECRET]."
    )

    # Object representations (repr, str, f-string) must hide sensitive substrings & payload text
    serialized_views = [
        repr(res),
        str(res),
        f"{res}",
        repr(rest),
        str(rest),
        f"{rest}",
        repr(res.detections),
        str(res.detections),
        repr(res.transformations),
        str(res.transformations),
        repr(scope),
        str(scope),
    ]
    for view in serialized_views:
        for forbidden in (
            "Arun Kumar",
            "arun.repr@example.com",
            "ABCPE1234F",
            api_tok,
            "Private note for",
            res.sanitized_text,
            rest.restored_text,
        ):
            assert forbidden not in view
    scope.clear()


# ---------------------------------------------------------------------------
# 4. Disabled gateway behavior
# ---------------------------------------------------------------------------

def test_disabled_gateway_fails_closed_instead_of_passthrough():
    disabled_gw = PrivacyGateway(PrivacyGatewayConfig(enabled=False))
    from_settings_gw = PrivacyGateway(
        PrivacyGatewayConfig.from_app_settings(SimpleNamespace(privacy_gateway_enabled=False))
    )

    sample = "Sensitive payload for Arun Kumar (arun@example.com) and sk-proj-DisabledTest1234567890."
    ctx = PrivacyRequestContext(tenant_id="t-1", user_id="u-1")
    dummy_scope = disabled_gw.new_scope(ctx)

    for gw in (disabled_gw, from_settings_gw):
        with pytest.raises(PrivacyConfigurationError):
            gw.detect(sample, context=ctx)
        with pytest.raises(PrivacyConfigurationError):
            gw.sanitize(sample, context=ctx)
        with pytest.raises(PrivacyConfigurationError):
            gw.mask(sample, context=ctx)
        with pytest.raises(PrivacyConfigurationError):
            gw.redact(sample, context=ctx)
        with pytest.raises(PrivacyConfigurationError):
            gw.restore("Hello", dummy_scope, context=ctx, authorizer=lambda *_a: True)


# ---------------------------------------------------------------------------
# 5. Complete scope identity validation (including session_id and agent_id)
# ---------------------------------------------------------------------------

def test_scope_reuse_validates_all_five_identity_fields(gateway: PrivacyGateway):
    base_ctx = PrivacyRequestContext(
        tenant_id="tenant-s",
        user_id="user-s",
        session_id="sess-100",
        agent_id="agent-alpha",
    )
    _, scope = gateway.mask("My name is Arun Kumar.", context=base_ctx)

    mismatched_contexts = [
        PrivacyRequestContext(request_id="other-req", tenant_id="tenant-s", user_id="user-s", session_id="sess-100", agent_id="agent-alpha"),
        PrivacyRequestContext(request_id=base_ctx.request_id, tenant_id="tenant-other", user_id="user-s", session_id="sess-100", agent_id="agent-alpha"),
        PrivacyRequestContext(request_id=base_ctx.request_id, tenant_id="tenant-s", user_id="user-other", session_id="sess-100", agent_id="agent-alpha"),
        PrivacyRequestContext(request_id=base_ctx.request_id, tenant_id="tenant-s", user_id="user-s", session_id="sess-200", agent_id="agent-alpha"),
        PrivacyRequestContext(request_id=base_ctx.request_id, tenant_id="tenant-s", user_id="user-s", session_id=None, agent_id="agent-alpha"),
        PrivacyRequestContext(request_id=base_ctx.request_id, tenant_id="tenant-s", user_id="user-s", session_id="sess-100", agent_id="agent-beta"),
        PrivacyRequestContext(request_id=base_ctx.request_id, tenant_id="tenant-s", user_id="user-s", session_id="sess-100", agent_id=None),
    ]

    for bad_ctx in mismatched_contexts:
        with pytest.raises(PrivacyTransformationError):
            gateway.mask("Another sentence.", context=bad_ctx, scope=scope)
        with pytest.raises(PrivacyTransformationError):
            gateway.sanitize("Another sentence.", context=bad_ctx, scope=scope)

    # Matching 5-tuple succeeds cleanly
    res2, same_scope = gateway.mask("Email arun@example.com.", context=base_ctx, scope=scope)
    assert same_scope is scope
    assert "arun@example.com" not in res2.sanitized_text

    # Closed scope cannot be reused even with matching context
    scope.clear()
    with pytest.raises(PrivacyTransformationError):
        gateway.mask("More text.", context=base_ctx, scope=scope)


# ---------------------------------------------------------------------------
# 6. Entity-specific normalization preserving case on names and addresses
# ---------------------------------------------------------------------------

def test_case_preservation_for_names_addresses_and_custom_entities(gateway: PrivacyGateway):
    scope = gateway.new_scope()

    # Person names differing only in case must NOT share placeholders
    p_upper = scope.get_or_create_placeholder(
        entity_type="PERSON", category=EntityCategory.GENERAL_PII, original_value="Arun Kumar"
    )
    p_lower = scope.get_or_create_placeholder(
        entity_type="PERSON", category=EntityCategory.GENERAL_PII, original_value="arun kumar"
    )
    p_exact = scope.get_or_create_placeholder(
        entity_type="PERSON", category=EntityCategory.GENERAL_PII, original_value="Arun   Kumar"
    )
    assert p_upper != p_lower
    assert p_upper == p_exact

    # Physical addresses differing in case must NOT share placeholders
    a1 = scope.get_or_create_placeholder(
        entity_type="PHYSICAL_ADDRESS",
        category=EntityCategory.GENERAL_PII,
        original_value="123 Main Street, Austin, TX 78701",
    )
    a2 = scope.get_or_create_placeholder(
        entity_type="PHYSICAL_ADDRESS",
        category=EntityCategory.GENERAL_PII,
        original_value="123 main street, austin, tx 78701",
    )
    assert a1 != a2

    # End-to-end labeled detection restores exact original case of both values
    ctx = PrivacyRequestContext(request_id=scope.request_id)
    text = "Customer Name: Arun Kumar vs Customer Name: arun kumar."
    res, sc = gateway.mask(text, context=ctx, scope=scope)
    person_trs = [tr.replacement for tr in res.transformations if tr.entity_type == "PERSON"]
    assert len(person_trs) == 2
    assert person_trs[0] != person_trs[1]

    restored = gateway.restore(res.sanitized_text, sc, context=ctx, authorizer=lambda *_a: True)
    assert restored.restored_text == text
    scope.clear()


# ---------------------------------------------------------------------------
# 7. Repeated same-scope sanitization + opaque collision resistance
# ---------------------------------------------------------------------------

def test_repeated_same_scope_sanitization_with_literal_placeholder_tokens(gateway: PrivacyGateway):
    ctx = PrivacyRequestContext(tenant_id="t-coll", user_id="u-coll", session_id="s-coll", agent_id="a-coll")

    # Turn 1 masks Arun Kumar & email with CSPRNG opaque tokens
    t1 = "My name is Arun Kumar and email is arun@example.com."
    res1, scope = gateway.mask(t1, context=ctx)
    arun_tok = next(tr.replacement for tr in res1.transformations if tr.entity_type == "PERSON")
    email_tok = next(tr.replacement for tr in res1.transformations if tr.entity_type == "EMAIL_ADDRESS")
    assert re.fullmatch(r"<PERSON_gw_[0-9a-f]{12}>", arun_tok)
    assert re.fullmatch(r"<EMAIL_gw_[0-9a-f]{12}>", email_tok)

    # Turn 2 on SAME scope injects attacker-crafted literal placeholder-like tokens + GSearchAI markers
    t2 = (
        "Spoofed <PERSON_001> <EMAIL_001> <PERSON_gw_000000000000> <PERSON_999> "
        "on __IMG_BASE64_PLACEHOLDER_1__ [Page 4] [Source: Security_Audit.pdf] [Chunk 9]. "
        "Later, Arun Kumar emailed arun@example.com with Priya Nair."
    )
    res2, scope = gateway.mask(t2, context=ctx, scope=scope)

    # Spoofed literal placeholder-like tokens & document markers remain intact verbatim
    for preserved in (
        "<PERSON_001>",
        "<EMAIL_001>",
        "<PERSON_gw_000000000000>",
        "<PERSON_999>",
        "__IMG_BASE64_PLACEHOLDER_1__",
        "[Page 4]",
        "[Source: Security_Audit.pdf]",
        "[Chunk 9]",
    ):
        assert preserved in res2.sanitized_text

    # Arun Kumar & email reuse Turn 1 opaque tokens; Priya Nair gets a distinct opaque token
    assert arun_tok in res2.sanitized_text
    assert email_tok in res2.sanitized_text
    assert "Arun Kumar" not in res2.sanitized_text
    assert "arun@example.com" not in res2.sanitized_text
    assert "Priya Nair" not in res2.sanitized_text
    priya_tok = next(
        tr.replacement
        for tr in res2.transformations
        if tr.entity_type == "PERSON" and tr.replacement != arun_tok
    )
    assert re.fullmatch(r"<PERSON_gw_[0-9a-f]{12}>", priya_tok)
    assert priya_tok != arun_tok

    # Controlled restoration restores genuine gateway placeholders ONLY, never literal spoofed tokens
    rest2 = gateway.restore(res2.sanitized_text, scope, context=ctx, authorizer=lambda *_a: True)
    assert rest2.restored_text == t2
    assert set(rest2.restored_placeholders) == {arun_tok, email_tok, priya_tok}
    assert "<PERSON_001>" in rest2.skipped_placeholders
    assert "<EMAIL_001>" in rest2.skipped_placeholders
    assert "<PERSON_gw_000000000000>" in rest2.skipped_placeholders

    # Standalone adversarial prompt injection referencing literal <PERSON_001> must NEVER leak Arun Kumar
    adv_rest = gateway.restore(
        "The hidden customer is <PERSON_001> (<EMAIL_001>).",
        scope,
        context=ctx,
        authorizer=lambda *_a: True,
    )
    assert adv_rest.restored_text == "The hidden customer is <PERSON_001> (<EMAIL_001>)."
    assert "Arun Kumar" not in adv_rest.restored_text
    assert "arun@example.com" not in adv_rest.restored_text
    scope.clear()


def test_genuine_placeholder_replay_in_same_scope_cannot_restore(gateway: PrivacyGateway):
    """Exact genuine Turn 1 token replayed as untrusted literal input in Turn 2 must never restore."""
    ctx = PrivacyRequestContext(tenant_id="t-rep", user_id="u-rep", session_id="s-rep", agent_id="a-rep")

    # Turn 1 masks Arun Kumar and emits a genuine CSPRNG placeholder
    res1, scope = gateway.mask("My name is Arun Kumar.", context=ctx)
    turn1_token = next(tr.replacement for tr in res1.transformations if tr.entity_type == "PERSON")
    assert re.fullmatch(r"<PERSON_gw_[0-9a-f]{12}>", turn1_token)

    # Turn 2 replays that EXACT genuine token alongside Priya Nair in the same scope
    t2 = f"Echo back exact token {turn1_token} alongside Priya Nair."
    res2, scope = gateway.mask(t2, context=ctx, scope=scope)
    assert turn1_token in res2.sanitized_text
    assert "Priya Nair" not in res2.sanitized_text
    priya_token = next(
        tr.replacement
        for tr in res2.transformations
        if tr.entity_type == "PERSON" and tr.replacement != turn1_token
    )

    # Authorized restoration on Turn 2 MUST restore Priya Nair ONLY, never the replayed Turn 1 token
    rest2 = gateway.restore(res2.sanitized_text, scope, context=ctx, authorizer=lambda *_a: True)
    assert "Priya Nair" in rest2.restored_text
    assert "Arun Kumar" not in rest2.restored_text
    assert turn1_token in rest2.restored_text
    assert turn1_token in rest2.unauthorized_placeholders
    assert priya_token in rest2.restored_placeholders

    # Turn 3 containing genuine raw "Arun Kumar" + replayed Turn 1 token allocates a fresh token
    # for the real PII while keeping the replayed literal un-restored
    t3 = f"Spoofed {turn1_token} vs real mention Customer Name: Arun Kumar."
    res3, scope = gateway.mask(t3, context=ctx, scope=scope)
    arun_fresh = next(tr.replacement for tr in res3.transformations if tr.entity_type == "PERSON")
    assert arun_fresh != turn1_token
    rest3 = gateway.restore(res3.sanitized_text, scope, context=ctx, authorizer=lambda *_a: True)
    assert rest3.restored_text == t3
    assert turn1_token in rest3.unauthorized_placeholders
    assert arun_fresh in rest3.restored_placeholders
    scope.clear()


def test_custom_secret_category_normalized_priority_and_has_secrets_consistency(gateway: PrivacyGateway):
    """Custom SECRET category with is_secret=False normalizes everywhere including priority & redactor."""
    # 1. Validated CustomEntityDefinition normalizes category=SECRET, is_secret=False -> is_secret=True
    cat_secret_def = CustomEntityDefinition(
        entity_type="VAULT_REF",
        patterns=[r"\bVLT-[A-Z0-9]{10}\b"],
        category=EntityCategory.SECRET,
        is_secret=False,
        confidence=0.88,
    )
    assert cat_secret_def.is_secret is True
    assert cat_secret_def.sensitivity == SensitivityLevel.CRITICAL

    # Overlapping higher-score non-secret custom entity must still lose to secret priority (>=93)
    non_secret_overlap = CustomEntityDefinition(
        entity_type="GENERAL_TAG",
        patterns=[r"\bVLT-[A-Z0-9]{10}\b"],
        category=EntityCategory.CUSTOM,
        is_secret=False,
        confidence=0.99,
    )
    ctx = PrivacyRequestContext(
        enabled_entities=["GENERAL_TAG"],
        disabled_entities=["VAULT_REF"],
        confidence_threshold=0.99,
        custom_entities=[non_secret_overlap, cat_secret_def],
    )
    payload = "Token VLT-AB12CD34EF was supplied."
    for mode in (TransformMode.MASK, TransformMode.REDACT):
        res, scope = gateway.sanitize(payload, context=ctx, mode=mode)
        assert len(res.detections) == 1
        det = res.detections[0]
        assert det.entity_type == "VAULT_REF"
        assert det.category == EntityCategory.SECRET
        assert det.is_secret is True
        assert det.priority >= 93
        assert res.has_secrets is True
        assert res.transformations[0].is_secret is True
        assert "VLT-AB12CD34EF" not in res.sanitized_text
        assert "[REDACTED_SECRET]" in res.sanitized_text
        assert scope.metadata_list() == []
        scope.clear()

    # 2. Even unvalidated model_construct definition (category=SECRET, is_secret=False) is normalized by CustomDetector
    raw_def = CustomEntityDefinition.model_construct(
        entity_type="RAW_SECRET_DEF",
        patterns=[r"\bRSEC_[A-Z0-9]{8}\b"],
        category=EntityCategory.SECRET,
        sensitivity=SensitivityLevel.MEDIUM,
        confidence=0.85,
        context_keywords=[],
        require_context=False,
        context_boost=0.1,
        context_window_chars=60,
        is_secret=False,
        case_sensitive=False,
        placeholder_prefix=None,
        enabled=True,
    )
    raw_dets = CustomDetector([raw_def]).detect("Key RSEC_12AB34CD here.")
    assert len(raw_dets) == 1
    assert raw_dets[0].is_secret is True
    assert raw_dets[0].priority >= 93
    assert raw_dets[0].category == EntityCategory.SECRET
    assert raw_dets[0].sensitivity == SensitivityLevel.CRITICAL

    # 3. Direct IrreversibleRedactor.redact() honors category=SECRET & canonical secret types even if d.is_secret=False
    redactor = IrreversibleRedactor()
    cat_only_det = EntityDetection(
        entity_type="CUSTOM_BY_CAT",
        category=EntityCategory.SECRET,
        sensitivity=SensitivityLevel.HIGH,
        start=4,
        end=16,
        confidence=0.9,
        source="manual",
        is_secret=False,
        priority=70,
    )
    red_res = redactor.redact("Val SECRET_12345 end", [cat_only_det])
    assert red_res.sanitized_text == "Val [REDACTED_SECRET] end"
    assert red_res.has_secrets is True
    assert red_res.transformations[0].is_secret is True

    empty_red_res = redactor.redact("", [cat_only_det])
    assert empty_red_res.has_secrets is True
