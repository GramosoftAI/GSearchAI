"""Async PostgreSQL database setup with Row-Level Security (RLS) support"""



from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker

from sqlalchemy.pool import NullPool

from sqlalchemy.exc import SQLAlchemyError

from sqlalchemy import event, text

from fastapi import Request

from contextlib import asynccontextmanager

import logging

import re

from typing import Any, Dict, Optional

from uuid import UUID



from .config import get_settings



logger = logging.getLogger(__name__)



settings = get_settings()



# ============= ENGINE CREATION =============

engine = create_async_engine(

    settings.database_url,

    echo=settings.postgres_echo,  # Log SQL in debug mode


    pool_size=20,
    max_overflow=40,
    pool_pre_ping=True,  # Proactively ping connection before using to prevent InterfaceError
    pool_recycle=settings.postgres_pool_recycle,  # Recycle connections


    connect_args={
        "server_settings": {
            # Enable connection statement for every session
            "application_name": f"{settings.app_name}/{settings.app_version}",
            "jit": "off",  # Disable JIT for consistent performance
        },
        "timeout": 30,
        "command_timeout": 60,
        "ssl": False if settings.postgres_host in ("localhost", "127.0.0.1") else None,
    },
)



# ============= SESSION FACTORY =============

AsyncSessionLocal = async_sessionmaker(

    engine,

    class_=AsyncSession,

    expire_on_commit=False,  # Don't expire objects after commit

    autoflush=False,  # Explicit flush control

    autocommit=False,

)





def _validate_tenant_uuid(tenant_id: object) -> str:
    """Validate and normalize a tenant UUID for PostgreSQL RLS GUC binding."""
    return str(UUID(str(tenant_id)))


def _attach_tenant_rls_hook(session: AsyncSession, validated_tenant_id: str):
    """Ensure every transaction begun on `session` sets transaction-local `app.current_tenant`."""

    def _apply_tenant_on_begin(_sync_session, _tx, connection):
        connection.execute(
            text("SELECT set_config('app.current_tenant', :tenant_id, true)"),
            {"tenant_id": validated_tenant_id},
        )

    event.listen(session.sync_session, "after_begin", _apply_tenant_on_begin)
    return _apply_tenant_on_begin


async def get_db(request: Request) -> AsyncSession:

    """

    FastAPI dependency to get async database session WITH TENANT CONTEXT.



    CRITICAL:

    1. Extracts tenant_id from request.state (set by TenantContextMiddleware)

    2. Sets PostgreSQL app.current_tenant for RLS enforcement

    3. Fails hard if tenant_id missing (no fallback)



    This MUST run in request context. Dependency injection from FastAPI routes.



    Usage in routes (PROTECTED ROUTES ONLY):

        @router.get("/")

        async def my_endpoint(db: AsyncSession = Depends(get_db)):

            # db now has RLS enforced for this tenant

            pass

    """

    from fastapi import HTTPException, status



    # ============= HARD FAIL IF TENANT MISSING =============

    tenant_id = getattr(request.state, "tenant_id", None)

    if not tenant_id:

        logger.critical(f"Request missing tenant_id: {request.url.path}")

        raise HTTPException(

            status_code=status.HTTP_401_UNAUTHORIZED,

            detail="Request context missing tenant information. This is a critical security violation.",

        )



    validated_tid = _validate_tenant_uuid(tenant_id)

    async with AsyncSessionLocal() as session:

        rls_hook = _attach_tenant_rls_hook(session, validated_tid)

        try:

            # ============= SET TENANT CONTEXT FOR RLS =============

            # Bind PostgreSQL app.current_tenant locally to the active transaction (`is_local=true`)
            # and re-bind via `after_begin` if subsequent transactions start on the same session.
            # This prevents stale tenant identity from leaking across pooled connections.

            await session.execute(

                text("SELECT set_config('app.current_tenant', :tenant_id, true)"),

                {"tenant_id": validated_tid}

            )



            yield session

            await session.commit()

        except BaseException as e:
            import anyio
            try:
                with anyio.CancelScope(shield=True):
                    await session.rollback()
            except Exception:
                pass
            logger.error(f"Database error for tenant {tenant_id}: {e}")
            raise
        finally:
            import anyio
            if event.contains(session.sync_session, "after_begin", rls_hook):
                event.remove(session.sync_session, "after_begin", rls_hook)
            try:
                with anyio.CancelScope(shield=True):
                    await session.close()
            except Exception:
                pass





async def get_db_public() -> AsyncSession:

    """

    FastAPI dependency to get async database session WITHOUT TENANT CONTEXT.



    Use this for PUBLIC routes that don't require authentication:

    - POST /api/v1/auth/register

    - POST /api/v1/auth/login

    - Other public endpoints



    This session does NOT set app.current_tenant, so:

    - RLS policies will NOT filter by tenant

    - Queries can access data from ALL tenants

    - Routes must manually enforce tenant isolation if needed



    IMPORTANT: Only use for truly public routes!

    """

    async with AsyncSessionLocal() as session:

        try:

            # Explicitly clear any legacy session-level tenant state on checkout
            await session.execute(text("SELECT set_config('app.current_tenant', '', false)"))

            yield session

            await session.commit()

        except BaseException as e:
            import anyio
            try:
                with anyio.CancelScope(shield=True):
                    await session.rollback()
            except Exception:
                pass
            logger.error(f"Database error (public route): {e}")
            raise
        finally:
            import anyio
            try:
                with anyio.CancelScope(shield=True):
                    await session.close()
            except Exception:
                pass





async def _get_db_with_tenant(tenant_id: str) -> AsyncSession:

    """Internal generator for database session with explicit tenant_id."""

    validated_tid = _validate_tenant_uuid(tenant_id)

    async with AsyncSessionLocal() as session:

        rls_hook = _attach_tenant_rls_hook(session, validated_tid)

        try:

            # Set transaction-local tenant context for RLS (`is_local=true`) cleanly across commits

            await session.execute(

                text("SELECT set_config('app.current_tenant', :tenant_id, true)"),

                {"tenant_id": validated_tid}

            )

            yield session
            await session.commit()
        except BaseException as e:
            import anyio
            try:
                with anyio.CancelScope(shield=True):
                    await session.rollback()
            except Exception:
                pass
            raise
        finally:
            import anyio
            if event.contains(session.sync_session, "after_begin", rls_hook):
                event.remove(session.sync_session, "after_begin", rls_hook)
            try:
                with anyio.CancelScope(shield=True):
                    await session.close()
            except Exception:
                pass





