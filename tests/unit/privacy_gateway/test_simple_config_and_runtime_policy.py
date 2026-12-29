"""Unit and route tests for UI simple-config presets, dry-run preview, and runtime policy resolution."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.database import get_db
from app.core.llm.gateway import (
    AIOperationType,
    ChatMessage,
    ProviderAdapter,
    ProviderRegistry,
    ProviderResponseMetadata,
    ProviderTargetConfig,
    TextGenerationRequest,
    UniversalAIGatewayClient,
)
from app.core.llm.gateway.adapter import AdapterTextResult
from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig
from app.modules.privacy_gateway.policy import (
    MANAGED_NON_SECRET_CATEGORIES,
    PRESET_CATEGORY_ACTIONS,
    PolicyAction,
    PolicyEngine,
    PolicyRule,
    apply_simple_preset,
    clear_all_tenant_policy_caches,
    derive_simple_preset_summary,
    get_cached_tenant_policies,
    invalidate_tenant_policy_cache,
    managed_rule_name,
    set_cached_tenant_policies,
)
from app.modules.privacy_gateway.routes import router as privacy_router
from app.modules.privacy_gateway.schemas import EntityCategory, PrivacyRequestContext


def _build_rules_for_preset(
    *,
    tenant_id: str,
    scope: str,
    preset: str,
    agent_id: str = "*",
) -> List[PolicyRule]:
    cat_actions = PRESET_CATEGORY_ACTIONS[preset]
    priority = 600 if scope == "agent" else 500
    return [
        PolicyRule(
            policy_id=str(uuid.uuid4()),
            name=managed_rule_name(
                scope="agent" if scope == "agent" else "tenant",
                category=cat,
                agent_id=agent_id if scope == "agent" else None,
            ),
            version=1,
            tenant_id=tenant_id,
            is_active=True,
            priority=priority,
            entity_type="*",
            entity_category=cat,
            agent_id=agent_id if scope == "agent" else "*",
            action=cat_actions[cat],
        )
        for cat in MANAGED_NON_SECRET_CATEGORIES
    ]


class _CapturingEchoAdapter(ProviderAdapter):
    provider_id = "deepinfra"
    supported_operations = frozenset({AIOperationType.TEXT_GENERATION})
    requires_output_receipt = False

    def __init__(self) -> None:
        super().__init__("deepinfra")
        self.seen_contents: List[str] = []

    async def _generate_text(self, payload: Any) -> AdapterTextResult:
        self.seen_contents.extend(m.content for m in payload.messages)
        return AdapterTextResult(
            content=payload.messages[-1].content,
            metadata=ProviderResponseMetadata(
                provider_id="deepinfra",
                model_id=payload.target.model_id,
                operation=AIOperationType.TEXT_GENERATION,
            ),
        )


def test_derive_simple_preset_summary_and_cache_lifecycle() -> None:
    clear_all_tenant_policy_caches()
    tenant_id = str(uuid.uuid4())
    agent_a = str(uuid.uuid4())
    agent_b = str(uuid.uuid4())

    tenant_rules = _build_rules_for_preset(tenant_id=tenant_id, scope="tenant", preset="strict")
    agent_a_rules = _build_rules_for_preset(
        tenant_id=tenant_id, scope="agent", preset="secrets_only", agent_id=agent_a
    )
    all_rules = tenant_rules + agent_a_rules

    sum_a = derive_simple_preset_summary(all_rules, agent_id=agent_a)
    assert sum_a["tenant_preset"] == "strict"
    assert sum_a["tenant_pii_masking_enabled"] is True
    assert sum_a["agent_override"] == "secrets_only"
    assert sum_a["effective_preset"] == "secrets_only"
    assert sum_a["pii_masking_enabled"] is False
    assert sum_a["mandatory_secret_redaction"] is True

    sum_b = derive_simple_preset_summary(all_rules, agent_id=agent_b)
    assert sum_b["agent_override"] == "inherit"
    assert sum_b["effective_preset"] == "strict"
    assert sum_b["pii_masking_enabled"] is True

    set_cached_tenant_policies(tenant_id, all_rules, ttl_seconds=10.0)
    cached = get_cached_tenant_policies(tenant_id)
    assert cached is not None and len(cached) == len(all_rules)

    invalidate_tenant_policy_cache(tenant_id)
    assert get_cached_tenant_policies(tenant_id) is None


@pytest.mark.asyncio
async def test_gateway_policy_loader_toggles_pii_while_enforcing_mandatory_secrets() -> None:
    tenant_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    agent_strict = str(uuid.uuid4())
    agent_off = str(uuid.uuid4())

    rules = _build_rules_for_preset(tenant_id=tenant_id, scope="tenant", preset="strict") + _build_rules_for_preset(
        tenant_id=tenant_id, scope="agent", preset="secrets_only", agent_id=agent_off
    )

    async def fake_loader(_ctx: PrivacyRequestContext) -> List[PolicyRule]:
        return rules

    adapter = _CapturingEchoAdapter()
    registry = ProviderRegistry()
    registry.register(adapter)
    client = UniversalAIGatewayClient(
        privacy_gateway=PrivacyGateway(PrivacyGatewayConfig(enabled=True)),
        registry=registry,
        policy_loader=fake_loader,
    )

    sample = "My name is Arun Kumar, PAN ABCPE1234F, and key sk-proj-SecretTestKey1234567890ABCDEF"

    # 1. Strict agent: PII masked AND secret redacted
    ctx_strict = PrivacyRequestContext(
        request_id="req-strict-1",
        tenant_id=tenant_id,
        user_id=user_id,
        session_id="sess-1",
        agent_id=agent_strict,
        source_module="rag",
        purpose="generate_answer",
    )
    await client.generate_text(
        TextGenerationRequest(
            context=ctx_strict,
            target=ProviderTargetConfig(provider_id="deepinfra", model_id="meta-llama/Meta-Llama-3.1-8B-Instruct"),
            messages=[ChatMessage(role="user", content=sample)],
        )
    )
    sent_strict = adapter.seen_contents[-1]
    assert "Arun Kumar" not in sent_strict
    assert "ABCPE1234F" not in sent_strict
    assert "sk-proj-SecretTestKey1234567890ABCDEF" not in sent_strict
    assert "[REDACTED_SECRET]" in sent_strict

    # 2. Agent with PII masking OFF ('secrets_only'): PII allowed, BUT secret STILL redacted!
    ctx_off = PrivacyRequestContext(
        request_id="req-off-1",
        tenant_id=tenant_id,
        user_id=user_id,
        session_id="sess-1",
        agent_id=agent_off,
        source_module="rag",
        purpose="generate_answer",
    )
    await client.generate_text(
        TextGenerationRequest(
            context=ctx_off,
            target=ProviderTargetConfig(provider_id="deepinfra", model_id="meta-llama/Meta-Llama-3.1-8B-Instruct"),
            messages=[ChatMessage(role="user", content=sample)],
        )
    )
    sent_off = adapter.seen_contents[-1]
    assert "Arun Kumar" in sent_off
    assert "ABCPE1234F" in sent_off
    assert "sk-proj-SecretTestKey1234567890ABCDEF" not in sent_off
    assert "[REDACTED_SECRET]" in sent_off


@pytest.mark.asyncio
async def test_privacy_routes_effective_status_and_dry_run_rbac(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant_id = uuid.uuid4()
    admin_user_id = uuid.uuid4()
    regular_user_id = uuid.uuid4()
    agent_id = uuid.uuid4()

    active_state = {"is_admin": True, "uid": admin_user_id}

    fake_app = FastAPI()
    fake_app.include_router(privacy_router)

    @fake_app.middleware("http")
    async def inject_state(request: Any, call_next: Any) -> Any:
        request.state.tenant_id = str(tenant_id)
        request.state.user_id = str(active_state["uid"])
        return await call_next(request)

    class _FakeScalarResult:
        def __init__(self, val: Any) -> None:
            self._val = val

        def scalar_one_or_none(self) -> Any:
            return self._val

    class _FakeDB:
        async def execute(self, stmt: Any, *_args: Any, **_kwargs: Any) -> _FakeScalarResult:
            sql = str(stmt)
            if "FROM users" in sql:
                return _FakeScalarResult(
                    SimpleNamespace(
                        id=active_state["uid"],
                        tenant_id=tenant_id,
                        is_active=True,
                        is_admin=active_state["is_admin"],
                        role="admin" if active_state["is_admin"] else "user",
                    )
                )
            if "FROM agents" in sql:
                return _FakeScalarResult(agent_id)
            return _FakeScalarResult(None)

        def get_bind(self) -> Any:
            return None

    async def override_db() -> Any:
        yield _FakeDB()

    fake_app.dependency_overrides[get_db] = override_db

    sample_rules = _build_rules_for_preset(tenant_id=str(tenant_id), scope="tenant", preset="strict") + _build_rules_for_preset(
        tenant_id=str(tenant_id), scope="agent", preset="secrets_only", agent_id=str(agent_id)
    )
    monkeypatch.setattr(
        "app.modules.privacy_gateway.mapping.repository.PolicyRepository.get_active_policies",
        AsyncMock(return_value=sample_rules),
    )

    transport = ASGITransport(app=fake_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Regular non-admin user CAN read effective-status for UI Shield Badge, but CANNOT access admin routes
        active_state["is_admin"] = False
        active_state["uid"] = regular_user_id

        r_status = await client.get(f"/api/v1/privacy-gateway/effective-status?agent_id={agent_id}")
        assert r_status.status_code == 200
        body = r_status.json()
        assert body["tenant_preset"] == "strict"
        assert body["agent_override"] == "secrets_only"
        assert body["effective_preset"] == "secrets_only"
        assert body["pii_masking_enabled"] is False
        assert body["mandatory_secret_redaction"] is True

        r_forbidden_cfg = await client.get("/api/v1/privacy-gateway/simple-config")
        assert r_forbidden_cfg.status_code == 403

        r_forbidden_put = await client.put(
            "/api/v1/privacy-gateway/simple-config",
            json={"scope": "tenant", "preset": "secrets_only"},
        )
        assert r_forbidden_put.status_code == 403

        # Admin CAN run dry-run preview without calling any external LLM
        active_state["is_admin"] = True
        active_state["uid"] = admin_user_id

        r_preview_strict = await client.post(
            "/api/v1/privacy-gateway/dry-run-preview",
            json={
                "sample_text": "My name is Arun Kumar, PAN ABCPE1234F, key sk-proj-TestSecretKey1234567890ABCD",
            },
        )
        assert r_preview_strict.status_code == 200
        prev_strict = r_preview_strict.json()
        assert prev_strict["effective_preset"] == "strict"
        assert "Arun Kumar" not in prev_strict["sanitized_text"]
        assert "ABCPE1234F" not in prev_strict["sanitized_text"]
        assert "[REDACTED_SECRET]" in prev_strict["sanitized_text"]
        assert prev_strict["masked_count"] >= 2
        assert prev_strict["redacted_count"] >= 1

        # Dry-run for bot with PII OFF ('secrets_only') shows PII allowed & secret still redacted
        r_preview_off = await client.post(
            "/api/v1/privacy-gateway/dry-run-preview",
            json={
                "agent_id": str(agent_id),
                "sample_text": "My name is Arun Kumar, PAN ABCPE1234F, key sk-proj-TestSecretKey1234567890ABCD",
            },
        )
        assert r_preview_off.status_code == 200
        prev_off = r_preview_off.json()
        assert prev_off["effective_preset"] == "secrets_only"
        assert "Arun Kumar" in prev_off["sanitized_text"]
        assert "ABCPE1234F" in prev_off["sanitized_text"]
        assert "sk-proj-TestSecretKey1234567890ABCD" not in prev_off["sanitized_text"]
        assert "[REDACTED_SECRET]" in prev_off["sanitized_text"]


@pytest.mark.asyncio
async def test_apply_simple_preset_builds_valid_audit_event_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure apply_simple_preset emits valid PrivacyAuditService tokens for tenant/agent presets."""
    tenant_uuid = uuid.uuid4()
    user_uuid = uuid.uuid4()
    agent_uuid = uuid.uuid4()
    recorded_events: List[Any] = []

    class _FakeExecRes:
        def scalars(self) -> Any:
            return SimpleNamespace(all=lambda: [])

    class _FakeDB:
        def __init__(self) -> None:
            self.added: List[Any] = []

        def add(self, obj: Any) -> None:
            self.added.append(obj)
            if getattr(obj, "event_type", None):
                recorded_events.append(obj)

        async def execute(self, *_args: Any, **_kwargs: Any) -> _FakeExecRes:
            return _FakeExecRes()

        async def flush(self) -> None:
            return None

    async def fake_create_policy(self: Any, db: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4(), current_version=1, **kwargs)

    async def fake_get_active(self: Any, db: Any, *, tenant_id: Any) -> List[PolicyRule]:
        return _build_rules_for_preset(tenant_id=str(tenant_id), scope="tenant", preset="secrets_only")

    monkeypatch.setattr(
        "app.modules.privacy_gateway.mapping.repository.PolicyRepository.create_policy",
        fake_create_policy,
    )
    monkeypatch.setattr(
        "app.modules.privacy_gateway.mapping.repository.PolicyRepository.get_active_policies",
        fake_get_active,
    )

    db = _FakeDB()
    summary, _rules = await apply_simple_preset(
        db,  # type: ignore[arg-type]
        tenant_id=tenant_uuid,
        user_id=user_uuid,
        scope="tenant",
        preset="secrets_only",
        change_reason="admin_settings_toggle",
    )
    assert summary["tenant_preset"] == "secrets_only"
    assert len(recorded_events) == 1
    assert recorded_events[0].entity_type == "ALL"
    assert recorded_events[0].action == "secrets_only"

    summary_inherit, _ = await apply_simple_preset(
        db,  # type: ignore[arg-type]
        tenant_id=tenant_uuid,
        user_id=user_uuid,
        scope="agent",
        preset="inherit",
        agent_id=str(agent_uuid),
        change_reason="admin_settings_agent_override",
    )
    assert summary_inherit["agent_override"] == "inherit"
    assert len(recorded_events) == 2
    assert recorded_events[1].entity_type == "ALL"
    assert recorded_events[1].action == "inherit"
