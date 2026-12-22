"""End-to-end async/streaming trace and span helpers for Instant PDF observability."""

from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import datetime, timezone
import logging
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence

from .client import get_instant_pdf_langfuse_manager
from .config import InstantPDFLangfuseConfig, get_instant_pdf_langfuse_config
from .sanitization import (
    sanitize_error,
    sanitize_propagated_metadata,
    sanitize_text_for_trace,
    sanitize_value,
)

logger = logging.getLogger(__name__)

INLINE_LLM_ERROR_PREFIXES = (
    "Error: All answer generation models",
    " [Error: Stream timed out]",
    " [Error: Stream interrupted",
)

_active_trace_session: ContextVar[Optional["InstantPDFTraceSession"]] = ContextVar(
    "instant_pdf_langfuse_trace", default=None
)


def get_active_instant_pdf_trace() -> Optional["InstantPDFTraceSession"]:
    """Return active trace session for the current async task, if any."""
    return _active_trace_session.get()


def set_active_instant_pdf_trace(session: Optional["InstantPDFTraceSession"]) -> Token:
    """Bind an InstantPDFTraceSession into the current context."""
    return _active_trace_session.set(session)


def reset_active_instant_pdf_trace(token: Token) -> None:
    """Safely detach a trace session ContextVar token without raising."""
    try:
        _active_trace_session.reset(token)
    except Exception:
        pass


def detect_inline_llm_error(answer_text: str) -> Optional[str]:
    """Detect non-raising inline error markers emitted by DeepInfraLLMClient.stream_answer."""
    if not answer_text:
        return None
    for marker in INLINE_LLM_ERROR_PREFIXES:
        idx = answer_text.find(marker)
        if idx != -1:
            return answer_text[idx:].strip()
    return None


def _propagate_context(
    *,
    otel_span: Optional[Any],
    user_id: Optional[str],
    session_id: Optional[str],
    trace_metadata: Dict[str, str],
    version: Optional[str],
    tags: List[str],
    environment: Optional[str],
    trace_name: str = "instant_pdf_question",
):
    """Build combined OTel active-span + Langfuse attribute propagation context."""
    from contextlib import ExitStack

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


class InstantPDFSpanHandle:
    """Fail-open wrapper around a Langfuse span or generation observation."""

    def __init__(
        self,
        observation: Optional[Any],
        config: InstantPDFLangfuseConfig,
        *,
        name: str,
        as_type: str = "span",
        session: Optional["InstantPDFTraceSession"] = None,
    ) -> None:
        self._obs = observation
        self._config = config
        self.name = name
        self.as_type = as_type
        self._session = session
        self._started_at = time.perf_counter()
        self._first_token_at: Optional[datetime] = None
        self._ended = False
        self._has_error = False

    @property
    def is_noop(self) -> bool:
        return self._obs is None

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
                kwargs["input"] = sanitize_value(
                    input,
                    max_str_chars=8000 if self._config.capture_full_text else max(self._config.input_preview_chars, 500),
                )
            if output is not None:
                kwargs["output"] = sanitize_value(
                    output,
                    max_str_chars=8000 if self._config.capture_full_text else max(self._config.output_preview_chars, 600),
                )
            if metadata is not None:
                kwargs["metadata"] = sanitize_value(metadata, max_str_chars=400)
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
            logger.debug("[INSTANT_PDF_LANGFUSE] Span update ignored (%s): %s", self.name, sanitize_error(exc))

    def set_error(self, error: Any, *, metadata: Optional[Dict[str, Any]] = None) -> None:
        self._has_error = True
        msg = sanitize_error(error)
        merged_meta = dict(metadata or {})
        merged_meta["error"] = msg
        merged_meta["status"] = "error"
        self.update(level="ERROR", status_message=msg, metadata=merged_meta)

    def end(self) -> None:
        if self._ended:
            return
        self._ended = True
        if self._obs is None:
            return
        try:
            duration_ms = round((time.perf_counter() - self._started_at) * 1000.0, 2)
            self._obs.update(metadata={"duration_ms": duration_ms})
            self._obs.end()
        except Exception as exc:
            logger.debug("[INSTANT_PDF_LANGFUSE] Span end ignored (%s): %s", self.name, sanitize_error(exc))


