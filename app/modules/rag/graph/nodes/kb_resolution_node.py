import re
import json
import os
import time
import duckdb
import logging
from app.modules.rag.graph.nodes._obs import langgraph_node_span, resolve_graph_trace
from app.modules.rag.graph.state import GraphState
from app.core.parquet_ingester import ParquetIngester
from app.modules.rag.schema_utils import get_schema_columns, calculate_schema_overlap_score

logger = logging.getLogger(__name__)
# Simple cache for ID index equivalent to self._id_index_cache in service.py
_id_index_cache = {}

async def kb_resolution_node(state: GraphState) -> GraphState:
    with langgraph_node_span(
        "kb_resolution_node",
        state,
        input=state.get("query"),
        metadata={"kb_count": len(state.get("kb_ids") or [])},
    ) as span:
        updates = await _kb_resolution_node_impl(state)
        if span is not None and isinstance(updates, dict):
            span.update(
                metadata={
                    "doc_kb_count": len(updates.get("doc_kbs") or []),
                    "excel_kb_count": len(updates.get("excel_kbs") or []),
                    "db_kb_count": len(updates.get("db_kbs") or []),
                    "requires_clarification": bool(updates.get("requires_clarification", False)),
                }
            )
        return updates


async def _kb_resolution_node_impl(state: GraphState) -> GraphState:
    """
    Handles Access Control & KB Resolution.
    - Evaluates schema-overlap scoring.
    - Triggers Entity-Presence-Probe fallback.
    - Handles multi-KB disambiguation logic (Phase 7 stub).
    """
    query = state["query"]
    tenant_id = state["tenant_id"]
    agent_id = state["agent_id"]
    kb_ids = state.get("kb_ids", [])
    effective_target_kb_id = state.get("target_kb_id")

    excel_kbs = []
    doc_kbs = []
    db_kbs = []

    from app.core.database import get_db_with_tenant
    from app.modules.knowledge_bases.repository import KnowledgeBaseRepository
    from app.modules.database_knowledgebase.structured_records.hybrid_orchestrator import (
        UnifiedHybridExecutionService,
    )

    async with get_db_with_tenant(tenant_id) as session:
        if kb_ids:
            repo = KnowledgeBaseRepository(session, tenant_id)
            for kid in kb_ids:
                kb = await repo.get_by_id(kid)
                if kb:
                    session.expunge(kb)
                    if str(kb.agent_id) == str(agent_id):
                        if getattr(kb, "description", "") == "excel_parquet":
                            excel_kbs.append(kb)
                        else:
                            doc_kbs.append(kb)

        hybrid_svc = UnifiedHybridExecutionService(db=session, tenant_id=tenant_id)
        db_kbs = await hybrid_svc.get_agent_db_kbs(agent_id)
        for db_kb in db_kbs:
            session.expunge(db_kb)
        has_structured = bool(db_kbs) or await hybrid_svc.has_structured_sources(agent_id)

        routing_plan = None
        if has_structured:
            routing_plan = await hybrid_svc.plan_query(
                query=query,
                agent_id=agent_id,
                has_doc_kbs=bool(doc_kbs or excel_kbs),
                has_db_kbs=True,
                doc_kbs=doc_kbs + excel_kbs,
                chat_history=state.get("chat_history"),
                use_llm=True,
            )

    updates = {
        "db_kbs": db_kbs,
        "has_structured_sources": has_structured,
        "routing_plan": routing_plan,
    }
    if (
        has_structured
        and routing_plan
        and "DOCUMENT_KB" not in routing_plan.sources
        and routing_plan.confidence >= 0.75
        and doc_kbs
    ):
        # Skip unstructured retrieval cleanly ONLY when router confidently selects STRUCTURED_DB alone
        doc_kbs = []
    # --- Intelligent Query Intent & Resource Identification (evaluated BEFORE target_kb_id lock so user can switch docs) ---
    from app.modules.rag.orchestrator.query_intent_detector import (
        QueryIntentDetector,
        QueryScope,
        _tokenize_substantive,
    )

    ephemeral_doc_names = list(state.get("ephemeral_doc_names") or [])
    all_descriptors = QueryIntentDetector.build_descriptors(doc_kbs, excel_kbs, db_kbs)

    # Fast optional chunk-content probe when multiple doc_kbs exist and no explicit target is locked
    chunk_probe_kb_ids = []
    if not effective_target_kb_id and len(doc_kbs) > 1:
        topic_tokens = _tokenize_substantive(query)
        if topic_tokens:
            try:
                from sqlalchemy import select
                from app.modules.knowledge_bases.models import DocumentChunk

                probe_tok = max(topic_tokens, key=len)
                doc_kb_uuids = [k.id for k in doc_kbs]
                async with get_db_with_tenant(tenant_id) as probe_session:
                    stmt = (
                        select(DocumentChunk.kb_id)
                        .where(DocumentChunk.kb_id.in_(doc_kb_uuids))
                        .where(DocumentChunk.text.ilike(f"%{probe_tok}%"))
                        .distinct()
                    )
                    res = await probe_session.execute(stmt)
                    chunk_probe_kb_ids = [str(row[0]) for row in res.fetchall()]
            except Exception as probe_err:
                logger.debug(f"[KB_RESOLVER_PROBE] Chunk probe skipped: {probe_err}")

    ephem_trace = resolve_graph_trace(state)
    intent_span = (
        ephem_trace.start_span(
            "query_intent_detection",
            input={
                "has_ephemeral_docs": bool(ephemeral_doc_names),
                "ephemeral_doc_names": ephemeral_doc_names,
                "just_attached_ephemeral": bool(state.get("just_attached_ephemeral", False)),
                "ephemeral_strong_match": bool(state.get("ephemeral_strong_match", False)),
                "target_kb_id": effective_target_kb_id,
            },
        )
        if ephem_trace is not None and not getattr(ephem_trace, "is_noop", True)
        else None
    )
    try:
        intent_decision = QueryIntentDetector.detect_intent(
            query=query,
            resources=all_descriptors,
            ephemeral_doc_names=ephemeral_doc_names,
            active_target_kb_id=effective_target_kb_id,
            chunk_probe_kb_ids=chunk_probe_kb_ids,
            just_attached_ephemeral=bool(state.get("just_attached_ephemeral", False)),
            ephemeral_doc_items=list(state.get("ephemeral_doc_items") or []),
            ephemeral_strong_match=bool(state.get("ephemeral_strong_match", False)),
        )
        if intent_span is not None:
            intent_span.update(
                output={
                    "scope": getattr(intent_decision.scope, "value", str(intent_decision.scope)),
                    "confidence": intent_decision.confidence,
                    "reason": intent_decision.reason,
                    "matched_kb_ids": intent_decision.matched_kb_ids,
                    "candidate_count": len(intent_decision.candidates or []),
                }
            )
    except Exception as exc:
        if intent_span is not None:
            intent_span.set_error(exc)
        raise
    finally:
        if intent_span is not None:
            intent_span.end()

    if intent_decision.scope == QueryScope.CONVERSATION_UPLOAD:
        doc_kbs = []
        excel_kbs = []
        updates["db_kbs"] = []
        updates["has_structured_sources"] = False
        updates["doc_kbs"] = doc_kbs
        updates["excel_kbs"] = excel_kbs
        logger.info("[KB_RESOLVER] Intent=CONVERSATION_UPLOAD -> isolating to attached PDF(s).")
        return updates

    if intent_decision.scope == QueryScope.AMBIGUOUS_GENERAL and len(intent_decision.candidates) > 1:
        updates["doc_kbs"] = []
        updates["excel_kbs"] = []
        updates["requires_clarification"] = True
        updates["clarification_payload"] = {
            "type": "clarification_needed",
            "reason": intent_decision.reason,
            "message": "Multiple Knowledge Base resources are available. Please select which resource you want me to use:",
            "candidates": intent_decision.candidates,
            "plain_text_fallback": "Multiple Knowledge Base resources are available. Please select one to continue.",
        }
        logger.info(f"[KB_RESOLVER] Intent=AMBIGUOUS_GENERAL ({intent_decision.reason}) -> requesting user selection.")
        return updates

    # Apply explicit/retained target filtering (either newly matched by QueryIntentDetector or retained from session)
    filter_ids = intent_decision.matched_kb_ids if intent_decision.scope == QueryScope.SPECIFIC_KB else (
        [effective_target_kb_id] if effective_target_kb_id else []
    )
    if filter_ids:
        matched_set = set(filter_ids)
        filtered_docs = [k for k in doc_kbs if str(k.id) in matched_set]
        filtered_excels = [k for k in excel_kbs if str(k.id) in matched_set]
        filtered_dbs = [k for k in db_kbs if str(k.id) in matched_set]
        if filtered_docs or filtered_excels or filtered_dbs:
            doc_kbs = filtered_docs
            excel_kbs = filtered_excels
            if filtered_dbs:
                updates["db_kbs"] = filtered_dbs
            if len(matched_set) == 1:
                updates["target_kb_id"] = next(iter(matched_set))
            logger.info(f"[KB_RESOLVER] Intent={intent_decision.scope.value} ({intent_decision.reason}) -> filtered to {list(matched_set)}")

    updates["excel_kbs"] = excel_kbs
    updates["doc_kbs"] = doc_kbs

    if not excel_kbs:
        return updates

    kb_scores = []
    for kb in excel_kbs:
        ds = getattr(kb, "dataset_schema", None)
        cv = getattr(kb, "categorical_values", None)
        name = getattr(kb, "parsed_path", None) or getattr(kb, "name", None)
        
        cat_score, gen_score = calculate_schema_overlap_score(query, ds, cv, name)
        total_score = cat_score * 2 + gen_score
        kb_scores.append({"kb": kb, "name": name, "cat_score": cat_score, "gen_score": gen_score, "total_score": total_score})


    if kb_scores:
        max_total = max(s["total_score"] for s in kb_scores)
        tied = [s for s in kb_scores if s["total_score"] == max_total]

        # Tiebreaker: exact membership check on ID index
        if len(tied) > 1 and all(s["cat_score"] == 0 for s in tied):
            from app.modules.rag.schema_utils import ID_REGEX_PATTERN
            extracted_id_match = re.search(ID_REGEX_PATTERN, query)
            extracted_id = extracted_id_match.group(0) if extracted_id_match else None
            
            if extracted_id:
                token = extracted_id.upper().strip()
                matches = []
                for s in tied:
                    index = _get_id_index(s["kb"])
                    if any(token in vals for vals in index.values()):
                        matches.append(s)
                        
                if len(matches) == 1:
                    matches[0]["total_score"] += 100
                    logger.info(f"Resolved ambiguous routing via ID-index: {token} found only in {matches[0]['name']}")

        # Re-eval max after tiebreaker
        max_total = max(s["total_score"] for s in kb_scores)

        # --- ENTITY PRESENCE PROBE FALLBACK ---
        MIN_BASELINE = 4
        probe_hits = []
        if max_total < MIN_BASELINE:
            entity_candidates = re.findall(r'"([^"]+)"|\'([^\']+)\'|\b([A-Z][a-zA-Z]*(?:\s+[A-Z][a-zA-Z]*)+)\b', query)
            entity_to_probe = None
            for cand in entity_candidates:
                extracted = cand[0] or cand[1] or cand[2]
                if extracted and len(extracted) > 3:
                    entity_to_probe = extracted.strip()
                    break
            
            if entity_to_probe:
                for s in kb_scores:
                    path = getattr(s["kb"], "parsed_path", None)
                    if not path: continue
                    active_path = ParquetIngester.get_active_dataset(path)
                    if not active_path: continue
                    text_cols = get_schema_columns(getattr(s["kb"], "dataset_schema", None), getattr(s["kb"], "categorical_values", None))
                    if not text_cols: continue
                        
                    concat_expr = "CONCAT_WS(' ', " + ", ".join([f'"{c}"' for c in text_cols]) + ")"
                    probe_sql = f"SELECT 1 FROM read_parquet(?) WHERE {concat_expr} ILIKE ? LIMIT 1"
                    try:
                        with duckdb.connect() as con:
                            res = con.execute(probe_sql, [active_path, f"%{entity_to_probe}%"]).fetchall()
                        if res:
                            probe_hits.append(s)
                    except Exception as e:
                        logger.warning(f"Probe failed on {s['name']}: {e}")
                        
                if len(probe_hits) == 1:
                    probe_hits[0]["total_score"] += 100
                    max_total = max(s_kb["total_score"] for s_kb in kb_scores)

        # Final Routing Selection
        close_scorers = [s for s in kb_scores if max_total - s["total_score"] <= 1 and s["total_score"] > 0]
        top_scorers = [s for s in kb_scores if s["total_score"] == max_total]
        
        if max_total == 0 and not probe_hits:
            updates["clarification_payload"] = {"error": "No matching schema found"}
            updates["requires_clarification"] = False
        elif len(close_scorers) > 1:
            # Phase 7: Dispatch Clarification for ambiguous top matches
            updates["requires_clarification"] = True
            updates["clarification_payload"] = {
                "type": "clarification_needed",
                "message": "Multiple datasets seem highly relevant. Please select one to proceed:",
                "candidates": [{"kb_id": str(s["kb"].id), "filename": s["name"]} for s in close_scorers]
            }
        else:
            updates["target_kb_id"] = str(top_scorers[0]["kb"].id)
            updates["excel_kbs"] = [top_scorers[0]["kb"]]

    return updates

def _get_id_index(kb):
    path = getattr(kb, "parsed_path", None)
    if not path: return {}
    base = os.path.splitext(os.path.basename(path))[0]
    version = base.split("_")[-1] if "_" in base else "unknown"
    kb_id_str = str(kb.id)
    cached = _id_index_cache.get(kb_id_str)
    if cached and cached[0] == version: return cached[1]
    index_path = os.path.join(os.path.dirname(path), f"{base}_idindex.json")
    if os.path.exists(index_path):
        with open(index_path, 'r') as f:
            index = json.load(f)
        for col in index: index[col] = set(index[col])
        _id_index_cache[kb_id_str] = (version, index)
        return index
    return {}
