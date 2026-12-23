"""Add Privacy Gateway Phase 2 tables with strict PostgreSQL RLS

Revision ID: d8e9f0a1b2c3
Revises: c7f8a9b0c1d2
Create Date: 2026-12-22 16:40:00.000000
"""

import os
import re

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

_SAFE_PG_ROLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

# revision identifiers, used by Alembic.
revision = "d8e9f0a1b2c3"
down_revision = "c7f8a9b0c1d2"
branch_labels = None
depends_on = None

_PRIVACY_RLS_TABLES = (
    "privacy_policies",
    "privacy_policy_versions",
    "privacy_mapping_sessions",
    "privacy_mapping_entries",
    "privacy_audit_events",
)


def upgrade() -> None:
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())

    # 1. privacy_policies
    if "privacy_policies" not in existing_tables:
        op.create_table(
            "privacy_policies",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("tenant_id", sa.UUID(), nullable=False),
            sa.Column("name", sa.String(length=150), nullable=False),
            sa.Column("description", sa.String(length=500), nullable=True),
            sa.Column("entity_type", sa.String(length=64), nullable=False, server_default="*"),
            sa.Column("entity_category", sa.String(length=32), nullable=True),
            sa.Column("sensitivity_level", sa.String(length=16), nullable=True),
            sa.Column("source_module", sa.String(length=64), nullable=False, server_default="*"),
            sa.Column("purpose", sa.String(length=64), nullable=False, server_default="*"),
            sa.Column("agent_id", sa.String(length=128), nullable=False, server_default="*"),
            sa.Column("user_role", sa.String(length=32), nullable=False, server_default="*"),
            sa.Column("action", sa.String(length=32), nullable=False),
            sa.Column("priority", sa.Integer(), nullable=False, server_default="100"),
            sa.Column("min_confidence", sa.Float(), nullable=True),
            sa.Column("current_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("is_mandatory", sa.Boolean(), nullable=False, server_default="false"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
            sa.Column(
                "conditions_json",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
                server_default=sa.text("'{}'::jsonb"),
            ),
            sa.Column("created_by", sa.UUID(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("tenant_id", "name", name="uq_privacy_policies_tenant_name"),
            sa.CheckConstraint(
                "action IN ('allow', 'mask', 'redact', 'tokenize', 'generalize', 'block', 'require_approval')",
                name="ck_privacy_policies_action",
            ),
        )
    op.create_index("ix_privacy_policies_tenant_id", "privacy_policies", ["tenant_id"], if_not_exists=True)
    op.create_index("ix_privacy_policies_is_active", "privacy_policies", ["is_active"], if_not_exists=True)
    op.create_index(
        "ix_privacy_policies_tenant_active_entity",
        "privacy_policies",
        ["tenant_id", "is_active", "entity_type"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_privacy_policies_tenant_context",
        "privacy_policies",
        ["tenant_id", "source_module", "purpose", "agent_id"],
        if_not_exists=True,
    )

    # 2. privacy_policy_versions
    if "privacy_policy_versions" not in existing_tables:
        op.create_table(
            "privacy_policy_versions",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("tenant_id", sa.UUID(), nullable=False),
            sa.Column("policy_id", sa.UUID(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("action", sa.String(length=32), nullable=False),
            sa.Column("priority", sa.Integer(), nullable=False),
            sa.Column("min_confidence", sa.Float(), nullable=True),
            sa.Column("is_mandatory", sa.Boolean(), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False),
            sa.Column("rule_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("changed_by", sa.UUID(), nullable=True),
            sa.Column("change_reason", sa.String(length=500), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["policy_id"], ["privacy_policies.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["changed_by"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("policy_id", "version", name="uq_privacy_policy_versions_policy_ver"),
        )
    op.create_index("ix_privacy_policy_versions_tenant_id", "privacy_policy_versions", ["tenant_id"], if_not_exists=True)
    op.create_index("ix_privacy_policy_versions_policy_id", "privacy_policy_versions", ["policy_id"], if_not_exists=True)
    op.create_index(
        "ix_privacy_policy_versions_tenant_policy",
        "privacy_policy_versions",
        ["tenant_id", "policy_id", "version"],
        if_not_exists=True,
    )

    # 3. privacy_mapping_sessions
    if "privacy_mapping_sessions" not in existing_tables:
        op.create_table(
            "privacy_mapping_sessions",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("tenant_id", sa.UUID(), nullable=False),
            sa.Column("user_id", sa.String(length=128), nullable=True),
            sa.Column("session_id", sa.String(length=128), nullable=True),
            sa.Column("agent_id", sa.String(length=128), nullable=True),
            sa.Column("request_id", sa.String(length=128), nullable=False),
            sa.Column("source_module", sa.String(length=64), nullable=False, server_default="standalone"),
            sa.Column("purpose", sa.String(length=64), nullable=False, server_default="llm_sanitization"),
            sa.Column("key_id", sa.String(length=64), nullable=False),
            sa.Column("wrapped_dek", sa.Text(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="active"),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("tenant_id", "request_id", name="uq_privacy_mapping_sessions_tenant_req"),
            sa.CheckConstraint(
                "status IN ('active', 'revoked', 'expired')",
                name="ck_privacy_mapping_sessions_status",
            ),
        )
    op.create_index("ix_privacy_mapping_sessions_tenant_id", "privacy_mapping_sessions", ["tenant_id"], if_not_exists=True)
    op.create_index("ix_privacy_mapping_sessions_user_id", "privacy_mapping_sessions", ["user_id"], if_not_exists=True)
    op.create_index("ix_privacy_mapping_sessions_session_id", "privacy_mapping_sessions", ["session_id"], if_not_exists=True)
    op.create_index("ix_privacy_mapping_sessions_agent_id", "privacy_mapping_sessions", ["agent_id"], if_not_exists=True)
    op.create_index("ix_privacy_mapping_sessions_request_id", "privacy_mapping_sessions", ["request_id"], if_not_exists=True)
    op.create_index("ix_privacy_mapping_sessions_status", "privacy_mapping_sessions", ["status"], if_not_exists=True)
    op.create_index("ix_privacy_mapping_sessions_expires_at", "privacy_mapping_sessions", ["expires_at"], if_not_exists=True)
    op.create_index(
        "ix_privacy_mapping_sessions_tenant_expires",
        "privacy_mapping_sessions",
        ["tenant_id", "expires_at"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_privacy_mapping_sessions_scope",
        "privacy_mapping_sessions",
        ["tenant_id", "user_id", "session_id", "agent_id"],
        if_not_exists=True,
    )

    # 4. privacy_mapping_entries
    if "privacy_mapping_entries" not in existing_tables:
        op.create_table(
            "privacy_mapping_entries",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("tenant_id", sa.UUID(), nullable=False),
            sa.Column("session_record_id", sa.UUID(), nullable=False),
            sa.Column("user_id", sa.String(length=128), nullable=True),
            sa.Column("session_id", sa.String(length=128), nullable=True),
            sa.Column("agent_id", sa.String(length=128), nullable=True),
            sa.Column("request_id", sa.String(length=128), nullable=False),
            sa.Column("placeholder", sa.String(length=128), nullable=False),
            sa.Column("value_hmac", sa.String(length=64), nullable=False),
            sa.Column("entity_type", sa.String(length=64), nullable=False),
            sa.Column("entity_category", sa.String(length=32), nullable=False),
            sa.Column("sensitivity_level", sa.String(length=16), nullable=False),
            sa.Column("restoration_policy", sa.String(length=32), nullable=False, server_default="eligible"),
            sa.Column("key_id", sa.String(length=64), nullable=False),
            sa.Column("ciphertext_b64", sa.Text(), nullable=False),
            sa.Column("occurrence_count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("is_revoked", sa.Boolean(), nullable=False, server_default="false"),
            sa.Column("is_replayed", sa.Boolean(), nullable=False, server_default="false"),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["session_record_id"], ["privacy_mapping_sessions.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "session_record_id",
                "placeholder",
                name="uq_privacy_mapping_entries_session_placeholder",
            ),
            sa.CheckConstraint(
                "lower(entity_category) != 'secret'",
                name="ck_privacy_mapping_entries_no_secret_category",
            ),
            sa.CheckConstraint(
                "upper(entity_type) NOT IN ("
                "'ACCESS_TOKEN', 'API_KEY', 'CLOUD_CREDENTIAL', "
                "'DB_CONNECTION_STRING', 'JWT_TOKEN', 'PASSWORD', 'PRIVATE_KEY'"
                ")",
                name="ck_privacy_mapping_entries_no_secret_entity_type",
            ),
            sa.CheckConstraint(
                "lower(restoration_policy) = 'eligible'",
                name="ck_privacy_mapping_entries_eligible_only",
            ),
        )
    op.create_index("ix_privacy_mapping_entries_tenant_id", "privacy_mapping_entries", ["tenant_id"], if_not_exists=True)
    op.create_index("ix_privacy_mapping_entries_session_record_id", "privacy_mapping_entries", ["session_record_id"], if_not_exists=True)
    op.create_index("ix_privacy_mapping_entries_expires_at", "privacy_mapping_entries", ["expires_at"], if_not_exists=True)
    op.create_index(
        "ix_privacy_mapping_entries_tenant_expires",
        "privacy_mapping_entries",
        ["tenant_id", "expires_at"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_privacy_mapping_entries_lookup",
        "privacy_mapping_entries",
        ["tenant_id", "request_id", "placeholder"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_privacy_mapping_entries_dedup",
        "privacy_mapping_entries",
        ["session_record_id", "entity_type", "value_hmac"],
        if_not_exists=True,
    )

    # 5. privacy_audit_events
    if "privacy_audit_events" not in existing_tables:
        op.create_table(
            "privacy_audit_events",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("tenant_id", sa.UUID(), nullable=False),
            sa.Column("user_id", sa.String(length=128), nullable=True),
            sa.Column("session_id", sa.String(length=128), nullable=True),
            sa.Column("agent_id", sa.String(length=128), nullable=True),
            sa.Column("request_id", sa.String(length=128), nullable=False),
            sa.Column("event_type", sa.String(length=48), nullable=False),
            sa.Column("policy_id", sa.UUID(), nullable=True),
            sa.Column("policy_version", sa.Integer(), nullable=True),
            sa.Column("entity_category", sa.String(length=32), nullable=True),
            sa.Column("entity_type", sa.String(length=64), nullable=True),
            sa.Column("action", sa.String(length=32), nullable=True),
            sa.Column("outcome", sa.String(length=32), nullable=False),
            sa.Column(
                "details_json",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
                server_default=sa.text("'{}'::jsonb"),
            ),
            sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
    op.create_index("ix_privacy_audit_events_tenant_id", "privacy_audit_events", ["tenant_id"], if_not_exists=True)
    op.create_index("ix_privacy_audit_events_user_id", "privacy_audit_events", ["user_id"], if_not_exists=True)
    op.create_index("ix_privacy_audit_events_request_id", "privacy_audit_events", ["request_id"], if_not_exists=True)
    op.create_index("ix_privacy_audit_events_event_type", "privacy_audit_events", ["event_type"], if_not_exists=True)
    op.create_index("ix_privacy_audit_events_occurred_at", "privacy_audit_events", ["occurred_at"], if_not_exists=True)
    op.create_index(
        "ix_privacy_audit_events_tenant_time",
        "privacy_audit_events",
        ["tenant_id", "occurred_at"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_privacy_audit_events_tenant_type_time",
        "privacy_audit_events",
        ["tenant_id", "event_type", "occurred_at"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_privacy_audit_events_tenant_request",
        "privacy_audit_events",
        ["tenant_id", "request_id"],
        if_not_exists=True,
    )

    # Enable & force PostgreSQL Row-Level Security on all 5 Privacy Gateway tables
    # Note: privacy_audit_events only permits tenant-scoped SELECT and INSERT under RLS
    # plus a statement-level BEFORE UPDATE OR DELETE trigger enforcing append-only records.
    for tbl in _PRIVACY_RLS_TABLES:
        op.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY;")
        op.execute(f"DROP POLICY IF EXISTS {tbl}_tenant_isolation ON {tbl};")
        op.execute(f"DROP POLICY IF EXISTS {tbl}_tenant_select ON {tbl};")
        op.execute(f"DROP POLICY IF EXISTS {tbl}_tenant_insert ON {tbl};")
        if tbl == "privacy_audit_events":
            op.execute(
                "CREATE POLICY privacy_audit_events_tenant_select ON privacy_audit_events "
                "FOR SELECT "
                "USING (tenant_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), '')::uuid, "
                "'00000000-0000-0000-0000-000000000000'));"
            )
            op.execute(
                "CREATE POLICY privacy_audit_events_tenant_insert ON privacy_audit_events "
                "FOR INSERT "
                "WITH CHECK (tenant_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), '')::uuid, "
                "'00000000-0000-0000-0000-000000000000'));"
            )
        else:
            op.execute(
                f"CREATE POLICY {tbl}_tenant_isolation ON {tbl} "
                "FOR ALL "
                "USING (tenant_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), '')::uuid, "
                "'00000000-0000-0000-0000-000000000000')) "
                "WITH CHECK (tenant_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), '')::uuid, "
                "'00000000-0000-0000-0000-000000000000'));"
            )

    op.execute("REVOKE ALL ON TABLE privacy_audit_events FROM PUBLIC;")
    op.execute(
        "REVOKE TRUNCATE, REFERENCES, TRIGGER ON TABLE "
        "privacy_policies, privacy_policy_versions, privacy_mapping_sessions, privacy_mapping_entries FROM PUBLIC;"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION pgw_reject_audit_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'privacy_audit_events is append-only; UPDATE, DELETE, and TRUNCATE are prohibited.'
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$;
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_privacy_audit_events_append_only ON privacy_audit_events;")
    op.execute("DROP TRIGGER IF EXISTS trg_privacy_audit_events_no_truncate ON privacy_audit_events;")
    op.execute(
        """
        CREATE TRIGGER trg_privacy_audit_events_append_only
        BEFORE UPDATE OR DELETE ON privacy_audit_events
        FOR EACH STATEMENT
        EXECUTE FUNCTION pgw_reject_audit_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_privacy_audit_events_no_truncate
        BEFORE TRUNCATE ON privacy_audit_events
        FOR EACH STATEMENT
        EXECUTE FUNCTION pgw_reject_audit_mutation();
        """
    )

    # Optionally apply least-privilege grants when POSTGRES_APP_ROLE identifies a separate runtime role
    app_role = (os.getenv("POSTGRES_APP_ROLE") or "").strip()
    if app_role and _SAFE_PG_ROLE_RE.fullmatch(app_role):
        role_row = bind.execute(
            sa.text("SELECT rolname FROM pg_roles WHERE rolname = :r AND rolname != current_user"),
            {"r": app_role},
        ).fetchone()
        if role_row is not None:
            quoted_role = f'"{app_role}"'
            op.execute(f"GRANT USAGE ON SCHEMA public TO {quoted_role};")
            op.execute(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE "
                "privacy_policies, privacy_policy_versions, privacy_mapping_sessions, privacy_mapping_entries "
                f"TO {quoted_role};"
            )
            op.execute(f"REVOKE ALL ON TABLE privacy_audit_events FROM {quoted_role};")
            op.execute(f"GRANT SELECT, INSERT ON TABLE privacy_audit_events TO {quoted_role};")


def downgrade() -> None:
    """Destructive schema rollback: take a verified retention backup before running."""
    op.execute("DROP TRIGGER IF EXISTS trg_privacy_audit_events_no_truncate ON privacy_audit_events;")
    op.execute("DROP TRIGGER IF EXISTS trg_privacy_audit_events_append_only ON privacy_audit_events;")
    op.execute("DROP FUNCTION IF EXISTS pgw_reject_audit_mutation();")
    for tbl in reversed(_PRIVACY_RLS_TABLES):
        op.execute(f"DROP POLICY IF EXISTS {tbl}_tenant_isolation ON {tbl};")
        op.execute(f"DROP POLICY IF EXISTS {tbl}_tenant_select ON {tbl};")
        op.execute(f"DROP POLICY IF EXISTS {tbl}_tenant_insert ON {tbl};")
        op.execute(f"ALTER TABLE IF EXISTS {tbl} NO FORCE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE IF EXISTS {tbl} DISABLE ROW LEVEL SECURITY;")

    op.drop_table("privacy_audit_events")
    op.drop_table("privacy_mapping_entries")
    op.drop_table("privacy_mapping_sessions")
    op.drop_table("privacy_policy_versions")
    op.drop_table("privacy_policies")
