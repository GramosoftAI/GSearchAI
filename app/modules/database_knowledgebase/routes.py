"""Database Knowledgebase FastAPI Endpoints

Provides REST APIs for managing database knowledgebases, testing connections,
running deterministic schema introspection, and retrieving canonical schemas.

CRITICAL SECURITY:
- Multi-tenancy is enforced on EVERY request via TenantContextMiddleware and RLS.
- Database credentials and passwords are NEVER returned in any endpoint response.
- Tenant ID is ALWAYS extracted from request.state.tenant_id, NEVER from query/body parameters.
"""

from fastapi import APIRouter, Depends, Request, status, Query, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Optional, List, Dict, Any
import asyncio
import uuid
import logging
from datetime import datetime

from app.core.database import get_db
from app.core.llm.deepinfra_runtime import (
    build_trusted_privacy_context,
    get_active_privacy_context,
    privacy_request_context,
)
from app.core.llm.gateway.exceptions import EgressContextValidationError
from .services.service import DatabaseKnowledgebaseService
from .schemas.api import (
    DatabaseKnowledgebaseCreate,
    DatabaseKnowledgebaseUpdate,
    DatabaseKnowledgebaseResponse,
    DatabaseKnowledgebaseListResponse,
    DatabaseSchemaResponse,
    SchemaSnapshotResponse,
    SchemaRetrievalApiRequest,
    QueryPlanApiRequest,
    GenerateSQLApiRequest,
    DatabaseQueryApiRequest,
    StandardApiResponse,
    GlossaryConfirmApiRequest,
    UserMappingBatchRequest,
    TableAliasSaveRequest,
    TableAliasResponse,
    TableAliasItem,
    ColumnAliasItem,
    ColumnAliasSaveRequest,
    ColumnAliasResponse,
    ValueAliasConfirmRequest,
    ValueAliasListResponse,
    StatusMappingUpdateRequest,
    StructuredProfileResponse,
    RecordSyncTriggerRequest,
    DuckDBTableLoadRequest,
    DuckDBSyncConfigRequest,
    ColumnMappingBatchSaveRequest,
    ColumnMappingDraftRequest,
    ColumnMappingVerifyRequest,
    ColumnMaskingUpdateRequest,
    ColumnMaskingResponse,
    ResolvePhraseRequest,
    SemanticMetricRequest,
    ApprovedJoinRequest,
    UnmatchedTermResolveRequest,
    ValueMappingSaveRequest,
    ValueMappingDraftRequest,
)
from .retrieval.retriever import SchemaRetrievalResult
from .planning.models import QueryPlanIR
from .sql_generator.repair import ValidatedCandidateSQL
from .execution import CanonicalQueryResult, ExecutionConfig
from .answering import GroundedDatabaseAnswer
from .visualization.models import ChartSwitchRequest, VisualizationResponse
from .schemas.connection import DatabaseConnectionConfig, ConnectionTestResult
from .observability import (
    DatabaseKnowledgebaseMetrics,
    dbkb_workflow_trace,
    sanitize_db_result_summary,
    sanitize_db_sql_summary,
)
from app.core.observability import extract_traceparent, get_langfuse_config
from .schemas.audit_api import AuditLogFilterParams, AuditLogListResponse
from .schemas.health import DatabaseKnowledgebaseHealth
from .exceptions.errors import TenantMismatchError

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/database-knowledgebases",
    tags=["Database Knowledgebases"],
)


async def get_service(
    request: Request, db: AsyncSession = Depends(get_db)
) -> DatabaseKnowledgebaseService:
    """Dependency helper to instantiate tenant-scoped and user-isolated service."""
    tenant_id = str(request.state.tenant_id)
    user_id_raw = getattr(request.state, "user_id", None)
    caller_user_id = uuid.UUID(str(user_id_raw)) if user_id_raw else None

    # Account-level isolation:
    # By default, every account only sees and accesses their own connected databases.
    # If caller is admin AND explicitly passes all_users=true, bypass user-level scoping.
    all_users = request.query_params.get("all_users", "false").lower() in ("true", "1")
    scoped_user_id = caller_user_id
    if all_users and caller_user_id:
        from app.modules.auth.models import User
        caller_user = await db.get(User, caller_user_id)
        is_admin = bool(caller_user and (caller_user.is_admin or getattr(caller_user, "role", "") == "admin"))
        if is_admin:
            scoped_user_id = None

    return DatabaseKnowledgebaseService(db=db, tenant_id=tenant_id, user_id=scoped_user_id)


def get_visualization_service():
    """Dependency/factory helper providing VisualizationService."""
    from .visualization.service import VisualizationService
    return VisualizationService()


def _resolve_caller_user_id(
    request: Request,
    service: Optional[DatabaseKnowledgebaseService] = None,
) -> Optional[uuid.UUID]:
    """Extract authenticated user account UUID from request state, falling back to service.user_id."""
    raw_user_id = getattr(request.state, "user_id", None) if hasattr(request, "state") else None
    if raw_user_id:
        try:
            return uuid.UUID(str(raw_user_id))
        except (ValueError, TypeError):
            pass
    return getattr(service, "user_id", None) if service is not None else None


def _merge_visualization_masking_trace(
    answer: GroundedDatabaseAnswer,
    viz_masking_trace: Optional[Dict[str, Any]],
) -> None:
    """Merge chart_generation masking/demasking stage into answer.pipeline_trace.masking."""
    if not viz_masking_trace or answer.pipeline_trace is None:
        return

    from .observability.models import MaskingMappingTrace, MaskingStageTrace, MaskingTrace

    trace = answer.pipeline_trace.masking or MaskingTrace()
    raw_mappings = viz_masking_trace.get("mappings") or []
    stage_mappings = [
        MaskingMappingTrace(
            column=str(m.get("column", "")),
            placeholder=str(m.get("placeholder", "")),
            original_value=str(m.get("original_value", "")),
        )
        for m in raw_mappings
    ]
    stage_cols = [str(c) for c in (viz_masking_trace.get("masked_columns") or [])]
    stage_entry = MaskingStageTrace(
        stage="chart_generation",
        applied=bool(viz_masking_trace.get("applied", False)),
        masked_columns=stage_cols,
        mappings=stage_mappings,
        before_demask=viz_masking_trace.get("before_demask"),
        after_demask=viz_masking_trace.get("after_demask"),
    )

    existing_cols = list(trace.masked_columns)
    for c in stage_cols:
        if c not in existing_cols:
            existing_cols.append(c)

    existing_mappings = list(trace.mappings)
    seen_pairs = {(m.column, m.placeholder, m.original_value) for m in existing_mappings}
    for tm in stage_mappings:
        key = (tm.column, tm.placeholder, tm.original_value)
        if key not in seen_pairs:
            seen_pairs.add(key)
            existing_mappings.append(tm)

    stages = [s for s in trace.stages if s.stage != "chart_generation"]
    stages.append(stage_entry)

    answer.pipeline_trace.masking = MaskingTrace(
        enabled=bool(trace.enabled or viz_masking_trace.get("enabled", False)),
        configured_rules=list(trace.configured_rules),
        masked_columns=existing_cols,
        masked_value_count=len(existing_mappings),
        mappings=existing_mappings,
        before_demask_answer=trace.before_demask_answer,
        after_demask_answer=trace.after_demask_answer,
        stages=stages,
    )


async def _attach_visualization(
    *,
    answer: GroundedDatabaseAnswer,
    user_query: str,
    use_llm: bool,
    include_visualization: Optional[bool],
    tenant_id: Optional[str],
    user_id: Optional[str],
    settings: Any,
    visualization_service: Optional[Any] = None,
    db: Optional[AsyncSession] = None,
) -> GroundedDatabaseAnswer:
    """Safely attach optional visualization to GroundedDatabaseAnswer for both paths."""
    from .masking import load_masked_column_rules
    from .visualization.service import VisualizationService

    if not VisualizationService.is_enabled(settings, include_visualization):
        return answer

    try:
        masked_rules = await load_masked_column_rules(
            db, user_id=user_id, kb_id=answer.database_knowledgebase_id
        )
        gen_meta = answer.generation_metadata or {}
        executed_sql = gen_meta.get("generated_sql") or gen_meta.get("sql")
        viz_svc = visualization_service or get_visualization_service()
        answer.visualization = await viz_svc.generate_visualization(
            user_question=user_query,
            query_result=answer,
            use_llm=use_llm,
            tenant_id=tenant_id,
            user_id=user_id,
            kb_id=str(answer.database_knowledgebase_id),
            masked_rules=masked_rules,
            executed_sql=executed_sql,
        )
        _merge_visualization_masking_trace(
            answer, getattr(answer.visualization, "masking_trace", None)
        )
    except Exception as exc:
        logger.warning(
            f"[Visualization] Attachment error isolated from SQL response "
            f"(tenant={tenant_id}, query_id={answer.query_id}): {type(exc).__name__}: {exc}"
        )
    return answer


