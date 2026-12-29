"""Chat Service - Business logic for chat history and memory injection

ARCHITECTURE:
    ChatService wraps around the existing RAGService WITHOUT modifying it.
    Memory injection is done by augmenting the query string with conversation
    history BEFORE passing it to RAGService.generate_answer().

NON-BREAKING DESIGN:
    - RAGService.generate_answer() signature is UNCHANGED
    - Memory context is prepended to the query string
    - If memory injection fails, the original query is used (graceful fallback)
    - ChatService is a NEW layer on top, not a modification

MEMORY INJECTION STRATEGY:
    1. Load last N messages from session (default: 10 messages = 5 turns)
    2. Format as "CONVERSATION HISTORY:" block
    3. Append "CURRENT QUESTION:" with the user's new message
    4. Pass the augmented string as the query to RAGService

    The LLM sees both KB context (from RAG pipeline) AND conversation context
    (from memory injection), enabling coherent multi-turn conversations.

MEMORY WINDOW:
    - Default: 10 messages (5 user + 5 assistant = 5 turns)
    - Configurable per request (memory_window param)
    - Only recent messages loaded (not entire history)
    - Token-efficient: ~200-400 tokens for 5 turns
"""

import logging
from contextlib import nullcontext
from typing import Optional, List, Dict, Any
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from .repository import ChatRepository
from .models import ChatSession, ChatMessage
from ..rag.service import RAGService
from ..knowledge_bases.repository import KnowledgeBaseRepository
from ...core.memory.consolidation import MemoryConsolidator
from ...core.memory.personalization import PersonalMemoryService
from ...core.observability import (
    TraceCorrelationContext,
    get_active_trace,
    get_langfuse_config,
    inject_traceparent,
    sanitize_error,
    start_trace,
    trace_scope,
)

import httpx
import os
import time
import asyncio

logger = logging.getLogger(__name__)

# Default memory window: 10 messages = 5 conversation turns
DEFAULT_MEMORY_WINDOW = 10
# Max memory window to prevent token overflow
MAX_MEMORY_WINDOW = 20

# Shared persistent HTTP client & circuit breaker for Memory API
_memory_client: Optional[httpx.AsyncClient] = None
_resolved_memory_api_url: Optional[str] = None
_memory_api_last_failed: float = 0.0
_CIRCUIT_BREAKER_COOLDOWN = 30.0  # seconds


async def _get_memory_http_client() -> httpx.AsyncClient:
    """Get or create shared persistent HTTP client for Memory API with fast timeouts."""
    global _memory_client
    if _memory_client is None or _memory_client.is_closed:
        _memory_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=0.5, read=1.5, write=1.0, pool=2.0),
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=10),
        )
    return _memory_client


