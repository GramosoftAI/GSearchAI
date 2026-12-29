import asyncio
from typing import TypedDict, List, Dict, Any, Optional

class GraphState(TypedDict):
    # ==========================================
    # 1. CORE REQUEST (Immutable Input)
    # ==========================================
    query: str
    original_query: str
    tenant_id: str
    agent_id: str
    session_id: Optional[str]
    user_id: Optional[str]
    request_id: Optional[str]
    source_module: Optional[str]
    kb_ids: List[str]
    chat_history: Optional[str]
    skip_search: bool
    top_k: int
    max_depth: int
    stream_queue: Optional[Any]

    # ==========================================
    # 2. INITIALIZATION STATE
    # ==========================================
    intent: Optional[str]
    memory_guidance: Optional[str]
    analysis_object: Optional[Any]
    query_embedding_tuple: Optional[tuple]

    # ==========================================
    # 3. KB RESOLUTION STATE
    # ==========================================
    doc_kbs: List[Any]
    excel_kbs: List[Any]
    csv_kbs: List[Any]
    db_kbs: List[Any]
    has_structured_sources: bool
    routing_plan: Optional[Any]
    target_kb_id: Optional[str]
    
    # Phase 7 Disambiguation Interruption State
    clarification_payload: Optional[Dict[str, Any]]
    requires_clarification: bool

    # ==========================================
    # 4. RETRIEVAL STATE
    # ==========================================
    # Unstructured
    retrieved_chunks: List[Any]
    graph_triplets: List[Any]
    
    # Tabular
    tabular_results: Optional[str]
    tabular_sources: Optional[List[str]]
    used_sql_fallback: bool

    # Structured Database Knowledgebase
    structured_context_text: Optional[str]
    structured_sources: Optional[List[Dict[str, Any]]]
    structured_result: Optional[Any]

    # Ephemeral Conversation PDF Attachments
    ephemeral_context_text: Optional[str]
    ephemeral_sources: Optional[List[Dict[str, Any]]]
    ephemeral_doc_names: Optional[List[str]]
    ephemeral_doc_items: Optional[List[Dict[str, Any]]]
    ephemeral_strong_match: bool
    just_attached_ephemeral: bool
    source_origin: Optional[str]
    attached_filenames: Optional[List[str]]
    ephemeral_trace: Optional[Any]
    trace_session: Optional[Any]
    ephemeral_max_page: Optional[int]

    # ==========================================
    # 5. RERANKING STATE
    # ==========================================
    reranked_chunks: List[Any]

    # ==========================================
    # 6. GENERATION & OUTPUT STATE
    # ==========================================
    system_prompt: Optional[str]
    final_answer: Optional[str]
    sources: List[str]
    source_documents: Optional[List[Dict[str, Any]]]
    error: Optional[str]

