"""Tenant-isolated, plaintext-free Privacy Gateway Audit Service (Phase 2)."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import PrivacyAuditEventModel
from .schemas import PrivacyRequestContext

logger = logging.getLogger(__name__)

# Keys explicitly stripped at every nesting level so raw PII/secrets/keys can NEVER enter audit JSONB.
_FORBIDDEN_AUDIT_KEYS = frozenset(
    {
        "original_value",
        "plaintext",
        "plaintext_value",
        "secret",
        "secret_value",
        "raw_text",
        "prompt",
        "response",
        "decrypted",
        "decrypted_value",
        "ciphertext",
        "ciphertext_b64",
        "wrapped_dek",
        "dek",
        "kek",
        "master_key",
        "key_material",
        "password",
        "api_key",
        "token",
        "jwt",
    }
)


def sanitize_audit_details(details: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Recursively remove forbidden sensitive keys and truncate non-scalar surprises."""
    if not details:
        return {}
    clean: Dict[str, Any] = {}
    for k, v in details.items():
        key_str = str(k)
        if key_str.lower() in _FORBIDDEN_AUDIT_KEYS:
            continue
        if isinstance(v, dict):
            clean[key_str] = sanitize_audit_details(v)
        elif isinstance(v, (list, tuple)):
            clean[key_str] = [
                sanitize_audit_details(item) if isinstance(item, dict) else str(item)[:128]
                for item in v[:50]
            ]
        elif isinstance(v, (int, float, bool)) or v is None:
            clean[key_str] = v
        else:
            clean[key_str] = str(v)[:256]
    return clean


def _parse_optional_uuid(val: Optional[object]) -> Optional[uuid.UUID]:
    if val is None:
        return None
    if isinstance(val, uuid.UUID):
        return val
    try:
        return uuid.UUID(str(val))
    except (ValueError, TypeError):
        return None


class PrivacyAuditService:
    """Append-only audit event writer strictly scoped by tenant_id (never updates/deletes)."""

    async def record_event(
        self,
        db: AsyncSession,
        *,
        context: PrivacyRequestContext,
        event_type: str,
        outcome: str,
        policy_id: Optional[str] = None,
        policy_version: Optional[int] = None,
        entity_category: Optional[str] = None,
        entity_type: Optional[str] = None,
        action: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> PrivacyAuditEventModel:
        """Persist a single sanitized privacy audit record within the caller's tenant."""
        if not context.tenant_id:
            raise ValueError("tenant_id is required to write privacy_audit_events.")

        tenant_uuid = _parse_optional_uuid(context.tenant_id)
        if tenant_uuid is None:
            raise ValueError("tenant_id must be a valid UUID for privacy audit persistence.")

        event = PrivacyAuditEventModel(
            tenant_id=tenant_uuid,
            user_id=str(context.user_id) if context.user_id is not None else None,
            session_id=str(context.session_id) if context.session_id is not None else None,
            agent_id=str(context.agent_id) if context.agent_id is not None else None,
            request_id=str(context.request_id),
            event_type=str(event_type)[:48],
            policy_id=_parse_optional_uuid(policy_id),
            policy_version=policy_version,
            entity_category=entity_category[:32] if entity_category else None,
            entity_type=entity_type[:64] if entity_type else None,
            action=action[:32] if action else None,
            outcome=str(outcome)[:32],
            details_json=sanitize_audit_details(details),
            occurred_at=datetime.now(timezone.utc),
        )
        db.add(event)
        await db.flush()
        return event

    async def list_events(
        self,
        db: AsyncSession,
        *,
        tenant_id: object,
        request_id: Optional[str] = None,
        event_type: Optional[str] = None,
        limit: int = 100,
    ) -> List[PrivacyAuditEventModel]:
        """Read-only tenant-scoped audit history query."""
        tenant_uuid = _parse_optional_uuid(tenant_id)
        if tenant_uuid is None:
            raise ValueError("tenant_id must be a valid UUID.")
        stmt = select(PrivacyAuditEventModel).where(PrivacyAuditEventModel.tenant_id == tenant_uuid)
        if request_id is not None:
            stmt = stmt.where(PrivacyAuditEventModel.request_id == str(request_id))
        if event_type is not None:
            stmt = stmt.where(PrivacyAuditEventModel.event_type == str(event_type))
        stmt = stmt.order_by(PrivacyAuditEventModel.occurred_at.desc()).limit(max(1, min(limit, 1000)))
        result = await db.execute(stmt)
        return list(result.scalars().all())
