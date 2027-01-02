"""Centralized Langfuse observability bridge for Database Knowledgebase & NEW_DB.

Provides fail-open, privacy-safe trace and stage-span helpers that integrate
with `app.core.observability` and reuse active traces (HTTP, RAG, SSE, WebSocket,
or ARQ background tasks) without creating duplicate root traces or leaking
credentials, DSNs, raw parameter values, or database rows.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import logging
from typing import Any, Dict, Iterator, Mapping, Optional, Sequence
import uuid

from app.core.observability import (
    SpanHandle,
    TraceCorrelationContext,
    TraceSession,
    flush_langfuse_observability,
    get_active_trace,
    get_langfuse_config,
    inject_traceparent,
    sanitize_error,
    sanitize_io_value,
    sanitize_text_for_trace,
    sanitize_value,
    scrub_secrets,
    start_trace,
    trace_scope,
    truncate_text,
)
from .sanitizer import AuditSanitizer

logger = logging.getLogger("database_knowledgebase.observability.langfuse")


def sanitize_db_error(exc_or_msg: Any) -> str:
    """Scrub database driver credentials, paths, and tokens from errors."""
    if exc_or_msg is None:
        return ""
    try:
        _, audit_cleaned = AuditSanitizer.sanitize_error(exc_or_msg)
    except Exception:
        audit_cleaned = str(exc_or_msg)
    try:
        return sanitize_error(audit_cleaned)
    except Exception:
        return scrub_secrets(str(audit_cleaned))


def sanitize_db_query(query: Optional[str], *, config: Any = None) -> Any:
    """Sanitize a user NL database question for Langfuse trace inputs."""
    if query is None:
        return None
    cfg = config or get_langfuse_config()
    try:
        pre_cleaned = AuditSanitizer.sanitize_text(str(query))
    except Exception:
        pre_cleaned = str(query)
    return sanitize_text_for_trace(pre_cleaned, cfg, kind="input")


def sanitize_db_sql_summary(
    sql: Optional[str],
    *,
    parameters: Optional[Dict[str, Any]] = None,
    config: Any = None,
) -> Dict[str, Any]:
    """Build a privacy-safe SQL summary respecting LANGFUSE_REDACT_CONTENT."""
    cfg = config or get_langfuse_config()
    summary: Dict[str, Any] = {
        "sql_present": bool(sql and str(sql).strip()),
    }
    if sql:
        raw_sql = str(sql)
        summary["sql_length"] = len(raw_sql)
        summary["sql_hash"] = hashlib.sha256(raw_sql.encode("utf-8")).hexdigest()[:16]
        if getattr(cfg, "redact_content", False):
            summary["sql_redacted"] = True
        else:
            cleaned = AuditSanitizer.sanitize_text(raw_sql)
            cleaned = scrub_secrets(cleaned)
            max_chars = int(getattr(cfg, "output_preview_chars", 800) or 800)
            summary["sql_preview"] = truncate_text(cleaned, max_chars)
    if parameters and isinstance(parameters, Mapping):
        try:
            summary["parameters_masked"] = AuditSanitizer.sanitize_parameters(dict(parameters))
        except Exception:
            summary["parameters_count"] = len(parameters)
    return summary


def sanitize_db_result_summary(
    *,
    row_count: int = 0,
    columns: Optional[Sequence[str]] = None,
    truncated: bool = False,
    execution_time_ms: Optional[float] = None,
    answer_preview: Optional[str] = None,
    disambiguation_required: bool = False,
    disambiguation_entity_type: Optional[str] = None,
    temporal_notice: Optional[str] = None,
    config: Any = None,
) -> Dict[str, Any]:
    """Summarize DB query results without ever including raw database rows."""
    cfg = config or get_langfuse_config()
    cols_list = [str(c) for c in (columns or [])]
    summary: Dict[str, Any] = {
        "row_count": int(row_count or 0),
        "column_count": len(cols_list),
        "columns": cols_list[:20],
        "truncated": bool(truncated),
    }
    if execution_time_ms is not None:
        summary["execution_time_ms"] = round(float(execution_time_ms), 2)
    if disambiguation_required:
        summary["disambiguation_required"] = True
        if disambiguation_entity_type:
            summary["disambiguation_entity_type"] = str(disambiguation_entity_type)
    if temporal_notice:
        summary["temporal_notice"] = sanitize_text_for_trace(
            AuditSanitizer.sanitize_text(str(temporal_notice)),
            cfg,
            kind="output",
        )
    if answer_preview is not None:
        summary["answer"] = sanitize_text_for_trace(
            AuditSanitizer.sanitize_text(str(answer_preview)),
            cfg,
            kind="output",
        )
    return summary


def safe_stage_update(
    span: Optional[SpanHandle],
    *,
    output: Optional[Any] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """Update a SpanHandle fail-open with sanitized output/metadata."""
    if span is None:
        return
    try:
        cfg = get_langfuse_config()
        safe_out = (
            sanitize_io_value(output, cfg, kind="output", omit_content=cfg.redact_content)
            if output is not None
            else None
        )
        safe_meta = (
            sanitize_value(metadata, redact_content=cfg.redact_content)
            if metadata is not None
            else None
        )
        span.update(output=safe_out, metadata=safe_meta)
    except Exception as exc:
        logger.debug("Fail-open Langfuse stage update suppressed: %s", exc)


class DBObservationHandle:
    """Mutable handle returned by `dbkb_workflow_trace` to enrich trace/span outcomes."""

    def __init__(
        self,
        trace: Optional[TraceSession],
        span: Optional[SpanHandle],
        owns_trace: bool,
    ) -> None:
        self.trace = trace
        self.span = span
        self.owns_trace = owns_trace
        self._status: str = "success"
        self._output: Optional[Any] = None
        self._metadata: Dict[str, Any] = {}
        self._error: Optional[str] = None

    @property
    def is_active(self) -> bool:
        return self.trace is not None

    def set_output(
        self,
        output: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        status: Optional[str] = None,
    ) -> None:
        try:
            cfg = get_langfuse_config()
            if output is not None:
                self._output = sanitize_io_value(output, cfg, kind="output", omit_content=cfg.redact_content)
            if metadata:
                clean_meta = sanitize_value(metadata, redact_content=cfg.redact_content)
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
                        upd["metadata"] = self._metadata
                    if upd:
                        root_obs.update(**upd)
        except Exception as exc:
            logger.debug("Fail-open Langfuse set_output suppressed: %s", exc)

    def set_error(self, error: Any, *, metadata: Optional[Dict[str, Any]] = None) -> None:
        try:
            safe_err = sanitize_db_error(error)
            self._status = "error"
            self._error = safe_err
            if metadata:
                cfg = get_langfuse_config()
                clean_meta = sanitize_value(metadata, redact_content=cfg.redact_content)
                if isinstance(clean_meta, dict):
                    self._metadata.update(clean_meta)
            if self.span is not None:
                self.span.set_error(safe_err, metadata=self._metadata or None)
        except Exception as exc:
            logger.debug("Fail-open Langfuse set_error suppressed: %s", exc)

    def get_correlation_headers(self) -> Dict[str, str]:
        try:
            if self.trace is not None or self.span is not None:
                return inject_traceparent(span=self.span, trace=self.trace)
            return inject_traceparent()
        except Exception:
            return {}


@contextmanager
def dbkb_workflow_trace(
    *,
    name: str,
    module: str = "database_knowledgebase",
    entry_point: Optional[str] = None,
    tenant_id: Optional[Any] = None,
    user_id: Optional[Any] = None,
    kb_id: Optional[Any] = None,
    agent_id: Optional[Any] = None,
    session_id: Optional[Any] = None,
    request_id: Optional[str] = None,
    query: Optional[str] = None,
    input_data: Optional[Any] = None,
    metadata: Optional[Dict[str, Any]] = None,
    correlation: Optional[TraceCorrelationContext] = None,
    link_as_child: bool = False,
    tags: Optional[Sequence[str]] = None,
    is_background_job: bool = False,
    flush_on_exit: bool = False,
    reuse_active_trace: bool = True,
    avoid_duplicate_wrapper: bool = False,
    omit_content: Optional[bool] = None,
) -> Iterator[DBObservationHandle]:
    """Run an operation inside a root trace or child span when a trace already exists.

    Guarantees fail-open semantics: Langfuse errors can never fail or delay
    database knowledgebase execution, retrieval, SQL validation, or sync jobs.
    """
    handle = DBObservationHandle(trace=None, span=None, owns_trace=False)
    mode = "noop"
    span_cm = None
    session = None
    scope_cm = None

    try:
        cfg = get_langfuse_config()
        active_trace = get_active_trace() if cfg.enabled else None
        if not cfg.enabled:
            mode = "noop"
        elif is_background_job and not cfg.trace_background_jobs and (active_trace is None or link_as_child):
            mode = "noop"
        elif avoid_duplicate_wrapper and active_trace is not None and not link_as_child and active_trace.trace_name == name:
            owner_handle = getattr(active_trace, "_dbkb_owner_handle", None)
            handle = (
                owner_handle
                if isinstance(owner_handle, DBObservationHandle)
                else DBObservationHandle(trace=active_trace, span=None, owns_trace=False)
            )
            mode = "noop"
        else:
            raw_input: Dict[str, Any] = {}
            if query is not None:
                raw_input["query"] = sanitize_db_query(query, config=cfg)
            if input_data is not None:
                if isinstance(input_data, Mapping):
                    for k, v in input_data.items():
                        if k != "query":
                            raw_input[k] = v
                    if "query" in input_data and "query" not in raw_input:
                        raw_input["query"] = sanitize_db_query(str(input_data["query"]), config=cfg)
                else:
                    raw_input["payload"] = input_data

            effective_omit = bool(cfg.redact_content or omit_content)
            safe_input = (
                sanitize_io_value(raw_input, cfg, kind="input", omit_content=effective_omit)
                if raw_input
                else None
            )
            base_meta: Dict[str, Any] = {}
            if kb_id is not None:
                base_meta["kb_id"] = str(kb_id)
            if metadata:
                base_meta.update(metadata)
            safe_meta = sanitize_value(base_meta, redact_content=cfg.redact_content) if base_meta else None

            if reuse_active_trace and active_trace is not None and not link_as_child:
                try:
                    span_cm = active_trace.span(
                        name=name,
                        input=safe_input,
                        metadata=safe_meta,
                        omit_content=omit_content,
                    )
                    sp = span_cm.__enter__()
                    handle = DBObservationHandle(trace=active_trace, span=sp, owns_trace=False)
                    mode = "child_span"
                except Exception as exc:
                    logger.debug("Fail-open Langfuse child span enter suppressed: %s", exc)
                    span_cm = None
                    mode = "noop"
            else:
                # No reusable active trace (or detached linked background trace) -> create root trace
                kb_scope = f"dbkb-{kb_id}" if kb_id is not None else "default"
                session = start_trace(
                    name=name,
                    module=module,
                    entry_point=entry_point or name,
                    tenant_id=str(tenant_id or "unknown_tenant"),
                    user_id=str(user_id) if user_id is not None else "system",
                    agent_id=str(agent_id) if agent_id is not None else kb_scope,
                    session_id=str(session_id) if session_id is not None else kb_scope,
                    request_id=request_id or f"dbkb-{uuid.uuid4().hex[:12]}",
                    input=safe_input,
                    metadata=safe_meta,
                    tags=tags,
                    correlation=correlation,
                    link_as_child=link_as_child,
                    omit_content=bool(omit_content),
                )
                handle = DBObservationHandle(trace=session, span=None, owns_trace=True)
                try:
                    setattr(session, "_dbkb_owner_handle", handle)
                except Exception:
                    pass
                scope_cm = trace_scope(session)
                try:
                    scope_cm.__enter__()
                    mode = "root_trace"
                except Exception as scope_exc:
                    logger.debug("Fail-open Langfuse trace_scope enter suppressed: %s", scope_exc)
                    scope_cm = None
                    try:
                        if getattr(session, "_dbkb_owner_handle", None) is handle:
                            delattr(session, "_dbkb_owner_handle")
                    except Exception:
                        pass
                    mode = "noop"
    except Exception as setup_exc:
        logger.debug("Fail-open Langfuse workflow trace setup suppressed: %s", setup_exc)
        handle = DBObservationHandle(trace=None, span=None, owns_trace=False)
        mode = "noop"
        span_cm = None
        scope_cm = None

    if mode == "noop":
        yield handle
        return

    if mode == "child_span":
        exc_info: Any = (None, None, None)
        try:
            yield handle
        except BaseException as exc:
            exc_info = (type(exc), exc, exc.__traceback__)
            handle.set_error(exc)
            raise
        finally:
            try:
                if span_cm is not None:
                    span_cm.__exit__(*exc_info)
            except Exception as exit_exc:
                logger.debug("Fail-open Langfuse child span exit suppressed: %s", exit_exc)
        return

    exc_info_root: Any = (None, None, None)
    try:
        yield handle
    except BaseException as exc:
        exc_info_root = (type(exc), exc, exc.__traceback__)
        handle.set_error(exc)
        raise
    finally:
        try:
            if session is not None and getattr(session, "_dbkb_owner_handle", None) is handle:
                delattr(session, "_dbkb_owner_handle")
        except Exception:
            pass
        try:
            if session is not None:
                session.finish(
                    status=handle._status,
                    output=handle._output,
                    metadata=handle._metadata or None,
                    error=handle._error,
                )
        except Exception as fin_exc:
            logger.debug("Fail-open Langfuse trace finish suppressed: %s", fin_exc)
        try:
            if scope_cm is not None:
                scope_cm.__exit__(*exc_info_root)
        except Exception as scope_exit_exc:
            logger.debug("Fail-open Langfuse trace_scope exit suppressed: %s", scope_exit_exc)
        if flush_on_exit:
            try:
                flush_langfuse_observability()
            except Exception as flush_exc:
                logger.debug("Fail-open Langfuse flush suppressed: %s", flush_exc)


@contextmanager
def dbkb_stage_span(
    name: str,
    *,
    input_data: Optional[Any] = None,
    metadata: Optional[Dict[str, Any]] = None,
    omit_content: Optional[bool] = None,
) -> Iterator[Optional[SpanHandle]]:
    """Open a fail-open child stage span under the currently active trace, if any."""
    active_trace = None
    span_cm = None
    sp: Optional[SpanHandle] = None
    try:
        cfg = get_langfuse_config()
        if cfg.enabled:
            active_trace = get_active_trace()
            if active_trace is not None:
                effective_omit = bool(cfg.redact_content or omit_content)
                safe_input = (
                    sanitize_io_value(input_data, cfg, kind="input", omit_content=effective_omit)
                    if input_data is not None
                    else None
                )
                safe_meta = sanitize_value(metadata, redact_content=cfg.redact_content) if metadata else None
                span_cm = active_trace.span(name=name, input=safe_input, metadata=safe_meta, omit_content=omit_content)
                sp = span_cm.__enter__()
    except Exception as exc:
        logger.debug("Fail-open Langfuse stage span '%s' suppressed: %s", name, exc)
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
        safe_err = sanitize_db_error(exc)
        try:
            sp.set_error(safe_err)
        except Exception:
            pass
        try:
            if active_trace is not None:
                active_trace.record_stage_error(name, safe_err)
        except Exception:
            pass
        raise
    finally:
        try:
            span_cm.__exit__(*exc_info)
        except Exception as exit_exc:
            logger.debug("Fail-open Langfuse stage span exit suppressed: %s", exit_exc)
