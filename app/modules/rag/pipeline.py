"""



RAG Pipeline - Graph-first retrieval and ranking system



Phase 2 Step 4: Transforms Graph Intelligence into Production RAG



"""







import json
import logging
import asyncio
from contextlib import nullcontext

from typing import List, Dict, Tuple, Set, Optional, Any



from dataclasses import dataclass



from uuid import UUID







from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import AsyncSessionLocal



from app.core.neo4j_repository import Neo4jRepository



from app.core.embeddings import EmbeddingGenerator



from app.core.config import get_settings

from app.core.observability import get_active_trace, sanitize_error, start_trace, trace_scope

from .query_router import QueryRouter, SearchType











logger = logging.getLogger(__name__)

_ROUTER_DECISION_CACHE: Dict[Tuple[str, Tuple[str, ...]], Tuple[float, dict]] = {}
_ROUTER_CACHE_TTL_SECONDS = 600.0  # 10 minutes











@dataclass



class RetrievedChunk:



    """Chunk retrieved by RAG pipeline with scoring metadata and attribution"""







    chunk_id: str



    text: str



    kb_id: str



    position: int



    embedding_similarity: float



    graph_score: float



    hybrid_score: float



    # Phase 1 Score Contract
    vector_score: float = 0.0
    keyword_score: float = 0.0
    exact_score: float = 0.0
    triplet_score: float = 0.0
    rrf_score: float = 0.0
    reranker_raw_score: Optional[float] = None
    reranker_score: Optional[float] = None
    final_relevance_score: float = 0.0



    reason: str = ""  # Why this chunk was retrieved (SIMILAR, ENTITY, NEXT, Seed)

    domain_matched: bool = False  # Set by vector_engine if KB matches query


    source: Optional[str] = None  # Source of the chunk (e.g., filename, URL, database table)
    s3_path: Optional[str] = None # S3 path to the original document
    content_type: str = "original"
    
    # Provenance fields for Enterprise Retrieval Orchestrator
    engine_name: Optional[str] = None
    document: Optional[str] = None
    page: Optional[int] = None
    section: Optional[str] = None
    ontology_node: Optional[str] = None
    retrieval_path: Optional[str] = None
    provenance_metadata: Optional[Dict] = None












@dataclass



class RAGContext:



    """Context retrieved for LLM generation"""







    query: str



    chunks: List[RetrievedChunk]



    entity_mentions: Dict[str, List[str]]  # entity_name -> [chunk_ids]



    total_tokens: int



    triplet_context: str = ""  # Phase 4A: Formatted triplet relationships (additive)



    triplets: List[Dict] = None  # Raw triplets for metadata



    search_type: str = "DEFAULT" # The strategy selected by the router

    personal_memories: List[str] = None # Phase 5: Personal user context (Mem0)
    
    authoritative_entities: List[Dict] = None # Phase 6: System-Level Value Injection (Highest Trust)
    
    query_embedding_tokens: int = 0











import time

# Module-level TTL cache for KB noisy words
_KB_NOISY_WORDS_CACHE = {}  # kb_id -> {"data": noisy_words_list, "expiry": timestamp}
KB_NOISY_WORDS_CACHE_TTL = 300  # 5 minutes

TRUST_THRESHOLD = 2.0
SECTION_TRUST_FLOOR = 0.5  # TODO: tune against real query logs, currently a starting estimate

