import asyncio
import time
from app.modules.rag.graph.nodes._obs import langgraph_node_span
from app.modules.rag.graph.state import GraphState
from app.modules.rag.orchestrator.query_analyzer import QueryAnalyzer
from app.core.embeddings import EmbeddingGenerator

async def init_node(state: GraphState) -> GraphState:
    """
    Initializes the RAG pipeline state.
    - Generates query embedding to prime the cache
    - Awaits memory triage (spawned via parallel memory_node)
    - Detects intent
    """
    query = state["query"]

    with langgraph_node_span("init_node", state, input=query) as span:
        from app.core.llm.deepinfra_runtime import (
            build_trusted_privacy_context,
            privacy_request_context,
        )

        pgw_ctx = build_trusted_privacy_context(
            request_id=state.get("request_id"),
            tenant_id=state.get("tenant_id"),
            user_id=state.get("user_id"),
            session_id=state.get("session_id"),
            agent_id=state.get("agent_id"),
            source_module=state.get("source_module") or "rag_graph",
            purpose="rag_query_analysis",
        )

        # 2. Query Analysis
        # In full implementation, kb_context will be injected from state after KBs are loaded.
        analyzer = QueryAnalyzer()
        with privacy_request_context(pgw_ctx):
            analysis = await analyzer.analyze_query(
                query=query,
                kb_context="", # Will map from state["doc_kbs"] + state["excel_kbs"] in full implementation
                chat_history=state.get("chat_history"),
                tenant_id=state["tenant_id"],
                user_id=state.get("user_id"),
                session_id=state.get("session_id")
            )

        # Extract intent safely
        intent_name = getattr(analysis, "intent", "UNKNOWN") if analysis and getattr(analysis, "intent", None) else "UNKNOWN"
        if intent_name == "UNKNOWN":
            intent_name = getattr(getattr(analysis, "intent", object()), "name", "UNKNOWN")
        elif hasattr(intent_name, "name"):
            intent_name = intent_name.name

        if span is not None:
            span.update(
                metadata={
                    "intent": str(intent_name),
                    "is_tabular": bool(getattr(analysis, "is_tabular", False)),
                }
            )

        # Return only owned state delta
        return {
            "intent": intent_name,
            "analysis_object": analysis,
            # query_embedding_tuple is removed from here; retrieval_node will generate it
        }