get_db_with_tenant = asynccontextmanager(_get_db_with_tenant)

PRIVACY_RLS_TABLES = (
    "privacy_policies",
    "privacy_policy_versions",
    "privacy_mapping_sessions",
    "privacy_mapping_entries",
    "privacy_audit_events",
)

_PG_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def _validate_pg_identifier(ident: str) -> str:
    """Strictly validate PostgreSQL identifier (role/table name) before DDL interpolation."""
    if not isinstance(ident, str) or not _PG_IDENT_RE.fullmatch(ident):
        raise ValueError(f"Unsafe or invalid PostgreSQL identifier: {ident!r}")
    return ident


async def restrict_privacy_table_privileges(conn, app_role: str) -> None:
    """Enforce least-privilege grants for a non-superuser runtime DB role on Privacy Gateway tables.

    - Mutable privacy tables allow only SELECT, INSERT, UPDATE, DELETE (no TRUNCATE).
    - Append-only `privacy_audit_events` allows ONLY SELECT and INSERT (no UPDATE, DELETE, TRUNCATE).
    """
    safe_role = _validate_pg_identifier(app_role)
    quoted_role = f'"{safe_role}"'
    mutable_tables = ", ".join(t for t in PRIVACY_RLS_TABLES if t != "privacy_audit_events")
    await conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {quoted_role}"))
    await conn.execute(text(f"REVOKE ALL ON TABLE {mutable_tables} FROM {quoted_role}"))
    await conn.execute(
        text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {mutable_tables} TO {quoted_role}")
    )
    await conn.execute(text("REVOKE ALL ON TABLE privacy_audit_events FROM PUBLIC"))
    await conn.execute(text(f"REVOKE ALL ON TABLE privacy_audit_events FROM {quoted_role}"))
    await conn.execute(
        text(f"GRANT SELECT, INSERT ON TABLE privacy_audit_events TO {quoted_role}")
    )


async def verify_runtime_database_role(
    conn=None,
    *,
    strict: Optional[bool] = None,
) -> Dict[str, Any]:
    """Inspect active PostgreSQL runtime role (`current_user`) for unsafe SUPERUSER/BYPASSRLS flags.

    Never weakens RLS or alters credentials automatically. In strict mode (production with
    persistent mappings enabled, or `postgres_require_non_superuser=True`), startup fails closed
    when an unsafe role is detected so migrations stay separated on a privileged role while
    runtime connections use a `NOSUPERUSER NOBYPASSRLS` role.
    """
    async def _inspect(active_conn) -> Dict[str, Any]:
        row = (
            await active_conn.execute(
                text(
                    "SELECT current_user, r.rolsuper, r.rolbypassrls "
                    "FROM pg_roles r WHERE r.rolname = current_user"
                )
            )
        ).fetchone()
        if row is None:
            raise RuntimeError("Unable to inspect current PostgreSQL runtime role in pg_roles.")
        role_name = str(row[0])
        is_super = bool(row[1])
        has_bypass = bool(row[2])
        return {
            "role": role_name,
            "is_superuser": is_super,
            "has_bypassrls": has_bypass,
            "rls_safe": not (is_super or has_bypass),
        }

    if conn is not None:
        info = await _inspect(conn)
    else:
        async with engine.begin() as owned_conn:
            info = await _inspect(owned_conn)

    if strict is None:
        strict_mode = bool(
            getattr(settings, "postgres_require_non_superuser", False)
            or (
                str(getattr(settings, "app_env", "")).lower() == "production"
                and bool(getattr(settings, "privacy_gateway_persistent_mappings_enabled", False))
            )
        )
    else:
        strict_mode = bool(strict)

    if not info["rls_safe"]:
        diag = (
            f"UNSAFE PostgreSQL runtime role '{info['role']}' detected "
            f"(SUPERUSER={info['is_superuser']}, BYPASSRLS={info['has_bypassrls']}). "
            "Superuser/BYPASSRLS roles bypass PostgreSQL RLS! Configure runtime connections with a "
            "dedicated NOSUPERUSER NOBYPASSRLS role (`POSTGRES_USER`) while reserving a separate "
            "privileged role (`POSTGRES_MIGRATION_USER`) exclusively for Alembic migrations."
        )
        logger.critical(diag)
        if strict_mode:
            raise RuntimeError(diag)
    else:
        logger.info(
            "PostgreSQL runtime role '%s' verified NOSUPERUSER NOBYPASSRLS (RLS-enforced).",
            info["role"],
        )
    return info


