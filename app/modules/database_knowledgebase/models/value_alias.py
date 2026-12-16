"""Learned Column Value Alias ORM Model

Persists user-confirmed and disambiguated filter value mappings per Database Knowledgebase
(e.g., user term 'novmebr' -> exact DB value 'Nov' on table 'sales', column 'month')
so future users making the same typo or shorthand resolve immediately from KB knowledge & cache.
"""

import uuid
from sqlalchemy import (
    Column,
    String,
    Text,
    Integer,
    Boolean,
    ForeignKey,
    UniqueConstraint,
    Index,
    DateTime,
)
from sqlalchemy.dialects.postgresql import UUID as SQLAlchemyUUID
from sqlalchemy.sql import func

from app.models.base import Base


class KBValueAlias(Base):
    """
    Learned mapping from a user query term/typo to an exact database column value.
    Stored table: k2b_value_aliases
    """

    __tablename__ = "k2b_value_aliases"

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

    table_name = Column(String(255), nullable=False)
    column_name = Column(String(255), nullable=False)
    user_term = Column(String(255), nullable=False)
    resolved_value = Column(Text, nullable=False)
    normalized_resolved_value = Column(String(255), nullable=False)

    hit_count = Column(Integer, nullable=False, default=1, server_default="1")
    source = Column(String(50), nullable=False, default="user_disambiguation", server_default="user_disambiguation")
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    last_used_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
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
        UniqueConstraint(
            "db_knowledgebase_id",
            "table_name",
            "column_name",
            "user_term",
            "normalized_resolved_value",
            name="uq_k2b_value_aliases_kb_tbl_col_term_val",
        ),
        Index(
            "ix_k2b_value_aliases_lookup",
            "db_knowledgebase_id",
            "table_name",
            "column_name",
            "user_term",
        ),
        {"extend_existing": True},
    )

    def __repr__(self) -> str:
        return (
            f"<KBValueAlias kb={self.db_knowledgebase_id} "
            f"{self.table_name}.{self.column_name} '{self.user_term}' -> '{self.resolved_value}'>"
        )