class InstantPDFTraceSession:
    """Tracks one logical Instant PDF QA execution from question to final response."""

    def __init__(
        self,
        *,
        client: Optional[Any],
        config: InstantPDFLangfuseConfig,
        root_span: Optional[Any],
        tenant_id: str,
        user_id: str,
        agent_id: str,
        session_id: str,
        conversation_id: Optional[str] = None,
        entry_point: str = "instant_pdf",
    ) -> None:
        self._client = client
        self.config = config
        self._root = root_span
        self.tenant_id = str(tenant_id)
        self.user_id = str(user_id)
        self.agent_id = str(agent_id or "default")
        self.session_id = str(session_id)
        self.conversation_id = str(conversation_id) if conversation_id else None
        self.entry_point = entry_point
        self._started_at = time.perf_counter()
        self.closed = False
        self._recorded_error: Optional[str] = None
        self._trace_metadata = sanitize_propagated_metadata(
            {
                "tenant_id": self.tenant_id,
                "user_id": self.user_id,
                "agent_id": self.agent_id,
                "session_id": self.session_id,
                "conversation_id": self.conversation_id,
                "module": "instant_pdf",
                "environment": self.config.environment,
                "release": self.config.release,
                "entry_point": self.entry_point,
            }
        )
        self._tags = ["instant_pdf", f"entry:{self.entry_point}"]

    @property
    def is_noop(self) -> bool:
        return self._client is None or self._root is None

    @property
    def trace_id(self) -> Optional[str]:
        return getattr(self._root, "trace_id", None) if self._root is not None else None

    def _start_child_observation(
        self,
        *,
        name: str,
        as_type: str = "span",
        parent: Optional[InstantPDFSpanHandle] = None,
        input: Optional[Any] = None,
        output: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
        model: Optional[str] = None,
        model_parameters: Optional[Dict[str, Any]] = None,
    ) -> InstantPDFSpanHandle:
        if self.is_noop or self.closed:
            return InstantPDFSpanHandle(None, self.config, name=name, as_type=as_type, session=self)

        parent_obs = (
            parent._obs
            if parent is not None and parent._obs is not None and not parent._ended
            else self._root
        )
        if parent_obs is None:
            return InstantPDFSpanHandle(None, self.config, name=name, as_type=as_type, session=self)

        try:
            otel_span = getattr(parent_obs, "_otel_span", None)
            clean_input = (
                sanitize_value(
                    input,
                    max_str_chars=8000 if self.config.capture_full_text else max(self.config.input_preview_chars, 500),
                )
                if input is not None
                else None
            )
            clean_output = (
                sanitize_value(
                    output,
                    max_str_chars=8000 if self.config.capture_full_text else max(self.config.output_preview_chars, 600),
                )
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
                trace_name="instant_pdf_question",
            ):
                obs = parent_obs.start_observation(**kwargs)
            return InstantPDFSpanHandle(obs, self.config, name=name, as_type=as_type, session=self)
        except Exception as exc:
            logger.debug("[INSTANT_PDF_LANGFUSE] Child observation skipped (%s): %s", name, sanitize_error(exc))
            return InstantPDFSpanHandle(None, self.config, name=name, as_type=as_type, session=self)

    def start_span(
        self,
        name: str,
        *,
        as_type: str = "span",
        parent: Optional[InstantPDFSpanHandle] = None,
        input: Optional[Any] = None,
        output: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> InstantPDFSpanHandle:
        return self._start_child_observation(
            name=name,
            as_type=as_type,
            parent=parent,
            input=input,
            output=output,
            metadata=metadata,
        )

    def start_generation(
        self,
        name: str = "llm_answer_generation",
        *,
        parent: Optional[InstantPDFSpanHandle] = None,
        model: Optional[str] = None,
        model_parameters: Optional[Dict[str, Any]] = None,
        input: Optional[Any] = None,
        output: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> InstantPDFSpanHandle:
        return self._start_child_observation(
            name=name,
            as_type="generation",
            parent=parent,
            input=input,
            output=output,
            metadata=metadata,
            model=model,
            model_parameters=model_parameters,
        )

    @contextmanager
    def span(
        self,
        name: str,
        *,
        as_type: str = "span",
        parent: Optional[InstantPDFSpanHandle] = None,
        input: Optional[Any] = None,
        output: Optional[Any] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Iterator[InstantPDFSpanHandle]:
        """Synchronous context manager for bounded operation stages."""
        handle = self.start_span(
            name,
            as_type=as_type,
            parent=parent,
            input=input,
            output=output,
            metadata=metadata,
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
        """Close the parent instant_pdf_question trace exactly once."""
        if self.closed:
            return
        self.closed = True
        if self._root is None:
            return
        try:
            duration_ms = round((time.perf_counter() - self._started_at) * 1000.0, 2)
            update_kwargs: Dict[str, Any] = {
                "metadata": sanitize_value(
                    {
                        **(metadata or {}),
                        "status": "error" if error is not None else status,
                        "duration_ms": duration_ms,
                    },
                    max_str_chars=400,
                )
            }
            if output is not None:
                update_kwargs["output"] = sanitize_value(
                    output,
                    max_str_chars=8000 if self.config.capture_full_text else max(self.config.output_preview_chars, 600),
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
            logger.debug("[INSTANT_PDF_LANGFUSE] Trace finish ignored: %s", sanitize_error(exc))


def build_usage_and_cost_details(
    usage_data: Optional[Dict[str, Any]],
    *,
    model_name: Optional[str] = None,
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

            token_cost = calculate_token_cost(
                model_name=model_name,
                input_tokens=usage_details.get("input", 0),
                output_tokens=usage_details.get("output", 0),
                task="instant_pdf_qa",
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
) -> InstantPDFTraceSession:
    """Create and return an InstantPDFTraceSession; fail-open no-op when disabled or unavailable."""
    cfg = get_instant_pdf_langfuse_config()
    if enabled_override is False or not cfg.is_active:
        return InstantPDFTraceSession(
            client=None,
            config=cfg,
            root_span=None,
            tenant_id=tenant_id,
            user_id=user_id,
            agent_id=agent_id,
            session_id=session_id,
            conversation_id=conversation_id,
            entry_point=entry_point,
        )

    client = get_instant_pdf_langfuse_manager().get_client(config=cfg)
    if client is None:
        return InstantPDFTraceSession(
            client=None,
            config=cfg,
            root_span=None,
            tenant_id=tenant_id,
            user_id=user_id,
            agent_id=agent_id,
            session_id=session_id,
            conversation_id=conversation_id,
            entry_point=entry_point,
        )

    root_span = None
    try:
        trace_meta = sanitize_propagated_metadata(
            {
                "tenant_id": str(tenant_id),
                "user_id": str(user_id),
                "agent_id": str(agent_id or "default"),
                "session_id": str(session_id),
                "conversation_id": str(conversation_id) if conversation_id else None,
                "module": "instant_pdf",
                "environment": cfg.environment,
                "release": cfg.release,
                "entry_point": entry_point,
            }
        )
        root_input = {
            "query": sanitize_text_for_trace(query, cfg, kind="input"),
            "requested_doc_ids": list(requested_doc_ids or [])[:20],
        }
        root_meta = {
            "tenant_id": str(tenant_id),
            "user_id": str(user_id),
            "agent_id": str(agent_id or "default"),
            "session_id": str(session_id),
            "conversation_id": str(conversation_id) if conversation_id else None,
            "module": "instant_pdf",
            "environment": cfg.environment,
            "release": cfg.release,
            "entry_point": entry_point,
        }
        with _propagate_context(
            otel_span=None,
            user_id=str(user_id)[:200],
            session_id=str(conversation_id or session_id)[:200],
            trace_metadata=trace_meta,
            version=cfg.release[:200] if cfg.release else None,
            tags=["instant_pdf", f"entry:{entry_point}"],
            environment=cfg.environment,
            trace_name="instant_pdf_question",
        ):
            root_span = client.start_observation(
                name="instant_pdf_question",
                as_type="span",
                input=root_input,
                metadata=sanitize_value(root_meta, max_str_chars=250),
                version=cfg.release,
            )
    except Exception as exc:
        logger.debug("[INSTANT_PDF_LANGFUSE] Failed to start root trace: %s", sanitize_error(exc))
        root_span = None

    return InstantPDFTraceSession(
        client=client,
        config=cfg,
        root_span=root_span,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        conversation_id=conversation_id,
        entry_point=entry_point,
    )
