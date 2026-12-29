import hashlib
import json
import logging
import httpx
import os
import time
import uuid
from typing import Awaitable, Callable, Optional
from uuid import UUID
from fastapi import WebSocket, WebSocketDisconnect
from app.core.observability import (
    detect_inline_llm_error,
    get_langfuse_config,
    sanitize_error,
    sanitize_text_for_trace,
    start_trace,
    summarize_sources,
    trace_scope,
)
from .schemas import UnifiedChatRequest
from .events import LoopEvent
from .adapters import ChannelAdapter
from .escalation import detect_escalation_intent

logger = logging.getLogger(__name__)

def resolve_memory_api_base_url() -> str:
    configured = os.getenv("MEMORY_API_BASE_URL", "").strip()
    if configured:
        return configured.rstrip("/")
    env_host = os.getenv("MEMORY_API_HOST", "").strip()
    if env_host:
        return env_host.rstrip("/")
    return "http://127.0.0.1:4917"

async def _persist_partial(db, chat_service, session_id, user_id, query, response_buffer, reason: str, channel: str = "websocket") -> None:
    try:
        from app.modules.privacy_gateway.enforcement import ResponseInspector

        raw_partial = "".join(response_buffer)
        safe_partial = ResponseInspector().inspect_text(
            raw_partial,
            scrub_leaked_secrets=True,
            scrub_leaked_pii=False,
            strict_unowned_placeholders=True,
            fail_closed_on_error=False,
        ).inspected_text
        try:
            await db.rollback()
        except Exception:
            pass
        await chat_service.chat_repo.add_message(
            session_id=session_id,
            role="assistant",
            content=safe_partial,
            metadata={
                "sources": [],
                "status": "partial_failure",
                "failure_reason": reason,
                "channel": channel,
            },
        )
        await db.commit()
    except Exception as e:
        logger.error(f"Failed to persist partial response: {e}")

def _rag_chunk_to_loop_event(chunk: str) -> LoopEvent:
    # RAGService yields chunks. If it's a JSON string with type "metadata", it's sources.
    # Otherwise it's a content token.
    try:
        if chunk.startswith("{") and ("type" in chunk or "error" in chunk):
            parsed = json.loads(chunk)
            if parsed.get("type") == "metadata":
                return LoopEvent(type="sources", sources=parsed.get("sources", []), triplets=parsed.get("triplets", []))
            elif parsed.get("type") == "clarification_needed":
                return LoopEvent(
                    type="clarification_needed", 
                    text=parsed.get("plain_text_fallback"), 
                    clarification=parsed,
                    candidates=parsed.get("candidates")
                )
            elif "error" in parsed:
                return LoopEvent(type="error", error_detail=parsed["error"])
    except (json.JSONDecodeError, TypeError):
        pass
    
    return LoopEvent(type="token", text=chunk)

