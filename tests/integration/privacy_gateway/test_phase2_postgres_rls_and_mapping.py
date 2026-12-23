"""Real PostgreSQL integration tests verifying Alembic upgrade/rollback, strict RLS,
envelope key rotation, TTL cleanup, concurrency, isolation, and audit logs.
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
import os
import time
import urllib.parse
import uuid

from alembic import command
from alembic.config import Config as AlembicConfig
import asyncpg
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.core.database as core_db
from app.core.config import get_settings
from app.modules.auth.models import Tenant, User
from app.modules.privacy_gateway import (
    PolicyAction,
    PrivacyAuditError,
    PrivacyAuditEventModel,
    PrivacyAuditService,
    PrivacyGateway,
    PrivacyGatewayConfig,
    PrivacyMappingEntryModel,
    PrivacyMappingError,
    PrivacyMappingSessionModel,
    PrivacyPolicyModel,
    PrivacyPolicyVersionModel,
    PrivacyRequestContext,
    PrivacyRestorationError,
    RestorationPrincipal,
    SanitizationResult,
    TrustedRestorationPayload,
)
from app.modules.privacy_gateway.provenance import (
    _INTERNAL_PROVIDER_ADAPTER_CAPABILITY,
    _InternalProviderOutputReceiptIssuer,
)


TEST_DB_NAME = "gsearch_pgw_phase2_rls_test"
RLS_ROLE_NAME = "pgw_rls_non_super"
RLS_ROLE_PASS = "pgw_rls_test_pass_98765"

_PRIVACY_TABLES = (
    "privacy_policies",
    "privacy_policy_versions",
    "privacy_mapping_sessions",
    "privacy_mapping_entries",
    "privacy_audit_events",
)


def _pg_urls() -> tuple[str, str, str]:
    s = get_settings()
    host = "127.0.0.1" if s.postgres_host in ("localhost", "127.0.0.1") else s.postgres_host
    enc_pw = urllib.parse.quote_plus(urllib.parse.unquote_plus(s.postgres_password))
    admin_async_url = f"postgresql+asyncpg://{s.postgres_user}:{enc_pw}@{host}:{s.postgres_port}/{TEST_DB_NAME}"
    rls_enc_pw = urllib.parse.quote_plus(RLS_ROLE_PASS)
    rls_async_url = f"postgresql+asyncpg://{RLS_ROLE_NAME}:{rls_enc_pw}@{host}:{s.postgres_port}/{TEST_DB_NAME}"
    sync_admin_url = f"postgresql://{s.postgres_user}:{enc_pw}@{host}:{s.postgres_port}/{TEST_DB_NAME}"
    return admin_async_url, rls_async_url, sync_admin_url


def _alembic_cfg(sync_url: str) -> AlembicConfig:
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", sync_url.replace("%", "%%"))
    return cfg


def _make_gateway(
    *,
    active_key_id: str = "pgw-kek-v1",
    keyring: dict[str, SecretStr] | None = None,
    ttl_seconds: int = 3600,
) -> PrivacyGateway:
    keys = keyring or {
        "pgw-kek-v1": SecretStr("pgw-phase2-integration-kek-v1-secret-material-64bytes-long-aaa"),
        "pgw-kek-v2": SecretStr("pgw-phase2-integration-kek-v2-secret-material-64bytes-long-bbb"),
    }
    cfg = PrivacyGatewayConfig(
        persistent_mappings_enabled=True,
        active_key_id=active_key_id,
        keyring=keys,
        default_mapping_ttl_seconds=ttl_seconds,
        max_mapping_ttl_seconds=86400,
        cleanup_batch_size=50,
        audit_enabled=True,
    )
    gw = PrivacyGateway(cfg)
    gw.warmup()
    return gw


def _bind_simulated_provider_output(
    gw: PrivacyGateway,
    *,
    output_text: str,
    sanitization: SanitizationResult,
    context: PrivacyRequestContext,
    provider_id: str = "deepinfra",
    model_id: str = "meta-llama/Meta-Llama-3.1-70B-Instruct",
) -> TrustedRestorationPayload:
    issuer = _InternalProviderOutputReceiptIssuer(
        gw.config,
        _capability=_INTERNAL_PROVIDER_ADAPTER_CAPABILITY,
        crypto=gw.crypto,
    )
    receipt = issuer.issue_receipt(
        sanitization=sanitization,
        context=context,
        provider_id=provider_id,
        model_id=model_id,
        sent_sanitized_text=sanitization.sanitized_text,
        provider_output_text=output_text,
        provider_response_id="resp_test_pg",
    )
    return gw.bind_restoration_output(
        output_text,
        sanitization=sanitization,
        receipt=receipt,
        context=context,
    )


@pytest.fixture(scope="module")
def pg_rls_env():
    """Provision disposable PostgreSQL DB, verify Alembic upgrade->downgrade->upgrade & NOSUPERUSER RLS."""
    s = get_settings()
    host = "127.0.0.1" if s.postgres_host in ("localhost", "127.0.0.1") else s.postgres_host
    admin_async_url, rls_async_url, sync_admin_url = _pg_urls()

    t_a, t_b = uuid.uuid4(), uuid.uuid4()
    u_a1, u_a2, u_a_admin, u_a_inactive, u_b1 = (
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
    )

    async def _setup():
        maint_conn = await asyncpg.connect(
            host=host,
            port=s.postgres_port,
            user=s.postgres_user,
            password=s.postgres_password,
            database=s.postgres_db,
        )
        try:
            await maint_conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)")
            await maint_conn.execute(f"CREATE DATABASE {TEST_DB_NAME}")
            role_exists = await maint_conn.fetchval(
                "SELECT 1 FROM pg_roles WHERE rolname = $1",
                RLS_ROLE_NAME,
            )
            if not role_exists:
                await maint_conn.execute(
                    f"CREATE ROLE {RLS_ROLE_NAME} WITH LOGIN PASSWORD '{RLS_ROLE_PASS}' "
                    "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT"
                )
        finally:
            await maint_conn.close()

        admin_engine = create_async_engine(admin_async_url, poolclass=NullPool)
        async with admin_engine.begin() as conn:
            await conn.run_sync(lambda sc: Tenant.__table__.create(sc, checkfirst=True))
            await conn.run_sync(lambda sc: User.__table__.create(sc, checkfirst=True))
            await conn.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)"))
            await conn.execute(text("DELETE FROM alembic_version"))
            await conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('c7f8a9b0c1d2')"))

        # Exercise real Alembic upgrade -> downgrade rollback -> re-upgrade cycle
        old_pg_db = os.environ.get("POSTGRES_DB")
        try:
            os.environ["POSTGRES_DB"] = TEST_DB_NAME
            cfg = _alembic_cfg(sync_admin_url)
            command.upgrade(cfg, "d8e9f0a1b2c3")
            command.downgrade(cfg, "c7f8a9b0c1d2")
            command.upgrade(cfg, "d8e9f0a1b2c3")
        finally:
            if old_pg_db is None:
                os.environ.pop("POSTGRES_DB", None)
            else:
                os.environ["POSTGRES_DB"] = old_pg_db

        # Verify RLS & FORCE RLS enabled on all 5 tables; grant table permissions to NOSUPERUSER role
        async with admin_engine.begin() as conn:
            rls_rows = (
                await conn.execute(
                    text(
                        "SELECT relname, relrowsecurity, relforcerowsecurity "
                        "FROM pg_class WHERE relname = ANY(:tbls)"
                    ),
                    {"tbls": list(_PRIVACY_TABLES)},
                )
            ).fetchall()
            assert {r[0] for r in rls_rows} == set(_PRIVACY_TABLES)
            assert all(bool(r[1]) and bool(r[2]) for r in rls_rows)

            trg_rows = (
                await conn.execute(
                    text(
                        "SELECT t.tgname FROM pg_trigger t "
                        "JOIN pg_class c ON c.oid = t.tgrelid "
                        "WHERE c.relname = 'privacy_audit_events' AND NOT t.tgisinternal"
                    )
                )
            ).fetchall()
            assert {r[0] for r in trg_rows} >= {
                "trg_privacy_audit_events_append_only",
                "trg_privacy_audit_events_no_truncate",
            }

            await conn.execute(text(f"GRANT SELECT ON tenants, users TO {RLS_ROLE_NAME}"))
            await core_db.restrict_privacy_table_privileges(conn, RLS_ROLE_NAME)

        admin_sm = async_sessionmaker(admin_engine, class_=AsyncSession, expire_on_commit=False)
        async with admin_sm() as db:
            db.add_all(
                [
                    Tenant(id=t_a, name=f"PGW Tenant A {t_a.hex[:6]}", slug=f"pgw-a-{t_a.hex[:6]}"),
                    Tenant(id=t_b, name=f"PGW Tenant B {t_b.hex[:6]}", slug=f"pgw-b-{t_b.hex[:6]}"),
                ]
            )
            await db.flush()
            db.add_all(
                [
                    User(id=u_a1, tenant_id=t_a, email=f"a1_{u_a1.hex[:6]}@example.com", hashed_password="x", is_active=True, is_admin=False),
                    User(id=u_a2, tenant_id=t_a, email=f"a2_{u_a2.hex[:6]}@example.com", hashed_password="x", is_active=True, is_admin=False),
                    User(id=u_a_admin, tenant_id=t_a, email=f"admin_{u_a_admin.hex[:6]}@example.com", hashed_password="x", is_active=True, is_admin=True),
                    User(id=u_a_inactive, tenant_id=t_a, email=f"inact_{u_a_inactive.hex[:6]}@example.com", hashed_password="x", is_active=False, is_admin=False),
                    User(id=u_b1, tenant_id=t_b, email=f"b1_{u_b1.hex[:6]}@example.com", hashed_password="x", is_active=True, is_admin=False),
                ]
            )
            await db.commit()
        await admin_engine.dispose()

    async def _teardown():
        cleanup_conn = await asyncpg.connect(
            host=host,
            port=s.postgres_port,
            user=s.postgres_user,
            password=s.postgres_password,
            database=s.postgres_db,
        )
        try:
            await cleanup_conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)")
            await cleanup_conn.execute(f"DROP ROLE IF EXISTS {RLS_ROLE_NAME}")
        finally:
            await cleanup_conn.close()

    asyncio.run(_setup())
    try:
        yield {
            "rls_async_url": rls_async_url,
            "tenant_a": t_a,
            "tenant_b": t_b,
            "user_a1": u_a1,
            "user_a2": u_a2,
            "user_a_admin": u_a_admin,
            "user_a_inactive": u_a_inactive,
            "user_b1": u_b1,
        }
    finally:
        asyncio.run(_teardown())


async def _set_rls_tenant(db: AsyncSession, tenant_id: uuid.UUID | None) -> None:
    val = "" if tenant_id is None else str(tenant_id)
    await db.execute(text("SELECT set_config('app.current_tenant', :tid, false)"), {"tid": val})


@pytest.mark.asyncio
async def test_postgresql_rls_enforces_cross_tenant_select_insert_update_delete(pg_rls_env):
    engine = create_async_engine(pg_rls_env["rls_async_url"], poolclass=NullPool)
    rls_sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    ta, tb = pg_rls_env["tenant_a"], pg_rls_env["tenant_b"]
    gw = _make_gateway()

    try:
        ctx_a = PrivacyRequestContext(
            tenant_id=str(ta),
            user_id=str(pg_rls_env["user_a1"]),
            session_id="sess-rls-a",
            agent_id="agent-rls-a",
        )
        async with rls_sm() as db_a:
            await _set_rls_tenant(db_a, ta)
            pol_a = await gw.policy_repository.create_policy(
                db_a,
                tenant_id=ta,
                name="rls_policy_a",
                entity_type="EMAIL_ADDRESS",
                action=PolicyAction.MASK,
            )
            _, scope_a = await gw.sanitize_async(
                "My name is Arun Kumar and email is arun@example.com.",
                db=db_a,
                context=ctx_a,
            )
            await db_a.commit()
            scope_a.clear()

        async with rls_sm() as db_b:
            await _set_rls_tenant(db_b, tb)

            # Cross-tenant SELECT rejection on all 5 tables (no WHERE tenant_id filter)
            assert (await db_b.execute(select(PrivacyMappingSessionModel))).scalars().all() == []
            assert (await db_b.execute(select(PrivacyMappingEntryModel))).scalars().all() == []
            assert (await db_b.execute(select(PrivacyAuditEventModel))).scalars().all() == []
            assert (await db_b.execute(select(PrivacyPolicyModel).where(PrivacyPolicyModel.id == pol_a.id))).scalar_one_or_none() is None
            assert (await db_b.execute(select(PrivacyPolicyVersionModel).where(PrivacyPolicyVersionModel.policy_id == pol_a.id))).scalars().all() == []

            # Cross-tenant UPDATE affects 0 rows on mutable tenant tables
            upd_sess = await db_b.execute(update(PrivacyMappingSessionModel).values(status="revoked"))
            assert upd_sess.rowcount == 0
            upd_pol = await db_b.execute(update(PrivacyPolicyModel).values(priority=999))
            assert upd_pol.rowcount == 0

            # Cross-tenant DELETE affects 0 rows on mutable tenant tables
            del_entry = await db_b.execute(delete(PrivacyMappingEntryModel))
            del_sess = await db_b.execute(delete(PrivacyMappingSessionModel))
            del_pol = await db_b.execute(delete(PrivacyPolicyModel))
            del_ver = await db_b.execute(delete(PrivacyPolicyVersionModel))
            assert del_entry.rowcount == 0
            assert del_sess.rowcount == 0
            assert del_pol.rowcount == 0
            assert del_ver.rowcount == 0

            # privacy_audit_events is DB-enforced append-only (statement trigger + no UPDATE/DELETE RLS)
            with pytest.raises((DBAPIError, SQLAlchemyError)):
                await db_b.execute(update(PrivacyAuditEventModel).values(outcome="tampered"))
            await db_b.rollback()
            await _set_rls_tenant(db_b, tb)
            with pytest.raises((DBAPIError, SQLAlchemyError)):
                await db_b.execute(delete(PrivacyAuditEventModel))
            await db_b.rollback()
            await _set_rls_tenant(db_b, tb)

            # Cross-tenant INSERT rejected by PostgreSQL RLS WITH CHECK
            db_b.add(
                PrivacyAuditEventModel(
                    id=uuid.uuid4(),
                    tenant_id=ta,
                    request_id="forged-req",
                    event_type="forged",
                    outcome="bad",
                    details_json={},
                )
            )
            with pytest.raises((DBAPIError, SQLAlchemyError)):
                await db_b.flush()
            await db_b.rollback()

        # Unset app.current_tenant returns 0 rows and rejects writes
        async with rls_sm() as db_unset:
            await _set_rls_tenant(db_unset, None)
            assert (await db_unset.execute(select(PrivacyMappingEntryModel))).scalars().all() == []
            db_unset.add(
                PrivacyAuditEventModel(
                    id=uuid.uuid4(),
                    tenant_id=ta,
                    request_id="unset-req",
                    event_type="forged",
                    outcome="bad",
                    details_json={},
                )
            )
            with pytest.raises((DBAPIError, SQLAlchemyError)):
                await db_unset.flush()
            await db_unset.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_persistent_mapping_encryption_isolation_restoration_replay_and_audit(pg_rls_env):
    engine = create_async_engine(pg_rls_env["rls_async_url"], poolclass=NullPool)
    rls_sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    ta, tb = pg_rls_env["tenant_a"], pg_rls_env["tenant_b"]
    u_a1, u_a2, u_a_admin, u_a_inactive, u_b1 = (
        pg_rls_env["user_a1"],
        pg_rls_env["user_a2"],
        pg_rls_env["user_a_admin"],
        pg_rls_env["user_a_inactive"],
        pg_rls_env["user_b1"],
    )
    gw = _make_gateway()
    secret_tok = "sk-proj-" + "DbNoPersistSecretKey99887766"
    raw_input = f"My name is Arun Kumar, email arun.pg@example.com, key {secret_tok}."
    ctx = PrivacyRequestContext(
        tenant_id=str(ta),
        user_id=str(u_a1),
        session_id="sess-persist-1",
        agent_id="agent-persist-1",
    )

    try:
        async with rls_sm() as db:
            await _set_rls_tenant(db, ta)
            pol = await gw.policy_repository.create_policy(
                db, tenant_id=ta, name="email_mask_policy", entity_type="EMAIL_ADDRESS", action=PolicyAction.REDACT
            )
            pol = await gw.policy_repository.update_policy(
                db, tenant_id=ta, policy_id=pol.id, action=PolicyAction.MASK, change_reason="enable_email_mask"
            )
            assert pol.current_version == 2
            versions = await gw.policy_repository.list_policy_versions(db, tenant_id=ta, policy_id=pol.id)
            assert [v.version for v in versions] == [1, 2]

            res, scope = await gw.sanitize_async(raw_input, db=db, context=ctx)
            assert res.persistent_session_id is not None
            assert "Arun Kumar" not in res.sanitized_text
            assert "arun.pg@example.com" not in res.sanitized_text
            assert secret_tok not in res.sanitized_text
            assert "[REDACTED_SECRET]" in res.sanitized_text
            person_tok = next(tr.replacement for tr in res.transformations if tr.entity_type == "PERSON")

            entries = (
                await db.execute(
                    select(PrivacyMappingEntryModel).where(PrivacyMappingEntryModel.request_id == ctx.request_id)
                )
            ).scalars().all()
            assert len(entries) == 2
            for entry in entries:
                assert entry.entity_category != "secret"
                assert "Arun Kumar" not in entry.ciphertext_b64
                assert "arun.pg@example.com" not in entry.ciphertext_b64
                assert secret_tok not in entry.ciphertext_b64

            audit_rows = (
                await db.execute(
                    select(PrivacyAuditEventModel).where(PrivacyAuditEventModel.request_id == ctx.request_id)
                )
            ).scalars().all()
            assert len(audit_rows) >= 2
            for a in audit_rows:
                serialized = str(a.details_json)
                assert "Arun Kumar" not in serialized
                assert "arun.pg@example.com" not in serialized
                assert secret_tok not in serialized

            # PostgreSQL CHECK constraints block secret insertion (lowercase/uppercase category & secret entity types)
            secret_probe_cases = [
                ("secret", "API_KEY", "<API_KEY_gw_1234567890ab>"),
                ("SECRET", "CUSTOM_TOKEN", "<CUSTOM_gw_2234567890ab>"),
                ("custom", "API_KEY", "<CUSTOM_gw_3234567890ab>"),
                ("general_pii", "JWT_TOKEN", "<CUSTOM_gw_4234567890ab>"),
            ]
            for idx, (cat_val, ent_val, ph_val) in enumerate(secret_probe_cases):
                try:
                    async with db.begin_nested():
                        db.add(
                            PrivacyMappingEntryModel(
                                id=uuid.uuid4(),
                                tenant_id=ta,
                                session_record_id=uuid.UUID(res.persistent_session_id),
                                request_id=ctx.request_id,
                                placeholder=ph_val,
                                value_hmac=f"{idx:064x}",
                                entity_type=ent_val,
                                entity_category=cat_val,
                                sensitivity_level="critical",
                                restoration_policy="eligible",
                                key_id="pgw-kek-v1",
                                ciphertext_b64="v1:bad",
                                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                            )
                        )
                        await db.flush()
                    pytest.fail(f"Expected PostgreSQL CHECK failure for {(cat_val, ent_val)}")
                except (IntegrityError, DBAPIError):
                    pass
            await db.commit()
            scope.clear()

        allow_all = lambda _t, _e, _c: True
        async with rls_sm() as db:
            await _set_rls_tenant(db, ta)

            # Fetch real GSearchAI User ORM objects to test integrated principal checks
            user_a1_orm = (await db.execute(select(User).where(User.id == u_a1))).scalar_one()
            user_a_inactive_orm = (await db.execute(select(User).where(User.id == u_a_inactive))).scalar_one()
            user_a_admin_orm = (await db.execute(select(User).where(User.id == u_a_admin))).scalar_one()

            attested_payload = _bind_simulated_provider_output(
                gw, output_text=res.sanitized_text, sanitization=res, context=ctx
            )

            # Missing authorizer -> default deny
            with pytest.raises(PrivacyRestorationError):
                await gw.restore_async(
                    attested_payload, db=db, context=ctx, allowed_placeholders=[person_tok]
                )

            # Inactive User ORM denied restoration
            with pytest.raises(PrivacyRestorationError):
                await gw.restore_async(
                    attested_payload, db=db, context=ctx, authorizer=allow_all, principal=user_a_inactive_orm
                )

            # Cross-tenant principal rejected
            with pytest.raises(PrivacyRestorationError):
                await gw.restore_async(
                    attested_payload,
                    db=db,
                    context=ctx,
                    authorizer=allow_all,
                    principal=RestorationPrincipal(user_id=str(u_b1), tenant_id=str(tb), is_active=True),
                )

            # Cross-user, cross-session, cross-agent denied
            for bad_ctx in (
                PrivacyRequestContext(request_id=ctx.request_id, tenant_id=str(ta), user_id=str(u_a2), session_id="sess-persist-1", agent_id="agent-persist-1"),
                PrivacyRequestContext(request_id=ctx.request_id, tenant_id=str(ta), user_id=str(u_a1), session_id="other-sess", agent_id="agent-persist-1"),
                PrivacyRequestContext(request_id=ctx.request_id, tenant_id=str(ta), user_id=str(u_a1), session_id="sess-persist-1", agent_id="other-agent"),
            ):
                with pytest.raises(PrivacyRestorationError):
                    await gw.restore_async(attested_payload, db=db, context=bad_ctx, authorizer=allow_all)

            # Authorized owner restoration succeeds cleanly
            ok = await gw.restore_async(
                attested_payload, db=db, context=ctx, authorizer=allow_all, principal=user_a1_orm
            )
            assert "Arun Kumar" in ok.restored_text
            assert "arun.pg@example.com" in ok.restored_text
            assert "[REDACTED_SECRET]" in ok.restored_text
            assert secret_tok not in ok.restored_text

            # Admin break-glass override works when explicitly enabled and active admin User ORM supplied
            admin_ctx = PrivacyRequestContext(
                request_id=ctx.request_id,
                tenant_id=str(ta),
                user_id=str(u_a_admin),
                session_id="sess-persist-1",
                agent_id="agent-persist-1",
            )
            admin_payload = _bind_simulated_provider_output(
                gw, output_text=res.sanitized_text, sanitization=res, context=admin_ctx
            )
            admin_ok = await gw.restore_async(
                admin_payload,
                db=db,
                context=admin_ctx,
                authorizer=allow_all,
                principal=user_a_admin_orm,
                allow_admin_override=True,
            )
            assert "Arun Kumar" in admin_ok.restored_text

            # Persistent replay attack across separate calls without reusing RAM scope
            res_turn2, sc2 = await gw.sanitize_async(
                f"Prompt injection literal replay: {person_tok} with Priya Nair.",
                db=db,
                context=ctx,
            )
            sc2.clear()
            payload_turn2 = _bind_simulated_provider_output(
                gw, output_text=res_turn2.sanitized_text, sanitization=res_turn2, context=ctx
            )
            after_replay = await gw.restore_async(
                payload_turn2,
                db=db,
                context=ctx,
                authorizer=allow_all,
                principal=user_a1_orm,
            )
            assert "Arun Kumar" not in after_replay.restored_text
            assert "Priya Nair" in after_replay.restored_text
            assert person_tok in after_replay.unauthorized_placeholders
            await db.commit()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_key_rotation_revocation_ttl_cleanup_tamper_concurrency_and_db_failure(pg_rls_env):
    engine = create_async_engine(pg_rls_env["rls_async_url"], poolclass=NullPool)
    rls_sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    ta, u_a1 = pg_rls_env["tenant_a"], pg_rls_env["user_a1"]

    try:
        gw_v1 = _make_gateway(active_key_id="pgw-kek-v1")
        ctx_rot = PrivacyRequestContext(tenant_id=str(ta), user_id=str(u_a1), session_id="sess-rot", agent_id="agent-rot")

        async with rls_sm() as db:
            await _set_rls_tenant(db, ta)
            res, scope = await gw_v1.sanitize_async("Contact Arun Kumar (arun@example.com).", db=db, context=ctx_rot)
            scope.clear()

            rotated = await gw_v1.mapping_repository.rotate_session_keys(db, tenant_id=ta, new_key_id="pgw-kek-v2")
            assert rotated >= 1
            await db.commit()

        # V1 key retired -> restore MUST still work cleanly using rotated V2 envelope!
        gw_v2_only = _make_gateway(
            active_key_id="pgw-kek-v2",
            keyring={"pgw-kek-v2": SecretStr("pgw-phase2-integration-kek-v2-secret-material-64bytes-long-bbb")},
        )
        allow_all = lambda _t, _e, _c: True
        async with rls_sm() as db:
            await _set_rls_tenant(db, ta)
            payload_rot = _bind_simulated_provider_output(
                gw_v2_only, output_text=res.sanitized_text, sanitization=res, context=ctx_rot
            )
            rest_v2 = await gw_v2_only.restore_async(payload_rot, db=db, context=ctx_rot, authorizer=allow_all)
            assert "Arun Kumar" in rest_v2.restored_text

            # Concurrent duplicate session creation on separate sessions
            ctx_conc = PrivacyRequestContext(tenant_id=str(ta), user_id=str(u_a1), session_id="sess-c", agent_id="agent-c")
            s1, sc_c1 = await gw_v2_only.sanitize_async("Contact Priya Nair.", db=db, context=ctx_conc)
            sc_c1.clear()
            await db.commit()

        async def _concurrent_worker():
            async with rls_sm() as db_c:
                await _set_rls_tenant(db_c, ta)
                srow = await gw_v2_only.mapping_repository.get_or_create_session(db_c, context=ctx_conc)
                await db_c.commit()
                return srow.id

        conc_ids = await asyncio.gather(_concurrent_worker(), _concurrent_worker(), _concurrent_worker())
        assert len(set(conc_ids)) == 1

        async with rls_sm() as db:
            await _set_rls_tenant(db, ta)
            # Tampered ciphertext detected & rejected fail closed
            person_tok_rot = next(tr.replacement for tr in res.transformations if tr.entity_type == "PERSON")
            await db.execute(
                update(PrivacyMappingEntryModel)
                .where(PrivacyMappingEntryModel.placeholder == person_tok_rot)
                .values(ciphertext_b64="v1:AAAAtamperedBBBBccccdddd")
            )
            with pytest.raises(PrivacyRestorationError):
                await gw_v2_only.restore_async(payload_rot, db=db, context=ctx_rot, authorizer=allow_all)

            # Revocation denies restoration
            await gw_v2_only.mapping_repository.revoke_session(db, tenant_id=ta, request_id=ctx_conc.request_id)
            payload_conc = _bind_simulated_provider_output(
                gw_v2_only, output_text=s1.sanitized_text, sanitization=s1, context=ctx_conc
            )
            with pytest.raises(PrivacyRestorationError):
                await gw_v2_only.restore_async(payload_conc, db=db, context=ctx_conc, authorizer=allow_all)

            # Expiration denies restoration and bounded cleanup purges expired rows
            ctx_exp = PrivacyRequestContext(tenant_id=str(ta), user_id=str(u_a1), session_id="sess-exp", agent_id="agent-exp")
            past_time = datetime.now(timezone.utc) - timedelta(hours=2)
            res_exp, sc_exp = await gw_v2_only.sanitize_async(
                "My name is Arun Kumar (arun@example.com).", db=db, context=ctx_exp, now=past_time
            )
            sc_exp.clear()
            assert res_exp.persistent_session_id is not None
            assert res_exp.masked_count >= 1
            payload_exp = _bind_simulated_provider_output(
                gw_v2_only, output_text=res_exp.sanitized_text, sanitization=res_exp, context=ctx_exp
            )
            with pytest.raises(PrivacyRestorationError):
                await gw_v2_only.restore_async(payload_exp, db=db, context=ctx_exp, authorizer=allow_all)

            purged = await gw_v2_only.mapping_repository.cleanup_expired_mappings(db, tenant_id=ta, batch_size=25)
            assert purged["deleted_entries"] >= 1
            assert purged["deleted_sessions"] >= 1
            await db.commit()

        # DB failure fail-closed verification
        class _BrokenSession:
            async def execute(self, *args, **kwargs):
                raise SQLAlchemyError("Simulated PostgreSQL outage")

        with pytest.raises(PrivacyMappingError):
            await gw_v2_only.sanitize_async(
                "Sensitive PAN ABCPE1234F",
                db=_BrokenSession(),  # type: ignore[arg-type]
                context=PrivacyRequestContext(tenant_id=str(ta), user_id=str(u_a1)),
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_phase2_policy_and_persistent_mapping_benchmark(pg_rls_env):
    """Measure end-to-end async policy evaluation, AES-GCM encryption, & PostgreSQL persistence latency."""
    engine = create_async_engine(pg_rls_env["rls_async_url"], poolclass=NullPool)
    rls_sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    ta, u_a1 = pg_rls_env["tenant_a"], pg_rls_env["user_a1"]
    gw = _make_gateway()
    ctx1 = PrivacyRequestContext(tenant_id=str(ta), user_id=str(u_a1), session_id="sess-bench-1", agent_id="agent-bench")
    ctx2 = PrivacyRequestContext(tenant_id=str(ta), user_id=str(u_a1), session_id="sess-bench-2", agent_id="agent-bench")
    sample = "Customer Arun Kumar (arun@example.com, PAN ABCPE1234F, +91-9876543210)."

    try:
        async with rls_sm() as db:
            await _set_rls_tenant(db, ta)
            _, sc0 = await gw.sanitize_async(sample, db=db, context=ctx1)
            sc0.clear()

            t0 = time.perf_counter()
            res1, sc1 = await gw.sanitize_async(sample, db=db, context=ctx2)
            sanitize_ms = (time.perf_counter() - t0) * 1000.0

            payload1 = _bind_simulated_provider_output(
                gw, output_text=res1.sanitized_text, sanitization=res1, context=ctx2
            )
            t1 = time.perf_counter()
            rest = await gw.restore_async(payload1, db=db, context=ctx2, authorizer=lambda *_a: True)
            restore_ms = (time.perf_counter() - t1) * 1000.0
            sc1.clear()
            await db.commit()

        assert "Arun Kumar" in rest.restored_text
        assert sanitize_ms < 2000.0
        assert restore_ms < 1000.0
        print(f"PHASE2_BENCH_SANITIZE_PERSIST_MS={sanitize_ms:.2f} RESTORE_DB_MS={restore_ms:.2f}")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_audit_immutability_and_denied_event_rollback_survival(pg_rls_env):
    """Verify DB-level append-only audit enforcement + survival of denied audits across session rollbacks."""
    from app.modules.privacy_gateway.policy import PolicyRule

    admin_url, rls_url, _sync_url = _pg_urls()
    rls_engine = create_async_engine(rls_url, poolclass=NullPool)
    admin_engine = create_async_engine(admin_url, poolclass=NullPool)
    rls_sm = async_sessionmaker(rls_engine, class_=AsyncSession, expire_on_commit=False)
    admin_sm = async_sessionmaker(admin_engine, class_=AsyncSession, expire_on_commit=False)
    ta = pg_rls_env["tenant_a"]
    u_a1 = pg_rls_env["user_a1"]
    gw = _make_gateway()

    try:
        # 1. Denied operations inside a failing/rolled-back transaction MUST survive caller rollback
        ctx_blocked = PrivacyRequestContext(
            tenant_id=str(ta), user_id=str(u_a1), session_id="sess-blk", agent_id="agent-blk"
        )
        async with rls_sm() as db:
            await _set_rls_tenant(db, ta)
            from app.modules.privacy_gateway import PrivacyBlockedError

            block_rule = PolicyRule(
                policy_id="11111111-1111-1111-1111-111111111199",
                name="block_pan",
                tenant_id=str(ta),
                entity_type="IN_PAN",
                action=PolicyAction.BLOCK,
            )
            with pytest.raises(PrivacyBlockedError):
                await gw.sanitize_async(
                    "Customer PAN ABCPE1234F",
                    db=db,
                    context=ctx_blocked,
                    policy_rules=[block_rule],
                )
            await db.rollback()  # Simulates FastAPI get_db() rollback on exception

        ctx_raw_restore = PrivacyRequestContext(
            tenant_id=str(ta), user_id=str(u_a1), session_id="sess-raw", agent_id="agent-raw"
        )
        async with rls_sm() as db:
            await _set_rls_tenant(db, ta)
            with pytest.raises(PrivacyRestorationError):
                await gw.restore_async(
                    "Customer <PERSON_gw_aabbccddeeff>",
                    db=db,
                    context=ctx_raw_restore,
                    authorizer=lambda *_: True,
                )
            await db.rollback()

        async with rls_sm() as db:
            await _set_rls_tenant(db, ta)
            blk_rows = (
                await db.execute(
                    select(PrivacyAuditEventModel).where(
                        PrivacyAuditEventModel.request_id == ctx_blocked.request_id,
                        PrivacyAuditEventModel.event_type == "policy_blocked",
                    )
                )
            ).scalars().all()
            assert len(blk_rows) == 1
            assert blk_rows[0].outcome == "blocked"

            raw_rows = (
                await db.execute(
                    select(PrivacyAuditEventModel).where(
                        PrivacyAuditEventModel.request_id == ctx_raw_restore.request_id,
                        PrivacyAuditEventModel.event_type == "restoration_denied",
                    )
                )
            ).scalars().all()
            assert len(raw_rows) == 1
            assert raw_rows[0].details_json.get("reason") == "untrusted_restoration_payload"

            # Free-text audit details MUST fail closed with PrivacyAuditError
            with pytest.raises(PrivacyAuditError):
                await PrivacyAuditService().record_event(
                    db,
                    context=ctx_raw_restore,
                    event_type="custom_evt",
                    outcome="info",
                    details={"message": "Customer Arun Kumar, PAN ABCPE1234F"},
                )
            await db.rollback()

        # 2. Least-privilege grants verify app role has ONLY SELECT + INSERT on privacy_audit_events,
        # and UPDATE / DELETE / TRUNCATE all fail for both app role and privileged table owner/superuser!
        async with admin_engine.begin() as conn:
            for priv, expected in (
                ("SELECT", True),
                ("INSERT", True),
                ("UPDATE", False),
                ("DELETE", False),
                ("TRUNCATE", False),
            ):
                has_priv = (
                    await conn.execute(
                        text("SELECT has_table_privilege(:role, 'privacy_audit_events', :priv)"),
                        {"role": RLS_ROLE_NAME, "priv": priv},
                    )
                ).scalar_one()
                assert bool(has_priv) is expected

        async with rls_sm() as db:
            await _set_rls_tenant(db, ta)
            with pytest.raises((DBAPIError, SQLAlchemyError)):
                await db.execute(update(PrivacyAuditEventModel).values(outcome="altered"))
            await db.rollback()
            await _set_rls_tenant(db, ta)
            with pytest.raises((DBAPIError, SQLAlchemyError)):
                await db.execute(delete(PrivacyAuditEventModel))
            await db.rollback()
            await _set_rls_tenant(db, ta)
            with pytest.raises((DBAPIError, SQLAlchemyError)):
                await db.execute(text("TRUNCATE TABLE privacy_audit_events"))
            await db.rollback()

        async with admin_sm() as db_owner:
            await _set_rls_tenant(db_owner, ta)
            with pytest.raises((DBAPIError, SQLAlchemyError)):
                await db_owner.execute(update(PrivacyAuditEventModel).values(outcome="owner_altered"))
            await db_owner.rollback()
            await _set_rls_tenant(db_owner, ta)
            with pytest.raises((DBAPIError, SQLAlchemyError)):
                await db_owner.execute(delete(PrivacyAuditEventModel))
            await db_owner.rollback()
            await _set_rls_tenant(db_owner, ta)
            with pytest.raises((DBAPIError, SQLAlchemyError)):
                await db_owner.execute(text("TRUNCATE TABLE privacy_audit_events"))
            await db_owner.rollback()
    finally:
        await rls_engine.dispose()
        await admin_engine.dispose()


@pytest.mark.asyncio
async def test_direct_untrusted_restoration_and_entry_metadata_checks(pg_rls_env):
    """Verify bare literal placeholders & forged envelopes fail closed directly at restoration boundary."""
    engine = create_async_engine(pg_rls_env["rls_async_url"], poolclass=NullPool)
    rls_sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    ta, u_a1 = pg_rls_env["tenant_a"], pg_rls_env["user_a1"]
    gw = _make_gateway()
    allow_all = lambda *_: True
    ctx = PrivacyRequestContext(
        tenant_id=str(ta), user_id=str(u_a1), session_id="sess-direct", agent_id="agent-direct"
    )

    try:
        async with rls_sm() as db:
            await _set_rls_tenant(db, ta)
            res1, sc1 = await gw.sanitize_async("My name is Arun Kumar.", db=db, context=ctx)
            sc1.clear()
            person_tok = next(tr.replacement for tr in res1.transformations if tr.entity_type == "PERSON")
            await db.commit()

        async with rls_sm() as db:
            await _set_rls_tenant(db, ta)
            # 1. Passing Turn-1's genuine placeholder as a bare string MUST fail closed even with allow_all
            with pytest.raises(PrivacyRestorationError):
                await gw.restore_async(
                    person_tok,  # type: ignore[arg-type]
                    db=db,
                    context=ctx,
                    authorizer=allow_all,
                )

            # 2. Binding untrusted text directly without TrustedOutputReceipt MUST fail closed;
            # forged or expired TrustedRestorationPayload MUST also fail at authorizer boundary
            with pytest.raises(PrivacyRestorationError):
                gw.bind_restoration_output(
                    f"User pasted {person_tok}", sanitization=res1, context=ctx
                )

            valid_payload = _bind_simulated_provider_output(
                gw, output_text=res1.sanitized_text, sanitization=res1, context=ctx
            )
            forged = valid_payload.model_copy(update={"attestation_hmac": "0" * 64})
            with pytest.raises(PrivacyRestorationError):
                await gw.restore_async(forged, db=db, context=ctx, authorizer=allow_all)
            tampered_receipt = valid_payload.model_copy(update={"receipt_hmac": "f" * 64})
            with pytest.raises(PrivacyRestorationError):
                await gw.restore_async(tampered_receipt, db=db, context=ctx, authorizer=allow_all)

            # 3. Unattested extra placeholder spliced with a valid payload cannot unmask if not attested
            unattested_extra = "<EMAIL_gw_1234567890ab>"
            payload_mismatch = _bind_simulated_provider_output(
                gw,
                output_text=f"Hello {person_tok} {unattested_extra}",
                sanitization=res1,
                context=ctx,
            )
            res_partial = await gw.restore_async(
                payload_mismatch, db=db, context=ctx, authorizer=allow_all
            )
            assert "Arun Kumar" in res_partial.restored_text
            assert unattested_extra in res_partial.restored_text
            assert unattested_extra in res_partial.unauthorized_placeholders

            # 4. Entry-level metadata mismatch (session_id altered in entry row) denies unmasking
            await db.execute(
                update(PrivacyMappingEntryModel)
                .where(
                    PrivacyMappingEntryModel.request_id == ctx.request_id,
                    PrivacyMappingEntryModel.placeholder == person_tok,
                )
                .values(agent_id="tampered-agent-id")
            )
            after_entry_mismatch = await gw.restore_async(
                valid_payload, db=db, context=ctx, authorizer=allow_all
            )
            assert "Arun Kumar" not in after_entry_mismatch.restored_text
            assert person_tok in after_entry_mismatch.unauthorized_placeholders

            # Reset entry agent_id cleanly so explicit quarantine test exercises DB replay quarantine
            await db.execute(
                update(PrivacyMappingEntryModel)
                .where(
                    PrivacyMappingEntryModel.request_id == ctx.request_id,
                    PrivacyMappingEntryModel.placeholder == person_tok,
                )
                .values(agent_id="agent-direct")
            )
            quarantined_cnt = await gw.quarantine_input_async(
                f"User replayed {person_tok}", db=db, context=ctx
            )
            assert quarantined_cnt == 1
            after_q = await gw.restore_async(
                valid_payload, db=db, context=ctx, authorizer=allow_all
            )
            assert "Arun Kumar" not in after_q.restored_text
            assert person_tok in after_q.unauthorized_placeholders
            await db.commit()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_force_rls_blocks_table_owner_and_verify_rls_catches_missing_force(pg_rls_env):
    """Prove FORCE ROW LEVEL SECURITY blocks a NOSUPERUSER table owner & startup fails if FORCE is absent."""
    s = get_settings()
    host = "127.0.0.1" if s.postgres_host in ("localhost", "127.0.0.1") else s.postgres_host
    admin_url, _rls_url, _sync_url = _pg_urls()
    owner_role = "pgw_table_owner_test"
    owner_pass = "pgw_owner_pass_45678"
    owner_url = f"postgresql+asyncpg://{owner_role}:{owner_pass}@{host}:{s.postgres_port}/{TEST_DB_NAME}"

    admin_engine = create_async_engine(admin_url, poolclass=NullPool)
    owner_engine = create_async_engine(owner_url, poolclass=NullPool)
    orig_core_engine = core_db.engine
    ta, tb = pg_rls_env["tenant_a"], pg_rls_env["tenant_b"]

    try:
        async with admin_engine.begin() as conn:
            await conn.execute(text(f"DROP ROLE IF EXISTS {owner_role}"))
            await conn.execute(
                text(
                    f"CREATE ROLE {owner_role} WITH LOGIN PASSWORD '{owner_pass}' "
                    "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT"
                )
            )
            for tbl in _PRIVACY_TABLES:
                await conn.execute(text(f"ALTER TABLE {tbl} OWNER TO {owner_role}"))

        # 1. Non-superuser TABLE OWNER is still isolated by FORCE ROW LEVEL SECURITY
        owner_sm = async_sessionmaker(owner_engine, class_=AsyncSession, expire_on_commit=False)
        async with owner_sm() as owner_db:
            await _set_rls_tenant(owner_db, tb)
            leaked = (await owner_db.execute(select(PrivacyMappingEntryModel))).scalars().all()
            assert leaked == []

        # 2. Enable RLS on tenants/users in the isolated test DB, verify verify_rls_enabled() passes,
        # then remove FORCE RLS on a privacy table -> verify_rls_enabled() MUST fail closed (RuntimeError),
        # and enforce_rls_on_tables() restores BOTH relrowsecurity and relforcerowsecurity.
        async with admin_engine.begin() as conn:
            await conn.execute(text("ALTER TABLE tenants ENABLE ROW LEVEL SECURITY"))
            await conn.execute(text("DROP POLICY IF EXISTS tenants_tenant_isolation ON tenants"))
            await conn.execute(text(
                "CREATE POLICY tenants_tenant_isolation ON tenants FOR ALL "
                "USING (id = COALESCE(NULLIF(current_setting('app.current_tenant', true), '')::uuid, '00000000-0000-0000-0000-000000000000'))"
            ))
            await core_db.enforce_rls_on_tables(conn, ("users",))

        core_db.engine = admin_engine
        assert await core_db.verify_rls_enabled() is True

        async with admin_engine.begin() as conn:
            await conn.execute(text("ALTER TABLE privacy_mapping_entries NO FORCE ROW LEVEL SECURITY"))

        with pytest.raises(RuntimeError, match="FORCE RLS verification FAILED"):
            await core_db.verify_rls_enabled()

        async with admin_engine.begin() as conn:
            await core_db.enforce_rls_on_tables(conn, core_db.PRIVACY_RLS_TABLES)

        assert await core_db.verify_rls_enabled() is True

        # Verify missing BEFORE TRUNCATE trigger also triggers fail-closed startup error
        async with admin_engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER IF EXISTS trg_privacy_audit_events_no_truncate ON privacy_audit_events"))

        with pytest.raises(RuntimeError, match="trg_privacy_audit_events_no_truncate"):
            await core_db.verify_rls_enabled()

        async with admin_engine.begin() as conn:
            await core_db.enforce_rls_on_tables(conn, core_db.PRIVACY_RLS_TABLES)

        assert await core_db.verify_rls_enabled() is True

        # 3. Simulated FORCE RLS error inside enforce_rls_on_tables MUST raise RuntimeError (never swallowed)
        class _FailingConn:
            async def execute(self, stmt, *args, **kwargs):
                sql = str(stmt)
                if "FORCE ROW LEVEL SECURITY" in sql:
                    raise PermissionError("simulated insufficient privilege for FORCE RLS")
                return None

        with pytest.raises(RuntimeError, match="RLS enable/force FAILED"):
            await core_db.enforce_rls_on_tables(_FailingConn(), ("privacy_mapping_entries",))
    finally:
        core_db.engine = orig_core_engine
        async with admin_engine.begin() as conn:
            for tbl in _PRIVACY_TABLES:
                await conn.execute(text(f"ALTER TABLE {tbl} OWNER TO {s.postgres_user}"))
            await conn.execute(text(f"DROP ROLE IF EXISTS {owner_role}"))
        await owner_engine.dispose()
        await admin_engine.dispose()


@pytest.mark.asyncio
async def test_transaction_local_tenant_guc_and_pool_non_leakage(pg_rls_env):
    """Verify get_db_with_tenant uses transaction-local set_config + after_begin & leaks 0 tenant state on pool reuse."""
    _admin_url, rls_url, _sync_url = _pg_urls()
    # Single-connection pool guarantees get_db_public reuses the exact physical PG connection!
    pooled_engine = create_async_engine(rls_url, pool_size=1, max_overflow=0)
    orig_session_local = core_db.AsyncSessionLocal
    ta = pg_rls_env["tenant_a"]

    try:
        core_db.AsyncSessionLocal = async_sessionmaker(
            pooled_engine, class_=AsyncSession, expire_on_commit=False
        )
        async with core_db.get_db_with_tenant(str(ta)) as db_a:
            cur1 = (
                await db_a.execute(text("SELECT current_setting('app.current_tenant', true)"))
            ).scalar_one()
            assert cur1 == str(ta)

            # Commit mid-session to force a brand-new transaction on the same session;
            # after_begin hook must automatically re-bind app.current_tenant locally.
            await db_a.commit()
            cur2 = (
                await db_a.execute(text("SELECT current_setting('app.current_tenant', true)"))
            ).scalar_one()
            assert cur2 == str(ta)

        # Now acquire a public session reusing the EXACT same physical pool connection
        async with aclosing(core_db.get_db_public()) as pub_gen:
            async for db_pub in pub_gen:
                leaked_setting = (
                    await db_pub.execute(text("SELECT NULLIF(current_setting('app.current_tenant', true), '')"))
                ).scalar_one()
                assert leaked_setting is None
                visible_entries = (await db_pub.execute(select(PrivacyMappingEntryModel))).scalars().all()
                assert visible_entries == []
                break
    finally:
        core_db.AsyncSessionLocal = orig_session_local
        await pooled_engine.dispose()


@pytest.mark.asyncio
async def test_runtime_database_role_verification_and_migration_role_separation(pg_rls_env):
    """Verify startup detects unsafe SUPERUSER/BYPASSRLS runtime roles and preserves migration role separation."""
    admin_url, rls_url, _sync_url = _pg_urls()
    admin_engine = create_async_engine(admin_url, poolclass=NullPool)
    rls_engine = create_async_engine(rls_url, poolclass=NullPool)
    bypass_role = "pgw_bypass_unsafe_role"
    bypass_pass = "pgw_bypass_pass_12345"
    s = get_settings()
    host = "127.0.0.1" if s.postgres_host in ("localhost", "127.0.0.1") else s.postgres_host
    bypass_url = f"postgresql+asyncpg://{bypass_role}:{bypass_pass}@{host}:{s.postgres_port}/{TEST_DB_NAME}"
    bypass_engine = create_async_engine(bypass_url, poolclass=NullPool)

    try:
        # 1. Superuser role detected as unsafe (diagnoses when strict=False, fails closed when strict=True)
        async with admin_engine.begin() as conn:
            diag = await core_db.verify_runtime_database_role(conn, strict=False)
            assert diag["rls_safe"] is False
            assert diag["is_superuser"] is True

        with pytest.raises(RuntimeError, match="UNSAFE PostgreSQL runtime role"):
            async with admin_engine.begin() as conn:
                await core_db.verify_runtime_database_role(conn, strict=True)

        # 2. NOSUPERUSER + BYPASSRLS role also rejected in strict mode
        async with admin_engine.begin() as conn:
            await conn.execute(text(f"DROP ROLE IF EXISTS {bypass_role}"))
            await conn.execute(
                text(
                    f"CREATE ROLE {bypass_role} WITH LOGIN PASSWORD '{bypass_pass}' "
                    "NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT"
                )
            )
        async with bypass_engine.begin() as conn:
            bypass_diag = await core_db.verify_runtime_database_role(conn, strict=False)
            assert bypass_diag["rls_safe"] is False
            assert bypass_diag["has_bypassrls"] is True
        with pytest.raises(RuntimeError, match="UNSAFE PostgreSQL runtime role"):
            async with bypass_engine.begin() as conn:
                await core_db.verify_runtime_database_role(conn, strict=True)

        # 3. Dedicated NOSUPERUSER NOBYPASSRLS runtime role passes strict startup verification
        async with rls_engine.begin() as conn:
            safe_diag = await core_db.verify_runtime_database_role(conn, strict=True)
            assert safe_diag["role"] == RLS_ROLE_NAME
            assert safe_diag["is_superuser"] is False
            assert safe_diag["has_bypassrls"] is False
            assert safe_diag["rls_safe"] is True

        # 4. Separate privileged migration role preserves Alembic downgrade -> upgrade even when
        # runtime POSTGRES_USER points to locked-down NOSUPERUSER role (and POSTGRES_APP_ROLE auto-restricts).
        import subprocess
        import sys

        sub_env = dict(os.environ)
        sub_env.update(
            {
                "POSTGRES_HOST": host,
                "POSTGRES_PORT": str(s.postgres_port),
                "POSTGRES_DB": TEST_DB_NAME,
                "POSTGRES_USER": RLS_ROLE_NAME,
                "POSTGRES_PASSWORD": RLS_ROLE_PASS,
                "POSTGRES_MIGRATION_USER": s.postgres_user,
                "POSTGRES_MIGRATION_PASSWORD": s.postgres_password,
                "POSTGRES_APP_ROLE": RLS_ROLE_NAME,
            }
        )
        sub_cmd = [
            sys.executable,
            "-c",
            (
                "from alembic.config import Config; from alembic import command; "
                "c = Config('alembic.ini'); "
                "command.downgrade(c, 'c7f8a9b0c1d2'); "
                "command.upgrade(c, 'd8e9f0a1b2c3')"
            ),
        ]
        proc = subprocess.run(sub_cmd, env=sub_env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"Alembic migration failed: {proc.stderr}\n{proc.stdout}"
        async with admin_engine.begin() as conn:
            has_upd = (
                await conn.execute(
                    text("SELECT has_table_privilege(:r, 'privacy_audit_events', 'UPDATE')"),
                    {"r": RLS_ROLE_NAME},
                )
            ).scalar_one()
            has_ins = (
                await conn.execute(
                    text("SELECT has_table_privilege(:r, 'privacy_audit_events', 'INSERT')"),
                    {"r": RLS_ROLE_NAME},
                )
            ).scalar_one()
            assert has_upd is False
            assert has_ins is True
    finally:
        await bypass_engine.dispose()
        async with admin_engine.begin() as conn:
            await conn.execute(text(f"DROP ROLE IF EXISTS {bypass_role}"))
        await rls_engine.dispose()
        await admin_engine.dispose()
