"""Phase 3D SSE Stream Generator

Consumes events from DatabasePipelineEventSink and formats them as SSE frames.
Enforces:
- Active disconnect detection even when the event queue is idle (background watcher + heartbeat timeout).
- Immediate cancellation propagation to the underlying query task (LLM / asyncpg).
- Best-effort query.cancelled emission on client disconnect.
- Zero artificial delay on deterministic paths.
- SSE keepalive / heartbeat framing.
- Clean resource finalization and zero task or connection leaks.
"""

import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
import logging
from typing import Any, AsyncGenerator, Optional
import uuid
from fastapi import Request

from .models import DatabaseStreamEvent, DatabaseStreamEventType
from .sink import DatabasePipelineEventSink
from .sanitizer import StreamingSanitizer
from ..observability.langfuse_bridge import dbkb_workflow_trace
from app.core.llm.deepinfra_runtime import (
    PrivacyRequestContext,
    build_trusted_privacy_context,
    get_active_privacy_context,
    privacy_request_context,
)
from app.core.llm.gateway.exceptions import EgressContextValidationError
from app.core.observability import extract_traceparent

logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 15.0
DISCONNECT_POLL_INTERVAL_SECONDS = 0.2


async def stream_database_query(
    service: Any,
    kb_id: uuid.UUID,
    user_query: str,
    request: Request,
    top_k_tables: int = 5,
    top_k_columns_per_table: int = 25,
    use_llm: bool = True,
    execution_config: Optional[Any] = None,
    heartbeat_interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    resolved_entities: Optional[list] = None,
    selected_tables: Optional[list] = None,
    execution_strategy: Optional[str] = None,
    include_visualization: Optional[bool] = None,
    visualization_service: Optional[Any] = None,
    visualization_timeout_seconds: float = 20.0,
    session_id: Optional[uuid.UUID] = None,
    conversation_history: Optional[list] = None,
    row_limit: Optional[Any] = None,
    privacy_context: Optional[PrivacyRequestContext] = None,
) -> AsyncGenerator[str, None]:
    """
    Asynchronously executes a database query and streams lifecycle events as SSE frames.
    """
    from app.core.config import get_settings
    from app.modules.database_knowledgebase.visualization.service import VisualizationService

    correlation_id = getattr(request.state, "request_id", None) or str(uuid.uuid4())
    query_id = str(uuid.uuid4())
    settings = get_settings()
    viz_enabled = VisualizationService.is_enabled(settings, include_visualization)
    raw_user_id = getattr(request.state, "user_id", None) if hasattr(request, "state") else None
    effective_user_id = raw_user_id or getattr(service, "user_id", None)
    effective_pgw_ctx = privacy_context or get_active_privacy_context()
    if effective_pgw_ctx is None and getattr(service, "tenant_id", None) and effective_user_id is not None:
        try:
            effective_pgw_ctx = build_trusted_privacy_context(
                request_id=correlation_id,
                tenant_id=str(service.tenant_id),
                user_id=str(effective_user_id),
                session_id=f"dbkb-{kb_id}",
                agent_id=f"dbkb-{kb_id}",
                source_module="database_knowledgebase",
                purpose="dbkb_query_stream",
            )
        except EgressContextValidationError:
            effective_pgw_ctx = None

    async def _emit_visualization_before_complete(active_sink: DatabasePipelineEventSink) -> None:
        if not viz_enabled or not active_sink.last_answer_payload:
            return
        try:
            from app.modules.NEW_DB.schemas import QueryResponse
            from app.modules.database_knowledgebase.masking import load_masked_column_rules

            ans = active_sink.last_answer_payload
            gen_meta = ans.get("generation_metadata") or {}
            executed_sql = gen_meta.get("generated_sql") or gen_meta.get("sql")
            pseudo_resp = QueryResponse(
                success=True,
                query=user_query,
                answer=str(ans.get("answer_text") or ""),
                sql=str(executed_sql or ""),
                rows=list(ans.get("rows") or []),
                columns=list(ans.get("columns") or []),
                row_count=int(ans.get("row_count") or 0),
                truncated=bool(ans.get("truncated", False)),
            )
            masked_rules = await load_masked_column_rules(
                getattr(service, "db", None),
                user_id=effective_user_id,
                kb_id=kb_id,
            )
            viz_svc = visualization_service or VisualizationService()
            ctx_mgr = (
                privacy_request_context(effective_pgw_ctx)
                if effective_pgw_ctx is not None
                else nullcontext()
            )
            with ctx_mgr:
                viz_resp = await asyncio.wait_for(
                    viz_svc.generate_visualization(
                        user_question=user_query,
                        query_result=pseudo_resp,
                        use_llm=use_llm,
                        tenant_id=str(getattr(service, "tenant_id", "")) or None,
                        user_id=str(effective_user_id) if effective_user_id else None,
                        kb_id=str(kb_id),
                        masked_rules=masked_rules,
                        executed_sql=executed_sql,
                    ),
                    timeout=visualization_timeout_seconds,
                )
            await active_sink.emit(
                DatabaseStreamEventType.VISUALIZATION_READY,
                stage="VISUALIZATION",
                status="completed",
                data=viz_resp.model_dump(mode="json"),
            )
        except Exception as viz_err:
            logger.warning(
                f"SSE visualization emission failed safely for query {query_id}: "
                f"{type(viz_err).__name__}: {viz_err}"
            )

    sink = DatabasePipelineEventSink(
        correlation_id=correlation_id,
        query_id=query_id,
        before_stream_completed=_emit_visualization_before_complete if viz_enabled else None,
    )

    done_event = asyncio.Event()

    with dbkb_workflow_trace(
        name="database_kb_stream_query",
        module="database_knowledgebase",
        entry_point="database_kb_sse",
        tenant_id=getattr(service, "tenant_id", None),
        user_id=getattr(service, "user_id", None),
        kb_id=kb_id,
        request_id=correlation_id,
        query=user_query,
        correlation=extract_traceparent(getattr(request, "headers", None)),
        metadata={
            "query_id": query_id,
            "top_k_tables": top_k_tables,
            "use_llm": use_llm,
            "execution_strategy": execution_strategy,
        },
        flush_on_exit=True,
    ) as obs:
        # 1. Start background query pipeline task
        async def _run_query_pipeline():
            from app.modules.database_knowledgebase.disambiguation.exceptions import DisambiguationRequiredError
            try:
                ctx_mgr = (
                    privacy_request_context(effective_pgw_ctx)
                    if effective_pgw_ctx is not None
                    else nullcontext()
                )
                with ctx_mgr:
                    ans = await service.query_database(
                        kb_id=kb_id,
                        user_query=user_query,
                        top_k_tables=top_k_tables,
                        top_k_columns_per_table=top_k_columns_per_table,
                        use_llm=use_llm,
                        execution_config=execution_config,
                        request_id=correlation_id,
                        user_id=effective_user_id,
                        event_sink=sink,
                        resolved_entities=resolved_entities,
                        selected_tables=selected_tables,
                        execution_strategy=execution_strategy,
                        session_id=session_id,
                        conversation_history=conversation_history,
                        row_limit=row_limit,
                    )
                if ans is not None:
                    obs.set_output(
                        {
                            "row_count": getattr(ans, "row_count", 0),
                            "status": getattr(ans, "status", "success"),
                        }
                    )

            except DisambiguationRequiredError as exc:
                obs.set_output({"disambiguation_required": True})
                logger.info(f"Disambiguation required for query {query_id}")
                if not sink.is_terminal:
                    await sink.emit(
                        DatabaseStreamEventType.QUERY_ERROR,
                        stage="DISAMBIGUATION",
                        status="disambiguation_required",
                        data={
                            "error_code": 300,
                            "stage": "DISAMBIGUATION",
                            "retryable": False,
                            "message": exc.message,
                            "options": exc.options,
                            "entity_type": getattr(exc, "entity_type", "user"),
                            "candidate_tables": getattr(exc, "candidate_tables", []),
                            "all_tables": getattr(exc, "all_tables", []),
                            "table_aliases": getattr(exc, "table_aliases", {}),
                            "matched_term": getattr(exc, "matched_term", None),
                            "disambiguation_context": getattr(exc, "disambiguation_context", {}),
                            "correlation_id": correlation_id,
                        },
                    )

            except asyncio.CancelledError:
                obs.set_output({"cancelled": True}, status="cancelled")
                logger.info(f"Query task cancelled for query {query_id}")
                raise
            except Exception as exc:
                obs.set_error(exc)
                logger.exception(f"Unhandled exception in streaming query pipeline: {exc}")
                if not sink.is_terminal:
                    safe_code = StreamingSanitizer.resolve_safe_error_code(exc)
                    safe_msg = StreamingSanitizer.resolve_safe_error_message(exc, "INTERNAL")
                    await sink.emit(
                        DatabaseStreamEventType.QUERY_ERROR,
                        stage="INTERNAL",
                        status="error",
                        data={
                            "error_code": safe_code,
                            "stage": "INTERNAL",
                            "retryable": False,
                            "message": safe_msg,
                            "correlation_id": correlation_id,
                        },
                    )
            finally:
                done_event.set()
                if not sink.is_terminal:
                    await sink.queue.put(None)

        query_task = asyncio.create_task(_run_query_pipeline())

        # 2. Start dedicated disconnect watcher task (active polling even when event queue is idle)
        async def _watch_client_disconnect():
            try:
                while not done_event.is_set():
                    if await request.is_disconnected():
                        logger.info(f"Active disconnect watcher detected client disconnect for query {query_id}")
                        sink.cancel("Client disconnected")
                        if not query_task.done():
                            query_task.cancel()
                        break
                    await asyncio.sleep(DISCONNECT_POLL_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                pass

        watcher_task = asyncio.create_task(_watch_client_disconnect())

        # 3. Stream SSE frames to client
        try:
            while True:
                # Check disconnect state before waiting (drain any enqueued terminal event first)
                if sink.is_cancelled and sink.queue.empty():
                    break

                if done_event.is_set() and sink.queue.empty():
                    break

                try:
                    # Wait for next event or heartbeat timeout
                    event = await asyncio.wait_for(
                        sink.queue.get(),
                        timeout=heartbeat_interval_seconds,
                    )
                except asyncio.TimeoutError:
                    # Queue was idle: check disconnect and emit keepalive
                    if await request.is_disconnected():
                        logger.info(f"Idle timeout detected client disconnect for query {query_id}")
                        sink.cancel("Client disconnected during idle queue")
                        if not query_task.done():
                            query_task.cancel()
                        break

                    # Emit keepalive frame to maintain intermediate proxy connections
                    yield ": keepalive\n\n"
                    continue

                # None is sentinel indicating stream complete
                if event is None:
                    break

                # Yield SSE frame
                yield event.to_sse_frame()

        except (asyncio.CancelledError, GeneratorExit):
            obs.set_output({"cancelled": True}, status="cancelled")
            logger.info(f"SSE generator cancelled/closed by client for query {query_id}")
            sink.cancel("Client connection closed")
            if not query_task.done():
                query_task.cancel()

        finally:
            # Stop watcher task
            watcher_task.cancel()
            try:
                await watcher_task
            except asyncio.CancelledError:
                pass

            # If query task is still running, cancel and await it to guarantee resource cleanup
            if not query_task.done():
                query_task.cancel()
                try:
                    await query_task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.debug(f"Exception during query task cancellation: {exc}")

            # Best-effort attempt to emit query.cancelled if client requested cancellation
            # and socket might still be open (wrapped in try/except to tolerate already-closed sockets)
            if sink.is_cancelled and not sink.is_terminal:
                obs.set_output({"cancelled": True, "events_emitted": sink._seq}, status="cancelled")
                try:
                    await sink.emit(
                        DatabaseStreamEventType.QUERY_CANCELLED,
                        stage="STREAM",
                        status="cancelled",
                        data={"stage": "STREAM", "reason": "Query cancelled by client"},
                    )
                    cancelled_event = await sink.queue.get()
                    if cancelled_event is not None:
                        yield cancelled_event.to_sse_frame()
                except Exception as write_err:
                    logger.debug(f"Best-effort query.cancelled write ignored on closed socket: {write_err}")
            elif not sink.is_cancelled:
                obs.set_output({"events_emitted": sink._seq})
