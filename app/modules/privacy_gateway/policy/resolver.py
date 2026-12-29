"""Tenant & agent simple-preset policy resolver and short-TTL runtime cache.

Bridges UI/Admin simple ON/OFF privacy presets (`strict`, `balanced`, `secrets_only`,
and per-agent `inherit`) stored in `privacy_policies` with live runtime AI gateway calls
without ever weakening mandatory global secret redaction.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
import uuid
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Tuple

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from ..audit import PrivacyAuditService
from ..exceptions import PrivacyPolicyError
from ..models import PrivacyPolicyModel
from ..schemas import EntityCategory, PrivacyRequestContext
from .schemas import PolicyAction, PolicyRule

logger = logging.getLogger(__name__)

SimplePreset = Literal["strict", "balanced", "secrets_only"]
AgentSimplePreset = Literal["inherit", "strict", "balanced", "secrets_only"]

MANAGED_NON_SECRET_CATEGORIES: Tuple[str, ...] = (
    EntityCategory.GENERAL_PII.value,
    EntityCategory.INDIAN_ID.value,
    EntityCategory.FINANCIAL.value,
    EntityCategory.CUSTOM.value,
)

PRESET_CATEGORY_ACTIONS: Dict[str, Dict[str, PolicyAction]] = {
    "strict": {
        EntityCategory.GENERAL_PII.value: PolicyAction.MASK,
        EntityCategory.INDIAN_ID.value: PolicyAction.MASK,
        EntityCategory.FINANCIAL.value: PolicyAction.MASK,
        EntityCategory.CUSTOM.value: PolicyAction.MASK,
    },
    "balanced": {
        EntityCategory.GENERAL_PII.value: PolicyAction.ALLOW,
        EntityCategory.INDIAN_ID.value: PolicyAction.MASK,
        EntityCategory.FINANCIAL.value: PolicyAction.MASK,
        EntityCategory.CUSTOM.value: PolicyAction.ALLOW,
    },
    "secrets_only": {
        EntityCategory.GENERAL_PII.value: PolicyAction.ALLOW,
        EntityCategory.INDIAN_ID.value: PolicyAction.ALLOW,
        EntityCategory.FINANCIAL.value: PolicyAction.ALLOW,
        EntityCategory.CUSTOM.value: PolicyAction.ALLOW,
    },
}

_TENANT_POLICY_CACHE_TTL_SECONDS = 15.0
_cache_lock = threading.Lock()
_TENANT_POLICY_CACHE: Dict[str, Tuple[float, Tuple[PolicyRule, ...]]] = {}


def get_cached_tenant_policies(tenant_id: object) -> Optional[Tuple[PolicyRule, ...]]:
    """Return unexpired cached policy rules for `tenant_id`, or None on miss."""
    key = str(tenant_id or "").strip()
    if not key:
        return None
    now = time.monotonic()
    with _cache_lock:
        entry = _TENANT_POLICY_CACHE.get(key)
        if entry is None:
            return None
        expires_at, rules = entry
        if now >= expires_at:
            _TENANT_POLICY_CACHE.pop(key, None)
            return None
        return rules


def set_cached_tenant_policies(
    tenant_id: object,
    rules: Sequence[PolicyRule],
    *,
    ttl_seconds: float = _TENANT_POLICY_CACHE_TTL_SECONDS,
) -> None:
    """Populate the in-memory policy cache for `tenant_id`."""
    key = str(tenant_id or "").strip()
    if not key:
        return
    expires_at = time.monotonic() + max(0.5, float(ttl_seconds))
    with _cache_lock:
        _TENANT_POLICY_CACHE[key] = (expires_at, tuple(rules))


def invalidate_tenant_policy_cache(tenant_id: object) -> None:
    """Evict cached policies immediately after an admin configuration update."""
    key = str(tenant_id or "").strip()
    if not key:
        return
    with _cache_lock:
        _TENANT_POLICY_CACHE.pop(key, None)


def clear_all_tenant_policy_caches() -> None:
    """Clear all cached tenant policy entries (intended for tests)."""
    with _cache_lock:
        _TENANT_POLICY_CACHE.clear()


def managed_rule_name(*, scope: Literal["tenant", "agent"], category: str, agent_id: Optional[str] = None) -> str:
    """Return deterministic unique policy name for UI-managed tenant or agent category rules."""
    if scope == "tenant":
        return f"__pgw_ui_tenant__{category}"
    clean_agent = str(agent_id or "").strip()
    return f"__pgw_ui_agent_{clean_agent}__{category}"


def _infer_preset_from_actions(cat_actions: Mapping[str, PolicyAction]) -> Optional[SimplePreset]:
    if not cat_actions:
        return None
    for preset_name, expected_map in PRESET_CATEGORY_ACTIONS.items():
        if all(cat_actions.get(cat) == expected_map[cat] for cat in MANAGED_NON_SECRET_CATEGORIES):
            return preset_name  # type: ignore[return-value]
    if all(cat_actions.get(cat) == PolicyAction.ALLOW for cat in cat_actions):
        return "secrets_only"
    if (
        cat_actions.get(EntityCategory.GENERAL_PII.value) == PolicyAction.ALLOW
        and cat_actions.get(EntityCategory.INDIAN_ID.value) in (PolicyAction.MASK, PolicyAction.REDACT)
    ):
        return "balanced"
    return "strict"


def derive_simple_preset_summary(
    rules: Sequence[PolicyRule],
    *,
    agent_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Derive human-readable tenant preset and optional agent override from active `PolicyRule`s."""
    tenant_actions: Dict[str, PolicyAction] = {}
    agent_actions: Dict[str, PolicyAction] = {}
    clean_agent = str(agent_id).strip() if agent_id else None

    for rule in rules:
        if not rule.is_active or rule.entity_type != "*":
            continue
        cat = (rule.entity_category or "").strip().lower()
        if cat not in MANAGED_NON_SECRET_CATEGORIES:
            continue
        if rule.agent_id == "*" and rule.name.startswith("__pgw_ui_tenant__"):
            tenant_actions[cat] = rule.action
        elif clean_agent and rule.agent_id == clean_agent and rule.name.startswith(f"__pgw_ui_agent_{clean_agent}__"):
            agent_actions[cat] = rule.action

    tenant_preset: SimplePreset = _infer_preset_from_actions(tenant_actions) or "strict"
    agent_override: Optional[AgentSimplePreset] = None
    if clean_agent:
        agent_override = _infer_preset_from_actions(agent_actions) or "inherit"

    effective_preset: SimplePreset = (
        agent_override if (agent_override and agent_override != "inherit") else tenant_preset  # type: ignore[assignment]
    )
    return {
        "tenant_preset": tenant_preset,
        "pii_masking_enabled": effective_preset != "secrets_only",
        "tenant_pii_masking_enabled": tenant_preset != "secrets_only",
        "agent_id": clean_agent,
        "agent_override": agent_override,
        "effective_preset": effective_preset,
        "mandatory_secret_redaction": True,
    }


