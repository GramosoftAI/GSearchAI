"""SQLAlchemy ORM Models for Live Structured Database Mirror & Sync State.

Stores:
- db_sync_checkpoints: Composite (timestamp, primary_key) watermarks & SLA lag
- db_sync_runs: Sync/reconciliation execution audit history
- db_reconcile_stage: Snapshot-consistent staging table for diff & delete detection
- db_structured_records: Normalized, PII-sanitized operational mirror with pgvector
  HNSW + PostgreSQL tsvector GIN + 4-fingerprint versioning.

All tables carry tenant_id for PostgreSQL Row-Level Security (RLS).
"""

import uuid
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    UUID as SQLAlchemyUUID,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.sql import func
from pgvector.sqlalchemy import Vector

from app.models.base import Base
from app.core.config import get_settings

settings = get_settings()


class DBSyncCheckpoint(Base):
    """Committed composite keyset cursor and freshness SLA state per synced table."""

    __tablename__ = "db_sync_checkpoints"

    id = Column(SQLAlchemyUUID(as_uuid=True), primary_key=True, default=uuid.uuid4, nullable=False)
    tenant_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    db_knowledgebase_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("database_knowledgebases.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    schema_name = Column(String(128), nullable=False, default="public")
    table_name = Column(String(255), nullable=False)

    watermark_ts = Column(DateTime(timezone=True), nullable=True)
    watermark_pk = Column(Text, nullable=True)
    overlap_window_seconds = Column(Integer, nullable=False, default=300)

    last_successful_sync_at = Column(DateTime(timezone=True), nullable=True)
    last_reconciliation_at = Column(DateTime(timezone=True), nullable=True)
    active_status = Column(String(32), nullable=False, default="idle")
    consecutive_failures = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "db_knowledgebase_id",
            "schema_name",
            "table_name",
            name="uq_db_sync_ckpt_target",
        ),
        Index("ix_db_sync_ckpt_tenant_kb", "tenant_id", "db_knowledgebase_id"),
        {"extend_existing": True},
    )