class RAGPipeline:



    """



    Graph-first RAG pipeline: Query  Graph Retrieval  Expansion  Ranking  LLM.







    CRITICAL FLOW:



    1. Query embedding generation



    2. Semantic retrieval (TOP-K similar chunks)



    3. Graph expansion (SIMILAR, MENTIONS, NEXT edges)



    4. Hybrid scoring (embedding similarity + graph connectivity)



    5. Token-limited context selection



    6. Context formatting for LLM







    DESIGN PRINCIPLES:



    - Graph-first: Leverage semantic relationships for intelligent expansion



    - Deterministic: Same query always scores same



    - Efficient: Max depth 2, max 15 chunks, token budgeted



    - Safe: RLS enforced on every query, tenant_id validated everywhere



    """







    def __init__(self, tenant_id: str, db: Optional[AsyncSession] = None, session_factory=None):
        """
        Initialize RAG pipeline for tenant.
        Args:
            tenant_id: Tenant UUID (for multi-tenancy enforcement)
            db: Optional PostgreSQL AsyncSession for sequential operations
            session_factory: Factory for checking out dedicated connections in parallel searches
        """
        self.tenant_id = tenant_id
        self.db = db
        self.session_factory = session_factory or AsyncSessionLocal
        self._kb_metadata = {}



        self.neo4j_repo = Neo4jRepository(tenant_id)



        self.settings = get_settings()



        self.router = QueryRouter()

        from app.core.llm.deepinfra_llm import DeepInfraLLMClient
        self.llm_client = DeepInfraLLMClient.get_instance()







    async def _execute_semantic_file_gate(self, query_embedding: List[float], kb_ids: List[str]) -> List[str]:
        """
        Filters the initial kb_ids down to only highly relevant KBs using a 
        gap-based cosine similarity check against KB summary embeddings.
        Unbackfilled KBs are safely passed through to avoid missing evidence.
        """
        import time
        trace_start = time.time()
        
        kb_scores = []
        unbackfilled_kbs = []
        
        # Pass through all KBs if count is reasonable (<= 10 KBs) to guarantee zero retrieval suppression
        if len(kb_ids) <= 10:
            logger.info(f"[GATE_FLOW_MARKER] KB count is {len(kb_ids)} (<= 10). Passing through all KBs.")
            return kb_ids

        for kb_id in kb_ids:
            kb_meta = self._kb_metadata.get(str(kb_id), {})
            summary_emb = kb_meta.get("summary_embedding")
            
            if summary_emb is None:
                unbackfilled_kbs.append(kb_id)
                continue
                
            from app.core.embeddings import EmbeddingGenerator
            score = EmbeddingGenerator.cosine_similarity(query_embedding, summary_emb)
            kb_scores.append({"kb_id": kb_id, "score": score})

        # Sort descending by similarity
        kb_scores.sort(key=lambda x: x["score"], reverse=True)
        logger.info(f"[GATE_FLOW_MARKER] KB Scores: {kb_scores}")
        
        # If all KBs were unbackfilled, return them all instantly
        if not kb_scores:
            logger.info(f"[GATE_FLOW_MARKER] All {len(kb_ids)} KBs unbackfilled. Passing through.")
            return unbackfilled_kbs
            
        top_score = kb_scores[0]["score"]
        
        # Minimum threshold: if below 0.35, fallback to top 3 KBs instead of 0 KBs to prevent starving general queries
        if top_score < 0.35:
            logger.info(f"[GATE_FLOW_MARKER] Top score {top_score:.3f} is below 0.35. Returning top 3 candidate KBs as safety fallback.")
            return [x["kb_id"] for x in kb_scores[:3]] + unbackfilled_kbs
            
        if 0.55 <= top_score < 0.60:
            logger.info(f"[GATE_WARNING] Top score {top_score:.3f} is in the 0.55-0.60 band. Check if this is a tabular KB or if semantic matching needs calibration.")
            
        final_kbs = unbackfilled_kbs.copy()
            
        # Gap-based Top-N Selection
        GAP_THRESHOLD = 0.15 
        selected_kbs = []
        
        for item in kb_scores:
            gap = top_score - item["score"]
            if gap <= GAP_THRESHOLD:
                selected_kbs.append(item["kb_id"])
            else:
                break
                
        # Unconditionally add unbackfilled KBs
        final_kbs = selected_kbs + unbackfilled_kbs
        
        latency = time.time() - trace_start
        logger.info(f"[GATE_FLOW_MARKER] Gate complete. Selected {len(selected_kbs)} (scored) + {len(unbackfilled_kbs)} (unbackfilled) / {len(kb_ids)} total KBs. Top score: {top_score:.2f}, Cutoff gap: {GAP_THRESHOLD}. Latency: {latency:.2f}s")
        
        return final_kbs

    @staticmethod
    def _pipe_span(name: str, *, input: Any = None, metadata: Optional[Dict[str, Any]] = None):
        trace = get_active_trace()
        if trace is None:
            return nullcontext()
        return trace.span(name, input=input, metadata=metadata)

    async def query(
        self,
        query: str,
        agent_id: str,
        kb_id: str | list[str],
        user_id: Optional[str] = None,
        session_id: Optional[str] = None,
        top_k: int = 3,
        max_depth: int = 2,
        max_tokens: int = 24000,
        kb_context: str = "",
        analysis=None,
        query_embedding_tuple: tuple = None,
    ) -> RAGContext:
        kb_list = [kb_id] if isinstance(kb_id, str) else (kb_id or [])
        active = get_active_trace()
        own_trace = None
        if active is None:
            own_trace = start_trace(
                name="rag_pipeline_query",
                module="rag",
                tenant_id=str(self.tenant_id or "default"),
                user_id=str(user_id or "system"),
                agent_id=str(agent_id),
                session_id=str(session_id or "default"),
                input=query,
                entry_point="RAGPipeline.query",
                tags=["rag", "pipeline"],
                metadata={
                    "kb_count": len(kb_list),
                    "top_k": top_k,
                    "max_depth": max_depth,
                },
            )

        with (trace_scope(own_trace) if own_trace is not None else nullcontext()):
            cur_trace = get_active_trace()
            pipe_cm = (
                cur_trace.span(
                    "rag_pipeline_query",
                    input=query,
                    metadata={
                        "kb_count": len(kb_list),
                        "top_k": top_k,
                        "max_depth": max_depth,
                    },
                )
                if cur_trace is not None and own_trace is None
                else nullcontext()
            )
            with pipe_cm as pipe_span:
                try:
                    result = await self._query_impl(
                        query=query,
                        agent_id=agent_id,
                        kb_id=kb_id,
                        user_id=user_id,
                        session_id=session_id,
                        top_k=top_k,
                        max_depth=max_depth,
                        max_tokens=max_tokens,
                        kb_context=kb_context,
                        analysis=analysis,
                        query_embedding_tuple=query_embedding_tuple,
                    )
                    res_meta = {
                        "search_type": getattr(result, "search_type", None),
                        "chunk_count": len(getattr(result, "chunks", []) or []),
                        "total_tokens": getattr(result, "total_tokens", 0),
                    }
                    if pipe_span is not None:
                        pipe_span.update(metadata=res_meta)
                    if own_trace is not None:
                        own_trace.finish(status="success", metadata=res_meta)
                    return result
                except Exception as exc:
                    if pipe_span is not None:
                        pipe_span.set_error(exc)
                    if own_trace is not None:
                        own_trace.finish(status="error", error=sanitize_error(exc))
                    raise

    async def _query_impl(
        self,
        query: str,
        agent_id: str,
        kb_id: str | list[str],
        user_id: Optional[str] = None,
        session_id: Optional[str] = None,
        top_k: int = 3,
        max_depth: int = 2,
        max_tokens: int = 24000,
        kb_context: str = "",
        analysis = None,
        query_embedding_tuple: tuple = None
    ) -> RAGContext:



        """



        Execute RAG query on knowledge base.







        FLOW:



        1. Generate query embedding



        2. Retrieve seed chunks (top-k similarity)



        3. Expand via graph (multi-hop)



        4. Score and rank



        5. Select context within token budget







        Args:



            query: User query string



            agent_id: Agent UUID (ownership validation)



            kb_id: Knowledge Base UUID



            top_k: Initial seed chunks to retrieve



            max_depth: Max graph expansion depth (2 = 2-hop)



            max_tokens: Token budget for context







        Returns:



            RAGContext with ranked chunks and metadata



        """



        logger.info(



            f" RAG Query: agent={agent_id}, kb={kb_id}, query_len={len(query)}"



        )







        # Normalize kb_id to a list for uniform processing



        kb_ids = [kb_id] if isinstance(kb_id, str) else kb_id
        original_kb_ids = list(kb_ids)
        sql_cascade_fell_through = False

        # --- SUPPLEMENTARY PANDAS CSV EXTRACTION ---
        # Removed redundant interception (now handled by service.py hybrid routing)
        supplementary_csv_context = ""
        # ---------------------------------------------

        # STAGE 0: EARLY PARALLEL PRE-REQUISITES
        from app.modules.rag.orchestrator.query_analyzer import QueryAnalyzer, QueryIntent
        from app.core.embeddings import EmbeddingGenerator
        import time
        start_time = time.time()
        
        # Focus on the actual user question if history is attached
        original_query = query
        focused_query = query
        if "CURRENT QUESTION:" in query:
            focused_query = query.split("CURRENT QUESTION:", 1)[1].strip()
        elif "### MANDATORY USER PREFERENCES & MEMORY DIRECTIVES" in query:
            parts = query.split("### MANDATORY USER PREFERENCES & MEMORY DIRECTIVES", 1)
            if len(parts) > 1 and "\n\n" in parts[1]:
                focused_query = parts[1].split("\n\n", 1)[1].strip()

        if analysis is None:
            analyzer_task = asyncio.create_task(QueryAnalyzer().analyze_query(focused_query, kb_context=kb_context, tenant_id=self.tenant_id, user_id=user_id))
        else:
            async def _return_analysis(): return analysis
            analyzer_task = asyncio.create_task(_return_analysis())
            
        if query_embedding_tuple is None:
            embedding_task = asyncio.create_task(EmbeddingGenerator.generate_embedding_with_usage(focused_query, is_query=True))
        else:
            async def _return_emb(): return query_embedding_tuple
            embedding_task = asyncio.create_task(_return_emb())
        
        # We can also prefetch KB metadata here
        kb_metadata_task = None
        if self.db:
            async def _fetch_metadata():
                try:
                    from app.modules.knowledge_bases.models import KnowledgeBase
                    from sqlalchemy import select
                    from uuid import UUID
                    stmt = select(
                        KnowledgeBase.id, 
                        KnowledgeBase.name, 
                        KnowledgeBase.total_chunks, 
                        KnowledgeBase.summary_embedding,
                        KnowledgeBase.dataset_schema
                    ).where(
                        KnowledgeBase.id.in_([UUID(kbid) if isinstance(kbid, str) else kbid for kbid in kb_ids])
                    )
                    res = await self.db.execute(stmt)
                    for row in res.all():
                        self._kb_metadata[str(row.id)] = {
                            "name": row.name,
                            "total_chunks": row.total_chunks,
                            "summary_embedding": row.summary_embedding,
                            "dataset_schema": getattr(row, "dataset_schema", None)
                        }
                except Exception as e:
                    logger.error(f"CRITICAL ERROR prefetching KB metadata! This will degrade routing and cascade functionality: {e}", exc_info=True)
            await _fetch_metadata()
        # Ensure engines are loaded to register them
        import app.modules.rag.engines.financial_engine
        import app.modules.rag.engines.table_engine
        import app.modules.rag.engines.vector_engine
        
        from app.modules.rag.orchestrator.section_ranker import SectionRanker

        total_pipeline_start = time.time()
        # Now wait for analysis to finish (needed for routing)
        analysis = await analyzer_task
        if kb_metadata_task:
            await kb_metadata_task

        # Authoritative RAG Router Gate: Schema-Aware Gating with Doc-Signal Short-Circuit
        # Single Source of Truth for Routing: QueryAnalyzer + Pipeline Tabular Gate
        # Architecture Note: Uses schema_utils.get_schema_columns for canonical schema column parsing.
        import re
        from app.modules.rag.schema_utils import get_schema_columns

        doc_signals = [
            "in the document", "in the pdf", "policy", "manual", "according to", "clause", "article",
            "guideline", "section", "paragraph", "doc mentions", "pdf mentions", "what is", "fuzzing",
            "definition", "explain", "describe", "benefits", "limitations", "categories", "approaches"
        ]
        generic_cols = {"name", "date", "id", "type", "status", "data", "info", "value", "text", "description", "category", "approach"}

        if not any(sig in focused_query.lower() for sig in doc_signals):
            all_schema_cols = set()
            for meta in self._kb_metadata.values():
                ds = meta.get("dataset_schema")
                cv = meta.get("categorical_values")
                for col in get_schema_columns(ds, cv):
                    c_str = str(col).lower().strip()
                    all_schema_cols.add(c_str)
                    all_schema_cols.add(c_str.replace(" ", "_"))

            q_lower = focused_query.lower()
            # Match non-generic schema columns referenced in the query (>2 chars, not in generic_cols)
            matched_non_generic_cols = [
                col for col in all_schema_cols
                if col and len(col) > 2 and col not in generic_cols and (col in q_lower or col.replace("_", " ") in q_lower)
            ]

            analytical_pattern = r'\b(calculate|sum|average|count|total|min|max|highest|lowest)\b'
            has_analytical_phrase = bool(re.search(analytical_pattern, q_lower))

            if matched_non_generic_cols or (has_analytical_phrase and any(col in q_lower for col in all_schema_cols if col not in generic_cols)):
                analysis.is_tabular = True

        # Wait for the embedding so we can use it for the routing gate
        # (It will also be cached/reused in the structured queries loop)
        original_query_embedding, _ = await embedding_task
        
        # Execute Semantic File Routing Gate
        filtered_kb_ids = await self._execute_semantic_file_gate(original_query_embedding, kb_ids)
        
        if not filtered_kb_ids:
            logger.info("File Routing Gate determined no relevant files. Fast failing to insufficient knowledge.")
            return RAGContext(
                query=query,
                chunks=[],
                entity_mentions={},
                total_tokens=0,
                search_type="INSUFFICIENT_KNOWLEDGE"
            )
            
        # Overwrite the pipeline's kb_ids with the filtered list
        kb_ids = filtered_kb_ids

        # Preserve the original query as an immutable reference throughout this pipeline run
        from app.modules.rag.pandas_engine import normalize_query_text
        query = normalize_query_text(query)
        original_query = query
        corrected = getattr(analysis.metadata, "corrected_query", None)
        if corrected and corrected.lower().strip() != original_query.lower().strip():
            logger.info(
                "Query spell checked: %r -> %r", original_query, corrected
            )
            query = corrected

        # STAGE 0.5: EARLY EXIT FOR TABLE ANALYTICS (Using QueryAnalyzer & Pipeline Router)
        is_tabular_query = getattr(analysis, "is_tabular", False) or (analysis and getattr(analysis, "intent", None) and analysis.intent.name in ("TABLE", "TABLE_ANALYTICS"))
        
        if not is_tabular_query and kb_ids and self.db:
            try:
                from app.modules.knowledge_bases.models import KnowledgeBase
                from sqlalchemy import select
                from uuid import UUID
                clean_uuids = [UUID(str(k)) if not isinstance(k, UUID) else k for k in kb_ids]
                stmt = select(KnowledgeBase.description).where(
                    KnowledgeBase.id.in_(clean_uuids),
                    KnowledgeBase.is_active == True,
                    KnowledgeBase.tenant_id == self.tenant_id
                )
                kb_check_res = await self.db.execute(stmt)
                kb_check_rows = kb_check_res.fetchall()
                if kb_check_rows and all(getattr(r, 'description', '') == 'excel_parquet' for r in kb_check_rows):
                    logger.info("   -> All target KBs are excel_parquet spreadsheets. Forcing SQL Table Analytics interception.")
                    is_tabular_query = True
            except Exception as e:
                logger.warning(f"Failed checking KB excel_parquet status for early tabular routing: {e}")

        # Log Authoritative Routing Decision
        selected_routing_path = "SQL_TABLE_ANALYTICS" if is_tabular_query else "HYBRID_VECTOR_GRAPH_RAG"
        logger.info(
            f"RAG ROUTER DECISION | intent={getattr(analysis.intent, 'name', 'UNKNOWN')} | "
            f"is_tabular={is_tabular_query} | selected_path={selected_routing_path}"
        )
        # Determine 3 Retrieval Routing Modes: VECTOR_ONLY, SQL_ONLY, PARALLEL
        is_tabular_intent = getattr(analysis, "is_tabular", False)
        intent_conf = getattr(analysis, "confidence", 0.0)
        if intent_conf is None:
            intent_conf = 0.0
        
        # Check presence of actual parquet/excel KBs
        has_excel_kbs = any(meta.get("description") == "excel_parquet" for meta in self._kb_metadata.values() if str(meta.get("id", "")) in original_kb_ids or True)
        candidate_kbs = [kbid for kbid, meta in self._kb_metadata.items() if kbid in original_kb_ids and meta.get("description") == "excel_parquet"]

        # Check if query has unambiguous doc signals
        doc_signals_detected = any(sig in focused_query.lower() for sig in doc_signals)

        if not has_excel_kbs or not candidate_kbs or doc_signals_detected or not is_tabular_intent:
            retrieval_mode = "VECTOR_ONLY"
            routing_reason = "high_vector_confidence" if doc_signals_detected or not is_tabular_intent else "no_tabular_kbs_available"
        elif is_tabular_intent and intent_conf >= 0.85:
            retrieval_mode = "SQL_ONLY"
            routing_reason = "high_sql_confidence"
        else:
            retrieval_mode = "PARALLEL"
            routing_reason = "ambiguous_query"

        logger.info(
            f"[RETRIEVAL_ROUTING] mode={retrieval_mode} reason={routing_reason} "
            f"sql_confidence={intent_conf if is_tabular_intent else 0.0:.2f} vector_confidence={1.0 - intent_conf if is_tabular_intent else 1.0:.2f}"
        )

        async def _execute_sql_cascade() -> Optional[str]:
          with self._pipe_span("sql_analytics_cascade", input=query, metadata={"candidate_kb_count": len(candidate_kbs)}) as sql_sp:
            target_kb_id = getattr(analysis.metadata, "target_kb_id", None) if analysis and getattr(analysis, "metadata", None) else None
            cascade_kb_ids = []
            if target_kb_id:
                cascade_kb_ids.append(target_kb_id)
            for k in candidate_kbs:
                if str(k) != target_kb_id and str(k) not in cascade_kb_ids:
                    cascade_kb_ids.append(str(k))
            cascade_kb_ids = cascade_kb_ids[:3] # Cap at 3 to prevent latency bloat
            
            table_res = None
            for i, kbid in enumerate(cascade_kb_ids):
                logger.info(f"   -> [SQL Cascade {i+1}/{len(cascade_kb_ids)}] Executing Table Analytics for KB: {kbid}")
                table_res = await self._execute_table_analytics(query, kb_ids, target_kb_id=kbid)
                if table_res is None or (isinstance(table_res, str) and "not present in dataset" in table_res.lower()):
                    logger.info(f"   -> [SQL Cascade {i+1}/{len(cascade_kb_ids)}] returned 0 rows or not present.")
                    continue
                elif "Error executing SQL" not in str(table_res) and "Error:" not in str(table_res):
                    if sql_sp is not None:
                        sql_sp.update(metadata={"matched_kb_id": str(kbid), "attempt": i + 1})
                    return str(table_res)
                else:
                    logger.error(f"   -> [SQL Cascade {i+1}/{len(cascade_kb_ids)}] failed: {table_res}")
                    continue
            if sql_sp is not None:
                sql_sp.update(metadata={"matched_kb_id": None, "attempts": len(cascade_kb_ids)})
            return None

        # STAGE 0.5: EXECUTION BRANCHING (SQL_ONLY vs VECTOR_ONLY vs PARALLEL)
        if retrieval_mode == "SQL_ONLY":
            logger.info("   -> Executing SQL_ONLY path...")
            try:
                sql_results = await _execute_sql_cascade()
                if sql_results:
                    return RAGContext(
                        query=query,
                        chunks=[],
                        entity_mentions={},
                        total_tokens=0,
                        triplet_context=f"### Table Analytics Results\n\n{sql_results}",
                        search_type="TABLE_ANALYTICS"
                    )
                logger.warning("   -> SQL_ONLY returned 0 rows. Seamlessly falling back to Vector retrieval.")
                sql_cascade_fell_through = True
            except Exception as e:
                logger.error(f"   -> SQL_ONLY failed: {e}. Falling back to Vector retrieval.", exc_info=True)
                if self.db:
                    await self.db.rollback()
                sql_cascade_fell_through = True

        parallel_sql_task: Optional[asyncio.Task] = None
        if retrieval_mode == "PARALLEL":
            logger.info("   -> Launching SQL and Vector retrieval in PARALLEL...")
            parallel_sql_task = asyncio.create_task(_execute_sql_cascade())

        # Gather structured queries. If none, default to corrected/original query.
        structured_queries = getattr(analysis.metadata, "structured_queries", [])
        if not structured_queries:
            structured_queries = [query]
        # STAGE 0.6: GRAPH CYPHER GENERATION
        from app.modules.rag.orchestrator.query_analyzer import QueryIntent
        if getattr(analysis, "intent", None) == QueryIntent.GRAPH:
            logger.info("   -> Intercepting query for Graph Cypher Generator!")
            with self._pipe_span("graph_cypher_query", input=query) as graph_sp:
              try:
                from app.core.llm.cypher_generator import CypherGenerator
                from app.core.neo4j import get_neo4j_driver
                driver = await get_neo4j_driver()
                cypher_gen = CypherGenerator(driver)
                
                # Basic graph schema representation
                schema_str = "Node labels: Chunk, KnowledgeBase, Document, Section. Relationships: HAS_CHUNK, HAS_SECTION, RELATED_TO."
                few_shot_str = "Q: What is related to revenue?\nA: MATCH (a)-[:RELATED_TO]->(b) WHERE toLower(b.name) CONTAINS 'revenue' AND a.tenant_id = $tenant_id AND b.tenant_id = $tenant_id RETURN a LIMIT 10"
                
                cypher_res = await cypher_gen.generate(
                    question=query, 
                    schema=schema_str, 
                    few_shot_examples=few_shot_str,
                    tenant_id=str(self.tenant_id) if self.tenant_id else None,
                    user_id=user_id
                )
                
                # Execute the Cypher via Neo4jRepository to enforce rules
                results = await self.neo4j_repo.execute_read(cypher_res.cypher)
                if graph_sp is not None:
                    graph_sp.update(metadata={"row_count": len(results) if results else 0})
                
                if results:
                    formatted_res = str(results)
                    dummy_chunk = RetrievedChunk(
                        chunk_id="graph-cypher",
                        text="Knowledge Graph Relationship Search",
                        kb_id=kb_ids[0] if isinstance(kb_ids, list) and kb_ids else str(kb_id),
                        position=0,
                        embedding_similarity=1.0,
                        graph_score=1.0,
                        hybrid_score=1.0,
                        reason="GRAPH_CYPHER",
                        source="Graph DB: Cypher Generator"
                    )
                    return RAGContext(
                        query=query,
                        chunks=[dummy_chunk],
                        entity_mentions={},
                        total_tokens=0,
                        triplet_context=f"### Knowledge Graph Query Results\n\nGenerated Cypher: `{cypher_res.cypher}`\n\nResults:\n{formatted_res}",
                        search_type="GRAPH_CYPHER"
                    )
              except Exception as e:
                logger.error(f"   -> Graph Cypher Generator failed: {e}. Falling back to RRF vector search.", exc_info=True)
                if graph_sp is not None:
                    graph_sp.update(metadata={"fallback_to_rrf": True, "error": sanitize_error(e)})
                if self.db:
                    await self.db.rollback()
            
        table_analytics_attempted = False

        for sq_idx, sq in enumerate(structured_queries):
            logger.info(
                "Running retrieval for structured query variation %d/%d: %r",
                sq_idx + 1,
                len(structured_queries),
                sq
            )
            variation_start_time = time.time()
            current_query = sq

            # Tabular analysis is now handled concurrently in service.py
            extractive_context_text = ""

            # Ensure embedding is generated ONCE for this query (reusing early parallel task when available)
            if current_query in (original_query, focused_query):
                query_embedding_val, emb_tokens = await embedding_task
            else:
                from app.core.embeddings import EmbeddingGenerator
                query_embedding_val, emb_tokens = await EmbeddingGenerator.generate_embedding_with_usage(current_query, is_query=True)
            
            analysis.metadata.query_embedding = query_embedding_val
            
            from app.modules.rag.orchestrator.conflict_detector import ConflictDetector
            from app.modules.rag.telemetry import TelemetryLogger

            # Define RRF parameters
            RRF_K = 60
            WEIGHT_GRAPH = 1.5
            WEIGHT_KEYWORD = 1.0
            WEIGHT_VECTOR = 1.0
            WEIGHT_EXACT_MATCH = 3.0
            RRF_CANDIDATE_POOL_SIZE = 60  # Pre-fusion raw candidate limit per engine
            TOP_N = max(40, getattr(self.settings, "rag_final_chunk_limit", 20))  # Post-fusion candidate pool for reranker

            # Convert analysis metadata to dictionary for RetrievalTasks
            meta_dict = {}
            if analysis and hasattr(analysis, "metadata") and analysis.metadata:
                if hasattr(analysis.metadata, "model_dump"):
                    meta_dict = analysis.metadata.model_dump()
                elif hasattr(analysis.metadata, "dict"):
                    meta_dict = analysis.metadata.dict()
                elif isinstance(analysis.metadata, dict):
                    meta_dict = analysis.metadata
                else:
                    meta_dict = vars(analysis.metadata)
            
            # Fix 2: Explicitly inject top-level AnalysisResult fields that were dropped
            if analysis:
                meta_dict["is_tabular"] = getattr(analysis, "is_tabular", False)
                meta_dict["intent"] = getattr(analysis, "intent", None)
                meta_dict["confidence"] = getattr(analysis, "confidence", 0.0)
                meta_dict["reasoning"] = getattr(analysis, "reasoning", "")
                meta_dict["_sql_cascade_fell_through"] = sql_cascade_fell_through
                meta_dict["heuristic_fallback_used"] = getattr(analysis, "heuristic_fallback_used", False)

            # 0. Section Ranking
            async def _run_section_ranking():
                # BYPASS: SectionRanker's keyword-based pre-filtering drops relevant semantic chunks.
                # Returning [] forces the pipeline to fall back to a full-KB search, which relies on 
                # embeddings to find the best chunks across the entire knowledge base.
                return []

            # 1. Graph Traversal (Dynamic Decision Gated)
            async def _run_triplet_search(target_sections=None):
                if not self.settings.use_triplet_extraction:
                    return []
                
                from app.modules.rag.orchestrator.triplet_decision import decide_triplet_retrieval, TripletDecision
                decision, reason = decide_triplet_retrieval(
                    query=current_query,
                    analysis=analysis,
                    meta_dict=meta_dict,
                    has_graph_data=True
                )

                # Structured Decision Diagnostics
                q_words = [w for w in (current_query or "").split() if w and w[0].isupper() and len(w) > 1]
                entity_count = len(set(q_words))
                logger.info(
                    f"[TRIPLET_DECISION] triplet_decision={decision.value} "
                    f"triplet_decision_reason={reason} "
                    f"triplet_query_intent={getattr(analysis.intent, 'name', 'UNKNOWN') if analysis else 'UNKNOWN'} "
                    f"triplet_analyzer_confidence={getattr(analysis, 'confidence', 0.0) if analysis else 0.0:.2f} "
                    f"triplet_entity_count={entity_count} "
                    f"triplet_relationship_signal={'relational' in reason}"
                )

                if decision == TripletDecision.SKIP_TRIPLETS:
                    return []

                t_start = time.time()
                try:
                    from app.core.triplet_extractor import TripletRetriever
                    retriever = TripletRetriever(self.tenant_id)
                    results = await retriever.search_triplets(
                        query_embedding=query_embedding_val,
                        kb_ids=kb_ids,
                        top_k=RRF_CANDIDATE_POOL_SIZE,
                        target_sections=target_sections,
                    )
                    elapsed_ms = (time.time() - t_start) * 1000
                    logger.info(f"[TRIPLET_TELEMETRY] triplet_execution_ms={elapsed_ms:.1f} returned_count={len(results)}")
                    return results
                except Exception as e:
                    elapsed_ms = (time.time() - t_start) * 1000
                    logger.warning(f"[TRIPLET_TELEMETRY] Triplet retrieval failed (non-blocking) in {elapsed_ms:.1f}ms: {e}")
                    return []

            # 2. Hybrid (Postgres + Neo4j) Keyword Search
            async def _run_keyword_search(target_sections=None):
                results_cids = []
                try:
                    keywords = getattr(analysis.metadata, "keywords", [])
                    if not keywords:
                        keywords = [w for w in current_query.split() if len(w) > 3]
                    if not keywords:
                        return []

                    # 2a. Postgres ILIKE / Keyword Search on DocumentChunk
                    if self.session_factory:
                        try:
                            from app.modules.knowledge_bases.models import DocumentChunk
                            from sqlalchemy import select, or_, and_
                            from uuid import UUID
                            kw_conditions = [
                                DocumentChunk.tenant_id == UUID(str(self.tenant_id)),
                                DocumentChunk.kb_id.in_([UUID(str(k)) for k in kb_ids])
                            ]
                            kw_clauses = [DocumentChunk.text.ilike(f"%{kw}%") for kw in keywords if len(kw) > 2]
                            if kw_clauses:
                                kw_conditions.append(or_(*kw_clauses))
                                stmt = select(DocumentChunk.id).where(and_(*kw_conditions)).limit(RRF_CANDIDATE_POOL_SIZE)
                                async with self.session_factory() as session:
                                    res = await session.execute(stmt)
                                    pg_ids = [str(r[0]) for r in res.fetchall()]
                                    results_cids.extend(pg_ids)
                        except Exception as pg_err:
                            logger.warning(f"Postgres keyword search warning: {pg_err}")

                    # 2b. Neo4j Cypher Keyword Search
                    if getattr(self, "neo4j_repo", None):
                        try:
                            cypher = """
                            MATCH (kb:KnowledgeBase)-[:HAS_CHUNK]->(c:Chunk)
                            WHERE kb.id IN $kb_ids AND kb.tenant_id = $tenant_id
                            """
                            if target_sections:
                                cypher += " AND c.section IN $target_sections "
                            
                            cypher += """
                            AND any(word IN $keywords WHERE toLower(c.text) CONTAINS toLower(word))
                            RETURN DISTINCT c.id as section_id
                            LIMIT $limit
                            """
                            params = {"kb_ids": kb_ids, "tenant_id": self.tenant_id, "keywords": keywords, "limit": RRF_CANDIDATE_POOL_SIZE}
                            if target_sections:
                                params["target_sections"] = target_sections
                                
                            results = await self.neo4j_repo.execute_read(cypher, params)
                            if results:
                                results_cids.extend([r.get("section_id") for r in results if r.get("section_id")])
                        except Exception as neo_err:
                            logger.warning(f"Neo4j keyword search warning: {neo_err}")

                    # Deduplicate preserving order
                    seen = set()
                    final_kw_cids = []
                    for cid in results_cids:
                        if cid and cid not in seen:
                            seen.add(cid)
                            final_kw_cids.append(cid)
                    return final_kw_cids
                except Exception as e:
                    logger.warning(f"Keyword search failed (non-blocking): {e}")
                    return []

            # 3. pgvector Full-KB Semantic Search
            async def _run_vector_search(target_sections=None):
                try:
                    from app.modules.rag.engines.vector_engine import VectorEngine
                    from app.modules.rag.schemas import RetrievalTask
                    vector_engine = VectorEngine(self.tenant_id, self.neo4j_repo, self.session_factory)
                    
                    dummy_task = RetrievalTask(
                        task_id="full_kb_search",
                        query=current_query,
                        metadata_filters=meta_dict,
                        top_k=RRF_CANDIDATE_POOL_SIZE,
                        target_section_ids=target_sections or []
                    )
                    res = await vector_engine.retrieve(dummy_task, kb_ids)
                    if not target_sections:
                        logger.info(f"[FULL_KB_FALLBACK] Executed broad pgvector search without section restrictions. Returned {len(res)} chunks.")
                    return res
                except Exception as e:
                    logger.warning(f"Vector search failed (non-blocking): {e}")
                    return []

            # 4. Postgres Exact-Match Layer
            async def _run_postgres_exact_match(target_sections=None):
                try:
                    import re
                    from app.modules.rag.schema_utils import ID_REGEX_PATTERN
                    
                    # Extract potential part numbers/IDs from the query
                    potential_ids = re.findall(ID_REGEX_PATTERN, current_query)
                    
                    keywords = getattr(analysis.metadata, "keywords", []) if analysis and getattr(analysis, "metadata", None) else []
                    
                    if not potential_ids and not keywords:
                        return []
                    
                    # Dedup and escape characters for safe regex execution
                    safe_ids = list(set([str(pid).replace("'", "''").replace("\\", "\\\\") for pid in potential_ids]))
                    safe_kws = list(set([str(kw).replace("'", "''").replace("\\", "\\\\") for kw in keywords if len(str(kw)) > 3]))
                    
                    if not safe_ids and not safe_kws:
                        return []
                    
                    from sqlalchemy import select, text
                    from app.modules.knowledge_bases.models import DocumentChunk
                    from uuid import UUID
                    
                    chunk_query = select(DocumentChunk.id, DocumentChunk.kb_id).where(
                        DocumentChunk.tenant_id == self.tenant_id,
                        DocumentChunk.kb_id.in_([UUID(k) if isinstance(k, str) else k for k in kb_ids])
                    )
                    
                    if target_sections:
                        chunk_query = chunk_query.where(DocumentChunk.section.in_(target_sections))
                        
                    # Use Postgres POSIX regex boundary matching for exact substring matches without partial overlap 
                    # \m matches start of word, \M matches end of word. ~* is case-insensitive match
                    regex_conditions = [DocumentChunk.text.op('~*')(f"\\m{pid}\\M") for pid in safe_ids]
                    
                    # For keywords, use simple ILIKE to find partial matches for long phrases
                    ilike_conditions = [DocumentChunk.text.ilike(f"%{kw}%") for kw in safe_kws]
                    
                    from sqlalchemy import or_
                    all_conditions = regex_conditions + ilike_conditions
                    chunk_query = chunk_query.where(or_(*all_conditions)).limit(RRF_CANDIDATE_POOL_SIZE)
                    
                    async with self.session_factory() as session:
                        res = await session.execute(chunk_query)
                        exact_chunks = []
                        for row in res.all():
                            exact_chunks.append({"chunk_id": str(row.id), "source_kb_id": str(row.kb_id)})
                        return exact_chunks
                except Exception as e:
                    logger.warning(f"Exact match search failed (non-blocking): {e}")
                    return []

            # Launch sequentially then concurrently (2-wave design)
            engine_start = time.time()
            
            # WAVE 1
            section_res = await _run_section_ranking()
            original_target_sections = section_res if isinstance(section_res, list) else []
            
            for _retrieval_attempt in range(2 if original_target_sections else 1):
                if _retrieval_attempt == 1:
                    logger.info("[SECTION_TRUST] Post-rerank confidence near-zero. Retrying against full KB.")
                    target_sections = []
                else:
                    target_sections = original_target_sections
                # WAVE 2
                with self._pipe_span("hybrid_search_fanout", metadata={"attempt": _retrieval_attempt + 1}) as fan_sp:
                    triplet_res, keyword_res, vector_res, exact_match_res = await asyncio.gather(
                        _run_triplet_search(target_sections),
                        _run_keyword_search(target_sections),
                        _run_vector_search(target_sections),
                        _run_postgres_exact_match(target_sections),
                        return_exceptions=True
                    )
                    if fan_sp is not None:
                        fan_sp.update(
                            metadata={
                                "triplet_count": len(triplet_res) if not isinstance(triplet_res, Exception) else 0,
                                "keyword_count": len(keyword_res) if not isinstance(keyword_res, Exception) else 0,
                                "vector_count": len(vector_res) if not isinstance(vector_res, Exception) else 0,
                                "exact_count": len(exact_match_res) if not isinstance(exact_match_res, Exception) else 0,
                            }
                        )
                engine_time = time.time() - engine_start

                # Handle exceptions cleanly
                if isinstance(triplet_res, Exception): triplet_res = []
                if isinstance(keyword_res, Exception): keyword_res = []
                if isinstance(vector_res, Exception): vector_res = []
                if isinstance(exact_match_res, Exception): exact_match_res = []

                for name, r in zip(("triplet", "keyword", "vector", "exact"), (triplet_res, keyword_res, vector_res, exact_match_res)):
                    if isinstance(r, Exception):
                        logger.error("Wave 2 %s failed", name, exc_info=r)

                logger.info(f"[RRF_FLOW_MARKER] RRF Sources returned: Graph={len(triplet_res)}, Keyword={len(keyword_res)}, Vector={len(vector_res)}, ExactMatch={len(exact_match_res)}")

                # --- RECIPROCAL RANK FUSION ---
                logger.info("[RRF_FLOW_MARKER] Starting Reciprocal Rank Fusion...")
                fused_scores = {}
                vector_chunk_map = {chunk.chunk_id: chunk for chunk in vector_res}
                for chunk in vector_res:
                    chunk.vector_score = chunk.embedding_similarity
            
                # Graph scoring
                for rank, t in enumerate(triplet_res):
                    cid = t.get("chunk_id")
                    if not cid: continue
                    score = WEIGHT_GRAPH / (RRF_K + rank + 1)
                    fused_scores[cid] = fused_scores.get(cid, 0.0) + score
                    chunk_obj = vector_chunk_map.get(cid)
                    if chunk_obj:
                        chunk_obj.triplet_score = score

                # Keyword scoring
                for rank, cid in enumerate(keyword_res):
                    if not cid: continue
                    score = WEIGHT_KEYWORD / (RRF_K + rank + 1)
                    fused_scores[cid] = fused_scores.get(cid, 0.0) + score
                    chunk_obj = vector_chunk_map.get(cid)
                    if chunk_obj:
                        chunk_obj.keyword_score = score

                # Vector scoring
                for rank, chunk in enumerate(vector_res):
                    cid = chunk.chunk_id
                    score = WEIGHT_VECTOR / (RRF_K + rank + 1)
                    fused_scores[cid] = fused_scores.get(cid, 0.0) + score
                
                # Exact Match scoring
                for rank, c in enumerate(exact_match_res):
                    cid = c.get("chunk_id")
                    if not cid: continue
                    score = WEIGHT_EXACT_MATCH / (RRF_K + rank + 1)
                    fused_scores[cid] = fused_scores.get(cid, 0.0) + score
                    chunk_obj = vector_chunk_map.get(cid)
                    if chunk_obj:
                        chunk_obj.exact_score = score

                logger.info(f"[RRF_FLOW_MARKER] Fusion generated {len(fused_scores)} unique candidates from raw engine feeds. Cutoff TOP_N={TOP_N} will be applied after scoring.")

                # Backfill any triplet/keyword/exact scores on vector_chunk_map items
                for rank, t in enumerate(triplet_res):
                    cid = t.get("chunk_id")
                    if cid and cid in vector_chunk_map:
                        vector_chunk_map[cid].triplet_score = WEIGHT_GRAPH / (RRF_K + rank + 1)
                for rank, cid in enumerate(keyword_res):
                    if cid and cid in vector_chunk_map:
                        vector_chunk_map[cid].keyword_score = WEIGHT_KEYWORD / (RRF_K + rank + 1)
                for rank, c in enumerate(exact_match_res):
                    cid = c.get("chunk_id")
                    if cid and cid in vector_chunk_map:
                        vector_chunk_map[cid].exact_score = WEIGHT_EXACT_MATCH / (RRF_K + rank + 1)

                # Apply SectionRanker boost post-hoc (Deferred to normalization step)
                logger.info(f"[RRF_FLOW_MARKER] Target section IDs from SectionRanker: {section_res}. (Boost deferred to normalization phase)")

                # Apply Domain Keyword Boost post-hoc
                # This ensures that chunks from a KB whose name matches core query entities (like "hike")
                # forcefully outrank generic chunks that happen to score high in Graph/Vector due to boilerplate text.
                domain_boosted_count = 0
                DOMAIN_BOOST_WEIGHT = 2.0  # High weight to ensure explicit domain/document matches override keyword noise from other documents
            
                import re
                def basic_stem(word):
                    if len(word) <= 3: return word
                    if word.endswith('ing') and len(word) > 5: return word[:-3]
                    if word.endswith('es') and len(word) > 4: return word[:-2]
                    if word.endswith('ed') and len(word) > 4: return word[:-2]
                    if word.endswith('s') and len(word) > 3 and not word.endswith('ss'): return word[:-1]
                    if word.endswith('e') and len(word) > 4: return word[:-1]
                    return word

                def get_tokens(text):
                    return [t.lower() for t in re.findall(r'[a-zA-Z0-9]+', text)]

                analyzer_keywords = []
                if isinstance(meta_dict, dict):
                    analyzer_keywords = meta_dict.get("keywords", [])
                else:
                    analyzer_keywords = getattr(meta_dict, "keywords", [])
                    
                from app.modules.rag.scoring.term_frequency import STOPWORDS
                exploded_keywords = set()
                for kw in analyzer_keywords:
                    kw_lower = kw.lower()
                    if kw_lower not in STOPWORDS:
                        exploded_keywords.add(kw_lower)
                    for w in kw.split():
                        clean_w = ''.join(c for c in w if c.isalnum()).lower()
                        if len(clean_w) > 3 and clean_w not in STOPWORDS:
                            exploded_keywords.add(clean_w)
                if not exploded_keywords:
                    exploded_keywords = {w.lower() for w in original_query.split() if len(w) > 4 and w.isalnum() and w.lower() not in STOPWORDS}

                # Dynamically extract and expand acronyms directly from retrieved chunks (< 0.1ms)
                try:
                    from app.modules.rag.orchestrator.fast_query_analyzer import (
                        dynamic_extract_acronyms_from_text,
                        _DYNAMIC_ACRONYM_CACHE
                    )
                    dyn_query_tokens = [
                        w.strip() for w in re.findall(r'[a-zA-Z]+', original_query)
                        if 2 <= len(w.strip()) <= 5 and w.strip().lower() not in STOPWORDS
                    ]
                    if dyn_query_tokens and vector_chunk_map:
                        combined_chunk_text = " \n".join(
                            getattr(rc, "text", "")[:1200] for rc in list(vector_chunk_map.values())[:10]
                        )
                        dyn_extracted = dynamic_extract_acronyms_from_text(dyn_query_tokens, combined_chunk_text)
                        for dyn_ac, dyn_exp_list in dyn_extracted.items():
                            _DYNAMIC_ACRONYM_CACHE[dyn_ac] = dyn_exp_list
                            for dexp in dyn_exp_list:
                                for dew in dexp.split():
                                    dew_c = ''.join(c for c in dew if c.isalnum()).lower()
                                    if len(dew_c) > 2 and dew_c not in STOPWORDS:
                                        exploded_keywords.add(dew_c)
                except Exception as dyn_err:
                    logger.debug(f"[RRF_FLOW] Dynamic chunk acronym extraction skipped: {dyn_err}")

                # 4a. Fetch missing chunks from postgres *BEFORE* Domain Boost
                missing_cids = [cid for cid in fused_scores.keys() if cid not in vector_chunk_map]
            
                if missing_cids and getattr(self, "db", None):
                    from app.modules.knowledge_bases.models import DocumentChunk
                    from sqlalchemy import select
                    from uuid import UUID
                
                    try:
                        uuid_list = []
                        for cid in missing_cids:
                            try:
                                uuid_list.append(UUID(str(cid)))
                            except (ValueError, TypeError):
                                pass
                    
                        if uuid_list:
                            if query_embedding_val:
                                stmt = select(
                                    DocumentChunk,
                                    (1.0 - DocumentChunk.embedding.cosine_distance(query_embedding_val)).label("real_sim")
                                ).where(
                                    DocumentChunk.id.in_(uuid_list),
                                    DocumentChunk.tenant_id == self.tenant_id
                                )
                                result = await self.db.execute(stmt)
                                for row, real_sim in result.all():
                                    c_id = str(row.id)
                                    s3_path = row.metadata_json.get("s3_path") if row.metadata_json else None
                                    rc = RetrievedChunk(
                                        chunk_id=c_id,
                                        text=row.text,
                                        kb_id=str(row.kb_id),
                                        position=row.chunk_index,
                                        embedding_similarity=max(0.0, float(real_sim)),
                                        graph_score=0.0,
                                        hybrid_score=0.0, # Will be set next
                                        vector_score=max(0.0, float(real_sim)),
                                        reason="RRF_MERGE",
                                        source=s3_path or f"DocumentChunk {row.chunk_index}",
                                        s3_path=s3_path,
                                        engine_name="hybrid_rrf",
                                        section="Unknown",
                                        ontology_node=None,
                                        provenance_metadata=row.metadata_json
                                    )
                                    vector_chunk_map[c_id] = rc
                            else:
                                stmt = select(DocumentChunk).where(
                                    DocumentChunk.id.in_(uuid_list),
                                    DocumentChunk.tenant_id == self.tenant_id
                                )
                                result = await self.db.execute(stmt)
                                for row in result.scalars():
                                    c_id = str(row.id)
                                    s3_path = row.metadata_json.get("s3_path") if row.metadata_json else None
                                    rc = RetrievedChunk(
                                        chunk_id=c_id,
                                        text=row.text,
                                        kb_id=str(row.kb_id),
                                        position=row.chunk_index,
                                        embedding_similarity=0.0,
                                        graph_score=0.0,
                                        hybrid_score=0.0,
                                        vector_score=0.0,
                                        reason="RRF_MERGE",
                                        source=s3_path or f"DocumentChunk {row.chunk_index}",
                                        s3_path=s3_path,
                                        engine_name="hybrid_rrf",
                                        section="Unknown",
                                        ontology_node=None,
                                        provenance_metadata=row.metadata_json
                                    )
                                    vector_chunk_map[c_id] = rc
                    except Exception as e:
                        logger.warning(f"Failed to fetch missing postgres chunks before boost: {e}")
                        if hasattr(self.db, "rollback"):
                            if asyncio.iscoroutinefunction(self.db.rollback):
                                await self.db.rollback()
                            else:
                                self.db.rollback()

                # 4b. Fetch doc_priors and Calculate Normalization Components
                W_CHUNK = 0.45
                W_DOC = 0.08
                
                # Fetch doc_priors
                doc_priors = {}
                if getattr(self, "db", None) and query_embedding_val:
                    from app.modules.knowledge_bases.models import KnowledgeBase
                    from sqlalchemy import select
                    from uuid import UUID
                    
                    unique_kb_ids = []
                    for rc in vector_chunk_map.values():
                        if getattr(rc, "kb_id", None):
                            try:
                                kb_uuid = UUID(str(rc.kb_id))
                                if kb_uuid not in unique_kb_ids:
                                    unique_kb_ids.append(kb_uuid)
                            except (ValueError, TypeError):
                                pass
                    
                    if unique_kb_ids:
                        try:
                            stmt = select(
                                KnowledgeBase.id,
                                (1.0 - KnowledgeBase.summary_embedding.cosine_distance(query_embedding_val)).label("doc_sim")
                            ).where(
                                KnowledgeBase.id.in_(unique_kb_ids),
                                KnowledgeBase.tenant_id == self.tenant_id
                            )
                            result = await self.db.execute(stmt)
                            for row in result.all():
                                doc_priors[str(row.id)] = max(0.0, float(row.doc_sim)) if row.doc_sim is not None else 0.0
                        except Exception as e:
                            logger.warning(f"Failed to fetch doc_priors: {e}")
                            if hasattr(self.db, "rollback"):
                                if asyncio.iscoroutinefunction(self.db.rollback):
                                    await self.db.rollback()
                                else:
                                    self.db.rollback()
                
                # Prepare arrays for normalization
                cids = list(fused_scores.keys())
                arr_base = []
                arr_idf = []
                arr_doc = []
                arr_sec = []
                
                target_sections_set = set(section_res) if section_res else set()
                SECTION_BOOST_WEIGHT = 2.0
                
                from app.modules.rag.scoring.term_frequency import get_kb_doc_frequency, idf_discount
                import re
                doc_freq_cache: Dict[str, Dict] = {}
                
                for cid in cids:
                    # Base RRF
                    arr_base.append(fused_scores[cid])
                    
                    # Section Boost
                    chunk_obj = vector_chunk_map.get(cid)
                    c_section = getattr(chunk_obj, "section_id", None) or getattr(chunk_obj, "section", None) if chunk_obj else None
                    sec_val = SECTION_BOOST_WEIGHT if (cid in target_sections_set or c_section in target_sections_set) else 0.0
                    arr_sec.append(sec_val)
                    
                    # IDF Boost and Doc Prior
                    idf_val = 0.0
                    doc_val = 0.0
                    if chunk_obj:
                        kb_id_str = str(getattr(chunk_obj, "kb_id", ""))
                        doc_val = doc_priors.get(kb_id_str, 0.0)
                        
                        chunk_text = getattr(chunk_obj, "text", "").lower()
                        chunk_tokens = set(re.findall(r"[a-z0-9]+", chunk_text))
                        term_matches = exploded_keywords & chunk_tokens
                        
                        if term_matches:
                            doc_freq = {}
                            if kb_id_str and getattr(self, "db", None):
                                if kb_id_str not in doc_freq_cache:
                                    doc_freq_cache[kb_id_str] = await get_kb_doc_frequency(kb_id_str, self.db)
                                doc_freq = doc_freq_cache[kb_id_str]
                            base_idf = sum(idf_discount(t, doc_freq) for t in term_matches)
                            match_count_bonus = min(0.3, 0.03 * len(term_matches))
                            idf_val = base_idf + match_count_bonus
                    
                    arr_idf.append(idf_val)
                    arr_doc.append(doc_val)
                    
                def min_max_norm(arr):
                    if not arr: return arr
                    min_v = min(arr)
                    max_v = max(arr)
                    if max_v == min_v:
                        return [0.0] * len(arr)
                    return [(v - min_v) / (max_v - min_v) for v in arr]
                
                norm_base = min_max_norm(arr_base)
                norm_idf = min_max_norm(arr_idf)
                norm_doc = min_max_norm(arr_doc)
                norm_sec = min_max_norm(arr_sec)
                
                domain_boosted_count = sum(1 for v in arr_idf if v > 0)
                
                # Combine and apply
                for i, cid in enumerate(cids):
                    chunk_obj = vector_chunk_map.get(cid)
                    chunk_text = getattr(chunk_obj, "text", "").lower() if chunk_obj else ""
                    chunk_tokens = set(re.findall(r"[a-z0-9]+", chunk_text))
                    term_matches = exploded_keywords & chunk_tokens
                    
                    fused_scores[cid] = (
                        norm_base[i] 
                        + (W_CHUNK * norm_idf[i]) 
                        + (W_DOC * norm_doc[i]) 
                        + norm_sec[i]
                    )
                    
                    logger.info(
                        f"[RRF_BOOST_DEBUG] chunk_id={cid} term_matches={term_matches} "
                        f"idf_boost={arr_idf[i]:.3f} idf_boost_norm={norm_idf[i]:.3f} "
                        f"doc_prior={arr_doc[i]:.3f} doc_prior_norm={norm_doc[i]:.3f} "
                        f"sec_boost={arr_sec[i]:.3f} sec_boost_norm={norm_sec[i]:.3f} "
                        f"rrf_base={arr_base[i]:.3f} rrf_norm={norm_base[i]:.3f} "
                        f"final_score={fused_scores[cid]:.3f}"
                    )
                
                logger.info(f"[RRF_FLOW_MARKER] Normalization and Boosts applied to {len(cids)} chunks. IDF applied to {domain_boosted_count}.")

                # 4c. Apply Narrative Intent Boost during RRF
                NARRATIVE_BOOST_WEIGHT = 0.03  # Significant boost to ensure narrative chunks stay in top-N window
                narrative_kw_list = ["cause", "event", "phase", "why", "how", "reason", "accident", "analysis", "report", "statement", "damage", "led to", "happen", "occur", "defining"]
                if any(nk in original_query.lower() for nk in narrative_kw_list):
                    narrative_boosted_count = 0
                    for cid in fused_scores.keys():
                        chunk_obj = vector_chunk_map.get(cid)
                        if chunk_obj:
                            pos = getattr(chunk_obj, "position", 99999)
                            if pos < 90000:
                                fused_scores[cid] += NARRATIVE_BOOST_WEIGHT
                                narrative_boosted_count += 1
                    logger.info(f"[RRF_FLOW_MARKER] Narrative Intent Boost applied to {narrative_boosted_count} narrative chunks.")

                # Sort top N chunks with narrative quota preservation when narrative intent is present
                if any(nk in original_query.lower() for nk in narrative_kw_list):
                    narrative_items = []
                    other_items = []
                    for cid, score in sorted(fused_scores.items(), key=lambda x: x[1], reverse=True):
                        chunk_obj = vector_chunk_map.get(cid)
                        pos = getattr(chunk_obj, "position", 99999) if chunk_obj else 99999
                        if pos < 90000:
                            narrative_items.append((cid, score))
                        else:
                            other_items.append((cid, score))
                
                    # Reserve up to TOP_N slots for top narrative items, but max 4
                    num_narrative = min(len(narrative_items), min(4, TOP_N))
                    guaranteed_narrative = narrative_items[:num_narrative]
                    remaining_quota = max(0, TOP_N - len(guaranteed_narrative))
                
                    # Combine remaining narrative and other items by score
                    remaining_candidates = narrative_items[num_narrative:] + other_items
                    remaining_candidates.sort(key=lambda x: x[1], reverse=True)
                
                    sorted_fused = guaranteed_narrative + remaining_candidates[:remaining_quota]
                else:
                    sorted_fused = sorted(fused_scores.items(), key=lambda x: x[1], reverse=True)[:TOP_N]

                top_cids = [cid for cid, score in sorted_fused]
                logger.info(f"[RRF_FLOW_MARKER] Fusion complete. Top {len(top_cids)} chunk IDs selected (Narrative Quota Preserved).")
            
                # Fetch missing chunks from postgres (if any left over)
                final_chunks = []
            
                # Build final chunk list and assign true rrf_score, preserving hybrid_score compatibility
                for rank, (cid, score) in enumerate(sorted_fused):
                    if cid in vector_chunk_map:
                        rc = vector_chunk_map[cid]
                        rc.rrf_score = float(score)
                        # Baseline score before reranking: preserve rank-based hybrid_score for backward compatibility
                        rc.final_relevance_score = float(score)
                        rc.hybrid_score = 0.99 - (rank * 0.01)
                        logger.info(f"[RRF_SCORE] chunk_id={cid} rrf_score={rc.rrf_score:.6f} rank={rank}")
                        final_chunks.append(rc)
                    
                if final_chunks:
                    logger.info(f"RRF successfully aggregated {len(final_chunks)} chunks. Returning early.")
                
                    # === DEEPINFRA RERANKER INTEGRATION ===
                    if getattr(get_settings(), "model_reranker", None) and len(final_chunks) > 1:
                        if (final_chunks[0].rrf_score / (final_chunks[1].rrf_score or 0.001)) > 2.0:
                            logger.info("[RERANK] Clear winner detected in RRF scores (skipped_reranking=true). Skipping LLM reranking.")
                            with self._pipe_span("document_reranking", metadata={"skipped_reranking": True, "candidate_count": len(final_chunks)}):
                                pass
                        else:
                            with self._pipe_span("document_reranking", metadata={"skipped_reranking": False, "candidate_count": len(final_chunks)}) as rr_sp:
                              try:
                                logger.info("[RERANK] Starting DeepInfra LLM Reranking on top RRF chunks...")
                                from app.core.llm.deepinfra_llm import get_llm_client
                                llm = await get_llm_client()
                            
                                # Extract texts
                                doc_texts = [c.text for c in final_chunks]
                            
                                # Call API with explicit timeout
                                reranked_results = await asyncio.wait_for(
                                    llm.rerank_documents(
                                        query=original_query,
                                        documents=doc_texts,
                                        top_n=min(len(doc_texts), getattr(self.settings, "rag_final_chunk_limit", 20)),
                                        model=get_settings().model_reranker,
                                        tenant_id=self.tenant_id,
                                        user_id=user_id
                                    ),
                                    timeout=2.5
                                )
                        
                                # Reorder final_chunks based on reranker results
                                import math
                                new_final_chunks = []
                                seen_cids = set()
                                for rank, r in enumerate(reranked_results):
                                    orig_idx = r.get("original_index")
                                    if orig_idx is not None and orig_idx < len(final_chunks):
                                        chunk = final_chunks[orig_idx]
                                        raw_score = r.get("relevance_score", 0.0)
                                        chunk.reranker_raw_score = float(raw_score) if isinstance(raw_score, (int, float)) else 0.0
                                        if isinstance(raw_score, (int, float)):
                                            if raw_score > 1.0 or raw_score < 0.0:
                                                prob = 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, raw_score))))
                                            else:
                                                prob = raw_score
                                        else:
                                            prob = 0.95 - (rank * 0.01)
                                
                                        normalized_score = max(0.0, min(1.0, float(prob)))
                                        logger.info(f"[RERANKER_DEBUG] rank={rank} cid={chunk.chunk_id} raw_score={raw_score} (type={type(raw_score).__name__}) -> normalized={normalized_score:.4f} len={len(chunk.text) if getattr(chunk, 'text', None) else 0}")
                                        chunk.reranker_score = normalized_score
                                        chunk.final_relevance_score = normalized_score
                                        chunk.hybrid_score = normalized_score
                                        chunk.reason = "LLM_RERANKED"
                                        new_final_chunks.append(chunk)
                                        seen_cids.add(chunk.chunk_id)

                                # Preserving narrative quota: if any narrative chunk (<90000) was in pre-reranked final_chunks but dropped by top_n, preserve it.
                                # Clearly document meaning: Assign narrative chunk a score relative to lowest reranked item so it cannot outrank verified reranked signal.
                                min_reranked_score = min((c.final_relevance_score for c in new_final_chunks), default=0.50)
                                for orig_chunk in final_chunks:
                                    if orig_chunk.chunk_id not in seen_cids and getattr(orig_chunk, "position", 99999) < 90000:
                                        orig_chunk.reason = "LLM_RERANKED_NARRATIVE_PRESERVED"
                                        orig_chunk.reranker_raw_score = None
                                        orig_chunk.reranker_score = None
                                        narrative_score = min_reranked_score * 0.85
                                        orig_chunk.final_relevance_score = narrative_score
                                        orig_chunk.hybrid_score = narrative_score
                                        new_final_chunks.append(orig_chunk)
                                        seen_cids.add(orig_chunk.chunk_id)

                                final_chunks = new_final_chunks
                                if rr_sp is not None:
                                    rr_sp.update(metadata={"reranked_count": len(final_chunks), "fallback_to_rrf": False})
                                logger.info(f"[RERANK] Successfully reranked top {len(final_chunks)} chunks using LLM (Narrative Preserved).")
                              except Exception as e:
                                from app.core.llm.gateway.exceptions import AIGatewayError
                                if isinstance(e, AIGatewayError):
                                    if rr_sp is not None:
                                        rr_sp.set_error(e)
                                    raise
                                if rr_sp is not None:
                                    rr_sp.update(metadata={"fallback_to_rrf": True, "error": sanitize_error(e)})
                                logger.error(f"[RERANK] LLM Reranking failed, falling back to pure RRF: {e}")
                
                    # Check and incorporate parallel SQL results if parallel branch was executed
                    parallel_sql_context = ""
                    if parallel_sql_task:
                        try:
                            p_sql_res = await parallel_sql_task
                            if p_sql_res:
                                parallel_sql_context = f"### Table Analytics Results (Parallel Branch)\n\n{p_sql_res}\n\n"
                                logger.info("[RETRIEVAL_ROUTING] Parallel SQL branch succeeded and merged into evidence.")
                            else:
                                logger.info("[RETRIEVAL_ROUTING] Parallel SQL branch returned 0 rows. Vector evidence will be used exclusively.")
                        except Exception as p_err:
                            logger.warning(f"[RETRIEVAL_ROUTING] Parallel SQL branch encountered error: {p_err}")

                    # Format triplet context from triplet_res
                    triplet_context_str = ""
                    if triplet_res and isinstance(triplet_res, list):
                        try:
                            from app.core.triplet_extractor import TripletRetriever
                            triplet_context_str = TripletRetriever(self.tenant_id).format_triplets_as_context(triplet_res)
                        except Exception as t_err:
                            logger.warning(f"Failed to format triplets as context: {t_err}")

                    # Structured Score Diagnostics
                    rrf_scores_list = [c.rrf_score for c in final_chunks if getattr(c, "rrf_score", None) is not None]
                    reranker_scores_list = [c.reranker_score for c in final_chunks if getattr(c, "reranker_score", None) is not None]
                    final_scores_list = [c.final_relevance_score for c in final_chunks]
                    logger.info(
                        f"[RELEVANCE_SCORE] query_id={original_query[:30]!r} candidate_count={len(final_chunks)} "
                        f"rrf_min={min(rrf_scores_list, default=0.0):.6f} rrf_max={max(rrf_scores_list, default=0.0):.6f} "
                        f"rrf_avg={(sum(rrf_scores_list)/len(rrf_scores_list)) if rrf_scores_list else 0.0:.6f} "
                        f"reranker_min={min(reranker_scores_list, default=0.0):.4f} reranker_max={max(reranker_scores_list, default=0.0):.4f} "
                        f"reranker_avg={(sum(reranker_scores_list)/len(reranker_scores_list)) if reranker_scores_list else 0.0:.4f} "
                        f"final_min={min(final_scores_list, default=0.0):.4f} final_max={max(final_scores_list, default=0.0):.4f} "
                        f"final_avg={(sum(final_scores_list)/len(final_scores_list)) if final_scores_list else 0.0:.4f}"
                    )


                    max_final_score = max(final_scores_list, default=0.0)
                    if _retrieval_attempt == 0 and original_target_sections and max_final_score < 0.05:
                        logger.warning(f"[SECTION_TRUST] Targeted section search yielded max score {max_final_score:.4f} < 0.05. Discarding results and retrying full-KB.")
                        continue
                        

                    # --- DEDUP AND FILTER ---
                    # 0. QUALITY FLOOR (Applied before dedup, no "always keep best chunk" exemption)
                    min_rerank_threshold = getattr(self.settings, "rag_rerank_min_score", 0.0)
                    if min_rerank_threshold > 0.0:
                        before_count = len(final_chunks)
                        final_chunks = [
                            c for c in final_chunks
                            if getattr(c, "final_relevance_score", 0.0) >= min_rerank_threshold
                        ]
                        logger.info(
                            f"[RERANK_FILTER] Applied min score threshold {min_rerank_threshold:.4f}: "
                            f"{before_count} -> {len(final_chunks)} chunks remaining."
                        )

                    # 1. Sort by score
                    final_chunks.sort(key=lambda c: getattr(c, "final_relevance_score", 0.0), reverse=True)
                    
                    # 2. Near-duplicate collapse + score floor
                    deduped_chunks = []
                    seen_chunks = []  # List of (words, chunk)
                    max_score = getattr(final_chunks[0], "final_relevance_score", 0.0) if final_chunks else 0.0
                    for chunk in final_chunks:
                        score = getattr(chunk, "final_relevance_score", 0.0)
                        # Drop extreme noise using relative floor gated by top score
                        absolute_min = self.settings.rag_graph_noise_floor
                        # If the highest score is already low, we must scale down the relative floor 
                        # to avoid collapsing lists where all items score uniformly low.
                        if max_score < absolute_min:
                            floor = max(max_score * 0.02, max_score * 0.05)
                        else:
                            floor = max(absolute_min, max_score * 0.15)
                        if len(deduped_chunks) > 0 and score < floor:
                            logger.info(f"[NOISE_FLOOR_DROP] chunk_id={getattr(chunk, 'chunk_id', 'unknown')} score={score:.4f} floor={floor:.4f}")
                            continue
                            
                        text = getattr(chunk, "text", "") or ""
                        # Scale comparison window down for short chunks
                        compare_len = int(max(50, min(250, len(text) * 0.3)))
                        prefix_text = text[:compare_len]
                        norm_text = "".join(c.lower() for c in prefix_text if c.isalnum() or c.isspace())
                        words = set(norm_text.split())
                        
                        is_dup = False
                        for seen_words, survivor in seen_chunks:
                            if not words or not seen_words:
                                continue
                            overlap = len(words.intersection(seen_words))
                            union = len(words.union(seen_words))
                            if union > 0 and (overlap / union) > 0.75:  # High Jaccard similarity
                                is_dup = True
                                tail = text[compare_len:].strip()
                                if tail:
                                    survivor.text = (getattr(survivor, "text", "") or "") + "\n... " + tail
                                logger.info(f"[DEDUP_MERGE] kept={getattr(survivor, 'chunk_id', 'unknown')} merged_from={getattr(chunk, 'chunk_id', 'unknown')}")
                                break
                                
                        if not is_dup:
                            seen_chunks.append((words, chunk))
                            deduped_chunks.append(chunk)
                            if len(deduped_chunks) >= self.settings.rag_final_chunk_limit:
                                break
                    
                    if deduped_chunks:
                        expanded_chunks = []
                        seen_parents = set()
                        for c in deduped_chunks:
                            meta = getattr(c, "provenance_metadata", None)
                            if not meta and hasattr(c, "metadata"): meta = getattr(c, "metadata", None)
                            
                            if isinstance(meta, dict) and meta.get("parent_text") and meta.get("parent_id"):
                                p_id = meta["parent_id"]
                                if p_id not in seen_parents:
                                    seen_parents.add(p_id)
                                    # Expand context to parent
                                    c.text = meta["parent_text"]
                                    expanded_chunks.append(c)
                            else:
                                expanded_chunks.append(c)
                                
                        budget = 10000  # Conservative budget
                        tokens_so_far = 0
                        final_capped_chunks = []
                        for c in expanded_chunks:
                            toks = len((c.text or "").split())
                            if tokens_so_far + toks > budget and len(final_capped_chunks) > 0:
                                break
                            tokens_so_far += toks
                            final_capped_chunks.append(c)
                            
                        final_chunks = final_capped_chunks
                        logger.info(f"[DEDUP] Trimmed to {len(final_chunks)} unique, high-scoring chunks for prompt assembly (after V2 parent expansion).")
                    # ------------------------

                    rag_context = RAGContext(
                        query=original_query,
                        chunks=final_chunks,
                        entity_mentions={},
                        total_tokens=sum(len(c.text.split()) for c in final_chunks),
                        triplet_context=parallel_sql_context + extractive_context_text + triplet_context_str,
                        triplets=triplet_res,
                        search_type="PARALLEL_HYBRID" if parallel_sql_context else analysis.intent.name
                    )
                
                    # Pre-generation conflict detection
                    with self._pipe_span("conflict_detection", metadata={"chunk_count": len(final_chunks)}) as cf_sp:
                        detector = ConflictDetector()
                        conflict_res = await detector.detect_conflicts(rag_context)
                        if cf_sp is not None:
                            cf_sp.update(metadata={"conflict_found": bool(conflict_res.get("conflict_found"))})
                        if conflict_res.get("conflict_found"):
                            logger.warning(f"Conflict detected in evidence: {conflict_res.get('explanation')}")
                            rag_context.triplet_context += f"\n\n### SYSTEM WARNING: CONFLICTING EVIDENCE DETECTED\n{conflict_res.get('explanation')}\nExplicitly address and resolve this conflict in your response based on the provided snippets."
                    
                    # Telemetry logging
                    TelemetryLogger.log_query(
                        query=original_query,
                        intent=analysis.intent.name,
                        planner_latency=0.0,
                        engine_latency=engine_time,
                        coverage_score=1.0,
                        conflict_found=conflict_res.get("conflict_found", False),
                        token_usage=rag_context.total_tokens,
                        evidence_count=len(final_chunks)
                    )
                    
                    variation_elapsed = time.time() - variation_start_time
                    pipeline_total_elapsed = time.time() - total_pipeline_start
                    logger.info(f"TELEMETRY: Structured query variation {sq_idx + 1} completed in {variation_elapsed:.2f}s")
                    logger.info(f"TELEMETRY: Pipeline total retrieval phase completed in {pipeline_total_elapsed:.2f}s")
                
                    return rag_context
            
            variation_elapsed = time.time() - variation_start_time
            logger.warning(
                "TELEMETRY: Structured query %d yielded no final chunks after %s aggregation in %.2fs. "
                "Moving to next variation.",
                sq_idx + 1,
                "RRF",
                variation_elapsed
            )

        # Fallback to standard router using the first structured query or original query if all fail
        fallback_query = structured_queries[0] if structured_queries else original_query
        logger.warning("All structured queries failed. Falling back to standard router with query: %r", fallback_query)
        with self._pipe_span("standard_router_fallback", input=fallback_query) as fb_rt_sp:
            route_result = await self.router.route_query(fallback_query, tenant_id=str(self.tenant_id), user_id=user_id)
            search_type = route_result.intent
            if fb_rt_sp is not None:
                fb_rt_sp.update(metadata={"intent": search_type.name, "confidence": route_result.confidence})
        
        rewritten_data = route_result.rewritten or {}
        extracted_keywords = rewritten_data.get("keywords", [])
        if extracted_keywords:
            split_keywords = []
            for kw in extracted_keywords:
                for word in kw.split():
                    cleaned = "".join(c for c in word if c.isalnum() or c in "-.")
                    if cleaned:
                        split_keywords.append(cleaned)
            # Fetch dynamic noisy words from database (with caching)
            noisy_words_scores = {}
            now_time = time.time()
            kbs_to_fetch = []
            
            for kbid in kb_ids:
                if kbid in _KB_NOISY_WORDS_CACHE:
                    cached = _KB_NOISY_WORDS_CACHE[kbid]
                    if now_time < cached["expiry"]:
                        for word_data in cached["data"]:
                            word = word_data["word"]
                            score = word_data["score"]
                            noisy_words_scores[word] = max(noisy_words_scores.get(word, 0.0), score)
                        continue
                kbs_to_fetch.append(kbid)
                
            if kbs_to_fetch and self.db:
                try:
                    from sqlalchemy import select
                    from app.modules.knowledge_bases.models import KnowledgeBase
                    
                    stmt = select(KnowledgeBase.id, KnowledgeBase.noisy_words).where(
                        KnowledgeBase.id.in_(kbs_to_fetch),
                        KnowledgeBase.tenant_id == self.tenant_id
                    )
                    res = await self.db.execute(stmt)
                    rows = res.fetchall()
                    
                    for kb_id_val, noisy_words_val in rows:
                        kb_id_str = str(kb_id_val)
                        words_list = noisy_words_val or []
                        _KB_NOISY_WORDS_CACHE[kb_id_str] = {
                            "data": words_list,
                            "expiry": now_time + KB_NOISY_WORDS_CACHE_TTL
                        }
                        for word_data in words_list:
                            word = word_data["word"]
                            score = word_data["score"]
                            noisy_words_scores[word] = max(noisy_words_scores.get(word, 0.0), score)
                except Exception as db_err:
                    logger.error(f"Error fetching noisy words for KBs {kbs_to_fetch}: {db_err}")
            
            # Fail-safe static fallback if no dynamic noisy words are computed/available yet
            if not noisy_words_scores:
                noisy_words_scores = {
                    "report": 0.99, "reports": 0.99,
                    "financial": 0.98,
                    "company": 0.97, "corporation": 0.97, "inc": 0.97,
                    "statement": 0.91, "statements": 0.91,
                    "sheet": 0.91, "sheets": 0.91,
                    "annual": 0.83,
                    "quarter": 0.80, "quarters": 0.80,
                    "period": 0.75, "periods": 0.75,
                    "months": 0.70,
                    "ended": 0.65,
                    "form": 0.60,
                    "10-q": 0.55, "10-k": 0.55,
                    "disclose": 0.50, "disclosed": 0.50, "disclosures": 0.50,
                    "performance": 0.45,
                    "item": 0.40, "items": 0.40,
                    "apple": 0.30, "aapl": 0.30
                }

            # 1. ENTITY PROTECTION: Extract all entities from the route result to protect them
            entities_to_protect = set()
            for entity in (rewritten_data.get("entities", []) + getattr(route_result, "requested_entities", [])):
                for part in str(entity).split():
                    cleaned_part = "".join(c for c in part if c.isalnum() or c in "-.").lower()
                    if cleaned_part:
                        entities_to_protect.add(cleaned_part)

            # 2. NOISY WORD CANDIDATE DETECTION & SCORES COLLECTION
            noisy_candidates = []
            for idx, k in enumerate(split_keywords):
                k_lower = k.lower()
                # Keyword is a noise candidate ONLY if it exists in score map and is NOT protected as an entity
                if k_lower in noisy_words_scores and k_lower not in entities_to_protect:
                    noisy_candidates.append((idx, k_lower, noisy_words_scores[k_lower]))

            # 3. TOP-3 NOISY-WORD REMOVAL: Rank candidates by noise score and remove top 3
            # Sort by score in descending order (highest noise first)
            noisy_candidates.sort(key=lambda x: x[2], reverse=True)
            to_remove_indices = {candidate[0] for candidate in noisy_candidates[:3]}

            filtered_keywords = [
                k for idx, k in enumerate(split_keywords)
                if idx not in to_remove_indices
            ]

            # 4. FAIL-SAFE FALLBACK: If the list is empty after filtering, restore original keywords
            if not filtered_keywords:
                filtered_keywords = split_keywords

            extracted_keywords = list(dict.fromkeys(filtered_keywords))
        
        logger.info(f" Query Router selected strategy: {search_type.name} (Confidence: {route_result.confidence})")
        if extracted_keywords:
            logger.info(f" Query Rewriter extracted keywords: {extracted_keywords}")





        # Old Table Analytics block removed since it is now executed before RRF

        # STAGE 0.6: HYBRID CONTEXT INJECTION (Extractive DB + Vector Search)
        extractive_context_text = ""
        if search_type in [SearchType.EXTRACTIVE, SearchType.CHUNK_SEARCH]:
            logger.info("   -> Checking Extractive DB for any structured identifiers matching the query.")
            try:
                # We do not use a hardcoded list of entities anymore.
                # Instead of string-matching valid_entities, we let the ExtractiveEngine do a dynamic lookup
                # across all available entity types in the DB that might match the query keywords!
                from .extractive_engine import ExtractiveEngine
                engine = ExtractiveEngine(self.db, str(self.tenant_id))
                
                from sqlalchemy import text
                kb_ids_formatted = "','".join(kb_ids)
                stmt = text(
                    f"SELECT DISTINCT de.entity_type, de.entity_value, de.page_number, de.entity_status, kb.name AS kb_name "
                    f"FROM document_entities de "
                    f"JOIN knowledge_bases kb ON de.document_id = kb.id "
                    f"WHERE de.document_id IN ('{kb_ids_formatted}')"
                )
                
                result = await self.db.execute(stmt)
                db_entities = result.fetchall()
                
                matched_types = set()
                
                authoritative_entities_list = []
                q_lower = query.lower()
                
                logger.info(f"   [DEBUG] q_lower: '{q_lower}'")
                logger.info(f"   [DEBUG] fetched {len(db_entities)} rows from DB")
                
                for row in db_entities:
                    e_type = row.entity_type.lower().replace('_', ' ')
                    e_type_normalized = row.entity_type.lower().replace(' ', '_')
                    logger.info(f"   [DEBUG] checking row: type='{e_type}', val='{row.entity_value}'")
                    
                    is_requested = False
                    if route_result and route_result.requested_entities:
                        is_requested = any(req.lower() == e_type_normalized for req in route_result.requested_entities)
                        
                    if is_requested or e_type in q_lower or str(row.entity_value).lower() in q_lower:
                        logger.info(f"   [DEBUG] MATCHED: {e_type}")
                        matched_types.add(e_type)
                        trust_score = 1.0 if row.entity_status == "VERIFIED" else 0.8
                        authoritative_entities_list.append({
                            "entity_type": row.entity_type,
                            "value": row.entity_value,
                            "source": row.kb_name,
                            "page": row.page_number,
                            "confidence": trust_score
                        })
                
                if authoritative_entities_list:
                    logger.info(f"   -> Found {len(authoritative_entities_list)} authoritative structured entities.")
                    
                    # Deterministic completeness check based on intent
                    requested_entities = route_result.requested_entities or []
                    req_set = {str(r).lower().replace(' ', '_') for r in requested_entities}
                    found_set = {str(mt).lower().replace(' ', '_') for mt in matched_types}
                    
                    if req_set:
                        missing_entities = req_set - found_set
                        if not missing_entities:
                            is_complete = True
                        else:
                            is_complete = False
                            logger.info(f"   -> Missing requested entities: {missing_entities}")
                    else:
                        # Fallback if LLM didn't specify requested_entities
                        is_complete = False
                        
                    is_group_match = route_result is not None and bool(route_result.requested_groups)
                    if is_complete or (is_group_match and len(authoritative_entities_list) > 0):
                        logger.info("   -> Structured DB satisfies intent (complete or group match). EARLY EXIT.")
                        return RAGContext(
                            query=query,
                            chunks=[],
                            entity_mentions={},
                            total_tokens=0,
                            triplet_context="",
                            search_type=search_type.name,
                            authoritative_entities=authoritative_entities_list
                        )
                    else:
                        logger.info("   -> Structured DB partially satisfies query. Proceeding to Hybrid Vector Search.")
                        # We do NOT inject this into the triplet context. It will be system-injected in service.py
                        search_type = SearchType.CHUNK_SEARCH
                        # We must attach it to the pipeline context state so it can be passed up
                        # We can store it in a local variable and pass it to RAGContext later
                else:
                    search_type = SearchType.CHUNK_SEARCH
                
            except Exception as e:
                logger.error(f"   -> Extractive Engine failed: {e}. Falling back to standard vector search.", exc_info=True)
                search_type = SearchType.CHUNK_SEARCH








        # STAGE 0.7: GRAPH EXACT MATCHING & HIERARCHY TRAVERSAL
        hierarchy_context = ""
        if search_type in [SearchType.EXTRACTIVE, SearchType.CHUNK_SEARCH] and route_result and route_result.requested_entities:
            logger.info("   -> Checking Neo4j Graph for Exact Matches and Hierarchy.")
            try:
                structured_ids = route_result.requested_entities
                
                for sid in structured_ids:
                    # Query Neo4j for node and its subgraph (HAS_SECTION, HAS_TEXT, HAS_TABLE)
                    cypher = """
                    MATCH (root {tenant_id: $tenant_id, id: $sid})
                    OPTIONAL MATCH path = (root)-[:HAS_SECTION|HAS_SUBSECTION|HAS_TEXT|HAS_TABLE|HAS_ROW|HAS_IDENTIFIER*0..3]->(leaf)
                    RETURN root, collect(nodes(path)) as descendants
                    """
                    results = await self.neo4j_repo.execute_read(cypher, {"sid": sid})
                    if results:
                        for res in results:
                            root_node = res.get("root", {})
                            if root_node:
                                hierarchy_context += f"\n--- Exact Match: {root_node.get('title', sid)} ---\n"
                                hierarchy_context += f"Type: {root_node.get('type')}\n"
                                if root_node.get('content'):
                                    hierarchy_context += f"{root_node.get('content')}\n"
                                    
                            descendants = res.get("descendants", [])
                            for path_nodes in descendants:
                                if path_nodes:
                                    for d in path_nodes:
                                        if d.get("id") != root_node.get("id"):
                                            d_type = d.get('type', '')
                                            d_title = d.get('title', '')
                                            d_content = d.get('content', '')
                                            if d_title or d_content:
                                                hierarchy_context += f"[{d_type}] {d_title}: {d_content}\n"
                
                if hierarchy_context:
                    logger.info("   -> Exact match found in graph. Returning Graph Context directly.")
                    return RAGContext(
                        query=query,
                        chunks=[],
                        entity_mentions={},
                        total_tokens=0,
                        triplet_context=f"### Structural Graph Hierarchy\n\n{hierarchy_context}",
                        search_type=search_type.name,
                        authoritative_entities=authoritative_entities_list if 'authoritative_entities_list' in locals() else []
                    )
            except Exception as e:
                logger.error(f"   -> Graph Exact Match failed: {e}")

        # Dynamically adjust retrieval parameters based on the chosen strategy



        if search_type == SearchType.RECENT_EMAILS:
            logger.info("   -> Optimizing for RECENT_EMAILS: Bypassing vector search, fetching latest directly from Neo4j.")
            neo_query = """
            MATCH (kb:KnowledgeBase)-[:HAS_CHUNK]->(c:Chunk)-[:EXTRACTED_FROM]->(e:Email)
            WHERE kb.id IN $kb_ids AND kb.tenant_id = $tenant_id
            RETURN c.id as chunk_id, c.text as text, c.position as position, c.kb_id as kb_id, e.date as email_date, e.subject as source
            ORDER BY e.date DESC
            LIMIT 10
            """
            try:
                results = await self.neo4j_repo.execute_read(
                    neo_query,
                    {
                        "kb_ids": kb_ids, 
                        "tenant_id": self.tenant_id
                    },
                )
                if results:
                    chunks = []
                    for idx, res in enumerate(results):
                        chunks.append(RetrievedChunk(
                            chunk_id=res["chunk_id"],
                            text=f"Date: {res['email_date']}\nSubject: {res['source']}\nBody: {res['text']}",
                            kb_id=res["kb_id"],
                            position=res["position"],
                            embedding_similarity=1.0,
                            graph_score=1.0,
                            hybrid_score=1.0 - (idx * 0.01),
                            reason="RECENT_EMAIL",
                            source=res["source"]
                        ))
                    
                    return RAGContext(
                        query=query, 
                        chunks=chunks, 
                        entity_mentions={}, 
                        total_tokens=len(" ".join([c.text for c in chunks]).split()) * 1.5,
                        personal_memories=[],
                        search_type=search_type.name
                    )
            except Exception as e:
                logger.error(f" Failed to fetch recent emails: {e}")
                pass

        if search_type == SearchType.CHUNK_SEARCH:



            max_depth = 0  # No graph expansion needed for direct facts; pure vector



            logger.info("   -> Optimizing for CHUNK_SEARCH: Disabling graph expansion.")



        elif search_type == SearchType.GRAPH_SUMMARY:



            top_k = 20  # Broader initial sweep for summary



            max_tokens = max_tokens + 1000  # Expand token budget



            logger.info("   -> Optimizing for GRAPH_SUMMARY: Expanding top_k and token budget.")



        elif search_type == SearchType.CHAIN_OF_THOUGHT:



            max_depth = max(max_depth, 3)  # Deeper traversal for complex reasoning



            logger.info("   -> Optimizing for CHAIN_OF_THOUGHT: Increasing graph expansion depth.")



        elif search_type == SearchType.MEMORY_ONLY:



            # For memory-only queries, we prioritize consolidated triplets from chat



            top_k = 5



            max_depth = 1



            logger.info("   -> Optimizing for MEMORY_ONLY: Targeting consolidated chat facts.")



        elif search_type == SearchType.ENTITY_CONNECTION:



            max_depth = max(max_depth, 2)



            top_k = 20 # Broader search to find the bridge



            logger.info("   -> Optimizing for ENTITY_CONNECTION: Broadening search for relationship paths.")



        elif search_type == SearchType.SOCIAL:



            # For social interactions, we don't need many chunks, but we want to allow conversation



            top_k = 1



            max_depth = 0



            logger.info("   -> Optimizing for SOCIAL: Enabling conversational mode.")







        # STEP 1: GENERATE QUERY EMBEDDING



        logger.debug("Step 1: Generating query embedding...")



        if 'analysis' in locals() and analysis and analysis.metadata and analysis.metadata.query_embedding:
            query_embedding = analysis.metadata.query_embedding
            emb_tokens = emb_tokens if ('emb_tokens' in locals() and isinstance(locals().get('emb_tokens'), int)) else 10
        else:
            from app.core.embeddings import EmbeddingGenerator
            query_embedding, emb_tokens = await EmbeddingGenerator.generate_embedding_with_usage(query, is_query=True)



        logger.debug(f" Query embedding generated ({len(query_embedding)} dims)")







        # STEP 1.5: PERSONAL MEMORY RETRIEVAL (Phase 5  Feature-Flagged)



        personal_memories = []



        if self.settings.use_personal_memory and user_id:



            try:



                from app.core.memory.personalization import PersonalMemoryService



                pm_service = PersonalMemoryService(self.tenant_id)



                personal_memories = await pm_service.get_relevant_memories(



                    user_id=user_id,



                    query_embedding=query_embedding,



                    top_k=3



                )



                if personal_memories:



                    logger.info(f" Retrieved {len(personal_memories)} personal memories for user {user_id[:8]}")



            except Exception as e:



                logger.warning(f" Personal memory retrieval failed (non-blocking): {e}")







        # STEP 2: RETRIEVE SEED CHUNKS (SEMANTIC SIMILARITY)



        logger.info(f"Step 2: Retrieving top-{top_k} seed chunks for KBs {kb_ids}...")



        seed_chunks = await self._retrieve_seed_chunks(
            kb_ids=kb_ids,
            query_embedding=query_embedding,
            top_k=top_k,
            query=query,
            exact_terms=extracted_keywords,
        )



        



        if not seed_chunks:



            # DIAGNOSTIC: Check if any chunks exist at all



            all_chunks_query = "MATCH (kb:KnowledgeBase)-[:HAS_CHUNK]->(c) WHERE kb.id IN $kb_ids AND kb.tenant_id = $tenant_id RETURN count(c) as count"



            count_res = await self.neo4j_repo.execute_read(



                all_chunks_query, 



                {"kb_ids": kb_ids, "tenant_id": self.tenant_id}



            )



            chunk_count = count_res[0]["count"] if count_res else 0



            



            logger.warning(f" No seed chunks found! Total chunks in DB for this KB: {chunk_count}")



            



            # If it's a SOCIAL query, we don't fail, we just continue to allow conversational response



            if search_type == SearchType.SOCIAL:



                logger.info(" Continuing with empty context for SOCIAL query.")



                return RAGContext(



                    query=query, 



                    chunks=[], 



                    entity_mentions={}, 



                    total_tokens=0,



                    personal_memories=personal_memories,



                    search_type=search_type.name



                )







            return RAGContext(



                query=query, 



                chunks=[], 



                entity_mentions={}, 



                total_tokens=0,



                personal_memories=personal_memories,



                search_type=search_type.name



            )







        logger.info(f" Retrieved {len(seed_chunks)} seed chunks")







        # STEP 3: EXPAND VIA GRAPH (MULTI-HOP)



        logger.debug(f"Step 3: Expanding graph (max_depth={max_depth})...")



        seed_chunk_ids = {chunk["chunk_id"] for chunk in seed_chunks}



        expanded_chunks = await self._expand_via_graph(
            seed_chunk_ids=seed_chunk_ids,
            kb_ids=kb_ids,
            max_depth=max_depth,
        )

        # STEP 3.5: BULK RESOLVE & FILTER GRAPH-EXPANDED CHUNKS BEFORE SCORING/SELECTION
        expanded_chunks = await self._bulk_resolve_and_filter_chunks(expanded_chunks)

        logger.info(
            f" Graph expansion: {len(seed_chunk_ids)} seed  {len(expanded_chunks)} total resolved chunks"
        )

        # STEP 4: SCORE AND RANK (HYBRID SCORING)
        logger.debug("Step 4: Scoring and ranking chunks...")

        scored_chunks = await self._score_chunks(
            seed_chunks=seed_chunks,
            expanded_chunks=expanded_chunks,
            query_embedding=query_embedding,
            search_type=search_type,
        )

        logger.info(f" Scored {len(scored_chunks)} chunks")

        # Retrieve and inject reconstructed tables matching query keywords
        try:
            table_chunks = await self._retrieve_reconstructed_tables(
                keywords=extracted_keywords,
                kb_ids=kb_ids
            )
            if table_chunks:
                logger.info(f"   -> Injecting {len(table_chunks)} reconstructed tables into context.")
                scored_chunks.extend(table_chunks)
                # Sort scored_chunks again by hybrid_score descending
                scored_chunks.sort(key=lambda x: x.hybrid_score, reverse=True)
        except Exception as e:
            logger.error(f"Failed to inject reconstructed tables: {e}", exc_info=True)







        # STEP 5: SELECT CONTEXT (TOKEN BUDGET)



        logger.debug(f"Step 5: Selecting context (token_budget={max_tokens})...")



        context_chunks = self._select_context(



            scored_chunks=scored_chunks,



            max_tokens=max_tokens,



        )
        
        # Ensure zero empty/unresolved chunks consume context slots
        context_chunks = [c for c in context_chunks if c.text and c.text.strip()]



        logger.info(



            f" Selected {len(context_chunks)} chunks for context "



            f"({context_chunks[-1].hybrid_score:.3f} - {context_chunks[0].hybrid_score:.3f} score range)"



        )







        # STEP 6: EXTRACT ENTITY MENTIONS



        logger.debug("Step 6: Extracting entity mentions...")



        entity_mentions = await self._extract_entity_mentions(



            chunk_ids={chunk.chunk_id for chunk in context_chunks}



        )



        logger.info(f" Extracted {len(entity_mentions)} unique entities")







        # STEP 7: TRIPLET RETRIEVAL (Phase 4A & Phase 2 - Dynamically Gated)
        # Enriches context with knowledge graph relationships
        triplet_context = ""

        if self.settings.use_triplet_extraction:
            from app.modules.rag.orchestrator.triplet_decision import decide_triplet_retrieval, TripletDecision
            f_decision, f_reason = decide_triplet_retrieval(
                query=query,
                analysis=analysis if 'analysis' in locals() else None,
                has_graph_data=True
            )
            logger.info(
                f"[TRIPLET_DECISION_FALLBACK] triplet_decision={f_decision.value} "
                f"triplet_decision_reason={f_reason}"
            )
            if f_decision != TripletDecision.SKIP_TRIPLETS:
                try:
                    from app.core.triplet_extractor import TripletRetriever
                    retriever = TripletRetriever(self.tenant_id)
                    relevant_triplets = await retriever.search_triplets(
                        query_embedding=query_embedding,
                        kb_ids=kb_ids,
                        top_k=self.settings.triplet_retrieval_top_k,
                    )
                    if relevant_triplets:
                        triplet_context = retriever.format_triplets_as_context(relevant_triplets)
                        logger.info(f" Retrieved {len(relevant_triplets)} relevant triplets")
                except Exception as e:
                    logger.warning(f"Fallback triplet retrieval failed (non-blocking): {e}")








        # STEP 5.5: BULK RESOLVE CHUNK DETAILS (text, kb_id, position, source)
        # Expanded chunks start with empty text; pgvector chunks lack source field in Postgres.
        needed_chunk_ids = [c.chunk_id for c in context_chunks]
        if needed_chunk_ids:
            # 1. Bulk query from PostgreSQL to fetch full chunk texts, kb_ids, and indices
            if self.db:
                try:
                    from sqlalchemy import select
                    from app.modules.knowledge_bases.models import DocumentChunk, KnowledgeBase
                    uuid_chunk_ids = []
                    for cid in needed_chunk_ids:
                        if not cid.startswith("table-"):
                            try:
                                uuid_chunk_ids.append(UUID(cid))
                            except ValueError:
                                pass
                                
                    stmt = select(DocumentChunk, KnowledgeBase.parsed_path, KnowledgeBase.name, KnowledgeBase.s3_path).outerjoin(
                        KnowledgeBase, DocumentChunk.kb_id == KnowledgeBase.id
                    ).where(DocumentChunk.id.in_(uuid_chunk_ids))
                    res = await self.db.execute(stmt)
                    
                    db_chunks = {}
                    for db_c, parsed_path, kb_name, s3_path in res.all():
                        db_chunks[str(db_c.id)] = (db_c, parsed_path, kb_name, s3_path)
                    
                    for chunk in context_chunks:
                        if chunk.chunk_id in db_chunks:
                            db_c, parsed_path, kb_name, s3_path = db_chunks[chunk.chunk_id]
                            if not chunk.text:
                                chunk.text = db_c.text or ""
                            if not chunk.kb_id:
                                chunk.kb_id = str(db_c.kb_id)
                            if chunk.position == 0:
                                chunk.position = db_c.chunk_index
                                
                            # Overwrite default "DocumentChunk X" source with actual filename
                            if not chunk.source or str(chunk.source).startswith("DocumentChunk"):
                                chunk.source = s3_path or kb_name or chunk.source
                                chunk.s3_path = s3_path
                                
                            if parsed_path:
                                if parsed_path.endswith(".html"):
                                    chunk.content_type = "text/html"
                                elif parsed_path.endswith(".md"):
                                    chunk.content_type = "text/markdown"
                                else:
                                    chunk.content_type = "text/plain"
                except Exception as db_err:
                    logger.error(f"Failed to bulk fetch chunk details from PostgreSQL: {db_err}")

            # 2. Bulk query from Neo4j to fetch source metadata and fallback values
            try:
                neo_query = """
                MATCH (c:Chunk {tenant_id: $tenant_id})
                WHERE c.id IN $chunk_ids
                OPTIONAL MATCH (kb:KnowledgeBase {tenant_id: $tenant_id})-[:HAS_CHUNK]->(c)
                RETURN c.id as chunk_id, c.text as text, c.kb_id as kb_id, c.position as position, COALESCE(kb.s3_path, c.source, kb.name) as source, kb.parsed_path as parsed_path, kb.s3_path as s3_path
                """
                neo_res = await self.neo4j_repo.execute_read(neo_query, {
                    "chunk_ids": needed_chunk_ids,
                    "tenant_id": self.tenant_id
                })
                neo_chunks = {r["chunk_id"]: r for r in neo_res}
                
                for chunk in context_chunks:
                    if chunk.chunk_id in neo_chunks:
                        n_c = neo_chunks[chunk.chunk_id]
                        if not chunk.text and n_c.get("text"):
                            chunk.text = n_c["text"]
                        if not chunk.kb_id and n_c.get("kb_id"):
                            chunk.kb_id = n_c["kb_id"]
                        if chunk.position == 0 and n_c.get("position") is not None:
                            chunk.position = n_c["position"]
                        neo_source = n_c.get("source")
                        kb_name = self._kb_metadata.get(chunk.kb_id, {}).get("name") if chunk.kb_id else None
                        s3_path = n_c.get("s3_path")
                        if not neo_source or str(neo_source).startswith("DocumentChunk"):
                            chunk.source = s3_path or kb_name or neo_source
                        else:
                            chunk.source = neo_source
                        chunk.s3_path = s3_path
                        parsed_path = n_c.get("parsed_path")
                        if parsed_path:
                            if parsed_path.endswith(".html"):
                                chunk.content_type = "text/html"
                            elif parsed_path.endswith(".md"):
                                chunk.content_type = "text/markdown"
                            else:
                                chunk.content_type = "text/plain"

            except Exception as neo_err:
                logger.error(f"Failed to bulk fetch chunk details from Neo4j: {neo_err}")


        # Calculate total tokens in context



        total_tokens = sum(



            len(chunk.text.split()) * 1.3 for chunk in context_chunks



        )  # Rough estimate



        if triplet_context:



            total_tokens += len(triplet_context.split()) * 1.3







        # Merge Hybrid Context
        final_triplet_context = triplet_context or ""
        if 'extractive_context_text' in locals() and extractive_context_text:
            final_triplet_context = extractive_context_text + final_triplet_context
            

            
        return RAGContext(

            query=query,



            chunks=context_chunks,



            entity_mentions=entity_mentions,



            total_tokens=int(total_tokens),



            triplet_context=final_triplet_context,



            triplets=relevant_triplets if 'relevant_triplets' in locals() else None,

            search_type=search_type.name,

            authoritative_entities=authoritative_entities_list if 'authoritative_entities_list' in locals() else None,

            personal_memories=personal_memories,

            query_embedding_tokens=emb_tokens

        )







    async def _retrieve_seed_chunks(
        self,
        kb_ids: List[str],
        query_embedding: List[float],
        top_k: int,
        query: Optional[str] = None,
        exact_terms: Optional[List[str]] = None,
    ) -> List[Dict]:
        """
        Retrieve top-k chunks by embedding similarity.
        Uses PostgreSQL pgvector if available, with a resilient fallback to Neo4j.
        """
        candidate_limit = max(top_k * 3, 45)
        # Extract exact terms (numbers >= 4 digits, alphanumeric >= 5 chars) from query for hybrid search/boosting
        if exact_terms is None:
            exact_terms = []
            if query:
                import re
                numbers = re.findall(r'\b\d{4,}\b', query)
                exact_terms.extend(numbers)
                alphanumeric = re.findall(r'\b[A-Za-z0-9\-\.]{5,}\b', query)
                for item in alphanumeric:
                    if item not in exact_terms:
                        exact_terms.append(item)

        # ============= STRATEGY 1: POSTGRESQL PGVECTOR =============
        if self.db:
            try:
                from sqlalchemy import select, and_, or_
                from app.modules.knowledge_bases.models import DocumentChunk

                from app.core.config import get_settings
                settings = get_settings()
                # Set ef_search for this transaction to optimize recall/speed tradeoff
                await self.db.execute(text(f"SET LOCAL hnsw.ef_search = {int(settings.hnsw_ef_search)}"))
                
                # Query using pgvector cosine_distance operator
                stmt = (
                    select(
                        DocumentChunk.id,
                        DocumentChunk.text,
                        DocumentChunk.chunk_index,
                        DocumentChunk.kb_id,
                        DocumentChunk.metadata_json,
                        (1.0 - DocumentChunk.embedding.cosine_distance(query_embedding)).label("similarity")
                    )
                    .where(
                        and_(
                            DocumentChunk.tenant_id == UUID(self.tenant_id),
                            DocumentChunk.kb_id.in_([UUID(kb_id) for kb_id in kb_ids])
                        )
                    )
                    .order_by(DocumentChunk.embedding.cosine_distance(query_embedding).asc())
                    .limit(candidate_limit)
                )

                result = await self.db.execute(stmt)
                rows = result.fetchall()

                pg_chunks = []
                retrieved_ids = set()

                for row in rows:
                    similarity = float(row.similarity)
                    if similarity >= self.settings.similarity_min_threshold:
                        chunk_id = str(row.id)
                        retrieved_ids.add(chunk_id)
                        
                        chunk_text = row.text or ""
                        if row.metadata_json:
                            row_id_attr = f' row_id="{row.metadata_json.get("row_id")}"' if row.metadata_json.get("row_id") else ""
                            chunk_text += f"\n<ROW_DATA{row_id_attr}>\n{json.dumps(row.metadata_json, indent=2)}\n</ROW_DATA>"
                        
                        # Apply keyword boost if term matches
                        weight = 1.0
                        boosted_similarity = similarity
                        if exact_terms:
                            STOPWORDS = {"how", "has", "had", "have", "from", "across", "the", "and", "for", "with", "this", "that", "what", "who", "whom", "which", "where", "when", "why", "been", "were", "was", "are", "their", "them", "they", "than", "then", "into", "onto", "your", "mine", "some", "more", "most", "each", "both", "either", "neither", "about", "above", "after", "again", "against", "all", "any", "are", "arent", "because", "before", "being", "below", "between", "but", "down", "during", "each", "few", "further", "here", "just", "more", "once", "only", "other", "our", "out", "over", "same", "should", "some", "such", "than", "then", "there", "these", "this", "those", "through", "under", "until", "very", "were", "what", "when", "where", "which", "while", "with", "you", "your", "yours", "yourself"}
                            matching_terms = [t for t in exact_terms if t.lower() not in STOPWORDS]
                            if matching_terms and any(term.lower() in chunk_text.lower() for term in matching_terms):
                                boosted_similarity = similarity + 0.15
                                weight = 1.2

                        pg_chunks.append({
                            "chunk_id": chunk_id,
                            "text": chunk_text,
                            "position": row.chunk_index,
                            "kb_id": str(row.kb_id),
                            "embedding": None,
                            "similarity": boosted_similarity,
                            "weight": weight,
                            "source": None
                        })

                # --- KEYWORD EXACT MATCH SEARCH (HYBRID FALLBACK) ---
                if exact_terms:
                    conditions = []
                    for term in exact_terms:
                        conditions.append(DocumentChunk.text.ilike(f"%{term}%"))
                    
                    if conditions:
                        stmt_kw = (
                            select(
                                DocumentChunk.id,
                                DocumentChunk.text,
                                DocumentChunk.chunk_index,
                                DocumentChunk.kb_id,
                                DocumentChunk.metadata_json,
                                (1.0 - DocumentChunk.embedding.cosine_distance(query_embedding)).label("similarity")
                            )
                            .where(
                                and_(
                                    DocumentChunk.tenant_id == UUID(self.tenant_id),
                                    DocumentChunk.kb_id.in_([UUID(kb_id) for kb_id in kb_ids]),
                                    or_(*conditions)
                                )
                            )
                            .limit(candidate_limit)
                        )
                        
                        res_kw = await self.db.execute(stmt_kw)
                        rows_kw = res_kw.fetchall()
                        
                        added_count = 0
                        for row in rows_kw:
                            chunk_id = str(row.id)
                            if chunk_id not in retrieved_ids:
                                retrieved_ids.add(chunk_id)
                                chunk_text = row.text or ""
                                if row.metadata_json:
                                    row_id_attr = f' row_id="{row.metadata_json.get("row_id")}"' if row.metadata_json.get("row_id") else ""
                                    chunk_text += f"\n<ROW_DATA{row_id_attr}>\n{json.dumps(row.metadata_json, indent=2)}\n</ROW_DATA>"
                                raw_sim = float(row.similarity) if row.similarity else 0.4
                                pg_chunks.append({
                                    "chunk_id": chunk_id,
                                    "text": chunk_text,
                                    "position": row.chunk_index,
                                    "kb_id": str(row.kb_id),
                                    "embedding": None,
                                    "similarity": raw_sim + 0.05,
                                    "weight": 1.05,
                                    "source": None
                                })
                                retrieved_ids.add(chunk_id)
                                added_count += 1
                        if added_count > 0:
                            logger.info(f" Exact keyword search fetched {added_count} additional matching chunks")

                logger.info(f" PostgreSQL pgvector/keyword retrieved {len(pg_chunks)} seed chunks")
                if pg_chunks:
                    pg_chunks.sort(key=lambda x: x["similarity"], reverse=True)
                    return pg_chunks[:candidate_limit]

                logger.warning(" No chunks met similarity threshold in PostgreSQL. Falling back to Neo4j...")
            except Exception as pg_err:
                logger.error(f" PostgreSQL pgvector search failed: {pg_err}. Falling back to Neo4j...", exc_info=True)

        # ============= STRATEGY 2: NEO4J VECTOR FALLBACK =============
        query_neo = """
        MATCH (kb:KnowledgeBase)
        WHERE kb.id IN $kb_ids AND kb.tenant_id = $tenant_id
        MATCH (kb)-[:HAS_CHUNK]->(c:Chunk)
        WHERE c.embedding IS NOT NULL AND size(c.embedding) = $dimension
        RETURN c.id as chunk_id, c.text as text, c.position as position, c.kb_id as kb_id, c.embedding as embedding, coalesce(c.weight, 1.0) as weight, COALESCE(kb.s3_path, c.source, kb.name) as source
        LIMIT 1000
        """

        try:
            results = await self.neo4j_repo.execute_read(
                query_neo,
                {
                    "kb_ids": kb_ids, 
                    "tenant_id": self.tenant_id,
                    "dimension": EmbeddingGenerator.get_dimension()
                },
            )

            if not results:
                logger.warning(f" No chunks found for KBs {kb_ids} in Neo4j.")
                return []

            for res in results[:3]:
                logger.info(f" Found chunk in Neo4j: {res['text'][:50]}... (Dim: {len(res['embedding'])})")

            # Compute similarities
            chunks_with_similarity = []
            for result in results:
                similarity = EmbeddingGenerator.cosine_similarity(
                    query_embedding, result["embedding"]
                )
                
                # Check for exact terms matching
                weight = result.get("weight", 1.0)
                if exact_terms:
                    chunk_text = result["text"] or ""
                    STOPWORDS = {"how", "has", "had", "have", "from", "across", "the", "and", "for", "with", "this", "that", "what", "who", "whom", "which", "where", "when", "why", "been", "were", "was", "are", "their", "them", "they", "than", "then", "into", "onto", "your", "mine", "some", "more", "most", "each", "both", "either", "neither", "about", "above", "after", "again", "against", "all", "any", "are", "arent", "because", "before", "being", "below", "between", "but", "down", "during", "each", "few", "further", "here", "just", "more", "once", "only", "other", "our", "out", "over", "same", "should", "some", "such", "than", "then", "there", "these", "this", "those", "through", "under", "until", "very", "were", "what", "when", "where", "which", "while", "with", "you", "your", "yours", "yourself"}
                    matching_terms = [t for t in exact_terms if t.lower() not in STOPWORDS]
                    if matching_terms and any(term.lower() in chunk_text.lower() for term in matching_terms):
                        similarity = similarity + 0.05
                        weight = 1.15

                chunks_with_similarity.append(
                    {
                        "chunk_id": result["chunk_id"],
                        "text": result["text"],
                        "position": result["position"],
                        "kb_id": result["kb_id"],
                        "embedding": result["embedding"],
                        "similarity": similarity,
                        "weight": weight,
                        "source": result.get("source"),
                    }
                )

            # Sort by similarity, return top-k
            sorted_chunks = sorted(
                [c for c in chunks_with_similarity if c["similarity"] >= self.settings.similarity_min_threshold],
                key=lambda x: x["similarity"],
                reverse=True
            )
            
            if chunks_with_similarity:
                max_score = max(c["similarity"] for c in chunks_with_similarity)
                logger.info(f" Max similarity score found in Neo4j: {max_score:.4f} (Threshold: {self.settings.similarity_min_threshold})")
            else:
                logger.warning(" No chunks found in Neo4j (with embeddings) for this Knowledge Base.")

            return sorted_chunks[:candidate_limit]

        except Exception as e:
            logger.error(f" Failed to retrieve seed chunks via Neo4j: {e}")
            return []

    class AmbiguousTableError(Exception):
        pass

    def _disambiguate_tables(self, query: str, candidates: list) -> any:
        from app.modules.rag.schema_utils import calculate_schema_overlap_score
        
        scored = []
        for kb in candidates:
            dataset_schema = getattr(kb, "dataset_schema", None)
            categorical_values = getattr(kb, "categorical_values", None)
            name = getattr(kb, "name", None)
            
            overlap = calculate_schema_overlap_score(query, dataset_schema, categorical_values, name)
            scored.append((overlap, kb))
            
        scored.sort(reverse=True, key=lambda x: x[0])
        
        if not scored:
            return None
            
        best_score = scored[0][0]
        
        if best_score == (0, 0):
            logger.warning(f"Disambiguation failed: No query terms overlap with any candidate KBs ({[k.name for k in candidates]})")
            raise self.AmbiguousTableError(f"No table matches query terms.")
            
        # Check for ties at the top score
        top_scorers = [item for item in scored if item[0] == best_score]
        if len(top_scorers) > 1:
            logger.warning(f"Disambiguation tied between: {[k[1].name for k in top_scorers]} with score {best_score}")
            # If there was no decisive categorical tie-breaker, raise ambiguity
            raise self.AmbiguousTableError(f"Ambiguous tables for query. Could not decisively pick between {[k[1].name for k in top_scorers]}. Please clarify your query.")
            
        return scored[0][1]

    async def _execute_table_analytics(self, query: str, kb_ids: list[str], target_kb_id: Optional[str] = None) -> Optional[str]:
        """
        Text-to-JSON Structured Query Planner.
        Uses LLM to convert natural language query into a JSON AST, executes it securely, and returns results.
        """
        from sqlalchemy import text
        import json
        import time
        import os
        import uuid
        from app.modules.knowledge_bases.models import AnalyticsQueryLog as TableQueryLog
        
        debug_mode = os.environ.get("DEBUG_ANALYTICS", "False").lower() == "true"
        trace_log = []
        if debug_mode:
            trace_log.append(f"User Query:\n{query}\n\nIntent:\nTABLE_ANALYTICS\n")
            
        t_start = time.perf_counter()
        ast = {}
        query_str = "SQL Generation Failed"
        rows_count = 0

        async def log_attempt(status_rows: int = 0):
            try:
                log_record = TableQueryLog(
                    tenant_id=uuid.UUID(str(self.tenant_id)),
                    kb_id=uuid.UUID(str(kb_ids[0])) if kb_ids else None,
                    query_text=query,
                    intent_json=ast,
                    generated_sql=query_str,
                    rows_returned=status_rows,
                    execution_time_ms=int((time.perf_counter() - t_start) * 1000)
                )
                self.db.add(log_record)
                await self.db.commit()
            except Exception as db_err:
                logger.error(f"Failed to save AnalyticsQueryLog: {db_err}")
                if self.db:
                    await self.db.rollback()
        
        # 1. Fetch schema, name, parsed_path AND s3_path for target KBs
        import uuid
        kb_param_dict = {f"kb_{i}": uuid.UUID(str(k)) for i, k in enumerate(kb_ids)}
        kb_param_dict["tenant_id"] = uuid.UUID(str(self.tenant_id))
        kb_in_str = ", ".join([f":kb_{i}" for i in range(len(kb_ids))])
        kb_query = f"SELECT id, name, dataset_schema, categorical_values, parsed_path, s3_path, source, description FROM knowledge_bases WHERE id IN ({kb_in_str}) AND tenant_id = :tenant_id;"
        result = await self.db.execute(text(kb_query), kb_param_dict)
        kb_rows = result.all()
        
        if not kb_rows:
            await log_attempt(0)
            return None
            
        if target_kb_id:
            logger.info(f"Using pre-pinned target_kb_id: {target_kb_id}")
            kb_rows = [r for r in kb_rows if str(r.id) == target_kb_id]
            kb_ids = [target_kb_id]
            
            if not kb_rows:
                logger.warning(f"Target KB {target_kb_id} not found in database. Aborting.")
                await log_attempt(0)
                return None

        t_kb_check_start = time.time()

        # --- STAGE 1.5: FILE/SCHEMA-LEVEL ROUTING GATE ---
        tabular_llm_calls = 0
        skipped_router = False
        router_result = None
        matched_kb_ids = []

        cache_key = (query.strip().lower(), tuple(sorted(str(k) for k in kb_ids)))
        now_time = time.time()

        # Short-circuit check
        if target_kb_id:
            logger.info(f"Router short-circuit: target_kb_id pre-pinned ({target_kb_id}). Skipping router LLM call.")
            skipped_router = True
            matched_kb_ids = [target_kb_id]
            router_result = {"matches": [{"kb_id": target_kb_id, "field_mapping_confidence": "exact"}], "no_match": False}
        elif len(kb_rows) == 1:
            single_id = str(kb_rows[0].id)
            logger.info(f"Router short-circuit: Single candidate KB in scope ({single_id}). Skipping router LLM call.")
            skipped_router = True
            matched_kb_ids = [single_id]
            router_result = {"matches": [{"kb_id": single_id, "field_mapping_confidence": "exact"}], "no_match": False}
        elif cache_key in _ROUTER_DECISION_CACHE and (now_time - _ROUTER_DECISION_CACHE[cache_key][0]) < _ROUTER_CACHE_TTL_SECONDS:
            logger.info(f"Router short-circuit: TTL cache hit for query '{query[:30]}...'. Skipping router LLM call.")
            skipped_router = True
            _, router_result = _ROUTER_DECISION_CACHE[cache_key]

        if router_result is None:
            def _build_router_prompt(manifest, query_str):
                return f"""You are a file-routing classifier for a retrieval pipeline. Given a user query and a list of candidate data sources, decide which source(s), if any, the query is actually asking about.

Rules:
- Match on semantic and lexical overlap between the query's entities/fields (e.g. "SL.NO", "employee ID", "HSN code") and each source's column/header names AND sampled_values. If the query asks for a specific value (e.g. 'South' or 'Alice') and it appears in a source's sampled_values, that is a strong indicator of a match. Do not assume a match just because a source is the only one of its type.
- If the query references a field/entity that does not appear in ANY candidate's schema or sampled_values, return "no_match": true for all -- do not force a guess.
- If multiple sources plausibly match, rank them by field-name overlap and return the top match(es), not just the first one found.
- Never silently substitute a different field name (e.g. mapping "SL.NO" to "row_id") unless the source's schema has no closer alternative AND you flag it explicitly in "field_mapping_confidence".

Candidates:
{json.dumps(manifest, indent=2)}

Query: "{query_str}"

Respond ONLY as JSON:
{{
  "matches": [
    {{
      "kb_id": "...",
      "filename": "...",
      "confidence": 0.9,
      "matched_field": "the column/header you believe corresponds to the query's target field, or null if none",
      "field_mapping_confidence": "exact | inferred | none"
    }}
  ],
  "no_match": false
}}"""

            from app.modules.rag.pandas_engine import normalize_query_text
            query = normalize_query_text(query)
            from app.modules.rag.schema_utils import get_schema_columns
            from app.core.parquet_ingester import ParquetIngester
            candidate_manifest = []
            for r in kb_rows:
                ds = getattr(r, 'dataset_schema', None)
                cv = getattr(r, 'categorical_values', None)
                cols = get_schema_columns(ds, cv)
                if not cols and getattr(r, 'description', '') == 'excel_parquet':
                    dataset_name = getattr(r, 'parsed_path', None) or getattr(r, 'name', None)
                    if dataset_name:
                        active_sheets = ParquetIngester.get_active_datasets(dataset_name)
                        all_sheet_cols = []
                        try:
                            import pyarrow.parquet as pq
                            for sp in active_sheets:
                                try:
                                    schema = pq.read_schema(sp)
                                    for cn in schema.names:
                                        if cn not in all_sheet_cols and cn != '_sheet_name':
                                            all_sheet_cols.append(cn)
                                except Exception as e:
                                    logger.warning(f"Failed to read parquet schema for manifest: {e}")
                        except Exception as imp_err:
                            logger.warning(f"Failed importing pyarrow: {imp_err}")
                        if all_sheet_cols:
                            cols = all_sheet_cols

                sampled_vals = cv or {}
                candidate_manifest.append({
                    "kb_id": str(r.id),
                    "filename": r.name,
                    "source_type": getattr(r, 'description', None) or getattr(r, 'source', None),
                    "columns": cols,
                    "sampled_values": sampled_vals,
                    "schema_known": bool(cols or getattr(r, 'dataset_schema', None))
                })

            router_prompt = _build_router_prompt(candidate_manifest, query)
            tabular_llm_calls += 1
            router_response = await self.llm_client.generate_cloud(
                prompt=router_prompt,
                system_prompt="You are a file-routing classifier. Return ONLY JSON.",
                temperature=0.0,
                max_tokens=1000,
                enable_thinking=False
            )

            try:
                import re
                json_match = re.search(r'```json\s*(\{.*?\})\s*```', router_response, re.DOTALL)
                clean_json = json_match.group(1) if json_match else router_response[router_response.find('{'):router_response.rfind('}')+1]
                router_result = json.loads(clean_json)
            except Exception as e:
                logger.error(f"Failed to parse router JSON: {e}")
                router_result = {"no_match": True, "matches": []}

            # PASS 2 (Fallback Sampling)
            if router_result.get("no_match", False) and any(not c["schema_known"] for c in candidate_manifest):
                logger.info("Router found no match, running Pass 2 schema inference...")
                unknown_kbs = [c["kb_id"] for c in candidate_manifest if not c["schema_known"]]
                inferred_schemas = {}
                for ukb_id in unknown_kbs:
                    kb_param_dict_2 = {"tenant_id": uuid.UUID(str(self.tenant_id)), "kb_0": uuid.UUID(ukb_id)}
                    sample_query = "SELECT row_data FROM document_table_rows WHERE kb_id = :kb_0 AND tenant_id = :tenant_id LIMIT 50;"
                    result_2 = await self.db.execute(text(sample_query), kb_param_dict_2)
                    rows = result_2.scalars().all()
                    if rows:
                        all_keys = set()
                        for row in rows:
                            all_keys.update(row.keys())
                        inferred_schemas[ukb_id] = list(all_keys)
                        
                if inferred_schemas:
                    for c in candidate_manifest:
                        if c["kb_id"] in inferred_schemas:
                            c["columns"] = inferred_schemas[c["kb_id"]]
                            c["schema_known"] = True
                    
                    router_prompt = _build_router_prompt(candidate_manifest, query)
                    tabular_llm_calls += 1
                    router_response = await self.llm_client.generate_cloud(
                        prompt=router_prompt,
                        system_prompt="You are a file-routing classifier. Return ONLY JSON.",
                        temperature=0.0,
                        max_tokens=1000,
                        enable_thinking=False
                    )
                    try:
                        json_match = re.search(r'```json\s*(\{.*?\})\s*```', router_response, re.DOTALL)
                        clean_json = json_match.group(1) if json_match else router_response[router_response.find('{'):router_response.rfind('}')+1]
                        router_result = json.loads(clean_json)
                    except Exception as e:
                        logger.error(f"Failed to parse Pass 2 router JSON: {e}")
                        router_result = {"no_match": True, "matches": []}

            # Cache router decision
            if router_result:
                _ROUTER_DECISION_CACHE[cache_key] = (now_time, router_result)

        # Evaluate Router Result
        all_excel_rows = [r for r in kb_rows if getattr(r, 'description', '') == 'excel_parquet']
        if not matched_kb_ids:
            if router_result.get("no_match", False) or not router_result.get("matches"):
                if all_excel_rows:
                    logger.info("Router returned no_match, but excel_parquet KB(s) exist. Bypassing router rejection and proceeding to PandasQueryEngine.")
                    matched_kb_ids = [str(r.id) for r in all_excel_rows]
                else:
                    logger.info("Router determined no table match. Falling back to standard pipeline.")
                    await log_attempt(0)
                    return None
            else:
                matched_kb_ids = [m["kb_id"] for m in router_result.get("matches", []) if m.get("field_mapping_confidence", "none") != "none"]
                if not matched_kb_ids and all_excel_rows:
                    logger.info("Router found matches with low confidence, but excel_parquet KB(s) exist. Bypassing to PandasQueryEngine.")
                    matched_kb_ids = [str(r.id) for r in all_excel_rows]
                elif not matched_kb_ids:
                    logger.info("Router found matches but field mapping confidence was 'none'. Aborting SQL path.")
                    await log_attempt(0)
                    return None

        logger.info(
            f"TELEMETRY: _execute_table_analytics routing complete in {time.perf_counter() - t_start:.2f}s | "
            f"llm_calls={tabular_llm_calls}, skipped_router={skipped_router}"
        )

        # Re-assign kb_rows
        # If all candidate KBs are excel_parquet spreadsheets, preserve all of them so DuckDB searches across all attached spreadsheets
        all_are_excel = all(getattr(r, 'description', '') == 'excel_parquet' for r in kb_rows)
        if all_are_excel:
            excel_kb_rows = [r for r in kb_rows if getattr(r, 'description', '') == 'excel_parquet']
            non_excel_rows = []
        else:
            kb_rows = [r for r in kb_rows if str(r.id) in matched_kb_ids]
            kb_ids = matched_kb_ids  # Fix: ensure downstream SQL params use the filtered list
            excel_kb_rows = [r for r in kb_rows if getattr(r, 'description', '') == 'excel_parquet']
            non_excel_rows = [r for r in kb_rows if getattr(r, 'description', '') != 'excel_parquet']
        
        routing_context_list = []
        for m in router_result.get("matches", []):
            if m.get("matched_field") and m.get("kb_id") in matched_kb_ids:
                routing_context_list.append(f"For '{m.get('filename')}', use column '{m.get('matched_field')}'. (confidence: {m.get('field_mapping_confidence')})")
        
        routing_context_str = "\n".join(routing_context_list)
        from app.core.parquet_ingester import ParquetIngester
        kb_names = {str(r.id): r.name for r in kb_rows}

        # 1.5. HYBRID PANDAS ENGINE ROUTING FOR SPREADSHEET (PARQUET) FILES
        logger.info(
            f"KB-type resolution took {time.time() - t_kb_check_start:.3f}s "
            f"before parquet detection (target_kb_id={target_kb_id if 'target_kb_id' in locals() else None})"
        )
        
        if excel_kb_rows:
            logger.info(f" {len(excel_kb_rows)} excel_parquet KB(s) detected! Resolving local parquet via ParquetIngester.")
            from .pandas_engine import PandasQueryEngine
            active_paths = []
            valid_excel_rows = []
            for ekb in excel_kb_rows:
                dataset_name = getattr(ekb, 'parsed_path', None) or getattr(ekb, 'name', None)
                if dataset_name:
                    sheet_paths = ParquetIngester.get_active_datasets(dataset_name)
                    if sheet_paths:
                        for sp in sheet_paths:
                            logger.info(f" Resolved sheet parquet for {ekb.name}: {sp}")
                            active_paths.append(sp)
                            valid_excel_rows.append(ekb)
                    else:
                        p = ParquetIngester.get_active_dataset(dataset_name)
                        if p:
                            logger.info(f" Resolved parquet for {ekb.name}: {p}")
                            active_paths.append(p)
                            valid_excel_rows.append(ekb)
                        else:
                            logger.warning(f" No active parquet found for dataset_name={dataset_name!r}")

            if active_paths:
                engine = PandasQueryEngine(active_paths[0], all_dataset_paths=active_paths)
                query_str = "PANDAS PandasQueryEngine.execute_query"
                
                async def _query_single_sheet(ekb, path):
                    try:
                        res = await engine.execute_query(
                            query, 
                            path, 
                            dataset_schema=getattr(ekb, 'dataset_schema', None), 
                            categorical_values=getattr(ekb, 'categorical_values', None)
                        )
                        if res and "No valid spreadsheet" not in res and "No records matched" not in res and "0 rows" not in res.lower():
                            lines = [line.strip() for line in res.strip().split('\n') if line.strip()]
                            has_valid_val = any(not line.endswith(': NULL') and not line.endswith(': null') and ': ' in line for line in lines)
                            if has_valid_val or not any(': NULL' in line for line in lines):
                                kb_label = ekb.name or path
                                return f"[Source: {kb_label}]\n{res}"
                            else:
                                logger.info(f" Dataset {ekb.name} ({path}) returned only NULL placeholder values.")
                        else:
                            logger.info(f" Dataset {ekb.name} ({path}) returned 0 matching rows or empty.")
                    except Exception as csv_err:
                        logger.error(f"PandasQueryEngine failed for {path}: {csv_err}", exc_info=True)
                    return None

                sheet_tasks = [_query_single_sheet(ekb, path) for ekb, path in zip(valid_excel_rows, active_paths)]
                raw_results = await asyncio.gather(*sheet_tasks)
                all_csv_results = [r for r in raw_results if r]

                if all_csv_results:
                    await log_attempt(len(all_csv_results))
                    return "\n\n".join(all_csv_results)
                else:
                    return f"No records matched your query across {len(valid_excel_rows)} attached spreadsheets."
            else:
                logger.warning(" No active parquet files resolved for excel_parquet KBs. Cannot answer tabular query.")
            await log_attempt(0)
            return None

        # Fall through to SQL path for non-spreadsheet knowledge bases
        dataset_schema = {}
        for r in non_excel_rows or kb_rows:
            if r.dataset_schema:
                dataset_schema.update(r.dataset_schema)
                
        parsed_path = non_excel_rows[0].parsed_path if non_excel_rows else kb_rows[0].parsed_path
        source = non_excel_rows[0].source if non_excel_rows else kb_rows[0].source
        # Fallback to standard SQL generation over document_table_rows
        if not dataset_schema:
            kb_param_dict = {f"kb_{i}": uuid.UUID(str(k)) for i, k in enumerate(kb_ids)}
            kb_param_dict["tenant_id"] = uuid.UUID(str(self.tenant_id))
            kb_in_str = ", ".join([f":kb_{i}" for i in range(len(kb_ids))])
            sample_query = f"SELECT row_data FROM document_table_rows WHERE kb_id IN ({kb_in_str}) AND tenant_id = :tenant_id LIMIT 300;"
            result = await self.db.execute(text(sample_query), kb_param_dict)
            rows = result.scalars().all()
            if rows:
                dataset_schema = {}
                all_keys = set()
                for row in rows:
                    all_keys.update(row.keys())
                
                import re
                for k in all_keys:
                    vals = [row[k] for row in rows if k in row and row[k] is not None and str(row[k]).strip() != ""]
                    if not vals:
                        dataset_schema[k] = "string"
                        continue
                        
                    # 0. Check identifier columns
                    if re.search(r'\b(id|code|sku|number|no|ref|key)\b', k, re.IGNORECASE):
                        dataset_schema[k] = "string"
                        continue

                    # 1. Check boolean
                    unique_vals = set(str(v).lower().strip() for v in vals)
                    if unique_vals.issubset({"true", "false", "yes", "no", "t", "f"}):
                        dataset_schema[k] = "boolean"
                        continue
                        
                    # 2. Check numeric, currency, and percentage
                    has_currency_symbols = False
                    has_percentage_symbols = False
                    is_integer_all = True
                    cleaned_values = []
                    non_empty_count = 0
                    numeric_count = 0
                    
                    for val in vals:
                        val_str = str(val).strip()
                        if not val_str or val_str.lower() in ["na", "n/a", "none", "null", "-", ""]:
                            continue
                            
                        non_empty_count += 1
                        is_neg = False
                        if val_str.startswith("(") and val_str.endswith(")"):
                            is_neg = True
                            val_str = val_str[1:-1].strip()
                            
                        if any(c in val_str for c in ["$", "\u20ac", "\u00a3", "\u20b9"]):
                            has_currency_symbols = True
                            val_str = re.sub(r'[\$\u20ac\u00a3\u20b9]', '', val_str).strip()
                            
                        if "%" in val_str:
                            has_percentage_symbols = True
                            val_str = val_str.replace("%", "").strip()

                        # Strip common ordinal suffixes like st, nd, rd, th from numbers
                        val_str = re.sub(r'(?<=\d)(st|nd|rd|th)\b', '', val_str, flags=re.IGNORECASE)
                            
                        if "," in val_str:
                            if "." in val_str:
                                val_str = val_str.replace(",", "")
                            else:
                                parts = val_str.split(",")
                                if len(parts) > 1 and all(len(p) == 3 for p in parts[1:]):
                                    val_str = val_str.replace(",", "")
                                elif len(parts) == 2 and len(parts[1]) != 3:
                                    val_str = val_str.replace(",", ".")
                                else:
                                    val_str = val_str.replace(",", "")
                                    
                        if is_neg:
                            val_str = "-" + val_str
                            
                        try:
                            num_val = float(val_str)
                            cleaned_values.append(num_val)
                            numeric_count += 1
                            if not num_val.is_integer():
                                is_integer_all = False
                        except ValueError:
                            pass
                            
                    is_numeric_candidate = (non_empty_count > 0 and (numeric_count / non_empty_count) >= 0.9)
                    if is_numeric_candidate and cleaned_values:
                        if has_currency_symbols:
                            dataset_schema[k] = "currency"
                        elif has_percentage_symbols:
                            dataset_schema[k] = "percentage"
                        elif is_integer_all:
                            dataset_schema[k] = "integer"
                        else:
                            dataset_schema[k] = "float"
                        continue
                        
                    # 3. Check datetime
                    try:
                        if all(re.search(r'[-/:]', str(v)) for v in vals):
                            import pandas as pd
                            for v in vals:
                                pd.to_datetime(v)
                            dataset_schema[k] = "datetime"
                            continue
                    except Exception:
                        pass
                        
                    dataset_schema[k] = "string"
            else:
                return None
                
        # 2. Ask LLM to generate JSON AST
        t_ast_start = time.perf_counter()
        prompt = f"""You are a Structured Query Planner. Convert the user's natural language query into a JSON Abstract Syntax Tree (AST) for tabular analytics.

AVAILABLE COLUMNS & TYPES:
{json.dumps(dataset_schema, indent=2)}

ROUTING CONTEXT:
{routing_context_str}

<user_query>
{query}
</user_query>

INSTRUCTIONS:
Return ONLY valid JSON matching this schema with no reasoning or markdown fences:
{{
  "operation": "string", // MUST be one of: "COUNT", "AVG", "MAX", "MIN", "SUM", "GROUP", "SORT", "FILTER", "ERROR"
  "target_field": "string | null", // The field to aggregate or target, or null
  "filters": [
    {{
      "field": "string", // The exact column name
      "operator": "string", // MUST be one of: "=", "!=", ">", "<", ">=", "<=", "ILIKE", "LIKE". Use ILIKE for case-insensitive substring/regex matches.
      "value": "string | number" // The value to compare.
    }}
  ],
  "group_by": "string | null", // Field to group by
  "sort_by": "string | null", // Field to sort by
  "sort_dir": "string", // "ASC" or "DESC"
  "difference_fields": ["string", "string"] | null, // Exactly two fields to compute difference/subtraction, or null
  "limit": 50 // Integer limit
}}

CRITICAL RULES:
1. If the query asks for "Which country has the highest/lowest X" or "Which country has the maximum/minimum X", do NOT use operations "MAX", "MIN" or "AVG". Instead, use operation "SORT" with target_field=null, sort_by="X", sort_dir="DESC" (for highest/max) or "ASC" (for lowest/min), and set limit=1. This ensures the engine returns the complete row including the country name, rather than just the number.
2. For rank queries, e.g., "Which country is ranked 5th?", use operation "FILTER" with a filter on "rank" equal to 5 (or "5th").
3. For comparisons, e.g., "Compare the Economy (E1) scores of Somalia and Yemen", use "FILTER" with a filter on "country" matching "Somalia" and "Yemen".
4. Always use exact column names matching the AVAILABLE COLUMNS list. Do not invent columns.
5. If the query asks for a difference/comparison between two columns (e.g., 'greatest difference between X and Y'), do NOT use sort_by. Instead, set 'difference_fields': ['X', 'Y'], 'sort_dir': 'DESC', 'operation': 'SORT', 'limit': 1.
6. For queries asking for the average, sum, minimum, or maximum of a subset of top/bottom ranked records (e.g., 'average of the top 5', 'sum of the bottom 10'), set 'operation' to the aggregate ("AVG", "SUM", etc.), 'target_field' to the field to aggregate, 'sort_by' to the rank or sort field (e.g. 'rank' or 'total'), 'sort_dir' to "DESC" (for top/highest) or "ASC" (for bottom/lowest), and 'limit' to the number of records (e.g., 5 or 10).
7. If the query requires a multi-stage or nested sort/filter (e.g., 'Among the top 10, which one has the lowest X'), do not generate a JSON AST. Instead, return a JSON with "operation": "ERROR" and "target_field": "Nested operations not supported".
"""

        generated_ast_str = await self.llm_client.generate_cloud(
            prompt=prompt,
            system_prompt="You are a Structured Query Planner. Return only JSON.",
            temperature=0.0,
            max_tokens=4000,
            enable_thinking=False
        )
        
        import re
        try:
            # Extract JSON block even if there is a <think> tag
            json_match = re.search(r'```json\s*(\{.*?\})\s*```', generated_ast_str, re.DOTALL)
            if json_match:
                clean_json = json_match.group(1)
            else:
                # Fallback to finding the first { and last }
                start_idx = generated_ast_str.find('{')
                end_idx = generated_ast_str.rfind('}')
                if start_idx != -1 and end_idx != -1:
                    clean_json = generated_ast_str[start_idx:end_idx+1]
                else:
                    clean_json = generated_ast_str
            ast = json.loads(clean_json)
            
            # Reject relative queries and nested sorts
            relative_terms = ["immediately after", "ranked after", "immediately before", "ranked before", "ranked immediately", "next to"]
            if any(term in query.lower() for term in relative_terms):
                await log_attempt(0)
                return "Validation Error: Relative ranking queries cannot be resolved via static SQL filters."

            if ast.get("operation") == "ERROR":
                await log_attempt(0)
                return f"Validation Error: {ast.get('target_field', 'Unsupported query structure')}"
        except Exception as e:
            logger.error(f" Failed to parse JSON AST: {e} - String: {generated_ast_str}")
            return None
            
        t_ast_gen = time.perf_counter() - t_ast_start
        logger.info(f" Structured Query AST: {json.dumps(ast)}")
        if debug_mode:
            trace_log.append(f"Generated AST:\n{json.dumps(ast, indent=2)}\n")
        
        # 2.5 AST Validation Layer
        t_val_start = time.perf_counter()
        operation = str(ast.get("operation", "FILTER")).upper()
        target_field = ast.get("target_field")
        
        valid_operations = {"COUNT", "AVG", "MAX", "MIN", "SUM", "GROUP", "SORT", "FILTER"}
        if operation not in valid_operations:
            await log_attempt(0)
            return f"Validation Error: Unsupported operation '{operation}'."
            
        numeric_types = ["float", "integer", "currency", "percentage"]
        if operation in ["AVG", "MAX", "MIN", "SUM"]:
            if not target_field:
                await log_attempt(0)
                return f"Validation Error: Operation '{operation}' requires a target_field."
            if target_field not in dataset_schema:
                await log_attempt(0)
                return f"Validation Error: Field '{target_field}' does not exist in this dataset."
            if dataset_schema[target_field] not in numeric_types:
                # Dynamically check if the values in database are actually numeric
                try:
                    import re
                    kb_param_dict = {f"kb_{i}": uuid.UUID(str(k)) for i, k in enumerate(kb_ids)}
                    kb_param_dict["tenant_id"] = uuid.UUID(str(self.tenant_id))
                    kb_param_dict["field"] = target_field
                    kb_in_str = ", ".join([f":kb_{i}" for i in range(len(kb_ids))])
                    sample_query = f"SELECT row_data->>:field as val FROM document_table_rows WHERE kb_id IN ({kb_in_str}) AND tenant_id = :tenant_id LIMIT 20;"
                    sample_res = await self.db.execute(text(sample_query), kb_param_dict)
                    sample_vals = [r.val for r in sample_res.all() if r.val is not None and str(r.val).strip() != ""]
                    if sample_vals:
                        non_empty_count = 0
                        numeric_count = 0
                        for val in sample_vals:
                            val_str = str(val).strip()
                            if not val_str or val_str.lower() in ["na", "n/a", "none", "null", "-", ""]:
                                continue
                            non_empty_count += 1
                            if val_str.startswith("(") and val_str.endswith(")"):
                                val_str = "-" + val_str[1:-1].strip()
                            val_str = re.sub(r'[\$\u20ac\u00a3\u20b9]', '', val_str).strip()
                            val_str = val_str.replace("%", "").strip()
                            val_str = val_str.replace(",", "")
                            try:
                                float(val_str)
                                numeric_count += 1
                            except ValueError:
                                pass
                        if non_empty_count > 0 and (numeric_count / non_empty_count) >= 0.9:
                            dataset_schema[target_field] = "float"
                except Exception as e:
                    logger.error(f"Dynamic numeric validation check failed: {e}")

            if dataset_schema[target_field] not in numeric_types:
                await log_attempt(0)
                return f"Validation Error: {operation} cannot be applied to string field '{target_field}'"
                
        if operation == "GROUP":
            group_by = ast.get("group_by")
            if not group_by or group_by not in dataset_schema:
                await log_attempt(0)
                return f"Validation Error: Unknown or missing group_by field '{group_by}'."
                
        sort_by = ast.get("sort_by")
        if sort_by and sort_by not in dataset_schema:
            await log_attempt(0)
            return f"Validation Error: Unknown sort_by field '{sort_by}'."
            
        diff_fields = ast.get("difference_fields")
        if diff_fields:
            if not isinstance(diff_fields, list) or len(diff_fields) != 2:
                await log_attempt(0)
                return "Validation Error: 'difference_fields' must be an array of exactly 2 fields."
            for f in diff_fields:
                if f not in dataset_schema:
                    await log_attempt(0)
                    return f"Validation Error: Field '{f}' in 'difference_fields' does not exist in this dataset."
                if dataset_schema[f] not in numeric_types:
                    await log_attempt(0)
                    return f"Validation Error: Field '{f}' in 'difference_fields' is not numeric."

        for f in ast.get("filters", []):
            field = f.get("field")
            if not field or field not in dataset_schema:
                await log_attempt(0)
                return f"Validation Error: Unknown filter field '{field}'."
            op = str(f.get("operator", "=")).upper()
            if op not in ["=", "!=", ">", "<", ">=", "<=", "ILIKE", "LIKE", "CONTAINS"]:
                await log_attempt(0)
                return f"Validation Error: Unsupported filter operator '{op}' for field '{field}'."

        t_ast_val = time.perf_counter() - t_val_start
        if debug_mode:
            trace_log.append(f"Validated AST:\n{json.dumps(ast, indent=2)}\n")

        # 3. Secure Backend Query Builder
        def get_json_val(field_name):
            return f"(SELECT v FROM jsonb_each_text(row_data) AS kv(k,v) WHERE lower(k) = lower('{field_name}') LIMIT 1)"

        def safe_numeric_cast(field_name):
            val = get_json_val(field_name)
            clean = f"TRIM(REGEXP_REPLACE({val}, '[\\$\\u20ac\\u00a3\\u20b9,%]', '', 'g'))"
            norm = f"CASE WHEN {clean} ~ '^\\s*\\(\\s*([0-9]*\\.?[0-9]+)\\s*\\)\\s*$' THEN '-' || REGEXP_REPLACE({clean}, '^\\s*\\(\\s*([0-9]*\\.?[0-9]+)\\s*\\)\\s*$', '\\1') ELSE {clean} END"
            return f"CASE WHEN ({norm}) ~ '^[-+]?[0-9]*\\.?[0-9]+$' THEN ({norm})::numeric ELSE NULL END"

        t_sql_start = time.perf_counter()
        
        # Determine if we need a subquery for aggregation over limited/sorted rows
        use_subquery = False
        if operation in ["AVG", "MAX", "MIN", "SUM"] and ast.get("limit") and (ast.get("sort_by") or ast.get("filters") or ast.get("difference_fields")):
            use_subquery = True

        kb_param_dict = {f"kb_{i}": uuid.UUID(str(k)) for i, k in enumerate(kb_ids)}
        kb_param_dict["tenant_id"] = uuid.UUID(str(self.tenant_id))
        kb_in_str = ", ".join([f":kb_{i}" for i in range(len(kb_ids))])
        where_clauses = [f"kb_id IN ({kb_in_str})", "tenant_id = :tenant_id"]
        params = kb_param_dict
        
        # Build explainability parts
        explain_filters = []
        
        # Group filters by field so multiple filters on the SAME field can be joined with OR.
        # Across fields, groups will still be joined with AND.
        # Note: If mixed AND/OR logic is needed in the future, a generalized 'logic'
        # node could be added to the AST.
        from collections import defaultdict
        field_groups = defaultdict(list)
        for i, f in enumerate(ast.get("filters", [])):
            field_groups[f.get("field")].append((i, f))
            
        for field, group_filters in field_groups.items():
            group_clauses = []
            for i, f in group_filters:
                op = str(f.get("operator", "=")).upper()
                val = f.get("value")
                
                # Translate contains to ILIKE
                if op == "CONTAINS":
                    op = "ILIKE"
                    if isinstance(val, str) and not val.startswith("%"):
                        val = f"%{val}%"
                        
                field_type = dataset_schema.get(field, "string")
                if field_type in numeric_types and op in [">", "<", ">=", "<=", "=", "!="]:
                    try:
                        val_str = re.sub(r'[^\d.-]', '', str(val))
                        val_cast = float(val_str)
                        if val_cast.is_integer():
                            val_cast = int(val_cast)
                    except ValueError:
                        val_cast = val
                    group_clauses.append(f"{safe_numeric_cast(field)} {op} :val_{i}")
                    params[f"val_{i}"] = val_cast
                elif field_type == "boolean":
                    safe_bool = f"CASE WHEN LOWER({get_json_val(field)}) IN ('true', 'yes', 't', '1') THEN TRUE WHEN LOWER({get_json_val(field)}) IN ('false', 'no', 'f', '0') THEN FALSE ELSE NULL END"
                    bool_val = str(val).lower().strip() in ["true", "yes", "t", "1"]
                    group_clauses.append(f"{safe_bool} = :val_{i}")
                    params[f"val_{i}"] = bool_val
                else:
                    if op == "ILIKE" and isinstance(val, str):
                        clean_val = val.strip('%')
                        words = [w.strip() for w in re.split(r'\s+', clean_val) if len(w.strip()) > 1]
                        if not words:
                            words = [clean_val]
                            
                        word_clauses = []
                        for w_idx, word in enumerate(words):
                            # Naive singularization for trailing 'es' and 's'
                            if word.lower().endswith('es') and len(word) > 4:
                                word = word[:-2]
                            elif word.lower().endswith('s') and len(word) > 3:
                                word = word[:-1]
                            
                            word_clauses.append(f"{get_json_val(field)} ILIKE :val_{i}_{w_idx}")
                            params[f"val_{i}_{w_idx}"] = f"%{word}%"
                            
                        if len(word_clauses) > 1:
                            group_clauses.append("(" + " AND ".join(word_clauses) + ")")
                        else:
                            group_clauses.append(word_clauses[0])
                    else:
                        group_clauses.append(f"{get_json_val(field)} {op} :val_{i}")
                        params[f"val_{i}"] = val
                    
                explain_filters.append(f"{field} {op} {val}")
                
            if len(group_clauses) > 1:
                has_range = any(str(f.get("operator", "=")).upper() in [">", "<", ">=", "<="] for _, f in group_filters)
                join_op = " AND " if has_range else " OR "
                where_clauses.append("(" + join_op.join(group_clauses) + ")")
            elif len(group_clauses) == 1:
                where_clauses.append(group_clauses[0])
            
        where_str = " AND ".join(where_clauses)

        if use_subquery:
            inner_select = f"{safe_numeric_cast(target_field)} as sub_val"
            inner_query = f"SELECT {inner_select} FROM document_table_rows WHERE {where_str}"
            
            if ast.get("sort_by"):
                sort_dir = "ASC" if str(ast.get("sort_dir", "DESC")).upper() == "ASC" else "DESC"
                sort_field = ast["sort_by"]
                if sort_field == "rank":
                    inner_query += f" ORDER BY NULLIF(REGEXP_REPLACE({get_json_val('rank')}, '[^0-9]', '', 'g'), '')::numeric {sort_dir}"
                elif dataset_schema.get(sort_field) in numeric_types:
                    inner_query += f" ORDER BY {safe_numeric_cast(sort_field)} {sort_dir}"
                else:
                    inner_query += f" ORDER BY {get_json_val(sort_field)} {sort_dir}"
            elif ast.get("difference_fields"):
                sort_dir = "ASC" if str(ast.get("sort_dir", "DESC")).upper() == "ASC" else "DESC"
                diff_f = ast["difference_fields"]
                sort_expr = f"ABS({safe_numeric_cast(diff_f[0])} - {safe_numeric_cast(diff_f[1])})"
                inner_query += f" ORDER BY {sort_expr} {sort_dir}"
                
            limit = min(int(ast.get("limit", 50) or 50), 100)
            inner_query += f" LIMIT {limit}"
            
            query_str = f"SELECT {operation}(sub_val) as val FROM ({inner_query}) as sub"
        else:
            select_clause = "row_data, kb_id, page_number, table_index"
            if operation == "COUNT":
                select_clause = "COUNT(*)"
            elif operation in ["AVG", "MAX", "MIN", "SUM"] and target_field:
                select_clause = f"{operation}({safe_numeric_cast(target_field)}) as val"
            elif operation == "GROUP" and ast.get("group_by"):
                group_field = ast.get("group_by")
                select_clause = f"{get_json_val(group_field)} as group_key, COUNT(*) as count"
                
            query_str = f"SELECT {select_clause} FROM document_table_rows WHERE {where_str}"
            
            if operation == "GROUP" and ast.get("group_by"):
                query_str += f" GROUP BY {get_json_val(ast['group_by'])}"
                
            if ast.get("sort_by"):
                sort_dir = "ASC" if str(ast.get("sort_dir", "DESC")).upper() == "ASC" else "DESC"
                sort_field = ast["sort_by"]
                if sort_field == "rank":
                    query_str += f" ORDER BY NULLIF(REGEXP_REPLACE({get_json_val('rank')}, '[^0-9]', '', 'g'), '')::numeric {sort_dir}"
                elif dataset_schema.get(sort_field) in numeric_types:
                    query_str += f" ORDER BY {safe_numeric_cast(sort_field)} {sort_dir}"
                else:
                    query_str += f" ORDER BY {get_json_val(sort_field)} {sort_dir}"
            elif ast.get("difference_fields"):
                sort_dir = "ASC" if str(ast.get("sort_dir", "DESC")).upper() == "ASC" else "DESC"
                diff_f = ast["difference_fields"]
                sort_expr = f"ABS({safe_numeric_cast(diff_f[0])} - {safe_numeric_cast(diff_f[1])})"
                query_str += f" ORDER BY {sort_expr} {sort_dir}"
            elif operation == "GROUP":
                query_str += " ORDER BY count DESC"
                
            limit = min(int(ast.get("limit", 50) or 50), 100)
            if operation not in ["COUNT", "AVG", "MAX", "MIN", "SUM"]:
                query_str += f" LIMIT {limit}"
            
        logger.info(f" Executing Parameterized SQL: {query_str} with {params}")
        t_sql_gen = time.perf_counter() - t_sql_start
        
        if debug_mode:
            trace_log.append(f"Generated SQL:\n{query_str}\n\nParameters:\n{json.dumps(params, default=str)}\n")
            
        # 4. Execute the generated SQL
        t_exec_start = time.perf_counter()
        try:
            result = await self.db.execute(text(query_str), params)
            rows = result.all()
            t_exec = time.perf_counter() - t_exec_start
            t_total = time.perf_counter() - t_start
            
            if debug_mode:
                trace_log.append(f"Execution Time:\n{int(t_total*1000)} ms (AST: {int(t_ast_gen*1000)}ms, Val: {int(t_ast_val*1000)}ms, SQL Gen: {int(t_sql_gen*1000)}ms, DB Exec: {int(t_exec*1000)}ms)\n")
                trace_log.append(f"Rows Returned:\n{len(rows)}\n")
            
            logger.info(f"SQL Table Analytics execution returned {len(rows)} rows.")
            
            if not rows:
                logger.warning(f"SQL execution returned no records: {query_str}")
                await log_attempt(0)
                return None

            from decimal import Decimal
            formatted_rows = []
            for r in rows:
                if hasattr(r, '_mapping'):
                    row_dict = dict(r._mapping)
                elif hasattr(r, 'keys'):
                    row_dict = dict(r)
                else:
                    row_dict = {"value": r[0]}
                    
                # Convert Decimals to float
                for k, v in row_dict.items():
                    if isinstance(v, Decimal):
                        row_dict[k] = float(v)
                        
                formatted_rows.append(row_dict)
            
            # If all target/aggregation values are None, return None to trigger fallback
            all_none = True
            for r in formatted_rows:
                meta_keys = {"kb_id", "page_number", "table_index", "row_index", "id", "tenant_id", "created_at"}
                for k, v in r.items():
                    if k in meta_keys:
                        continue
                    if v is not None and str(v).strip().lower() not in ["", "none", "null"]:
                        all_none = False
                        break
                if not all_none:
                    break
            if all_none:
                logger.warning("SQL execution returned only None or empty values. Falling back to vector search.")
                await log_attempt(0)
                return None
                    
            # Group rows by (kb_id, page_number, table_index)
            tables_map = {}
            for r in formatted_rows:
                if "row_data" in r and isinstance(r["row_data"], dict):
                    kb_val = r.get("kb_id")
                    page_num = r.get("page_number")
                    page_num_sort = page_num if page_num is not None else 0
                    tbl_val = r.get("table_index", 0)
                    key = (str(kb_val) if kb_val else "unknown_kb", page_num_sort, tbl_val)
                    if key not in tables_map:
                        tables_map[key] = []
                    tables_map[key].append(r["row_data"])
                else:
                    key = ("agg", 0, 0)
                    if key not in tables_map:
                        tables_map[key] = []
                    tables_map[key].append(r)
            
            # Sort keys to preserve natural document order (page_number first, then table_index)
            sorted_keys = sorted(tables_map.keys(), key=lambda x: (x[0], x[1] or 0, x[2]))
            
            # Format each group as a separate markdown table
            markdown_tables = []
            kb_table_counters = {}
            
            for key in sorted_keys:
                kb_id_str, page_num, tbl_index = key
                data_rows = tables_map[key]
                headers = []
                for r in data_rows:
                    for k in r.keys():
                        if k not in headers:
                            headers.append(k)
                
                if headers:
                    table_lines = []
                    # Add a title if it's not a simple aggregation
                    if kb_id_str != "agg":
                        kb_name = kb_names.get(kb_id_str, "Knowledge Base")
                        kb_display = kb_name.replace("PDF: ", "").replace("Spreadsheet: ", "")
                        
                        # Increment table count for this KB
                        kb_table_counters[kb_id_str] = kb_table_counters.get(kb_id_str, 0) + 1
                        display_idx = kb_table_counters[kb_id_str]
                        
                        table_lines.append(f"#### Table: {kb_display} (Table #{display_idx})")
                        table_lines.append("")
                        
                    table_lines.append("| " + " | ".join(headers) + " |")
                    table_lines.append("| " + " | ".join(["---"] * len(headers)) + " |")
                    for r in data_rows:
                        row_vals = []
                        for h in headers:
                            val = r.get(h, "")
                            val_str = str(val).replace("\n", " ").replace("|", "\\|")
                            row_vals.append(val_str)
                        table_lines.append("| " + " | ".join(row_vals) + " |")
                    
                    markdown_tables.append("\n".join(table_lines))
            
            if markdown_tables:
                formatted = "\n\n".join(markdown_tables)
            else:
                formatted = json.dumps(formatted_rows, indent=2)
            
            # 5. Explainability Layer
            explanation = "\n\n---\nComputed using:\n"
            if operation in ["AVG", "MAX", "MIN", "SUM"]:
                explanation += f"- Operation: {operation} on '{target_field}'\n"
            elif operation == "GROUP":
                explanation += f"- Operation: GROUP BY '{ast.get('group_by')}'\n"
            else:
                explanation += f"- Operation: {operation}\n"
                
            if explain_filters:
                explanation += f"- Filters: {', '.join(explain_filters)}\n"
            else:
                explanation += f"- Filters: None\n"
                
            explanation += f"- Records returned: {len(formatted_rows)}\n"
            
            if debug_mode:
                explanation += "\n\n---\n**Analytics Debug Trace:**\n```text\n" + "\n".join(trace_log) + "\n```"
            
            await log_attempt(len(formatted_rows))
            return formatted + explanation
            
        except Exception as e:
            logger.error(f" SQL Execution Failed: {e}")
            await log_attempt(0)
            if self.db:
                await self.db.rollback()
            return None

    async def _expand_via_graph(



        self,



        seed_chunk_ids: Set[str],



        kb_ids: List[str],



        max_depth: int = 2,



    ) -> Dict[str, Dict]:



        """



        Expand seed chunks via graph relationships.







        EXPANSION STRATEGY:



        - Depth 1: Via SIMILAR (semantic), MENTIONS (entity), NEXT (context)



        - Depth 2: One more hop from Depth 1 neighbors







        Args:



            seed_chunk_ids: Set of seed chunk IDs



            max_depth: Max expansion hops







        Returns:



            Dict mapping chunk_id -> chunk metadata



        """



        expanded = {cid: {"depth": 0, "connection": "seed"} for cid in seed_chunk_ids}







        for depth in range(1, max_depth + 1):



            # Get all IDs from current frontier



            frontier_ids = [



                cid for cid, meta in expanded.items() if meta.get("depth") == depth - 1



            ]







            if not frontier_ids:



                break







            # Expand via all relationship types



            query = """



            WITH $frontier_ids AS frontier



            MATCH (c:Chunk {tenant_id: $tenant_id})



            WHERE c.id IN frontier



            



            WITH c



            MATCH (c)-[r]-(neighbor:Chunk {tenant_id: $tenant_id})



            WHERE NOT (neighbor.id IN $existing_ids)



            AND neighbor.kb_id IN $kb_ids



            AND NOT (neighbor)-[:HAS_CHUNK]-(:KnowledgeBase)  // Not KB root



            



            RETURN DISTINCT



                neighbor.id as chunk_id,



                type(r) as relationship_type,



                coalesce(neighbor.weight, 1.0) as weight



            LIMIT 50



            """







            try:



                results = await self.neo4j_repo.execute_read(



                    query,



                    {



                        "frontier_ids": frontier_ids,



                        "existing_ids": list(expanded.keys()),



                        "kb_ids": kb_ids,



                        "tenant_id": self.tenant_id,



                    },



                )







                for result in results:



                    if result["chunk_id"] not in expanded:



                        expanded[result["chunk_id"]] = {



                            "depth": depth,



                            "connection": result["relationship_type"],



                            "weight": result.get("weight", 1.0),



                        }







            except Exception as e:



                logger.warning(



                    f" Graph expansion depth {depth} failed: {e}. Continuing..."



                )



                break







        logger.debug(



            f"Graph expansion: {len(expanded) - len(seed_chunk_ids)} new chunks discovered"



        )



        return expanded

    async def _bulk_resolve_and_filter_chunks(self, expanded_chunks: Dict[str, Dict]) -> Dict[str, Dict]:
        """
        Bulk resolves full chunk text and metadata for expanded graph chunks BEFORE scoring and context selection.
        Discards any chunk that cannot be resolved or has empty text to ensure empty chunks never consume context slots.
        """
        needed_cids = [cid for cid, meta in expanded_chunks.items() if meta.get("depth", 0) > 0 and not cid.startswith("table-")]
        if not needed_cids:
            return expanded_chunks

        resolved_details = {}

        # 1. Primary Source: Batch query PostgreSQL DocumentChunk + KnowledgeBase
        if getattr(self, "db", None):
            try:
                from sqlalchemy import select
                from app.modules.knowledge_bases.models import DocumentChunk, KnowledgeBase
                from uuid import UUID

                uuid_chunk_ids = []
                for cid in needed_cids:
                    try:
                        uuid_chunk_ids.append(UUID(cid))
                    except (ValueError, TypeError):
                        pass

                if uuid_chunk_ids:
                    stmt = select(
                        DocumentChunk,
                        KnowledgeBase.parsed_path,
                        KnowledgeBase.name,
                        KnowledgeBase.s3_path
                    ).outerjoin(
                        KnowledgeBase, DocumentChunk.kb_id == KnowledgeBase.id
                    ).where(
                        DocumentChunk.id.in_(uuid_chunk_ids),
                        DocumentChunk.tenant_id == self.tenant_id
                    )
                    res = await self.db.execute(stmt)
                    for db_c, parsed_path, kb_name, s3_path in res.all():
                        c_id = str(db_c.id)
                        content_type = "text/plain"
                        if parsed_path:
                            if parsed_path.endswith(".html"):
                                content_type = "text/html"
                            elif parsed_path.endswith(".md"):
                                content_type = "text/markdown"

                        resolved_details[c_id] = {
                            "text": db_c.text or "",
                            "kb_id": str(db_c.kb_id),
                            "position": db_c.chunk_index,
                            "source": s3_path or kb_name or f"DocumentChunk {db_c.chunk_index}",
                            "s3_path": s3_path,
                            "content_type": content_type,
                        }
            except Exception as db_err:
                logger.error(f"[CHUNK_RESOLVE] PostgreSQL batch fetch failed: {db_err}", exc_info=True)

        # 2. Fallback Source: Neo4j batch query for any remaining unresolved chunk IDs
        unresolved_pg = [cid for cid in needed_cids if cid not in resolved_details or not resolved_details[cid].get("text")]
        if unresolved_pg and getattr(self, "neo4j_repo", None):
            try:
                neo_query = """
                MATCH (c:Chunk {tenant_id: $tenant_id})
                WHERE c.id IN $chunk_ids
                OPTIONAL MATCH (kb:KnowledgeBase {tenant_id: $tenant_id})-[:HAS_CHUNK]->(c)
                RETURN c.id as chunk_id, c.text as text, c.kb_id as kb_id, c.position as position, COALESCE(kb.s3_path, c.source, kb.name) as source, kb.parsed_path as parsed_path, kb.s3_path as s3_path
                """
                neo_res = await self.neo4j_repo.execute_read(neo_query, {
                    "chunk_ids": unresolved_pg,
                    "tenant_id": self.tenant_id
                })
                for r in neo_res:
                    c_id = r.get("chunk_id")
                    if c_id and r.get("text"):
                        parsed_path = r.get("parsed_path")
                        content_type = "text/plain"
                        if parsed_path:
                            if parsed_path.endswith(".html"):
                                content_type = "text/html"
                            elif parsed_path.endswith(".md"):
                                content_type = "text/markdown"
                        resolved_details[c_id] = {
                            "text": r["text"],
                            "kb_id": r.get("kb_id", ""),
                            "position": r.get("position", 0),
                            "source": r.get("source") or f"DocumentChunk {r.get('position', 0)}",
                            "s3_path": r.get("s3_path"),
                            "content_type": content_type,
                        }
            except Exception as neo_err:
                logger.error(f"[CHUNK_RESOLVE] Neo4j batch fallback failed: {neo_err}", exc_info=True)

        # 3. Filter expanded_chunks: KEEP ONLY chunks with non-empty text (or reconstructed table-* chunks)
        filtered_expanded = {}
        unresolved_count = 0
        resolved_count = 0

        for cid, meta in expanded_chunks.items():
            if meta.get("depth", 0) == 0:
                filtered_expanded[cid] = meta  # Seeds already resolved
            elif cid.startswith("table-"):
                filtered_expanded[cid] = meta  # Reconstructed table chunks preserved
            elif cid in resolved_details and resolved_details[cid]["text"].strip():
                details = resolved_details[cid]
                meta.update(details)  # Store resolved text, kb_id, position, source in meta
                filtered_expanded[cid] = meta
                resolved_count += 1
            else:
                unresolved_count += 1

        logger.info(
            f"[CHUNK_RESOLVE] tenant={self.tenant_id} requested={len(needed_cids)} "
            f"resolved={resolved_count} unresolved={unresolved_count}"
        )

        return filtered_expanded

    async def _retrieve_reconstructed_tables(
        self,
        keywords: List[str],
        kb_ids: List[str],
    ) -> List[RetrievedChunk]:
        """
        Searches document_table_rows for rows matching the keywords,
        groups them by (kb_id, page_number, table_index),
        reconstructs the tables in Markdown, and returns them as RetrievedChunks.
        """
        if not keywords or not kb_ids:
            return []
            
        import uuid
        from collections import defaultdict
        
        # We also want to include synonyms or sub-words if keywords are phrases
        search_keywords = []
        for kw in keywords:
            cleaned = kw.strip().lower()
            if cleaned and cleaned not in search_keywords:
                search_keywords.append(cleaned)
        
        if not search_keywords:
            return []
            
        # Build query to find matching tables
        like_clauses = " OR ".join([f"row_data::text ILIKE :kw_{i}" for i in range(len(search_keywords))])
        params = {f"kw_{i}": f"%{kw}%" for i, kw in enumerate(search_keywords)}
        
        # Convert kb_ids to UUID objects for safe SQL execution
        kb_uuids = []
        for k in kb_ids:
            try:
                kb_uuids.append(uuid.UUID(k))
            except:
                pass
        if not kb_uuids:
            return []
            
        params["kb_ids"] = kb_uuids
        
        # Pre-rank: count keyword hits per (kb_id, page_number, table_index) to prioritise most-relevant tables
        # Cap results at MAX_TABLES_PER_KB per source document and MAX_TOTAL_TABLES total
        MAX_TABLES_PER_KB = 5
        MAX_TOTAL_TABLES = 10
        
        # Count hits per table group for ranking (prioritizing unique keyword hits, then total keyword occurrences)
        max_clauses = " + ".join(
            [f"MAX(CASE WHEN row_data::text ILIKE :kw_{i} THEN 1 ELSE 0 END)" for i in range(len(search_keywords))]
        )
        sum_clauses = " + ".join(
            [f"SUM(CASE WHEN row_data::text ILIKE :kw_{i} THEN 1 ELSE 0 END)" for i in range(len(search_keywords))]
        )
        rank_query_str = f"""
            SELECT kb_id, page_number, table_index, 
                   ({max_clauses}) AS unique_hits,
                   ({sum_clauses}) AS total_hits
            FROM document_table_rows 
            WHERE kb_id = ANY(:kb_ids) AND ({like_clauses})
            GROUP BY kb_id, page_number, table_index
            ORDER BY unique_hits DESC, total_hits DESC
        """
        
        try:
            from sqlalchemy import text
            res = await self.db.execute(text(rank_query_str), params)
            all_ranked_tables = res.fetchall()
            if not all_ranked_tables:
                return []
            
            # Limit per KB, cap total
            tables_per_kb: dict = {}
            matched_tables = []
            min_hits_threshold = 1
            for row in all_ranked_tables:
                if row.unique_hits < min_hits_threshold:
                    continue
                kb_key = str(row.kb_id)
                if tables_per_kb.get(kb_key, 0) < MAX_TABLES_PER_KB:
                    matched_tables.append((row.kb_id, row.page_number, row.table_index, row.unique_hits))
                    tables_per_kb[kb_key] = tables_per_kb.get(kb_key, 0) + 1
                if len(matched_tables) >= MAX_TOTAL_TABLES:
                    break
                
            logger.info(f"   -> Table search found {len(all_ranked_tables)} tables; injecting top {len(matched_tables)}.")
            
            chunks = []
            for kb_id, page, table_idx, hit_count in matched_tables:
                # Fetch ALL rows for this specific table to reconstruct it completely
                stmt = text("""
                    SELECT row_index, row_data 
                    FROM document_table_rows 
                    WHERE kb_id = :kb_id AND page_number = :page AND table_index = :table_idx
                    ORDER BY row_index ASC
                """)
                table_res = await self.db.execute(stmt, {"kb_id": kb_id, "page": page, "table_idx": table_idx})
                row_list = table_res.fetchall()
                if not row_list:
                    continue
                    
                # Determine all keys in order of appearance
                all_keys = []
                seen_keys = set()
                for r_idx, r_data in row_list:
                    if not r_data:
                        continue
                    for k in r_data.keys():
                        if k not in seen_keys:
                            seen_keys.add(k)
                            all_keys.append(k)
                
                if not all_keys:
                    continue
                    
                # Build markdown table
                headers = [str(k) for k in all_keys]
                md_lines = []
                md_lines.append("| " + " | ".join(headers) + " |")
                md_lines.append("| " + " | ".join(["---"] * len(headers)) + " |")
                
                for r_idx, r_data in row_list:
                    row_vals = [str(r_data.get(k, "")).replace("|", "\\|") for k in all_keys]
                    md_lines.append("| " + " | ".join(row_vals) + " |")
                    
                table_md = "\n".join(md_lines)
                
                # Fetch knowledge base name for source attribution
                stmt_kb = text("SELECT name FROM knowledge_bases WHERE id = :kb_id")
                kb_res = await self.db.execute(stmt_kb, {"kb_id": kb_id})
                kb_name = kb_res.scalar() or str(kb_id)
                
                source_str = f"{kb_name} Page {page}"
                
                # Use pre-computed hit_count for similarity score
                sim_score = min(1.0, hit_count / max(len(search_keywords), 1))
                
                # Tiered scoring formula: High-match tables get a boost, low-match tables do not outrank semantic text chunks
                if sim_score >= 0.5:
                    tbl_hybrid_score = 1.2 + sim_score  # Prioritized table
                else:
                    tbl_hybrid_score = 0.4 + sim_score  # Low-match table, kept but not prioritized
                
                # Create a virtual RetrievedChunk with tiered hybrid score
                chunks.append(RetrievedChunk(
                    chunk_id=f"table-{kb_id}-{page}-{table_idx}",
                    text=f"### Table from {source_str} (Page {page}, Table {table_idx}):\n\n{table_md}",
                    kb_id=str(kb_id),
                    position=page * 100 + table_idx,
                    embedding_similarity=sim_score,
                    graph_score=1.0,
                    hybrid_score=tbl_hybrid_score,
                    reason="TABLE_RECONSTRUCTED",
                    source=kb_name,
                    page=page
                ))
                
            return chunks
        except Exception as e:
            logger.error(f"Error in _retrieve_reconstructed_tables: {e}", exc_info=True)
            return []

    async def _score_chunks(



        self,



        seed_chunks: List[Dict],



        expanded_chunks: Dict[str, Dict],



        query_embedding: List[float],

        search_type: SearchType = SearchType.CHUNK_SEARCH,



    ) -> List[RetrievedChunk]:



        """



        Score chunks using hybrid scoring: semantic + graph connectivity.







        SCORING FORMULA:



        hybrid_score = 0.6 * embedding_similarity + 0.4 * graph_score







        Where:



        - embedding_similarity: Cosine similarity to query (01)



        - graph_score: Inverse distance from seed (seed=1.0, depth 1=0.75, depth 2=0.5)







        Args:



            seed_chunks: Seed chunks with similarity scores



            expanded_chunks: All expanded chunks with depth/connection



            query_embedding: Query embedding for similarity







        Returns:



            Sorted list of RetrievedChunk (highest score first)



        """



        scored = []







        # Determine adaptive weights for hybrid search based on SearchType
        if search_type == SearchType.CHUNK_SEARCH:
            vector_weight = 1.0
            graph_weight = 0.0
        elif search_type in [SearchType.ENTITY_CONNECTION, SearchType.CHAIN_OF_THOUGHT]:
            vector_weight = 0.3
            graph_weight = 0.7
        elif search_type == SearchType.GRAPH_SUMMARY:
            vector_weight = 0.5
            graph_weight = 0.5
        else:
            # Default / FALLBACK weight
            vector_weight = 0.6
            graph_weight = 0.4







        # Score seed chunks (already have embedding similarity)



        for seed in seed_chunks:



            # Graph score for seed: 1.0 (closest)



            graph_score = 1.0







            base_hybrid = vector_weight * seed["similarity"] + graph_weight * graph_score



            hybrid_score = base_hybrid * seed["weight"]







            scored.append(



                RetrievedChunk(



                    chunk_id=seed["chunk_id"],



                    text=seed["text"],



                    kb_id=seed["kb_id"],



                    position=seed["position"],



                    embedding_similarity=seed["similarity"],



                    graph_score=graph_score,



                    hybrid_score=hybrid_score,



                    reason="Seed chunk (semantic similarity)",



                    source=seed.get("source"),



                )



            )







        # Score expanded chunks (calculate real embedding similarity via pgvector where available)
        expanded_cids = [cid for cid, meta in expanded_chunks.items() if meta.get("depth", 0) > 0]
        
        real_vector_sims = {}
        if expanded_cids and getattr(self, "db", None) and query_embedding:
            from app.modules.knowledge_bases.models import DocumentChunk
            from sqlalchemy import select
            from uuid import UUID
            
            uuid_objs = []
            for cid in expanded_cids:
                try:
                    uuid_objs.append(UUID(str(cid)))
                except (ValueError, TypeError):
                    pass
            
            if uuid_objs:
                try:
                    stmt = select(
                        DocumentChunk.id,
                        (1.0 - DocumentChunk.embedding.cosine_distance(query_embedding)).label("similarity")
                    ).where(
                        DocumentChunk.id.in_(uuid_objs),
                        DocumentChunk.tenant_id == self.tenant_id
                    )
                    res = await self.db.execute(stmt)
                    for row in res.all():
                        real_vector_sims[str(row.id)] = max(0.0, float(row.similarity))
                except Exception as err:
                    logger.warning(f"[SCORE_CHUNKS] Failed batch pgvector similarity calculation: {err}")

        for chunk_id, meta in expanded_chunks.items():
            if meta.get("depth", 0) == 0:
                continue  # Skip seeds (already scored)

            # Graph score based on depth (inverse distance)
            depth = meta.get("depth", 2)
            graph_score = max(0.3, 1.0 - (depth * 0.25))

            # Real embedding similarity if calculated via pgvector, or pre-existing similarity (e.g. table chunks), else 0.0
            if chunk_id in real_vector_sims:
                embedding_similarity = real_vector_sims[chunk_id]
            elif meta.get("similarity") is not None:
                embedding_similarity = float(meta["similarity"])
            else:
                embedding_similarity = 0.0

            base_hybrid = vector_weight * embedding_similarity + graph_weight * graph_score
            hybrid_score = base_hybrid * meta.get("weight", 1.0)

            # Build reason based on connection type
            connection_type = meta.get("connection", "UNKNOWN")
            reason = f"{connection_type} connection (depth {depth})"

            scored.append(
                RetrievedChunk(
                    chunk_id=chunk_id,
                    text=meta.get("text", ""),
                    kb_id=meta.get("kb_id", ""),
                    position=meta.get("position", 0),
                    source=meta.get("source"),
                    s3_path=meta.get("s3_path"),
                    content_type=meta.get("content_type", "text/plain"),
                    embedding_similarity=embedding_similarity,
                    graph_score=graph_score,
                    hybrid_score=hybrid_score,
                    reason=reason,
                )
            )







        # Sort by hybrid score (highest first)



        scored.sort(key=lambda x: x.hybrid_score, reverse=True)



        return scored







    def _select_context(



        self,



        scored_chunks: List[RetrievedChunk],



        max_tokens: int,



    ) -> List[RetrievedChunk]:



        """



        Select top chunks within token budget.







        DIVERSITY IMPROVEMENT:



        - Avoid selecting too many similar chunks (redundancy penalty)



        - Prefer diverse chunks that cover different topics



        - Max Marginal Relevance (MMR) approach







        Args:



            scored_chunks: Ranked chunks



            max_tokens: Token budget







        Returns:



            Selected chunks (ordered by score, highest first)



        """



        # Step 1: Apply diversity penalty (re-score to reduce redundancy)



        selected_with_diversity = self._apply_diversity_penalty(scored_chunks)







        # Step 2: Select top chunks within token budget



        selected = []



        token_count = 0







        for chunk in selected_with_diversity:



            # Estimate tokens (rough: words * 1.3)



            chunk_tokens = int(len(chunk.text.split()) * 1.3) if chunk.text else 0







            if token_count + chunk_tokens <= max_tokens:



                selected.append(chunk)



                token_count += chunk_tokens



            else:
                # Over budget for this chunk, skip and try other ones
                continue







        return selected







    def _apply_diversity_penalty(



        self,



        scored_chunks: List[RetrievedChunk],



    ) -> List[RetrievedChunk]:



        """



        Apply diversity penalty to reduce redundant chunks.







        ALGORITHM (Max Marginal Relevance):



        1. Start with highest-scored chunk



        2. For each remaining chunk:



            If too similar to selected chunks: penalize score



            Otherwise: keep original score



        3. Select next highest-scored chunk (accounting for penalties)



        4. Repeat until all scored







        PENALTY FORMULA:



        diversity_adjusted_score = 0.8 * original_score - 0.2 * max_similarity_to_selected







        Intuition:



        - If new chunk is similar to already-selected chunk, reduce its score



        - Prefer chunks that are highly relevant AND different from others



        """



        if not scored_chunks or len(scored_chunks) < 2:



            return scored_chunks







        # Track which chunks we've selected



        selected_indices = []



        adjusted_scores = {



            i: chunk.hybrid_score for i, chunk in enumerate(scored_chunks)



        }







        # Step 1: Always select highest-scored chunk first



        selected_indices.append(0)







        # Step 2: Iteratively select next-best chunk with diversity bonus



        while len(selected_indices) < len(scored_chunks):



            best_idx = None



            best_adjusted_score = -1.0







            for i, chunk in enumerate(scored_chunks):



                if i in selected_indices:



                    continue  # Already selected







                # Compute similarity to selected chunks



                max_similarity_to_selected = 0.0



                for selected_idx in selected_indices:



                    selected_chunk = scored_chunks[selected_idx]







                    # Heuristic: chunks from the same knowledge base (source document) are only redundant if they are close in position
                    if chunk.kb_id and selected_chunk.kb_id and chunk.kb_id == selected_chunk.kb_id:
                        # Check if this KB has small total_chunks
                        kb_meta = getattr(self, "_kb_metadata", {}).get(str(chunk.kb_id), {})
                        total_chunks = kb_meta.get("total_chunks", 0)
                        
                        # Also check if it's a syllabus / curriculum / small document based on source filename
                        is_small_doc = False
                        if total_chunks > 0 and total_chunks <= 15:
                            is_small_doc = True
                        else:
                            src_name = (chunk.source or "").lower()
                            if "syllabus" in src_name or "curriculum" in src_name:
                                is_small_doc = True

                        if chunk.reason == "TABLE_RECONSTRUCTED" or selected_chunk.reason == "TABLE_RECONSTRUCTED":
                            max_similarity_to_selected = max(
                                max_similarity_to_selected, 0.3
                            )
                        elif is_small_doc:
                            # Lower the proximity penalty for small documents / syllabus
                            pos_diff = abs(chunk.position - selected_chunk.position)
                            if pos_diff < 3:
                                max_similarity_to_selected = max(
                                    max_similarity_to_selected, 0.3
                                )
                            else:
                                max_similarity_to_selected = max(
                                    max_similarity_to_selected, 0.15
                                )
                        else:
                            pos_diff = abs(chunk.position - selected_chunk.position)
                            if pos_diff < 3:
                                max_similarity_to_selected = max(
                                    max_similarity_to_selected, 0.85
                                )
                            else:
                                # Chunks from different parts of the same document are not redundant
                                max_similarity_to_selected = max(
                                    max_similarity_to_selected, 0.3
                                )
                        
                        # If they also have the same non-seed reason, add a bit more similarity
                        if chunk.reason == selected_chunk.reason and chunk.reason not in ["Seed chunk (semantic similarity)", "TABLE_RECONSTRUCTED"]:
                            max_similarity_to_selected = max(
                                max_similarity_to_selected, 0.5
                            )







                # Apply diversity penalty
                adjusted_score = (0.6 * adjusted_scores[i]) - (
                    0.4 * max_similarity_to_selected
                )







                if adjusted_score > best_adjusted_score:



                    best_adjusted_score = adjusted_score



                    best_idx = i







            if best_idx is not None:



                selected_indices.append(best_idx)



            else:



                break







        # Return chunks in original score order (highest first)



        result = [scored_chunks[i] for i in selected_indices]



        # Result is already in MMR selection order



        return result







    async def _extract_entity_mentions(



        self,



        chunk_ids: Set[str],



    ) -> Dict[str, List[str]]:



        """



        Extract entities mentioned by selected chunks.







        Args:



            chunk_ids: Set of selected chunk IDs







        Returns:



            Dict mapping entity_text -> [chunk_ids mentioning it]



        """



        query = """



        WITH $chunk_ids AS chunk_list



        MATCH (c:Chunk {tenant_id: $tenant_id})



        WHERE c.id IN chunk_list



        MATCH (c)-[:MENTIONS]->(e:Entity {tenant_id: $tenant_id})



        RETURN e.text as entity_text, collect(c.id) as chunk_ids



        """







        try:



            results = await self.neo4j_repo.execute_read(



                query,



                {"chunk_ids": list(chunk_ids), "tenant_id": self.tenant_id},



            )







            entity_mentions = {}



            for result in results:



                entity_mentions[result["entity_text"]] = result["chunk_ids"]







            return entity_mentions







        except Exception as e:



            logger.warning(f" Failed to extract entity mentions: {e}")



            return {}



