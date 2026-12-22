"""Comprehensive tests for Phase 2 Deterministic Policy Engine & Action Enforcement."""

from datetime import datetime, timedelta, timezone
import uuid

import pytest
from pydantic import SecretStr

from app.modules.privacy_gateway import (
    ALL_BUILTIN_ENTITY_TYPES,
    CustomEntityDefinition,
    EntityCategory,
    EntityDetection,
    PolicyAction,
    PolicyEngine,
    PolicyRule,
    PolicyScope,
    PrivacyApprovalRequiredError,
    PrivacyBlockedError,
    PrivacyGateway,
    PrivacyGatewayConfig,
    PrivacyPolicyError,
    PrivacyMappingError,
    PrivacyRequestContext,
    SECRET_ENTITY_TYPES,
    SensitivityLevel,
    TransformMode,
)
from .conftest import make_synthetic_aadhaar, make_synthetic_jwt


def _make_key_config(persistent: bool = False) -> PrivacyGatewayConfig:
    return PrivacyGatewayConfig(
        persistent_mappings_enabled=persistent,
        active_key_id="pgw-kek-v1",
        master_key=SecretStr("phase2-unit-test-master-key-material-64bytes-long-000111222333"),
    )


def test_mandatory_global_floor_cannot_be_weakened_by_tenant_policies():
    engine = PolicyEngine(
        global_mandatory_rules=[
            PolicyRule(
                policy_id="11111111-1111-1111-1111-111111111111",
                name="global_block_aadhaar",
                version=1,
                scope=PolicyScope.GLOBAL_MANDATORY,
                is_mandatory=True,
                priority=50,
                entity_type="IN_AADHAAR",
                action=PolicyAction.BLOCK,
            ),
            PolicyRule(
                policy_id="11111111-1111-1111-1111-111111111112",
                name="global_redact_pan",
                version=1,
                scope=PolicyScope.GLOBAL_MANDATORY,
                is_mandatory=True,
                priority=50,
                entity_type="IN_PAN",
                action=PolicyAction.REDACT,
            ),
        ]
    )

    tenant_id = str(uuid.uuid4())
    ctx = PrivacyRequestContext(tenant_id=tenant_id, user_id="u-1", source_module="rag", purpose="answer")

    # Tenant attempts highest possible priority + exact specificity to ALLOW/MASK global floors and secrets
    weakening_tenant_rules = [
        PolicyRule(
            policy_id="22222222-2222-2222-2222-222222222201",
            name="tenant_allow_aadhaar",
            version=4,
            tenant_id=tenant_id,
            priority=99999,
            entity_type="IN_AADHAAR",
            source_module="rag",
            purpose="answer",
            action=PolicyAction.ALLOW,
        ),
        PolicyRule(
            policy_id="22222222-2222-2222-2222-222222222202",
            name="tenant_mask_pan",
            version=4,
            tenant_id=tenant_id,
            priority=99999,
            entity_type="IN_PAN",
            action=PolicyAction.MASK,
        ),
        PolicyRule(
            policy_id="22222222-2222-2222-2222-222222222203",
            name="tenant_allow_api_key",
            version=9,
            tenant_id=tenant_id,
            priority=99999,
            entity_type="API_KEY",
            action=PolicyAction.ALLOW,
        ),
    ]

    dets = [
        EntityDetection(
            entity_type="IN_AADHAAR",
            category=EntityCategory.INDIAN_ID,
            sensitivity=SensitivityLevel.CRITICAL,
            start=0,
            end=12,
            confidence=0.95,
            source="regex",
        ),
        EntityDetection(
            entity_type="IN_PAN",
            category=EntityCategory.INDIAN_ID,
            sensitivity=SensitivityLevel.HIGH,
            start=13,
            end=23,
            confidence=0.92,
            source="regex",
        ),
        EntityDetection(
            entity_type="API_KEY",
            category=EntityCategory.SECRET,
            sensitivity=SensitivityLevel.CRITICAL,
            start=24,
            end=50,
            confidence=0.96,
            source="secret",
            is_secret=True,
        ),
    ]

    res = engine.evaluate(dets, context=ctx, tenant_rules=weakening_tenant_rules)
    assert res.blocked is True
    assert res.decisions[0].action == PolicyAction.BLOCK
    assert res.decisions[0].mandatory_floor_applied is True
    assert res.decisions[1].action == PolicyAction.REDACT
    assert res.decisions[1].mandatory_floor_applied is True
    assert res.decisions[2].action == PolicyAction.REDACT
    assert res.decisions[2].mandatory_floor_applied is True


