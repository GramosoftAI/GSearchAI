"""
Chat Knowledge Service - The "Knowledge Flywheel"
Extracts structured triplets from chat conversations and merges them into the Neo4j graph.
"""

import logging
import uuid
from typing import List, Dict, Any
from datetime import datetime

from app.core.observability import (
    TraceCorrelationContext,
    get_langfuse_config,
    sanitize_error,
    start_trace,
    trace_scope,
)
from app.core.triplet_extractor import TripletExtractor, TripletGraphWriter, TripletExtractionResult
from .models import ChatMessage

logger = logging.getLogger(__name__)

class ChatKnowledgeService:
    """
    Orchestrates the "Session  Graph Sync".
    
    This service turns conversations into permanent knowledge.
    It is designed to run in the background after a chat turn is complete.
    """

    def __init__(self, tenant_id: str):
        self.tenant_id = tenant_id
        self.extractor = TripletExtractor()
        self.writer = TripletGraphWriter(tenant_id)

    async def sync_turn_to_graph(
        self, 
        session_id: str,
        kb_id: str,
        chunk_id: str,
        user_message: str, 
        assistant_message: str,
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        request_id: str | None = None,
        parent_correlation: TraceCorrelationContext | None = None,
        trace_enabled: bool | None = None,
    ) -> Dict[str, Any]:
        """
        Extract knowledge from a single conversation turn and persist to graph.
        Masks sensitive PII and redacts secrets BEFORE external LLM extraction or Neo4j storage.
        """
        logger.info(f" Syncing chat turn to graph: session={session_id[:8]}")
        from app.core.llm.deepinfra_runtime import (
            build_trusted_privacy_context,
            get_shared_privacy_gateway,
            privacy_request_context,
        )

        # Sanitize raw turn locally BEFORE any external LLM call or Neo4j graph write
        pgw = get_shared_privacy_gateway()
        pgw_ctx = build_trusted_privacy_context(
            request_id=request_id or f"chat-flywheel-{uuid.uuid4().hex}",
            tenant_id=self.tenant_id,
            user_id=user_id or session_id,
            session_id=session_id,
            agent_id=agent_id or kb_id,
            source_module="chat_knowledge_flywheel",
            purpose="graph_flywheel_sync",
        )
        cfg = get_langfuse_config()
        if trace_enabled is False:
            bg_enabled = False
        else:
            bg_enabled = bool(cfg.is_active and cfg.trace_background_jobs)

        bg_trace = start_trace(
            name="chat_knowledge_flywheel_sync",
            module="chats",
            tenant_id=str(self.tenant_id),
            user_id=str(user_id or session_id),
            agent_id=str(agent_id or kb_id),
            session_id=str(session_id),
            request_id=pgw_ctx.request_id,
            entry_point="chats.knowledge_flywheel",
            tags=["chats", "background", "knowledge_flywheel"],
            correlation=parent_correlation,
            link_as_child=False,
            enabled_override=bg_enabled,
            metadata={"kb_id": str(kb_id), "chunk_id": str(chunk_id)},
        )
        san_user, scope = pgw.sanitize(user_message or "", context=pgw_ctx)
        san_asst, scope = pgw.sanitize(assistant_message or "", context=pgw_ctx, scope=scope)
        scope.clear()

        combined_text = (
            f"User context/question: {san_user.sanitized_text}\n"
            f"Assistant fact/answer: {san_asst.sanitized_text}"
        )

        with trace_scope(bg_trace):
          try:
            # Extract Triplets strictly within validated PrivacyRequestContext
            with bg_trace.span("flywheel_triplet_extraction", metadata={"chunk_id": str(chunk_id)}):
                with privacy_request_context(pgw_ctx):
                    result = await self.extractor.extract_from_chunk(
                        chunk_id=chunk_id,
                        chunk_text=combined_text
                    )
            result.kb_id = kb_id  # Ensure the result knows which KB it belongs to
            
            if not result.triplets:
                logger.debug(f" No clear facts extracted from session turn {session_id[:8]}")
                bg_trace.finish(status="success", metadata={"triplets_created": 0})
                return {"success": True, "triplets_created": 0}
            
            # Persist masked/sanitized triplets to Graph
            with bg_trace.span("flywheel_graph_persist", metadata={"triplet_count": len(result.triplets)}):
                with privacy_request_context(pgw_ctx):
                    persist_result = await self.writer.persist_triplets([result])
            
            logger.info(
                f" Knowledge Flywheel: Extracted {persist_result.get('triplets_created', 0)} "
                f"triplets from session {session_id[:8]}"
            )
            bg_trace.finish(
                status="success",
                metadata={"triplets_created": persist_result.get("triplets_created", 0)},
            )
            return {
                "success": True,
                "session_id": session_id,
                **persist_result
            }

          except Exception as e:
            bg_trace.finish(status="error", error=sanitize_error(e))
            logger.error(f" Failed to sync chat to graph: {e}")
            return {"success": False, "error": str(e)}

    @staticmethod
    async def run_sync_background(
        tenant_id: str,
        session_id: str,
        kb_id: str,
        chunk_id: str,
        user_message: str,
        assistant_message: str,
        user_id: str | None = None,
        agent_id: str | None = None,
        request_id: str | None = None,
        parent_correlation: TraceCorrelationContext | None = None,
        trace_enabled: bool | None = None,
    ):
        """
        Entry point for FastAPI BackgroundTasks.
        Ensures errors don't crash the main thread.
        """
        try:
            service = ChatKnowledgeService(tenant_id)
            await service.sync_turn_to_graph(
                session_id=session_id, 
                kb_id=kb_id, 
                chunk_id=chunk_id,
                user_message=user_message, 
                assistant_message=assistant_message,
                user_id=user_id,
                agent_id=agent_id,
                request_id=request_id,
                parent_correlation=parent_correlation,
                trace_enabled=trace_enabled,
            )
        except Exception as e:
            logger.error(f"Background Sync Error: {e}")