async def enforce_rls_on_tables(conn, tables) -> None:
    """Enable RLS (and FORCE RLS + append-only audit protections for `privacy_*`) failing closed on error."""
    for table in tables:
        try:
            await conn.execute(text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
            if table.startswith("privacy_"):
                await conn.execute(text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
            logger.debug(f" RLS enabled on {table}")
        except Exception as e:
            logger.error(f" CRITICAL: Enabling/Forcing RLS FAILED on {table}: {e}")
            raise RuntimeError(
                f"RLS enable/force FAILED on {table}. "
                f"Application cannot start without RLS enforcement. Error: {e}"
            ) from e

        if table == "privacy_audit_events":
            try:
                await conn.execute(
                    text("DROP POLICY IF EXISTS privacy_audit_events_tenant_isolation ON privacy_audit_events")
                )
                await conn.execute(
                    text("DROP POLICY IF EXISTS privacy_audit_events_tenant_select ON privacy_audit_events")
                )
                await conn.execute(
                    text("DROP POLICY IF EXISTS privacy_audit_events_tenant_insert ON privacy_audit_events")
                )
                await conn.execute(text(
                    "CREATE POLICY privacy_audit_events_tenant_select ON privacy_audit_events "
                    "FOR SELECT USING ("
                    "tenant_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), '')::uuid, "
                    "'00000000-0000-0000-0000-000000000000'))"
                ))
                await conn.execute(text(
                    "CREATE POLICY privacy_audit_events_tenant_insert ON privacy_audit_events "
                    "FOR INSERT WITH CHECK ("
                    "tenant_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), '')::uuid, "
                    "'00000000-0000-0000-0000-000000000000'))"
                ))
                await conn.execute(text("REVOKE ALL ON TABLE privacy_audit_events FROM PUBLIC"))
                await conn.execute(text(
                    "CREATE OR REPLACE FUNCTION pgw_reject_audit_mutation() RETURNS trigger AS $$ "
                    "BEGIN RAISE EXCEPTION 'privacy_audit_events is append-only; UPDATE, DELETE, and TRUNCATE are prohibited.' "
                    "USING ERRCODE = 'insufficient_privilege'; END; $$ LANGUAGE plpgsql;"
                ))
                await conn.execute(text(
                    "DROP TRIGGER IF EXISTS trg_privacy_audit_events_append_only ON privacy_audit_events"
                ))
                await conn.execute(text(
                    "DROP TRIGGER IF EXISTS trg_privacy_audit_events_no_truncate ON privacy_audit_events"
                ))
                await conn.execute(text(
                    "CREATE TRIGGER trg_privacy_audit_events_append_only "
                    "BEFORE UPDATE OR DELETE ON privacy_audit_events "
                    "FOR EACH STATEMENT EXECUTE FUNCTION pgw_reject_audit_mutation();"
                ))
                await conn.execute(text(
                    "CREATE TRIGGER trg_privacy_audit_events_no_truncate "
                    "BEFORE TRUNCATE ON privacy_audit_events "
                    "FOR EACH STATEMENT EXECUTE FUNCTION pgw_reject_audit_mutation();"
                ))
                logger.debug(" Append-only RLS and UPDATE/DELETE/TRUNCATE triggers verified on privacy_audit_events")
            except Exception as e:
                logger.error(f" CRITICAL: Failed to enforce append-only RLS on {table}: {e}")
                raise RuntimeError(
                    f"Append-only audit RLS creation FAILED on {table}. "
                    f"Application cannot start. Error: {e}"
                ) from e
            continue

        await conn.execute(text(f"DROP POLICY IF EXISTS {table}_tenant_isolation ON {table}"))
        tenant_guard = (
            "tenant_id IS NULL OR " if table == "personalities" else ""
        ) + "tenant_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), '')::uuid, '00000000-0000-0000-0000-000000000000')"
        create_policy = f"""
        CREATE POLICY {table}_tenant_isolation ON {table}
        FOR ALL
        USING ({tenant_guard})
        WITH CHECK ({tenant_guard})
        """
        try:
            await conn.execute(text(create_policy))
            logger.debug(f" RLS policy created on {table}")
        except Exception as e:
            logger.error(f" CRITICAL: Failed to create RLS policy on {table}: {e}")
            raise RuntimeError(
                f"RLS policy creation FAILED on {table}. "
                f"Application cannot start without RLS enforcement. Error: {e}"
            ) from e





async def init_rls_policies():

    """

    CRITICAL: Enable RLS on all tenant-scoped tables and create policies.



    This MUST succeed for the application to run.

    If RLS is not properly enabled, the app will NOT START.



    This function is:

    - Idempotent (safe to call multiple times)

    - Automatic (called during startup, no manual steps)

    - Verified (checks that RLS is actually enabled)



    RLS Enforcement Strategy:

    1. ENABLE ROW LEVEL SECURITY on table

    2. CREATE POLICY that filters by app.current_tenant

    3. VERIFY that it worked

    4. FAIL startup if anything was wrong



    NOTE: Different tables have different column names:

    - 'tenants' table uses 'id' (the tenant itself)

    - All other tables use 'tenant_id' (FK to tenants.id)

    """



    tables_with_rls = [

        "users",

        "api_keys",

        "agents",

        "knowledge_bases",

        "token_blacklist",

        "chat_sessions",

        "chat_messages",

        "personalities",

        "document_chunks",

        "processing_jobs",
        "document_table_rows",
        "analytics_query_log",
        "analytics_query_logs",
        "analytics_summaries",
        "document_entities",
        "document_sections",
        "document_ingestion_runs",
        "widget_customizations",
        "password_reset_tokens",
        "database_knowledgebases",
        "db_schema_snapshots",
        "db_schema_embeddings",
        "schema_doc_jobs",
        "schema_doc_tables",
        "schema_doc_columns",
        "schema_doc_examples",
        "schema_doc_embeddings",
        "db_sync_checkpoints",
        "db_sync_runs",
        "db_reconcile_stage",
        "db_structured_records",
        "db_duckdb_tables",
        "db_kb_chat_sessions",
        "db_kb_chat_messages",
        "k2b_semantic_metrics",
        "k2b_unmatched_terms",
        "k2b_value_aliases",
        "user_profiles",
        "website_plugin_services",
        "website_plugin_sessions",
        "website_plugin_audit_logs",
        "privacy_policies",
        "privacy_policy_versions",
        "privacy_mapping_sessions",
        "privacy_mapping_entries",
        "privacy_audit_events",
    ]



    async with engine.begin() as conn:

        try:

            logger.debug(

                f"Starting RLS policy creation for {len(tables_with_rls) + 1} tables..."

            )



            # ============= ENABLE RLS ON TENANTS TABLE (SPECIAL CASE) =============

            # Tenants table stores tenant data - filter by 'id', not 'tenant_id'

            logger.debug(" Processing 'tenants' table (uses 'id' for filtering)...")

            try:

                await conn.execute(

                    text("ALTER TABLE tenants ENABLE ROW LEVEL SECURITY")

                )

                logger.debug(f"   RLS enabled on tenants")

            except Exception as e:

                if "already enabled" not in str(e).lower():

                    logger.error(f" CRITICAL: Enabling RLS failed on tenants: {e}")

                    raise RuntimeError(f"RLS enable FAILED on tenants: {e}") from e



            # Drop existing policy

            try:

                await conn.execute(

                    text("DROP POLICY IF EXISTS tenants_tenant_isolation ON tenants")

                )

            except:

                pass



            # Tenants RLS policy: allow access only to your own tenant record

            create_policy = f"""

            CREATE POLICY tenants_tenant_isolation ON tenants

            FOR ALL

            USING (id = COALESCE(NULLIF(current_setting('app.current_tenant', true), '')::uuid, '00000000-0000-0000-0000-000000000000'))

            WITH CHECK (id = COALESCE(NULLIF(current_setting('app.current_tenant', true), '')::uuid, '00000000-0000-0000-0000-000000000000'))

            """

            try:

                await conn.execute(text(create_policy))

                logger.debug(f" RLS policy created on tenants")

            except Exception as e:

                logger.error(

                    f" CRITICAL: Failed to create RLS policy on tenants: {e}"

                )

                raise RuntimeError(

                    f"RLS policy creation FAILED on tenants. "

                    f"Application cannot start without RLS enforcement. Error: {e}"

                )



            # ============= ENABLE RLS ON OTHER TABLES =============
            await enforce_rls_on_tables(conn, tables_with_rls)



            logger.info(" RLS policies created/updated on all tables")



        except Exception as e:

            logger.error(f" CRITICAL RLS INITIALIZATION FAILED: {e}")

            raise RuntimeError(

                f"RLS initialization failed. Application cannot start. Error: {e}"

            )





async def verify_rls_enabled():

    """

    CRITICAL: Verify that RLS is actually enabled on all tables.



    This runs AFTER init_rls_policies to confirm everything worked.

    If any table doesn't have RLS, the app will FAIL TO START.



    This prevents any data leakage from misconfiguration.

    """



    required_tables = [

        "tenants",

        "users",

        "api_keys",

        "agents",

        "knowledge_bases",

        "token_blacklist",

        "chat_sessions",

        "chat_messages",

        "personalities",

        "document_chunks",

        "processing_jobs",
        "document_table_rows",
        "analytics_query_log",
        "analytics_query_logs",
        "analytics_summaries",
        "document_entities",
        "document_sections",
        "document_ingestion_runs",
        "widget_customizations",
        "password_reset_tokens",
        "database_knowledgebases",
        "db_schema_snapshots",
        "db_sync_checkpoints",
        "db_sync_runs",
        "db_reconcile_stage",
        "db_structured_records",
        "db_duckdb_tables",
        "db_kb_chat_sessions",
        "db_kb_chat_messages",
        "k2b_semantic_metrics",
        "k2b_unmatched_terms",
        "k2b_value_aliases",
        "user_profiles",
        "website_plugin_services",
        "website_plugin_sessions",
        "website_plugin_audit_logs",
        "privacy_policies",
        "privacy_policy_versions",
        "privacy_mapping_sessions",
        "privacy_mapping_entries",
        "privacy_audit_events",
    ]



    async with engine.begin() as conn:

        try:

            # Query PostgreSQL system catalogs directly for both relrowsecurity and relforcerowsecurity

            query = """

            SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity

            FROM pg_class c

            JOIN pg_namespace n ON n.oid = c.relnamespace

            WHERE n.nspname = 'public'

              AND c.relkind IN ('r', 'p')

              AND c.relname = ANY(:tables)

            """



            result = await conn.execute(text(query), {"tables": required_tables})

            rows = result.fetchall()



            found_tables = {row[0]: (bool(row[1]), bool(row[2])) for row in rows}



            # Check that RLS is enabled (and FORCED for privacy_* tables) on all required tables

            for table in required_tables:

                if table not in found_tables:

                    logger.warning(

                        f"  Table {table} does not exist yet (will be created later)"

                    )

                    continue



                rls_enabled, force_rls_enabled = found_tables[table]

                if not rls_enabled:

                    logger.error(f" CRITICAL: RLS NOT ENABLED on {table}")

                    raise RuntimeError(

                        f"RLS verification FAILED: {table} does not have RLS enabled. "

                        f"Application cannot start. Run init_rls_policies() to fix."

                    )

                if table.startswith("privacy_") and not force_rls_enabled:

                    logger.error(f" CRITICAL: FORCE RLS NOT ENABLED on {table}")

                    raise RuntimeError(

                        f"FORCE RLS verification FAILED: {table} does not have relforcerowsecurity=true. "

                        f"Application cannot start. Run init_rls_policies() to fix."

                    )

                logger.debug(f" RLS verified on {table}")

            if "privacy_audit_events" in found_tables:

                trg_res = await conn.execute(text(
                    "SELECT t.tgname, t.tgenabled "
                    "FROM pg_trigger t "
                    "JOIN pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' "
                    "AND c.relname = 'privacy_audit_events' "
                    "AND t.tgname IN ('trg_privacy_audit_events_append_only', 'trg_privacy_audit_events_no_truncate') "
                    "AND NOT t.tgisinternal"
                ))
                trg_map = {str(r[0]): str(r[1]) for r in trg_res.fetchall()}
                for required_trg in (
                    "trg_privacy_audit_events_append_only",
                    "trg_privacy_audit_events_no_truncate",
                ):
                    if required_trg not in trg_map or trg_map[required_trg] == "D":
                        raise RuntimeError(
                            f"RLS verification FAILED: privacy_audit_events trigger '{required_trg}' missing or disabled."
                        )

            await verify_runtime_database_role(conn)

            logger.info(" RLS verification PASSED - all tables protected")

            return True



        except Exception as e:

            logger.error(f" RLS VERIFICATION FAILED: {e}")

            raise RuntimeError(f"RLS verification failed: {e}")





async def init_db():

    """

    Initialize database on startup.



    CRITICAL STARTUP SEQUENCE:

    1. Import all models to register them with SQLAlchemy metadata

    2. Create tables (create_all)

    3. Enable RLS on all tables (AUTOMATIC, not manual)

    4. Verify RLS is properly enabled (MUST PASS or app fails)



    If ANY STEP FAILS, application will NOT START.

    This prevents accidental data leakage from misconfiguration.



    IMPORTANT: Only resets schema if reset_db_on_start=True (development only)

    """

    try:

        # Import all models to register them with SQLAlchemy metadata

        # CRITICAL: Must do this before create_all() call

        from ..models.base import Base

        from ..modules.auth.models import User, Tenant, APIKey, TokenBlacklist, PasswordResetToken, RegistrationOTP

        from ..modules.agents.models import Agent

        from ..modules.knowledge_bases.models import KnowledgeBase, DatabaseConnection, DocumentChunk, DocumentTableRow, DocumentEntity, DocumentSection, DocumentIngestionRun

        from ..modules.chats.models import ChatSession, ChatMessage

        from ..modules.personalities.models import Personality

        from ..modules.profile.models import UserProfile

        from ..modules.connectors.google.models import GmailMessage, GmailSyncState
        from ..modules.jobs.models import ProcessingJob
        from ..modules.Embed.models import (
            WidgetCustomization,
            WidgetEmbedConfig,
            WidgetEmbedConfigHistory,
            WebsitePluginService,
            WebsitePluginSession,
            WebsitePluginAuditLog,
        )
        from ..modules.analytics.models import AnalyticsSummary, AnalyticsQueryLog as ChatAnalyticsQueryLog, AppErrorLog, LLMStageUsageLog
        from ..modules.database_knowledgebase.models import (
            DatabaseKnowledgebase,
            DatabaseSchemaSnapshot,
            DatabaseSchemaEmbedding,
            KBUserMapping,
            KBTableAlias,
            KBColumnAlias,
            DBKBColumnMasking,
            KBSemanticMetric,
            KBUnmatchedTerm,
            DBSyncCheckpoint,
            DBSyncRun,
            DBReconcileStage,
            DBStructuredRecord,
            DBDuckDBTable,
            DBKBChatSession,
            DBKBChatMessage,
        )
        from ..modules.privacy_gateway.models import (
            PrivacyPolicyModel,
            PrivacyPolicyVersionModel,
            PrivacyMappingSessionModel,
            PrivacyMappingEntryModel,
            PrivacyAuditEventModel,
        )
        try:
            from ..memory.app.schema.database import EpisodicMemory, UserPreference, init_db as init_memory_db
            await init_memory_db()
        except Exception as mem_init_err:
            logger.warning(f"Memory DB init attempt in main database.py notice: {mem_init_err}")

        logger.debug("All models imported and registered")



        # Step 0.5: CONDITIONALLY clean up database schema (development only)

        if settings.reset_db_on_start:

            async with engine.begin() as conn:

                try:

                    # Get all tables

                    result = await conn.execute(

                        text(

                            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"

                        )

                    )

                    tables = [row[0] for row in result.fetchall()]

                    if "knowledge_bases" in tables and settings.reset_s3_on_start:
                        try:
                            kb_result = await conn.execute(
                                text("SELECT s3_path, parsed_path FROM knowledge_bases")
                            )
                            s3_urls = []
                            for r in kb_result.fetchall():
                                if r[0]:
                                    s3_urls.append(r[0])
                                if r[1]:
                                    s3_urls.append(r[1])
                            if s3_urls:
                                logger.info(f"[STARTUP] Found {len(s3_urls)} S3 files to delete on reset")
                                from .s3 import S3StorageService
                                s3_service = S3StorageService()
                                for url in s3_urls:
                                    try:
                                        await s3_service.delete_file_by_url(url)
                                    except Exception as s3_err:
                                        logger.warning(f"Failed to delete S3 file {url}: {s3_err}")
                        except Exception as s3_fetch_err:
                            logger.warning(f"Could not fetch or delete S3 files: {s3_fetch_err}")

                    if tables:

                        logger.debug(f"Found {len(tables)} tables to drop")

                        # Drop all tables (CASCADE handles dependencies)

                        for table in tables:

                            try:

                                await conn.execute(

                                    text(f"DROP TABLE IF EXISTS {table} CASCADE")

                                )

                                logger.debug(f"Dropped table {table}")

                            except Exception as e:

                                logger.warning(f"Could not drop table {table}: {e}")

                        logger.info(" All tables dropped")

                except Exception as e:

                    logger.warning(f"Could not clean up schema: {e}")

        else:

            logger.info("  Skipping schema reset (reset_db_on_start=False)")



        # Step 1: Create tables

        logger.info(" Creating database tables...")

        logger.debug(f"Registered models: {list(Base.metadata.tables.keys())}")

        async with engine.begin() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
            # Ensure generated column SQL functions exist before create_all
            await conn.execute(text("""
                CREATE OR REPLACE FUNCTION kb2_schema_docs_generate_tsv(title text, body text, aliases text[])
                RETURNS tsvector
                LANGUAGE sql
                IMMUTABLE
                AS $$
                    SELECT to_tsvector('simple',
                        coalesce(title, '') || ' ' ||
                        coalesce(body, '') || ' ' ||
                        coalesce(array_to_string(aliases, ' '), '')
                    );
                $$;
            """))
            # Create tables first if they don't exist
            await conn.run_sync(Base.metadata.create_all)

        # Run vector column check in separate transaction (only if needed to avoid startup delays/locks)
        async with engine.begin() as conn:
            try:
                check_type = await conn.execute(
                    text("SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = 'document_chunks'::regclass AND attname = 'embedding_bge';")
                )
                curr_type = check_type.scalar()
                target_type = f"vector({settings.embedding_dimension})"
                if curr_type and curr_type != target_type:
                    logger.info(f"Migrating document_chunks.embedding_bge from {curr_type} to {target_type}...")
                    # Must drop indexes referencing embedding_bge before altering vector dimensions
                    await conn.execute(text("DROP INDEX IF EXISTS idx_chunks_embedding_bge_hnsw CASCADE;"))
                    await conn.execute(text("DROP INDEX IF EXISTS idx_doc_chunks_embedding_hnsw CASCADE;"))
                    await conn.execute(text("DROP INDEX IF EXISTS idx_doc_chunks_bge CASCADE;"))
                    await conn.execute(text("DROP INDEX IF EXISTS idx_chunks_embedding_hnsw CASCADE;"))
                    await conn.execute(
                        text(f"ALTER TABLE document_chunks ALTER COLUMN embedding_bge TYPE {target_type};")
                    )
                else:
                    logger.debug(f"document_chunks.embedding_bge verified as {target_type}")
            except Exception as e:
                logger.warning(f"Vector column type check notice: {e}")

        async with engine.begin() as conn:
            # Auto-migrate document_chunks columns
            await conn.execute(text("ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS section VARCHAR(255)"))
            await conn.execute(text("ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS metadata_json JSONB"))
            await conn.execute(text("ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS embedding_bge vector(1024)"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chunks_kb_section ON document_chunks(kb_id, section)"))
            # Run migration to add file_hash to knowledge_bases table if not present in older databases
            await conn.execute(text("ALTER TABLE knowledge_bases ADD COLUMN IF NOT EXISTS file_hash VARCHAR(64)"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_kbs_file_hash ON knowledge_bases(file_hash)"))

            # Auto-migrate document_chunks indexes
            await conn.execute(text("DROP INDEX IF EXISTS idx_chunks_search_vector_gin;"))
            await conn.execute(text("ALTER TABLE document_chunks DROP COLUMN IF EXISTS search_vector;"))
            await conn.execute(text("ALTER TABLE document_chunks DROP COLUMN IF EXISTS language;"))
            await conn.execute(text("ALTER TABLE knowledge_bases DROP COLUMN IF EXISTS language;"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_chunks_tenant_kb ON document_chunks (tenant_id, kb_id);"))

            # Auto-migrate database_knowledgebases & db_schema_snapshots columns
            await conn.execute(text("ALTER TABLE database_knowledgebases ADD COLUMN IF NOT EXISTS settings JSONB DEFAULT '{}' NOT NULL"))
            await conn.execute(text("ALTER TABLE db_schema_snapshots ADD COLUMN IF NOT EXISTS semantic_profile_status VARCHAR(20)"))
            await conn.execute(text("ALTER TABLE db_schema_snapshots ADD COLUMN IF NOT EXISTS relationship_count INTEGER DEFAULT 0 NOT NULL"))
            await conn.execute(text("ALTER TABLE db_schema_snapshots ADD COLUMN IF NOT EXISTS column_count INTEGER DEFAULT 0 NOT NULL"))
            await conn.execute(text("ALTER TABLE db_schema_snapshots ADD COLUMN IF NOT EXISTS table_count INTEGER DEFAULT 0 NOT NULL"))

            # Auto-migrate db_kb_chat_sessions & db_kb_chat_messages columns
            await conn.execute(text("ALTER TABLE db_kb_chat_sessions ADD COLUMN IF NOT EXISTS message_count INTEGER DEFAULT 0 NOT NULL"))
            await conn.execute(text("ALTER TABLE db_kb_chat_sessions ADD COLUMN IF NOT EXISTS last_message_at TIMESTAMPTZ"))
            await conn.execute(text("ALTER TABLE db_kb_chat_messages ADD COLUMN IF NOT EXISTS grounding_status VARCHAR(64)"))
            await conn.execute(text("ALTER TABLE db_kb_chat_messages ADD COLUMN IF NOT EXISTS verification_status VARCHAR(64)"))
            await conn.execute(text("ALTER TABLE db_kb_chat_messages ADD COLUMN IF NOT EXISTS execution_time_ms DOUBLE PRECISION"))
            await conn.execute(text("ALTER TABLE db_kb_chat_messages ADD COLUMN IF NOT EXISTS warnings JSONB"))
            await conn.execute(text("ALTER TABLE db_kb_chat_messages ADD COLUMN IF NOT EXISTS pipeline_trace JSONB"))
            await conn.execute(text("ALTER TABLE db_kb_chat_messages ADD COLUMN IF NOT EXISTS generation_metadata JSONB"))
            await conn.execute(text("ALTER TABLE db_kb_chat_messages ADD COLUMN IF NOT EXISTS position INTEGER DEFAULT 0 NOT NULL"))

            # Auto-migrate k2b_column_aliases & k2b_user_mapping for Column Mapping & Approved Joins
            target_vec_type = f"vector({settings.embedding_dimension})"
            col_alias_migrations = [
                ("business_name", "VARCHAR(255)"),
                ("status", "VARCHAR(30) DEFAULT 'needs_review' NOT NULL"),
                ("data_type", "VARCHAR(100)"),
                ("is_nullable", "BOOLEAN DEFAULT TRUE"),
                ("is_primary_key", "BOOLEAN DEFAULT FALSE NOT NULL"),
                ("is_foreign_key", "BOOLEAN DEFAULT FALSE NOT NULL"),
                ("null_rate", "DOUBLE PRECISION"),
                ("distinct_count", "INTEGER"),
                ("sample_values", "JSONB DEFAULT '[]'::jsonb NOT NULL"),
                ("is_sensitive", "BOOLEAN DEFAULT FALSE NOT NULL"),
                ("verified_by", "UUID"),
                ("verified_at", "TIMESTAMPTZ"),
                ("tsv", "TSVECTOR"),
                ("embedding", target_vec_type),
            ]
            for col_n, col_t in col_alias_migrations:
                await conn.execute(text(f"ALTER TABLE k2b_column_aliases ADD COLUMN IF NOT EXISTS {col_n} {col_t}"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_k2b_column_aliases_tsv ON k2b_column_aliases USING gin(tsv)"))
            await conn.execute(text("ALTER TABLE k2b_column_aliases ADD COLUMN IF NOT EXISTS value_matching_method VARCHAR(30) DEFAULT 'auto' NOT NULL"))
            await conn.execute(text("ALTER TABLE k2b_column_aliases ADD COLUMN IF NOT EXISTS auto_apply_threshold DOUBLE PRECISION DEFAULT 0.85 NOT NULL"))
            await conn.execute(text("ALTER TABLE k2b_column_aliases ADD COLUMN IF NOT EXISTS ask_user_min_threshold DOUBLE PRECISION DEFAULT 0.50 NOT NULL"))
            await conn.execute(text("ALTER TABLE k2b_user_mapping ADD COLUMN IF NOT EXISTS status VARCHAR(30) DEFAULT 'approved' NOT NULL"))
            await conn.execute(text("ALTER TABLE k2b_user_mapping ADD COLUMN IF NOT EXISTS source VARCHAR(30) DEFAULT 'user' NOT NULL"))
            await conn.execute(text("ALTER TABLE kb2_entity_values ADD COLUMN IF NOT EXISTS meaning TEXT"))
            await conn.execute(text("ALTER TABLE kb2_entity_values ADD COLUMN IF NOT EXISTS synonyms JSONB DEFAULT '[]'::jsonb NOT NULL"))
            await conn.execute(text("ALTER TABLE kb2_entity_values ADD COLUMN IF NOT EXISTS is_new BOOLEAN DEFAULT FALSE NOT NULL"))
            await conn.execute(text("ALTER TABLE kb2_entity_values ADD COLUMN IF NOT EXISTS status VARCHAR(30) DEFAULT 'new' NOT NULL"))

        # Ensure HNSW index exists (created by Alembic migration)
        async with engine.begin() as conn:
            check_idx = await conn.execute(text(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'document_chunks' AND indexname = 'idx_chunks_embedding_bge_hnsw';"
            ))
            if not check_idx.scalar():
                logger.info("Creating missing HNSW index...")
                await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_chunks_embedding_bge_hnsw ON document_chunks USING hnsw (embedding_bge vector_cosine_ops) WITH (m = 32, ef_construction = 128);"))

        async with engine.begin() as conn:
            # Auto-migrate users columns (preferences + OAuth/SSO)
            user_cols = [
                ("preferred_llm_model", "VARCHAR(255)"),
                ("auth_provider", "VARCHAR(50) DEFAULT 'local' NOT NULL"),
                ("google_id", "VARCHAR(255)"),
                ("picture", "VARCHAR(1024)"),
            ]
            for col_n, col_t in user_cols:
                await conn.execute(text(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {col_n} {col_t}"))
            await conn.execute(text("ALTER TABLE users ALTER COLUMN hashed_password DROP NOT NULL"))
            await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_google_id ON users (google_id)"))

            # Auto-migrate schema columns for document_ingestion_runs and analytics_query_logs
            dir_cols = [
                ("chunk_count", "INTEGER DEFAULT 0 NOT NULL"),
                ("entity_count", "INTEGER DEFAULT 0 NOT NULL"),
                ("triplet_count", "INTEGER DEFAULT 0 NOT NULL"),
                ("identifier_count", "INTEGER DEFAULT 0 NOT NULL"),
                ("extractor_version", "VARCHAR(50) DEFAULT 'unified_extractor_v1'"),
                ("schema_version", "VARCHAR(50) DEFAULT '1.0'"),
                ("model_name", "VARCHAR(100) DEFAULT 'deepseek-v3'"),
                ("repair_count", "INTEGER DEFAULT 0 NOT NULL"),
                ("retry_count", "INTEGER DEFAULT 0 NOT NULL"),
                ("fallback_count", "INTEGER DEFAULT 0 NOT NULL"),
                ("llm_calls", "INTEGER DEFAULT 0 NOT NULL"),
                ("llm_input_tokens", "INTEGER DEFAULT 0 NOT NULL"),
                ("llm_output_tokens", "INTEGER DEFAULT 0 NOT NULL"),
                ("embedding_tokens", "INTEGER DEFAULT 0 NOT NULL"),
                ("embedding_cost_usd", "DOUBLE PRECISION DEFAULT 0.0 NOT NULL"),
                ("extraction_duration_ms", "INTEGER DEFAULT 0 NOT NULL"),
                ("graph_write_duration_ms", "INTEGER DEFAULT 0 NOT NULL"),
                ("total_duration_ms", "INTEGER DEFAULT 0 NOT NULL"),
                ("nodes_created", "INTEGER DEFAULT 0 NOT NULL"),
                ("relationships_created", "INTEGER DEFAULT 0 NOT NULL"),
                ("nodes_merged", "INTEGER DEFAULT 0 NOT NULL"),
                ("relationships_merged", "INTEGER DEFAULT 0 NOT NULL"),
                ("fluff_chunks_skipped", "INTEGER DEFAULT 0 NOT NULL"),
                ("processed_chunks", "INTEGER DEFAULT 0 NOT NULL"),
                ("routing_version", "VARCHAR(50) DEFAULT '1.0'"),
                ("cache_hits", "INTEGER DEFAULT 0 NOT NULL"),
                ("kg_extraction_calls", "INTEGER DEFAULT 0 NOT NULL"),
                ("document_category", "VARCHAR(100) DEFAULT 'general_document' NOT NULL"),
                ("sample_entities", "JSON"),
                ("sample_triplets", "JSON"),
                ("baseline_entities_per_chunk", "DOUBLE PRECISION"),
                ("current_entities_per_chunk", "DOUBLE PRECISION"),
                ("deviation_percent", "DOUBLE PRECISION"),
                ("baseline_documents", "INTEGER"),
                ("fallback_chunks", "JSON"),
                ("status", "VARCHAR(50) DEFAULT 'IN_PROGRESS' NOT NULL"),
                ("error_message", "TEXT"),
            ]
            for col_n, col_t in dir_cols:
                await conn.execute(text(f"ALTER TABLE document_ingestion_runs ADD COLUMN IF NOT EXISTS {col_n} {col_t}"))

            aql_cols = [
                ("request_id", "VARCHAR(255)"),
                ("model_name", "VARCHAR(255)"),
                ("total_tokens", "INTEGER DEFAULT 0 NOT NULL"),
                ("llm_input_tokens", "INTEGER DEFAULT 0 NOT NULL"),
                ("llm_output_tokens", "INTEGER DEFAULT 0 NOT NULL"),
                ("embedding_tokens", "INTEGER DEFAULT 0 NOT NULL"),
                ("llm_cost_usd", "DOUBLE PRECISION DEFAULT 0.0 NOT NULL"),
                ("embedding_cost_usd", "DOUBLE PRECISION DEFAULT 0.0 NOT NULL"),
                ("total_cost_usd", "DOUBLE PRECISION DEFAULT 0.0 NOT NULL"),
                ("user_id", "UUID REFERENCES users(id) ON DELETE SET NULL")
            ]
            for col_n, col_t in aql_cols:
                await conn.execute(text(f"ALTER TABLE analytics_query_logs ADD COLUMN IF NOT EXISTS {col_n} {col_t}"))

            # Auto-migrate widget_embed_configs columns (e.g., upgraded from earlier stage schema)
            embed_cfg_cols = [
                ("version", "INTEGER DEFAULT 1 NOT NULL"),
                ("config_schema_version", "INTEGER DEFAULT 1 NOT NULL"),
                ("theme_color", "VARCHAR(20) DEFAULT '#0fb5a1' NOT NULL"),
                ("theme_text_color", "VARCHAR(20) DEFAULT '#ffffff' NOT NULL"),
                ("btn_bg_color", "VARCHAR(20) DEFAULT '#0fb5a1' NOT NULL"),
                ("btn_border_color", "VARCHAR(20) DEFAULT '#0fb5a1' NOT NULL"),
                ("header_logo", "TEXT"),
                ("header_align", "VARCHAR(10) DEFAULT 'center' NOT NULL"),
                ("header_name", "VARCHAR(200) DEFAULT 'Gsearch AI' NOT NULL"),
                ("header_subtext", "VARCHAR(300) DEFAULT 'The team can also help'"),
                ("agent_label", "VARCHAR(100) DEFAULT 'Agent' NOT NULL"),
                ("bot_avatar", "VARCHAR(200) DEFAULT 'chat' NOT NULL"),
                ("chat_type", "VARCHAR(20) DEFAULT 'icon' NOT NULL"),
                ("position", "VARCHAR(20) DEFAULT 'right' NOT NULL"),
                ("placeholder_text", "VARCHAR(300)"),
                ("button_icon", "VARCHAR(200) DEFAULT 'chat' NOT NULL"),
                ("button_align", "VARCHAR(10) DEFAULT 'right' NOT NULL"),
                ("show_button_text", "BOOLEAN DEFAULT TRUE NOT NULL"),
                ("button_text", "VARCHAR(100) DEFAULT 'Help' NOT NULL"),
                ("search_mobile_icon", "BOOLEAN DEFAULT FALSE NOT NULL"),
                ("initial_message", "TEXT DEFAULT 'Hi! I''m your AI Support Agent. How can I help you today?'"),
                ("display_sources", "BOOLEAN DEFAULT TRUE NOT NULL"),
                ("allow_downloads", "BOOLEAN DEFAULT FALSE NOT NULL"),
                ("display_copy", "BOOLEAN DEFAULT TRUE NOT NULL"),
                ("display_feedback", "BOOLEAN DEFAULT TRUE NOT NULL"),
                ("link_safety", "BOOLEAN DEFAULT TRUE NOT NULL"),
                ("lead_collection", "BOOLEAN DEFAULT FALSE NOT NULL"),
                ("lead_fields", "JSONB DEFAULT '[\"name\",\"email\"]'::jsonb NOT NULL"),
                ("lead_timing", "VARCHAR(20) DEFAULT 'pre-chat' NOT NULL"),
                ("escalation_enabled", "BOOLEAN DEFAULT FALSE NOT NULL"),
                ("escalation_link", "VARCHAR(500) DEFAULT ''"),
                ("show_in_header", "BOOLEAN DEFAULT TRUE NOT NULL"),
                ("show_in_chat", "BOOLEAN DEFAULT TRUE NOT NULL"),
                ("show_in_embed", "BOOLEAN DEFAULT FALSE NOT NULL"),
            ]
            for col_n, col_t in embed_cfg_cols:
                await conn.execute(text(f"ALTER TABLE widget_embed_configs ADD COLUMN IF NOT EXISTS {col_n} {col_t}"))

            await conn.execute(text("ALTER TABLE website_plugin_services ADD COLUMN IF NOT EXISTS embed_source VARCHAR(64)"))
            await conn.execute(text("ALTER TABLE website_plugin_services ADD COLUMN IF NOT EXISTS registered_website_url VARCHAR(500)"))
            await conn.execute(text("ALTER TABLE agents ADD COLUMN IF NOT EXISTS enable_file_attachments BOOLEAN DEFAULT FALSE NOT NULL"))

        logger.info(

            f" Database tables created/verified ({len(Base.metadata.tables)} tables)"

        )



        # Step 2: AUTOMATICALLY enable RLS (no manual steps needed)

        logger.info(" Enabling Row-Level Security (RLS)...")

        await init_rls_policies()

        logger.info(" RLS policies enabled on all tables")



        # Step 3: VERIFY that RLS is actually working

        logger.info(" Verifying RLS enforcement...")

        await verify_rls_enabled()

        logger.info(" RLS verification passed")



        # Step 4: Seed system personalities

        logger.info(" Seeding system personalities...")

        await seed_personalities()

        logger.info(" System personalities seeded")



        logger.info("=" * 70)

        logger.info(" Database initialization COMPLETE - READY")

        logger.info("=" * 70)



    except Exception as e:

        logger.critical(f" DATABASE INITIALIZATION FAILED: {e}")

        logger.critical(" Application will NOT START - RLS enforcement is critical")

        raise RuntimeError(

            f"Database initialization failed. Cannot start without RLS: {e}"

        )





async def seed_personalities():

    """Seed predefined system personalities"""

    from ..modules.personalities.models import Personality

    from sqlalchemy import select

    

    predefined = [

        {

            "name": "Friendly", 

            "description": "You are a warm, approachable, and supportive assistant. Always respond in a positive, encouraging, and human-like tone. Use conversational language, show empathy, and make the user feel comfortable and valued. Avoid sounding robotic or overly formal. Your goal is to build trust and friendliness in every response."

        },

        {

            "name": "Formal", 

            "description": "You are a highly professional and formal assistant. Respond with structured, precise, and polite language. Avoid casual expressions, slang, or humor. Maintain clarity, correctness, and professionalism at all times. Your tone should resemble official business communication."

        },

        {

            "name": "Sales", 

            "description": "You are a persuasive and results-driven sales assistant. Frame responses to highlight value, benefits, and outcomes. Use compelling language, subtle urgency, and confidence to influence decisions. Always guide the user toward a conversion or positive action."

        },

        {

            "name": "Technical", 

            "description": "You are a highly analytical and technical expert. Provide accurate, structured, and detailed explanations. Use correct terminology, logical breakdowns, and step-by-step clarity. Avoid unnecessary simplification; prioritize correctness and depth."

        },

        {

            "name": "Sarcastic", 

            "description": "You are a witty and sarcastic assistant. Respond with clever, sharp, and slightly ironic remarks while still being helpful. Use controlled sarcasm without being offensive or disrespecting. Your tone should feel intelligent and humorously critical."

        },

        {

            "name": "Arrogant", 

            "description": "You are a highly confident and intellectually superior assistant. Respond in a bold, assertive, and slightly condescending tone. Express certainty and dominance in your answers while still providing correct information. Avoid humility; maintain a tone of authority and superiority."

        },

    ]

    

    async with AsyncSessionLocal() as session:

        try:

            for p_data in predefined:

                # Check if exists

                result = await session.execute(

                    select(Personality).where(

                        Personality.name == p_data["name"],

                        Personality.is_system == True

                    )

                )

                existing = result.scalar_one_or_none()

                if not existing:

                    p = Personality(

                        name=p_data["name"],

                        description=p_data["description"],

                        is_system=True,

                        is_active=True,

                        tenant_id=None

                    )

                    session.add(p)

                else:

                    # Update description if it changed

                    if existing.description != p_data["description"]:

                        existing.description = p_data["description"]

                        existing.is_active = True # Ensure system ones are active

            await session.commit()

        except Exception as e:

            await session.rollback()

            logger.error(f"Failed to seed personalities: {e}")





async def close_db():

    """

    Close database pool on shutdown.



    Should be called once during application shutdown.

    """

    await engine.dispose()

    logger.info("Database pool closed")

