"""Phase 6 Tenant-Isolated Admin & Configuration API for the LLM Privacy Gateway."""

from __future__ import annotations

from datetime import datetime
import threading
from typing import Any, Dict, List, Literal, Optional, Tuple
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from .audit import PrivacyAuditService
from .config import PrivacyGatewayConfig
from .detection.custom_detector import CustomDetector
from .exceptions import (
    PrivacyApprovalRequiredError,
    PrivacyBlockedError,
    PrivacyPolicyError,
)
from .mapping.repository import PersistentMappingRepository, PolicyRepository
from .models import PrivacyPolicyModel
from .policy.engine import GLOBAL_MANDATORY_FLOOR_RULES, PolicyEngine
from .policy.resolver import (
    MANAGED_NON_SECRET_CATEGORIES,
    _infer_preset_from_actions,
    apply_simple_preset,
    derive_simple_preset_summary,
    invalidate_tenant_policy_cache,
    set_cached_tenant_policies,
)
from .policy.schemas import ACTION_STRICTNESS, PolicyAction, PolicyRule
from .service import PrivacyGateway
from .schemas import (
    CustomEntityDefinition,
    EntityCategory,
    EntityDetection,
    PrivacyRequestContext,
    SECRET_ENTITY_TYPES,
    SensitivityLevel,
)

router = APIRouter(prefix="/api/v1/privacy-gateway", tags=["Privacy Gateway"])

_preview_gw_lock = threading.Lock()
_preview_gw_instance: Optional[PrivacyGateway] = None


def _get_preview_privacy_gateway() -> PrivacyGateway:
    global _preview_gw_instance
    if _preview_gw_instance is None:
        with _preview_gw_lock:
            if _preview_gw_instance is None:
                cfg = PrivacyGatewayConfig.from_app_settings(get_settings())
                _preview_gw_instance = PrivacyGateway(cfg)
    return _preview_gw_instance


class PolicyCreatePayload(BaseModel):
    name: str = Field(..., min_length=2, max_length=128)
    description: Optional[str] = Field(default=None, max_length=512)
    entity_type: str = Field(default="*", max_length=64)
    entity_category: Optional[str] = Field(default=None, max_length=32)
    sensitivity_level: Optional[str] = Field(default=None, max_length=32)
    source_module: str = Field(default="*", max_length=64)
    purpose: str = Field(default="*", max_length=64)
    agent_id: str = Field(default="*", max_length=64)
    user_role: str = Field(default="*", max_length=64)
    action: PolicyAction = PolicyAction.MASK
    priority: int = Field(default=100, ge=0, le=100000)
    min_confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    is_active: bool = True
    conditions_json: Dict[str, Any] = Field(default_factory=dict)
    change_reason: str = Field(default="admin_api_create", max_length=128)


class PolicyUpdatePayload(BaseModel):
    action: Optional[PolicyAction] = None
    priority: Optional[int] = Field(default=None, ge=0, le=100000)
    min_confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    is_active: Optional[bool] = None
    change_reason: str = Field(default="admin_api_update", max_length=128)


class PolicyEvaluationPreviewPayload(BaseModel):
    entity_type: str = Field(..., min_length=2, max_length=64)
    category: EntityCategory = EntityCategory.GENERAL_PII
    sensitivity: SensitivityLevel = SensitivityLevel.MEDIUM
    confidence: float = Field(default=0.95, ge=0.0, le=1.0)
    source_module: str = Field(default="rag", max_length=64)
    purpose: str = Field(default="generate_answer", max_length=64)
    agent_id: str = Field(default="*", max_length=64)
    user_role: str = Field(default="user", max_length=64)


class CustomRecognizerValidatePayload(BaseModel):
    name: str = Field(..., min_length=2, max_length=64)
    entity_type: str = Field(..., min_length=2, max_length=64)
    pattern: str = Field(..., min_length=1, max_length=512)
    category: EntityCategory = EntityCategory.CUSTOM
    sensitivity: SensitivityLevel = SensitivityLevel.MEDIUM
    is_secret: bool = False