class DBSyncRun(Base):
    """Execution audit record for initial backfill, incremental sync, and reconciliation."""

    __tablename__ = "db_sync_runs"

    id = Column(SQLAlchemyUUID(as_uuid=True), primary_key=True, default=uuid.uuid4, nullable=False)
    tenant_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    db_knowledgebase_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("database_knowledgebases.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    checkpoint_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("db_sync_checkpoints.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    mode = Column(String(32), nullable=False)  # initial | incremental | reconcile | status_recompute
    status = Column(String(32), nullable=False, default="running")  # running | completed | failed

    rows_scanned = Column(Integer, nullable=False, default=0)
    rows_inserted = Column(Integer, nullable=False, default=0)
    rows_updated = Column(Integer, nullable=False, default=0)
    rows_reembedded = Column(Integer, nullable=False, default=0)
    rows_skipped_unchanged = Column(Integer, nullable=False, default=0)
    rows_marked_deleted = Column(Integer, nullable=False, default=0)

    cursor_start = Column(JSONB, nullable=True)
    cursor_end = Column(JSONB, nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)
    error_detail = Column(Text, nullable=True)

    __table_args__ = (
        Index("ix_db_sync_runs_tenant_kb_started", "tenant_id", "db_knowledgebase_id", "started_at"),
        {"extend_existing": True},
    )


class DBReconcileStage(Base):
    """Snapshot-consistent staging rows used to compute set-based reconciliation diffs."""

    __tablename__ = "db_reconcile_stage"

    id = Column(SQLAlchemyUUID(as_uuid=True), primary_key=True, default=uuid.uuid4, nullable=False)
    run_id = Column(SQLAlchemyUUID(as_uuid=True), nullable=False, index=True)
    tenant_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    db_knowledgebase_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("database_knowledgebases.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    schema_name = Column(String(128), nullable=False, default="public")
    table_name = Column(String(255), nullable=False)
    source_pk = Column(Text, nullable=False)
    source_modified_at = Column(DateTime(timezone=True), nullable=True)
    source_row_checksum = Column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_db_reconcile_stage_run_pk", "run_id", "source_pk"),
        {"extend_existing": True},
    )


class DBStructuredRecord(Base):
    """Normalized, PII-sanitized operational record mirror with hybrid search indexes."""

    __tablename__ = "db_structured_records"

    id = Column(SQLAlchemyUUID(as_uuid=True), primary_key=True, default=uuid.uuid4, nullable=False)
    tenant_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    db_knowledgebase_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("database_knowledgebases.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    schema_name = Column(String(128), nullable=False, default="public")
    table_name = Column(String(255), nullable=False)
    source_pk = Column(Text, nullable=False)
    business_key = Column(String(255), nullable=False, index=True)

    # Operational metadata for deterministic filtering and verification
    record_type = Column(String(64), nullable=True)
    status_code = Column(String(64), nullable=False, default="")
    mapped_status = Column(String(128), nullable=False, default="Unknown")
    is_resolved_status = Column(Boolean, nullable=False, default=False)
    effective_state = Column(String(64), nullable=False, default="UNKNOWN_STATUS_CODE")
    resolution_quality = Column(String(64), nullable=False, default="EMPTY")

    category = Column(String(128), nullable=True)
    sub_category = Column(String(128), nullable=True)
    sub_sub_category = Column(String(128), nullable=True)
    branch_code = Column(String(64), nullable=True)
    branch_name = Column(String(255), nullable=True)
    group_code = Column(String(128), nullable=True)
    priority_code = Column(String(64), nullable=True)
    company_code = Column(String(64), nullable=True)

    source_created_at = Column(DateTime(timezone=True), nullable=True)
    source_modified_at = Column(DateTime(timezone=True), nullable=True)
    source_resolved_at = Column(DateTime(timezone=True), nullable=True)
    source_reopened_at = Column(DateTime(timezone=True), nullable=True)
    source_second_resolved_at = Column(DateTime(timezone=True), nullable=True)

    # Normalized content
    normalized_subject = Column(Text, nullable=False, default="")
    normalized_description = Column(Text, nullable=False, default="")
    normalized_resolution = Column(Text, nullable=False, default="")
    structured_metadata = Column(JSONB, nullable=False, default=dict)

    # Hybrid Search representations
    embedding_text = Column(Text, nullable=False, default="")
    search_tsv = Column(TSVECTOR, nullable=True)
    embedding = Column(Vector(settings.embedding_dimension), nullable=True)

    # 4-hash versioning & model/normalizer provenance
    semantic_hash = Column(String(64), nullable=False, index=True)
    fts_hash = Column(String(64), nullable=False)
    metadata_hash = Column(String(64), nullable=False)
    source_row_checksum = Column(String(64), nullable=False)

    embedding_model = Column(String(128), nullable=False, default="BAAI/bge-m3")
    normalization_version = Column(String(32), nullable=False, default="v1")
    status_mapping_version = Column(String(64), nullable=False, default="v1-provisional")

    is_deleted = Column(Boolean, nullable=False, default=False, index=True)
    synced_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "db_knowledgebase_id",
            "schema_name",
            "table_name",
            "source_pk",
            name="uq_db_struct_rec_source_pk",
        ),
        Index("ix_db_struct_rec_tenant_kb_active", "tenant_id", "db_knowledgebase_id", "is_deleted"),
        Index("ix_db_struct_rec_bkey", "tenant_id", "db_knowledgebase_id", "business_key"),
        Index("ix_db_struct_rec_status", "tenant_id", "db_knowledgebase_id", "status_code", "effective_state"),
        Index("ix_db_struct_rec_modified", "tenant_id", "db_knowledgebase_id", "source_modified_at"),
        {"extend_existing": True},
    )
