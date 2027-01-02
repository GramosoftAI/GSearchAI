"""FastAPI Endpoints for NEW_DB Module

Provides REST endpoints for database registration, fast schema sync (Markdown + pgvector),
and grounded natural-language database querying.
"""

from fastapi import APIRouter, Depends, Request, HTTPException, status, Query
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Optional, List, Dict, Any
import uuid
import logging

from app.core.database import get_db
from app.core.observability import extract_traceparent
from app.modules.database_knowledgebase.observability.langfuse_bridge import dbkb_workflow_trace
from app.modules.database_knowledgebase.visualization.models import (
    ChartSwitchRequest,
    VisualizationResponse,
)
from .service import NewDBService
from .schemas import (
    DBConnectionConfig,
    ConnectionTestResult,
    RegisterDatabaseRequest,
    RegisterDatabaseResponse,
    SyncResult,
    QueryRequest,
    QueryResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/new-db",
    tags=["NEW_DB (Grounded Docs Architecture)"],
)


def get_new_db_service(request: Request, db: AsyncSession = Depends(get_db)) -> NewDBService:
    """Dependency helper injecting tenant-scoped NewDBService."""
    tenant_id = str(getattr(request.state, "tenant_id", "00000000-0000-0000-0000-000000000000"))
    user_id = getattr(getattr(request, "state", None), "user_id", None)
    svc = NewDBService(db=db, tenant_id=tenant_id, user_id=user_id)
    svc._request_id = getattr(getattr(request, "state", None), "request_id", None)
    svc._trace_correlation = extract_traceparent(getattr(request, "headers", None))
    return svc


@router.post(
    "/test-connection",
    response_model=ConnectionTestResult,
    summary="Test Ad-Hoc Database Connection",
    description="Tests target database connectivity, latency, and server version before persisting.",
)
async def test_connection(
    config: DBConnectionConfig,
    service: NewDBService = Depends(get_new_db_service),
):
    return await service.test_adhoc_connection(config)


@router.post(
    "",
    response_model=RegisterDatabaseResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register Database Knowledgebase",
    description="Securely registers a new database source with encrypted credentials.",
)
async def register_database(
    payload: RegisterDatabaseRequest,
    request: Request,
    service: NewDBService = Depends(get_new_db_service),
):
    user_id_str = getattr(request.state, "user_id", None)
    user_id = uuid.UUID(str(user_id_str)) if user_id_str else uuid.uuid4()
    return await service.register_database(
        user_id=user_id,
        name=payload.name,
        config=payload.connection,
        description=payload.description,
    )


@router.post(
    "/{id}/sync",
    response_model=SyncResult,
    summary="Sync Database (Introspect + Markdown Docs + pgvector)",
    description="Fast 1-click sync: Introspects tables, generates Markdown cheat sheets, and indexes vectors into pgvector. No heavy 7-stage profiling queue!",
)
async def sync_database(
    id: uuid.UUID,
    service: NewDBService = Depends(get_new_db_service),
):
    try:
        with dbkb_workflow_trace(
            name="new_db_sync",
            module="new_db",
            entry_point="new_db_http",
            tenant_id=service.tenant_id,
            user_id=getattr(service, "user_id", None),
            kb_id=id,
            request_id=getattr(service, "_request_id", None),
            correlation=getattr(service, "_trace_correlation", None),
        ):
            return await service.sync_database(kb_id=id)
    except Exception as e:
        logger.error(f"[NEW_DB] Sync failed for KB {id}: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Sync failed: {e}")


def get_new_db_visualization_service():
    """Factory helper providing VisualizationService for direct NEW_DB route."""
    from app.modules.database_knowledgebase.visualization.service import VisualizationService
    return VisualizationService()