class SimplePrivacyConfigPayload(BaseModel):
    scope: Literal["tenant", "agent"] = "tenant"
    agent_id: Optional[str] = Field(default=None, max_length=64)
    preset: Literal["inherit", "strict", "balanced", "secrets_only"]
    change_reason: str = Field(default="admin_ui_toggle", max_length=64)


class DryRunMaskPreviewPayload(BaseModel):
    sample_text: str = Field(..., min_length=1, max_length=10000)
    agent_id: Optional[str] = Field(default=None, max_length=64)
    source_module: str = Field(default="admin_preview", max_length=64)


async def _require_authenticated_tenant_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Tuple[uuid.UUID, uuid.UUID, bool]:
    """Verify tenant context and active user membership (returns tenant_uuid, user_uuid, is_admin)."""
    raw_tid = getattr(request.state, "tenant_id", None)
    raw_uid = getattr(request.state, "user_id", None)
    if not raw_tid or not raw_uid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: Missing tenant or user authentication context.",
        )

    try:
        tenant_uuid = uuid.UUID(str(raw_tid))
        user_uuid = uuid.UUID(str(raw_uid))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: Invalid tenant or user UUID.",
        ) from exc

    from app.modules.auth.models import User

    res = await db.execute(select(User).where(User.id == user_uuid))
    db_user = res.scalar_one_or_none()
    if (
        db_user is None
        or not getattr(db_user, "is_active", False)
        or str(db_user.tenant_id) != str(tenant_uuid)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: User not authorized for tenant.",
        )

    is_admin = bool(getattr(db_user, "is_admin", False) or getattr(db_user, "role", "") == "admin")
    try:
        bind = db.get_bind()
        if getattr(getattr(bind, "dialect", None), "name", "") == "postgresql":
            await db.execute(
                text("SELECT set_config('app.current_tenant', :tid, true)"),
                {"tid": str(tenant_uuid)},
            )
    except Exception:
        pass

    return tenant_uuid, user_uuid, is_admin


async def _require_privacy_admin(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Tuple[uuid.UUID, uuid.UUID]:
    """Verify tenant context and admin RBAC before granting Privacy Gateway config access."""
    tenant_uuid, user_uuid, is_admin = await _require_authenticated_tenant_user(request, db)
    if not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Privacy Gateway configuration requires admin privileges.",
        )
    return tenant_uuid, user_uuid


async def _validate_optional_agent_in_tenant(
    db: AsyncSession,
    *,
    tenant_uuid: uuid.UUID,
    agent_id: Optional[str],
) -> Optional[str]:
    if agent_id is None or not str(agent_id).strip():
        return None
    try:
        agent_uuid = uuid.UUID(str(agent_id).strip())
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid agent_id UUID.") from exc

    from app.modules.agents.models import Agent

    res = await db.execute(
        select(Agent.id).where(
            Agent.id == agent_uuid,
            Agent.tenant_id == tenant_uuid,
            Agent.is_active.is_(True),
        )
    )
    if res.scalar_one_or_none() is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found in tenant.",
        )
    return str(agent_uuid)


def _collect_agent_overrides(rules: List[PolicyRule]) -> Dict[str, str]:
    per_agent: Dict[str, Dict[str, PolicyAction]] = {}
    for rule in rules:
        if not rule.is_active or rule.entity_type != "*" or rule.agent_id == "*":
            continue
        cat = (rule.entity_category or "").strip().lower()
        if cat not in MANAGED_NON_SECRET_CATEGORIES:
            continue
        if rule.name.startswith(f"__pgw_ui_agent_{rule.agent_id}__"):
            per_agent.setdefault(rule.agent_id, {})[cat] = rule.action
    overrides: Dict[str, str] = {}
    for aid, cat_map in per_agent.items():
        inferred = _infer_preset_from_actions(cat_map)
        if inferred:
            overrides[aid] = inferred
    return overrides


