"""Real PostgreSQL integration tests verifying Alembic upgrade/rollback, strict RLS,
envelope key rotation, TTL cleanup, concurrency, isolation, and audit logs.
"""

from __future__ import annotations

import asyncio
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

from app.core.config import get_settings
from app.modules.auth.models import Tenant, User
from app.modules.privacy_gateway import (
    PolicyAction,
    PrivacyAuditEventModel,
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

            await conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {RLS_ROLE_NAME}"))
            await conn.execute(text(f"GRANT SELECT ON tenants, users TO {RLS_ROLE_NAME}"))
            await conn.execute(
                text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {', '.join(_PRIVACY_TABLES)} TO {RLS_ROLE_NAME}")
            )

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

            # Cross-tenant UPDATE affects 0 rows
            upd_sess = await db_b.execute(update(PrivacyMappingSessionModel).values(status="revoked"))
            assert upd_sess.rowcount == 0
            upd_pol = await db_b.execute(update(PrivacyPolicyModel).values(priority=999))
            assert upd_pol.rowcount == 0
            upd_audit = await db_b.execute(update(PrivacyAuditEventModel).values(outcome="tampered"))
            assert upd_audit.rowcount == 0

            # Cross-tenant DELETE affects 0 rows
            del_entry = await db_b.execute(delete(PrivacyMappingEntryModel))
            del_sess = await db_b.execute(delete(PrivacyMappingSessionModel))
            del_pol = await db_b.execute(delete(PrivacyPolicyModel))
            del_ver = await db_b.execute(delete(PrivacyPolicyVersionModel))
            del_audit = await db_b.execute(delete(PrivacyAuditEventModel))
            assert del_entry.rowcount == 0
            assert del_sess.rowcount == 0
            assert del_pol.rowcount == 0
            assert del_ver.rowcount == 0
            assert del_audit.rowcount == 0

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

            # PostgreSQL CHECK constraint blocks secret insertion (inside savepoint so valid session stays committed)
            try:
                async with db.begin_nested():
                    db.add(
                        PrivacyMappingEntryModel(
                            id=uuid.uuid4(),
                            tenant_id=ta,
                            session_record_id=uuid.UUID(res.persistent_session_id),
                            request_id=ctx.request_id,
                            placeholder="<API_KEY_gw_1234567890ab>",
                            value_hmac="a" * 64,
                            entity_type="API_KEY",
                            entity_category="secret",
                            sensitivity_level="critical",
                            restoration_policy="eligible",
                            key_id="pgw-kek-v1",
                            ciphertext_b64="v1:bad",
                            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                        )
                    )
                    await db.flush()
                pytest.fail("Expected PostgreSQL CHECK constraint failure for secret category entry")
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

            # Missing authorizer -> default deny
            with pytest.raises(PrivacyRestorationError):
                await gw.restore_async(
                    res.sanitized_text, db=db, context=ctx, allowed_placeholders=[person_tok]
                )

            # Inactive User ORM denied restoration
            with pytest.raises(PrivacyRestorationError):
                await gw.restore_async(
                    res.sanitized_text, db=db, context=ctx, authorizer=allow_all, principal=user_a_inactive_orm
                )

            # Cross-tenant principal rejected
            with pytest.raises(PrivacyRestorationError):
                await gw.restore_async(
                    res.sanitized_text,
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
                    await gw.restore_async(res.sanitized_text, db=db, context=bad_ctx, authorizer=allow_all)

            # Authorized owner restoration succeeds cleanly
            ok = await gw.restore_async(
                res.sanitized_text, db=db, context=ctx, authorizer=allow_all, principal=user_a1_orm
            )
            assert "Arun Kumar" in ok.restored_text
            assert "arun.pg@example.com" in ok.restored_text
            assert "[REDACTED_SECRET]" in ok.restored_text
            assert secret_tok not in ok.restored_text

            # Admin break-glass override works when explicitly enabled and active admin User ORM supplied
            admin_ok = await gw.restore_async(
                res.sanitized_text,
                db=db,
                context=PrivacyRequestContext(
                    request_id=ctx.request_id,
                    tenant_id=str(ta),
                    user_id=str(u_a_admin),
                    session_id="sess-persist-1",
                    agent_id="agent-persist-1",
                ),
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
            after_replay = await gw.restore_async(
                res_turn2.sanitized_text,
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
            rest_v2 = await gw_v2_only.restore_async(res.sanitized_text, db=db, context=ctx_rot, authorizer=allow_all)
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
                await gw_v2_only.restore_async(res.sanitized_text, db=db, context=ctx_rot, authorizer=allow_all)

            # Revocation denies restoration
            await gw_v2_only.mapping_repository.revoke_session(db, tenant_id=ta, request_id=ctx_conc.request_id)
            with pytest.raises(PrivacyRestorationError):
                await gw_v2_only.restore_async(s1.sanitized_text, db=db, context=ctx_conc, authorizer=allow_all)

            # Expiration denies restoration and bounded cleanup purges expired rows
            ctx_exp = PrivacyRequestContext(tenant_id=str(ta), user_id=str(u_a1), session_id="sess-exp", agent_id="agent-exp")
            past_time = datetime.now(timezone.utc) - timedelta(hours=2)
            res_exp, sc_exp = await gw_v2_only.sanitize_async(
                "My name is Arun Kumar (arun@example.com).", db=db, context=ctx_exp, now=past_time
            )
            sc_exp.clear()
            assert res_exp.persistent_session_id is not None
            assert res_exp.masked_count >= 1
            with pytest.raises(PrivacyRestorationError):
                await gw_v2_only.restore_async(res_exp.sanitized_text, db=db, context=ctx_exp, authorizer=allow_all)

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

            t1 = time.perf_counter()
            rest = await gw.restore_async(res1.sanitized_text, db=db, context=ctx2, authorizer=lambda *_a: True)
            restore_ms = (time.perf_counter() - t1) * 1000.0
            sc1.clear()
            await db.commit()

        assert "Arun Kumar" in rest.restored_text
        assert sanitize_ms < 2000.0
        assert restore_ms < 1000.0
        print(f"PHASE2_BENCH_SANITIZE_PERSIST_MS={sanitize_ms:.2f} RESTORE_DB_MS={restore_ms:.2f}")
    finally:
        await engine.dispose()
