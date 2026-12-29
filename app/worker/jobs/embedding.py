import logging
import uuid
from typing import Dict, Any, List, Optional
from sqlalchemy import select
from app.core.database import AsyncSessionLocal
from app.modules.knowledge_bases.models import DocumentChunk, KnowledgeBase
from app.core.embeddings import EmbeddingGenerator
from app.core.observability import extract_traceparent, safe_span_update, stage_span, workflow_trace

logger = logging.getLogger(__name__)

async def embedding_job(
    ctx: Dict[Any, Any],
    kb_id: str,
    tenant_id: str,
    chunks: List[Dict[str, Any]],
    traceparent: Optional[str] = None,
):
    logger.info(f"Starting embedding_job for {len(chunks)} chunks")
    redis = ctx.get('redis')
    
    if not chunks:
        return {"status": "success", "processed": 0}

    corr = extract_traceparent({"traceparent": traceparent}) if traceparent else None
    job_corr_id = ctx.get("job_id") if isinstance(ctx, dict) else None
    async with workflow_trace(
        name="arq_embedding_job",
        module="embedding_worker",
        entry_point="arq_worker",
        tenant_id=str(tenant_id),
        session_id=f"ingestion-{kb_id}",
        request_id=f"embjob-{job_corr_id or kb_id}",
        correlation=corr,
        link_as_child=bool(corr and (corr.trace_id or corr.traceparent)),
        is_background_job=True,
        flush_on_exit=True,
        input={"kb_id": kb_id, "chunk_count": len(chunks)},
        metadata={"kb_id": kb_id, "chunk_count": len(chunks), "job_id": job_corr_id},
        omit_content=True,
    ) as obs:
        context_header = ""
        # Write to Vector Database (PostgreSQL)
        async with AsyncSessionLocal() as db:
            # Fetch KB to get its name and global_identifiers
            res = await db.execute(select(KnowledgeBase).filter(KnowledgeBase.id == uuid.UUID(kb_id)))
            kb = res.scalar_one_or_none()
            
            if not kb:
                raise ValueError(f"KnowledgeBase {kb_id} not found for embedding job")
            if str(kb.tenant_id) != str(tenant_id):
                raise PermissionError(
                    f"Tenant mismatch for KnowledgeBase {kb_id} in embedding job"
                )

            from app.core.llm.deepinfra_runtime import build_trusted_privacy_context

            pgw_ctx = build_trusted_privacy_context(
                request_id=f"embjob-{job_corr_id or kb.id}",
                tenant_id=str(kb.tenant_id),
                user_id=str(kb.user_id) if kb.user_id is not None else None,
                session_id=f"ingestion-{kb.id}",
                agent_id=str(kb.agent_id) if kb.agent_id is not None else None,
                source_module="embedding_worker",
                purpose="kb_chunk_embedding",
            )

            kb_name = kb.name or "Unknown Document"
            global_identifiers = (kb.metadata_json or {}).get("global_identifiers", [])
            
            context_parts = [f"[Document Title: {kb_name}]"]
            if global_identifiers:
                context_parts.append(f"[Document Context: {', '.join(global_identifiers)}]")
            context_header = "\n".join(context_parts)

            texts_for_embedding = []
            for chunk in chunks:
                # Check explicit chunk type first, otherwise fallback to the chunk_index boundary for table chunks
                is_unstructured = chunk.get("chunk_type") == "unstructured" or (
                    "chunk_type" not in chunk and chunk.get("chunk_index", 0) < 90000
                )
                
                if is_unstructured and context_header:
                    augmented_text = f"{context_header}\n{chunk['text']}"
                    texts_for_embedding.append(augmented_text)
                else:
                    texts_for_embedding.append(chunk["text"])

            # Generate embeddings in batch
            with stage_span(
                "arq_embedding_batch",
                input={"chunk_count": len(texts_for_embedding)},
                metadata={"kb_id": kb_id, "chunk_count": len(texts_for_embedding)},
                omit_content=True,
                aggregate_gateway=True,
            ) as emb_sp:
                embeddings = await EmbeddingGenerator.generate_embeddings_batch(
                    texts_for_embedding,
                    privacy_context=pgw_ctx,
                )
                safe_span_update(emb_sp, output={"embedding_count": len(embeddings)})
            
            for i, chunk in enumerate(chunks):
                chunk_id = uuid.uuid4()
                chunk["chunk_id"] = str(chunk_id) # Save for graph update
                
                pg_chunk = DocumentChunk(
                    id=chunk_id,
                    tenant_id=uuid.UUID(tenant_id),
                    kb_id=uuid.UUID(kb_id),
                    text=chunk["text"],  # Store the ORIGINAL, unaugmented text in the DB
                    chunk_index=chunk["chunk_index"],
                    embedding=embeddings[i],
                    metadata_json=chunk.get("metadata") or {}
                )
                db.add(pg_chunk)
                
            await db.commit()
            logger.info(f"Successfully saved {len(chunks)} embedded chunks to Postgres")
            
        # Enqueue Graph Update Job
        tp_out = obs.get_traceparent()
        enqueue_kwargs = {"traceparent": tp_out} if tp_out else {}
        await redis.enqueue_job(
            'graph_update_job',
            kb_id,
            tenant_id,
            chunks,
            **enqueue_kwargs,
        )
        
        obs.set_output({"status": "success", "embedded_chunks": len(chunks)})
        return {"status": "success", "embedded_chunks": len(chunks)}
