"""LangGraph Node for Structured Database Knowledgebase Retrieval.

Delegates 100% to the shared UnifiedHybridExecutionService so WebSocket
streaming and REST endpoints execute identical routing, retrieval, live
verification, and grounding logic.
"""

import logging
from app.core.observability import sanitize_error
from app.modules.rag.graph.nodes._obs import langgraph_node_span
from app.modules.rag.graph.state import GraphState

logger = logging.getLogger(__name__)


async def structured_db_node(state: GraphState) -> GraphState:
    """Retrieve and live-verify structured database records (e.g., tickets) or DuckDB tables if routed."""
    routing_plan = state.get("routing_plan")
    with langgraph_node_span(
        "structured_db_node",
        state,
        input=state.get("query"),
        metadata={"has_plan": routing_plan is not None},
    ) as span:
        if routing_plan is None:
            return {}

        if "STRUCTURED_DB" not in getattr(routing_plan, "sources", []):
            return {}

        from app.core.database import get_db_with_tenant
        from app.modules.database_knowledgebase.structured_records.hybrid_orchestrator import (
            GroundedPromptAndCitationContract,
            UnifiedHybridExecutionService,
        )

        tenant_id = state["tenant_id"]
        agent_id = state["agent_id"]
        user_id = state.get("user_id")
        top_k = min(int(state.get("top_k") or 5), 5)

        try:
            async with get_db_with_tenant(tenant_id) as db:
                hybrid_svc = UnifiedHybridExecutionService(db=db, tenant_id=tenant_id)
                result = await hybrid_svc.retrieve_structured_for_plan(
                    plan=routing_plan,
                    agent_id=agent_id,
                    user_id=user_id,
                    top_k=top_k,
                )
                if not result:
                    if span is not None:
                        span.update(metadata={"record_count": 0})
                    return {}
                context_text = GroundedPromptAndCitationContract.format_structured_context(result)
                if span is not None:
                    span.update(
                        metadata={
                            "source_count": len(getattr(result, "source_citations", []) or []),
                            "ticket_evidence_count": len(getattr(result, "ticket_evidence", []) or []),
                        }
                    )
                return {
                    "structured_context_text": context_text,
                    "structured_sources": result.source_citations,
                    "structured_result": result,
                }
        except Exception as exc:
            logger.error(f"[structured_db_node] Structured retrieval failed: {exc}", exc_info=True)
            if span is not None:
                span.set_error(exc, metadata={"error": sanitize_error(exc)})
            return {
                "structured_context_text": f"[STRUCTURED DATABASE NOTICE]\nStructured knowledge retrieval encountered an error: {exc}",
                "structured_sources": [],
            }