@router.post(
    "",
    response_model=DatabaseKnowledgebaseResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Database Knowledgebase",
    description="Registers a new live database data source with encrypted credentials.",
)
async def create_database_knowledgebase(
    payload: DatabaseKnowledgebaseCreate,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    user_id = uuid.UUID(str(request.state.user_id))
    return await service.create_database_knowledgebase(user_id=user_id, data=payload)


@router.get(
    "",
    response_model=DatabaseKnowledgebaseListResponse,
    summary="List Database Knowledgebases",
    description="Lists all database knowledgebases belonging to the authenticated user (or tenant if admin with all_users=True).",
)
async def list_database_knowledgebases(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    agent_id: Optional[uuid.UUID] = Query(None),
    all_users: bool = Query(False, description="If True and caller is admin, return all users' database knowledgebases"),
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    items = await service.list_database_knowledgebases(skip=skip, limit=limit, agent_id=agent_id)
    return DatabaseKnowledgebaseListResponse(
        success=True,
        data=items,
        total=len(items),
        meta={"skip": skip, "limit": limit, "count": len(items)},
    )


@router.get(
    "/{id}",
    response_model=DatabaseKnowledgebaseResponse,
    summary="Get Database Knowledgebase",
    description="Fetches a specific database knowledgebase configuration (credentials masked).",
)
async def get_database_knowledgebase(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.get_database_knowledgebase(kb_id=id)


@router.put(
    "/{id}",
    response_model=DatabaseKnowledgebaseResponse,
    summary="Update Database Knowledgebase",
    description="Updates metadata or connection credentials for a database knowledgebase.",
)
async def update_database_knowledgebase(
    id: uuid.UUID,
    payload: DatabaseKnowledgebaseUpdate,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.update_database_knowledgebase(kb_id=id, data=payload)


@router.delete(
    "/{id}",
    response_model=StandardApiResponse,
    summary="Delete Database Knowledgebase",
    description="Soft-deletes a database knowledgebase from the catalog.",
)
async def delete_database_knowledgebase(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    await service.delete_database_knowledgebase(kb_id=id)
    return StandardApiResponse(
        success=True,
        data={"id": str(id), "deleted": True},
    )


# ============= CONNECTION TESTING ENDPOINTS =============

@router.post(
    "/test-connection-adhoc",
    response_model=ConnectionTestResult,
    summary="Test Ad-Hoc Connection",
    description="Safely tests connection parameters before persisting.",
)
async def test_connection_adhoc(
    config: DatabaseConnectionConfig,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.test_connection_adhoc(config=config)


@router.post(
    "/{id}/test-connection",
    response_model=ConnectionTestResult,
    summary="Test Stored Database Connection",
    description="Tests connection against a stored database knowledgebase using decrypted credentials.",
)
async def test_connection(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.test_connection(kb_id=id)


# ============= SCHEMA INTROSPECTION & RETRIEVAL =============

def _build_dbkb_privacy_context(
    request: Optional[Request],
    service: DatabaseKnowledgebaseService,
    kb_id: uuid.UUID,
    purpose: str,
):
    """Build fail-closed PrivacyRequestContext for Database KB endpoints."""
    req_id = None
    if request is not None:
        req_id = getattr(getattr(request, "state", None), "request_id", None) or request.headers.get("X-Request-ID")
    clean_req_id = (str(req_id).strip()[:128] if req_id and str(req_id).strip() else f"dbkb-req-{uuid.uuid4().hex}")
    try:
        return build_trusted_privacy_context(
            request_id=clean_req_id,
            tenant_id=str(service.tenant_id) if service.tenant_id else None,
            user_id=str(service.user_id) if service.user_id is not None else None,
            session_id=f"dbkb-{kb_id}",
            agent_id=f"dbkb-{kb_id}",
            source_module="database_knowledgebase",
            purpose=purpose,
        )
    except EgressContextValidationError as ctx_err:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Unauthorized: {ctx_err}",
        ) from ctx_err


@router.post(
    "/{id}/introspect",
    response_model=DatabaseSchemaResponse,
    summary="Introspect Database Schema",
    description="Performs deterministic schema introspection on target DB and persists canonical snapshot.",
)
async def introspect_database_schema(
    id: uuid.UUID,
    request: Request,
    schemas: Optional[List[str]] = Query(None, description="Optional schema namespaces to filter (e.g. ['public'])"),
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    entity = await service.repo.get_by_id(id)
    if not entity:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Database knowledgebase '{id}' not found."
        )

    pgw_ctx = _build_dbkb_privacy_context(request, service, id, purpose="dbkb_schema_sync")
    with dbkb_workflow_trace(
        name="database_kb_schema_sync",
        module="database_knowledgebase",
        entry_point="database_kb_http",
        tenant_id=service.tenant_id,
        user_id=service.user_id,
        kb_id=id,
        request_id=pgw_ctx.request_id,
        correlation=extract_traceparent(getattr(request, "headers", None)),
        metadata={"schemas_filter_count": len(schemas or [])},
    ) as obs:
        with privacy_request_context(pgw_ctx):
            from app.core.config import get_settings
            settings = get_settings()
            if not getattr(settings, "old_database", False):
                # NEW FAST GROUNDED ARCHITECTURE (2-3 seconds, Markdown cheat sheets + pgvector)
                from ..NEW_DB.service import NewDBService, convert_canonical_to_database_schema
                new_svc = NewDBService(
                    db=db,
                    tenant_id=str(service.tenant_id),
                    user_id=str(service.user_id) if service.user_id is not None else None,
                )
                sync_res = await new_svc.sync_database(kb_id=id)

                snapshot = await service.repo.get_latest_schema_snapshot(id)
                if snapshot:
                    from .schemas.canonical import DatabaseSchema
                    if isinstance(snapshot.schema_data, dict) and "tables" in snapshot.schema_data and "schemas" not in snapshot.schema_data:
                        canonical_schema = convert_canonical_to_database_schema(snapshot.schema_data)
                    else:
                        canonical_schema = DatabaseSchema(**snapshot.schema_data)
                    obs.set_output(
                        {
                            "success": True,
                            "schema_version": snapshot.schema_version,
                            "architecture": "new_db",
                            "table_count": getattr(sync_res, "table_count", None),
                            "embeddings_indexed": getattr(sync_res, "embeddings_indexed", None),
                        }
                    )
                    return DatabaseSchemaResponse(
                        success=True,
                        db_knowledgebase_id=id,
                        schema_version=snapshot.schema_version,
                        schema_data=canonical_schema,
                        introspected_at=snapshot.created_at,
                        semantic_profile_status="ok",
                    )

            # OLD 7-STAGE PIPELINE FALLBACK (If OLD_DATABASE=true)
            res = await service.introspect_and_snapshot_schema(kb_id=id, schemas=schemas)
            obs.set_output(
                {
                    "success": res.success,
                    "schema_version": res.schema_version,
                    "architecture": "database_knowledgebase",
                }
            )
            return res


@router.get(
    "/{id}/schema",
    response_model=DatabaseSchemaResponse,
    summary="Get Latest Canonical Schema",
    description="Retrieves the latest introspected canonical schema snapshot.",
)
async def get_latest_schema(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    entity = await service.repo.get_by_id(id)
    if not entity:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Database knowledgebase '{id}' not found."
        )

    from app.core.config import get_settings
    settings = get_settings()
    if not getattr(settings, "old_database", False):
        snapshot = await service.repo.get_latest_schema_snapshot(id)
        if snapshot:
            from .schemas.canonical import DatabaseSchema
            from ..NEW_DB.service import convert_canonical_to_database_schema
            if isinstance(snapshot.schema_data, dict) and "tables" in snapshot.schema_data and "schemas" not in snapshot.schema_data:
                canonical_schema = convert_canonical_to_database_schema(snapshot.schema_data)
            else:
                canonical_schema = DatabaseSchema(**snapshot.schema_data)
            return DatabaseSchemaResponse(
                success=True,
                db_knowledgebase_id=id,
                schema_version=snapshot.schema_version,
                schema_data=canonical_schema,
                introspected_at=snapshot.created_at,
                semantic_profile_status="ok",
            )
    return await service.get_latest_schema(kb_id=id)


@router.get(
    "/{id}/snapshots",
    response_model=List[SchemaSnapshotResponse],
    summary="List Schema Snapshots",
    description="Lists historical schema snapshot versions for drift tracking.",
)
async def list_schema_snapshots(
    id: uuid.UUID,
    limit: int = Query(10, ge=1, le=50),
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.list_schema_snapshots(kb_id=id, limit=limit)


@router.post(
    "/{id}/retrieve-schema",
    response_model=SchemaRetrievalResult,
    summary="Retrieve Sub-Schema for Query",
    description="Executes hybrid semantic schema retrieval (vector + keyword + FK graph) to find the minimal relevant sub-schema.",
)
async def retrieve_schema(
    id: uuid.UUID,
    payload: SchemaRetrievalApiRequest,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    pgw_ctx = _build_dbkb_privacy_context(request, service, id, purpose="dbkb_retrieve_schema")
    with dbkb_workflow_trace(
        name="database_kb_schema_retrieval",
        module="database_knowledgebase",
        entry_point="database_kb_http",
        tenant_id=service.tenant_id,
        user_id=service.user_id,
        kb_id=id,
        request_id=pgw_ctx.request_id,
        query=payload.query,
        correlation=extract_traceparent(getattr(request, "headers", None)),
    ):
        with privacy_request_context(pgw_ctx):
            return await service.retrieve_schema(
                kb_id=id,
                user_query=payload.query,
                conversation_context=payload.conversation_context,
                top_k_tables=payload.top_k_tables,
                top_k_columns_per_table=payload.top_k_columns_per_table,
                include_relationships=payload.include_relationships,
            )


@router.post(
    "/{id}/plan-query",
    response_model=QueryPlanIR,
    summary="Construct Query Plan IR",
    description="Constructs a machine-validated QueryPlanIR from user query and retrieved sub-schema.",
)
async def plan_query(
    id: uuid.UUID,
    payload: QueryPlanApiRequest,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    pgw_ctx = _build_dbkb_privacy_context(request, service, id, purpose="dbkb_plan_query")
    with dbkb_workflow_trace(
        name="database_kb_plan_query",
        module="database_knowledgebase",
        entry_point="database_kb_http",
        tenant_id=service.tenant_id,
        user_id=service.user_id,
        kb_id=id,
        request_id=pgw_ctx.request_id,
        query=payload.query,
        correlation=extract_traceparent(getattr(request, "headers", None)),
    ):
        with privacy_request_context(pgw_ctx):
            return await service.plan_query(
                kb_id=id,
                user_query=payload.query,
                top_k_tables=payload.top_k_tables,
                top_k_columns_per_table=payload.top_k_columns_per_table,
            )


@router.post(
    "/{id}/generate-sql",
    response_model=ValidatedCandidateSQL,
    summary="Generate Validated Candidate SQL",
    description="Generates, security-validates, and repairs candidate SQL for a user query.",
)
async def generate_sql(
    id: uuid.UUID,
    payload: GenerateSQLApiRequest,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    pgw_ctx = _build_dbkb_privacy_context(request, service, id, purpose="dbkb_generate_sql")
    with dbkb_workflow_trace(
        name="database_kb_generate_sql",
        module="database_knowledgebase",
        entry_point="database_kb_http",
        tenant_id=service.tenant_id,
        user_id=service.user_id,
        kb_id=id,
        request_id=pgw_ctx.request_id,
        query=payload.query,
        correlation=extract_traceparent(getattr(request, "headers", None)),
        metadata={"use_llm": payload.use_llm},
    ):
        with privacy_request_context(pgw_ctx):
            return await service.generate_candidate_sql(
                kb_id=id,
                user_query=payload.query,
                top_k_tables=payload.top_k_tables,
                top_k_columns_per_table=payload.top_k_columns_per_table,
                use_llm=payload.use_llm,
            )


@router.post(
    "/{id}/query",
    response_model=GroundedDatabaseAnswer,
    summary="Query Database Knowledgebase",
    description="Safely queries target database from natural-language question through full retrieval, planning, AST validation, and read-only execution pipeline.",
)
async def query_database(
    id: uuid.UUID,
    payload: DatabaseQueryApiRequest,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    entity = await service.repo.get_by_id(id)
    if not entity:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Database knowledgebase '{id}' not found."
        )

    from fastapi.responses import JSONResponse
    from .disambiguation.exceptions import DisambiguationRequiredError
    from app.core.config import get_settings
    settings = get_settings()

    pgw_ctx = _build_dbkb_privacy_context(request, service, id, purpose="dbkb_query")
    caller_user_id = _resolve_caller_user_id(request, service)
    with dbkb_workflow_trace(
        name="database_kb_query",
        module="database_knowledgebase",
        entry_point="database_kb_http",
        tenant_id=service.tenant_id,
        user_id=service.user_id,
        kb_id=id,
        request_id=pgw_ctx.request_id,
        query=payload.query,
        correlation=extract_traceparent(getattr(request, "headers", None)),
        metadata={
            "architecture": "legacy" if getattr(settings, "old_database", False) else "new_db",
            "use_llm": payload.use_llm,
            "execution_strategy": payload.execution_strategy,
        },
    ) as obs:
        if not getattr(settings, "old_database", False):
            # NEW FAST GROUNDED ARCHITECTURE (DeepSeek + pgvector table_doc + live entity resolution)
            from ..NEW_DB.service import NewDBService
            from .services.chat_session_service import DBKBChatSessionService

            conv_history = await DBKBChatSessionService.load_recent_conversation_history(
                db=db,
                kb_id=id,
                session_id=payload.session_id,
                tenant_id=uuid.UUID(str(service.tenant_id)),
                user_id=service.user_id,
                explicit_history=payload.conversation_history,
            )
            new_svc = NewDBService(
                db=db,
                tenant_id=str(service.tenant_id),
                user_id=str(service.user_id) if service.user_id is not None else None,
            )
            with privacy_request_context(pgw_ctx):
                query_res = await new_svc.query_database(
                    kb_id=id,
                    user_query=payload.query,
                    resolved_entities=payload.resolved_entities,
                    selected_tables=payload.selected_tables,
                    conversation_history=conv_history,
                    user_id=caller_user_id,
                )
            disambig_opts = getattr(query_res, "disambiguation_options", None) or getattr(query_res, "disambig_options", None)
            if disambig_opts:
                first_opt = disambig_opts[0] if isinstance(disambig_opts, list) and disambig_opts else {}
                ent_type = (
                    getattr(query_res, "disambiguation_entity_type", None)
                    or (first_opt.get("type") if isinstance(first_opt, dict) else None)
                    or "user"
                )
                obs.set_output(
                    sanitize_db_result_summary(
                        disambiguation_required=True,
                        disambiguation_entity_type=ent_type,
                    )
                )
                return JSONResponse(
                    status_code=300,
                    content={
                        "type": "DISAMBIGUATION_REQUIRED",
                        "message": query_res.disambiguation_notice or "Multiple matching candidates found. Please select one:",
                        "options": disambig_opts,
                        "entity_type": ent_type,
                        "matched_term": first_opt.get("matched_term") if isinstance(first_opt, dict) else None,
                        "disambiguation_context": getattr(query_res, "disambiguation_context", None) or {},
                    }
                )

            from .answering.models import GroundedDatabaseAnswer, AnswerType, EvidenceModel, GroundingStatus, VerificationStatus
            from .observability.models import (
                ExecutionTrace,
                MaskingMappingTrace,
                MaskingStageTrace,
                MaskingTrace,
                PipelineTrace,
                RetrievalTrace,
                SQLGenerationTrace,
                SynthesisTrace,
            )

            trace_id = str(uuid.uuid4())
            evidence = EvidenceModel(
                query_id=trace_id,
                database_knowledgebase_id=id,
                schema_version="new_db",
                columns=query_res.columns,
                rows=query_res.rows,
                row_count=query_res.row_count,
                truncated=query_res.truncated,
                execution_time_ms=query_res.execution_time_ms,
            )
            newdb_masking_raw = getattr(query_res, "masking_trace", None)
            newdb_masking = MaskingTrace()
            if isinstance(newdb_masking_raw, dict):
                m_items = [
                    MaskingMappingTrace(
                        column=str(m.get("column", "")),
                        placeholder=str(m.get("placeholder", "")),
                        original_value=str(m.get("original_value", "")),
                    )
                    for m in (newdb_masking_raw.get("mappings") or [])
                ]
                newdb_masking = MaskingTrace(
                    enabled=bool(newdb_masking_raw.get("enabled", False)),
                    configured_rules=list(newdb_masking_raw.get("configured_rules") or []),
                    masked_columns=list(newdb_masking_raw.get("masked_columns") or []),
                    masked_value_count=len(m_items),
                    mappings=m_items,
                    before_demask_answer=newdb_masking_raw.get("before_demask"),
                    after_demask_answer=newdb_masking_raw.get("after_demask"),
                    stages=[
                        MaskingStageTrace(
                            stage=str(newdb_masking_raw.get("stage") or "summarization"),
                            applied=bool(newdb_masking_raw.get("applied", False)),
                            masked_columns=list(newdb_masking_raw.get("masked_columns") or []),
                            mappings=m_items,
                            before_demask=newdb_masking_raw.get("before_demask"),
                            after_demask=newdb_masking_raw.get("after_demask"),
                        )
                    ],
                )
            newdb_trace = PipelineTrace(
                query_id=trace_id,
                tenant_id=str(service.tenant_id),
                user_id=str(caller_user_id) if caller_user_id else None,
                database_knowledgebase_id=id,
                schema_version="new_db",
                user_query=payload.query,
                success=bool(query_res.success),
                final_status="SUCCESS" if query_res.success else "QUERY_FAILED",
                total_latency_ms=round(float(query_res.execution_time_ms or 0.0), 2),
                retrieval=RetrievalTrace(
                    retrieved_tables=list(getattr(query_res, "candidate_tables", []) or []),
                ),
                sql_generation=SQLGenerationTrace(
                    candidate_sql=str(getattr(query_res, "sql", "") or ""),
                ),
                execution=ExecutionTrace(
                    executed=True,
                    row_count=int(query_res.row_count or 0),
                    truncated=bool(query_res.truncated),
                    execution_time_ms=round(float(query_res.execution_time_ms or 0.0), 2),
                    column_count=len(query_res.columns or []),
                ),
                synthesis=SynthesisTrace(
                    answer_type=AnswerType.NARRATIVE.value,
                    grounding_status=GroundingStatus.VERIFIED.value,
                    verification_status=VerificationStatus.PASSED.value,
                ),
                masking=newdb_masking,
            )
            answer = GroundedDatabaseAnswer(
                query_id=trace_id,
                database_knowledgebase_id=id,
                schema_version="new_db",
                answer_text=query_res.answer,
                answer_type=AnswerType.NARRATIVE,
                evidence=evidence,
                source_columns=query_res.columns,
                row_count=query_res.row_count,
                truncated=query_res.truncated,
                grounding_status=GroundingStatus.VERIFIED,
                verification_status=VerificationStatus.PASSED,
                rows=query_res.rows,
                columns=query_res.columns,
                pipeline_trace=newdb_trace,
                generation_metadata={
                    "generated_sql": getattr(query_res, "generated_sql", None) or getattr(query_res, "sql", ""),
                    "retrieved_tables": getattr(query_res, "retrieved_tables", None) or getattr(query_res, "candidate_tables", []),
                    "disambiguation_notice": query_res.disambiguation_notice,
                    "source": "NEW_DB",
                },
            )
            with privacy_request_context(pgw_ctx):
                final_answer = await _attach_visualization(
                    answer=answer,
                    user_query=payload.query,
                    use_llm=payload.use_llm,
                    include_visualization=payload.include_visualization,
                    tenant_id=str(service.tenant_id),
                    user_id=str(caller_user_id) if caller_user_id else None,
                    settings=settings,
                    db=db,
                )
            obs.set_output(
                {
                    **sanitize_db_result_summary(
                        row_count=query_res.row_count,
                        columns=query_res.columns,
                        truncated=query_res.truncated,
                        execution_time_ms=query_res.execution_time_ms,
                        answer_preview=query_res.answer,
                    ),
                    **sanitize_db_sql_summary(getattr(query_res, "generated_sql", None) or getattr(query_res, "sql", "")),
                }
            )
            return final_answer

        exec_config = None
        _max_rows_override = 1000
        _raw_rl = payload.row_limit
        if _raw_rl is not None:
            if isinstance(_raw_rl, str) and _raw_rl.strip().lower() == "all":
                _max_rows_override = 10000
            else:
                try:
                    _rl_int = int(_raw_rl)
                    _max_rows_override = max(1000, min(10000, _rl_int))
                except (TypeError, ValueError):
                    pass
        if payload.timeout_seconds or _raw_rl is not None:
            exec_config = ExecutionConfig(
                statement_timeout_ms=(payload.timeout_seconds or 5) * 1000,
                connection_timeout_seconds=payload.timeout_seconds or 5,
                max_rows=_max_rows_override,
            )
        request_id = getattr(request.state, "request_id", None) if hasattr(request, "state") else None

        try:
            from .services.chat_session_service import DBKBChatSessionService

            conv_history = await DBKBChatSessionService.load_recent_conversation_history(
                db=db,
                kb_id=id,
                session_id=payload.session_id,
                tenant_id=uuid.UUID(str(service.tenant_id)),
                user_id=service.user_id,
                explicit_history=payload.conversation_history,
            )
            with privacy_request_context(pgw_ctx):
                ans = await service.query_database(
                    kb_id=id,
                    user_query=payload.query,
                    top_k_tables=payload.top_k_tables,
                    top_k_columns_per_table=payload.top_k_columns_per_table,
                    use_llm=payload.use_llm,
                    execution_config=exec_config,
                    request_id=request_id,
                    user_id=caller_user_id,
                    resolved_entities=payload.resolved_entities,
                    selected_tables=payload.selected_tables,
                    execution_strategy=payload.execution_strategy,
                    session_id=payload.session_id,
                    conversation_history=conv_history,
                    row_limit=payload.row_limit,
                )
                final_answer = await _attach_visualization(
                    answer=ans,
                    user_query=payload.query,
                    use_llm=payload.use_llm,
                    include_visualization=payload.include_visualization,
                    tenant_id=str(service.tenant_id),
                    user_id=str(caller_user_id) if caller_user_id else None,
                    settings=settings,
                    db=db,
                )
            obs.set_output(
                sanitize_db_result_summary(
                    row_count=ans.row_count,
                    columns=ans.columns,
                    truncated=ans.truncated,
                    answer_preview=ans.answer_text,
                )
            )
            return final_answer
        except DisambiguationRequiredError as e:
            obs.set_output(
                sanitize_db_result_summary(
                    disambiguation_required=True,
                    disambiguation_entity_type=getattr(e, "entity_type", "user"),
                )
            )
            return JSONResponse(
                status_code=300,
                content={
                    "type": "DISAMBIGUATION_REQUIRED",
                    "message": e.message,
                    "options": e.options,
                    "entity_type": getattr(e, "entity_type", "user"),
                    "candidate_tables": getattr(e, "candidate_tables", []),
                    "all_tables": getattr(e, "all_tables", []),
                    "matched_term": getattr(e, "matched_term", None),
                    "disambiguation_context": getattr(e, "disambiguation_context", {}),
                }
            )

@router.post(
    "/{id}/query/stream",
    summary="Stream Database Knowledgebase Query (SSE)",
    description="Streams real-time pipeline lifecycle events (Server-Sent Events) during database query processing.",
)
async def stream_query_database(
    id: uuid.UUID,
    payload: DatabaseQueryApiRequest,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    from .streaming.streamer import stream_database_query

    # Verify tenant ownership before establishing SSE stream (Tenant Isolation Gate)
    entity = await service.repo.get_by_id(id)
    if not entity:
        raise TenantMismatchError(detail=f"Database knowledgebase '{id}' not found.")

    pgw_ctx = _build_dbkb_privacy_context(request, service, id, purpose="dbkb_query_stream")

    exec_config = None
    _max_rows_override = 1000
    _raw_rl = payload.row_limit
    if _raw_rl is not None:
        if isinstance(_raw_rl, str) and _raw_rl.strip().lower() == "all":
            _max_rows_override = 10000
        else:
            try:
                _rl_int = int(_raw_rl)
                _max_rows_override = max(1000, min(10000, _rl_int))
            except (TypeError, ValueError):
                pass
    if payload.timeout_seconds or _raw_rl is not None:
        exec_config = ExecutionConfig(
            statement_timeout_ms=(payload.timeout_seconds or 5) * 1000,
            connection_timeout_seconds=payload.timeout_seconds or 5,
            max_rows=_max_rows_override,
        )

    return StreamingResponse(
        stream_database_query(
            service=service,
            kb_id=id,
            user_query=payload.query,
            request=request,
            top_k_tables=payload.top_k_tables,
            top_k_columns_per_table=payload.top_k_columns_per_table,
            use_llm=payload.use_llm,
            execution_config=exec_config,
            resolved_entities=payload.resolved_entities,
            selected_tables=payload.selected_tables,
            execution_strategy=payload.execution_strategy,
            include_visualization=payload.include_visualization,
            session_id=payload.session_id,
            conversation_history=payload.conversation_history,
            row_limit=payload.row_limit,
            privacy_context=pgw_ctx,
        ),

        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/{id}/visualization/switch",
    response_model=VisualizationResponse,
    summary="Switch Chart Type for Retained Query Result",
    description="Rebuilds an Apache ECharts option for a supported alternative chart type using the retained result without re-executing SQL or calling the LLM.",
)
async def switch_visualization_chart(
    id: uuid.UUID,
    payload: ChartSwitchRequest,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    from app.core.config import get_settings
    from .visualization.service import VisualizationService

    entity = await service.repo.get_by_id(id)
    if not entity:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Database knowledgebase '{id}' not found.",
        )

    settings = get_settings()
    if not VisualizationService.is_enabled(settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Visualization feature is disabled.",
        )

    raw_user_id = getattr(request.state, "user_id", None) if hasattr(request, "state") else None
    effective_user_id = str(service.user_id or raw_user_id) if (service.user_id or raw_user_id) else None

    try:
        viz_svc = get_visualization_service()
        return await viz_svc.switch_chart_type(
            result_id=payload.result_id,
            requested_chart_type=payload.chart_type,
            tenant_id=str(service.tenant_id),
            user_id=effective_user_id,
            kb_id=str(id),
        )
    except Exception as exc:
        code, detail = VisualizationService.resolve_switch_http_error(exc)
        raise HTTPException(status_code=code, detail=detail)


@router.post(
    "/{id}/query/suggest-rephrasings",
    summary="Suggest 3 Schema-Aligned Query Rephrasings",
    description="Generates 3 distinct schema-grounded interpretations of user query for interactive selection and customization.",
)
async def suggest_query_rephrasings(
    id: uuid.UUID,
    payload: DatabaseQueryApiRequest,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    entity = await service.repo.get_by_id(id)
    if not entity:
        raise TenantMismatchError(detail=f"Database knowledgebase '{id}' not found.")

    pgw_ctx = _build_dbkb_privacy_context(request, service, id, purpose="dbkb_rephrase")
    with dbkb_workflow_trace(
        name="database_kb_suggest_rephrasings",
        module="database_knowledgebase",
        entry_point="database_kb_http",
        tenant_id=service.tenant_id,
        user_id=service.user_id,
        kb_id=id,
        request_id=pgw_ctx.request_id,
        query=payload.query,
        correlation=extract_traceparent(getattr(request, "headers", None)),
        metadata={"selected_tables": payload.selected_tables or []},
    ):
        with privacy_request_context(pgw_ctx):
            options = await service.suggest_query_rephrasings(
                kb_id=id,
                user_query=payload.query,
                selected_tables=payload.selected_tables,
                resolved_entities=payload.resolved_entities,
            )
    return {
        "original_query": payload.query,
        "selected_tables": payload.selected_tables or [],
        "options": options,
    }


@router.get(
    "/{id}/metrics",
    summary="Get Database Knowledgebase Operational Metrics",
    description="Returns tenant-isolated operational metrics, success/failure rates, and latency percentiles.",
)
async def get_database_metrics(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    # Tenant isolation is strictly enforced via service.tenant_id
    kb = await service.repo.get_by_id(id)
    if not kb:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail=f"Database knowledgebase '{id}' not found.")
    metrics = DatabaseKnowledgebaseMetrics.get_instance().get_metrics(tenant_id=service.tenant_id)
    return {"success": True, "data": metrics}


@router.get(
    "/{id}/audit-logs",
    response_model=AuditLogListResponse,
    summary="Get Database Knowledgebase Audit Logs",
    description="Returns tenant-isolated, paginated audit records capturing query execution telemetry without exposing sensitive data.",
)
async def get_audit_logs(
    id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    start_time: Optional[datetime] = Query(default=None),
    end_time: Optional[datetime] = Query(default=None),
    final_status: Optional[str] = Query(default=None),
    min_latency_ms: Optional[float] = Query(default=None, ge=0.0),
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    params = AuditLogFilterParams(
        limit=limit,
        offset=offset,
        start_time=start_time,
        end_time=end_time,
        final_status=final_status,
        min_latency_ms=min_latency_ms,
    )
    return await service.get_audit_logs(id, params)


@router.get(
    "/{id}/health",
    response_model=DatabaseKnowledgebaseHealth,
    summary="Database Knowledgebase Health & Diagnostics Probe",
    description="Checks target database connectivity, read-only transaction privilege, schema freshness, and telemetry status.",
)
async def get_database_health(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.check_health(id)


@router.post(
    "/{id}/glossary/confirm",
    summary="Confirm and Publish Concept Glossary Entry",
    description="Elevated operator endpoint (admin/editor required) to confirm, publish, and optionally register semantic roles for a glossary entry.",
)
async def confirm_glossary_entry(
    id: uuid.UUID,
    body: GlossaryConfirmApiRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    """
    CRITICAL SECURITY GUARD:
    Confirming and publishing a concept glossary entry elevates it to HUMAN_VERIFIED,
    which impacts schema retrieval and LLM context for all users in the tenant.
    Requires explicit elevated role (admin or editor).
    """
    user_role = (
        getattr(request.state, "role", "")
        or request.headers.get("X-User-Role", "")
    )
    is_admin = getattr(request.state, "is_admin", False)
    if not (is_admin or user_role in ("admin", "editor")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Elevated permission (admin or editor) required to confirm glossary entries",
        )

    kb = await service.get_knowledgebase(id)
    if not kb:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Database knowledgebase '{id}' not found.",
        )

    from .semantic_glossary.feedback_loop import GlossaryFeedbackLoop
    fingerprint = kb.schema_version or f"kb_{id}"

    entry = await GlossaryFeedbackLoop.record_human_verified_mapping(
        session=db,
        tenant_id=service.tenant_id,
        table_name=body.table_name,
        column_name=body.column_name,
        schema_fingerprint=fingerprint,
        synonyms=body.synonyms,
        business_description=body.business_description,
        semantic_role=body.semantic_role,
    )
    await db.commit()

    return {
        "success": True,
        "data": {
            "id": entry.id,
            "tenant_id": entry.tenant_id,
            "table_name": entry.table_name,
            "column_name": entry.column_name,
            "business_description": entry.business_description,
            "synonyms": entry.synonyms,
            "semantic_role": entry.semantic_role,
            "is_published": entry.is_published,
            "confidence_source": entry.confidence_source,
        },
    }


# ============= SCHEMA CHEAT SHEET (STEP 1) ENDPOINTS =============

@router.get(
    "/{id}/schema-doc/job-status",
    summary="Get Schema Documentation Background Job Status",
    description="Returns the status of background schema documentation generation: queued | mapping | explaining | embedding | done | failed.",
)
async def get_schema_doc_job_status(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy import select, desc
    from .models.schema_doc import SchemaDocJob
    t_uuid = uuid.UUID(str(service.tenant_id))
    stmt = (
        select(SchemaDocJob)
        .where(
            SchemaDocJob.tenant_id == t_uuid,
            SchemaDocJob.db_knowledgebase_id == id,
        )
        .order_by(desc(SchemaDocJob.created_at))
        .limit(1)
    )
    res = await db.execute(stmt)
    job = res.scalar_one_or_none()
    if not job:
        return {"status": "none", "message": "No documentation job found for this knowledgebase."}

    return {
        "job_id": str(job.id),
        "status": job.status,
        "step": job.current_step,
        "progress_current": job.progress_current,
        "progress_total": job.progress_total,
        "error_message": job.error_message,
        "table_errors": job.table_errors,
        "tokens_used": job.tokens_used,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }


@router.get(
    "/{id}/pipeline-status",
    summary="Get Database Knowledgebase Pipeline Status & Progress",
    description="Returns the real-time execution status, stage, and completion percentage (0-100%) of Phase 2 pipeline.",
)
async def get_pipeline_status(
    id: uuid.UUID,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    entity = await service.repo.get_by_id(id)
    if not entity:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Database knowledgebase '{id}' not found."
        )

    from app.core.config import get_settings
    settings = get_settings()
    if not getattr(settings, "old_database", False):
        return {
            "success": True,
            "job_id": f"new_db_{id}",
            "status": "succeeded",
            "is_active": False,
            "progress_percent": 100,
            "current_stage": "ready",
            "current_stage_label": "Ready / Synced (New Architecture)",
            "stages": {
                "profile": {"status": "succeeded"},
                "relationships": {"status": "succeeded"},
                "value_index": {"status": "succeeded"},
                "enrich": {"status": "succeeded"},
                "schema_index": {"status": "succeeded"},
            },
            "elapsed_seconds": 2,
            "error": None,
        }

    from .knowledge.api.admin_router import compute_pipeline_status
    t_uuid = uuid.UUID(str(service.tenant_id))
    return await compute_pipeline_status(tenant_id=t_uuid, kb_id=id, db=db)


@router.get(
    "/{id}/schema-doc/export",
    summary="Export Schema Cheat Sheet",
    description="Exports the generated schema documentation as Markdown and JSON for human review and approval.",
)
async def export_schema_cheat_sheet(
    id: uuid.UUID,
    schema_version: Optional[str] = Query(None, description="Optional schema fingerprint filter"),
    only_approved: bool = Query(False, description="Whether to include only tables marked 'approved'"),
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    from .schema_doc.exporter import CheatSheetExporter
    t_uuid = uuid.UUID(str(service.tenant_id))
    export_result = await CheatSheetExporter.export_cheat_sheet(
        session=db,
        tenant_id=t_uuid,
        kb_id=id,
        schema_version=schema_version,
        only_approved=only_approved,
    )
    return export_result


@router.get(
    "/{id}/user-mappings",
    summary="Get User Custom Mappings",
    description="Returns all user-configured ER diagram table/column relationships.",
)
async def get_user_mappings(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    mappings = await service.get_user_mappings(kb_id=id)
    return {"mappings": mappings}


@router.post(
    "/{id}/user-mappings",
    summary="Save User Custom Mappings",
    description="Persists user-configured schema relationships and triggers schema pipeline sync.",
)
async def save_user_mappings(
    id: uuid.UUID,
    payload: UserMappingBatchRequest,
    trigger_sync: bool = Query(True, description="Whether to immediately re-sync canonical schema and semantic graph"),
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    raw_mappings = [m.model_dump(by_alias=True) for m in payload.mappings]
    result = await service.save_user_mappings(
        kb_id=id,
        mappings=raw_mappings,
        trigger_sync=trigger_sync,
    )
    return result


# ============= TABLE ALIASES (ALTERNATIVE NAMES) ENDPOINTS =============

@router.get(
    "/{id}/table-aliases",
    response_model=TableAliasResponse,
    summary="Get Table Aliases",
    description="Returns all user-configured alternative names / aliases for database tables.",
)
async def get_table_aliases(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    aliases = await service.get_table_aliases(kb_id=id)
    return TableAliasResponse(success=True, table_aliases=aliases)


@router.post(
    "/{id}/table-aliases",
    response_model=TableAliasResponse,
    summary="Save Table Aliases",
    description="Persists user-configured alternative names (aliases) for tables to empower conversational queries.",
)
async def save_table_aliases(
    id: uuid.UUID,
    payload: TableAliasSaveRequest,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    result = await service.save_table_aliases(
        kb_id=id,
        table_aliases_data=payload,
    )
    return TableAliasResponse(
        success=result.get("success", True),
        table_aliases=result.get("table_aliases", {}),
        message=f"Successfully saved {result.get('saved_count', 0)} table aliases",
    )


@router.delete(
    "/{id}/table-aliases/{table_name}",
    response_model=TableAliasResponse,
    summary="Delete Table Aliases",
    description="Removes alternative names for a specific table.",
)
async def delete_table_aliases(
    id: uuid.UUID,
    table_name: str,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    result = await service.delete_table_alias(kb_id=id, table_name=table_name)
    return TableAliasResponse(
        success=result.get("success", True),
        table_aliases=result.get("table_aliases", {}),
        message=f"Removed aliases for table {table_name}",
    )


@router.get(
    "/{id}/column-aliases",
    response_model=ColumnAliasResponse,
    summary="Get Column Aliases",
    description="Returns all user-configured alternative names / aliases for database columns.",
)
async def get_column_aliases(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    aliases = await service.get_column_aliases(kb_id=id)
    return ColumnAliasResponse(success=True, column_aliases=aliases)


@router.post(
    "/{id}/column-aliases",
    response_model=ColumnAliasResponse,
    summary="Save Column Aliases",
    description="Persists user-configured alternative names (aliases) for columns, enforcing no duplicates.",
)
async def save_column_aliases(
    id: uuid.UUID,
    payload: ColumnAliasSaveRequest,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    try:
        result = await service.save_column_aliases(
            kb_id=id,
            column_aliases_data=payload,
        )
        return ColumnAliasResponse(
            success=result.get("success", True),
            column_aliases=result.get("column_aliases", {}),
            message=f"Successfully saved {result.get('saved_count', 0)} column aliases",
        )
    except ValueError as val_err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(val_err),
        )


@router.delete(
    "/{id}/column-mappings/draft",
    summary="Remove AI Drafted Column Synonyms",
    description="Removes AI-drafted column aliases (or all column aliases if no specific list is provided) for a table or the entire knowledgebase.",
)
async def remove_ai_drafted_column_mappings(
    id: uuid.UUID,
    payload: Optional[Dict[str, Any]] = None,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    payload = payload or {}
    target_table = payload.get("table_name")
    ai_aliases = payload.get("ai_aliases")

    existing_aliases = await service.get_column_aliases(kb_id=id)
    removed_count = 0

    if isinstance(ai_aliases, dict) and ai_aliases:
        batch_to_save: Dict[str, Dict[str, List[str]]] = {}
        for tbl_name, cols_map in ai_aliases.items():
            if target_table and tbl_name != target_table:
                continue
            if not isinstance(cols_map, dict):
                continue
            existing_tbl = existing_aliases.get(tbl_name, {})
            for col_name, to_remove in cols_map.items():
                if not isinstance(to_remove, list):
                    continue
                remove_set = {str(w).strip().lower() for w in to_remove if str(w).strip()}
                if not remove_set:
                    continue
                current_list = existing_tbl.get(col_name, [])
                remaining_list = [w for w in current_list if str(w).strip().lower() not in remove_set]
                removed_count += max(0, len(current_list) - len(remaining_list))
                if remaining_list:
                    batch_to_save.setdefault(tbl_name, {})[col_name] = remaining_list
                elif col_name in existing_tbl:
                    await service.delete_column_alias(kb_id=id, table_name=tbl_name, column_name=col_name)

        if batch_to_save:
            await service.save_column_aliases(
                kb_id=id,
                column_aliases_data={"column_aliases": batch_to_save},
            )
    else:
        for tbl_name, cols_map in existing_aliases.items():
            if target_table and tbl_name != target_table:
                continue
            for col_name, syns in cols_map.items():
                removed_count += len(syns or [])
                await service.delete_column_alias(kb_id=id, table_name=tbl_name, column_name=col_name)

    remaining_aliases = await service.get_column_aliases(kb_id=id)
    return {
        "success": True,
        "removed_count": removed_count,
        "column_aliases": remaining_aliases,
    }


@router.delete(
    "/{id}/column-aliases/{table_name}/{column_name}",
    response_model=ColumnAliasResponse,
    summary="Delete Column Aliases",
    description="Removes alternative names for a specific column.",
)
async def delete_column_aliases(
    id: uuid.UUID,
    table_name: str,
    column_name: str,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    result = await service.delete_column_alias(kb_id=id, table_name=table_name, column_name=column_name)
    return ColumnAliasResponse(
        success=result.get("success", True),
        column_aliases=result.get("column_aliases", {}),
        message=f"Removed aliases for {table_name}.{column_name}",
    )


# ============= LEARNED COLUMN VALUE ALIASES (KB CACHE) =============

@router.get(
    "/{id}/value-aliases",
    response_model=ValueAliasListResponse,
    summary="List Learned Column Value Aliases",
    description="Returns learned user-term -> exact DB value mappings cached in knowledge for this database KB.",
)
async def list_value_aliases(
    id: uuid.UUID,
    table_name: Optional[str] = Query(None),
    column_name: Optional[str] = Query(None),
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    from .semantic.value_alias_store import ValueAliasStore
    items = await ValueAliasStore.list_learned_values(
        session=db,
        kb_id=id,
        tenant_id=service.tenant_id,
        table_name=table_name,
        column_name=column_name,
    )
    return ValueAliasListResponse(success=True, value_aliases=items, total=len(items))


@router.post(
    "/{id}/value-aliases/confirm",
    summary="Confirm and Cache Learned Column Value Alias",
    description="Persists a user's disambiguation selection (e.g. 'novmebr' -> 'Nov' on sales.month) into KB knowledge and cache.",
)
async def confirm_value_alias(
    id: uuid.UUID,
    payload: ValueAliasConfirmRequest,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    from .semantic.value_alias_store import ValueAliasStore
    saved = await ValueAliasStore.record_learned_value(
        session=db,
        kb_id=id,
        tenant_id=service.tenant_id,
        table_name=payload.table_name,
        column_name=payload.column_name,
        user_term=payload.user_term,
        resolved_value=payload.resolved_value,
        source=payload.source or "user_disambiguation",
    )
    await db.commit()
    return {
        "success": True,
        "alias": {
            "id": str(saved.id),
            "table_name": saved.table_name,
            "column_name": saved.column_name,
            "user_term": saved.user_term,
            "resolved_value": saved.resolved_value,
            "hit_count": saved.hit_count,
        } if saved else None,
    }


@router.delete(
    "/{id}/value-aliases/{alias_id}",
    summary="Delete Learned Column Value Alias",
    description="Removes a learned value alias from KB knowledge and invalidates the KB cache.",
)
async def delete_value_alias(
    id: uuid.UUID,
    alias_id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    from .semantic.value_alias_store import ValueAliasStore
    deleted = await ValueAliasStore.delete_learned_value(
        session=db,
        kb_id=id,
        alias_id=alias_id,
        tenant_id=service.tenant_id,
    )
    await db.commit()
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Value alias not found.")
    return {"success": True, "deleted": True, "id": str(alias_id)}


# ============= PHASE 1: STRUCTURED ENTITY PROFILES & STATUS MAPPING =============

@router.get(
    "/{id}/structured-profiles",
    response_model=StructuredProfileResponse,
    summary="List Structured Entity Profiles",
    description="Returns configured StructuredEntityProfiles for live record synchronization and verification.",
)
async def list_structured_profiles(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    from .structured_records.profile_service import EntityProfileService
    await service.get_database_knowledgebase(kb_id=id)  # Enforces user/tenant ownership
    prof_svc = EntityProfileService(db=db, tenant_id=service.tenant_id)
    profiles = await prof_svc.get_profiles(kb_id=id)
    return StructuredProfileResponse(
        success=True,
        db_knowledgebase_id=id,
        profiles=[p.model_dump(mode="json") for p in profiles],
    )


@router.put(
    "/{id}/structured-profiles",
    response_model=StructuredProfileResponse,
    summary="Upsert Structured Entity Profile",
    description="Persists a validated StructuredEntityProfile (schema, table, dynamic PK, business key, PII exclusions, status mapping).",
)
async def upsert_structured_profile(
    id: uuid.UUID,
    payload: Dict[str, Any],
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    from .structured_records.profile import StructuredEntityProfile
    from .structured_records.profile_service import EntityProfileService
    await service.get_database_knowledgebase(kb_id=id)
    try:
        profile = StructuredEntityProfile(**payload)
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid entity profile: {e}")

    prof_svc = EntityProfileService(db=db, tenant_id=service.tenant_id)
    saved = await prof_svc.upsert_profile(kb_id=id, profile=profile)
    return StructuredProfileResponse(
        success=True,
        db_knowledgebase_id=id,
        profiles=[saved.model_dump(mode="json")],
    )


@router.put(
    "/{id}/structured-profiles/{table_name}/status-mapping",
    summary="Update Status Mapping & Recompute Local Mirror",
    description="Updates status-code definitions and recalculates mapped statuses, effective states, and metadata hashes locally without re-embedding.",
)
async def update_structured_status_mapping(
    id: uuid.UUID,
    table_name: str,
    payload: StatusMappingUpdateRequest,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    from .structured_records.profile import StatusDefinition
    from .structured_records.profile_service import EntityProfileService
    await service.get_database_knowledgebase(kb_id=id)
    try:
        mapping = {
            code: StatusDefinition(**defn)
            for code, defn in payload.status_mapping.items()
        }
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid status mapping: {e}")

    prof_svc = EntityProfileService(db=db, tenant_id=service.tenant_id)
    result = await prof_svc.update_status_mapping_and_recompute(
        kb_id=id,
        schema_name=payload.schema_name,
        table_name=table_name,
        status_mapping=mapping,
        status_mapping_version=payload.status_mapping_version,
    )
    return {"success": True, **result}


# ============= PHASE 2: LIVE RECORD SYNCHRONIZATION & RECONCILIATION =============

@router.post(
    "/{id}/sync-records",
    summary="Trigger Structured Record Synchronization",
    description="Executes initial keyset backfill, overlap-window incremental sync, or REPEATABLE READ snapshot reconciliation.",
)
async def trigger_structured_record_sync(
    id: uuid.UUID,
    payload: RecordSyncTriggerRequest,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)  # Enforces tenant + user ownership

    with dbkb_workflow_trace(
        name="database_kb_record_sync_trigger",
        module="database_knowledgebase",
        entry_point="database_kb_http",
        tenant_id=service.tenant_id,
        user_id=service.user_id,
        kb_id=id,
        request_id=getattr(getattr(request, "state", None), "request_id", None),
        correlation=extract_traceparent(getattr(request, "headers", None)),
        metadata={"mode": payload.mode, "schema_name": payload.schema_name, "table_name": payload.table_name, "run_inline": payload.run_inline},
    ) as obs:
        if not payload.run_inline:
            from app.worker.queue import get_redis_pool
            try:
                pool = await get_redis_pool()
                enqueue_kwargs: Dict[str, Any] = {}
                try:
                    if get_langfuse_config().enabled:
                        tp = obs.get_correlation_headers().get("traceparent")
                        if tp:
                            enqueue_kwargs["traceparent"] = tp
                except Exception:
                    pass
                job = await pool.enqueue_job(
                    "db_record_sync_job",
                    str(service.tenant_id),
                    str(id),
                    payload.mode,
                    payload.schema_name,
                    payload.table_name,
                    **enqueue_kwargs,
                )
                obs.set_output({"queued": True, "job_id": getattr(job, "job_id", None), "mode": payload.mode})
                return {
                    "success": True,
                    "queued": True,
                    "job_id": getattr(job, "job_id", None),
                    "mode": payload.mode,
                }
            except Exception as e:
                logger.warning(f"[DBSync] ARQ enqueue failed ({e}); running inline fallback.")

        pgw_ctx = _build_dbkb_privacy_context(request, service, id, purpose="dbkb_record_sync")
        from .structured_records.sync_engine import SyncOrchestratorService
        sync_svc = SyncOrchestratorService(db=db, tenant_id=service.tenant_id)
        try:
            with privacy_request_context(pgw_ctx):
                res = await sync_svc.run_sync(
                    kb_id=id,
                    mode=payload.mode,
                    schema_name=payload.schema_name,
                    table_name=payload.table_name,
                )
                obs.set_output({"queued": False, "success": res.get("success", True), "mode": payload.mode, "profiles_synced": len(res.get("results", []))})
                return res
        except RuntimeError as lock_err:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(lock_err))
        except ValueError as val_err:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(val_err))


@router.get(
    "/{id}/sync-status",
    summary="Get Structured Record Sync Health & Lag Telemetry",
    description="Returns committed watermarks, sync_lag_seconds, reconciliation timestamps, and recent sync run metrics.",
)
async def get_structured_record_sync_status(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    from .structured_records.sync_engine import SyncOrchestratorService
    sync_svc = SyncOrchestratorService(db=db, tenant_id=service.tenant_id)
    return await sync_svc.get_sync_status(kb_id=id)


# ============= AGENT-ISOLATED DUCKDB TABLE KNOWLEDGEBASE ENDPOINTS =============

def _serialize_duckdb_table(rec) -> Dict[str, Any]:
    return {
        "id": str(rec.id),
        "tenant_id": str(rec.tenant_id),
        "agent_id": str(rec.agent_id),
        "db_knowledgebase_id": str(rec.db_knowledgebase_id),
        "schema_name": rec.schema_name,
        "table_name": rec.table_name,
        "duckdb_table_name": rec.duckdb_table_name,
        "primary_key_columns": rec.primary_key_columns or [],
        "column_schema": rec.column_schema or [],
        "row_count": rec.row_count,
        "sync_enabled": bool(rec.sync_enabled),
        "sync_status": rec.sync_status,
        "last_loaded_at": rec.last_loaded_at.isoformat() if rec.last_loaded_at else None,
        "last_synced_at": rec.last_synced_at.isoformat() if rec.last_synced_at else None,
        "last_sync_inserted": rec.last_sync_inserted,
        "last_sync_updated": rec.last_sync_updated,
        "last_sync_deleted": rec.last_sync_deleted,
        "last_error": rec.last_error,
        "created_at": rec.created_at.isoformat() if rec.created_at else None,
        "updated_at": rec.updated_at.isoformat() if rec.updated_at else None,
    }


@router.get(
    "/{id}/tables",
    summary="List Introspected Source Tables for Selection",
    description="Returns all discovered source tables and columns from the connected database so users can pick a table to load into DuckDB.",
)
async def list_source_database_tables(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    await service.get_database_knowledgebase(kb_id=id)
    snapshot = await service.repo.get_latest_schema_snapshot(id)
    if not snapshot or not isinstance(snapshot.schema_data, dict):
        return {"success": True, "tables": []}

    raw = snapshot.schema_data
    tables_out: List[Dict[str, Any]] = []

    if "schemas" in raw and isinstance(raw["schemas"], dict):
        for sch_name, sch_obj in raw["schemas"].items():
            tbls = (sch_obj or {}).get("tables") or {}
            for tbl_name, t_obj in tbls.items():
                cols_raw = (t_obj or {}).get("columns") or {}
                if isinstance(cols_raw, dict):
                    cols_list = [
                        {
                            "name": c_name,
                            "data_type": (c_val or {}).get("raw_data_type") or (c_val or {}).get("data_type") or "",
                            "is_primary_key": bool((c_val or {}).get("is_primary_key", False)),
                        }
                        for c_name, c_val in cols_raw.items()
                    ]
                else:
                    cols_list = [
                        {
                            "name": (c or {}).get("name") or (c or {}).get("column_name") or "",
                            "data_type": (c or {}).get("data_type") or (c or {}).get("raw_data_type") or "",
                            "is_primary_key": bool((c or {}).get("is_primary_key", False)),
                        }
                        for c in (cols_raw or [])
                    ]
                pk_obj = (t_obj or {}).get("primary_key") or {}
                pks = list(pk_obj.get("constrained_columns") or [])
                if not pks:
                    pks = [c["name"] for c in cols_list if c["is_primary_key"]]
                tables_out.append(
                    {
                        "schema_name": (t_obj or {}).get("schema_name") or sch_name,
                        "table_name": (t_obj or {}).get("table_name") or tbl_name,
                        "table_type": (t_obj or {}).get("table_type") or "TABLE",
                        "column_count": len(cols_list),
                        "primary_key_columns": pks,
                        "columns": cols_list,
                    }
                )
    elif "tables" in raw and isinstance(raw["tables"], dict):
        for tbl_key, t_obj in raw["tables"].items():
            sch_name = (t_obj or {}).get("schema_name") or "public"
            tbl_name = (t_obj or {}).get("table_name") or str(tbl_key).split(".")[-1]
            if "." in str(tbl_key) and not (t_obj or {}).get("schema_name"):
                sch_name = str(tbl_key).split(".", 1)[0]
            cols_raw = (t_obj or {}).get("columns") or []
            if isinstance(cols_raw, dict):
                cols_list = [
                    {
                        "name": c_name,
                        "data_type": (c_val or {}).get("data_type") or (c_val or {}).get("raw_data_type") or "",
                        "is_primary_key": bool((c_val or {}).get("is_primary_key", False)),
                    }
                    for c_name, c_val in cols_raw.items()
                ]
            else:
                cols_list = [
                    {
                        "name": (c or {}).get("name") or (c or {}).get("column_name") or "",
                        "data_type": (c or {}).get("data_type") or (c or {}).get("raw_data_type") or "",
                        "is_primary_key": bool((c or {}).get("is_primary_key", False)),
                    }
                    for c in (cols_raw or [])
                ]
            pks = list(((t_obj or {}).get("primary_key") or {}).get("constrained_columns") or [])
            if not pks:
                pks = [c["name"] for c in cols_list if c["is_primary_key"]]
            tables_out.append(
                {
                    "schema_name": sch_name,
                    "table_name": tbl_name,
                    "table_type": (t_obj or {}).get("table_type") or "TABLE",
                    "column_count": len(cols_list),
                    "primary_key_columns": pks,
                    "columns": cols_list,
                }
            )

    tables_out.sort(key=lambda x: (x["schema_name"], x["table_name"]))
    return {"success": True, "tables": tables_out, "total": len(tables_out)}


@router.post(
    "/{id}/duckdb-tables/load",
    summary="Extract Complete Source Table & Load into Agent-Exclusive DuckDB KB",
    description="Fetches all columns & records from the selected table without truncation and loads them into an isolated DuckDB store bound strictly to the target agent.",
)
async def load_table_into_duckdb(
    id: uuid.UUID,
    payload: DuckDBTableLoadRequest,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    # DuckDB backend storage logic disabled (live PostgreSQL direct query is used instead).
    # from .structured_records.duckdb_table_service import DuckDBTableKBService
    # duck_svc = DuckDBTableKBService(db=db, tenant_id=service.tenant_id, user_id=service.user_id)
    # rec = await duck_svc.load_table_for_agent(...)
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="DuckDB table storage is disabled in the backend.",
    )


@router.get(
    "/{id}/duckdb-tables",
    summary="List Loaded DuckDB Tables for a Database KB",
)
async def list_kb_duckdb_tables(
    id: uuid.UUID,
    agent_id: Optional[uuid.UUID] = Query(None),
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    # DuckDB backend storage logic disabled.
    # from .structured_records.duckdb_table_service import DuckDBTableKBService
    # duck_svc = DuckDBTableKBService(db=db, tenant_id=service.tenant_id, user_id=service.user_id)
    # items = await duck_svc.list_duckdb_tables(kb_id=id, agent_id=agent_id)
    # return {"success": True, "tables": [_serialize_duckdb_table(r) for r in items]}
    return {"success": True, "tables": []}


@router.get(
    "/agent/{agent_id}/duckdb-tables",
    summary="List Agent-Exclusive DuckDB Tables",
)
async def list_agent_duckdb_tables(
    agent_id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    # DuckDB backend storage logic disabled.
    # from .structured_records.duckdb_table_service import DuckDBTableKBService
    # duck_svc = DuckDBTableKBService(db=db, tenant_id=service.tenant_id, user_id=service.user_id)
    # items = await duck_svc.list_duckdb_tables(agent_id=agent_id)
    # return {"success": True, "tables": [_serialize_duckdb_table(r) for r in items]}
    return {"success": True, "tables": []}


@router.get(
    "/{id}/duckdb-tables/{table_id}/preview",
    summary="Preview Loaded DuckDB Table Structure, Row Count & Sample Records",
)
async def preview_duckdb_table(
    id: uuid.UUID,
    table_id: uuid.UUID,
    limit: int = Query(25, ge=1, le=200),
    offset: int = Query(0, ge=0),
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    # DuckDB backend storage logic disabled.
    # from .structured_records.duckdb_table_service import DuckDBTableKBService
    # duck_svc = DuckDBTableKBService(db=db, tenant_id=service.tenant_id, user_id=service.user_id)
    # preview = await duck_svc.get_table_preview(kb_id=id, table_id=table_id, limit=limit, offset=offset)
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="DuckDB table storage is disabled in the backend.",
    )


@router.put(
    "/{id}/duckdb-tables/{table_id}/sync-config",
    summary="Enable or Disable Optional Synchronization for DuckDB Table",
)
async def update_duckdb_sync_config(
    id: uuid.UUID,
    table_id: uuid.UUID,
    payload: DuckDBSyncConfigRequest,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    # DuckDB backend storage logic disabled.
    # from .structured_records.duckdb_table_service import DuckDBTableKBService
    # duck_svc = DuckDBTableKBService(db=db, tenant_id=service.tenant_id, user_id=service.user_id)
    # rec = await duck_svc.set_sync_enabled(kb_id=id, table_id=table_id, sync_enabled=payload.sync_enabled)
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="DuckDB table storage is disabled in the backend.",
    )


@router.post(
    "/{id}/duckdb-tables/{table_id}/sync",
    summary="Run Incremental/Diff Sync (Inserts, Updates, Deletes) into DuckDB",
)
async def sync_duckdb_table_now(
    id: uuid.UUID,
    table_id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    # DuckDB backend storage logic disabled.
    # from .structured_records.duckdb_table_service import DuckDBTableKBService
    # duck_svc = DuckDBTableKBService(db=db, tenant_id=service.tenant_id, user_id=service.user_id)
    # rec = await duck_svc.sync_table_now(kb_id=id, table_id=table_id)
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="DuckDB table storage is disabled in the backend.",
    )


@router.delete(
    "/{id}/duckdb-tables/{table_id}",
    summary="Remove Agent-Isolated DuckDB Table Snapshot",
)
async def delete_duckdb_table_endpoint(
    id: uuid.UUID,
    table_id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    # DuckDB backend storage logic disabled.
    # from .structured_records.duckdb_table_service import DuckDBTableKBService
    # duck_svc = DuckDBTableKBService(db=db, tenant_id=service.tenant_id, user_id=service.user_id)
    # await duck_svc.delete_duckdb_table(kb_id=id, table_id=table_id)
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="DuckDB table storage is disabled in the backend.",
    )


# ============= SECTION 1: COLUMN MAPPING, METRICS, APPROVED JOINS =============

@router.get(
    "/{id}/column-mappings",
    summary="Get Column Mappings & Profiling Stats",
    description="Returns column metadata, null rate, distinct count, sample values, business name, description, synonyms, and review status.",
)
async def get_column_mappings(
    id: uuid.UUID,
    request: Request,
    table_name: Optional[str] = Query(None, description="Optional table name filter"),
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    caller_user_id = _resolve_caller_user_id(request, service)
    return await service.get_column_mappings(
        kb_id=id,
        table_name=table_name,
        user_id=caller_user_id,
    )


@router.post(
    "/{id}/column-mappings/profile",
    summary="Profile Tables & Columns",
    description="Profiles table columns (data type, null rate, distinct values, 5-10 sample values) and seeds FK joins.",
)
async def profile_column_mappings(
    id: uuid.UUID,
    table_name: Optional[str] = Query(None),
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.profile_column_mappings(kb_id=id, table_name=table_name)


@router.post(
    "/{id}/column-mappings/draft",
    summary="Draft Column Descriptions & Synonyms with AI",
    description="Uses the LLM + column name + sample values to draft business names, table-specific descriptions, and synonyms.",
)
async def draft_column_mappings(
    id: uuid.UUID,
    payload: ColumnMappingDraftRequest,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    pgw_ctx = _build_dbkb_privacy_context(request, service, id, purpose="dbkb_draft_columns")
    with dbkb_workflow_trace(
        name="database_kb_draft_column_mappings",
        module="database_knowledgebase",
        entry_point="database_kb_http",
        tenant_id=service.tenant_id,
        user_id=service.user_id,
        kb_id=id,
        request_id=pgw_ctx.request_id,
        correlation=extract_traceparent(getattr(request, "headers", None)),
        metadata={"table_name": payload.table_name, "overwrite_verified": payload.overwrite_verified},
    ):
        with privacy_request_context(pgw_ctx):
            return await service.draft_column_mappings(
                kb_id=id,
                table_name=payload.table_name,
                overwrite_verified=payload.overwrite_verified,
            )


@router.post(
    "/{id}/column-mappings",
    summary="Save Column Mappings",
    description="Saves edited business names, descriptions, synonyms, and review status, then indexes in pgvector + tsvector.",
)
async def save_column_mappings(
    id: uuid.UUID,
    payload: ColumnMappingBatchSaveRequest,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    caller_user_id = _resolve_caller_user_id(request, service)
    return await service.save_column_mappings(
        kb_id=id,
        items=[item.model_dump() for item in payload.items],
        user_id=caller_user_id,
    )


@router.get(
    "/{id}/column-masking",
    response_model=ColumnMaskingResponse,
    summary="Get Column LLM Masking Settings",
    description="Returns per-user, per-database-knowledgebase column LLM masking toggles.",
)
async def get_column_masking(
    id: uuid.UUID,
    request: Request,
    table_name: Optional[str] = Query(None, description="Optional table name filter"),
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    caller_user_id = _resolve_caller_user_id(request, service)
    if caller_user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authenticated user account is required for column masking settings.",
        )
    return await service.get_column_masking(
        kb_id=id,
        user_id=caller_user_id,
        table_name=table_name,
    )


@router.put(
    "/{id}/column-masking",
    response_model=ColumnMaskingResponse,
    summary="Update Column LLM Masking Settings",
    description="Saves per-user, per-database-knowledgebase column LLM masking toggles.",
)
@router.post(
    "/{id}/column-masking",
    response_model=ColumnMaskingResponse,
    summary="Update Column LLM Masking Settings",
    description="Saves per-user, per-database-knowledgebase column LLM masking toggles.",
)
async def save_column_masking(
    id: uuid.UUID,
    payload: ColumnMaskingUpdateRequest,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    caller_user_id = _resolve_caller_user_id(request, service)
    if caller_user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authenticated user account is required for column masking settings.",
        )
    items_list: List[Dict[str, Any]] = []
    if payload.items:
        items_list = [item.model_dump() for item in payload.items]
    elif payload.table_name and payload.column_name and payload.is_masked is not None:
        items_list = [
            {
                "table_name": payload.table_name,
                "column_name": payload.column_name,
                "is_masked": payload.is_masked,
            }
        ]
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide either 'items' or ('table_name', 'column_name', 'is_masked').",
        )
    return await service.save_column_masking(
        kb_id=id,
        user_id=caller_user_id,
        items=items_list,
    )


@router.post(
    "/{id}/column-mappings/verify",
    summary="Verify Column Mappings",
    description="Marks selected columns or all columns in a table as verified.",
)
async def verify_column_mappings(
    id: uuid.UUID,
    payload: ColumnMappingVerifyRequest,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.verify_column_mappings(
        kb_id=id,
        table_name=payload.table_name,
        column_names=payload.column_names,
    )


@router.post(
    "/{id}/column-mappings/resolve-phrase",
    summary="Test a Phrase Against Column & Metric Index",
    description="Searches the hybrid column & metric index (pgvector + keyword) and returns ranked matches with percentage scores.",
)
async def resolve_phrase_endpoint(
    id: uuid.UUID,
    payload: ResolvePhraseRequest,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.resolve_phrase_match(
        kb_id=id,
        phrase=payload.phrase,
        table_name=payload.table_name,
        limit=payload.limit,
    )


@router.get(
    "/{id}/metrics",
    summary="List Named Metrics / Formulas",
)
async def list_semantic_metrics(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    metrics = await service.list_semantic_metrics(kb_id=id)
    return {"success": True, "metrics": metrics}


@router.post(
    "/{id}/metrics",
    summary="Create or Update Named Metric Formula",
)
async def save_semantic_metric(
    id: uuid.UUID,
    payload: SemanticMetricRequest,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.save_semantic_metric(kb_id=id, data=payload.model_dump())


@router.post(
    "/{id}/metrics/suggest",
    summary="AI-Suggest Derived Metrics",
)
async def suggest_semantic_metrics(
    id: uuid.UUID,
    table_name: Optional[str] = Query(None),
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.suggest_semantic_metrics(kb_id=id, table_name=table_name)


@router.delete(
    "/{id}/metrics/{metric_id}",
    summary="Delete Named Metric",
)
async def delete_semantic_metric(
    id: uuid.UUID,
    metric_id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.delete_semantic_metric(kb_id=id, metric_id=metric_id)


@router.get(
    "/{id}/joins",
    summary="List Approved & Discovered Joins",
)
async def list_approved_joins(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.list_approved_joins(kb_id=id)


@router.post(
    "/{id}/joins",
    summary="Add, Approve, or Reject a Table Join",
)
async def save_approved_join(
    id: uuid.UUID,
    payload: ApprovedJoinRequest,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.save_approved_join(kb_id=id, data=payload.model_dump())


@router.delete(
    "/{id}/joins/{join_id}",
    summary="Remove Join",
)
async def delete_approved_join(
    id: uuid.UUID,
    join_id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.delete_approved_join(kb_id=id, join_id=join_id)


@router.get(
    "/{id}/unmatched-terms",
    summary="List Unmatched Terms from User Questions",
)
async def list_unmatched_terms(
    id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    terms = await service.list_unmatched_terms(kb_id=id)
    return {"success": True, "terms": terms}


@router.post(
    "/{id}/unmatched-terms/{term_id}/resolve",
    summary="Map or Ignore an Unmatched Term",
)
async def resolve_unmatched_term(
    id: uuid.UUID,
    term_id: uuid.UUID,
    payload: UnmatchedTermResolveRequest,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.resolve_unmatched_term(
        kb_id=id,
        term_id=term_id,
        table_name=payload.table_name,
        column_name=payload.column_name,
        action=payload.action,
    )


# ============= PHASE 2: VALUE MAPPING & RESOLUTION ENDPOINTS =============

@router.get(
    "/{id}/value-mappings",
    summary="Get Value Mapping & Threshold Config for a Column",
)
async def get_value_mappings(
    id: uuid.UUID,
    table_name: str = Query(...),
    column_name: str = Query(...),
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.get_value_mappings(kb_id=id, table_name=table_name, column_name=column_name)


@router.post(
    "/{id}/value-mappings/sync",
    summary="Sync Value Index for Low-Cardinality Columns",
)
async def sync_value_mappings(
    id: uuid.UUID,
    request: Request,
    table_name: Optional[str] = Query(None),
    column_name: Optional[str] = Query(None),
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    pgw_ctx = _build_dbkb_privacy_context(request, service, id, purpose="dbkb_sync_values")
    with dbkb_workflow_trace(
        name="database_kb_sync_value_index",
        module="database_knowledgebase",
        entry_point="database_kb_http",
        tenant_id=service.tenant_id,
        user_id=service.user_id,
        kb_id=id,
        request_id=pgw_ctx.request_id,
        correlation=extract_traceparent(getattr(request, "headers", None)),
        metadata={"table_name": table_name, "column_name": column_name},
    ):
        with privacy_request_context(pgw_ctx):
            return await service.sync_value_index(kb_id=id, table_name=table_name, column_name=column_name)


@router.post(
    "/{id}/value-mappings/draft",
    summary="Draft Code Meanings & Synonyms with AI",
)
async def draft_value_mappings(
    id: uuid.UUID,
    payload: ValueMappingDraftRequest,
    request: Request,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    pgw_ctx = _build_dbkb_privacy_context(request, service, id, purpose="dbkb_draft_values")
    with dbkb_workflow_trace(
        name="database_kb_draft_value_meanings",
        module="database_knowledgebase",
        entry_point="database_kb_http",
        tenant_id=service.tenant_id,
        user_id=service.user_id,
        kb_id=id,
        request_id=pgw_ctx.request_id,
        correlation=extract_traceparent(getattr(request, "headers", None)),
        metadata={"table_name": payload.table_name, "column_name": payload.column_name},
    ):
        with privacy_request_context(pgw_ctx):
            return await service.draft_value_meanings(
                kb_id=id,
                table_name=payload.table_name,
                column_name=payload.column_name,
            )


@router.post(
    "/{id}/value-mappings",
    summary="Save Value Mappings & Threshold Configuration",
)
async def save_value_mappings(
    id: uuid.UUID,
    payload: ValueMappingSaveRequest,
    service: DatabaseKnowledgebaseService = Depends(get_service),
):
    return await service.save_value_mappings(kb_id=id, data=payload.model_dump())


@router.get(
    "/{id}/chat-sessions",
    summary="List Database Knowledge Chat Sessions",
)
async def list_db_kb_chat_sessions(
    id: uuid.UUID,
    limit: int = 50,
    offset: int = 0,
    include_messages: bool = False,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    from .services.chat_session_service import DBKBChatSessionService

    user_uuid = uuid.UUID(str(service.user_id))
    tenant_uuid = uuid.UUID(str(service.tenant_id))
    sessions = await DBKBChatSessionService.list_sessions(
        db=db,
        kb_id=id,
        tenant_id=tenant_uuid,
        user_id=user_uuid,
        limit=limit,
        offset=offset,
        include_messages=include_messages,
    )
    return {
        "success": True,
        "sessions": sessions,
    }


@router.post(
    "/{id}/chat-sessions",
    summary="Create Session or Save Database Knowledge Chat Turn",
)
async def save_db_kb_chat_turn(
    id: uuid.UUID,
    payload: Dict[str, Any],
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    from .services.chat_session_service import DBKBChatSessionService, serialize_session

    user_uuid = uuid.UUID(str(service.user_id))
    tenant_uuid = uuid.UUID(str(service.tenant_id))

    if "question" not in payload or payload.get("create_only") is True:
        sess = await DBKBChatSessionService.create_session(
            db=db,
            kb_id=id,
            tenant_id=tenant_uuid,
            user_id=user_uuid,
            title=payload.get("title"),
        )
        return {
            "success": True,
            "session": serialize_session(sess),
        }

    try:
        return await DBKBChatSessionService.save_turn(
            db=db,
            kb_id=id,
            tenant_id=tenant_uuid,
            user_id=user_uuid,
            payload=payload,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get(
    "/{id}/chat-sessions/{session_id}",
    summary="Get Database Knowledge Chat Session with Messages",
)
async def get_db_kb_chat_session(
    id: uuid.UUID,
    session_id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    from .services.chat_session_service import (
        DBKBChatSessionService,
        format_turns_as_chat_messages,
        serialize_session,
        serialize_turn,
    )

    user_uuid = uuid.UUID(str(service.user_id))
    tenant_uuid = uuid.UUID(str(service.tenant_id))
    session_obj = await DBKBChatSessionService.get_session(
        db=db,
        kb_id=id,
        session_id=session_id,
        tenant_id=tenant_uuid,
        user_id=user_uuid,
    )
    if not session_obj:
        raise HTTPException(status_code=404, detail="Chat session not found")

    turns = await DBKBChatSessionService.get_session_messages(
        db=db,
        kb_id=id,
        session_id=session_id,
        tenant_id=tenant_uuid,
        user_id=user_uuid,
    )
    return {
        "success": True,
        "session": serialize_session(session_obj),
        "turns": [serialize_turn(m) for m in turns],
        "messages": format_turns_as_chat_messages(turns),
    }


@router.patch(
    "/{id}/chat-sessions/{session_id}",
    summary="Rename a Database Knowledge Chat Session",
)
async def rename_db_kb_chat_session(
    id: uuid.UUID,
    session_id: uuid.UUID,
    payload: Dict[str, Any],
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    from .services.chat_session_service import DBKBChatSessionService, serialize_session

    title = str(payload.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="title is required")

    user_uuid = uuid.UUID(str(service.user_id))
    tenant_uuid = uuid.UUID(str(service.tenant_id))
    updated = await DBKBChatSessionService.rename_session(
        db=db,
        kb_id=id,
        session_id=session_id,
        tenant_id=tenant_uuid,
        user_id=user_uuid,
        title=title,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Chat session not found")
    return {
        "success": True,
        "session": serialize_session(updated),
    }


@router.get(
    "/{id}/chat-sessions/{session_id}/messages",
    summary="Get Messages for a Database Knowledge Chat Session",
)
async def get_db_kb_chat_messages(
    id: uuid.UUID,
    session_id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    from .services.chat_session_service import (
        DBKBChatSessionService,
        format_turns_as_chat_messages,
        serialize_session,
        serialize_turn,
    )

    user_uuid = uuid.UUID(str(service.user_id))
    tenant_uuid = uuid.UUID(str(service.tenant_id))
    session_obj = await DBKBChatSessionService.get_session(
        db=db,
        kb_id=id,
        session_id=session_id,
        tenant_id=tenant_uuid,
        user_id=user_uuid,
    )
    msgs = await DBKBChatSessionService.get_session_messages(
        db=db,
        kb_id=id,
        session_id=session_id,
        tenant_id=tenant_uuid,
        user_id=user_uuid,
    )
    return {
        "success": True,
        "session": serialize_session(session_obj) if session_obj else None,
        "messages": [serialize_turn(m) for m in msgs],
        "chat_messages": format_turns_as_chat_messages(msgs),
    }


@router.delete(
    "/{id}/chat-sessions/{session_id}",
    summary="Delete a Database Knowledge Chat Session",
)
async def delete_db_kb_chat_session(
    id: uuid.UUID,
    session_id: uuid.UUID,
    service: DatabaseKnowledgebaseService = Depends(get_service),
    db: AsyncSession = Depends(get_db),
):
    await service.get_database_knowledgebase(kb_id=id)
    from .services.chat_session_service import DBKBChatSessionService

    user_uuid = uuid.UUID(str(service.user_id))
    tenant_uuid = uuid.UUID(str(service.tenant_id))
    await DBKBChatSessionService.delete_session(
        db=db,
        kb_id=id,
        session_id=session_id,
        tenant_id=tenant_uuid,
        user_id=user_uuid,
    )
    return {"success": True, "deleted": True}


from .knowledge.api.admin_router import router as knowledge_admin_router; router.include_router(knowledge_admin_router)
