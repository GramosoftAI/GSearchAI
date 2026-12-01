"""ARQ Worker Jobs for Optional Agent-Isolated DuckDB Table Synchronization."""

import logging
import uuid
from sqlalchemy import select

from app.core.database import get_db_with_tenant
from app.modules.database_knowledgebase.models.duckdb_table import DBDuckDBTable
from app.modules.database_knowledgebase.structured_records.duckdb_table_service import DuckDBTableKBService

logger = logging.getLogger(__name__)


async def duckdb_table_sync_job(ctx, tenant_id: str, kb_id: str, table_id: str):
    """Synchronize one explicitly synced DuckDB table snapshot."""
    async with get_db_with_tenant(tenant_id) as db:
        svc = DuckDBTableKBService(db=db, tenant_id=tenant_id)
        rec = await svc.sync_table_now(kb_id=uuid.UUID(kb_id), table_id=uuid.UUID(table_id))
        await db.commit()
        return {
            "table_id": str(rec.id),
            "row_count": rec.row_count,
            "sync_status": rec.sync_status,
            "inserted": rec.last_sync_inserted,
            "updated": rec.last_sync_updated,
            "deleted": rec.last_sync_deleted,
        }


async def duckdb_table_sync_cron(ctx):
    """Scheduled worker that syncs ONLY DBDuckDBTable rows with sync_enabled=True."""
    from app.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(DBDuckDBTable.tenant_id, DBDuckDBTable.db_knowledgebase_id, DBDuckDBTable.id).where(
                    DBDuckDBTable.sync_enabled == True  # noqa: E712
                )
            )
        ).all()

    synced = 0
    for t_id, kb_id, tbl_id in rows:
        try:
            async with get_db_with_tenant(str(t_id)) as db:
                svc = DuckDBTableKBService(db=db, tenant_id=str(t_id))
                await svc.sync_table_now(kb_id=kb_id, table_id=tbl_id)
                await db.commit()
                synced += 1
        except Exception as exc:
            logger.error(f"[duckdb_sync_cron] Sync failed for table {tbl_id}: {exc}")
    return {"tables_synced": synced}
