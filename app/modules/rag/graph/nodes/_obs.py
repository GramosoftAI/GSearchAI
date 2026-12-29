"""Shared fail-open Langfuse helpers for LangGraph workflow nodes."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Dict, Iterator, Mapping, Optional

from app.core.observability import (
    SpanHandle,
    TraceSession,
    get_active_trace,
    trace_scope,
)


def resolve_graph_trace(state: Optional[Mapping[str, Any]]) -> Optional[TraceSession]:
    """Resolve active trace from async context or explicit LangGraph state."""
    active = get_active_trace()
    if active is not None and not getattr(active, "is_noop", True):
        return active
    if not state:
        return active
    candidate = state.get("trace_session") or state.get("ephemeral_trace")
    if candidate is not None and not getattr(candidate, "is_noop", True):
        return candidate
    return active


@contextmanager
def langgraph_node_span(
    node_name: str,
    state: Optional[Mapping[str, Any]],
    *,
    input: Any = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Iterator[Optional[SpanHandle]]:
    """Open a child Langfuse span for a LangGraph node (fail-open, zero exceptions)."""
    trace = resolve_graph_trace(state)
    if trace is None or getattr(trace, "is_noop", True):
        yield None
        return

    with trace_scope(trace):
        with trace.span(
            f"langgraph.{node_name}",
            input=input,
            metadata={"node": node_name, **(metadata or {})},
        ) as span:
            try:
                yield span
            except Exception as exc:
                if span is not None:
                    span.set_error(exc)
                trace.record_stage_error(f"langgraph.{node_name}", exc)
                raise
