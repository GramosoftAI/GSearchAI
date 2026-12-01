"""Add agent-isolated DuckDB table knowledgebase metadata table & RLS

Revision ID: 3b4c5d6e7f8a
Revises: 2a3b4c5d6e7f
Create Date: 2026-11-27 11:40:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "3b4c5d6e7f8a"
down_revision = "2a3b4c5d6e7f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())

    if "db_duckdb_tables" not in existing_tables:
        op.create_table(
            "db_duckdb_tables",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("tenant_id", sa.UUID(), nullable=False),
            sa.Column("agent_id", sa.UUID(), nullable=False),
            sa.Column("db_knowledgebase_id", sa.UUID(), nullable=False),
            sa.Column("schema_name", sa.String(length=128), nullable=False, server_default="public"),
            sa.Column("table_name", sa.String(length=255), nullable=False),
            sa.Column("duckdb_file_path", sa.Text(), nullable=False),
            sa.Column("duckdb_table_name", sa.String(length=255), nullable=False),
            sa.Column("primary_key_columns", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
            sa.Column("column_schema", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
            sa.Column("row_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("sync_enabled", sa.Boolean(), nullable=False, server_default="false"),
            sa.Column("sync_status", sa.String(length=32), nullable=False, server_default="loaded"),
            sa.Column("last_loaded_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_sync_inserted", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_sync_updated", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_sync_deleted", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["agent_id"], ["agents.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["db_knowledgebase_id"], ["database_knowledgebases.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "tenant_id",
                "agent_id",
                "db_knowledgebase_id",
                "schema_name",
                "table_name",
                name="uq_db_duckdb_agent_table",
            ),
        )

    op.create_index("ix_db_duckdb_tables_tenant_id", "db_duckdb_tables", ["tenant_id"], if_not_exists=True)
    op.create_index("ix_db_duckdb_tables_agent_id", "db_duckdb_tables", ["agent_id"], if_not_exists=True)
    op.create_index("ix_db_duckdb_tables_db_knowledgebase_id", "db_duckdb_tables", ["db_knowledgebase_id"], if_not_exists=True)
    op.create_index("ix_db_duckdb_tenant_agent", "db_duckdb_tables", ["tenant_id", "agent_id"], if_not_exists=True)
    op.create_index("ix_db_duckdb_tenant_kb", "db_duckdb_tables", ["tenant_id", "db_knowledgebase_id"], if_not_exists=True)

    op.execute("ALTER TABLE db_duckdb_tables ENABLE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS db_duckdb_tables_tenant_isolation ON db_duckdb_tables;")
    op.execute(
        "CREATE POLICY db_duckdb_tables_tenant_isolation ON db_duckdb_tables "
        "USING (tenant_id = NULLIF(current_setting('app.current_tenant', true), '')::uuid) "
        "WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant', true), '')::uuid);"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS db_duckdb_tables_tenant_isolation ON db_duckdb_tables;")
    op.execute("ALTER TABLE IF EXISTS db_duckdb_tables DISABLE ROW LEVEL SECURITY;")
    op.drop_table("db_duckdb_tables")