async def run_unified_rag_websocket_loop(
    websocket: WebSocket,
    db,
    agent_id: str,
    tenant_id: str,
    user_id: str,
    kb_ids: list,
    adapter: ChannelAdapter,
    chat_service,
    rag_service,
    session_id: str = None,
    enable_memory: bool = True,
    pre_turn_check: Optional[Callable[[], Awaitable[bool]]] = None,
    on_turn_start: Optional[Callable[[Optional[str]], Awaitable[None]]] = None,
    on_turn_end: Optional[Callable[[Optional[str]], Awaitable[None]]] = None,
    attachment_user_id: Optional[str] = None,
    attachment_enabled_check: Optional[Callable[[], Awaitable[bool]]] = None,
) -> None:
    """
    Channel-agnostic execution core for WebSockets.
    """
    from .service import execute_rag

    channel = getattr(adapter, "channel", "websocket")
    active_session_id = session_id
    active_target_kb_id: Optional[str] = None

    while True:
        try:
            raw_payload = await adapter.receive(websocket)
        except WebSocketDisconnect:
            return

        try:
            request = UnifiedChatRequest.from_raw(raw_payload)
        except ValueError as e:
            await adapter.send_error(websocket, str(e))
            continue

        if pre_turn_check is not None:
            allowed = await pre_turn_check()
            if not allowed:
                continue

        if pre_turn_check is not None:
            allowed = await pre_turn_check()
            if not allowed:
                continue

        turn_start_time = time.perf_counter()

        if not active_session_id and request.session_id:
            active_session_id = request.session_id

        if not active_session_id:
            try:
                default_title = "Website Chat" if channel == "embed" else "New Conversation"
                new_session = await chat_service.chat_repo.create_session(
                    agent_id=agent_id,
                    user_id=user_id,
                    title=default_title,
                )
                active_session_id = str(new_session.id)
                await db.commit()
            except Exception as e:
                logger.error(f"Failed to auto-create session: {e}")

        strict_ephemeral = bool(request.strict_ephemeral_chat)
        if active_session_id and not strict_ephemeral:
            try:
                user_msg_meta = {"file": request.file} if getattr(request, "file", None) else None
                await chat_service.chat_repo.add_message(
                    session_id=active_session_id,
                    role="user",
                    content=request.query,
                    metadata=user_msg_meta,
                )
                await db.commit()
            except Exception as e:
                logger.error(f"Failed to persist user message: {e}")

        async def _forward_event(event: LoopEvent):
            await adapter.send(websocket, event)

        turn_started = False
        try:
            if on_turn_start is not None:
                await on_turn_start(active_session_id)
                turn_started = True

            async def _fetch_chat_history():
                if active_session_id:
                    return await chat_service.chat_repo.get_recent_messages(
                        session_id=active_session_id, count=10
                    )
                return []
            
            # Await ONLY chat history synchronously
            history_messages = await _fetch_chat_history()

            # Original query is immutable from this point forward
            original_query = request.query
            logger.info("QUERY_FIDELITY | original=%r | rewriter=removed", original_query)

            # 3. Graph Memory Context Formatting
            chat_history_str = None
            if history_messages:
                chat_history_str = chat_service._format_memory_context(
                    history=history_messages, current_query=original_query
                )


            # 4. Retrieve any active Instant PDF evidence (session or agent-scoped) AND run unified LangGraph RAG pipeline
            from app.modules.instant_pdf.integration.conversation_adapter import ConversationPDFAdapter

            req_target_kb = getattr(request, "target_kb_id", None)
            req_ephem_ids = list(request.ephemeral_doc_ids or [])
            req_just_attached = bool(getattr(request, "just_attached_ephemeral", False))
            # Support clicking an ephem_* candidate from clarification_needed
            if req_target_kb and str(req_target_kb).startswith("ephem_"):
                req_ephem_ids = [req_target_kb]
                req_target_kb = None
                req_just_attached = True

            effective_ephem_user_id = attachment_user_id or user_id
            attachments_allowed = True
            if attachment_enabled_check is not None:
                attachments_allowed = bool(await attachment_enabled_check())

            has_ephemeral_pdfs = False
            ephemeral_context_text = ""
            ephemeral_sources = []
            ephemeral_doc_names = []
            ephemeral_doc_items = []
            ephemeral_strong_match = False
            source_origin = None
            attached_filenames = []
            has_error = False
            msg_metadata = {"status": "complete"}
            response_buffer = []
            collected_sources = []
            full_response = ""

            requested_ephemeral_access = bool(
                req_ephem_ids
                or req_just_attached
                or (getattr(request, "target_kb_id", None) and str(getattr(request, "target_kb_id", "")).startswith("ephem_"))
            )
            if not attachments_allowed:
                if requested_ephemeral_access:
                    has_error = True
                    await adapter.send_error(
                        websocket,
                        "File attachments are disabled for this embedded agent.",
                    )
            else:
                has_ephemeral_pdfs = await ConversationPDFAdapter.should_handle(
                    tenant_id=tenant_id,
                    user_id=effective_ephem_user_id,
                    session_id=active_session_id,
                    ephemeral_doc_ids=req_ephem_ids or None,
                    target_kb_id=req_target_kb,
                    agent_id=agent_id,
                )

            ephemeral_trace_session = None
            ephemeral_max_page = 0

            # Build validated per-turn PrivacyRequestContext from verified auth/session ownership.
            # Note: request_id is a per-turn correlation UUID (matching app/core/middleware.py),
            # while all ownership fields (tenant_id, user_id, session_id, agent_id) come strictly
            # from verified WebSocket auth and persisted session/agent ownership.
            from app.core.llm.deepinfra_runtime import (
                build_trusted_privacy_context,
                privacy_request_context,
            )

            turn_source_module = "embed_websocket" if channel == "embed" else "rag_websocket"
            turn_request_id = f"ws-{uuid.uuid4().hex}"
            turn_privacy_ctx = build_trusted_privacy_context(
                request_id=turn_request_id,
                tenant_id=tenant_id,
                user_id=user_id,
                session_id=active_session_id,
                agent_id=agent_id,
                source_module=turn_source_module,
                purpose="rag_websocket_turn",
            )

            obs_cfg = get_langfuse_config()
            embed_trace_active = bool(obs_cfg.is_active and obs_cfg.trace_embed) if channel == "embed" else False
            obs_enabled = embed_trace_active if channel == "embed" else obs_cfg.is_active

            if has_ephemeral_pdfs:
                ephem_res = await ConversationPDFAdapter.retrieve_evidence(
                    query=original_query,
                    tenant_id=tenant_id,
                    user_id=effective_ephem_user_id,
                    session_id=active_session_id,
                    ephemeral_doc_ids=req_ephem_ids or None,
                    agent_id=agent_id,
                    enable_observability=obs_enabled,
                    keep_trace_open=obs_enabled,
                    conversation_id=active_session_id,
                    request_id=turn_request_id,
                )
                if ephem_res.error:
                    has_error = True
                    await adapter.send_error(websocket, ephem_res.error)
                    full_response = ""
                else:
                    ephemeral_context_text = ephem_res.context_text
                    ephemeral_sources = ephem_res.sources
                    ephemeral_doc_names = ephem_res.doc_names
                    ephemeral_doc_items = ephem_res.doc_items
                    ephemeral_strong_match = ephem_res.has_strong_match
                    ephemeral_max_page = ephem_res.max_page
                    ephemeral_trace_session = ephem_res.trace_session

            turn_trace_session = ephemeral_trace_session
            if turn_trace_session is None:
                if channel == "embed":
                    raw_embed_id = str(attachment_user_id or active_session_id or user_id or "anon")
                    anon_digest = hashlib.sha256(f"{tenant_id}:{raw_embed_id}".encode("utf-8")).hexdigest()[:20]
                    trace_user_id = f"embed:{anon_digest}"
                    trace_name = "embed_websocket_turn"
                    trace_module = "embed"
                    trace_tags = ["embed", "websocket", "public_widget"]
                    trace_enabled_override: Optional[bool] = embed_trace_active
                else:
                    trace_user_id = str(user_id)
                    trace_name = "rag_websocket_turn"
                    trace_module = "rag"
                    trace_tags = ["rag", "websocket", channel]
                    trace_enabled_override = None

                turn_trace_session = start_trace(
                    name=trace_name,
                    module=trace_module,
                    tenant_id=str(tenant_id),
                    user_id=trace_user_id,
                    agent_id=str(agent_id),
                    session_id=str(active_session_id or "default"),
                    request_id=turn_request_id,
                    input=original_query,
                    entry_point=f"ws:{turn_source_module}",
                    tags=trace_tags,
                    enabled_override=trace_enabled_override,
                    metadata={
                        "kb_count": len(kb_ids or []),
                        "has_history": bool(chat_history_str),
                        "channel": channel,
                    },
                )

            try:
                if not has_error:
                    from app.modules.rag.graph.workflow import build_rag_graph
                    import asyncio
                    
                    stream_queue = asyncio.Queue()
                    
                    initial_state = {
                        "query": original_query,
                        "original_query": original_query,
                        "tenant_id": tenant_id,
                        "agent_id": agent_id,
                        "session_id": active_session_id,
                        "user_id": user_id,
                        "request_id": turn_request_id,
                        "source_module": turn_source_module,
                        "kb_ids": kb_ids,
                        "chat_history": chat_history_str,
                        "skip_search": False,
                        "top_k": request.top_k,
                        "max_depth": request.max_depth,
                        "stream_queue": stream_queue,
                        "ephemeral_context_text": ephemeral_context_text,
                        "ephemeral_sources": ephemeral_sources,
                        "ephemeral_doc_names": ephemeral_doc_names,
                        "ephemeral_doc_items": ephemeral_doc_items,
                        "ephemeral_strong_match": ephemeral_strong_match,
                        "just_attached_ephemeral": req_just_attached,
                        "trace_session": turn_trace_session,
                    }
                    if ephemeral_trace_session is not None:
                        initial_state["ephemeral_trace"] = ephemeral_trace_session
                        initial_state["ephemeral_max_page"] = ephemeral_max_page
                    
                    # Track and retain selected target_kb_id across follow-up turns
                    if req_target_kb:
                        active_target_kb_id = req_target_kb
                    effective_target_kb = req_target_kb or active_target_kb_id
                    if effective_target_kb:
                        initial_state["target_kb_id"] = effective_target_kb
                        
                    graph = build_rag_graph().compile()
                    with trace_scope(turn_trace_session), privacy_request_context(turn_privacy_ctx):
                        graph_task = asyncio.create_task(graph.ainvoke(initial_state))
                    
                    # Watchdog: ensure sentinel None is queued if graph_task dies prematurely
                    def _on_graph_done(t):
                        if t.cancelled() or t.exception():
                            try:
                                stream_queue.put_nowait(None)
                            except Exception:
                                pass
                    graph_task.add_done_callback(_on_graph_done)

                    # Consumer Loop for LLM Tokens with watchdog & Phase 5 StreamPrivacyGuard
                    from app.modules.privacy_gateway.enforcement import StreamPrivacyGuard

                    ws_stream_guard = StreamPrivacyGuard(
                        context=turn_privacy_ctx,
                        scrub_leaked_secrets=True,
                        scrub_leaked_pii=False,
                        strict_unowned_placeholders=True,
                    )
                    final_state = {}
                    while True:
                        if stream_queue.empty() and graph_task.done():
                            break

                        get_task = asyncio.create_task(stream_queue.get())
                        done, _ = await asyncio.wait(
                            [graph_task, get_task],
                            return_when=asyncio.FIRST_COMPLETED
                        )

                        if get_task in done:
                            chunk = get_task.result()
                            if chunk is None:
                                break
                            safe_chunk = ws_stream_guard.process_delta(chunk)
                            if safe_chunk:
                                response_buffer.append(safe_chunk)
                                await adapter.send(websocket, LoopEvent(type="token", text=safe_chunk))
                        elif graph_task in done:
                            get_task.cancel()
                            # Drain any tokens that were already pushed to the queue
                            while not stream_queue.empty():
                                chunk = stream_queue.get_nowait()
                                if chunk is None:
                                    break
                                safe_chunk = ws_stream_guard.process_delta(chunk)
                                if safe_chunk:
                                    response_buffer.append(safe_chunk)
                                    await adapter.send(websocket, LoopEvent(type="token", text=safe_chunk))
                            break
                        
                    try:
                        final_state = await graph_task
                        tail_chunk = ws_stream_guard.finalize()
                        if tail_chunk:
                            response_buffer.append(tail_chunk)
                            await adapter.send(websocket, LoopEvent(type="token", text=tail_chunk))
                    except Exception as e:
                        ws_stream_guard.abort()
                        has_error = True
                        if turn_trace_session is not None:
                            turn_trace_session.record_stage_error("graph_execution", e)
                        logger.error(f"[LANGGRAPH] Execution failed: {e}", exc_info=True)
                        await adapter.send_error(websocket, str(e))
                        final_state = {}
                        
                    if final_state.get("requires_clarification"):
                        parsed = final_state["clarification_payload"]
                        plain_fallback = parsed.get("message", "Please choose a file.")
                        response_buffer.append(plain_fallback)
                        msg_metadata["clarification"] = parsed
                        await adapter.send(
                            websocket, 
                            LoopEvent(
                                type="clarification_needed", 
                                text=plain_fallback, 
                                clarification=parsed,
                                candidates=parsed.get("candidates")
                            )
                        )
                        
                    if final_state.get("source_documents"):
                        sources_payload = final_state["source_documents"]
                    elif final_state.get("sources"):
                        sources_payload = [{"source": s} for s in final_state["sources"]]
                    else:
                        sources_payload = []

                    source_origin = final_state.get("source_origin")
                    attached_filenames = list(final_state.get("attached_filenames") or [])

                    if sources_payload:
                        collected_sources = sources_payload
                        await adapter.send(
                            websocket,
                            LoopEvent(
                                type="sources",
                                sources=sources_payload,
                                triplets=[],
                                source_origin=source_origin,
                                attached_filenames=attached_filenames,
                            ),
                        )

                    full_response = "".join(response_buffer)
            finally:
                if turn_trace_session is not None and not turn_trace_session.closed:
                    try:
                        final_answer_text = "".join(response_buffer) or full_response
                        inline_err = detect_inline_llm_error(final_answer_text)
                        with turn_trace_session.span(
                            "final_response",
                            output={
                                "answer": sanitize_text_for_trace(
                                    final_answer_text,
                                    turn_trace_session.config,
                                    kind="output",
                                ),
                                "answer_char_length": len(final_answer_text),
                                "source_origin": source_origin,
                                "attached_filenames": attached_filenames,
                                "source_count": len(collected_sources),
                                "sources": summarize_sources(collected_sources),
                                "requires_clarification": bool(msg_metadata.get("clarification")),
                            },
                        ) as final_span:
                            if has_error or inline_err:
                                final_span.set_error(inline_err or "websocket_turn_error")

                        if has_error or inline_err:
                            turn_trace_session.finish(
                                error=inline_err or "websocket_turn_error",
                                output={
                                    "source_origin": source_origin,
                                    "source_count": len(collected_sources),
                                },
                            )
                        else:
                            turn_trace_session.finish(
                                status="success",
                                output={
                                    "answer": sanitize_text_for_trace(
                                        final_answer_text,
                                        turn_trace_session.config,
                                        kind="output",
                                    ),
                                    "source_origin": source_origin,
                                    "attached_filenames": attached_filenames,
                                    "source_count": len(collected_sources),
                                },
                            )
                    except Exception:
                        turn_trace_session.finish()

            if has_error:
                try:
                    from app.modules.analytics.repository import AnalyticsRepository
                    from app.modules.analytics.models import ResponseStatus
                    from app.modules.chats.repository import safe_uuid
                    from app.core.config import get_settings

                    t_uuid = safe_uuid(tenant_id)
                    u_uuid = safe_uuid(user_id)
                    s_uuid = safe_uuid(active_session_id)
                    latency_ms = (time.perf_counter() - turn_start_time) * 1000
                    settings = get_settings()
                    used_model_name = getattr(rag_service.llm_client, "model_answer", settings.model_answer) if hasattr(rag_service, "llm_client") else settings.model_answer

                    analytics_repo = AnalyticsRepository(db, tenant_id=t_uuid, user_id=u_uuid)
                    await analytics_repo.create_query_log({
                        "tenant_id": t_uuid,
                        "user_id": u_uuid,
                        "session_id": s_uuid,
                        "query": request.query,
                        "response_status": ResponseStatus.ERROR,
                        "confidence_score": 0.0,
                        "latency_ms": latency_ms,
                        "model_name": used_model_name,
                        "llm_input_tokens": max(1, len(request.query) // 4),
                        "llm_output_tokens": 0,
                        "embedding_tokens": max(1, len(request.query) // 4),
                        "total_tokens": max(1, len(request.query) // 4) * 2,
                        "llm_cost_usd": 0.0,
                        "embedding_cost_usd": 0.0,
                        "total_cost_usd": 0.0,
                    })
                    await db.commit()
                except Exception as log_err:
                    logger.warning(f"Failed to record error analytics log in WebSocket loop: {log_err}")

                await _persist_partial(db, chat_service, active_session_id, user_id, request.query, response_buffer, "rag_error")
                break

            # 5. Evaluate Human Support Escalation
            is_escalated = detect_escalation_intent(
                query=request.query,
                sources=collected_sources,
                response_text=full_response
            )

            # Persist response and send completion event
            if active_session_id and not strict_ephemeral:
                try:
                    await chat_service.chat_repo.add_message(
                        session_id=active_session_id,
                        role="assistant",
                        content=full_response,
                        metadata={
                            "sources": collected_sources,
                            "source_origin": source_origin,
                            "attached_filenames": attached_filenames,
                            "status": "complete",
                            "escalation_detected": is_escalated,
                            "channel": channel,
                        },
                    )
                    await db.commit()
                except Exception as e:
                    logger.error(f"Failed to persist response: {e}")

            # Record Analytics Query Log & Token Usage
            try:
                from app.modules.analytics.repository import AnalyticsRepository
                from app.modules.analytics.models import ResponseStatus
                from app.modules.chats.repository import safe_uuid
                from app.core.llm.pricing import calculate_token_cost
                from app.core.config import get_settings

                t_uuid = safe_uuid(tenant_id)
                u_uuid = safe_uuid(user_id)
                s_uuid = safe_uuid(active_session_id)
                latency_ms = (time.perf_counter() - turn_start_time) * 1000

                clean_ans = full_response.lower() if full_response else ""
                is_unanswered = (
                    has_error
                    or not full_response.strip()
                    or (not collected_sources and (
                        "don't have that specific information" in clean_ans
                        or "cannot find" in clean_ans
                        or "no relevant information" in clean_ans
                        or "i don't know" in clean_ans
                    ))
                )

                query_status = ResponseStatus.UNANSWERED if is_unanswered else ResponseStatus.SUCCESS
                confidence = 0.0 if is_unanswered else (0.95 if collected_sources else 0.88)

                settings = get_settings()
                used_model_name = getattr(rag_service.llm_client, "model_answer", settings.model_answer) if hasattr(rag_service, "llm_client") else settings.model_answer
                llm_inp = max(1, len(request.query) // 4 + sum(len(str(s)) // 4 for s in collected_sources))
                llm_out = max(1, len(full_response) // 4)
                emb_tok = max(1, len(request.query) // 4)
                llm_cost = calculate_token_cost(used_model_name, llm_inp, llm_out)
                emb_cost = calculate_token_cost(settings.model_embedding, emb_tok, 0)

                analytics_repo = AnalyticsRepository(db, tenant_id=t_uuid, user_id=u_uuid)
                await analytics_repo.create_query_log({
                    "tenant_id": t_uuid,
                    "user_id": u_uuid,
                    "session_id": s_uuid,
                    "query": request.query,
                    "response_status": query_status,
                    "confidence_score": confidence,
                    "latency_ms": latency_ms,
                    "model_name": used_model_name,
                    "llm_input_tokens": llm_inp,
                    "llm_output_tokens": llm_out,
                    "embedding_tokens": emb_tok,
                    "total_tokens": llm_inp + llm_out + emb_tok,
                    "llm_cost_usd": llm_cost,
                    "embedding_cost_usd": emb_cost,
                    "total_cost_usd": llm_cost + emb_cost,
                })
                await analytics_repo.log_usage(
                    tenant_id=t_uuid,
                    user_id=u_uuid,
                    model_name=used_model_name,
                    query_text=request.query,
                    input_tokens=llm_inp,
                    output_tokens=llm_out,
                    task_name="chat_response"
                )
                await db.commit()
            except Exception as log_err:
                logger.warning(f"Failed to record analytics log in WebSocket loop: {log_err}")

            await adapter.send(websocket, LoopEvent(type="done", escalation_detected=is_escalated))

        except WebSocketDisconnect:
            return
        except Exception as e:
            logger.exception("unified_rag_loop_failure", extra={"tenant_id": tenant_id, "agent_id": agent_id})
            try:
                await adapter.send_error(websocket, "internal_error")
            except Exception:
                pass
            try:
                await adapter.send(websocket, LoopEvent(type="done", escalation_detected=False))
            except Exception:
                pass
        finally:
            if turn_started and on_turn_end is not None:
                await on_turn_end(active_session_id)

