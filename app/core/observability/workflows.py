"""Reusable workflow and stage observability helpers built on top of `app.core.observability`."""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
import logging
from typing import Any, AsyncIterator, Dict, Iterator, Mapping, Optional, Sequence
import uuid

from .client import flush_langfuse_observability, get_langfuse_manager
from .config import get_langfuse_config
from .sanitization import (
    sanitize_error,
    sanitize_io_value,
    sanitize_value,
    scrub_secrets,
    truncate_text,
)
from .tracing import (
    BatchUsageAccumulator,
    SpanHandle,
    TraceCorrelationContext,
    TraceSession,
    get_active_trace,
    get_current_trace_correlation,
    inject_traceparent,
    start_trace,
    trace_scope,
)

logger = logging.getLogger(__name__)
_SUPPRESS_BG_TRACE_CTX: ContextVar[bool] = ContextVar("langfuse_suppress_bg_trace", default=False)


def sanitize_source_label(source: Optional[str], *, max_chars: int = 180) -> Optional[str]:
    """Return a credential-safe source/URL/filename label with query params stripped."""
    if not source:
        return None
    try:
        raw = str(source).strip()
        if not raw:
            return None
        if "?" in raw and raw.lower().startswith(("http://", "https://", "http:", "https:", "s3://")):
            raw = raw.split("?", 1)[0]
        return truncate_text(scrub_secrets(raw), max_chars)
    except Exception:
        return None


def should_trace_ingestion_chunks() -> bool:
    """Return True only when explicit per-chunk ingestion tracing is enabled."""
    try:
        cfg = get_langfuse_config()
        return bool(cfg.is_active and getattr(cfg, "trace_ingestion_chunks", False))
    except Exception:
        return False


def capture_trace_correlation(
    *,
    request_id: Optional[str] = None,
    source_module: Optional[str] = None,
) -> Optional[TraceCorrelationContext]:
    """Fail-open snapshot of current trace correlation context for async/worker dispatch."""
    try:
        corr = get_current_trace_correlation(
            request_id=request_id,
            source_module=source_module,
        )
        if corr.trace_id or corr.traceparent or corr.request_id:
            return corr
    except Exception:
        pass
    return None


def capture_traceparent() -> Optional[str]:
    """Capture current W3C `traceparent` string safely without raising."""
    try:
        headers = inject_traceparent()
        tp = headers.get("traceparent")
        if tp:
            return str(tp)
        corr = get_current_trace_correlation()
        return corr.traceparent
    except Exception:
        return None


