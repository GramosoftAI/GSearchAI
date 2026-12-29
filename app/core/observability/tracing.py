"""Centralized async, streaming, and cross-process Langfuse trace and span primitives."""

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import re
import time
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from .client import get_langfuse_manager
from .config import LangfuseConfig, get_langfuse_config
from .sanitization import (
    sanitize_error,
    sanitize_io_value,
    sanitize_propagated_metadata,
    sanitize_value,
)

logger = logging.getLogger(__name__)

INLINE_LLM_ERROR_PREFIXES = (
    "Error: All answer generation models",
    " [Error: Stream timed out]",
    " [Error: Stream interrupted",
)

_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")

_active_trace_session: ContextVar[Optional["TraceSession"]] = ContextVar(
    "gsearchai_langfuse_trace", default=None
)
_active_span_handle: ContextVar[Optional["SpanHandle"]] = ContextVar(
    "gsearchai_langfuse_span", default=None
)
_active_generation_handle: ContextVar[Optional["SpanHandle"]] = ContextVar(
    "gsearchai_langfuse_generation", default=None
)


def get_active_trace() -> Optional["TraceSession"]:
    """Return active TraceSession for the current async task, if any."""
    return _active_trace_session.get()


def set_active_trace(session: Optional["TraceSession"]) -> Token:
    """Bind a TraceSession into the current async context."""
    return _active_trace_session.set(session)


def reset_active_trace(token: Token) -> None:
    """Safely detach a trace session ContextVar token without raising."""
    try:
        _active_trace_session.reset(token)
    except Exception:
        pass


def get_active_span() -> Optional["SpanHandle"]:
    """Return currently active open child SpanHandle in this async context, if any."""
    span = _active_span_handle.get()
    if span is not None and not span._ended and not span.is_noop:
        return span
    return None


def get_active_generation() -> Optional["SpanHandle"]:
    """Return currently active open generation SpanHandle in this async context, if any."""
    gen = _active_generation_handle.get()
    if gen is not None and not gen._ended and not gen.is_noop:
        return gen
    return None


def detect_inline_llm_error(answer_text: str) -> Optional[str]:
    """Detect non-raising inline error markers emitted by DeepInfraLLMClient.stream_answer."""
    if not answer_text:
        return None
    for marker in INLINE_LLM_ERROR_PREFIXES:
        idx = answer_text.find(marker)
        if idx != -1:
            return answer_text[idx:].strip()
    return None


@dataclass(frozen=True)
class TraceCorrelationContext:
    """Immutable cross-task and cross-process trace correlation carrier."""

    trace_id: Optional[str] = None
    parent_span_id: Optional[str] = None
    traceparent: Optional[str] = None
    request_id: Optional[str] = None
    tenant_id: Optional[str] = None
    user_id: Optional[str] = None
    session_id: Optional[str] = None
    agent_id: Optional[str] = None
    source_module: Optional[str] = None

    def to_langfuse_trace_context(self) -> Optional[Dict[str, str]]:
        """Return a valid Langfuse `TraceContext` dict when a 32-hex trace_id is available."""
        if not self.trace_id or not _HEX32_RE.match(self.trace_id):
            return None
        ctx: Dict[str, str] = {"trace_id": self.trace_id}
        if self.parent_span_id and _HEX16_RE.match(self.parent_span_id):
            ctx["parent_span_id"] = self.parent_span_id
        return ctx