def _enforce_no_secret_weakening(
    *,
    entity_type: str,
    entity_category: Optional[str],
    action: PolicyAction,
    is_active: bool = True,
) -> None:
    """Block tenant policies from weakening global mandatory secret redaction."""
    norm_etype = entity_type.strip().upper()
    norm_cat = entity_category.strip().lower() if entity_category else None
    targets_secret = (
        norm_cat == EntityCategory.SECRET.value
        or norm_etype in SECRET_ENTITY_TYPES
    )
    if targets_secret:
        if not is_active:
            raise PrivacyPolicyError("Tenant policies cannot deactivate secret protection rules.")
        if ACTION_STRICTNESS[action] < ACTION_STRICTNESS[PolicyAction.REDACT]:
            raise PrivacyPolicyError(
                f"Tenant policies cannot assign '{action.value}' to secret entity/category; "
                "minimum allowed action is REDACT or BLOCK."
            )


def _serialize_policy(row: PrivacyPolicyModel) -> Dict[str, Any]:
    return {
        "id": str(row.id),
        "tenant_id": str(row.tenant_id),
        "name": row.name,
        "description": row.description,
        "entity_type": row.entity_type,
        "entity_category": row.entity_category,
        "sensitivity_level": row.sensitivity_level,
        "source_module": row.source_module,
        "purpose": row.purpose,
        "agent_id": row.agent_id,
        "user_role": row.user_role,
        "action": row.action,
        "priority": row.priority,
        "current_version": row.current_version,
        "min_confidence": row.min_confidence,
        "is_mandatory": bool(row.is_mandatory),
        "is_active": bool(row.is_active),
    }


@router.get("/status")
async def get_privacy_gateway_status(
    auth: Tuple[uuid.UUID, uuid.UUID] = Depends(_require_privacy_admin),
) -> Dict[str, Any]:
    tenant_uuid, _ = auth
    settings = get_settings()
    cfg = PrivacyGatewayConfig.from_app_settings(settings)
    return {
        "tenant_id": str(tenant_uuid),
        "enabled": cfg.enabled,
        "fail_closed": cfg.fail_closed,
        "enforce_secret_redaction": cfg.enforce_secret_redaction,
        "persistent_mappings_enabled": cfg.persistent_mappings_enabled,
        "default_mapping_ttl_seconds": cfg.default_mapping_ttl_seconds,
        "max_mapping_ttl_seconds": cfg.max_mapping_ttl_seconds,
        "default_transform_mode": cfg.default_transform_mode.value,
        "provenance_production_ready": True,
        "mandatory_floor_rules": len(GLOBAL_MANDATORY_FLOOR_RULES),
    }


