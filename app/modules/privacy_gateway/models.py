"""SQLAlchemy ORM models for GSearchAI Privacy Gateway (Phase 2).

All tables are strictly tenant-scoped (`tenant_id NOT NULL REFERENCES tenants.id ON DELETE CASCADE`)
and protected by PostgreSQL Row-Level Security (RLS). Plaintext PII and secrets are NEVER stored
in mapping rows or audit records.
"""

from __future__ import annotations

import uuid
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UUID,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func

from .schemas import SECRET_ENTITY_TYPES
from ...models.base import Base


_JSON_VARIANT = JSON().with_variant(JSONB, "postgresql")
_SECRET_ENTITY_SQL_LIST = ", ".join(f"'{e}'" for e in sorted(SECRET_ENTITY_TYPES))


class PrivacyPolicyModel(Base):
    """Tenant-scoped configurable privacy policy rules with monotonic versioning."""

    __tablename__ = "privacy_policies"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, nullable=False)
    tenant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = Column(String(150), nullable=False)
    description = Column(String(500), nullable=True)

    entity_type = Column(String(64), nullable=False, default="*")
    entity_category = Column(String(32), nullable=True)
    sensitivity_level = Column(String(16), nullable=True)
    source_module = Column(String(64), nullable=False, default="*")
    purpose = Column(String(64), nullable=False, default="*")
    agent_id = Column(String(128), nullable=False, default="*")
    user_role = Column(String(32), nullable=False, default="*")

    # 'allow' | 'mask' | 'redact' | 'tokenize' | 'generalize' | 'block' | 'require_approval'
    action = Column(String(32), nullable=False)
    priority = Column(Integer, nullable=False, default=100)
    min_confidence = Column(Float, nullable=True)
    current_version = Column(Integer, nullable=False, default=1)
    is_mandatory = Column(Boolean, nullable=False, default=False)
    is_active = Column(Boolean, nullable=False, default=True, index=True)
    conditions_json = Column(_JSON_VARIANT, nullable=False, default=dict)

    created_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_privacy_policies_tenant_name"),
        CheckConstraint(
            "action IN ('allow', 'mask', 'redact', 'tokenize', 'generalize', 'block', 'require_approval')",
            name="ck_privacy_policies_action",
        ),
        Index(
            "ix_privacy_policies_tenant_active_entity",
            "tenant_id",
            "is_active",
            "entity_type",
        ),
        Index(
            "ix_privacy_policies_tenant_context",
            "tenant_id",
            "source_module",
            "purpose",
            "agent_id",
        ),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<PrivacyPolicyModel id={self.id} tenant_id={self.tenant_id} "
            f"entity={self.entity_type!r} action={self.action!r} v={self.current_version}>"
        )