def _format_traceparent_from_otel_span(otel_span: Optional[Any]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    if otel_span is None:
        return None, None, None
    try:
        span_ctx = otel_span.get_span_context()
        if span_ctx is None or not getattr(span_ctx, "is_valid", False):
            return None, None, None
        trace_id = f"{span_ctx.trace_id:032x}"
        span_id = f"{span_ctx.span_id:016x}"
        flags = int(getattr(span_ctx, "trace_flags", 1) or 1) & 0xFF
        return trace_id, span_id, f"00-{trace_id}-{span_id}-{flags:02x}"
    except Exception:
        return None, None, None


def inject_traceparent(
    carrier: Optional[Dict[str, str]] = None,
    *,
    span: Optional["SpanHandle"] = None,
    trace: Optional["TraceSession"] = None,
) -> Dict[str, str]:
    """Inject W3C `traceparent` header from active span/trace into carrier dictionary (fail-open)."""
    out = dict(carrier) if carrier is not None else {}
    try:
        target_obs = None
        if span is not None and span._obs is not None:
            target_obs = span._obs
        else:
            active_sp = get_active_span()
            if active_sp is not None:
                target_obs = active_sp._obs
            else:
                active_tr = trace or get_active_trace()
                if active_tr is not None:
                    target_obs = active_tr._root
        otel_span = getattr(target_obs, "_otel_span", None) if target_obs is not None else None
        if otel_span is not None:
            from opentelemetry import trace as otel_trace_api
            from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

            otel_ctx = otel_trace_api.set_span_in_context(otel_span)
            TraceContextTextMapPropagator().inject(out, context=otel_ctx)
            return out
    except Exception:
        pass
    return out


def extract_traceparent(headers: Optional[Mapping[str, str]]) -> TraceCorrelationContext:
    """Parse W3C `traceparent` headers into a `TraceCorrelationContext` without raising."""
    if not headers:
        return TraceCorrelationContext()
    try:
        normalized = {str(k).lower(): str(v) for k, v in headers.items() if v is not None}
        raw_tp = normalized.get("traceparent")
        if not raw_tp:
            return TraceCorrelationContext()
        from opentelemetry import trace as otel_trace_api
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        otel_ctx = TraceContextTextMapPropagator().extract({"traceparent": raw_tp})
        span = otel_trace_api.get_current_span(otel_ctx)
        trace_id, span_id, formatted = _format_traceparent_from_otel_span(span)
        if not trace_id:
            return TraceCorrelationContext()
        return TraceCorrelationContext(
            trace_id=trace_id,
            parent_span_id=span_id,
            traceparent=formatted or raw_tp,
        )
    except Exception:
        return TraceCorrelationContext()


def get_current_trace_correlation(
    *,
    request_id: Optional[str] = None,
    source_module: Optional[str] = None,
) -> TraceCorrelationContext:
    """Snapshot current trace & span IDs + identity metadata for detached jobs or remote HTTP calls."""
    active_tr = get_active_trace()
    active_sp = get_active_span()
    obs = (active_sp._obs if active_sp is not None else None) or (active_tr._root if active_tr is not None else None)
    otel_span = getattr(obs, "_otel_span", None) if obs is not None else None
    trace_id, span_id, tp = _format_traceparent_from_otel_span(otel_span)
    if not trace_id and active_tr is not None and active_tr.trace_id and _HEX32_RE.match(active_tr.trace_id):
        trace_id = active_tr.trace_id
    return TraceCorrelationContext(
        trace_id=trace_id,
        parent_span_id=span_id,
        traceparent=tp,
        request_id=request_id or (active_tr.request_id if active_tr else None),
        tenant_id=active_tr.tenant_id if active_tr else None,
        user_id=active_tr.user_id if active_tr else None,
        session_id=active_tr.session_id if active_tr else None,
        agent_id=active_tr.agent_id if active_tr else None,
        source_module=source_module or (active_tr.module if active_tr else None),
    )


def _propagate_context(
    *,
    otel_span: Optional[Any],
    user_id: Optional[str],
    session_id: Optional[str],
    trace_metadata: Dict[str, str],
    version: Optional[str],
    tags: List[str],
    environment: Optional[str],
    trace_name: str,
):
    """Build combined OTel active-span + Langfuse attribute propagation context."""
    stack = ExitStack()
    if otel_span is not None:
        from opentelemetry import trace as otel_trace_api

        stack.enter_context(otel_trace_api.use_span(otel_span, end_on_exit=False))

    from langfuse import propagate_attributes

    stack.enter_context(
        propagate_attributes(
            user_id=user_id,
            session_id=session_id,
            metadata=trace_metadata or None,
            version=version,
            tags=tags or None,
            trace_name=trace_name,
            environment=environment,
        )
    )
    return stack


class SpanHandle:
    """Fail-open wrapper around a Langfuse span, generation, embedding, or retriever observation."""

    def __init__(
        self,
        observation: Optional[Any],
        config: LangfuseConfig,
        *,
        name: str,
        as_type: str = "span",
        session: Optional["TraceSession"] = None,
        omit_content: bool = False,
        prev_span: Optional["SpanHandle"] = None,
        span_token: Optional[Token] = None,
        prev_gen: Optional["SpanHandle"] = None,
        gen_token: Optional[Token] = None,
    ) -> None:
        self._obs = observation
        self._config = config
        self.name = name
        self.as_type = as_type
        self._session = session
        self._omit_content = omit_content
        self._started_at = time.perf_counter()
        self._first_token_at: Optional[datetime] = None
        self._ended = False
        self._has_error = False
        self._usage_recorded = False
        self._gateway_enriched = False
        self._resolved_model: Optional[str] = None
        self._metadata_buffer: Dict[str, Any] = {}
        self._aggregate_accumulator: Optional["BatchUsageAccumulator"] = None
        self._prev_span = prev_span
        self._span_token = span_token
        self._prev_gen = prev_gen
        self._gen_token = gen_token

    @property
    def is_noop(self) -> bool:
        return self._obs is None

    @property
    def span_id(self) -> Optional[str]:
        if self._obs is None:
            return None
        otel_span = getattr(self._obs, "_otel_span", None)
        _, span_id, _ = _format_traceparent_from_otel_span(otel_span)
        return span_id

    @property
    def usage_recorded(self) -> bool:
        return self._usage_recorded

    def mark_first_token(self) -> Optional[datetime]:
        """Record TTFT timestamp once on the first streamed chunk."""
        if self._first_token_at is not None or self._obs is None:
            return self._first_token_at
        now = datetime.now(timezone.utc)
        self._first_token_at = now
        if self.as_type == "generation":
            self.update(completion_start_time=now)
        return now

    def update(
        self,
        *,
        input: Optional[Any] = None,
        output: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
        level: Optional[str] = None,
        status_message: Optional[str] = None,
        model: Optional[str] = None,
        model_parameters: Optional[Dict[str, Any]] = None,
        usage_details: Optional[Dict[str, int]] = None,
        cost_details: Optional[Dict[str, float]] = None,
        completion_start_time: Optional[datetime] = None,
    ) -> None:
        if self._obs is None or self._ended:
            return
        try:
            kwargs: Dict[str, Any] = {}
            if input is not None:
                kwargs["input"] = sanitize_io_value(
                    input,
                    self._config,
                    kind="input",
                    omit_content=self._omit_content,
                )
            if output is not None:
                kwargs["output"] = sanitize_io_value(
                    output,
                    self._config,
                    kind="output",
                    omit_content=self._omit_content,
                )
            if metadata is not None:
                merged_meta = dict(self._metadata_buffer)
                merged_meta.update(metadata)
                self._metadata_buffer = merged_meta
                kwargs["metadata"] = sanitize_value(merged_meta, max_str_chars=400)
            if level is not None:
                kwargs["level"] = level
            if status_message is not None:
                kwargs["status_message"] = sanitize_error(status_message)
            if model is not None and self.as_type in ("generation", "embedding"):
                kwargs["model"] = str(model)
            if model_parameters is not None and self.as_type in ("generation", "embedding"):
                kwargs["model_parameters"] = sanitize_value(model_parameters, max_str_chars=120)
            if usage_details is not None and self.as_type in ("generation", "embedding"):
                clean_usage = {
                    str(k): int(v)
                    for k, v in usage_details.items()
                    if v is not None and not isinstance(v, bool)
                }
                if clean_usage:
                    kwargs["usage_details"] = clean_usage
                    self._usage_recorded = True
            if cost_details is not None and self.as_type in ("generation", "embedding"):
                clean_cost = {
                    str(k): float(v)
                    for k, v in cost_details.items()
                    if v is not None and not isinstance(v, bool)
                }
                if clean_cost:
                    kwargs["cost_details"] = clean_cost
            if completion_start_time is not None and self.as_type in ("generation", "embedding"):
                kwargs["completion_start_time"] = completion_start_time
            if kwargs:
                self._obs.update(**kwargs)
        except Exception as exc:
            logger.debug("[LANGFUSE] Span update ignored (%s): %s", self.name, sanitize_error(exc))

    def enrich_gateway_metadata(
        self,
        *,
        provider_id: Optional[str] = None,
        requested_model_id: Optional[str] = None,
        resolved_model_id: Optional[str] = None,
        fallback_used: Optional[bool] = None,
        fallback_chain: Optional[Sequence[str]] = None,
        attempts: Optional[int] = None,
        retry_count: Optional[int] = None,
        finish_reason: Optional[str] = None,
        gateway_latency_ms: Optional[float] = None,
        egress_summary: Optional[Dict[str, Any]] = None,
        usage_details: Optional[Dict[str, int]] = None,
        cost_details: Optional[Dict[str, float]] = None,
    ) -> None:
        """Attach provider/retry/fallback/egress telemetry to an active span without double-counting."""
        if self._obs is None or self._ended:
            return
        meta: Dict[str, Any] = {}
        if provider_id is not None:
            meta["provider_id"] = provider_id
        if requested_model_id is not None:
            meta["requested_model_id"] = requested_model_id
        if resolved_model_id is not None:
            meta["resolved_model_id"] = resolved_model_id
        if fallback_used is not None:
            meta["fallback_used"] = bool(fallback_used)
        if fallback_chain:
            meta["fallback_chain"] = list(fallback_chain)
        if attempts is not None:
            meta["attempts"] = int(attempts)
        if retry_count is not None:
            meta["retry_count"] = int(retry_count)
        if finish_reason is not None:
            meta["finish_reason"] = finish_reason
        if gateway_latency_ms is not None:
            meta["gateway_latency_ms"] = round(float(gateway_latency_ms), 2)
        if egress_summary is not None:
            meta["egress"] = egress_summary

        self._gateway_enriched = True
        if resolved_model_id:
            self._resolved_model = str(resolved_model_id)
        update_kwargs: Dict[str, Any] = {"metadata": meta}
        if resolved_model_id and self.as_type in ("generation", "embedding"):
            update_kwargs["model"] = resolved_model_id
        if not self._usage_recorded and usage_details:
            update_kwargs["usage_details"] = usage_details
            if cost_details:
                update_kwargs["cost_details"] = cost_details
        self.update(**update_kwargs)

    def set_error(self, error: Any, *, metadata: Optional[Dict[str, Any]] = None) -> None:
        self._has_error = True
        msg = sanitize_error(error)
        merged_meta = dict(metadata or {})
        merged_meta["error"] = msg
        merged_meta["status"] = "error"
        self.update(level="ERROR", status_message=msg, metadata=merged_meta)

    def _restore_context_tokens(self) -> None:
        if self._gen_token is not None:
            try:
                _active_generation_handle.reset(self._gen_token)
            except ValueError:
                _active_generation_handle.set(self._prev_gen)
            self._gen_token = None
        if self._span_token is not None:
            try:
                _active_span_handle.reset(self._span_token)
            except ValueError:
                _active_span_handle.set(self._prev_span)
            self._span_token = None

    def end(self) -> None:
        if self._ended:
            return
        self._ended = True
        self._restore_context_tokens()
        if self._obs is None:
            return
        try:
            duration_ms = round((time.perf_counter() - self._started_at) * 1000.0, 2)
            merged_meta = dict(self._metadata_buffer)
            end_kwargs: Dict[str, Any] = {}
            if self._aggregate_accumulator is not None and self._aggregate_accumulator.calls > 0:
                merged_meta.setdefault("usage_summary", self._aggregate_accumulator.to_metadata())
                if self.as_type in ("generation", "embedding") and not self._usage_recorded:
                    if self._aggregate_accumulator.total_tokens > 0 or self._aggregate_accumulator.input_tokens > 0:
                        end_kwargs["usage_details"] = {
                            "input": self._aggregate_accumulator.input_tokens,
                            "output": self._aggregate_accumulator.output_tokens,
                            "total": self._aggregate_accumulator.total_tokens,
                        }
                        self._usage_recorded = True
                    if self._aggregate_accumulator.cost_usd > 0:
                        end_kwargs["cost_details"] = {
                            "total": round(self._aggregate_accumulator.cost_usd, 6),
                        }
            merged_meta["duration_ms"] = duration_ms
            end_kwargs["metadata"] = sanitize_value(merged_meta, max_str_chars=400)
            self._obs.update(**end_kwargs)
            self._obs.end()
        except Exception as exc:
            logger.debug("[LANGFUSE] Span end ignored (%s): %s", self.name, sanitize_error(exc))


InstantPDFSpanHandle = SpanHandle


@dataclass
class BatchUsageAccumulator:
    """Aggregates usage, cost, retries, fallbacks, and errors for coarse bulk-ingestion spans."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    retries: int = 0
    fallbacks: int = 0
    errors: int = 0
    models_used: set[str] = field(default_factory=set)

    def record(
        self,
        *,
        usage_details: Optional[Dict[str, int]] = None,
        cost_details: Optional[Dict[str, float]] = None,
        model_id: Optional[str] = None,
        retry_count: int = 0,
        fallback_used: bool = False,
        error: bool = False,
    ) -> None:
        self.calls += 1
        if usage_details:
            inp = int(usage_details.get("input", 0) or 0)
            out = int(usage_details.get("output", 0) or 0)
            tot = int(usage_details.get("total", inp + out) or 0)
            self.input_tokens += max(0, inp)
            self.output_tokens += max(0, out)
            self.total_tokens += max(0, tot)
        if cost_details and "total" in cost_details:
            self.cost_usd = round(self.cost_usd + float(cost_details["total"] or 0.0), 6)
        self.retries += max(0, int(retry_count or 0))
        if fallback_used:
            self.fallbacks += 1
        if error:
            self.errors += 1
        if model_id:
            self.models_used.add(str(model_id))

    def to_metadata(self) -> Dict[str, Any]:
        return {
            "gateway_calls": self.calls,
            "usage_unit": "tokens",
            "input_usage_count": self.input_tokens,
            "output_usage_count": self.output_tokens,
            "total_usage_count": self.total_tokens,
            "total_cost_usd": round(self.cost_usd, 6),
            "total_retries": self.retries,
            "total_fallbacks": self.fallbacks,
            "error_count": self.errors,
            "models_used": sorted(self.models_used)[:10],
        }


class TraceSession:
    """Tracks one logical AI workflow execution across async, streaming, or batch stages."""

    def __init__(
        self,
        *,
        client: Optional[Any],
        config: LangfuseConfig,
        root_span: Optional[Any],
        tenant_id: str,
        user_id: str,
        agent_id: str = "default",
        session_id: str = "default",
        conversation_id: Optional[str] = None,
        request_id: Optional[str] = None,
        module: str = "instant_pdf",
        entry_point: str = "instant_pdf",
        trace_name: str = "instant_pdf_question",
        parent_trace_id: Optional[str] = None,
        parent_span_id: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        omit_content: bool = False,
    ) -> None:
        self._client = client
        self.config = config
        self._root = root_span
        self.tenant_id = str(tenant_id)
        self.user_id = str(user_id)
        self.agent_id = str(agent_id or "default")
        self.session_id = str(session_id or "default")
        self.conversation_id = str(conversation_id) if conversation_id else None
        self.request_id = str(request_id) if request_id else None
        self.module = str(module or "app")
        self.entry_point = str(entry_point or self.module)
        self.trace_name = str(trace_name or self.module)
        self.parent_trace_id = str(parent_trace_id) if parent_trace_id else None
        self.parent_span_id = str(parent_span_id) if parent_span_id else None
        self.omit_content = bool(omit_content)
        self._started_at = time.perf_counter()
        self.closed = False
        self._recorded_error: Optional[str] = None
        self.accumulator = BatchUsageAccumulator()
        self._trace_metadata = sanitize_propagated_metadata(
            {
                "tenant_id": self.tenant_id,
                "user_id": self.user_id,
                "agent_id": self.agent_id,
                "session_id": self.session_id,
                "conversation_id": self.conversation_id,
                "request_id": self.request_id,
                "module": self.module,
                "service_name": self.config.service_name,
                "environment": self.config.environment,
                "release": self.config.release,
                "entry_point": self.entry_point,
                "parent_trace_id": self.parent_trace_id,
                "parent_span_id": self.parent_span_id,
            }
        )
        base_tags = [self.module, f"entry:{self.entry_point}"]
        if tags:
            for t in tags:
                if t and str(t) not in base_tags:
                    base_tags.append(str(t))
        self._tags = base_tags

    @property
    def is_noop(self) -> bool:
        return self._client is None or self._root is None

    @property
    def trace_id(self) -> Optional[str]:
        if self._root is None:
            return None
        tid = getattr(self._root, "trace_id", None)
        if tid:
            return str(tid)
        otel_span = getattr(self._root, "_otel_span", None)
        formatted_tid, _, _ = _format_traceparent_from_otel_span(otel_span)
        return formatted_tid

    def get_correlation_context(self, *, active_span: Optional[SpanHandle] = None) -> TraceCorrelationContext:
        target_obs = (active_span._obs if active_span is not None else None) or self._root
        otel_span = getattr(target_obs, "_otel_span", None) if target_obs is not None else None
        tid, sid, tp = _format_traceparent_from_otel_span(otel_span)
        return TraceCorrelationContext(
            trace_id=tid or self.trace_id,
            parent_span_id=sid,
            traceparent=tp,
            request_id=self.request_id,
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            session_id=self.session_id,
            agent_id=self.agent_id,
            source_module=self.module,
        )

    def _start_child_observation(
        self,
        *,
        name: str,
        as_type: str = "span",
        parent: Optional[SpanHandle] = None,
        input: Optional[Any] = None,
        output: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
        model: Optional[str] = None,
        model_parameters: Optional[Dict[str, Any]] = None,
        omit_content: Optional[bool] = None,
    ) -> SpanHandle:
        effective_omit = self.omit_content if omit_content is None else bool(omit_content)
        if self.is_noop or self.closed:
            return SpanHandle(None, self.config, name=name, as_type=as_type, session=self, omit_content=effective_omit)

        if parent is not None and parent._obs is not None and not parent._ended:
            parent_obs = parent._obs
        else:
            active_sp = get_active_span()
            if active_sp is not None and active_sp._session is self:
                parent_obs = active_sp._obs
            else:
                parent_obs = self._root

        if parent_obs is None:
            return SpanHandle(None, self.config, name=name, as_type=as_type, session=self, omit_content=effective_omit)

        try:
            otel_span = getattr(parent_obs, "_otel_span", None)
            clean_input = (
                sanitize_io_value(input, self.config, kind="input", omit_content=effective_omit)
                if input is not None
                else None
            )
            clean_output = (
                sanitize_io_value(output, self.config, kind="output", omit_content=effective_omit)
                if output is not None
                else None
            )
            clean_meta = sanitize_value(metadata, max_str_chars=400) if metadata is not None else None
            kwargs: Dict[str, Any] = {
                "name": name,
                "as_type": as_type,
                "input": clean_input,
                "output": clean_output,
                "metadata": clean_meta,
                "version": self.config.release,
            }
            if model is not None and as_type in ("generation", "embedding"):
                kwargs["model"] = str(model)
            if model_parameters is not None and as_type in ("generation", "embedding"):
                kwargs["model_parameters"] = sanitize_value(model_parameters, max_str_chars=120)

            with _propagate_context(
                otel_span=otel_span,
                user_id=self.user_id[:200],
                session_id=(self.conversation_id or self.session_id)[:200],
                trace_metadata=self._trace_metadata,
                version=self.config.release[:200] if self.config.release else None,
                tags=self._tags,
                environment=self.config.environment,
                trace_name=self.trace_name,
            ):
                obs = parent_obs.start_observation(**kwargs)

            prev_span = _active_span_handle.get()
            prev_gen = _active_generation_handle.get()
            handle = SpanHandle(
                obs,
                self.config,
                name=name,
                as_type=as_type,
                session=self,
                omit_content=effective_omit,
                prev_span=prev_span,
                prev_gen=prev_gen,
            )
            handle._span_token = _active_span_handle.set(handle)
            if as_type == "generation":
                handle._gen_token = _active_generation_handle.set(handle)
            return handle
        except Exception as exc:
            logger.debug("[LANGFUSE] Child observation skipped (%s): %s", name, sanitize_error(exc))
            return SpanHandle(None, self.config, name=name, as_type=as_type, session=self, omit_content=effective_omit)

    def start_span(
        self,
        name: str,
        *,
        as_type: str = "span",
        parent: Optional[SpanHandle] = None,
        input: Optional[Any] = None,
        output: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
        model: Optional[str] = None,
        model_parameters: Optional[Dict[str, Any]] = None,
        omit_content: Optional[bool] = None,
    ) -> SpanHandle:
        return self._start_child_observation(
            name=name,
            as_type=as_type,
            parent=parent,
            input=input,
            output=output,
            metadata=metadata,
            model=model,
            model_parameters=model_parameters,
            omit_content=omit_content,
        )

    def start_generation(
        self,
        name: str = "llm_answer_generation",
        *,
        parent: Optional[SpanHandle] = None,
        model: Optional[str] = None,
        model_parameters: Optional[Dict[str, Any]] = None,
        input: Optional[Any] = None,
        output: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
        omit_content: Optional[bool] = None,
    ) -> SpanHandle:
        return self._start_child_observation(
            name=name,
            as_type="generation",
            parent=parent,
            input=input,
            output=output,
            metadata=metadata,
            model=model,
            model_parameters=model_parameters,
            omit_content=omit_content,
        )

    def start_embedding(
        self,
        name: str = "embedding_generation",
        *,
        parent: Optional[SpanHandle] = None,
        model: Optional[str] = None,
        input: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
        omit_content: Optional[bool] = None,
    ) -> SpanHandle:
        return self._start_child_observation(
            name=name,
            as_type="embedding",
            parent=parent,
            input=input,
            metadata=metadata,
            model=model,
            omit_content=omit_content,
        )

    @contextmanager
    def span(
        self,
        name: str,
        *,
        as_type: str = "span",
        parent: Optional[SpanHandle] = None,
        input: Optional[Any] = None,
        output: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
        model: Optional[str] = None,
        model_parameters: Optional[Dict[str, Any]] = None,
        omit_content: Optional[bool] = None,
    ) -> Iterator[SpanHandle]:
        """Synchronous context manager for bounded operation stages."""
        handle = self.start_span(
            name,
            as_type=as_type,
            parent=parent,
            input=input,
            output=output,
            metadata=metadata,
            model=model,
            model_parameters=model_parameters,
            omit_content=omit_content,
        )
        try:
            yield handle
        except Exception as exc:
            handle.set_error(exc)
            raise
        finally:
            handle.end()

    def record_stage_error(self, stage: str, error: Any) -> None:
        self._recorded_error = f"{stage}: {sanitize_error(error)}"

    def finish(
        self,
        *,
        status: str = "success",
        output: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
        error: Optional[Any] = None,
    ) -> None:
        """Close the parent trace exactly once."""
        if self.closed:
            return
        self.closed = True
        if self._root is None:
            return
        try:
            duration_ms = round((time.perf_counter() - self._started_at) * 1000.0, 2)
            merged_meta = dict(metadata or {})
            if self.accumulator.calls > 0:
                merged_meta.setdefault("usage_summary", self.accumulator.to_metadata())
            update_kwargs: Dict[str, Any] = {
                "metadata": sanitize_value(
                    {
                        **merged_meta,
                        "status": "error" if error is not None else status,
                        "duration_ms": duration_ms,
                    },
                    max_str_chars=400,
                )
            }
            if output is not None:
                update_kwargs["output"] = sanitize_io_value(
                    output,
                    self.config,
                    kind="output",
                    omit_content=self.omit_content,
                )
            if error is not None:
                err_msg = sanitize_error(error)
                update_kwargs["level"] = "ERROR"
                update_kwargs["status_message"] = err_msg
            elif self._recorded_error is not None:
                update_kwargs["level"] = "ERROR"
                update_kwargs["status_message"] = self._recorded_error
            elif status == "empty_evidence":
                update_kwargs["level"] = "WARNING"

            self._root.update(**update_kwargs)
            self._root.end()
        except Exception as exc:
            logger.debug("[LANGFUSE] Trace finish ignored: %s", sanitize_error(exc))


def build_usage_and_cost_details(
    usage_data: Optional[Dict[str, Any]],
    *,
    model_name: Optional[str] = None,
    operation_type: str = "generation",
    provider: Optional[str] = None,
    task: Optional[str] = None,
) -> tuple[Optional[Dict[str, int]], Optional[Dict[str, float]]]:
    """Convert actual provider usage dict into Langfuse usage_details & cost_details without fabrication."""
    if not isinstance(usage_data, dict) or not usage_data:
        return None, None

    raw_in = usage_data.get("prompt_tokens", usage_data.get("input_tokens"))
    raw_out = usage_data.get("completion_tokens", usage_data.get("output_tokens"))
    raw_tot = usage_data.get("total_tokens")

    usage_details: Dict[str, int] = {}
    if isinstance(raw_in, (int, float)) and not isinstance(raw_in, bool):
        usage_details["input"] = max(0, int(raw_in))
    if isinstance(raw_out, (int, float)) and not isinstance(raw_out, bool):
        usage_details["output"] = max(0, int(raw_out))
    if isinstance(raw_tot, (int, float)) and not isinstance(raw_tot, bool):
        usage_details["total"] = max(0, int(raw_tot))
    elif "input" in usage_details and "output" in usage_details:
        usage_details["total"] = usage_details["input"] + usage_details["output"]

    if not usage_details:
        return None, None

    cost_details: Optional[Dict[str, float]] = None
    if model_name and ("input" in usage_details or "output" in usage_details):
        try:
            from app.core.llm.pricing import calculate_token_cost

            if operation_type == "embedding":
                token_cost = calculate_token_cost(
                    model_name=model_name,
                    embedding_tokens=usage_details.get("input", 0),
                    embedding_model=model_name,
                    provider=provider,
                    task=task or "embedding",
                )
                emb_cost = float(getattr(token_cost, "embedding_cost_usd", 0.0) or 0.0)
                cost_details = {
                    "input": emb_cost,
                    "output": 0.0,
                    "total": float(token_cost.total_cost_usd),
                }
            else:
                token_cost = calculate_token_cost(
                    model_name=model_name,
                    input_tokens=usage_details.get("input", 0),
                    output_tokens=usage_details.get("output", 0),
                    provider=provider,
                    task=task or "general",
                )
                if getattr(token_cost, "pricing_status", None) == "known":
                    cost_details = {
                        "input": float(token_cost.input_cost_usd),
                        "output": float(token_cost.output_cost_usd),
                        "total": float(token_cost.total_cost_usd),
                    }
        except Exception:
            cost_details = None

    return usage_details, cost_details


def start_trace(
    *,
    name: str,
    module: str,
    tenant_id: str,
    user_id: str = "system",
    agent_id: str = "default",
    session_id: str = "default",
    conversation_id: Optional[str] = None,
    request_id: Optional[str] = None,
    input: Optional[Any] = None,
    metadata: Optional[Dict[str, Any]] = None,
    entry_point: Optional[str] = None,
    tags: Optional[Sequence[str]] = None,
    correlation: Optional[TraceCorrelationContext] = None,
    link_as_child: bool = False,
    enabled_override: Optional[bool] = None,
    omit_content: bool = False,
) -> TraceSession:
    """Create and return a fail-open TraceSession for any GSearchAI module or workflow."""
    cfg = get_langfuse_config()
    eff_entry = entry_point or module
    parent_trace_id = correlation.trace_id if correlation is not None else None
    parent_span_id = correlation.parent_span_id if correlation is not None else None

    if enabled_override is False or not cfg.is_active:
        return TraceSession(
            client=None,
            config=cfg,
            root_span=None,
            tenant_id=tenant_id,
            user_id=user_id,
            agent_id=agent_id,
            session_id=session_id,
            conversation_id=conversation_id,
            request_id=request_id,
            module=module,
            entry_point=eff_entry,
            trace_name=name,
            parent_trace_id=parent_trace_id,
            parent_span_id=parent_span_id,
            tags=tags,
            omit_content=omit_content,
        )

    client = get_langfuse_manager().get_client(config=cfg)
    if client is None:
        return TraceSession(
            client=None,
            config=cfg,
            root_span=None,
            tenant_id=tenant_id,
            user_id=user_id,
            agent_id=agent_id,
            session_id=session_id,
            conversation_id=conversation_id,
            request_id=request_id,
            module=module,
            entry_point=eff_entry,
            trace_name=name,
            parent_trace_id=parent_trace_id,
            parent_span_id=parent_span_id,
            tags=tags,
            omit_content=omit_content,
        )

    root_span = None
    try:
        base_tags = [module, f"entry:{eff_entry}"]
        if tags:
            for t in tags:
                if t and str(t) not in base_tags:
                    base_tags.append(str(t))

        trace_meta = sanitize_propagated_metadata(
            {
                "tenant_id": str(tenant_id),
                "user_id": str(user_id),
                "agent_id": str(agent_id or "default"),
                "session_id": str(session_id or "default"),
                "conversation_id": str(conversation_id) if conversation_id else None,
                "request_id": str(request_id) if request_id else None,
                "module": module,
                "service_name": cfg.service_name,
                "environment": cfg.environment,
                "release": cfg.release,
                "entry_point": eff_entry,
                "parent_trace_id": parent_trace_id,
                "parent_span_id": parent_span_id,
            }
        )
        root_input = (
            sanitize_io_value(input, cfg, kind="input", omit_content=omit_content)
            if input is not None
            else None
        )
        root_meta = {
            "tenant_id": str(tenant_id),
            "user_id": str(user_id),
            "agent_id": str(agent_id or "default"),
            "session_id": str(session_id or "default"),
            "conversation_id": str(conversation_id) if conversation_id else None,
            "request_id": str(request_id) if request_id else None,
            "module": module,
            "service_name": cfg.service_name,
            "environment": cfg.environment,
            "release": cfg.release,
            "entry_point": eff_entry,
            "parent_trace_id": parent_trace_id,
            "parent_span_id": parent_span_id,
            **(metadata or {}),
        }
        trace_context_arg = (
            correlation.to_langfuse_trace_context()
            if link_as_child and correlation is not None
            else None
        )
        with _propagate_context(
            otel_span=None,
            user_id=str(user_id)[:200],
            session_id=str(conversation_id or session_id)[:200],
            trace_metadata=trace_meta,
            version=cfg.release[:200] if cfg.release else None,
            tags=base_tags,
            environment=cfg.environment,
            trace_name=name,
        ):
            obs_kwargs: Dict[str, Any] = {
                "name": name,
                "as_type": "span",
                "input": root_input,
                "metadata": sanitize_value(root_meta, max_str_chars=250),
                "version": cfg.release,
            }
            if trace_context_arg is not None:
                obs_kwargs["trace_context"] = trace_context_arg
            root_span = client.start_observation(**obs_kwargs)
    except Exception as exc:
        logger.debug("[LANGFUSE] Failed to start root trace (%s): %s", name, sanitize_error(exc))
        root_span = None

    return TraceSession(
        client=client,
        config=cfg,
        root_span=root_span,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        conversation_id=conversation_id,
        request_id=request_id,
        module=module,
        entry_point=eff_entry,
        trace_name=name,
        parent_trace_id=parent_trace_id,
        parent_span_id=parent_span_id,
        tags=tags,
        omit_content=omit_content,
    )


@contextmanager
def trace_scope(session: Optional[TraceSession]) -> Iterator[Optional[TraceSession]]:
    """Bind a TraceSession into ContextVar scope cleanly."""
    prev_session = _active_trace_session.get()
    token = set_active_trace(session)
    span_token = None
    gen_token = None
    if prev_session is not session:
        span_token = _active_span_handle.set(None)
        gen_token = _active_generation_handle.set(None)
    try:
        yield session
    finally:
        if gen_token is not None:
            try:
                _active_generation_handle.reset(gen_token)
            except ValueError:
                pass
        if span_token is not None:
            try:
                _active_span_handle.reset(span_token)
            except ValueError:
                pass
        reset_active_trace(token)


def build_usage_with_cost_for_gateway(
    usage: Optional[Any],
    *,
    model_name: Optional[str],
    operation_type: str = "generation",
    provider: Optional[str] = None,
    task: Optional[str] = None,
) -> tuple[Optional[Dict[str, int]], Optional[Dict[str, float]]]:
    """Convert gateway `UsageMetadata` object or dict to Langfuse usage/cost dicts."""
    if usage is None:
        return None, None
    if isinstance(usage, dict):
        usage_dict = usage
    else:
        usage_dict = {
            "prompt_tokens": getattr(usage, "prompt_tokens", 0),
            "completion_tokens": getattr(usage, "completion_tokens", 0),
            "total_tokens": getattr(usage, "total_tokens", 0),
        }
    return build_usage_and_cost_details(
        usage_dict,
        model_name=model_name,
        operation_type=operation_type,
        provider=provider,
        task=task,
    )


__all__ = [
    "BatchUsageAccumulator",
    "INLINE_LLM_ERROR_PREFIXES",
    "InstantPDFSpanHandle",
    "SpanHandle",
    "TraceCorrelationContext",
    "TraceSession",
    "build_usage_and_cost_details",
    "build_usage_with_cost_for_gateway",
    "detect_inline_llm_error",
    "extract_traceparent",
    "get_active_generation",
    "get_active_span",
    "get_active_trace",
    "get_current_trace_correlation",
    "inject_traceparent",
    "reset_active_trace",
    "set_active_trace",
    "start_trace",
    "trace_scope",
]
