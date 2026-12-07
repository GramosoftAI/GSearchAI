"""Semantic Catalog ORM Models for Metrics & Unmatched Terms

Supports Setup Step 4 (Named Metrics/Formulas) and Question-time Learning Loop
(Unmatched Terms review queue when no column scores above threshold).
"""

import uuid
from sqlalchemy import (
    Column,
    String,
    Text,
    ForeignKey,
    UniqueConstraint,
    Index,
    DateTime,
    Integer,
)
from sqlalchemy.dialects.postgresql import UUID as SQLAlchemyUUID, JSONB, TSVECTOR
from sqlalchemy.sql import func
from pgvector.sqlalchemy import Vector

from app.models.base import Base
from app.core.config import get_settings

settings = get_settings()


class KBSemanticMetric(Base):
    """
    Named business metric / formula that spans multiple columns or applies filters.
    Example: 'Profit' = 'sale_amt - cost_amt', 'Pending claims' = 'COUNT(*) WHERE st_cd = \'P\''.
    Stored table: k2b_semantic_metrics
    """

    __tablename__ = "k2b_semantic_metrics"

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
        nullable=False,
        index=True,
    )

    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    formula_sql = Column(Text, nullable=False)
    table_name = Column(String(255), nullable=True)
    depends_on_columns = Column(JSONB, default=list, server_default="[]", nullable=False)
    filter_condition = Column(Text, nullable=True)
    synonyms = Column(JSONB, default=list, server_default="[]", nullable=False)
    unit = Column(String(64), nullable=True)
    status = Column(String(30), default="verified", server_default="verified", nullable=False)  # verified | ai_draft | needs_review

    tsv = Column(TSVECTOR, nullable=True)
    embedding = Column(Vector(settings.embedding_dimension), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("db_knowledgebase_id", "name", name="uq_k2b_semantic_metrics_kb_name"),
        Index("ix_k2b_semantic_metrics_lookup", "db_knowledgebase_id", "status"),
        Index("ix_k2b_semantic_metrics_tsv", "tsv", postgresql_using="gin"),
        {"extend_existing": True},
    )


class KBUnmatchedTerm(Base):
    """
    Logs business terms from user questions that did not match any column/metric
    above threshold so client admins can review and map them as synonyms.
    Stored table: k2b_unmatched_terms
    """

    __tablename__ = "k2b_unmatched_terms"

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
        nullable=False,
        index=True,
    )

    term = Column(String(255), nullable=False)
    sample_question = Column(Text, nullable=True)
    occurrence_count = Column(Integer, default=1, server_default="1", nullable=False)
    status = Column(String(30), default="pending", server_default="pending", nullable=False)  # pending | mapped | ignored
    mapped_table = Column(String(255), nullable=True)
    mapped_column = Column(String(255), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("db_knowledgebase_id", "term", name="uq_k2b_unmatched_terms_kb_term"),
        Index("ix_k2b_unmatched_terms_lookup", "db_knowledgebase_id", "status"),
        {"extend_existing": True},
    )