class PrivacyPolicyVersionModel(Base):
    """Immutable version snapshot recorded for every create/update on privacy_policies."""

    __tablename__ = "privacy_policy_versions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, nullable=False)
    tenant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    policy_id = Column(
        UUID(as_uuid=True),
        ForeignKey("privacy_policies.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version = Column(Integer, nullable=False)
    action = Column(String(32), nullable=False)
    priority = Column(Integer, nullable=False)
    min_confidence = Column(Float, nullable=True)
    is_mandatory = Column(Boolean, nullable=False)
    is_active = Column(Boolean, nullable=False)
    rule_snapshot = Column(_JSON_VARIANT, nullable=False)
    changed_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    change_reason = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("policy_id", "version", name="uq_privacy_policy_versions_policy_ver"),
        Index(
            "ix_privacy_policy_versions_tenant_policy",
            "tenant_id",
            "policy_id",
            "version",
        ),
    )


class PrivacyMappingSessionModel(Base):
    """Envelope-encrypted session container binding wrapped DEK, key_id, scope & TTL."""

    __tablename__ = "privacy_mapping_sessions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, nullable=False)
    tenant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(String(128), nullable=True, index=True)
    session_id = Column(String(128), nullable=True, index=True)
    agent_id = Column(String(128), nullable=True, index=True)
    request_id = Column(String(128), nullable=False, index=True)
    source_module = Column(String(64), nullable=False, default="standalone")
    purpose = Column(String(64), nullable=False, default="llm_sanitization")

    # Envelope encryption: versioned KEK identifier + AES-256-GCM wrapped 256-bit DEK
    key_id = Column(String(64), nullable=False)
    wrapped_dek = Column(Text, nullable=False)

    # Lifecycle & TTL
    status = Column(String(24), nullable=False, default="active", index=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("tenant_id", "request_id", name="uq_privacy_mapping_sessions_tenant_req"),
        CheckConstraint(
            "status IN ('active', 'revoked', 'expired')",
            name="ck_privacy_mapping_sessions_status",
        ),
        Index("ix_privacy_mapping_sessions_tenant_expires", "tenant_id", "expires_at"),
        Index(
            "ix_privacy_mapping_sessions_scope",
            "tenant_id",
            "user_id",
            "session_id",
            "agent_id",
        ),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<PrivacyMappingSessionModel id={self.id} tenant_id={self.tenant_id} "
            f"request_id={self.request_id!r} status={self.status!r} key_id={self.key_id!r}>"
        )

    def __str__(self) -> str:  # pragma: no cover
        return self.__repr__()


class PrivacyMappingEntryModel(Base):
    """Encrypted reversible PII mapping entry. Plaintext & secrets are strictly forbidden."""

    __tablename__ = "privacy_mapping_entries"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, nullable=False)
    tenant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    session_record_id = Column(
        UUID(as_uuid=True),
        ForeignKey("privacy_mapping_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(String(128), nullable=True)
    session_id = Column(String(128), nullable=True)
    agent_id = Column(String(128), nullable=True)
    request_id = Column(String(128), nullable=False)

    placeholder = Column(String(128), nullable=False)
    value_hmac = Column(String(64), nullable=False)
    entity_type = Column(String(64), nullable=False)
    entity_category = Column(String(32), nullable=False)
    sensitivity_level = Column(String(16), nullable=False)
    restoration_policy = Column(String(32), nullable=False, default="eligible")

    key_id = Column(String(64), nullable=False)
    ciphertext_b64 = Column(Text, nullable=False)
    occurrence_count = Column(Integer, nullable=False, default=1)

    is_revoked = Column(Boolean, nullable=False, default=False)
    is_replayed = Column(Boolean, nullable=False, default=False)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint(
            "session_record_id",
            "placeholder",
            name="uq_privacy_mapping_entries_session_placeholder",
        ),
        CheckConstraint(
            "lower(entity_category) != 'secret'",
            name="ck_privacy_mapping_entries_no_secret_category",
        ),
        CheckConstraint(
            f"upper(entity_type) NOT IN ({_SECRET_ENTITY_SQL_LIST})",
            name="ck_privacy_mapping_entries_no_secret_entity_type",
        ),
        CheckConstraint(
            "lower(restoration_policy) = 'eligible'",
            name="ck_privacy_mapping_entries_eligible_only",
        ),
        Index("ix_privacy_mapping_entries_tenant_expires", "tenant_id", "expires_at"),
        Index(
            "ix_privacy_mapping_entries_lookup",
            "tenant_id",
            "request_id",
            "placeholder",
        ),
        Index(
            "ix_privacy_mapping_entries_dedup",
            "session_record_id",
            "entity_type",
            "value_hmac",
        ),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<PrivacyMappingEntryModel id={self.id} tenant_id={self.tenant_id} "
            f"placeholder={self.placeholder!r} entity_type={self.entity_type!r}>"
        )

    def __str__(self) -> str:  # pragma: no cover
        return self.__repr__()


class PrivacyAuditEventModel(Base):
    """Tenant-isolated audit event log. Strictly contains zero PII/secrets/plaintext."""

    __tablename__ = "privacy_audit_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, nullable=False)
    tenant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(String(128), nullable=True, index=True)
    session_id = Column(String(128), nullable=True)
    agent_id = Column(String(128), nullable=True)
    request_id = Column(String(128), nullable=False, index=True)

    event_type = Column(String(48), nullable=False, index=True)
    policy_id = Column(UUID(as_uuid=True), nullable=True)
    policy_version = Column(Integer, nullable=True)
    entity_category = Column(String(32), nullable=True)
    entity_type = Column(String(64), nullable=True)
    action = Column(String(32), nullable=True)
    outcome = Column(String(32), nullable=False)
    details_json = Column(_JSON_VARIANT, nullable=False, default=dict)
    occurred_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )

    __table_args__ = (
        Index("ix_privacy_audit_events_tenant_time", "tenant_id", "occurred_at"),
        Index("ix_privacy_audit_events_tenant_type_time", "tenant_id", "event_type", "occurred_at"),
        Index("ix_privacy_audit_events_tenant_request", "tenant_id", "request_id"),
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<PrivacyAuditEventModel id={self.id} tenant_id={self.tenant_id} "
            f"event_type={self.event_type!r} outcome={self.outcome!r}>"
        )

    def __str__(self) -> str:  # pragma: no cover
        return self.__repr__()
