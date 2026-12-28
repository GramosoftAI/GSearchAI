"""Phase 6 Tenant-Isolated Admin & Configuration API for the LLM Privacy Gateway."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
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
from .exceptions import PrivacyPolicyError
from .mapping.repository import PersistentMappingRepository, PolicyRepository
from .models import PrivacyPolicyModel
from .policy.engine import GLOBAL_MANDATORY_FLOOR_RULES, PolicyEngine
from .policy.schemas import ACTION_STRICTNESS, PolicyAction, PolicyRule
from .schemas import (
    CustomEntityDefinition,
    EntityCategory,
    EntityDetection,
    PrivacyRequestContext,
    SECRET_ENTITY_TYPES,
    SensitivityLevel,
)

router = APIRouter(prefix="/api/v1/privacy-gateway", tags=["Privacy Gateway"])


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


async def _require_privacy_admin(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Tuple[uuid.UUID, uuid.UUID]:
    """Verify tenant context and admin RBAC before granting Privacy Gateway config access."""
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
    if not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Privacy Gateway configuration requires admin privileges.",
        )

    try:
        bind = db.get_bind()
        if getattr(getattr(bind, "dialect", None), "name", "") == "postgresql":
            await db.execute(
                text("SELECT set_config('app.current_tenant', :tid, true)"),
                {"tid": str(tenant_uuid)},
            )
    except Exception:
        pass

    return tenant_uuid, user_uuid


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
            entity_type=row.entity_type,
            action=row.action,
            details={"reason": "admin_create", "source_module": "privacy_gateway_admin"},
        )
        await db.commit()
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
            entity_type=row.entity_type,
            action=row.action,
            details={"reason": "admin_update", "source_module": "privacy_gateway_admin"},
        )
        await db.commit()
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
