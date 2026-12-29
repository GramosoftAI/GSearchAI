from app.modules.rag.graph.nodes._obs import langgraph_node_span
from app.modules.rag.graph.state import GraphState

def cleanup_node(state: GraphState) -> dict:
    """
    Clears heavy state fields before checkpointing to save SQLite/Postgres DB space across turns.
    """
    with langgraph_node_span("cleanup_node", state):
        return {
            "retrieved_chunks": [],
            "tabular_results": None,
            "graph_triplets": [],
            "reranked_chunks": []
        }

