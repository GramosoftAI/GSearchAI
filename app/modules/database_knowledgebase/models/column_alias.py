"""User-defined Column Alias ORM Model

Represents custom column aliases / alternative names configured by users on the Schema UI.
Ensures unambiguous column & table resolution when identical column names (e.g. 'stage', 'status')
appear across multiple tables.
"""

from datetime import datetime, timezone
import uuid

from sqlalchemy import (
    Column,
    String,
    Text,
    ForeignKey,
    UniqueConstraint,
    Index,
    DateTime,
    Boolean,
    Float,
    Integer,
)
from sqlalchemy.dialects.postgresql import UUID as SQLAlchemyUUID, JSONB, TSVECTOR
from sqlalchemy.sql import func
from pgvector.sqlalchemy import Vector

from app.models.base import Base
from app.core.config import get_settings

settings = get_settings()


class KBColumnAlias(Base):
    """
    User-defined and AI-drafted column mapping, profiling metadata, synonyms,
    and hybrid search vectors (pgvector + tsvector) for database columns.
    Stored table: k2b_column_aliases
    """

    __tablename__ = "k2b_column_aliases"

    id = Column(
        SQLAlchemyUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        index=True,
        nullable=False,
    )

    db_knowledgebase_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("database_knowledgebases.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    tenant_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    table_name = Column(String(255), nullable=False)
    column_name = Column(String(255), nullable=False)
    aliases = Column(JSONB, default=list, server_default="[]", nullable=False)
    business_name = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)
    status = Column(String(30), default="needs_review", server_default="needs_review", nullable=False)  # verified | ai_draft | needs_review

    # Profiling metadata (Setup Step 1)
    data_type = Column(String(100), nullable=True)
    is_nullable = Column(Boolean, default=True, nullable=True)
    is_primary_key = Column(Boolean, default=False, server_default="false", nullable=False)
    is_foreign_key = Column(Boolean, default=False, server_default="false", nullable=False)
    null_rate = Column(Float, nullable=True)
    distinct_count = Column(Integer, nullable=True)
    sample_values = Column(JSONB, default=list, server_default="[]", nullable=False)
    is_sensitive = Column(Boolean, default=False, server_default="false", nullable=False)

    # Review audit fields (Setup Step 6)
    verified_by = Column(SQLAlchemyUUID(as_uuid=True), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)

    # Value Resolution Configuration (Phase 2: Screen 2)
    value_matching_method = Column(String(30), default="auto", server_default="auto", nullable=False)  # auto | value_index | live_lookup | identifier | code_mapping
    auto_apply_threshold = Column(Float, default=0.85, server_default="0.85", nullable=False)
    ask_user_min_threshold = Column(Float, default=0.50, server_default="0.50", nullable=False)

    # Hybrid Search Index fields (Setup Step 7)
    tsv = Column(TSVECTOR, nullable=True)
    embedding = Column(Vector(settings.embedding_dimension), nullable=True)

    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("db_knowledgebase_id", "table_name", "column_name", name="uq_k2b_column_aliases_kb_tbl_col"),
        Index("ix_k2b_column_aliases_lookup", "db_knowledgebase_id", "table_name", "column_name"),
        Index("ix_k2b_column_aliases_tsv", "tsv", postgresql_using="gin"),
        {"extend_existing": True},
    )

    def __repr__(self) -> str:
        return f"<KBColumnAlias kb={self.db_knowledgebase_id} table={self.table_name} col={self.column_name} aliases={self.aliases}>"
