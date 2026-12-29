"""

RAG API routes - REST endpoints for graph-based question answering

Phase 2 Step 4: Product-facing RAG query interface

"""



import logging

from typing import Union, Dict, Any, Optional



from fastapi import APIRouter, HTTPException, Request, status, Depends



from .schemas import RAGQueryRequest, RAGQueryResponse, RAGErrorResponse, RAGFeedbackRequest

from .service import RAGService

from ...core.database import get_db, AsyncSessionLocal

from ...core.observability import sanitize_error, start_trace, trace_scope

from sqlalchemy.ext.asyncio import AsyncSession





logger = logging.getLogger(__name__)



router = APIRouter(prefix="/api/v1/rag", tags=["RAG"])



# Include WebSocket routes

from .websocket_routes import router as ws_router

router.include_router(ws_router)





# ============================================================================

# REQUEST CONTEXT HELPERS

# ============================================================================





def _validate_uuid_token(raw: object, detail: str, *, status_code: int = status.HTTP_400_BAD_REQUEST) -> str:
    """Validate a required non-sentinel UUID identifier."""
    import uuid as _uuid

    from ...core.llm.deepinfra_runtime import _FORBIDDEN_IDENTITY_SENTINELS

    if not isinstance(raw, str):
        raise HTTPException(status_code=status_code, detail=detail)
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in _FORBIDDEN_IDENTITY_SENTINELS:
        raise HTTPException(status_code=status_code, detail=detail)
    try:
        parsed = _uuid.UUID(cleaned)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=status_code, detail=detail) from None
    if parsed == _uuid.UUID(int=0):
        raise HTTPException(status_code=status_code, detail=detail)
    return str(parsed)


def get_tenant_and_user(request: Request) -> tuple[str, str]:

    """

    Extract tenant_id and user_id from request context (set by middleware).



    CRITICAL: These are injected by TenantContextMiddleware.

    Never trust values from request body or query params.



    Returns:

        Tuple of (tenant_id, user_id)



    Raises:

        HTTPException if not found in request state

    """

    tenant_id = getattr(request.state, "tenant_id", None)

    user_id = getattr(request.state, "user_id", None)



    if not tenant_id or not user_id:

        logger.error("Missing tenant_id or user_id in request state")

        raise HTTPException(status_code=401, detail="Unauthorized")

    return (
        _validate_uuid_token(str(tenant_id), "Unauthorized", status_code=status.HTTP_401_UNAUTHORIZED),
        _validate_uuid_token(str(user_id), "Unauthorized", status_code=status.HTTP_401_UNAUTHORIZED),
    )





@router.post( 

    "/{agent_id}/query",

    response_model=Union[RAGQueryResponse, RAGErrorResponse],

    status_code=status.HTTP_200_OK,

    summary="Execute RAG Query (Elite Simplified)",

    description="Execute graph-based question answering on an agent's primary knowledge base.",

)