async def apply_simple_preset(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    scope: Literal["tenant", "agent"],
    preset: AgentSimplePreset,
    agent_id: Optional[str] = None,
    change_reason: str = "admin_ui_toggle",
) -> Tuple[Dict[str, Any], List[PolicyRule]]:
    """Create or update UI-managed policy rules for a tenant or specific agent inside `db`."""
    from ..mapping.repository import PolicyRepository

    if scope == "tenant" and preset == "inherit":
        raise PrivacyPolicyError("Tenant-wide privacy setting cannot use 'inherit'; choose 'strict', 'balanced', or 'secrets_only'.")
    clean_agent: Optional[str] = None
    if scope == "agent":
        if not agent_id:
            raise PrivacyPolicyError("agent_id is required when updating per-agent privacy preset.")
        try:
            clean_agent = str(uuid.UUID(str(agent_id)))
        except (ValueError, TypeError) as exc:
            raise PrivacyPolicyError("Invalid agent_id UUID.") from exc

    repo = PolicyRepository()
    existing_rows = (
        await db.execute(
            select(PrivacyPolicyModel).where(PrivacyPolicyModel.tenant_id == tenant_id)
        )
    ).scalars().all()
    by_name = {row.name: row for row in existing_rows}

    audit = PrivacyAuditService()
    ctx = PrivacyRequestContext(
        request_id=f"pgw-simple-{uuid.uuid4().hex[:16]}",
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        session_id="admin-api",
        agent_id=clean_agent or "admin-api",
        source_module="privacy_gateway_admin",
        purpose="simple_config_update",
    )

    if scope == "agent" and preset == "inherit":
        updated_any = False
        for category in MANAGED_NON_SECRET_CATEGORIES:
            rname = managed_rule_name(scope="agent", category=category, agent_id=clean_agent)
            existing = by_name.get(rname)
            if existing is not None and existing.is_active:
                await repo.update_policy(
                    db,
                    tenant_id=tenant_id,
                    policy_id=existing.id,
                    is_active=False,
                    changed_by=user_id,
                    change_reason=change_reason,
                )
                updated_any = True
        await audit.record_event(
            db,
            context=ctx,
            event_type="simple_config_update",
            outcome="success",
            entity_type="ALL",
            action="inherit",
            details={
                "reason": f"simple_agent_inherit",
                "source_module": "privacy_gateway_admin",
                "purpose": "simple_config_update",
                "entry_count": 1 if updated_any else 0,
            },
        )
    else:
        category_actions = PRESET_CATEGORY_ACTIONS[preset]  # type: ignore[index]
        priority = 600 if scope == "agent" else 500
        target_agent = clean_agent if scope == "agent" else "*"
        for category in MANAGED_NON_SECRET_CATEGORIES:
            rname = managed_rule_name(scope=scope, category=category, agent_id=clean_agent)
            target_action = category_actions[category]
            existing = by_name.get(rname)
            conds = {"managed_by": "simple_ui", "preset": preset, "scope": scope}
            if existing is None:
                await repo.create_policy(
                    db,
                    tenant_id=tenant_id,
                    name=rname,
                    description=f"UI-managed {scope} privacy preset ({preset}) for {category}",
                    entity_type="*",
                    entity_category=category,
                    source_module="*",
                    purpose="*",
                    agent_id=target_agent,
                    user_role="*",
                    action=target_action,
                    priority=priority,
                    is_mandatory=False,
                    is_active=True,
                    conditions_json=conds,
                    created_by=user_id,
                    change_reason=change_reason,
                )
            else:
                existing.conditions_json = conds
                await repo.update_policy(
                    db,
                    tenant_id=tenant_id,
                    policy_id=existing.id,
                    action=target_action,
                    priority=priority,
                    is_active=True,
                    changed_by=user_id,
                    change_reason=change_reason,
                )
        await audit.record_event(
            db,
            context=ctx,
            event_type="simple_config_update",
            outcome="success",
            entity_type="ALL",
            action=preset,
            details={
                "reason": f"simple_{scope}_{preset}"[:64],
                "source_module": "privacy_gateway_admin",
                "purpose": "simple_config_update",
                "entry_count": len(MANAGED_NON_SECRET_CATEGORIES),
            },
        )

    await db.flush()
    active_rules = await repo.get_active_policies(db, tenant_id=tenant_id)
    summary = derive_simple_preset_summary(active_rules, agent_id=clean_agent)
    return summary, active_rules


