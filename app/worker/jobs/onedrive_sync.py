import logging
from typing import Dict, Any, List, Optional
from app.core.database import AsyncSessionLocal
from app.core.observability import extract_traceparent, workflow_trace
from app.modules.knowledge_bases.service import KnowledgeBaseService

logger = logging.getLogger(__name__)

async def onedrive_sync_job(
    ctx: Dict[Any, Any],
    kb_id: str,
    tenant_id: str,
    credentials: Dict[str, Any],
    file_ids: Optional[List[str]] = None,
    folder_ids: Optional[List[str]] = None,
    traceparent: Optional[str] = None,
) -> dict:
    """
    Background worker job to synchronize OneDrive files to PostgreSQL & Neo4j.
    """
    logger.info(f"Starting background onedrive_sync_job for KB {kb_id}, tenant {tenant_id}")
    corr = extract_traceparent({"traceparent": traceparent}) if traceparent else None
    async with workflow_trace(
        name="arq_onedrive_sync",
        module="onedrive_connector",
        entry_point="worker.onedrive_sync_job",
        tenant_id=str(tenant_id),
        user_id="system",
        session_id=f"kb-{kb_id}",
        correlation=corr,
        link_as_child=bool(corr and (corr.trace_id or corr.traceparent)),
        is_background_job=True,
        omit_content=True,
        tags=["worker", "arq", "connector", "onedrive"],
        metadata={
            "kb_id": str(kb_id),
            "file_id_count": len(file_ids or []),
            "folder_id_count": len(folder_ids or []),
            "has_credentials": bool(credentials),
        },
    ) as obs:
        try:
            async with AsyncSessionLocal() as db:
                service = KnowledgeBaseService(db, tenant_id)
                res = await service.sync_onedrive_source(
                    kb_id=kb_id,
                    credentials_dict=credentials,
                    file_ids=file_ids,
                    folder_ids=folder_ids,
                )
                logger.info(f"Finished onedrive_sync_job for KB {kb_id}: {res}")
                if isinstance(res, dict) and res.get("success"):
                    data = res.get("data") or {}
                    obs.set_output({
                        "success": True,
                        "files_synced": data.get("files_synced", 0),
                        "folders_synced": data.get("folders_synced", 0),
                    })
                else:
                    obs.set_error((res or {}).get("error") if isinstance(res, dict) else "onedrive_sync_failed")
                return res
        except Exception as e:
            logger.error(f"onedrive_sync_job failed for KB {kb_id}: {e}", exc_info=True)
            obs.set_error(e)
            return {"success": False, "error": str(e)}