@router.post(
    "/{id}/query",
    response_model=QueryResponse,
    summary="Query Database (Grounded Docs Pipeline)",
    description="Answers natural-language question using pgvector table doc retrieval, entity resolution, AST-validated SQL generation, read-only execution, and synthesis.",
)
async def query_database(
    id: uuid.UUID,
    payload: QueryRequest,
    request: Request = None,
    service: NewDBService = Depends(get_new_db_service),
):
    try:
        with dbkb_workflow_trace(
            name="new_db_query",
            module="new_db",
            entry_point="new_db_http",
            tenant_id=service.tenant_id,
            user_id=getattr(service, "user_id", None),
            kb_id=id,
            request_id=getattr(service, "_request_id", None),
            query=payload.query,
            correlation=getattr(service, "_trace_correlation", None),
            metadata={"top_k_tables": payload.top_k_tables, "model": payload.model},
        ):
            raw_user_id = getattr(request.state, "user_id", None) if hasattr(request, "state") else None
            effective_user_id = str(raw_user_id) if raw_user_id else None
            caller_user_uuid = None
            if raw_user_id:
                try:
                    caller_user_uuid = uuid.UUID(str(raw_user_id))
                except (ValueError, TypeError):
                    caller_user_uuid = None

            resp = await service.query_database(
                kb_id=id,
                user_query=payload.query,
                top_k=payload.top_k_tables,
                model=payload.model,
                resolved_entities=payload.resolved_entities,
                user_id=caller_user_uuid,
            )
            from app.core.config import get_settings
            from app.modules.database_knowledgebase.masking import load_masked_column_rules
            from app.modules.database_knowledgebase.visualization.service import VisualizationService

            settings = get_settings()
            if (
                VisualizationService.is_enabled(settings, payload.include_visualization)
                and resp.success
                and not getattr(resp, "disambiguation_options", None)
            ):
                try:
                    masked_rules = await load_masked_column_rules(
                        service.db, user_id=caller_user_uuid, kb_id=id
                    )
                    viz_svc = get_new_db_visualization_service()
                    resp.visualization = await viz_svc.generate_visualization(
                        user_question=payload.query,
                        query_result=resp,
                        tenant_id=service.tenant_id,
                        user_id=effective_user_id,
                        kb_id=str(id),
                        masked_rules=masked_rules,
                        executed_sql=getattr(resp, "sql", None),
                    )
                except Exception as viz_err:
                    logger.warning(
                        f"[NEW_DB] Visualization isolated failure for KB {id}: "
                        f"{type(viz_err).__name__}: {viz_err}"
                    )
            return resp
    except ValueError as val_err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(val_err))
    except Exception as e:
        logger.error(f"[NEW_DB] Query failed for KB {id}: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Query failed: {e}")


@router.post(
    "/{id}/visualization/switch",
    response_model=VisualizationResponse,
    summary="Switch Chart Type for Retained NEW_DB Query Result",
    description="Rebuilds an Apache ECharts option for a supported alternative chart type using the retained result without re-executing SQL or calling the LLM.",
)
async def switch_new_db_visualization(
    id: uuid.UUID,
    payload: ChartSwitchRequest,
    request: Request,
    service: NewDBService = Depends(get_new_db_service),
):
    from app.core.config import get_settings
    from app.modules.database_knowledgebase.visualization.service import VisualizationService

    settings = get_settings()
    if not VisualizationService.is_enabled(settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Visualization feature is disabled.",
        )

    try:
        await service.get_connection_config(id)
    except ValueError as val_err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(val_err),
        )

    raw_user_id = getattr(request.state, "user_id", None) if hasattr(request, "state") else None
    effective_user_id = str(raw_user_id) if raw_user_id else None

    try:
        viz_svc = get_new_db_visualization_service()
        return await viz_svc.switch_chart_type(
            result_id=payload.result_id,
            requested_chart_type=payload.chart_type,
            tenant_id=service.tenant_id,
            user_id=effective_user_id,
            kb_id=str(id),
        )
    except Exception as exc:
        code, detail = VisualizationService.resolve_switch_http_error(exc)
        raise HTTPException(status_code=code, detail=detail)


@router.get(
    "/{id}/docs",
    summary="Get Table Markdown Cheat Sheets",
    description="Fetches the AI-understandable Markdown cheat sheets generated and indexed for this database.",
)
async def get_table_docs(
    id: uuid.UUID,
    table: Optional[str] = Query(None, description="Optional table name filter"),
    service: NewDBService = Depends(get_new_db_service),
):
    docs = await service.get_table_docs(kb_id=id, table_name=table)
    return {"success": True, "count": len(docs), "docs": docs}


@router.get(
    "/{id}/health",
    summary="Database Health Check",
    description="Verifies connection health to the client database.",
)
async def check_health(
    id: uuid.UUID,
    service: NewDBService = Depends(get_new_db_service),
):
    _, config = await service.get_connection_config(id)
    test_res = await service.test_adhoc_connection(config)
    return {
        "success": test_res.success,
        "latency_ms": test_res.latency_ms,
        "server_version": test_res.server_version,
        "error": test_res.error_message,
    }
