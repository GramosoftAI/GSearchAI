"""ARQ Background Jobs & Periodic Scheduler for Live Structured DB Synchronization."""

from datetime import datetime, timedelta, timezone
import logging
from typing import Optional
import uuid

from sqlalchemy import select

from app.core.database import get_db_with_tenant, AsyncSessionLocal
from app.core.observability import extract_traceparent
from app.modules.database_knowledgebase.models.database_knowledgebase import DatabaseKnowledgebase
from app.modules.database_knowledgebase.models.structured_sync import DBSyncCheckpoint
from app.modules.database_knowledgebase.observability.langfuse_bridge import (
    dbkb_stage_span,
    dbkb_workflow_trace,
    safe_stage_update,
)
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
    traceparent: Optional[str] = None,
) -> dict:
    """Execute initial backfill, incremental sync, or snapshot reconciliation for a DB KB."""
    logger.info(f"[ARQ] Starting db_record_sync_job: kb={kb_id}, tenant={tenant_id}, mode={mode}")
    corr = extract_traceparent({"traceparent": traceparent}) if traceparent else None
    job_id = ctx.get("job_id") if isinstance(ctx, dict) else None
    with dbkb_workflow_trace(
        name="arq_db_record_sync_job",
        module="database_knowledgebase",
        entry_point="arq_worker",
        tenant_id=tenant_id,
        kb_id=kb_id,
        request_id=job_id,
        correlation=corr,
        metadata={"mode": mode, "schema_name": schema_name, "table_name": table_name},
        is_background_job=True,
        flush_on_exit=True,
        reuse_active_trace=False,
    ) as obs:
        async with get_db_with_tenant(tenant_id) as db:
            svc = SyncOrchestratorService(db=db, tenant_id=tenant_id)
            res = await svc.run_sync(
                kb_id=uuid.UUID(kb_id),
                mode=mode,
                schema_name=schema_name,
                table_name=table_name,
            )
            obs.set_output({"success": res.get("success", True), "profiles_synced": len(res.get("results", []))})
            return res


async def db_record_sync_cron(ctx: dict) -> dict:
    """Periodic ARQ cron job scanning active DB KBs with configured structured_profiles."""
    synced_kbs = 0
    failed_kbs = 0
    now = datetime.now(timezone.utc)
    job_id = ctx.get("job_id") if isinstance(ctx, dict) else None

    with dbkb_workflow_trace(
        name="arq_db_record_sync_cron",
        module="database_knowledgebase",
        entry_point="arq_cron",
        tenant_id="system",
        request_id=job_id,
        is_background_job=True,
        flush_on_exit=True,
        reuse_active_trace=False,
    ) as obs:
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
                with dbkb_stage_span("cron_kb_sync", metadata={"kb_id": str(kb_id), "tenant_id": str(tenant_id)}) as kb_sp:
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
                        safe_stage_update(kb_sp, output={"mode": mode, "synced": True})
            except Exception as exc:
                failed_kbs += 1
                logger.warning(f"[ARQ] db_record_sync_cron failed for kb={kb_id}: {exc}")

        out = {"synced_kbs": synced_kbs, "failed_kbs": failed_kbs}
        obs.set_output(out)
        return out