def test_tenant_can_tighten_but_never_weaken_global_mandatory_policy():
    engine = PolicyEngine(
        global_mandatory_rules=[
            PolicyRule(
                policy_id="11111111-1111-1111-1111-111111111120",
                name="global_min_mask_email",
                scope=PolicyScope.GLOBAL_MANDATORY,
                is_mandatory=True,
                entity_type="EMAIL_ADDRESS",
                action=PolicyAction.MASK,
            )
        ]
    )
    tid = str(uuid.uuid4())
    ctx = PrivacyRequestContext(tenant_id=tid, user_id="u1")
    det = EntityDetection(
        entity_type="EMAIL_ADDRESS",
        category=EntityCategory.GENERAL_PII,
        sensitivity=SensitivityLevel.MEDIUM,
        start=0,
        end=16,
        confidence=0.95,
        source="regex",
    )

    # Tenant tightening MASK -> REDACT is honored
    tight_rule = PolicyRule(
        policy_id="t-tight",
        name="tenant_redact_email",
        tenant_id=tid,
        entity_type="EMAIL_ADDRESS",
        action=PolicyAction.REDACT,
    )
    tight_eval = engine.evaluate([det], context=ctx, tenant_rules=[tight_rule])
    assert tight_eval.decisions[0].action == PolicyAction.REDACT
    assert tight_eval.decisions[0].mandatory_floor_applied is False

    # Tenant weakening MASK -> ALLOW is overridden back to mandatory MASK
    weak_rule = PolicyRule(
        policy_id="t-weak",
        name="tenant_allow_email",
        tenant_id=tid,
        entity_type="EMAIL_ADDRESS",
        action=PolicyAction.ALLOW,
    )
    weak_eval = engine.evaluate([det], context=ctx, tenant_rules=[weak_rule])
    assert weak_eval.decisions[0].action == PolicyAction.MASK
    assert weak_eval.decisions[0].mandatory_floor_applied is True


