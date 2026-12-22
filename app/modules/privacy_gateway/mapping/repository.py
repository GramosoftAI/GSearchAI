"""Async PostgreSQL repositories for Versioned Privacy Policies & Encrypted Mappings.

Security & Concurrency Guarantees:
- All queries enforce explicit `tenant_id` filtering on top of PostgreSQL RLS.
- Never persists secrets (`entity_category == 'secret'` or `entity_type in SECRET_ENTITY_TYPES`).
- Uses nested savepoints (`begin_nested`) for race-safe concurrent session/entry creation.
- Plaintext sensitive values NEVER touch DB rows or logs; encrypted via `EnvelopeCryptoService`.
- Supports bounded batch cleanup of expired mappings and zero-downtime KEK rotation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple
import uuid

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import PrivacyGatewayConfig
from ..crypto import EnvelopeCryptoService
from ..exceptions import PrivacyCryptoError, PrivacyMappingError, PrivacyPolicyError
from ..models import (
    PrivacyMappingEntryModel,
    PrivacyMappingSessionModel,
    PrivacyPolicyModel,
    PrivacyPolicyVersionModel,
)
from ..policy.schemas import ACTION_STRICTNESS, PolicyAction, PolicyRule, PolicyScope
from ..schemas import (
    EntityCategory,
    PrivacyRequestContext,
    RestorationPolicy,
    SECRET_ENTITY_TYPES,
    SensitivityLevel,
)

logger = logging.getLogger(__name__)


def _parse_tenant_uuid(tenant_id: object) -> uuid.UUID:
    try:
        uid = tenant_id if isinstance(tenant_id, uuid.UUID) else uuid.UUID(str(tenant_id))
        return uid
    except (ValueError, TypeError) as exc:
        raise PrivacyMappingError("A valid UUID tenant_id is required for persistent operations.") from exc


def _parse_optional_uuid(val: Optional[object]) -> Optional[uuid.UUID]:
    if val is None:
        return None
    if isinstance(val, uuid.UUID):
        return val
    try:
        return uuid.UUID(str(val))
    except (ValueError, TypeError) as exc:
        raise PrivacyMappingError("Invalid UUID identifier supplied.") from exc


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class PersistentMappingInput:
    """Typed payload handed by PrivacyGateway/PlaceholderMasker for durable encryption."""

    placeholder: str
    original_value: str
    normalized_lookup_key: str
    entity_type: str
    category: EntityCategory
    sensitivity: SensitivityLevel
    occurrence_count: int = 1


class PolicyRepository:
    """Tenant-scoped CRUD & immutable version history repository for privacy policies."""

    async def create_policy(
        self,
        db: AsyncSession,
        *,
        tenant_id: object,
        name: str,
        entity_type: str = "*",
        entity_category: Optional[str] = None,
        sensitivity_level: Optional[str] = None,
        source_module: str = "*",
        purpose: str = "*",
        agent_id: str = "*",
        user_role: str = "*",
        action: PolicyAction,
        priority: int = 100,
        min_confidence: Optional[float] = None,
        is_mandatory: bool = False,
        is_active: bool = True,
        conditions_json: Optional[Dict[str, Any]] = None,
        created_by: Optional[object] = None,
        description: Optional[str] = None,
        change_reason: str = "initial_create",
    ) -> PrivacyPolicyModel:
        tenant_uuid = _parse_tenant_uuid(tenant_id)
        if not isinstance(action, PolicyAction):
            try:
                action = PolicyAction(str(action))
            except ValueError as exc:
                raise PrivacyPolicyError(f"Unsupported policy action '{action}'.") from exc
        if priority < 0 or priority > 100000:
            raise PrivacyPolicyError("Policy priority must be between 0 and 100000.")
        if min_confidence is not None and not (0.0 <= min_confidence <= 1.0):
            raise PrivacyPolicyError("Policy min_confidence must be between 0.0 and 1.0.")

        policy_id = uuid.uuid4()
        norm_etype = "*" if entity_type.strip() == "*" else entity_type.strip().upper()
        creator_uuid = _parse_optional_uuid(created_by)
        snapshot = {
            "name": name,
            "entity_type": norm_etype,
            "entity_category": entity_category,
            "sensitivity_level": sensitivity_level,
            "source_module": source_module,
            "purpose": purpose,
            "agent_id": agent_id,
            "user_role": user_role,
            "action": action.value,
            "priority": priority,
            "min_confidence": min_confidence,
            "is_mandatory": bool(is_mandatory),
            "is_active": bool(is_active),
            "conditions_json": dict(conditions_json or {}),
        }

        policy = PrivacyPolicyModel(
            id=policy_id,
            tenant_id=tenant_uuid,
            name=name,
            description=description,
            entity_type=norm_etype,
            entity_category=entity_category,
            sensitivity_level=sensitivity_level,
            source_module=source_module,
            purpose=purpose,
            agent_id=agent_id,
            user_role=user_role,
            action=action.value,
            priority=priority,
            min_confidence=min_confidence,
            current_version=1,
            is_mandatory=bool(is_mandatory),
            is_active=bool(is_active),
            conditions_json=dict(conditions_json or {}),
            created_by=creator_uuid,
        )
        ver = PrivacyPolicyVersionModel(
            id=uuid.uuid4(),
            tenant_id=tenant_uuid,
            policy_id=policy_id,
            version=1,
            action=action.value,
            priority=priority,
            min_confidence=min_confidence,
            is_mandatory=bool(is_mandatory),
            is_active=bool(is_active),
            rule_snapshot=snapshot,
            changed_by=creator_uuid,
            change_reason=change_reason,
        )
        db.add(policy)
        db.add(ver)
        await db.flush()
        return policy

    async def update_policy(
        self,
        db: AsyncSession,
        *,
        tenant_id: object,
        policy_id: object,
        action: Optional[PolicyAction] = None,
        priority: Optional[int] = None,
        min_confidence: Optional[float] = None,
        is_active: Optional[bool] = None,
        is_mandatory: Optional[bool] = None,
        changed_by: Optional[object] = None,
        change_reason: str = "policy_update",
    ) -> PrivacyPolicyModel:
        tenant_uuid = _parse_tenant_uuid(tenant_id)
        pid = _parse_optional_uuid(policy_id)
        if pid is None:
            raise PrivacyPolicyError("policy_id is required.")

        res = await db.execute(
            select(PrivacyPolicyModel).where(
                PrivacyPolicyModel.id == pid,
                PrivacyPolicyModel.tenant_id == tenant_uuid,
            )
        )
        policy = res.scalar_one_or_none()
        if policy is None:
            raise PrivacyPolicyError("Privacy policy not found in tenant.")

        if action is not None:
            policy.action = (action if isinstance(action, PolicyAction) else PolicyAction(str(action))).value
        if priority is not None:
            if priority < 0 or priority > 100000:
                raise PrivacyPolicyError("Policy priority must be between 0 and 100000.")
            policy.priority = priority
        if min_confidence is not None:
            if not (0.0 <= min_confidence <= 1.0):
                raise PrivacyPolicyError("Policy min_confidence must be between 0.0 and 1.0.")
            policy.min_confidence = min_confidence
        if is_active is not None:
            policy.is_active = bool(is_active)
        if is_mandatory is not None:
            policy.is_mandatory = bool(is_mandatory)

        new_version = int(policy.current_version) + 1
        policy.current_version = new_version
        snapshot = {
            "name": policy.name,
            "entity_type": policy.entity_type,
            "entity_category": policy.entity_category,
            "sensitivity_level": policy.sensitivity_level,
            "source_module": policy.source_module,
            "purpose": policy.purpose,
            "agent_id": policy.agent_id,
            "user_role": policy.user_role,
            "action": policy.action,
            "priority": policy.priority,
            "min_confidence": policy.min_confidence,
            "is_mandatory": policy.is_mandatory,
            "is_active": policy.is_active,
            "conditions_json": dict(policy.conditions_json or {}),
        }
        ver = PrivacyPolicyVersionModel(
            id=uuid.uuid4(),
            tenant_id=tenant_uuid,
            policy_id=policy.id,
            version=new_version,
            action=policy.action,
            priority=policy.priority,
            min_confidence=policy.min_confidence,
            is_mandatory=policy.is_mandatory,
            is_active=policy.is_active,
            rule_snapshot=snapshot,
            changed_by=_parse_optional_uuid(changed_by),
            change_reason=change_reason,
        )
        db.add(ver)
        await db.flush()
        return policy

    async def get_active_policies(
        self,
        db: AsyncSession,
        *,
        tenant_id: object,
    ) -> List[PolicyRule]:
        """Single indexed query returning deterministic `PolicyRule` contracts for a tenant."""
        tenant_uuid = _parse_tenant_uuid(tenant_id)
        stmt = (
            select(PrivacyPolicyModel)
            .where(
                PrivacyPolicyModel.tenant_id == tenant_uuid,
                PrivacyPolicyModel.is_active.is_(True),
            )
            .order_by(PrivacyPolicyModel.priority.desc(), PrivacyPolicyModel.id.asc())
        )
        result = await db.execute(stmt)
        rows = result.scalars().all()
        rules: List[PolicyRule] = []
        for row in rows:
            try:
                act = PolicyAction(row.action)
                if act not in ACTION_STRICTNESS:
                    raise PrivacyPolicyError("Unsupported persisted policy action.")
                conds = row.conditions_json if isinstance(row.conditions_json, dict) else {}
                rules.append(
                    PolicyRule(
                        policy_id=str(row.id),
                        name=row.name,
                        version=row.current_version,
                        tenant_id=str(row.tenant_id),
                        scope=PolicyScope.TENANT,
                        is_mandatory=False,  # Tenant policies cannot grant themselves global mandatory authority
                        is_active=bool(row.is_active),
                        priority=int(row.priority),
                        entity_type=row.entity_type,
                        entity_category=row.entity_category,
                        sensitivity_level=row.sensitivity_level,
                        source_module=row.source_module,
                        purpose=row.purpose,
                        agent_id=row.agent_id,
                        user_role=row.user_role,
                        min_confidence=float(row.min_confidence or 0.0),
                        action=act,
                        token_scope=conds.get("token_scope"),
                        required_approval_role=conds.get("required_approval_role"),
                    )
                )
            except PrivacyPolicyError:
                raise
            except Exception as exc:
                raise PrivacyPolicyError(
                    f"Corrupted privacy policy row '{row.id}' encountered; failing closed."
                ) from exc
        return rules

    async def list_policy_versions(
        self,
        db: AsyncSession,
        *,
        tenant_id: object,
        policy_id: object,
    ) -> List[PrivacyPolicyVersionModel]:
        tenant_uuid = _parse_tenant_uuid(tenant_id)
        pid = _parse_optional_uuid(policy_id)
        stmt = (
            select(PrivacyPolicyVersionModel)
            .where(
                PrivacyPolicyVersionModel.tenant_id == tenant_uuid,
                PrivacyPolicyVersionModel.policy_id == pid,
            )
            .order_by(PrivacyPolicyVersionModel.version.asc())
        )
        res = await db.execute(stmt)
        return list(res.scalars().all())


class PersistentMappingRepository:
    """Async repository storing envelope-encrypted reversible PII mappings cleanly & safely."""

    def __init__(
        self,
        config: PrivacyGatewayConfig,
        crypto: Optional[EnvelopeCryptoService] = None,
    ) -> None:
        self.config = config
        self.crypto = crypto or EnvelopeCryptoService(config)

    def _effective_ttl_seconds(self, context: PrivacyRequestContext) -> int:
        requested = context.mapping_ttl_seconds or self.config.default_mapping_ttl_seconds
        if requested < 60:
            raise PrivacyMappingError("Mapping TTL must be at least 60 seconds.")
        return min(requested, self.config.max_mapping_ttl_seconds)

    async def get_or_create_session(
        self,
        db: AsyncSession,
        *,
        context: PrivacyRequestContext,
        now: Optional[datetime] = None,
    ) -> PrivacyMappingSessionModel:
        """Create or fetch active session row with envelope-wrapped DEK (concurrency-safe)."""
        if not context.tenant_id:
            raise PrivacyMappingError("tenant_id is required to persist privacy mappings.")
        tenant_uuid = _parse_tenant_uuid(context.tenant_id)
        ts_now = _ensure_utc(now or datetime.now(timezone.utc))
        ttl = self._effective_ttl_seconds(context)
        expires_at = ts_now + timedelta(seconds=ttl)

        existing = await self._select_session(db, tenant_uuid=tenant_uuid, request_id=context.request_id)
        if existing is not None:
            self._validate_session_reuse(existing, context=context, now=ts_now)
            return existing

        dek = self.crypto.generate_dek()
        used_key_id, wrapped_dek = self.crypto.wrap_dek(
            dek,
            tenant_id=str(tenant_uuid),
            session_ref=context.request_id,
        )
        session_row = PrivacyMappingSessionModel(
            id=uuid.uuid4(),
            tenant_id=tenant_uuid,
            user_id=str(context.user_id) if context.user_id is not None else None,
            session_id=str(context.session_id) if context.session_id is not None else None,
            agent_id=str(context.agent_id) if context.agent_id is not None else None,
            request_id=str(context.request_id),
            source_module=context.source_module,
            purpose=context.purpose,
            key_id=used_key_id,
            wrapped_dek=wrapped_dek,
            status="active",
            expires_at=expires_at,
        )
        try:
            async with db.begin_nested():
                db.add(session_row)
                await db.flush()
            return session_row
        except IntegrityError:
            # Concurrent racer created `(tenant_id, request_id)` first; fetch and validate it
            existing = await self._select_session(
                db, tenant_uuid=tenant_uuid, request_id=context.request_id
            )
            if existing is None:
                raise PrivacyMappingError("Concurrent session creation conflict could not resolve.")
            self._validate_session_reuse(existing, context=context, now=ts_now)
            return existing

    async def _select_session(
        self,
        db: AsyncSession,
        *,
        tenant_uuid: uuid.UUID,
        request_id: str,
    ) -> Optional[PrivacyMappingSessionModel]:
        stmt = select(PrivacyMappingSessionModel).where(
            PrivacyMappingSessionModel.tenant_id == tenant_uuid,
            PrivacyMappingSessionModel.request_id == str(request_id),
        )
        res = await db.execute(stmt)
        return res.scalar_one_or_none()

    @staticmethod
    def _validate_session_reuse(
        session_row: PrivacyMappingSessionModel,
        *,
        context: PrivacyRequestContext,
        now: datetime,
    ) -> None:
        if session_row.status != "active":
            raise PrivacyMappingError(f"Mapping session is '{session_row.status}' and cannot be reused.")
        if _ensure_utc(session_row.expires_at) <= now:
            raise PrivacyMappingError("Mapping session has expired and cannot accept new entries.")
        for field_name, ctx_val in (
            ("user_id", context.user_id),
            ("session_id", context.session_id),
            ("agent_id", context.agent_id),
        ):
            row_val = getattr(session_row, field_name)
            norm_ctx = str(ctx_val) if ctx_val is not None else None
            if row_val != norm_ctx:
                raise PrivacyMappingError(
                    f"Persistent mapping session {field_name} mismatch denied."
                )

    async def persist_entries(
        self,
        db: AsyncSession,
        *,
        context: PrivacyRequestContext,
        entries: Sequence[PersistentMappingInput],
        now: Optional[datetime] = None,
    ) -> PrivacyMappingSessionModel:
        """Encrypt and persist non-secret reversible PII entries atomically."""
        ts_now = _ensure_utc(now or datetime.now(timezone.utc))
        for item in entries:
            if item.category == EntityCategory.SECRET or item.entity_type in SECRET_ENTITY_TYPES:
                raise PrivacyMappingError(
                    "Secrets are strictly prohibited from persistent mapping storage."
                )

        session_row = await self.get_or_create_session(db, context=context, now=ts_now)
        key_id, dek = self.crypto.unwrap_dek(
            session_row.wrapped_dek,
            tenant_id=str(session_row.tenant_id),
            session_ref=session_row.request_id,
            expected_key_id=session_row.key_id,
        )

        if not entries:
            return session_row

        placeholders = [item.placeholder for item in entries]
        existing_res = await db.execute(
            select(PrivacyMappingEntryModel).where(
                PrivacyMappingEntryModel.tenant_id == session_row.tenant_id,
                PrivacyMappingEntryModel.session_record_id == session_row.id,
                PrivacyMappingEntryModel.placeholder.in_(placeholders),
            )
        )
        existing_by_placeholder = {row.placeholder: row for row in existing_res.scalars().all()}

        for item in entries:
            existing_row = existing_by_placeholder.get(item.placeholder)
            if existing_row is not None:
                if existing_row.is_revoked or existing_row.is_replayed:
                    raise PrivacyMappingError(
                        "Cannot overwrite a revoked or quarantined placeholder mapping."
                    )
                existing_row.occurrence_count = max(
                    int(existing_row.occurrence_count),
                    int(item.occurrence_count),
                )
                continue

            digest = self.crypto.hmac_value_digest(
                entity_type=item.entity_type,
                normalized_value=item.normalized_lookup_key,
                tenant_id=str(session_row.tenant_id),
                session_ref=session_row.request_id,
                key_id=key_id,
            )
            ciphertext = self.crypto.encrypt_value(
                item.original_value,
                dek=dek,
                tenant_id=str(session_row.tenant_id),
                request_id=session_row.request_id,
                placeholder=item.placeholder,
                entity_type=item.entity_type,
                key_id=key_id,
            )
            entry_row = PrivacyMappingEntryModel(
                id=uuid.uuid4(),
                tenant_id=session_row.tenant_id,
                session_record_id=session_row.id,
                user_id=session_row.user_id,
                session_id=session_row.session_id,
                agent_id=session_row.agent_id,
                request_id=session_row.request_id,
                placeholder=item.placeholder,
                value_hmac=digest,
                entity_type=item.entity_type,
                entity_category=item.category.value,
                sensitivity_level=item.sensitivity.value,
                restoration_policy=RestorationPolicy.ELIGIBLE.value,
                key_id=key_id,
                ciphertext_b64=ciphertext,
                occurrence_count=int(item.occurrence_count),
                is_revoked=False,
                is_replayed=False,
                expires_at=session_row.expires_at,
            )
            try:
                async with db.begin_nested():
                    db.add(entry_row)
                    await db.flush()
                existing_by_placeholder[item.placeholder] = entry_row
            except IntegrityError:
                dup_res = await db.execute(
                    select(PrivacyMappingEntryModel).where(
                        PrivacyMappingEntryModel.tenant_id == session_row.tenant_id,
                        PrivacyMappingEntryModel.session_record_id == session_row.id,
                        PrivacyMappingEntryModel.placeholder == item.placeholder,
                    )
                )
                dup_row = dup_res.scalar_one_or_none()
                if dup_row is None:
                    raise PrivacyMappingError("Concurrent mapping persistence conflict failed.")
                dup_row.occurrence_count = int(dup_row.occurrence_count) + int(item.occurrence_count)

        await db.flush()
        return session_row

    async def quarantine_replayed_tokens(
        self,
        db: AsyncSession,
        *,
        tenant_id: object,
        request_id: str,
        placeholders: Sequence[str],
    ) -> int:
        """Persist replay quarantine flag so previously seen literal placeholders never restore."""
        if not placeholders:
            return 0
        tenant_uuid = _parse_tenant_uuid(tenant_id)
        stmt = (
            update(PrivacyMappingEntryModel)
            .where(
                PrivacyMappingEntryModel.tenant_id == tenant_uuid,
                PrivacyMappingEntryModel.request_id == str(request_id),
                PrivacyMappingEntryModel.placeholder.in_(list(placeholders)),
            )
            .values(is_replayed=True)
        )
        res = await db.execute(stmt)
        await db.flush()
        return int(res.rowcount or 0)

    async def fetch_session_and_entries(
        self,
        db: AsyncSession,
        *,
        tenant_id: object,
        request_id: str,
        placeholders: Sequence[str],
    ) -> Tuple[Optional[PrivacyMappingSessionModel], Dict[str, PrivacyMappingEntryModel]]:
        """Indexed fetch of a session and matching placeholder entries within tenant scope."""
        tenant_uuid = _parse_tenant_uuid(tenant_id)
        session_row = await self._select_session(db, tenant_uuid=tenant_uuid, request_id=request_id)
        if session_row is None or not placeholders:
            return session_row, {}
        stmt = select(PrivacyMappingEntryModel).where(
            PrivacyMappingEntryModel.tenant_id == tenant_uuid,
            PrivacyMappingEntryModel.session_record_id == session_row.id,
            PrivacyMappingEntryModel.placeholder.in_(list(placeholders)),
        )
        res = await db.execute(stmt)
        return session_row, {row.placeholder: row for row in res.scalars().all()}

    async def revoke_session(
        self,
        db: AsyncSession,
        *,
        tenant_id: object,
        request_id: str,
        now: Optional[datetime] = None,
    ) -> bool:
        """Immediately revoke a mapping session and all of its entries."""
        tenant_uuid = _parse_tenant_uuid(tenant_id)
        ts_now = _ensure_utc(now or datetime.now(timezone.utc))
        session_row = await self._select_session(db, tenant_uuid=tenant_uuid, request_id=request_id)
        if session_row is None:
            return False

        await db.execute(
            update(PrivacyMappingSessionModel)
            .where(
                PrivacyMappingSessionModel.id == session_row.id,
                PrivacyMappingSessionModel.tenant_id == tenant_uuid,
            )
            .values(status="revoked", revoked_at=ts_now)
        )
        await db.execute(
            update(PrivacyMappingEntryModel)
            .where(
                PrivacyMappingEntryModel.session_record_id == session_row.id,
                PrivacyMappingEntryModel.tenant_id == tenant_uuid,
            )
            .values(is_revoked=True, revoked_at=ts_now)
        )
        await db.flush()
        return True

    async def revoke_placeholder(
        self,
        db: AsyncSession,
        *,
        tenant_id: object,
        request_id: str,
        placeholder: str,
        now: Optional[datetime] = None,
    ) -> bool:
        """Revoke a single placeholder mapping entry inside a session."""
        tenant_uuid = _parse_tenant_uuid(tenant_id)
        ts_now = _ensure_utc(now or datetime.now(timezone.utc))
        res = await db.execute(
            update(PrivacyMappingEntryModel)
            .where(
                PrivacyMappingEntryModel.tenant_id == tenant_uuid,
                PrivacyMappingEntryModel.request_id == str(request_id),
                PrivacyMappingEntryModel.placeholder == placeholder,
            )
            .values(is_revoked=True, revoked_at=ts_now)
        )
        await db.flush()
        return bool(res.rowcount and res.rowcount > 0)

    async def rotate_session_keys(
        self,
        db: AsyncSession,
        *,
        tenant_id: object,
        new_key_id: Optional[str] = None,
        batch_size: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> int:
        """Re-wrap active session DEKs from older key_ids onto `new_key_id` cleanly.

        Note: Only the KEK envelope is rotated; plaintext sensitive values never leave memory
        and entry ciphertexts stay encrypted under their session DEK, OR entries created after
        rotation record the current key_id cleanly.
        """
        tenant_uuid = _parse_tenant_uuid(tenant_id)
        target_key_id = new_key_id or self.crypto.active_key_id
        ts_now = _ensure_utc(now or datetime.now(timezone.utc))
        limit = batch_size or self.config.cleanup_batch_size

        stmt = (
            select(PrivacyMappingSessionModel)
            .where(
                PrivacyMappingSessionModel.tenant_id == tenant_uuid,
                PrivacyMappingSessionModel.status == "active",
                PrivacyMappingSessionModel.expires_at > ts_now,
                PrivacyMappingSessionModel.key_id != target_key_id,
            )
            .limit(limit)
        )
        res = await db.execute(stmt)
        rows = res.scalars().all()
        rotated = 0
        for srow in rows:
            try:
                used_key, new_wrapped = self.crypto.re_wrap_dek(
                    srow.wrapped_dek,
                    tenant_id=str(srow.tenant_id),
                    session_ref=srow.request_id,
                    new_key_id=target_key_id,
                )
            except PrivacyCryptoError:
                raise
            srow.key_id = used_key
            srow.wrapped_dek = new_wrapped
            rotated += 1
        await db.flush()
        return rotated

    async def cleanup_expired_mappings(
        self,
        db: AsyncSession,
        *,
        tenant_id: object,
        batch_size: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, int]:
        """Bounded, transaction-safe deletion of expired mapping entries & sessions."""
        tenant_uuid = _parse_tenant_uuid(tenant_id)
        ts_now = _ensure_utc(now or datetime.now(timezone.utc))
        limit = max(1, min(batch_size or self.config.cleanup_batch_size, 10000))

        # 1. Bound-delete expired entries first
        exp_entry_ids_res = await db.execute(
            select(PrivacyMappingEntryModel.id)
            .where(
                PrivacyMappingEntryModel.tenant_id == tenant_uuid,
                PrivacyMappingEntryModel.expires_at <= ts_now,
            )
            .limit(limit)
        )
        exp_entry_ids = [r[0] for r in exp_entry_ids_res.fetchall()]
        deleted_entries = 0
        if exp_entry_ids:
            del_e = await db.execute(
                delete(PrivacyMappingEntryModel).where(
                    PrivacyMappingEntryModel.tenant_id == tenant_uuid,
                    PrivacyMappingEntryModel.id.in_(exp_entry_ids),
                )
            )
            deleted_entries = int(del_e.rowcount or 0)

        # 2. Bound-delete expired sessions that have no remaining active entries
        exp_sess_ids_res = await db.execute(
            select(PrivacyMappingSessionModel.id)
            .where(
                PrivacyMappingSessionModel.tenant_id == tenant_uuid,
                PrivacyMappingSessionModel.expires_at <= ts_now,
            )
            .limit(limit)
        )
        exp_sess_ids = [r[0] for r in exp_sess_ids_res.fetchall()]
        deleted_sessions = 0
        if exp_sess_ids:
            del_s = await db.execute(
                delete(PrivacyMappingSessionModel).where(
                    PrivacyMappingSessionModel.tenant_id == tenant_uuid,
                    PrivacyMappingSessionModel.id.in_(exp_sess_ids),
                )
            )
            deleted_sessions = int(del_s.rowcount or 0)

        await db.flush()
        return {"deleted_entries": deleted_entries, "deleted_sessions": deleted_sessions}