class WorkflowObservationHandle:
    """Mutable handle passed into workflow bodies to record sanitized outcomes."""

    def __init__(
        self,
        *,
        trace: Optional[TraceSession],
        span: Optional[SpanHandle],
        owns_trace: bool,
        omit_content: bool = True,
    ) -> None:
        self.trace = trace
        self.span = span
        self.owns_trace = owns_trace
        self._omit_content = bool(omit_content)
        self._status: str = "success"
        self._output: Optional[Any] = None
        self._metadata: Dict[str, Any] = {}
        self._error: Optional[str] = None

    @property
    def is_active(self) -> bool:
        return self.trace is not None and not getattr(self.trace, "is_noop", True)

    @property
    def trace_id(self) -> Optional[str]:
        return getattr(self.trace, "trace_id", None) if self.trace is not None else None

    def set_output(
        self,
        output: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        status: Optional[str] = None,
    ) -> None:
        try:
            cfg = get_langfuse_config()
            eff_omit = bool(cfg.redact_content or self._omit_content)
            if output is not None:
                self._output = sanitize_io_value(
                    output,
                    cfg,
                    kind="output",
                    omit_content=eff_omit,
                )
            if metadata and isinstance(metadata, Mapping):
                clean_meta = sanitize_value(
                    dict(metadata),
                    max_str_chars=300,
                    redact_content=cfg.redact_content,
                )
                if isinstance(clean_meta, dict):
                    self._metadata.update(clean_meta)
            if status:
                self._status = status
            if self.span is not None:
                self.span.update(
                    output=self._output,
                    metadata=self._metadata or None,
                )
            elif not self.owns_trace and self.trace is not None:
                root_obs = getattr(self.trace, "_root", None)
                if root_obs is not None:
                    upd: Dict[str, Any] = {}
                    if self._output is not None:
                        upd["output"] = self._output
                    if self._metadata:
                        upd["metadata"] = sanitize_value(
                            self._metadata,
                            max_str_chars=300,
                            redact_content=cfg.redact_content,
                        )
                    if upd:
                        root_obs.update(**upd)
        except Exception as exc:
            logger.debug("[LANGFUSE] workflow set_output ignored: %s", sanitize_error(exc))

    def set_error(self, error: Any, *, metadata: Optional[Dict[str, Any]] = None) -> None:
        try:
            cfg = get_langfuse_config()
            safe_err = sanitize_error(error)
            self._status = "error"
            self._error = safe_err
            if metadata and isinstance(metadata, Mapping):
                clean_meta = sanitize_value(
                    dict(metadata),
                    max_str_chars=300,
                    redact_content=cfg.redact_content,
                )
                if isinstance(clean_meta, dict):
                    self._metadata.update(clean_meta)
            if self.span is not None:
                self.span.set_error(safe_err, metadata=self._metadata or None)
        except Exception as exc:
            logger.debug("[LANGFUSE] workflow set_error ignored: %s", sanitize_error(exc))

    def get_traceparent(self) -> Optional[str]:
        try:
            headers = inject_traceparent(span=self.span, trace=self.trace)
            return headers.get("traceparent")
        except Exception:
            return None


@dataclass
class _SetupResult:
    handle: WorkflowObservationHandle
    session: Optional[TraceSession] = None
    span_cm: Optional[Any] = None
    scope_cm: Optional[Any] = None
    clear_parent_cm: Optional[Any] = None
    bg_suppress_token: Optional[Token[bool]] = None


