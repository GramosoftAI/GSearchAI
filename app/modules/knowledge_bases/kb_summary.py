import logging
import json
from sqlalchemy import select
from uuid import UUID

from app.modules.knowledge_bases.models import KnowledgeBase, DocumentChunk, DocumentTableRow
from app.core.embeddings import EmbeddingGenerator
from app.core.llm.deepinfra_llm import DeepInfraLLMClient
from app.core.observability import safe_span_update, stage_span, workflow_trace

logger = logging.getLogger(__name__)

async def generate_kb_summary_embedding(kb_id: str, db) -> None:
    """Generates a summary for a KB based on its first few chunks/rows, embeds it, and saves it."""
    try:
        # Fetch the KB
        kb_uuid = UUID(kb_id) if isinstance(kb_id, str) else kb_id
        stmt_kb = select(KnowledgeBase).where(KnowledgeBase.id == kb_uuid)
        result_kb = await db.execute(stmt_kb)
        kb = result_kb.scalar_one_or_none()
        
        if not kb:
            logger.error(f"Cannot generate summary embedding: KB {kb_id} not found.")
            return

        # Try fetching text chunks first
        stmt = select(DocumentChunk.text).where(
            DocumentChunk.kb_id == kb_uuid
        ).order_by(DocumentChunk.chunk_index.asc()).limit(5)
        
        result = await db.execute(stmt)
        chunks = result.scalars().all()
        
        document_text = ""
        if chunks:
            document_text = "\n\n".join(chunks)
        else:
            # If no chunks, try fetching table rows (for CSV/Excel)
            stmt_rows = select(DocumentTableRow.row_data).where(
                DocumentTableRow.kb_id == kb_uuid
            ).order_by(DocumentTableRow.row_index.asc()).limit(5)
            
            result_rows = await db.execute(stmt_rows)
            rows = result_rows.scalars().all()
            
            if rows:
                row_strs = [json.dumps(r) for r in rows if r]
                document_text = "\n".join(row_strs)
                
        if not document_text:
            schema = getattr(kb, 'dataset_schema', None)
            cols = []
            if schema and isinstance(schema, dict):
                if "columns" in schema and isinstance(schema["columns"], dict):
                    cols = list(schema["columns"].keys())
                else:
                    cols = list(schema.keys())
                    
            if cols:
                logger.info(f"KB {kb.id} ({kb.name}) has no chunks but has dataset_schema. Building schema-based summary text.")
                col_str = ", ".join(str(c) for c in cols)
                document_text = f"This is a structured dataset named {kb.name}. It contains the following columns: {col_str}."
                
                # Check for description or sheet name if available
                desc = schema.get("description", "") if isinstance(schema, dict) else ""
                if desc and isinstance(desc, str):
                    document_text += f" Description: {desc}"
            else:
                logger.warning(f"KB {kb.id} ({kb.name}) has no chunks, rows, or valid dataset_schema. Falling back to silently-degraded filename-only summary.")
                document_text = f"This is a structured dataset or file named {kb.name}. The content is stored externally (e.g. as parquet or s3 path) and is not available in chunk form."
        # Use a fast LLM call to summarize the document
        prompt = f"""
        You are an expert indexer. Summarize the following document accurately in 2-3 sentences.
        Focus strictly on the core topics, entities, and purpose of the document so a search engine can route queries to it.
        
        Title: {kb.name}
        Content Excerpt:
        {document_text[:4000]}
        
        Summary:
        """
        
        from app.core.llm.deepinfra_runtime import build_trusted_privacy_context

        pgw_ctx = build_trusted_privacy_context(
            request_id=f"kb-summary-{kb.id}",
            tenant_id=str(kb.tenant_id),
            user_id=str(kb.user_id) if kb.user_id is not None else None,
            session_id=f"kb-summary-{kb.id}",
            agent_id=str(kb.agent_id) if kb.agent_id is not None else None,
            source_module="kb_summary",
            purpose="kb_summary_embedding",
        )

        logger.info(f"Generating summary for KB: {kb.name} ({kb.id})")
        async with workflow_trace(
            name="kb_summary_embedding",
            module="kb_summary",
            entry_point="kb_summary",
            tenant_id=str(kb.tenant_id),
            user_id=str(kb.user_id) if kb.user_id is not None else "system",
            agent_id=str(kb.agent_id) if kb.agent_id is not None else "default",
            session_id=f"kb-summary-{kb.id}",
            request_id=f"kb-summary-{kb.id}",
            input={"kb_id": str(kb.id), "excerpt_chars": len(document_text[:4000])},
            metadata={"kb_id": str(kb.id)},
            omit_content=True,
        ) as sum_obs:
            llm = DeepInfraLLMClient()
            with stage_span(
                "kb_summary_llm_generation",
                input={"excerpt_chars": len(document_text[:4000])},
                omit_content=True,
            ):
                summary = await llm.generate(prompt, temperature=0.0, privacy_context=pgw_ctx)
            
            logger.info(f"Generated Summary: {summary.strip()}")
            
            # Generate the semantic centroid embedding
            logger.info(f"Generating embedding for KB summary...")
            with stage_span(
                "kb_summary_centroid_embedding",
                input={"summary_chars": len(summary.strip())},
                omit_content=True,
            ):
                embedding, emb_tokens = await EmbeddingGenerator.generate_embedding_with_usage(
                    f"Title: {kb.name}\nSummary: {summary.strip()}",
                    privacy_context=pgw_ctx,
                )
            
            # Save to DB
            kb.summary_embedding = embedding
            db.add(kb)
            await db.commit()
            sum_obs.set_output(
                output={
                    "summary_chars": len(summary.strip()),
                    "embedding_dim": len(embedding or []),
                    "embedding_usage_count": emb_tokens,
                    "usage_unit": "tokens",
                }
            )
            logger.info(f"Successfully generated and saved summary_embedding for KB: {kb.name}")
        
    except Exception as e:
        logger.error(f"Failed to generate summary embedding for KB {kb_id}: {e}", exc_info=True)
        try:
            await db.rollback()
        except Exception:
            pass
        # Re-raise so caller can handle/log it properly
        raise
