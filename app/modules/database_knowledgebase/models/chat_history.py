"""Database Knowledgebase Chat History ORM Models

Persists Database Knowledge query sessions and messages in separate PostgreSQL tables
(`db_kb_chat_sessions` and `db_kb_chat_messages`) scoped by tenant, user, and KB.
"""

import uuid
from sqlalchemy import (
    Column,
    String,
    Text,
    Integer,
    Float,
    ForeignKey,
    Index,
    DateTime,
)
from sqlalchemy.dialects.postgresql import UUID as SQLAlchemyUUID, JSONB
from sqlalchemy.sql import func

from app.models.base import Base


class DBKBChatSession(Base):
    """Chat session header for a Database Knowledgebase."""

    __tablename__ = "db_kb_chat_sessions"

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
    user_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        nullable=False,
        index=True,
    )
    title = Column(String(255), nullable=False, default="New Query")
    message_count = Column(Integer, default=0, nullable=False)
    last_message_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    __table_args__ = (
        Index("ix_db_kb_chat_sessions_kb_user_updated", "db_knowledgebase_id", "user_id", "updated_at"),
    )


class DBKBChatMessage(Base):
    """Individual question + SQL/answer/visualization turn inside a DB KB chat session."""

    __tablename__ = "db_kb_chat_messages"

    id = Column(
        SQLAlchemyUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        index=True,
        nullable=False,
    )
    session_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        ForeignKey("db_kb_chat_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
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
    user_id = Column(
        SQLAlchemyUUID(as_uuid=True),
        nullable=False,
        index=True,
    )
    question = Column(Text, nullable=False)
    answer_text = Column(Text, nullable=True)
    sql_query = Column(Text, nullable=True)
    columns = Column(JSONB, nullable=True)
    rows = Column(JSONB, nullable=True)
    row_count = Column(Integer, default=0, nullable=False)
    visualization = Column(JSONB, nullable=True)
    grounding_status = Column(String(64), nullable=True)
    verification_status = Column(String(64), nullable=True)
    execution_time_ms = Column(Float, nullable=True)
    warnings = Column(JSONB, nullable=True)
    pipeline_trace = Column(JSONB, nullable=True)
    generation_metadata = Column(JSONB, nullable=True)
    position = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_db_kb_chat_messages_session_created", "session_id", "created_at"),
    )
