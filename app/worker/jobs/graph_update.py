import logging
from typing import Dict, Any, List, Optional
from app.core.neo4j_repository import Neo4jRepository
from app.core.observability import extract_traceparent, safe_span_update, stage_span, workflow_trace

logger = logging.getLogger(__name__)

async def graph_update_job(
    ctx: Dict[Any, Any],
    kb_id: str,
    tenant_id: str,
    chunks: List[Dict[str, Any]],
    traceparent: Optional[str] = None,
):
    logger.info(f"Starting graph_update_job for {len(chunks)} chunks")
    
    if not chunks:
        return {"status": "success", "processed": 0}

    corr = extract_traceparent({"traceparent": traceparent}) if traceparent else None
    job_corr_id = ctx.get("job_id") if isinstance(ctx, dict) else None
    async with workflow_trace(
        name="arq_graph_update_job",
        module="graph_update_worker",
        entry_point="arq_worker",
        tenant_id=str(tenant_id),
        session_id=f"ingestion-{kb_id}",
        request_id=f"graphjob-{job_corr_id or kb_id}",
        correlation=corr,
        link_as_child=bool(corr and (corr.trace_id or corr.traceparent)),
        is_background_job=True,
        flush_on_exit=True,
        input={"kb_id": kb_id, "chunk_count": len(chunks)},
        metadata={"kb_id": kb_id, "chunk_count": len(chunks), "job_id": job_corr_id},
        omit_content=True,
    ) as obs:
        neo4j_repo = Neo4jRepository(tenant_id)
        
        neo_query = """
        MATCH (kb:KnowledgeBase {id: $kb_id, tenant_id: $tenant_id})
        UNWIND $chunks AS chunk
        
        // Create Chunk
        MERGE (c:Chunk {id: chunk.chunk_id})
        ON CREATE SET c.text = chunk.text, c.created_at = timestamp(), c.tenant_id = $tenant_id
        
        // Create Person (Sender)
        MERGE (p:Person {text: chunk.sender, tenant_id: $tenant_id})
        ON CREATE SET p.type = 'PERSON', p.id = randomUUID(), p.created_at = timestamp()
        
        // Create Thread
        MERGE (t:Thread {id: chunk.thread_id, tenant_id: $tenant_id})
        ON CREATE SET t.created_at = timestamp()
        
        // Create Email
        MERGE (e:Email {id: chunk.message_id, tenant_id: $tenant_id})
        ON CREATE SET e.subject = chunk.subject, e.date = chunk.date, e.chunk_id = chunk.chunk_id, e.created_at = timestamp()
        
        // Relationships
        MERGE (kb)-[:HAS_CHUNK]->(c)
        MERGE (c)-[:EXTRACTED_FROM]->(e)
        MERGE (p)-[:SENT]->(e)
        MERGE (e)-[:BELONGS_TO]->(t)
        """
        
        try:
            with stage_span(
                "arq_neo4j_graph_write",
                input={"kb_id": kb_id, "chunk_count": len(chunks)},
                omit_content=True,
            ) as write_sp:
                await neo4j_repo.execute_write(neo_query, {
                    'kb_id': kb_id,
                    'tenant_id': tenant_id,
                    'chunks': chunks
                })
                safe_span_update(write_sp, output={"nodes_processed": len(chunks)})
            logger.info("Successfully updated Neo4j graph")
        except Exception as e:
            logger.error(f"Failed to update graph: {e}")
            raise e
            
        obs.set_output({"status": "success", "nodes_processed": len(chunks)})
        return {"status": "success", "nodes_processed": len(chunks)}
