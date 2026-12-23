"""Tenant-isolated, strict-allowlist, append-only Privacy Gateway Audit Service (Phase 2)."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
from typing import Any, Dict, FrozenSet, List, Optional
import uuid

from sqlalchemy import Engine, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from .exceptions import PrivacyAuditError
from .models import PrivacyAuditEventModel
from .schemas import PrivacyRequestContext

logger = logging.getLogger(__name__)

# Strict safe token formats: NO spaces, quotes, emails, PAN/Aadhaar prose, or free-form strings.
_SAFE_CODE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_SAFE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
_SAFE_MAP_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")

# Explicitly allowlisted `details_json` schema: unknown fields or free-text values FAIL CLOSED.
_INT_FIELDS: FrozenSet[str] = frozenset(
    {
        "entry_count",
        "mandatory_floors",
        "restored_count",
        "unauthorized_count",
        "skipped_count",
        "deleted_entries",
        "deleted_sessions",
        "rotated_sessions",
    }
)
_BOOL_FIELDS: FrozenSet[str] = frozenset(
    {
        "has_secrets",
        "admin_override",
        "quarantined",
    }
)
_CODE_FIELDS: FrozenSet[str] = frozenset(
    {
        "reason",
        "required_role",
        "source_module",
        "purpose",
        "key_id",
        "previous_key_id",
        "new_key_id",
        "provider_id",
        "model_id",
        "receipt_id",
    }
)
_UUID_FIELDS: FrozenSet[str] = frozenset({"persistent_session_id"})
_COUNT_MAP_FIELDS: FrozenSet[str] = frozenset({"action_counts", "entity_counts"})

ALLOWED_AUDIT_DETAIL_FIELDS: FrozenSet[str] = (
    _INT_FIELDS | _BOOL_FIELDS | _CODE_FIELDS | _UUID_FIELDS | _COUNT_MAP_FIELDS
)


def _validate_safe_token(value: Optional[str], field_name: str) -> Optional[str]:
    if value is None:
        return None
    pattern = _SAFE_MODEL_ID_RE if field_name == "model_id" else _SAFE_CODE_TOKEN_RE
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise PrivacyAuditError(
            f"Audit field '{field_name}' must be a compact code token without free text."
        )
    return value


def sanitize_audit_details(details: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Validate audit metadata against a strict allowlist; reject unknown keys or free text."""
    if details is None:
        return {}
    if not isinstance(details, dict):
        raise PrivacyAuditError("Audit details payload must be a dictionary.")

    clean: Dict[str, Any] = {}
    for key, val in details.items():
        if not isinstance(key, str) or key not in ALLOWED_AUDIT_DETAIL_FIELDS:
            raise PrivacyAuditError(
                f"Disallowed audit metadata field '{key}': only allowlisted structured fields permitted."
            )

        if key in _INT_FIELDS:
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise PrivacyAuditError(f"Audit count field '{key}' must be a non-negative integer.")
            clean[key] = int(val)
        elif key in _BOOL_FIELDS:
            if not isinstance(val, bool):
                raise PrivacyAuditError(f"Audit boolean field '{key}' must be a boolean.")
            clean[key] = val
        elif key in _CODE_FIELDS:
            if val is not None:
                clean[key] = _validate_safe_token(val, key)
        elif key in _UUID_FIELDS:
            if val is not None:
                try:
                    clean[key] = str(uuid.UUID(str(val)))
                except (ValueError, TypeError) as exc:
                    raise PrivacyAuditError(f"Audit field '{key}' must be a valid UUID.") from exc
        elif key in _COUNT_MAP_FIELDS:
            if not isinstance(val, dict):
                raise PrivacyAuditError(f"Audit field '{key}' must be a mapping of code -> int.")
            validated_map: Dict[str, int] = {}
            for sub_k, sub_v in val.items():
                if not isinstance(sub_k, str) or not _SAFE_MAP_KEY_RE.fullmatch(sub_k):
                    raise PrivacyAuditError(f"Disallowed sub-key inside audit map '{key}'.")
                if isinstance(sub_v, bool) or not isinstance(sub_v, int) or sub_v < 0:
                    raise PrivacyAuditError(f"Audit map '{key}' values must be non-negative ints.")
                validated_map[sub_k] = int(sub_v)
            clean[key] = validated_map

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
    """Append-only audit event writer strictly scoped by tenant_id (DB-enforced immutable)."""

    @staticmethod
    def _build_event(
        *,
        tenant_uuid: uuid.UUID,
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
        safe_event_type = _validate_safe_token(event_type, "event_type")
        safe_outcome = _validate_safe_token(outcome, "outcome")
        safe_category = _validate_safe_token(entity_category, "entity_category")
        safe_entity_type = _validate_safe_token(entity_type, "entity_type")
        safe_action = _validate_safe_token(action, "action")
        safe_details = sanitize_audit_details(details)

        return PrivacyAuditEventModel(
            id=uuid.uuid4(),
            tenant_id=tenant_uuid,
            user_id=_validate_safe_token(
                str(context.user_id) if context.user_id is not None else None, "user_id"
            ),
            session_id=_validate_safe_token(
                str(context.session_id) if context.session_id is not None else None, "session_id"
            ),
            agent_id=_validate_safe_token(
                str(context.agent_id) if context.agent_id is not None else None, "agent_id"
            ),
            request_id=str(context.request_id)[:128],
            event_type=safe_event_type,
            policy_id=_parse_optional_uuid(policy_id),
            policy_version=policy_version,
            entity_category=safe_category[:32] if safe_category else None,
            entity_type=safe_entity_type[:64] if safe_entity_type else None,
            action=safe_action[:32] if safe_action else None,
            outcome=safe_outcome,
            details_json=safe_details,
            occurred_at=datetime.now(timezone.utc),
        )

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
        """Persist a validated audit record inside the active transaction."""
        tenant_uuid = _parse_optional_uuid(context.tenant_id)
        if tenant_uuid is None:
            raise ValueError("Valid UUID tenant_id is required to write privacy_audit_events.")

        event = self._build_event(
            tenant_uuid=tenant_uuid,
            context=context,
            event_type=event_type,
            outcome=outcome,
            policy_id=policy_id,
            policy_version=policy_version,
            entity_category=entity_category,
            entity_type=entity_type,
            action=action,
            details=details,
        )
        db.add(event)
        await db.flush()
        return event

    async def record_isolated_event(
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
    ) -> Optional[PrivacyAuditEventModel]:
        """Persist critical denied/blocked audit records in an independent committed transaction.

        Ensures denied-operation audit records survive caller session rollback when exceptions
        such as `PrivacyBlockedError` or `PrivacyRestorationError` propagate out of `get_db()`.
        """
        get_bind = getattr(db, "get_bind", None)
        if get_bind is None or not callable(get_bind):
            return None

        try:
            bind = get_bind()
        except Exception:
            return None
        if bind is None:
            return None

        # Respect the authenticated RLS app.current_tenant bound to `db` so untrusted
        # context overrides cannot write under another tenant's identity.
        effective_tid = _parse_optional_uuid(context.tenant_id)
        dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
        if dialect_name == "postgresql":
            try:
                cur_res = await db.execute(
                    text("SELECT NULLIF(current_setting('app.current_tenant', true), '')")
                )
                cur_tid = _parse_optional_uuid(cur_res.scalar_one_or_none())
                if cur_tid is not None:
                    effective_tid = cur_tid
            except Exception:
                pass

        if effective_tid is None:
            return None

        event = self._build_event(
            tenant_uuid=effective_tid,
            context=context,
            event_type=event_type,
            outcome=outcome,
            policy_id=policy_id,
            policy_version=policy_version,
            entity_category=entity_category,
            entity_type=entity_type,
            action=action,
            details=details,
        )

        # Open independent connection/transaction bound to the same engine so commit survives rollback.
        # Note: `AsyncSession.get_bind()` returns the underlying sync `Engine`; prefer `db.bind`
        # (AsyncEngine / AsyncConnection) and fall back to wrapping sync `Engine` in `AsyncEngine`.
        async_bind = getattr(db, "bind", None)
        target_engine: Optional[AsyncEngine] = None
        if isinstance(async_bind, AsyncEngine):
            target_engine = async_bind
        elif isinstance(getattr(async_bind, "engine", None), AsyncEngine):
            target_engine = async_bind.engine
        elif isinstance(bind, Engine):
            target_engine = AsyncEngine(bind)

        if target_engine is not None:
            async with AsyncSession(target_engine, expire_on_commit=False) as iso_session:
                async with iso_session.begin():
                    if dialect_name == "postgresql":
                        await iso_session.execute(
                            text("SELECT set_config('app.current_tenant', :tid, true)"),
                            {"tid": str(effective_tid)},
                        )
                    iso_session.add(event)
                return event

        # Fallback for AsyncConnection bind: use isolated nested savepoint if direct engine unavailable
        try:
            async with db.begin_nested():
                db.add(event)
                await db.flush()
            return event
        except Exception:
            logger.warning("Isolated audit savepoint fallback could not commit independent transaction.")
            return None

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
