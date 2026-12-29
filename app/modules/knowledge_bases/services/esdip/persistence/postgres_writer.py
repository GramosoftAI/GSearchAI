import uuid
import logging
from typing import List
from dataclasses import asdict
from sqlalchemy.ext.asyncio import AsyncSession
from app.modules.knowledge_bases.models import DocumentChunk
from app.core.embeddings import EmbeddingGenerator
from app.core.observability import safe_span_update, stage_span
from ..domain.pipeline_context import PipelineContext

logger = logging.getLogger(__name__)

class PostgresWriter:
    def __init__(self, db: AsyncSession):
        self.db = db
        
    async def write(self, context: PipelineContext) -> PipelineContext:
        objects = [obj for obj in context.business_object_store.get_all() if not obj.state.value == "QUARANTINED"]
        total_chunks = len(objects)
        
        if total_chunks == 0:
            return context
            
        chunk_texts = []
        chunk_metadatas = []
        
        import datetime
        
        def serialize_dates(val):
            if isinstance(val, dict):
                return {k: serialize_dates(v) for k, v in val.items()}
            elif isinstance(val, list):
                return [serialize_dates(v) for v in val]
            elif isinstance(val, (datetime.datetime, datetime.date)):
                return val.isoformat()
            return val
            
        for obj in objects:
            semantic_parts = [f"{obj.entity_type}: {obj.id}"]
            for k, v in obj.attributes.items():
                if isinstance(v, (datetime.datetime, datetime.date)):
                    semantic_parts.append(f"{k}: {v.isoformat()}")
                else:
                    semantic_parts.append(f"{k}: {v}")
            for rel in obj.relationships:
                semantic_parts.append(f"{rel.predicate} ({rel.target_type}): {rel.target_id}")
                
            chunk_texts.append(" | ".join(semantic_parts))
            chunk_metadatas.append({
                "chunk_type": "business_object",
                "object_id": obj.id,
                "entity_type": obj.entity_type,
                "provenance": asdict(obj.provenance),
                "schema_snapshot_id": obj.schema_snapshot_id,
                "raw_data": serialize_dates(obj.attributes)
            })

        logger.info(f"Generating embeddings for {total_chunks} Business Objects...")
        from contextlib import nullcontext
        from app.core.llm.deepinfra_runtime import (
            build_trusted_privacy_context,
            get_active_privacy_context,
            privacy_request_context,
        )
        ctx_mgr = (
            nullcontext()
            if get_active_privacy_context() is not None
            else privacy_request_context(
                build_trusted_privacy_context(
                    request_id=context.request_id or f"esdip-{context.kb_id}",
                    tenant_id=str(context.tenant_id),
                    user_id=str(context.user_id) if getattr(context, "user_id", None) else None,
                    session_id=context.session_id or f"ingestion-{context.kb_id}",
                    agent_id=str(context.agent_id) if getattr(context, "agent_id", None) else None,
                    source_module="knowledge_base_esdip",
                    purpose="kb_business_object_embedding",
                )
            )
        )
        with ctx_mgr:
            with stage_span(
                "esdip_business_object_embeddings",
                input={"object_count": len(chunk_texts)},
                metadata={"object_count": len(chunk_texts)},
                omit_content=True,
                aggregate_gateway=True,
            ) as emb_sp:
                embeddings = await EmbeddingGenerator.generate_embeddings_batch(chunk_texts)
                safe_span_update(emb_sp, output={"embedding_count": len(embeddings)})

        chunk_ids = [str(uuid.uuid4()) for _ in range(total_chunks)]
        
        for idx in range(total_chunks):
            pg_chunk = DocumentChunk(
                id=uuid.UUID(chunk_ids[idx]),
                tenant_id=uuid.UUID(context.tenant_id),
                kb_id=uuid.UUID(context.kb_id),
                text=chunk_texts[idx],
                chunk_index=idx,
                embedding=embeddings[idx],
                metadata_json=chunk_metadatas[idx]
            )
            self.db.add(pg_chunk)
            
        context.log(f"Staged {total_chunks} Business Objects in PostgreSQL")
        return context
