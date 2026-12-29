import logging
import time
from app.modules.rag.graph.nodes._obs import langgraph_node_span
from app.modules.rag.graph.state import GraphState

logger = logging.getLogger(__name__)

def join_node(state: GraphState) -> dict:
    """
    A no-op node that allows parallel branches (memory and retrieval/tabular) to fan-in.
    LangGraph natively waits for all incoming edges to this node to complete their superstep.
    """
    with langgraph_node_span(
        "join_node",
        state,
        metadata={
            "chunk_count": len(state.get("reranked_chunks") or state.get("retrieved_chunks") or []),
            "has_tabular": bool(state.get("tabular_results")),
            "has_structured": bool(state.get("structured_context_text")),
            "has_memory": bool(state.get("memory_guidance")),
        },
    ):
        logger.info(f"[TIMING] join_node executed at {time.perf_counter():.3f}")
        return {}