def _prepare_workflow_trace(
    *,
    name: str,
    module: str,
    entry_point: Optional[str],
    tenant_id: Any,
    user_id: Any,
    agent_id: Any,
    session_id: Any,
    conversation_id: Optional[Any],
    request_id: Optional[str],
    input: Optional[Any],
    metadata: Optional[Dict[str, Any]],
    correlation: Optional[TraceCorrelationContext],
    link_as_child: bool,
    tags: Optional[Sequence[str]],
    is_background_job: bool,
    detach_from_parent: bool,
    reuse_active_trace: bool,
    omit_content: bool,
) -> _SetupResult:
    noop = WorkflowObservationHandle(trace=None, span=None, owns_trace=False, omit_content=omit_content)
    try:
        cfg = get_langfuse_config()
        if not cfg.is_active:
            return _SetupResult(handle=noop)

        clear_parent_cm = None
        if detach_from_parent:
            clear_parent_cm = trace_scope(None)
            clear_parent_cm.__enter__()

        active_trace = None if detach_from_parent else get_active_trace()
        bg_suppressed = bool(
            not cfg.trace_background_jobs
            and (
                (_SUPPRESS_BG_TRACE_CTX.get() and (active_trace is None or active_trace.is_noop or link_as_child))
                or (is_background_job and (active_trace is None or link_as_child))
            )
        )
        if bg_suppressed:
            bg_token = _SUPPRESS_BG_TRACE_CTX.set(True)
            scope_cm = None
            if active_trace is None or not active_trace.is_noop or link_as_child:
                noop_session = start_trace(
                    name=name,
                    module=module,
                    tenant_id=str(tenant_id or "unknown_tenant"),
                    enabled_override=False,
                )
                scope_cm = trace_scope(noop_session)
                scope_cm.__enter__()
            return _SetupResult(
                handle=noop,
                scope_cm=scope_cm,
                clear_parent_cm=clear_parent_cm,
                bg_suppress_token=bg_token,
            )

        if active_trace is not None and active_trace.is_noop and not link_as_child:
            return _SetupResult(handle=noop, clear_parent_cm=clear_parent_cm)

        eff_omit = bool(cfg.redact_content or omit_content)
        safe_input = (
            sanitize_io_value(input, cfg, kind="input", omit_content=eff_omit)
            if input is not None
            else None
        )
        safe_meta = (
            sanitize_value(dict(metadata), max_str_chars=300, redact_content=cfg.redact_content)
            if metadata
            else None
        )

        if reuse_active_trace and not detach_from_parent and active_trace is not None and not link_as_child:
            if active_trace.trace_name == name:
                return _SetupResult(
                    handle=WorkflowObservationHandle(
                        trace=active_trace,
                        span=None,
                        owns_trace=False,
                        omit_content=eff_omit,
                    ),
                    clear_parent_cm=clear_parent_cm,
                )
            span_cm = active_trace.span(
                name=name,
                input=safe_input,
                metadata=safe_meta,
                omit_content=eff_omit,
            )
            sp = span_cm.__enter__()
            return _SetupResult(
                handle=WorkflowObservationHandle(
                    trace=active_trace,
                    span=sp,
                    owns_trace=False,
                    omit_content=eff_omit,
                ),
                span_cm=span_cm,
                clear_parent_cm=clear_parent_cm,
            )

        session = start_trace(
            name=name,
            module=module,
            entry_point=entry_point or module,
            tenant_id=str(tenant_id or "unknown_tenant"),
            user_id=str(user_id) if user_id is not None else "system",
            agent_id=str(agent_id) if agent_id is not None else "default",
            session_id=str(session_id) if session_id is not None else "default",
            conversation_id=str(conversation_id) if conversation_id is not None else None,
            request_id=request_id or f"{module}-{uuid.uuid4().hex[:12]}",
            input=safe_input,
            metadata=safe_meta if isinstance(safe_meta, dict) else None,
            tags=tags,
            correlation=correlation,
            link_as_child=link_as_child,
            omit_content=eff_omit,
        )
        scope_cm = trace_scope(session)
        scope_cm.__enter__()
        return _SetupResult(
            handle=WorkflowObservationHandle(
                trace=session,
                span=None,
                owns_trace=True,
                omit_content=eff_omit,
            ),
            session=session,
            scope_cm=scope_cm,
            clear_parent_cm=clear_parent_cm,
        )
    except Exception as exc:
        logger.debug("[LANGFUSE] Workflow trace setup ignored (%s): %s", name, sanitize_error(exc))
        return _SetupResult(handle=noop)


def _cleanup_workflow_trace(setup: _SetupResult, exc_info: Any) -> None:
    if setup.span_cm is not None:
        try:
            setup.span_cm.__exit__(*exc_info)
        except Exception as exc:
            logger.debug("[LANGFUSE] Workflow child span exit ignored: %s", sanitize_error(exc))
    if setup.session is not None:
        try:
            setup.session.finish(
                status=setup.handle._status,
                output=setup.handle._output,
                metadata=setup.handle._metadata or None,
                error=setup.handle._error,
            )
        except Exception as exc:
            logger.debug("[LANGFUSE] Workflow trace finish ignored: %s", sanitize_error(exc))
    if setup.scope_cm is not None:
        try:
            setup.scope_cm.__exit__(*exc_info)
        except Exception as exc:
            logger.debug("[LANGFUSE] Workflow trace_scope exit ignored: %s", sanitize_error(exc))
    if setup.clear_parent_cm is not None:
        try:
            setup.clear_parent_cm.__exit__(*exc_info)
        except Exception as exc:
            logger.debug("[LANGFUSE] Parent clear_scope exit ignored: %s", sanitize_error(exc))
    if setup.bg_suppress_token is not None:
        try:
            _SUPPRESS_BG_TRACE_CTX.reset(setup.bg_suppress_token)
        except Exception:
            pass


