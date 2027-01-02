"""Column Masking Configuration ORM Model for Database Knowledgebase.

Stores per-user, per-database-knowledgebase column masking toggles so that
selected column values are masked before LLM summarization and chart generation,
then demasked before returning the final response to the user.
"""

import uuid

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID as SQLAlchemyUUID
from sqlalchemy.sql import func

from app.models.base import Base


class DBKBColumnMasking(Base):
    """
    Per-user, per-knowledgebase column masking toggle.
    Stored table: db_kb_column_masking
    """

    __tablename__ = "db_kb_column_masking"

    id = Column(
        SQLAlchemyUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        index=True,
        nullable=False,
    )

    tenant_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    user_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    db_knowledgebase_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("database_knowledgebases.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    table_name = Column(String(255), nullable=False)
    column_name = Column(String(255), nullable=False)
    is_masked = Column(Boolean, default=False, server_default="false", nullable=False)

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
            "user_id",
            "db_knowledgebase_id",
            "table_name",
            "column_name",
            name="uq_db_kb_col_masking_user_kb_tbl_col",
        ),
        Index(
            "ix_db_kb_col_masking_user_kb_active",
            "user_id",
            "db_knowledgebase_id",
            "is_masked",
        ),
        {"extend_existing": True},
    )

    def __repr__(self) -> str:
        return (
            f"<DBKBColumnMasking user_id={self.user_id} kb_id={self.db_knowledgebase_id} "
            f"column='{self.table_name}.{self.column_name}' is_masked={self.is_masked}>"
        )