async def rag_query(
    request: Request,
    agent_id: str,
    query_request: RAGQueryRequest,
    db: AsyncSession = Depends(get_db),
) -> Union[RAGQueryResponse, RAGErrorResponse, Dict[str, Any]]:

    """

    Execute graph-based RAG query on knowledge base.



    FLOW:

    1. Extract tenant_id from JWT (via middleware)

    2. Validate KB ownership (agent owns KB)

    3. Execute RAG pipeline:

       - Retrieve seed chunks (semantic similarity)

       - Expand via graph (SIMILAR, MENTIONS, NEXT)

       - Score and rank (hybrid: 0.6 embedding + 0.4 graph)

       - Select context (token budget)

    4. Generate answer

    5. Return answer + sources + metadata



    SECURITY:

    - tenant_id extracted from JWT, never from request body

    - Agent must own KB (validated via repository)

    - All Neo4j queries validated against tenant_id (RLS)

    - Multi-tenant isolation enforced



    PERFORMANCE:

    - Max 15 chunks in context (token budget ~3000)

    - Max depth 2 graph expansion

    - Deterministic scoring (same query  same results)

    - Async throughout



    Args:

        request: FastAPI request (contains JWT middleware data)

        query_request: RAG query (query, agent_id, kb_id)



    Returns:

        RAGQueryResponse: Answer with sources and metadata

        RAGErrorResponse: Error with fallback answer



    Examples:

        POST /rag/query

        {

            "query": "What is the main topic?",

            "agent_id": "550e8400-...",

            "kb_id": "550e8400-...",

            "top_k": 15,

            "max_depth": 2

        }



        200 OK:

        {

            "answer": "Based on the knowledge base...",

            "sources": [

                {"chunk_id": "550e8400-...", "score": 0.95, "position": 0}

            ],

            "context": {...},

            "stats": {...}

        }



        401 Unauthorized: Missing/invalid JWT

        403 Forbidden: Agent doesn't own KB

        404 Not Found: KB not found

    """

    logger.info(f" RAG Query Endpoint: {query_request.query[:50]}...")



    # EXTRACT TENANT + USER FROM JWT (via middleware)

    try:

        tenant_id, user = get_tenant_and_user(request)

        logger.debug(f" Tenant extracted: {tenant_id}, User: {user}")

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f" Failed to extract tenant: {e}")

        raise HTTPException(status_code=401, detail="Unauthorized: Invalid JWT")



    # VALIDATE QUERY

    if not query_request.query or len(query_request.query.strip()) < 5:

        logger.warning(" Query too short")

        raise HTTPException(

            status_code=400, detail="Query must be at least 5 characters"

        )



    # INITIALIZE RAG SERVICE

    logger.debug("Initializing RAG service...")

    rag_service = RAGService(db=db, tenant_id=tenant_id)



    # EXECUTE RAG PIPELINE

    logger.debug("Executing RAG pipeline...")

    try:

        # 0. Verify trusted request correlation ID before creating any DB session
        from ...core.llm.deepinfra_runtime import (
            _FORBIDDEN_IDENTITY_SENTINELS,
            build_trusted_privacy_context,
        )
        from ...core.llm.gateway.exceptions import EgressContextValidationError

        request_id = getattr(request.state, "request_id", None)
        if (
            not isinstance(request_id, str)
            or not request_id.strip()
            or request_id.strip().lower() in _FORBIDDEN_IDENTITY_SENTINELS
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized: Missing or invalid request_id context",
            )
        clean_request_id = request_id.strip()

        # 1. Verify agent_id format and tenant ownership BEFORE any KB/session/AI call
        clean_agent_id = _validate_uuid_token(
            agent_id,
            "Invalid agent_id",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

        from ..agents.repository import AgentRepository
        from ..chats.repository import ChatRepository
        from ..knowledge_bases.repository import KnowledgeBaseRepository

        agent_repo = AgentRepository(db, tenant_id)
        agent = await agent_repo.get_by_id(clean_agent_id)
        if not agent or str(agent.tenant_id) != str(tenant_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

        chat_repo = ChatRepository(db, tenant_id)
        active_session_id: Optional[str] = None
        if query_request.session_id is not None:
            clean_session_id = _validate_uuid_token(
                query_request.session_id,
                "Invalid session_id",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
            existing_session = await chat_repo.get_session_by_id(clean_session_id)
            if not existing_session:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
            if (
                str(existing_session.tenant_id) != str(tenant_id)
                or str(existing_session.user_id) != str(user)
                or str(existing_session.agent_id) != str(clean_agent_id)
            ):
                logger.warning(
                    "[SECURITY_ALERT] Unauthorized session access blocked for agent=%s tenant=%s",
                    clean_agent_id,
                    tenant_id,
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Unauthorized session access",
                )
            active_session_id = str(existing_session.id)

        # AUTO-RESOLVE KBs: Fetch all knowledge bases owned by this agent

        kb_repo = KnowledgeBaseRepository(db, tenant_id)

        kbs, _ = await kb_repo.list_by_agent(clean_agent_id, limit=10)

        

        if not kbs:

            raise HTTPException(status_code=404, detail="No knowledge bases found for this agent.")

 

        kb_ids = [str(kb.id) for kb in kbs]

        if query_request.target_kb_id and query_request.target_kb_id not in kb_ids:
            logger.warning(
                f"[SECURITY_ALERT] Unauthorized target_kb_id '{query_request.target_kb_id}' rejected for agent {clean_agent_id}, tenant {tenant_id}"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Unauthorized target_kb_id: Knowledge base does not belong to this agent"
            )

        # 2. If session_id was omitted, create and persist a real ChatSession owned by (tenant, user, agent)
        if active_session_id is None:
            created_session = await chat_repo.create_session(
                agent_id=clean_agent_id,
                user_id=user,
                title="RAG Query Session",
            )
            await db.commit()
            if (
                not created_session
                or str(created_session.tenant_id) != str(tenant_id)
                or str(created_session.user_id) != str(user)
                or str(created_session.agent_id) != str(clean_agent_id)
            ):
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Failed to persist authorized session",
                )
            active_session_id = str(created_session.id)

        # 3. Build PrivacyRequestContext ONLY after persisted session and ownership are established
        try:
            pgw_ctx = build_trusted_privacy_context(
                request_id=clean_request_id,
                tenant_id=tenant_id,
                user_id=user,
                session_id=active_session_id,
                agent_id=clean_agent_id,
                source_module="rag_routes",
                purpose="rag_generate_answer",
            )
        except EgressContextValidationError as ctx_err:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Unauthorized: {ctx_err}",
            ) from ctx_err

        reasoning_enabled = str(query_request.Reasoning).strip().lower() in ("true", "1", "yes")
        memory_enabled = str(query_request.Memory).strip().lower() in ("true", "1", "yes")

        trace = start_trace(
            name="rag_http_query",
            module="rag",
            tenant_id=str(tenant_id),
            user_id=str(user),
            agent_id=clean_agent_id,
            session_id=active_session_id,
            request_id=clean_request_id,
            input=query_request.query,
            entry_point="http:/api/v1/rag/query",
            tags=["rag", "http"],
            metadata={
                "kb_count": len(kb_ids),
                "top_k": query_request.top_k or 15,
                "max_depth": query_request.max_depth or 2,
                "reasoning_enabled": reasoning_enabled,
                "memory_enabled": memory_enabled,
                "has_target_kb": bool(query_request.target_kb_id),
            },
        )
        try:
            with trace_scope(trace):
                response = await rag_service.generate_answer(
                    query=query_request.query,
                    agent_id=clean_agent_id,
                    kb_id=kb_ids,
                    user_id=user,
                    session_id=active_session_id,
                    top_k=query_request.top_k or 15,
                    max_depth=query_request.max_depth or 2,
                    reasoning_enabled=reasoning_enabled,
                    memory_enabled=memory_enabled,
                    target_kb_id=query_request.target_kb_id,
                    request_id=clean_request_id,
                    privacy_context=pgw_ctx,
                )

                if isinstance(response, dict) and response.get("type") == "clarification_needed":
                    trace.finish(
                        status="success",
                        output=response.get("message") or response.get("type"),
                        metadata={
                            "outcome": "clarification_needed",
                            "candidate_count": len(response.get("candidates", []) or []),
                        },
                    )
                    return {**response, "session_id": active_session_id}

                # Check if response contains error

                if "error" in response:

                    logger.warning(f" RAG service returned error: {response['error']}")

                    trace.finish(
                        status="error",
                        output=response.get("answer"),
                        error=response["error"],
                        metadata={
                            "outcome": "service_error",
                            "source_count": len(response.get("sources", []) or []),
                        },
                    )

                    return RAGErrorResponse(

                        error=response["error"],

                        answer=response.get("answer"),

                        sources=response.get("sources", []),

                        session_id=active_session_id,

                    )

                # Success response

                logger.info(

                    f" RAG query complete: {len(response['sources'])} sources, "

                    f"{response['stats']['total_tokens']} tokens"

                )

                stats_dict = response.get("stats") or {}
                validated_resp = RAGQueryResponse(**{**response, "session_id": active_session_id})
                trace.finish(
                    status="success",
                    output=response.get("answer"),
                    metadata={
                        "outcome": "success",
                        "source_count": len(response.get("sources", []) or []),
                        "confidence": response.get("confidence"),
                        "search_strategy": stats_dict.get("search_strategy"),
                        "llm_source": stats_dict.get("llm_source"),
                    },
                )

                return validated_resp
        except Exception as route_exc:
            trace.finish(
                status="error",
                error=sanitize_error(route_exc),
                metadata={"outcome": "exception", "exception_type": type(route_exc).__name__},
            )
            raise



    except HTTPException:
        raise
    except Exception as e:

        logger.error(f" RAG pipeline failed: {e}", exc_info=True)

        raise HTTPException(

            status_code=500, detail=f"RAG generation failed: {str(e)}"

        )





@router.post(

    "/feedback",

    status_code=status.HTTP_200_OK,

    summary="Submit RAG Feedback (Phase 4B)",

    description="Update graph node weights based on user feedback to enable self-improving retrieval.",

)

async def rag_feedback(

    request: Request,

    feedback: RAGFeedbackRequest,

    db: AsyncSession = Depends(get_db),

):

    """

    Process user feedback to update chunk weights in the graph.

    """

    logger.info(f" RAG Feedback Endpoint: rating={feedback.rating}, chunks={len(feedback.chunk_ids)}")



    # EXTRACT TENANT + USER FROM JWT

    try:

        tenant_id, user = get_tenant_and_user(request)

    except HTTPException:

        raise

    except Exception as e:

        raise HTTPException(status_code=401, detail="Unauthorized: Invalid JWT")



    rag_service = RAGService(db=db, tenant_id=tenant_id)

    try:

        await rag_service.process_feedback(feedback.chunk_ids, feedback.rating)

        return {"status": "success", "message": "Feedback processed successfully, graph weights updated."}

    except Exception as e:

        logger.error(f" Feedback processing failed: {e}")

        raise HTTPException(status_code=500, detail="Failed to process feedback")





@router.get("/health")

async def rag_health() -> dict:

    """

    Health check for RAG service with metrics.



    Returns comprehensive health metrics:

    - status: Service status (ok)

    - module: Module name (rag)

    - avg_latency: Average query latency in milliseconds

    - cache_hit_rate: Percentage of queries served from cache

    - total_queries: Total number of queries processed

    - cache_size: Current number of cached entries

    - timeout_rate: Percentage of queries that hit timeout

    - partial_result_rate: Percentage using fallback (seed-only)



    Returns:

        Dict with service status and metrics

    """

    logger.debug("RAG health check")



    # Initialize service to get metrics (no DB transaction needed)

    async with AsyncSessionLocal() as db:

        # Use any tenant ID (metrics are system-wide)

        rag_service = RAGService(db=db, tenant_id="system")

        health_metrics = rag_service.get_health_metrics()



    return {
        "status": "ok",
        "module": "rag",
        **health_metrics,
    }


@router.get(
    "/telemetry/traces",
    status_code=status.HTTP_200_OK,
    summary="Get Explainability Traces",
    description="Returns the execution traces of recent RAG queries to power the Explainability Dashboard.",
)
async def get_telemetry_traces(
    request: Request,
    limit: int = 50,
):
    """
    Fetch telemetry traces from the log file.
    """
    try:
        tenant_id, user = get_tenant_and_user(request)
    except HTTPException:
        pass # Allow for local dev without auth for now or handle appropriately
        
    import os
    import json
    
    log_file = "v:/graphmind/logs/telemetry.jsonl"
    traces = []
    
    if os.path.exists(log_file):
        try:
            with open(log_file, 'r') as f:
                lines = f.readlines()
                for line in reversed(lines):
                    if not line.strip():
                        continue
                    try:
                        traces.append(json.loads(line))
                        if len(traces) >= limit:
                            break
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"Failed to read telemetry log: {e}")
            
    return {"traces": traces}


@router.get(
    "/telemetry/metrics",
    status_code=status.HTTP_200_OK,
    summary="Get System Metrics",
)
async def get_telemetry_metrics(
    request: Request,
):
    from app.modules.rag.engines.telemetry_optimizer import TelemetryOptimizer
    TelemetryOptimizer.load_stats()
    
    return {
        "engine_stats": TelemetryOptimizer._engine_stats
    }