@asynccontextmanager
async def workflow_trace(
    *,
    name: str,
    module: str,
    entry_point: Optional[str] = None,
    tenant_id: Any = "unknown_tenant",
    user_id: Any = "system",
    agent_id: Any = "default",
    session_id: Any = "default",
    conversation_id: Optional[Any] = None,
    request_id: Optional[str] = None,
    input: Optional[Any] = None,
    metadata: Optional[Dict[str, Any]] = None,
    correlation: Optional[TraceCorrelationContext] = None,
    link_as_child: bool = False,
    tags: Optional[Sequence[str]] = None,
    is_background_job: bool = False,
    detach_from_parent: bool = False,
    reuse_active_trace: bool = True,
    omit_content: bool = True,
    flush_on_exit: bool = False,
) -> AsyncIterator[WorkflowObservationHandle]:
    """Async fail-open workflow trace or child stage span reusing `app.core.observability`."""
    setup = _prepare_workflow_trace(
        name=name,
        module=module,
        entry_point=entry_point,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        conversation_id=conversation_id,
        request_id=request_id,
        input=input,
        metadata=metadata,
        correlation=correlation,
        link_as_child=link_as_child,
        tags=tags,
        is_background_job=is_background_job,
        detach_from_parent=detach_from_parent,
        reuse_active_trace=reuse_active_trace,
        omit_content=omit_content,
    )
    exc_info: Any = (None, None, None)
    try:
        yield setup.handle
    except BaseException as exc:
        exc_info = (type(exc), exc, exc.__traceback__)
        setup.handle.set_error(exc)
        raise
    finally:
        _cleanup_workflow_trace(setup, exc_info)
        if flush_on_exit and setup.handle.owns_trace and setup.session is not None and not setup.session.is_noop:
            try:
                await flush_langfuse_observability()
            except Exception as flush_exc:
                logger.debug("[LANGFUSE] Async flush ignored: %s", sanitize_error(flush_exc))


@contextmanager
def sync_workflow_trace(
    *,
    name: str,
    module: str,
    entry_point: Optional[str] = None,
    tenant_id: Any = "unknown_tenant",
    user_id: Any = "system",
    agent_id: Any = "default",
    session_id: Any = "default",
    conversation_id: Optional[Any] = None,
    request_id: Optional[str] = None,
    input: Optional[Any] = None,
    metadata: Optional[Dict[str, Any]] = None,
    correlation: Optional[TraceCorrelationContext] = None,
    link_as_child: bool = False,
    tags: Optional[Sequence[str]] = None,
    is_background_job: bool = False,
    detach_from_parent: bool = False,
    reuse_active_trace: bool = True,
    omit_content: bool = True,
    flush_on_exit: bool = False,
) -> Iterator[WorkflowObservationHandle]:
    """Sync fail-open workflow trace or child stage span reusing `app.core.observability`."""
    setup = _prepare_workflow_trace(
        name=name,
        module=module,
        entry_point=entry_point,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        conversation_id=conversation_id,
        request_id=request_id,
        input=input,
        metadata=metadata,
        correlation=correlation,
        link_as_child=link_as_child,
        tags=tags,
        is_background_job=is_background_job,
        detach_from_parent=detach_from_parent,
        reuse_active_trace=reuse_active_trace,
        omit_content=omit_content,
    )
    exc_info: Any = (None, None, None)
    try:
        yield setup.handle
    except BaseException as exc:
        exc_info = (type(exc), exc, exc.__traceback__)
        setup.handle.set_error(exc)
        raise
    finally:
        _cleanup_workflow_trace(setup, exc_info)
        if flush_on_exit and setup.handle.owns_trace and setup.session is not None and not setup.session.is_noop:
            try:
                get_langfuse_manager().flush()
            except Exception as flush_exc:
                logger.debug("[LANGFUSE] Sync flush ignored: %s", sanitize_error(flush_exc))


