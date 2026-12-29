"""Backward-compatible trace & span helpers delegating to `app.core.observability.tracing`."""

from typing import Optional, Sequence

from app.core.observability.config import LangfuseConfig, get_langfuse_config
from app.core.observability.sanitization import sanitize_text_for_trace
from app.core.observability.tracing import (
    INLINE_LLM_ERROR_PREFIXES,
    SpanHandle as InstantPDFSpanHandle,
    TraceSession,
    build_usage_and_cost_details,
    detect_inline_llm_error,
    get_active_trace as get_active_instant_pdf_trace,
    reset_active_trace as reset_active_instant_pdf_trace,
    set_active_trace as set_active_instant_pdf_trace,
    start_trace,
)


class InstantPDFTraceSession(TraceSession):
    """Backward-compatible TraceSession defaulting module & entry_point to `instant_pdf`."""

    def __init__(
        self,
        *,
        client=None,
        config: Optional[LangfuseConfig] = None,
        root_span=None,
        tenant_id: str,
        user_id: str,
        agent_id: str = "default",
        session_id: str = "default",
        conversation_id: Optional[str] = None,
        entry_point: str = "instant_pdf",
    ) -> None:
        super().__init__(
            client=client,
            config=config or get_langfuse_config(),
            root_span=root_span,
            tenant_id=tenant_id,
            user_id=user_id,
            agent_id=agent_id,
            session_id=session_id,
            conversation_id=conversation_id,
            module="instant_pdf",
            entry_point=entry_point,
            trace_name="instant_pdf_question",
        )


def start_instant_pdf_trace(
    *,
    tenant_id: str,
    user_id: str,
    agent_id: str = "default",
    session_id: str,
    query: str,
    conversation_id: Optional[str] = None,
    requested_doc_ids: Optional[Sequence[str]] = None,
    entry_point: str = "instant_pdf",
    enabled_override: Optional[bool] = None,
) -> TraceSession:
    """Create and return a trace session scoped to an Instant PDF QA turn."""
    cfg = get_langfuse_config()
    root_input = {
        "query": sanitize_text_for_trace(query, cfg, kind="input"),
        "requested_doc_ids": list(requested_doc_ids or [])[:20],
    }
    return start_trace(
        name="instant_pdf_question",
        module="instant_pdf",
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id or "default",
        session_id=session_id,
        conversation_id=conversation_id,
        input=root_input,
        entry_point=entry_point,
        tags=["instant_pdf", f"entry:{entry_point}"],
        enabled_override=enabled_override,
    )


__all__ = [
    "INLINE_LLM_ERROR_PREFIXES",
    "InstantPDFSpanHandle",
    "InstantPDFTraceSession",
    "build_usage_and_cost_details",
    "detect_inline_llm_error",
    "get_active_instant_pdf_trace",
    "reset_active_instant_pdf_trace",
    "set_active_instant_pdf_trace",
    "start_instant_pdf_trace",
]