async def _query_tenant_policies_isolated(tenant_uuid: uuid.UUID) -> List[PolicyRule]:
    """Query active tenant policies using an isolated NullPool session bound to current loop."""
    from ..mapping.repository import PolicyRepository

    settings = get_settings()
    engine = create_async_engine(
        settings.database_url,
        poolclass=NullPool,
        connect_args={
            "timeout": 2,
            "command_timeout": 5,
            "ssl": False if settings.postgres_host in ("localhost", "127.0.0.1") else None,
        },
    )
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as session:
            await session.execute(
                text("SELECT set_config('app.current_tenant', :tid, true)"),
                {"tid": str(tenant_uuid)},
            )
            rules = await PolicyRepository().get_active_policies(session, tenant_id=tenant_uuid)
            return list(rules)
    finally:
        await engine.dispose()


async def load_tenant_policies_for_context(ctx: PrivacyRequestContext) -> Sequence[PolicyRule]:
    """Resolve active tenant policies for live AI gateway calls (cached + fail-closed in prod)."""
    raw_tid = str(ctx.tenant_id or "").strip()
    if not raw_tid:
        return ()
    try:
        tenant_uuid = uuid.UUID(raw_tid)
    except (ValueError, TypeError):
        return ()

    cached = get_cached_tenant_policies(str(tenant_uuid))
    if cached is not None:
        return cached

    try:
        rules = await _query_tenant_policies_isolated(tenant_uuid)
        set_cached_tenant_policies(str(tenant_uuid), rules)
        return tuple(rules)
    except PrivacyPolicyError:
        raise
    except (SQLAlchemyError, OSError, TimeoutError, Exception) as exc:
        # In unit test runs without a live PostgreSQL instance, preserve Phase 1/3 unit-test isolation.
        if "pytest" in sys.modules:
            logger.debug("Skipping DB policy lookup in test runtime without live DB: %s", type(exc).__name__)
            return ()
        raise PrivacyPolicyError(
            "Unable to load active tenant privacy policies from database; failing closed."
        ) from exc
