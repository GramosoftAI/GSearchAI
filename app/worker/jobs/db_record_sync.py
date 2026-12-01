"""ARQ Background Jobs & Periodic Scheduler for Live Structured DB Synchronization."""

from datetime import datetime, timedelta, timezone
import logging
from typing import Optional
import uuid

from sqlalchemy import select

from app.core.database import get_db_with_tenant, AsyncSessionLocal
from app.modules.database_knowledgebase.models.database_knowledgebase import DatabaseKnowledgebase
from app.modules.database_knowledgebase.models.structured_sync import DBSyncCheckpoint
from app.modules.database_knowledgebase.structured_records.sync_engine import SyncOrchestratorService

logger = logging.getLogger(__name__)

_RECONCILE_INTERVAL_HOURS = 6


async def db_record_sync_job(
    ctx: dict,
    tenant_id: str,
    kb_id: str,
    mode: str = "incremental",
    schema_name: Optional[str] = None,
    table_name: Optional[str] = None,
) -> dict:
    """Execute initial backfill, incremental sync, or snapshot reconciliation for a DB KB."""
    logger.info(f"[ARQ] Starting db_record_sync_job: kb={kb_id}, tenant={tenant_id}, mode={mode}")
    async with get_db_with_tenant(tenant_id) as db:
        svc = SyncOrchestratorService(db=db, tenant_id=tenant_id)
        return await svc.run_sync(
            kb_id=uuid.UUID(kb_id),
            mode=mode,
            schema_name=schema_name,
            table_name=table_name,
        )


async def db_record_sync_cron(ctx: dict) -> dict:
    """Periodic ARQ cron job scanning active DB KBs with configured structured_profiles."""
    synced_kbs = 0
    failed_kbs = 0
    now = datetime.now(timezone.utc)

    async with AsyncSessionLocal() as admin_db:
        stmt = select(
            DatabaseKnowledgebase.id,
            DatabaseKnowledgebase.tenant_id,
            DatabaseKnowledgebase.settings,
        ).where(
            DatabaseKnowledgebase.is_active == True,  # noqa: E712
        )
        rows = (await admin_db.execute(stmt)).all()

    for kb_id, tenant_id, kb_settings in rows:
        if not isinstance(kb_settings, dict) or not kb_settings.get("structured_profiles"):
            continue
        try:
            async with get_db_with_tenant(str(tenant_id)) as db:
                ckpts = (
                    await db.execute(
                        select(DBSyncCheckpoint).where(
                            DBSyncCheckpoint.tenant_id == tenant_id,
                            DBSyncCheckpoint.db_knowledgebase_id == kb_id,
                        )
                    )
                ).scalars().all()

                needs_reconcile = any(
                    c.last_reconciliation_at is None
                    or (now - (
                        c.last_reconciliation_at
                        if c.last_reconciliation_at.tzinfo
                        else c.last_reconciliation_at.replace(tzinfo=timezone.utc)
                    )) >= timedelta(hours=_RECONCILE_INTERVAL_HOURS)
                    for c in ckpts
                )
                mode = "reconcile" if needs_reconcile else "incremental"
                svc = SyncOrchestratorService(db=db, tenant_id=tenant_id)
                await svc.run_sync(kb_id=kb_id, mode=mode)
                synced_kbs += 1
        except Exception as exc:
            failed_kbs += 1
            logger.warning(f"[ARQ] db_record_sync_cron failed for kb={kb_id}: {exc}")

    return {"synced_kbs": synced_kbs, "failed_kbs": failed_kbs}
