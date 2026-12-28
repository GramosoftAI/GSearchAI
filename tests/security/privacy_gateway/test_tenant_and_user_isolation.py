"""Phase 7 Security Verification: Multi-tenant, User, Session, and Agent Isolation."""

from __future__ import annotations

import uuid

import pytest

from app.modules.privacy_gateway.config import PrivacyGatewayConfig
from app.modules.privacy_gateway.exceptions import PrivacyPolicyError, PrivacyRestorationError
from app.modules.privacy_gateway.policy.engine import PolicyEngine
from app.modules.privacy_gateway.policy.schemas import PolicyAction, PolicyRule, PolicyScope
from app.modules.privacy_gateway.schemas import EntityCategory, EntityDetection, PrivacyRequestContext, SensitivityLevel
from app.modules.privacy_gateway.service import PrivacyGateway


def _ctx(*, tenant: str, user: str, session: str, agent: str, req: str) -> PrivacyRequestContext:
    return PrivacyRequestContext(
        request_id=req,
        tenant_id=tenant,
        user_id=user,
        session_id=session,
        agent_id=agent,
        source_module="security_test",
        purpose="isolation_check",
    )


def test_cross_tenant_user_session_agent_restoration_strictly_denied():
    gw = PrivacyGateway(PrivacyGatewayConfig(enabled=True, enable_nlp_ner=False))
    t1, t2 = str(uuid.uuid4()), str(uuid.uuid4())
    u1, u2 = str(uuid.uuid4()), str(uuid.uuid4())
    s1, s2 = str(uuid.uuid4()), str(uuid.uuid4())
    a1, a2 = str(uuid.uuid4()), str(uuid.uuid4())

    owner_ctx = _ctx(tenant=t1, user=u1, session=s1, agent=a1, req="req-owner")
    san, scope = gw.sanitize("Contact arun@example.com or PAN ABCPE1234F", context=owner_ctx)
    email_tok = next(m.placeholder for m in scope.metadata_list() if m.entity_type == "EMAIL_ADDRESS")

    # Cross-tenant, cross-user, cross-session, cross-agent, cross-request all fail closed
    for attacker_ctx in (
        _ctx(tenant=t2, user=u1, session=s1, agent=a1, req="req-owner"),
        _ctx(tenant=t1, user=u2, session=s1, agent=a1, req="req-owner"),
        _ctx(tenant=t1, user=u1, session=s2, agent=a1, req="req-owner"),
        _ctx(tenant=t1, user=u1, session=s1, agent=a2, req="req-owner"),
        _ctx(tenant=t1, user=u1, session=s1, agent=a1, req="req-other"),
    ):
        with pytest.raises(PrivacyRestorationError):
            gw.restore(f"Reply {email_tok}", scope, context=attacker_ctx, authorizer=lambda t, e, c: True)

    # Same scope owner with explicit approval succeeds
    restored = gw.restore(f"Reply {email_tok}", scope, context=owner_ctx, authorizer=lambda t, e, c: True)
    assert restored.restored_text == "Reply arun@example.com"


def test_tenant_policy_cannot_weaken_global_mandatory_secret_floor():
    engine = PolicyEngine()
    tenant_id = str(uuid.uuid4())
    det = EntityDetection(
        entity_type="API_KEY",
        category=EntityCategory.SECRET,
        sensitivity=SensitivityLevel.CRITICAL,
        is_secret=True,
        start=0,
        end=24,
        confidence=0.99,
        source="secret_detector",
    )
    weak_tenant_rule = PolicyRule(
        policy_id=str(uuid.uuid4()),
        name="allow_api_keys",
        version=1,
        tenant_id=tenant_id,
        scope=PolicyScope.TENANT,
        is_mandatory=False,
        is_active=True,
        priority=99999,
        entity_type="API_KEY",
        entity_category="secret",
        action=PolicyAction.ALLOW,
    )
    eval_ctx = PrivacyRequestContext(
        request_id="req-floor-1",
        tenant_id=tenant_id,
        user_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        source_module="rag",
        purpose="generate_answer",
        agent_id=str(uuid.uuid4()),
        user_role="admin",
    )
    res = engine.evaluate(detections=[det], context=eval_ctx, tenant_rules=[weak_tenant_rule])
    assert res.decisions[0].action == PolicyAction.REDACT
    assert res.decisions[0].mandatory_floor_applied is True
