import logging
from typing import Dict, Any, List, Optional
from app.core.database import AsyncSessionLocal
from app.core.observability import extract_traceparent, workflow_trace
from app.modules.knowledge_bases.service import KnowledgeBaseService

logger = logging.getLogger(__name__)

async def google_drive_sync_job(
    ctx: Dict[Any, Any],
    kb_id: str,
    tenant_id: str,
    credentials: Dict[str, Any],
    folder_urls: Optional[List[str]] = None,
    file_ids: Optional[List[str]] = None,
    folder_ids: Optional[List[str]] = None,
    user_email: Optional[str] = None,
    traceparent: Optional[str] = None,
) -> dict:
    """
    Background worker job to synchronize Google Drive files to PostgreSQL & Neo4j.
    """
    logger.info(f"Starting background google_drive_sync_job for KB {kb_id}, tenant {tenant_id}")
    corr = extract_traceparent({"traceparent": traceparent}) if traceparent else None
    async with workflow_trace(
        name="arq_google_drive_sync",
        module="google_drive_connector",
        entry_point="worker.google_drive_sync_job",
        tenant_id=str(tenant_id),
        user_id="system",
        session_id=f"kb-{kb_id}",
        correlation=corr,
        link_as_child=bool(corr and (corr.trace_id or corr.traceparent)),
        is_background_job=True,
        omit_content=True,
        tags=["worker", "arq", "connector", "google_drive"],
        metadata={
            "kb_id": str(kb_id),
            "folder_url_count": len(folder_urls or []),
            "file_id_count": len(file_ids or []),
            "folder_id_count": len(folder_ids or []),
            "has_credentials": bool(credentials),
        },
    ) as obs:
        try:
            import importlib
            import app.modules.knowledge_bases.service as kb_service_mod
            importlib.reload(kb_service_mod)
            async with AsyncSessionLocal() as db:
                service = kb_service_mod.KnowledgeBaseService(db, tenant_id)
                res = await service.sync_google_drive_source(
                    kb_id=kb_id,
                    credentials_dict=credentials,
                    folder_urls=folder_urls,
                    file_ids=file_ids,
                    folder_ids=folder_ids,
                    user_email=user_email
                )
                logger.info(f"Finished google_drive_sync_job for KB {kb_id}: {res}")
                if isinstance(res, dict) and res.get("success"):
                    data = res.get("data") or {}
                    obs.set_output({
                        "success": True,
                        "files_synced": data.get("files_synced", 0),
                        "folders_synced": data.get("folders_synced", 0),
                    })
                else:
                    obs.set_error((res or {}).get("error") if isinstance(res, dict) else "google_drive_sync_failed")
                return res
        except Exception as e:
            logger.error(f"google_drive_sync_job failed for KB {kb_id}: {e}", exc_info=True)
            obs.set_error(e)
            return {"success": False, "error": str(e)}
