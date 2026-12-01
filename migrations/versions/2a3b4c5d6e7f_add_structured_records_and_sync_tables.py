"""Add structured record mirror, sync checkpoints, runs, staging & RLS

Revision ID: 2a3b4c5d6e7f
Revises: 11e4011174da
Create Date: 2026-11-26 14:25:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from pgvector.sqlalchemy import Vector

# revision identifiers, used by Alembic.
revision = "2a3b4c5d6e7f"
down_revision = "11e4011174da"
branch_labels = None
depends_on = None

_EMBEDDING_DIM = 1024
_RLS_TABLES = (
    "db_sync_checkpoints",
    "db_sync_runs",
    "db_reconcile_stage",
    "db_structured_records",
)


def upgrade() -> None:
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())

    if "db_sync_checkpoints" not in existing_tables:
        op.create_table(
            "db_sync_checkpoints",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("tenant_id", sa.UUID(), nullable=False),
            sa.Column("db_knowledgebase_id", sa.UUID(), nullable=False),
            sa.Column("schema_name", sa.String(length=128), nullable=False, server_default="public"),
            sa.Column("table_name", sa.String(length=255), nullable=False),
            sa.Column("watermark_ts", sa.DateTime(timezone=True), nullable=True),
            sa.Column("watermark_pk", sa.Text(), nullable=True),
            sa.Column("overlap_window_seconds", sa.Integer(), nullable=False, server_default="300"),
            sa.Column("last_successful_sync_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_reconciliation_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("active_status", sa.String(length=32), nullable=False, server_default="idle"),
            sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["db_knowledgebase_id"], ["database_knowledgebases.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "tenant_id",
                "db_knowledgebase_id",
                "schema_name",
                "table_name",
                name="uq_db_sync_ckpt_target",
            ),
        )
    op.create_index("ix_db_sync_ckpt_tenant_id", "db_sync_checkpoints", ["tenant_id"], if_not_exists=True)
    op.create_index("ix_db_sync_ckpt_kb_id", "db_sync_checkpoints", ["db_knowledgebase_id"], if_not_exists=True)
    op.create_index("ix_db_sync_ckpt_tenant_kb", "db_sync_checkpoints", ["tenant_id", "db_knowledgebase_id"], if_not_exists=True)

    if "db_sync_runs" not in existing_tables:
        op.create_table(
            "db_sync_runs",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("tenant_id", sa.UUID(), nullable=False),
            sa.Column("db_knowledgebase_id", sa.UUID(), nullable=False),
            sa.Column("checkpoint_id", sa.UUID(), nullable=False),
            sa.Column("mode", sa.String(length=32), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="running"),
            sa.Column("rows_scanned", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("rows_inserted", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("rows_updated", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("rows_reembedded", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("rows_skipped_unchanged", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("rows_marked_deleted", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cursor_start", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("cursor_end", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("error_detail", sa.Text(), nullable=True),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["db_knowledgebase_id"], ["database_knowledgebases.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["checkpoint_id"], ["db_sync_checkpoints.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
    op.create_index("ix_db_sync_runs_tenant_id", "db_sync_runs", ["tenant_id"], if_not_exists=True)
    op.create_index("ix_db_sync_runs_kb_id", "db_sync_runs", ["db_knowledgebase_id"], if_not_exists=True)
    op.create_index("ix_db_sync_runs_ckpt_id", "db_sync_runs", ["checkpoint_id"], if_not_exists=True)
    op.create_index(
        "ix_db_sync_runs_tenant_kb_started",
        "db_sync_runs",
        ["tenant_id", "db_knowledgebase_id", "started_at"],
        if_not_exists=True,
    )

    if "db_reconcile_stage" not in existing_tables:
        op.create_table(
            "db_reconcile_stage",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("run_id", sa.UUID(), nullable=False),
            sa.Column("tenant_id", sa.UUID(), nullable=False),
            sa.Column("db_knowledgebase_id", sa.UUID(), nullable=False),
            sa.Column("schema_name", sa.String(length=128), nullable=False, server_default="public"),
            sa.Column("table_name", sa.String(length=255), nullable=False),
            sa.Column("source_pk", sa.Text(), nullable=False),
            sa.Column("source_modified_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("source_row_checksum", sa.String(length=64), nullable=False),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["db_knowledgebase_id"], ["database_knowledgebases.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
    op.create_index("ix_db_reconcile_stage_run_id", "db_reconcile_stage", ["run_id"], if_not_exists=True)
    op.create_index("ix_db_reconcile_stage_tenant_id", "db_reconcile_stage", ["tenant_id"], if_not_exists=True)
    op.create_index("ix_db_reconcile_stage_kb_id", "db_reconcile_stage", ["db_knowledgebase_id"], if_not_exists=True)
    op.create_index("ix_db_reconcile_stage_run_pk", "db_reconcile_stage", ["run_id", "source_pk"], if_not_exists=True)

    if "db_structured_records" not in existing_tables:
        op.create_table(
            "db_structured_records",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("tenant_id", sa.UUID(), nullable=False),
            sa.Column("db_knowledgebase_id", sa.UUID(), nullable=False),
            sa.Column("schema_name", sa.String(length=128), nullable=False, server_default="public"),
            sa.Column("table_name", sa.String(length=255), nullable=False),
            sa.Column("source_pk", sa.Text(), nullable=False),
            sa.Column("business_key", sa.String(length=255), nullable=False),
            sa.Column("record_type", sa.String(length=64), nullable=True),
            sa.Column("status_code", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("mapped_status", sa.String(length=128), nullable=False, server_default="Unknown"),
            sa.Column("is_resolved_status", sa.Boolean(), nullable=False, server_default="false"),
            sa.Column("effective_state", sa.String(length=64), nullable=False, server_default="UNKNOWN_STATUS_CODE"),
            sa.Column("resolution_quality", sa.String(length=64), nullable=False, server_default="EMPTY"),
            sa.Column("category", sa.String(length=128), nullable=True),
            sa.Column("sub_category", sa.String(length=128), nullable=True),
            sa.Column("sub_sub_category", sa.String(length=128), nullable=True),
            sa.Column("branch_code", sa.String(length=64), nullable=True),
            sa.Column("branch_name", sa.String(length=255), nullable=True),
            sa.Column("group_code", sa.String(length=128), nullable=True),
            sa.Column("priority_code", sa.String(length=64), nullable=True),
            sa.Column("company_code", sa.String(length=64), nullable=True),
            sa.Column("source_created_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("source_modified_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("source_resolved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("source_reopened_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("source_second_resolved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("normalized_subject", sa.Text(), nullable=False, server_default=""),
            sa.Column("normalized_description", sa.Text(), nullable=False, server_default=""),
            sa.Column("normalized_resolution", sa.Text(), nullable=False, server_default=""),
            sa.Column("structured_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
            sa.Column("embedding_text", sa.Text(), nullable=False, server_default=""),
            sa.Column("search_tsv", postgresql.TSVECTOR(), nullable=True),
            sa.Column("embedding", Vector(_EMBEDDING_DIM), nullable=True),
            sa.Column("semantic_hash", sa.String(length=64), nullable=False),
            sa.Column("fts_hash", sa.String(length=64), nullable=False),
            sa.Column("metadata_hash", sa.String(length=64), nullable=False),
            sa.Column("source_row_checksum", sa.String(length=64), nullable=False),
            sa.Column("embedding_model", sa.String(length=128), nullable=False, server_default="BAAI/bge-m3"),
            sa.Column("normalization_version", sa.String(length=32), nullable=False, server_default="v1"),
            sa.Column("status_mapping_version", sa.String(length=64), nullable=False, server_default="v1-provisional"),
            sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default="false"),
            sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["db_knowledgebase_id"], ["database_knowledgebases.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "tenant_id",
                "db_knowledgebase_id",
                "schema_name",
                "table_name",
                "source_pk",
                name="uq_db_struct_rec_source_pk",
            ),
        )
    op.create_index("ix_db_struct_rec_tenant_id", "db_structured_records", ["tenant_id"], if_not_exists=True)
    op.create_index("ix_db_struct_rec_kb_id", "db_structured_records", ["db_knowledgebase_id"], if_not_exists=True)
    op.create_index("ix_db_struct_rec_business_key", "db_structured_records", ["business_key"], if_not_exists=True)
    op.create_index("ix_db_struct_rec_semantic_hash", "db_structured_records", ["semantic_hash"], if_not_exists=True)
    op.create_index("ix_db_struct_rec_is_deleted", "db_structured_records", ["is_deleted"], if_not_exists=True)
    op.create_index("ix_db_struct_rec_tenant_kb_active", "db_structured_records", ["tenant_id", "db_knowledgebase_id", "is_deleted"], if_not_exists=True)
    op.create_index("ix_db_struct_rec_bkey", "db_structured_records", ["tenant_id", "db_knowledgebase_id", "business_key"], if_not_exists=True)
    op.create_index("ix_db_struct_rec_status", "db_structured_records", ["tenant_id", "db_knowledgebase_id", "status_code", "effective_state"], if_not_exists=True)
    op.create_index("ix_db_struct_rec_modified", "db_structured_records", ["tenant_id", "db_knowledgebase_id", "source_modified_at"], if_not_exists=True)

    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_db_struct_rec_search_tsv_gin "
        "ON db_structured_records USING gin (search_tsv);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_db_struct_rec_embedding_hnsw "
        "ON db_structured_records USING hnsw (embedding vector_cosine_ops) "
        "WITH (m = 16, ef_construction = 64);"
    )

    # Enable PostgreSQL Row-Level Security on all 4 multi-tenant tables
    for tbl in _RLS_TABLES:
        op.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY;")
        op.execute(f"DROP POLICY IF EXISTS {tbl}_tenant_isolation ON {tbl};")
        op.execute(
            f"CREATE POLICY {tbl}_tenant_isolation ON {tbl} "
            "USING (tenant_id = NULLIF(current_setting('app.current_tenant', true), '')::uuid) "
            "WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant', true), '')::uuid);"
        )


def downgrade() -> None:
    for tbl in reversed(_RLS_TABLES):
        op.execute(f"DROP POLICY IF EXISTS {tbl}_tenant_isolation ON {tbl};")
        op.execute(f"ALTER TABLE IF EXISTS {tbl} DISABLE ROW LEVEL SECURITY;")

    op.execute("DROP INDEX IF EXISTS ix_db_struct_rec_embedding_hnsw;")
    op.execute("DROP INDEX IF EXISTS ix_db_struct_rec_search_tsv_gin;")
    op.drop_table("db_structured_records")
    op.drop_table("db_reconcile_stage")
    op.drop_table("db_sync_runs")
    op.drop_table("db_sync_checkpoints")