@contextmanager
def stage_span(
    name: str,
    *,
    input: Optional[Any] = None,
    metadata: Optional[Dict[str, Any]] = None,
    as_type: str = "span",
    omit_content: bool = True,
    enabled: bool = True,
    aggregate_gateway: bool = False,
) -> Iterator[Optional[SpanHandle]]:
    """Fail-open child stage span under the currently active trace, if any."""
    if not enabled:
        yield None
        return

    active_trace = None
    span_cm = None
    sp: Optional[SpanHandle] = None
    try:
        cfg = get_langfuse_config()
        if cfg.is_active and not (_SUPPRESS_BG_TRACE_CTX.get() and not cfg.trace_background_jobs):
            active_trace = get_active_trace()
            if active_trace is not None and not active_trace.is_noop:
                eff_omit = bool(cfg.redact_content or omit_content)
                safe_input = (
                    sanitize_io_value(input, cfg, kind="input", omit_content=eff_omit)
                    if input is not None
                    else None
                )
                safe_meta = (
                    sanitize_value(dict(metadata), max_str_chars=300, redact_content=cfg.redact_content)
                    if metadata
                    else None
                )
                span_cm = active_trace.span(
                    name=name,
                    as_type=as_type,
                    input=safe_input,
                    metadata=safe_meta if isinstance(safe_meta, dict) else None,
                    omit_content=eff_omit,
                )
                sp = span_cm.__enter__()
                if aggregate_gateway and sp is not None and not cfg.trace_ingestion_chunks:
                    sp._aggregate_accumulator = BatchUsageAccumulator()
    except Exception as exc:
        logger.debug("[LANGFUSE] stage_span enter ignored (%s): %s", name, sanitize_error(exc))
        span_cm = None
        sp = None

    if span_cm is None or sp is None:
        yield None
        return

    exc_info: Any = (None, None, None)
    try:
        yield sp
    except BaseException as exc:
        exc_info = (type(exc), exc, exc.__traceback__)
        safe_err = sanitize_error(exc)
        try:
            sp.set_error(safe_err)
        except Exception:
            pass
        try:
            active_trace.record_stage_error(name, safe_err)
        except Exception:
            pass
        raise
    finally:
        if span_cm is not None:
            try:
                span_cm.__exit__(*exc_info)
            except Exception as exc:
                logger.debug("[LANGFUSE] stage_span exit ignored (%s): %s", name, sanitize_error(exc))


def safe_span_update(
    span: Optional[SpanHandle],
    *,
    output: Optional[Any] = None,
    metadata: Optional[Dict[str, Any]] = None,
    omit_content: bool = True,
) -> None:
    """Safely update a SpanHandle with sanitized output and metadata."""
    if span is None:
        return
    try:
        cfg = get_langfuse_config()
        eff_omit = bool(cfg.redact_content or omit_content)
        safe_out = (
            sanitize_io_value(output, cfg, kind="output", omit_content=eff_omit)
            if output is not None
            else None
        )
        safe_meta = (
            sanitize_value(dict(metadata), max_str_chars=300, redact_content=cfg.redact_content)
            if metadata
            else None
        )
        span.update(
            output=safe_out,
            metadata=safe_meta if isinstance(safe_meta, dict) else None,
        )
    except Exception as exc:
        logger.debug("[LANGFUSE] safe_span_update ignored: %s", sanitize_error(exc))


__all__ = [
    "WorkflowObservationHandle",
    "capture_trace_correlation",
    "capture_traceparent",
    "safe_span_update",
    "sanitize_source_label",
    "should_trace_ingestion_chunks",
    "stage_span",
    "sync_workflow_trace",
    "workflow_trace",
]