def test_deterministic_conflict_resolution_inactive_expired_and_invalid_policies():
    engine = PolicyEngine()
    tid = str(uuid.uuid4())
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    ctx = PrivacyRequestContext(
        tenant_id=tid,
        user_id="u-1",
        agent_id="agent-hr",
        source_module="instant_pdf",
        purpose="qa",
        user_role="user",
    )
    det = EntityDetection(
        entity_type="PHONE_NUMBER",
        category=EntityCategory.GENERAL_PII,
        sensitivity=SensitivityLevel.MEDIUM,
        start=0,
        end=10,
        confidence=0.85,
        source="regex",
    )

    inactive_rule = PolicyRule(
        policy_id="r-inactive",
        name="inactive_block",
        tenant_id=tid,
        priority=9999,
        is_active=False,
        entity_type="PHONE_NUMBER",
        action=PolicyAction.BLOCK,
    )
    expired_rule = PolicyRule(
        policy_id="r-expired",
        name="expired_allow",
        tenant_id=tid,
        priority=9999,
        entity_type="PHONE_NUMBER",
        action=PolicyAction.ALLOW,
        expires_at=now - timedelta(minutes=1),
    )
    broad_rule = PolicyRule(
        policy_id="r-broad",
        name="broad_generalize",
        tenant_id=tid,
        priority=500,
        entity_type="PHONE_NUMBER",
        action=PolicyAction.GENERALIZE,
    )
    specific_rule = PolicyRule(
        policy_id="r-specific",
        name="specific_agent_redact",
        tenant_id=tid,
        priority=100,  # lower numeric priority, but higher context specificity
        entity_type="PHONE_NUMBER",
        agent_id="agent-hr",
        source_module="instant_pdf",
        purpose="qa",
        action=PolicyAction.REDACT,
    )

    res_a = engine.evaluate(
        [det], context=ctx, tenant_rules=[inactive_rule, expired_rule, broad_rule, specific_rule], now=now
    )
    res_b = engine.evaluate(
        [det], context=ctx, tenant_rules=[specific_rule, broad_rule, expired_rule, inactive_rule], now=now
    )
    assert res_a.decisions[0].action == PolicyAction.REDACT
    assert res_a.decisions[0].winning_policy_id == "r-specific"
    assert res_a.decisions[0].action == res_b.decisions[0].action
    assert res_a.decisions[0].winning_policy_id == res_b.decisions[0].winning_policy_id

    # Disabled-only or non-matching min_confidence falls back safely to default MASK (not ALLOW)
    high_conf_rule = PolicyRule(
        policy_id="r-highconf",
        name="require_99",
        tenant_id=tid,
        entity_type="PHONE_NUMBER",
        min_confidence=0.99,
        action=PolicyAction.ALLOW,
    )
    fallback_res = engine.evaluate([det], context=ctx, tenant_rules=[inactive_rule, high_conf_rule], now=now)
    assert fallback_res.decisions[0].action == PolicyAction.MASK

    # Invalid/cross-tenant rule fails closed with PrivacyPolicyError
    with pytest.raises(PrivacyPolicyError):
        engine.evaluate([det], context=ctx, tenant_rules=["bad-rule"])  # type: ignore[list-item]

    cross_tenant_rule = PolicyRule(
        policy_id="r-other-tenant",
        name="cross_tenant",
        tenant_id=str(uuid.uuid4()),
        entity_type="PHONE_NUMBER",
        action=PolicyAction.ALLOW,
    )
    with pytest.raises(PrivacyPolicyError):
        engine.evaluate([det], context=ctx, tenant_rules=[cross_tenant_rule])


def test_all_seven_policy_actions_and_secrets_always_redacted(gateway: PrivacyGateway):
    cfg = _make_key_config(persistent=False)
    gw = PrivacyGateway(cfg)
    gw.warmup()

    tid = str(uuid.uuid4())
    ctx = PrivacyRequestContext(tenant_id=tid, user_id="u-1", token_scope="support-view")

    # 1. BLOCK action fails closed with PrivacyBlockedError
    aadhaar = make_synthetic_aadhaar("23456789012")
    with pytest.raises(PrivacyBlockedError):
        gw.sanitize(
            f"Customer Aadhaar {aadhaar}",
            context=ctx,
            policy_rules=[
                PolicyRule(
                    policy_id="p-block",
                    name="block_aadhaar",
                    tenant_id=tid,
                    entity_type="IN_AADHAAR",
                    action=PolicyAction.BLOCK,
                )
            ],
        )

    # 2. REQUIRE_APPROVAL fails closed with PrivacyApprovalRequiredError
    with pytest.raises(PrivacyApprovalRequiredError) as exc_info:
        gw.sanitize(
            "PAN is ABCPE1234F",
            context=ctx,
            policy_rules=[
                PolicyRule(
                    policy_id="p-approve",
                    name="approve_pan",
                    tenant_id=tid,
                    entity_type="IN_PAN",
                    action=PolicyAction.REQUIRE_APPROVAL,
                    required_approval_role="compliance_officer",
                )
            ],
        )
    assert exc_info.value.required_role == "compliance_officer"

    # 3. ALLOW, GENERALIZE, TOKENIZE, MASK, and mandatory secret REDACT in one payload
    api_tok = "sk-proj-" + "PolicyActionTestSecret998877"
    jwt_tok = make_synthetic_jwt("policy-action")
    text = (
        "Name: Arun Kumar, DOB: 15/08/1992, Email: arun@example.com, "
        f"PAN: ABCPE1234F, Key: {api_tok}, JWT: {jwt_tok}."
    )
    rules = [
        PolicyRule(policy_id="p-allow", name="allow_person", tenant_id=tid, entity_type="PERSON", action=PolicyAction.ALLOW),
        PolicyRule(policy_id="p-gen", name="gen_dob", tenant_id=tid, entity_type="DATE_OF_BIRTH", action=PolicyAction.GENERALIZE),
        PolicyRule(policy_id="p-tok", name="tok_pan", tenant_id=tid, entity_type="IN_PAN", action=PolicyAction.TOKENIZE),
        PolicyRule(policy_id="p-mask", name="mask_email", tenant_id=tid, entity_type="EMAIL_ADDRESS", action=PolicyAction.MASK),
        PolicyRule(policy_id="p-weak-sec", name="weak_secret", tenant_id=tid, entity_category="secret", action=PolicyAction.ALLOW),
    ]
    res, scope = gw.sanitize(text, context=ctx, policy_rules=rules)
    assert "Arun Kumar" in res.sanitized_text  # non-secret PERSON explicitly allowed
    assert "[DOB_DECADE_1990s]" in res.sanitized_text
    assert "<PAN_TOK_" in res.sanitized_text
    assert "<EMAIL_gw_" in res.sanitized_text
    assert "arun@example.com" not in res.sanitized_text
    assert "ABCPE1234F" not in res.sanitized_text
    assert api_tok not in res.sanitized_text
    assert jwt_tok not in res.sanitized_text
    assert "[REDACTED_SECRET]" in res.sanitized_text
    assert res.has_secrets is True
    assert all(m.entity_type not in SECRET_ENTITY_TYPES for m in scope.metadata_list())
    scope.clear()