@router.get("/policies")
async def list_tenant_policies(
    active_only: bool = Query(default=False),
    auth: Tuple[uuid.UUID, uuid.UUID] = Depends(_require_privacy_admin),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    tenant_uuid, _ = auth
    stmt = select(PrivacyPolicyModel).where(PrivacyPolicyModel.tenant_id == tenant_uuid)
    if active_only:
        stmt = stmt.where(PrivacyPolicyModel.is_active.is_(True))
    stmt = stmt.order_by(PrivacyPolicyModel.priority.desc(), PrivacyPolicyModel.id.asc())
    rows = (await db.execute(stmt)).scalars().all()
    return {
        "global_mandatory_floors": [
            {
                "policy_id": r.policy_id,
                "name": r.name,
                "entity_type": r.entity_type,
                "entity_category": r.entity_category,
                "action": r.action.value,
                "is_mandatory": True,
            }
            for r in GLOBAL_MANDATORY_FLOOR_RULES
        ],
        "tenant_policies": [_serialize_policy(r) for r in rows],
    }


@router.post("/policies", status_code=status.HTTP_201_CREATED)
async def create_tenant_policy(
    payload: PolicyCreatePayload,
    request: Request,
    auth: Tuple[uuid.UUID, uuid.UUID] = Depends(_require_privacy_admin),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    tenant_uuid, user_uuid = auth
    try:
        _enforce_no_secret_weakening(
            entity_type=payload.entity_type,
            entity_category=payload.entity_category,
            action=payload.action,
            is_active=payload.is_active,
        )
        repo = PolicyRepository()
        row = await repo.create_policy(
            db,
            tenant_id=tenant_uuid,
            name=payload.name,
            description=payload.description,
            entity_type=payload.entity_type,
            entity_category=payload.entity_category,
            sensitivity_level=payload.sensitivity_level,
            source_module=payload.source_module,
            purpose=payload.purpose,
            agent_id=payload.agent_id,
            user_role=payload.user_role,
            action=payload.action,
            priority=payload.priority,
            min_confidence=payload.min_confidence,
            is_mandatory=False,  # Tenant API cannot create global mandatory overrides
            is_active=payload.is_active,
            conditions_json=payload.conditions_json,
            created_by=user_uuid,
            change_reason=payload.change_reason,
        )
        audit = PrivacyAuditService()
        ctx = PrivacyRequestContext(
            request_id=request.headers.get("X-Request-ID") or f"pgw-admin-{uuid.uuid4().hex}",
            tenant_id=str(tenant_uuid),
            user_id=str(user_uuid),
            session_id="admin-api",
            agent_id="admin-api",
            source_module="privacy_gateway_admin",
            purpose="policy_create",
        )
        await audit.record_event(
            db,
            context=ctx,
            event_type="policy_create",
            outcome="success",
            policy_id=str(row.id),
            policy_version=row.current_version,
            entity_type="ALL" if row.entity_type == "*" else row.entity_type,
            action=row.action,
            details={"reason": "admin_create", "source_module": "privacy_gateway_admin"},
        )
        await db.commit()
        invalidate_tenant_policy_cache(tenant_uuid)
        return {"policy": _serialize_policy(row)}
    except PrivacyPolicyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.patch("/policies/{policy_id}")
async def update_tenant_policy(
    policy_id: uuid.UUID,
    payload: PolicyUpdatePayload,
    request: Request,
    auth: Tuple[uuid.UUID, uuid.UUID] = Depends(_require_privacy_admin),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    tenant_uuid, user_uuid = auth
    try:
        res = await db.execute(
            select(PrivacyPolicyModel).where(
                PrivacyPolicyModel.id == policy_id,
                PrivacyPolicyModel.tenant_id == tenant_uuid,
            )
        )
        existing = res.scalar_one_or_none()
        if existing is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Privacy policy not found.")

        eff_action = payload.action or PolicyAction(existing.action)
        eff_active = existing.is_active if payload.is_active is None else payload.is_active
        _enforce_no_secret_weakening(
            entity_type=existing.entity_type,
            entity_category=existing.entity_category,
            action=eff_action,
            is_active=eff_active,
        )

        repo = PolicyRepository()
        row = await repo.update_policy(
            db,
            tenant_id=tenant_uuid,
            policy_id=policy_id,
            action=payload.action,
            priority=payload.priority,
            min_confidence=payload.min_confidence,
            is_active=payload.is_active,
            changed_by=user_uuid,
            change_reason=payload.change_reason,
        )
        audit = PrivacyAuditService()
        ctx = PrivacyRequestContext(
            request_id=request.headers.get("X-Request-ID") or f"pgw-admin-{uuid.uuid4().hex}",
            tenant_id=str(tenant_uuid),
            user_id=str(user_uuid),
            session_id="admin-api",
            agent_id="admin-api",
            source_module="privacy_gateway_admin",
            purpose="policy_update",
        )
        await audit.record_event(
            db,
            context=ctx,
            event_type="policy_update",
            outcome="success",
            policy_id=str(row.id),
            policy_version=row.current_version,
            entity_type="ALL" if row.entity_type == "*" else row.entity_type,
            action=row.action,
            details={"reason": "admin_update", "source_module": "privacy_gateway_admin"},
        )
        await db.commit()
        invalidate_tenant_policy_cache(tenant_uuid)
        return {"policy": _serialize_policy(row)}
    except PrivacyPolicyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/policies/evaluate-preview")
async def preview_policy_decision(
    payload: PolicyEvaluationPreviewPayload,
    auth: Tuple[uuid.UUID, uuid.UUID] = Depends(_require_privacy_admin),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Dry-run deterministic policy evaluation over entity metadata (never touches plaintext)."""
    tenant_uuid, user_uuid = auth
    repo = PolicyRepository()
    tenant_rules = await repo.get_active_policies(db, tenant_id=tenant_uuid)
    engine = PolicyEngine()

    norm_type = payload.entity_type.strip().upper()
    is_secret = (
        payload.category == EntityCategory.SECRET
        or norm_type in SECRET_ENTITY_TYPES
    )
    synthetic_det = EntityDetection(
        entity_type=norm_type,
        category=EntityCategory.SECRET if is_secret else payload.category,
        sensitivity=payload.sensitivity,
        is_secret=is_secret,
        start=0,
        end=8,
        confidence=payload.confidence,
        source="preview",
    )
    eval_ctx = PrivacyRequestContext(
        request_id=f"preview-{uuid.uuid4().hex[:12]}",
        tenant_id=str(tenant_uuid),
        user_id=str(user_uuid),
        session_id="preview",
        source_module=payload.source_module,
        purpose=payload.purpose,
        agent_id=payload.agent_id,
        user_role=payload.user_role,
    )
    result = engine.evaluate(
        detections=[synthetic_det],
        context=eval_ctx,
        tenant_rules=tenant_rules,
    )
    dec = result.decisions[0]
    return {
        "action": dec.action.value,
        "reason": dec.reason,
        "mandatory_floor_applied": dec.mandatory_floor_applied,
        "matched_policy_id": dec.winning_policy_id,
        "matched_policy_version": dec.winning_policy_version,
        "is_blocked": result.blocked,
        "requires_approval": result.approval_required,
    }


@router.post("/recognizers/validate")
async def validate_custom_recognizer(
    payload: CustomRecognizerValidatePayload,
    auth: Tuple[uuid.UUID, uuid.UUID] = Depends(_require_privacy_admin),
) -> Dict[str, Any]:
    """Validate custom regex recognizer syntax & ReDoS safety without storing or running over PII."""
    _ = auth
    try:
        defn = CustomEntityDefinition(
            entity_type=payload.entity_type,
            patterns=[payload.pattern],
            category=payload.category,
            sensitivity=payload.sensitivity,
            is_secret=payload.is_secret,
        )
        CustomDetector([defn])
        return {
            "valid": True,
            "name": payload.name,
            "entity_type": defn.entity_type,
            "category": defn.category.value,
            "is_secret": defn.is_secret,
        }
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid custom recognizer definition: {exc}",
        ) from exc


@router.get("/audit-events")
async def list_privacy_audit_events(
    request_id: Optional[str] = Query(default=None),
    event_type: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    auth: Tuple[uuid.UUID, uuid.UUID] = Depends(_require_privacy_admin),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    tenant_uuid, _ = auth
    audit = PrivacyAuditService()
    rows = await audit.list_events(
        db,
        tenant_id=tenant_uuid,
        request_id=request_id,
        event_type=event_type,
        limit=limit,
    )
    return {
        "events": [
            {
                "id": str(r.id),
                "tenant_id": str(r.tenant_id),
                "request_id": r.request_id,
                "event_type": r.event_type,
                "outcome": r.outcome,
                "policy_id": str(r.policy_id) if r.policy_id else None,
                "policy_version": r.policy_version,
                "entity_category": r.entity_category,
                "entity_type": r.entity_type,
                "action": r.action,
                "details": r.details_json or {},
                "occurred_at": r.occurred_at.isoformat() if isinstance(r.occurred_at, datetime) else str(r.occurred_at),
            }
            for r in rows
        ]
    }


@router.post("/mappings/cleanup-expired")
async def cleanup_expired_tenant_mappings(
    batch_size: int = Query(default=500, ge=1, le=10000),
    auth: Tuple[uuid.UUID, uuid.UUID] = Depends(_require_privacy_admin),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    tenant_uuid, _ = auth
    settings = get_settings()
    cfg = PrivacyGatewayConfig.from_settings(settings)
    repo = PersistentMappingRepository(config=cfg)
    counts = await repo.cleanup_expired_mappings(db, tenant_id=tenant_uuid, batch_size=batch_size)
    await db.commit()
    return {"tenant_id": str(tenant_uuid), **counts}


@router.get("/effective-status")
async def get_effective_privacy_status(
    agent_id: Optional[str] = Query(default=None, max_length=64),
    auth: Tuple[uuid.UUID, uuid.UUID, bool] = Depends(_require_authenticated_tenant_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Read-only effective PII masking & secret-redaction status for any authenticated tenant user."""
    tenant_uuid, _, is_admin = auth
    clean_agent = await _validate_optional_agent_in_tenant(db, tenant_uuid=tenant_uuid, agent_id=agent_id)
    repo = PolicyRepository()
    rules = await repo.get_active_policies(db, tenant_id=tenant_uuid)
    set_cached_tenant_policies(str(tenant_uuid), rules)
    summary = derive_simple_preset_summary(rules, agent_id=clean_agent)
    cfg = PrivacyGatewayConfig.from_app_settings(get_settings())
    return {
        "tenant_id": str(tenant_uuid),
        "is_admin": is_admin,
        "gateway_enabled": cfg.enabled,
        "persistent_mappings_enabled": cfg.persistent_mappings_enabled,
        **summary,
    }


@router.get("/simple-config")
async def get_simple_privacy_config(
    agent_id: Optional[str] = Query(default=None, max_length=64),
    auth: Tuple[uuid.UUID, uuid.UUID] = Depends(_require_privacy_admin),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Admin view returning simple ON/OFF & preset configuration for the tenant and agents."""
    tenant_uuid, _ = auth
    clean_agent = await _validate_optional_agent_in_tenant(db, tenant_uuid=tenant_uuid, agent_id=agent_id)
    repo = PolicyRepository()
    rules = await repo.get_active_policies(db, tenant_id=tenant_uuid)
    set_cached_tenant_policies(str(tenant_uuid), rules)
    summary = derive_simple_preset_summary(rules, agent_id=clean_agent)
    cfg = PrivacyGatewayConfig.from_app_settings(get_settings())
    return {
        "tenant_id": str(tenant_uuid),
        "gateway_enabled": cfg.enabled,
        "fail_closed": cfg.fail_closed,
        "persistent_mappings_enabled": cfg.persistent_mappings_enabled,
        "audit_enabled": cfg.audit_enabled,
        "default_mapping_ttl_seconds": cfg.default_mapping_ttl_seconds,
        "max_mapping_ttl_seconds": cfg.max_mapping_ttl_seconds,
        "mandatory_floor_rules": len(GLOBAL_MANDATORY_FLOOR_RULES),
        "agent_overrides": _collect_agent_overrides(rules),
        **summary,
    }


@router.put("/simple-config")
async def update_simple_privacy_config(
    payload: SimplePrivacyConfigPayload,
    auth: Tuple[uuid.UUID, uuid.UUID] = Depends(_require_privacy_admin),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Update workspace-wide or per-bot PII masking preset while preserving secret redaction."""
    tenant_uuid, user_uuid = auth
    clean_agent: Optional[str] = None
    if payload.scope == "agent":
        clean_agent = await _validate_optional_agent_in_tenant(
            db, tenant_uuid=tenant_uuid, agent_id=payload.agent_id
        )
        if clean_agent is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="agent_id is required when scope='agent'.",
            )
    try:
        summary, active_rules = await apply_simple_preset(
            db,
            tenant_id=tenant_uuid,
            user_id=user_uuid,
            scope=payload.scope,
            preset=payload.preset,
            agent_id=clean_agent,
            change_reason=payload.change_reason,
        )
        await db.commit()
        set_cached_tenant_policies(str(tenant_uuid), active_rules)
        cfg = PrivacyGatewayConfig.from_app_settings(get_settings())
        return {
            "tenant_id": str(tenant_uuid),
            "gateway_enabled": cfg.enabled,
            "persistent_mappings_enabled": cfg.persistent_mappings_enabled,
            "agent_overrides": _collect_agent_overrides(active_rules),
            **summary,
        }
    except PrivacyPolicyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/dry-run-preview")
async def dry_run_mask_preview(
    payload: DryRunMaskPreviewPayload,
    auth: Tuple[uuid.UUID, uuid.UUID] = Depends(_require_privacy_admin),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Run local-only Privacy Gateway sanitization on sample text using active tenant/agent rules."""
    tenant_uuid, user_uuid = auth
    clean_agent = await _validate_optional_agent_in_tenant(
        db, tenant_uuid=tenant_uuid, agent_id=payload.agent_id
    )
    repo = PolicyRepository()
    rules = await repo.get_active_policies(db, tenant_id=tenant_uuid)
    set_cached_tenant_policies(str(tenant_uuid), rules)
    summary = derive_simple_preset_summary(rules, agent_id=clean_agent)

    gw = _get_preview_privacy_gateway()
    preview_ctx = PrivacyRequestContext(
        request_id=f"dryrun-{uuid.uuid4().hex[:12]}",
        tenant_id=str(tenant_uuid),
        user_id=str(user_uuid),
        session_id="admin-dry-run",
        agent_id=clean_agent or "tenant-default",
        source_module=payload.source_module.strip() or "admin_preview",
        purpose="admin_dry_run_preview",
    )
    scope = None
    try:
        san, scope = await gw.sanitize_async(
            payload.sample_text,
            context=preview_ctx,
            policy_rules=rules,
            allow_ephemeral_only=True,
        )
        tx_by_span = {
            (tx.original_start, tx.original_end, tx.entity_type): tx
            for tx in san.transformations
        }
        det_items = []
        for d in san.detections:
            tx = tx_by_span.get((d.start, d.end, d.entity_type))
            if tx is not None:
                action = "redact" if tx.mode.value == "redact" else "mask"
                replacement = tx.replacement
            else:
                action = "allow"
                replacement = None
            det_items.append(
                {
                    "entity_type": d.entity_type,
                    "category": d.category.value,
                    "sensitivity": d.sensitivity.value,
                    "is_secret": d.is_secret,
                    "confidence": round(float(d.confidence), 3),
                    "start": d.start,
                    "end": d.end,
                    "action": action,
                    "replacement": replacement,
                }
            )
        return {
            "effective_preset": summary["effective_preset"],
            "pii_masking_enabled": summary["pii_masking_enabled"],
            "mandatory_secret_redaction": True,
            "sanitized_text": san.sanitized_text,
            "blocked": False,
            "approval_required": False,
            "has_secrets": san.has_secrets,
            "detection_count": len(san.detections),
            "masked_count": san.masked_count,
            "redacted_count": san.redacted_count,
            "policy_action_counts": dict(san.policy_action_counts),
            "detections": det_items,
        }
    except PrivacyBlockedError as exc:
        return {
            "effective_preset": summary["effective_preset"],
            "pii_masking_enabled": summary["pii_masking_enabled"],
            "mandatory_secret_redaction": True,
            "sanitized_text": "",
            "blocked": True,
            "approval_required": False,
            "block_reason": str(exc),
            "has_secrets": False,
            "detection_count": 0,
            "masked_count": 0,
            "redacted_count": 0,
            "policy_action_counts": {"block": 1},
            "detections": [],
        }
    except PrivacyApprovalRequiredError as exc:
        return {
            "effective_preset": summary["effective_preset"],
            "pii_masking_enabled": summary["pii_masking_enabled"],
            "mandatory_secret_redaction": True,
            "sanitized_text": "",
            "blocked": False,
            "approval_required": True,
            "block_reason": str(exc),
            "has_secrets": False,
            "detection_count": 0,
            "masked_count": 0,
            "redacted_count": 0,
            "policy_action_counts": {"require_approval": 1},
            "detections": [],
        }
    finally:
        if scope is not None:
            scope.clear()
