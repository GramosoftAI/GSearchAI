"""Agent-Isolated DuckDB Table Knowledgebase Metadata ORM Model."""

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UUID as SQLAlchemyUUID,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func
import uuid

from app.models.base import Base


class DBDuckDBTable(Base):
    """Represents a full table snapshot loaded into an agent-exclusive DuckDB store."""

    __tablename__ = "db_duckdb_tables"

    id = Column(SQLAlchemyUUID(as_uuid=True), primary_key=True, default=uuid.uuid4, nullable=False)
    tenant_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    agent_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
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
    duckdb_file_path = Column(Text, nullable=False)
    duckdb_table_name = Column(String(255), nullable=False)

    primary_key_columns = Column(JSONB, nullable=False, default=list)
    column_schema = Column(JSONB, nullable=False, default=list)
    row_count = Column(Integer, nullable=False, default=0)

    sync_enabled = Column(Boolean, nullable=False, default=False)
    sync_status = Column(String(32), nullable=False, default="loaded")
    last_loaded_at = Column(DateTime(timezone=True), nullable=True)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    last_sync_inserted = Column(Integer, nullable=False, default=0)
    last_sync_updated = Column(Integer, nullable=False, default=0)
    last_sync_deleted = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "agent_id",
            "db_knowledgebase_id",
            "schema_name",
            "table_name",
            name="uq_db_duckdb_agent_table",
        ),
        Index("ix_db_duckdb_tenant_agent", "tenant_id", "agent_id"),
        Index("ix_db_duckdb_tenant_kb", "tenant_id", "db_knowledgebase_id"),
        {"extend_existing": True},
    )