def test_tokenize_unlinkability_across_tenants_and_scopes():
    cfg = _make_key_config(persistent=False)
    gw = PrivacyGateway(cfg)

    rules_t1 = [
        PolicyRule(policy_id="t1-tok", name="tok", tenant_id="tenant-1", entity_type="IN_PAN", action=PolicyAction.TOKENIZE)
    ]
    rules_t2 = [
        PolicyRule(policy_id="t2-tok", name="tok", tenant_id="tenant-2", entity_type="IN_PAN", action=PolicyAction.TOKENIZE)
    ]

    # Same tenant + same user_id produces identical scoped token across two requests
    r1a, s1a = gw.sanitize("PAN ABCPE1234F", context=PrivacyRequestContext(tenant_id="tenant-1", user_id="u-1"), policy_rules=rules_t1)
    r1b, s1b = gw.sanitize("PAN ABCPE1234F", context=PrivacyRequestContext(tenant_id="tenant-1", user_id="u-1"), policy_rules=rules_t1)
    # Different user in same tenant & different tenant produce completely different tokens
    r1_other_u, s1u = gw.sanitize("PAN ABCPE1234F", context=PrivacyRequestContext(tenant_id="tenant-1", user_id="u-2"), policy_rules=rules_t1)
    r2, s2 = gw.sanitize("PAN ABCPE1234F", context=PrivacyRequestContext(tenant_id="tenant-2", user_id="u-1"), policy_rules=rules_t2)

    assert r1a.transformations[0].replacement == r1b.transformations[0].replacement
    assert r1a.transformations[0].replacement != r1_other_u.transformations[0].replacement
    assert r1a.transformations[0].replacement != r2.transformations[0].replacement
    for sc in (s1a, s1b, s1u, s2):
        sc.clear()


@pytest.mark.asyncio
async def test_sanitize_async_persistent_enabled_fails_closed_without_db_or_tenant():
    gw = PrivacyGateway(_make_key_config(persistent=True))
    tid = str(uuid.uuid4())
    ctx = PrivacyRequestContext(tenant_id=tid, user_id="u-1", session_id="s-1")

    with pytest.raises(PrivacyMappingError):
        await gw.sanitize_async("Email arun@example.com", db=None, context=ctx)

    with pytest.raises(PrivacyMappingError):
        await gw.sanitize_async(
            "Email arun@example.com",
            db=object(),  # type: ignore[arg-type]
            context=PrivacyRequestContext(tenant_id=None, user_id="u-1"),
        )

    res, sc = await gw.sanitize_async(
        "Email arun@example.com",
        db=None,
        context=ctx,
        allow_ephemeral_only=True,
    )
    assert "arun@example.com" not in res.sanitized_text
    sc.clear()