async def _fetch_memory_guidance(
    query: str, session_id: str, agent_id: str, user_id: str, tenant_id: str
) -> str:
    """Fast-failover retrieval of episodic guidance from memory-api."""
    global _resolved_memory_api_url, _memory_api_last_failed

    now = time.time()
    if _memory_api_last_failed > 0 and (now - _memory_api_last_failed) < _CIRCUIT_BREAKER_COOLDOWN:
        return ""

    payload = {
        "query": query,
        "session_id": session_id,
        "agent_id": agent_id,
        "user_id": user_id,
        "tenant_id": tenant_id,
    }

    client = await _get_memory_http_client()

    # Fast path: Use previously resolved URL if available
    if _resolved_memory_api_url:
        try:
            tp_headers = inject_traceparent()
            post_kwargs = {"json": payload, "timeout": 0.8}
            if tp_headers:
                post_kwargs["headers"] = tp_headers
            resp = await client.post(
                f"{_resolved_memory_api_url}/process-turn", **post_kwargs
            )
            if resp.status_code == 200:
                data = resp.json()
                return data.get("guidance_context") or ""
        except Exception:
            _resolved_memory_api_url = None

    # Discovery path: probe candidate URLs concurrently with short timeout
    memory_api_base = os.getenv("MEMORY_API_BASE_URL", "http://memory-api:8001").rstrip("/")
    candidate_bases = [
        memory_api_base,
        "http://localhost:8003/api/v1/memory",
        "http://127.0.0.1:8003/api/v1/memory",
        "http://localhost:8002/api/v1/memory",
        "http://memory-api:8001/api/v1/memory",
    ]
    # Normalize candidate URLs
    candidate_urls = []
    for b in list(dict.fromkeys(candidate_bases)):
        b_clean = b.rstrip("/")
        if not b_clean.endswith("/api/v1/memory"):
            candidate_urls.append(f"{b_clean}/api/v1/memory/process-turn")
        else:
            candidate_urls.append(f"{b_clean}/process-turn")

    async def _try_url(url: str):
        try:
            tp_headers = inject_traceparent()
            post_kwargs = {"json": payload, "timeout": 0.5}
            if tp_headers:
                post_kwargs["headers"] = tp_headers
            resp = await client.post(url, **post_kwargs)
            if resp.status_code == 200:
                base = url.rsplit("/process-turn", 1)[0]
                return base, resp.json()
        except Exception:
            pass
        return None, None

    try:
        tasks = [_try_url(url) for url in candidate_urls]
        done, pending = await asyncio.wait(
            [asyncio.create_task(t) for t in tasks],
            timeout=0.6,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for p in pending:
            p.cancel()

        for d in done:
            base_url, res = d.result()
            if base_url and res:
                _resolved_memory_api_url = base_url
                _memory_api_last_failed = 0.0
                return res.get("guidance_context") or ""
    except Exception as e:
        logger.debug(f"Memory API fast discovery note: {e}")

    _memory_api_last_failed = time.time()
    return ""


async def _save_memory_turn_background(
    payload: dict,
    *,
    parent_correlation: Optional[TraceCorrelationContext] = None,
    trace_enabled: Optional[bool] = None,
):
    """Fire-and-forget background task to persist chat turns to Memory API without blocking responses."""
    global _resolved_memory_api_url
    cfg = get_langfuse_config()
    if trace_enabled is False:
        bg_enabled = False
    elif trace_enabled is True:
        bg_enabled = bool(cfg.is_active and cfg.trace_background_jobs)
    else:
        bg_enabled = bool(cfg.is_active and cfg.trace_background_jobs)

    bg_trace = start_trace(
        name="memory_save_turn_background",
        module="chats",
        tenant_id=str(payload.get("tenant_id") or "default"),
        user_id=str(payload.get("user_id") or "system"),
        agent_id=str(payload.get("agent_id") or "default"),
        session_id=str(payload.get("session_id") or "default"),
        entry_point="chats.memory_save_turn_background",
        tags=["chats", "background", "memory_api"],
        correlation=parent_correlation,
        link_as_child=False,
        enabled_override=bg_enabled,
        metadata={"has_resolved_url": bool(_resolved_memory_api_url)},
    )
    with trace_scope(bg_trace):
        try:
            client = await _get_memory_http_client()
            target_url = (
                f"{_resolved_memory_api_url}/save-turn"
                if _resolved_memory_api_url
                else "http://memory-api:8001/api/v1/memory/save-turn"
            )
            tp_headers = inject_traceparent()
            post_kwargs = {"json": payload, "timeout": 2.0}
            if tp_headers:
                post_kwargs["headers"] = tp_headers
            await client.post(target_url, **post_kwargs)
            bg_trace.finish(status="success")
        except Exception as e:
            bg_trace.finish(status="error", error=sanitize_error(e))
            logger.debug(f"Background save-turn to memory-api note: {e}")


class ChatService:
    """
    Chat service - orchestrates conversation persistence and memory injection.

    RESPONSIBILITIES:
    1. Session lifecycle (create, list, delete)
    2. Message persistence (save user + assistant messages)
    3. Memory injection (augment RAG query with conversation history)
    4. RAG orchestration (call existing RAGService with augmented query)

    MULTI-TENANCY:
    - tenant_id passed at init (from middleware)
    - All operations scoped to tenant
    - RAGService inherits tenant context
    """

    def __init__(self, db: AsyncSession, tenant_id: str):
        """
        Initialize Chat service for tenant.

        Args:
            db: Database session
            tenant_id: Tenant UUID (from middleware, never from request)
        """
        self.db = db
        self.tenant_id = tenant_id
        self.chat_repo = ChatRepository(db, tenant_id)
        self.rag_service = RAGService(db=db, tenant_id=tenant_id)
        self.kb_repo = KnowledgeBaseRepository(db, tenant_id)

    # ========================================================================
    # SESSION MANAGEMENT
    # ========================================================================

    async def create_session(
        self,
        agent_id: str,
        user_id: str,
        title: Optional[str] = None,
    ) -> ChatSession:
        """
        Create a new chat session.

        Args:
            agent_id: Agent UUID
            user_id: User UUID
            title: Optional title (auto-generated if omitted)

        Returns:
            Created ChatSession
        """
        session = await self.chat_repo.create_session(
            agent_id=agent_id,
            user_id=user_id,
            title=title or "New Conversation",
        )
        await self.db.commit()

        logger.info(f" New chat session created: {session.id}")
        return session

    async def list_sessions(
        self,
        agent_id: str,
        user_id: str,
        limit: int = 50,
        offset: int = 0,
        include_messages: bool = True,
    ) -> tuple:
        """
        List chat sessions for a user+agent pair.

        Args:
            agent_id: Agent UUID
            user_id: User UUID
            limit: Max results
            offset: Pagination offset
            include_messages: Whether to load and attach messages to sessions

        Returns:
            Tuple of (sessions, total_count)
        """
        sessions, total = await self.chat_repo.list_sessions_by_agent(
            agent_id=agent_id,
            user_id=user_id,
            limit=limit,
            offset=offset,
        )

        if not sessions:
            return [], total

        if include_messages:
            session_ids = [s.id for s in sessions]
            messages = await self.chat_repo.get_messages_for_sessions(session_ids)

            # Group messages by session_id
            from collections import defaultdict
            messages_by_session = defaultdict(list)
            for msg in messages:
                messages_by_session[msg.session_id].append(msg)

            # Attach messages to session models
            for session in sessions:
                session.messages = messages_by_session.get(session.id, [])

        return sessions, total

    async def get_session_with_messages(
        self,
        session_id: str,
    ) -> Optional[Dict[str, Any]]:
        """
        Get a session with all its messages.

        Args:
            session_id: Session UUID

        Returns:
            Dict with session metadata and messages, or None
        """
        session = await self.chat_repo.get_session_by_id(session_id)
        if not session:
            return None

        messages = await self.chat_repo.get_messages(session_id)

        return {
            "session": session,
            "messages": messages,
        }

    async def update_session(
        self,
        session_id: str,
        title: Optional[str] = None,
    ) -> Optional[ChatSession]:
        """
        Update session metadata (e.g., rename).

        Args:
            session_id: Session UUID
            title: New title

        Returns:
            Updated session or None
        """
        session = await self.chat_repo.update_session(
            session_id=session_id,
            title=title,
        )
        if session:
            await self.db.commit()
        return session

    async def delete_session(self, session_id: str) -> bool:
        """
        Soft-delete a chat session.

        Args:
            session_id: Session UUID

        Returns:
            True if deleted, False if not found
        """
        deleted = await self.chat_repo.soft_delete_session(session_id)
        if deleted:
            await self.db.commit()
            logger.info(f" Chat session deleted: {session_id}")
        return deleted

    # ========================================================================
    # SEND MESSAGE (Core Feature)
    # ========================================================================

    async def send_message(
        self,
        agent_id: str,
        user_id: str,
        message: str,
        session_id: Optional[str] = None,
        top_k: int = 10,
        max_depth: int = 2,
        memory_window: int = DEFAULT_MEMORY_WINDOW,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        active = get_active_trace()
        own_trace = None
        if active is None:
            own_trace = start_trace(
                name="chat_send_message",
                module="chats",
                tenant_id=str(self.tenant_id or "default"),
                user_id=str(user_id or "system"),
                agent_id=str(agent_id),
                session_id=str(session_id or "pending"),
                request_id=request_id,
                input=message,
                entry_point="ChatService.send_message",
                tags=["chats"],
                metadata={"top_k": top_k, "max_depth": max_depth, "memory_window": memory_window},
            )

        with (trace_scope(own_trace) if own_trace is not None else nullcontext()):
            cur_trace = get_active_trace()
            trace_enabled = cur_trace is not None and not getattr(cur_trace, "is_noop", True)
            span_cm = (
                cur_trace.span(
                    "chat_send_message",
                    input=message,
                    metadata={"top_k": top_k, "max_depth": max_depth},
                )
                if trace_enabled and own_trace is None
                else nullcontext()
            )
            with span_cm as chat_span:
                try:
                    res = await self._send_message_impl(
                        agent_id=agent_id,
                        user_id=user_id,
                        message=message,
                        session_id=session_id,
                        top_k=top_k,
                        max_depth=max_depth,
                        memory_window=memory_window,
                        request_id=request_id,
                    )
                    out_meta = {
                        "session_id": res.get("session_id") if isinstance(res, dict) else session_id,
                        "source_count": len((res.get("sources") or []) if isinstance(res, dict) else []),
                        "memory_used": bool(res.get("memory_used", False)) if isinstance(res, dict) else False,
                        "conversation_turns": res.get("conversation_turns", 0) if isinstance(res, dict) else 0,
                    }
                    if chat_span is not None:
                        chat_span.update(
                            output=res.get("answer") if isinstance(res, dict) else None,
                            metadata=out_meta,
                        )
                    if own_trace is not None:
                        own_trace.finish(
                            status="success",
                            output=res.get("answer") if isinstance(res, dict) else None,
                            metadata=out_meta,
                        )
                    return res
                except Exception as exc:
                    if chat_span is not None:
                        chat_span.set_error(exc)
                    if own_trace is not None:
                        own_trace.finish(status="error", error=sanitize_error(exc))
                    raise

    async def _send_message_impl(
        self,
        agent_id: str,
        user_id: str,
        message: str,
        session_id: Optional[str] = None,
        top_k: int = 10,
        max_depth: int = 2,
        memory_window: int = DEFAULT_MEMORY_WINDOW,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Send a message to an agent and get a response.

        CRITICAL FLOW:
        1. Create or retrieve session
        2. Save user message
        3. Load conversation history (memory)
        4. Augment query with memory context
        5. Call RAGService.generate_answer() (EXISTING - UNTOUCHED)
        6. Save assistant response
        7. Return response with session ID

        NON-BREAKING:
        - RAGService is called with augmented query string
        - No changes to RAGService signature or logic
        - Memory injection is purely additive

        Args:
            agent_id: Agent UUID
            user_id: User UUID
            message: User's message text
            session_id: Existing session ID (creates new if None)
            top_k: RAG seed chunks
            max_depth: RAG graph expansion depth
            memory_window: Number of recent messages for context

        Returns:
            Dict with answer, sources, session_id, memory metadata
        """
        logger.info(
            f" ChatService: message for agent={agent_id}, "
            f"session={session_id or 'NEW'}, len={len(message)}"
        )

        # ============= STEP 1: GET OR CREATE SESSION =============
        if session_id:
            session = await self.chat_repo.get_session_by_id(session_id)
            if not session:
                logger.warning(f"Session {session_id} not found, creating new")
                session = await self.chat_repo.create_session(
                    agent_id=agent_id,
                    user_id=user_id,
                )
        else:
            session = await self.chat_repo.create_session(
                agent_id=agent_id,
                user_id=user_id,
            )

        session_id = str(session.id)
        logger.debug(f"Using session: {session_id}")

        # ============= STEP 2: SAVE USER MESSAGE =============
        user_msg = await self.chat_repo.add_message(
            session_id=session_id,
            role="user",
            content=message,
        )
        logger.debug(f"Saved user message at position {user_msg.position}")

        # ============= STEP 3: LOAD MEMORY (CONVERSATION HISTORY & USER PREFERENCES) =============
        memory_used = False
        augmented_query = message
        conversation_turns = 0

        # 3a. Load long-term persistent user preferences and episodic memory from memory-api (fast failover)
        episodic_guidance = ""
        try:
            episodic_guidance = await _fetch_memory_guidance(
                query=message,
                session_id=session_id,
                agent_id=agent_id,
                user_id=user_id,
                tenant_id=self.tenant_id,
            )
        except Exception as pe:
            logger.debug(f"Memory API guidance fetch note: {pe}")

        # 3b. Load in-session recent conversation turns
        if session.message_count > 1:  # >1 because we just added the user message
            try:
                memory_messages = await self.chat_repo.get_recent_messages(
                    session_id=session_id,
                    count=min(memory_window, MAX_MEMORY_WINDOW),
                )

                # Exclude the message we just added (it's the current question)
                history_messages = [
                    m for m in memory_messages if str(m.id) != str(user_msg.id)
                ]

                if history_messages:
                    augmented_query = self._format_memory_context(
                        history=history_messages,
                        current_query=message,
                    )
                    memory_used = True
                    conversation_turns = sum(
                        1 for m in history_messages if m.role == "user"
                    )

                    logger.info(
                        f" Memory injected: {len(history_messages)} messages, "
                        f"{conversation_turns} turns"
                    )

            except Exception as e:
                # GRACEFUL FALLBACK: If memory fails, use original query
                logger.warning(
                    f" Memory injection failed: {e}. Using original query."
                )
                augmented_query = message
                memory_used = False

        # 3c. Prepend persistent user profile & preference context if available
        if episodic_guidance:
            guidance_block = (
                "### MANDATORY USER PREFERENCES & MEMORY DIRECTIVES\n"
                f"{episodic_guidance}\n\n"
            )
            augmented_query = guidance_block + augmented_query
            memory_used = True

        # ============= STEP 4: RESOLVE KBs (Agent can own Document KBs and/or DB KBs) =============
        kbs, _ = await self.kb_repo.list_by_agent(agent_id, limit=10)
        from app.modules.database_knowledgebase.structured_records.hybrid_orchestrator import AgentSourceInventory
        has_structured = await AgentSourceInventory.has_structured_sources(self.db, self.tenant_id, agent_id)
        if not kbs and not has_structured:
            # Save error as assistant message
            error_msg = "No knowledge base found for this agent. Please add a knowledge base first."
            await self.chat_repo.add_message(
                session_id=session_id,
                role="assistant",
                content=error_msg,
                metadata={"error": True},
            )
            await self.db.commit()

            return {
                "session_id": session_id,
                "answer": error_msg,
                "sources": [],
                "context": None,
                "message_position": user_msg.position + 1,
                "memory_used": memory_used,
                "conversation_turns": conversation_turns,
            }

        kb_ids = [str(kb.id) for kb in kbs]

        # ============= STEP 5: CALL RAG SERVICE (EXISTING - UNTOUCHED) =============
        logger.debug("Calling RAGService.generate_answer() with augmented query...")
        try:
            rag_response = await self.rag_service.generate_answer(
                query=augmented_query,
                agent_id=agent_id,
                kb_id=kb_ids,
                user_id=user_id,
                session_id=session_id,
                top_k=top_k,
                max_depth=max_depth,
                request_id=request_id,
            )
        except Exception as e:
            logger.error(f" RAG generation failed: {e}")
            # Save error as assistant message
            error_answer = (
                "I'm sorry, I encountered an error while processing your question. "
                "Please try again."
            )
            await self.chat_repo.add_message(
                session_id=session_id,
                role="assistant",
                content=error_answer,
                metadata={"error": True, "error_detail": str(e)},
            )
            await self.db.commit()

            return {
                "session_id": session_id,
                "answer": error_answer,
                "sources": [],
                "context": None,
                "message_position": user_msg.position + 1,
                "memory_used": memory_used,
                "conversation_turns": conversation_turns,
            }

        # ============= STEP 6: EXTRACT ANSWER =============
        # RAG service returns error dict or success dict
        if "error" in rag_response and rag_response.get("answer") is None:
            answer = rag_response.get(
                "error",
                "I couldn't find relevant information to answer your question.",
            )
            sources = []
            context_info = None
        else:
            answer = rag_response.get("answer", "No answer generated.")
            sources = rag_response.get("sources", [])
            context_info = rag_response.get("context")

        # ============= STEP 7: SAVE ASSISTANT RESPONSE =============
        assistant_metadata = {
            "sources": sources,
            "memory_used": memory_used,
            "conversation_turns": conversation_turns,
        }

        # Add RAG stats if available
        if "stats" in rag_response:
            assistant_metadata["stats"] = rag_response["stats"]
        if "confidence" in rag_response:
            assistant_metadata["confidence"] = rag_response["confidence"]

        assistant_msg = await self.chat_repo.add_message(
            session_id=session_id,
            role="assistant",
            content=answer,
            metadata=assistant_metadata,
        )

        # ============= STEP 8: COMMIT ALL CHANGES =============
        await self.db.commit()
        logger.info(
            f" Chat complete: session={session_id}, "
            f"answer_len={len(answer)}, sources={len(sources)}, "
            f"memory={'ON' if memory_used else 'OFF'}"
        )

        # Trigger Standalone Memory API Save-Turn (Non-blocking background task)
        cur_trace = get_active_trace()
        bg_trace_allowed = cur_trace is not None and not getattr(cur_trace, "is_noop", True)
        parent_corr = cur_trace.get_correlation_context() if bg_trace_allowed else None
        bg_trace_flag = False if (cur_trace is not None and getattr(cur_trace, "is_noop", True)) else None

        try:
            payload = {
                "query": message,
                "ai_response": answer,
                "session_id": session_id,
                "agent_id": agent_id,
                "user_id": user_id,
                "tenant_id": self.tenant_id,
                "metadata": {"source_doc_count": len(sources)}
            }
            asyncio.create_task(
                _save_memory_turn_background(
                    payload,
                    parent_correlation=parent_corr,
                    trace_enabled=bg_trace_flag,
                )
            )
        except Exception as me:
            logger.debug(f"Failed to dispatch background save-turn: {me}")

        # ============= STEP 9: MEMORY CONSOLIDATION (Pattern #11) =============
        # Trigger background consolidation to update Knowledge Graph with new facts
        # Feature-flagged: Only runs if triplet extraction is enabled
        from ...core.config import get_settings
        settings = get_settings()

        if settings.use_triplet_extraction:
            try:
                consolidator = MemoryConsolidator(self.tenant_id)
                # Run as fire-and-forget background task
                asyncio.create_task(
                    consolidator.consolidate_interaction(
                        user_message=message,
                        assistant_message=answer,
                        session_id=session_id,
                        agent_id=agent_id,
                        user_id=user_id,
                        request_id=request_id,
                        parent_correlation=parent_corr,
                        trace_enabled=bg_trace_flag,
                    )
                )
                logger.debug(f" Consolidation task triggered for session {session_id}")

                # --- ADDED: Personal Memory (Mem0 Pattern) ---
                if settings.use_personal_memory:
                    personal_memory = PersonalMemoryService(self.tenant_id)
                    asyncio.create_task(
                        personal_memory.add_memory(
                            user_id=user_id,
                            message=message,
                            session_id=session_id,
                            agent_id=agent_id,
                            request_id=request_id,
                            parent_correlation=parent_corr,
                            trace_enabled=bg_trace_flag,
                        )
                    )
                    logger.debug(f" Personal memory task triggered for user {user_id[:8]}")
            except Exception as e:
                logger.warning(f" Failed to trigger memory consolidation: {e}")
        else:
            logger.debug(" Memory consolidation skipped (feature disabled in config)")

        return {
            "session_id": session_id,
            "answer": answer,
            "sources": sources,
            "context": context_info,
            "message_position": assistant_msg.position,
            "memory_used": memory_used,
            "conversation_turns": conversation_turns,
        }

    # ========================================================================
    # MEMORY FORMATTING
    # ========================================================================

    def _format_memory_context(
        self,
        history: List[ChatMessage],
        current_query: str,
    ) -> str:
        """
        Format conversation history into a memory context block
        that is prepended to the user's query.

        OUTPUT FORMAT:
            CONVERSATION HISTORY (for context):
            User: What is GraphRAG?
            Assistant: GraphRAG combines graph databases with RAG...
            User: How does it compare?
            Assistant: Compared to traditional RAG...
            ---
            CURRENT QUESTION: Tell me more about the entity extraction part

        DESIGN DECISIONS:
        - Clear separator between history and current question
        - Role labels (User/Assistant) for LLM comprehension
        - Truncation on long messages to stay within token budget
        - "CONVERSATION HISTORY" label signals the LLM this is context, not instruction

        Args:
            history: List of previous messages (chronological order)
            current_query: The current user message

        Returns:
            Augmented query string with conversation history prepended
        """
        if not history:
            return current_query

        # Build conversation history block
        history_lines = []
        for msg in history:
            role_label = "User" if msg.role == "user" else "Assistant"
            # Truncate long messages to save tokens (max 300 chars per message)
            content = msg.content
            if len(content) > 300:
                content = content[:297] + "..."
            history_lines.append(f"{role_label}: {content}")

        history_block = "\n".join(history_lines)

        # Format augmented query
        augmented = (
            f"CONVERSATION HISTORY (for context):\n"
            f"{history_block}\n"
            f"---\n"
            f"CURRENT QUESTION: {current_query}"
        )

        logger.debug(
            f"Memory context: {len(history)} messages, "
            f"{len(augmented)} chars total"
        )

        return augmented

    async def save_message_feedback(
        self,
        message_id: str,
        feedback_type: str,
        feedback_reason: Optional[str] = None,
        feedback_score: Optional[int] = None,
    ) -> ChatMessage:
        """
        Save feedback for a message.
        """
        # Validate feedback_type
        if feedback_type not in ["thumbs_up", "thumbs_down"]:
            raise ValueError("feedback_type must be either 'thumbs_up' or 'thumbs_down'")

        # Fetch message
        message = await self.chat_repo.get_message_by_id(message_id)
        if not message:
            raise KeyError("Message not found")

        # Ensure message role is assistant
        if message.role != "assistant":
            raise ValueError("Feedback can only be submitted for assistant messages")

        # Save and commit
        updated_message = await self.chat_repo.save_message_feedback(
            message=message,
            feedback_type=feedback_type,
            feedback_reason=feedback_reason,
            feedback_score=feedback_score,
        )
        await self.db.commit()
        return updated_message
