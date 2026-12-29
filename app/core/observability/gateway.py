"""Fail-open Langfuse instrumentation hooks for UniversalAIGatewayClient."""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from .config import LangfuseConfig, get_langfuse_config
from .sanitization import (
    sanitize_error,
    sanitize_text_for_trace,
    summarize_egress_summary,
    summarize_gateway_request,
)
from .tracing import (
    SpanHandle,
    TraceSession,
    build_usage_with_cost_for_gateway,
    get_active_generation,
    get_active_span,
    get_active_trace,
    start_trace,
)

logger = logging.getLogger(__name__)

_GENERATION_OPS = frozenset(
    {
        "text_generation",
        "text_generation_with_usage",
        "stream_generation",
        "vision_ocr",
    }
)


def _observation_type_for_operation(operation: str) -> str:
    if operation in _GENERATION_OPS:
        return "generation"
    if operation == "embedding":
        return "embedding"
    return "span"


def _pricing_op_type(operation: str) -> str:
    if operation == "embedding":
        return "embedding"
    return "generation"


def _extract_model_parameters(target: Any, operation: str) -> Optional[Dict[str, Any]]:
    opts = getattr(target, "options", None)
    if opts is None:
        return None
    params: Dict[str, Any] = {}
    if operation in _GENERATION_OPS:
        if getattr(opts, "temperature", None) is not None:
            params["temperature"] = opts.temperature
        if getattr(opts, "max_tokens", None) is not None:
            params["max_tokens"] = opts.max_tokens
        if getattr(opts, "enable_thinking", None) is not None:
            params["enable_thinking"] = bool(opts.enable_thinking)
        if getattr(opts, "fallback_models", None):
            params["fallback_models"] = list(opts.fallback_models)
        params["max_retries"] = int(getattr(target, "max_retries", 0) or 0)
    else:
        params["max_retries"] = int(getattr(target, "max_retries", 0) or 0)
    return params or None


class GatewayObservationScope:
    """Manages one gateway invocation observation without duplicate spans or error leakage."""

    def __init__(
        self,
        *,
        config: LangfuseConfig,
        operation: str,
        requested_model_id: str,
        provider_id: str,
        purpose: str,
        source_module: str,
        trace_session: Optional[TraceSession] = None,
        span: Optional[SpanHandle] = None,
        owns_trace: bool = False,
        owns_span: bool = False,
        omit_content: bool = False,
        egress_dict: Optional[Dict[str, Any]] = None,
        batch_accumulator: Optional[Any] = None,
    ) -> None:
        self.config = config
        self.operation = operation
        self.requested_model_id = requested_model_id
        self.provider_id = provider_id
        self.purpose = purpose
        self.source_module = source_module
        self._trace = trace_session
        self._span = span
        self._owns_trace = owns_trace
        self._owns_span = owns_span
        self._omit_content = omit_content
        self._egress_dict = egress_dict
        self._batch_accumulator = batch_accumulator
        self._succeeded = False
        self._failed = False
        self._cancelled = False
        self._last_error: Optional[str] = None
        self._closed = False

    def mark_first_token(self) -> None:
        if self._span is None:
            return
        try:
            self._span.mark_first_token()
        except Exception:
            pass

    def record_success(
        self,
        *,
        metadata: Optional[Any],
        usage: Optional[Any] = None,
        output_summary: Optional[Any] = None,
        finish_reason: Optional[str] = None,
        latency_ms: Optional[float] = None,
        stream_text_preview: Optional[str] = None,
    ) -> None:
        self._succeeded = True
        if self._span is None and self._batch_accumulator is None:
            return
        try:
            resolved_model = getattr(metadata, "model_id", None) or self.requested_model_id
            requested_model = getattr(metadata, "requested_model_id", None) or self.requested_model_id
            resolved_provider = getattr(metadata, "provider_id", None) or self.provider_id
            fallback_used = bool(getattr(metadata, "fallback_used", False))
            if not fallback_used and resolved_model and self.requested_model_id and resolved_model != self.requested_model_id:
                fallback_used = True
            attempts = int(getattr(metadata, "attempts", 1) or 1)
            retry_count = int(getattr(metadata, "retry_count", max(0, attempts - 1)) or 0)
            fallback_chain = tuple(getattr(metadata, "fallback_chain", ()) or ())
            resolved_fr = finish_reason or getattr(metadata, "finish_reason", None)
            resolved_latency = latency_ms if latency_ms is not None else getattr(metadata, "latency_ms", None)

            usage_details, cost_details = build_usage_with_cost_for_gateway(
                usage,
                model_name=resolved_model,
                operation_type=_pricing_op_type(self.operation),
                provider=resolved_provider,
                task=self.purpose,
            )

            if self._trace is not None:
                self._trace.accumulator.record(
                    usage_details=usage_details,
                    cost_details=cost_details,
                    model_id=resolved_model,
                    retry_count=retry_count,
                    fallback_used=fallback_used,
                    error=False,
                )
            if self._batch_accumulator is not None:
                self._batch_accumulator.record(
                    usage_details=usage_details,
                    cost_details=cost_details,
                    model_id=resolved_model,
                    retry_count=retry_count,
                    fallback_used=fallback_used,
                    error=False,
                )

            if self._span is not None:
                # Enrich active span (both caller-owned generation spans and gateway-owned spans).
                self._span.enrich_gateway_metadata(
                    provider_id=resolved_provider,
                    requested_model_id=requested_model,
                    resolved_model_id=resolved_model,
                    fallback_used=fallback_used,
                    fallback_chain=fallback_chain,
                    attempts=attempts,
                    retry_count=retry_count,
                    finish_reason=resolved_fr,
                    gateway_latency_ms=resolved_latency,
                    egress_summary=self._egress_dict,
                    usage_details=usage_details,
                    cost_details=cost_details,
                )

                if self._owns_span:
                    final_output = output_summary
                    if stream_text_preview is not None and not self._omit_content and not self.config.redact_content:
                        base_out = dict(output_summary or {}) if isinstance(output_summary, dict) else {}
                        base_out["output_preview"] = sanitize_text_for_trace(
                            stream_text_preview, self.config, kind="output"
                        )
                        final_output = base_out
                    if final_output is not None:
                        self._span.update(output=final_output)

            if self._owns_trace and self._trace is not None:
                trace_meta: Dict[str, Any] = {
                    "provider_id": resolved_provider,
                    "requested_model_id": requested_model,
                    "resolved_model_id": resolved_model,
                    "fallback_used": fallback_used,
                    "attempts": attempts,
                    "retry_count": retry_count,
                }
                if self._egress_dict is not None:
                    trace_meta["egress"] = self._egress_dict
                self._trace.finish(status="success", output=output_summary, metadata=trace_meta)
        except Exception as exc:
            logger.debug("[LANGFUSE_GATEWAY] record_success ignored: %s", sanitize_error(exc))

    def record_error(self, error: Any, *, cancelled: bool = False) -> None:
        self._failed = not cancelled
        self._cancelled = cancelled
        self._last_error = sanitize_error(error)
        try:
            if self._trace is not None:
                self._trace.accumulator.record(
                    model_id=self.requested_model_id,
                    error=not cancelled,
                )
            if self._batch_accumulator is not None:
                self._batch_accumulator.record(
                    model_id=self.requested_model_id,
                    error=not cancelled,
                )
            if self._span is not None:
                meta = {
                    "provider_id": self.provider_id,
                    "requested_model_id": self.requested_model_id,
                    "operation": self.operation,
                    "cancelled": bool(cancelled),
                }
                if cancelled:
                    self._span.update(
                        level="WARNING",
                        status_message=self._last_error or "CancelledError",
                        metadata={"status": "cancelled", **meta},
                    )
                else:
                    self._span.set_error(error, metadata=meta)
            if self._owns_trace and self._trace is not None:
                if cancelled:
                    self._trace.finish(status="cancelled", metadata={"cancelled": True})
                else:
                    self._trace.finish(error=error)
        except Exception as exc:
            logger.debug("[LANGFUSE_GATEWAY] record_error ignored: %s", sanitize_error(exc))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._owns_span and self._span is not None:
                self._span.end()
            if self._owns_trace and self._trace is not None and not self._trace.closed:
                if self._cancelled:
                    self._trace.finish(status="cancelled", metadata={"cancelled": True})
                elif self._failed:
                    self._trace.finish(error=self._last_error or "Gateway invocation failed")
                else:
                    self._trace.finish(status="success")
        except Exception as exc:
            logger.debug("[LANGFUSE_GATEWAY] close ignored: %s", sanitize_error(exc))


def start_gateway_observation(
    *,
    operation: str,
    context: Any,
    target: Any,
    request: Any,
    egress: Optional[Any] = None,
) -> GatewayObservationScope:
    """Create or attach to a Langfuse observation for an outbound UniversalAIGatewayClient call.

    - Reuses active caller `generation` span in place (no duplicate generation observations).
    - Emits child `generation`/`embedding`/`span` observation when inside an active workflow trace.
    - Creates a compact standalone trace with content omitted when called unparented.
    """
    cfg = get_langfuse_config()
    model_id = str(getattr(target, "model_id", "") or "unknown")
    provider_id = str(getattr(target, "provider_id", "") or "unknown")
    purpose = str(getattr(context, "purpose", "") or operation)
    source_module = str(getattr(context, "source_module", "") or "gateway")
    egress_dict = summarize_egress_summary(egress)

    noop = GatewayObservationScope(
        config=cfg,
        operation=operation,
        requested_model_id=model_id,
        provider_id=provider_id,
        purpose=purpose,
        source_module=source_module,
        egress_dict=egress_dict,
    )
    if not cfg.is_active:
        return noop

    try:
        active_trace = get_active_trace()
        active_gen = get_active_generation()

        # Case 1: Active caller-managed generation span already open (e.g. qa_engine / generation_node).
        if active_gen is not None and operation in _GENERATION_OPS:
            if egress_dict is not None:
                active_gen.enrich_gateway_metadata(
                    provider_id=provider_id,
                    requested_model_id=model_id,
                    egress_summary=egress_dict,
                )
            eff_omit_gen = bool(
                (active_trace.omit_content if active_trace else False)
                or getattr(active_gen, "_omit_content", False)
            )
            return GatewayObservationScope(
                config=cfg,
                operation=operation,
                requested_model_id=model_id,
                provider_id=provider_id,
                purpose=purpose,
                source_module=source_module,
                trace_session=active_trace,
                span=active_gen,
                owns_trace=False,
                owns_span=False,
                omit_content=eff_omit_gen,
                egress_dict=egress_dict,
            )

        as_type = _observation_type_for_operation(operation)
        model_params = _extract_model_parameters(target, operation)
        meta: Dict[str, Any] = {
            "provider_id": provider_id,
            "requested_model_id": model_id,
            "operation": operation,
            "source_module": source_module,
            "purpose": purpose,
        }
        if egress_dict is not None:
            meta["egress"] = egress_dict

        # Case 2a: Explicit suppressed trace scope (e.g., Embed with LANGFUSE_TRACE_EMBED=false).
        if active_trace is not None and active_trace.is_noop and not active_trace.closed:
            return noop

        # Case 2b: Active workflow trace exists (without an active generation span covering this call).
        if active_trace is not None and not active_trace.closed and not active_trace.is_noop:
            active_sp = get_active_span()
            agg_acc = (
                getattr(active_sp, "_aggregate_accumulator", None)
                if active_sp is not None and active_sp._session is active_trace
                else None
            )
            if agg_acc is not None and not cfg.trace_ingestion_chunks:
                return GatewayObservationScope(
                    config=cfg,
                    operation=operation,
                    requested_model_id=model_id,
                    provider_id=provider_id,
                    purpose=purpose,
                    source_module=source_module,
                    trace_session=active_trace,
                    span=None,
                    owns_trace=False,
                    owns_span=False,
                    omit_content=True,
                    egress_dict=egress_dict,
                    batch_accumulator=agg_acc,
                )
            eff_omit_sp = bool(
                active_trace.omit_content
                or (active_sp is not None and active_sp._session is active_trace and getattr(active_sp, "_omit_content", False))
            )
            req_summary = summarize_gateway_request(
                request,
                cfg,
                operation=operation,
                omit_content=eff_omit_sp,
            )
            child_span = active_trace.start_span(
                name=f"gateway_{operation}",
                as_type=as_type,
                model=model_id if as_type in ("generation", "embedding") else None,
                model_parameters=model_params if as_type == "generation" else None,
                input=req_summary,
                metadata=meta,
                omit_content=eff_omit_sp,
            )
            return GatewayObservationScope(
                config=cfg,
                operation=operation,
                requested_model_id=model_id,
                provider_id=provider_id,
                purpose=purpose,
                source_module=source_module,
                trace_session=active_trace,
                span=child_span,
                owns_trace=False,
                owns_span=True,
                omit_content=eff_omit_sp,
                egress_dict=egress_dict,
            )

        # Case 3: Unparented gateway call -> compact standalone trace omitting request/response content.
        if not cfg.trace_unparented_gateway_calls:
            return noop

        standalone_input = summarize_gateway_request(
            request,
            cfg,
            operation=operation,
            omit_content=True,
        )
        standalone_trace = start_trace(
            name=f"gateway_{operation}",
            module=source_module,
            tenant_id=str(getattr(context, "tenant_id", None) or "unknown"),
            user_id=str(getattr(context, "user_id", None) or "system"),
            agent_id=str(getattr(context, "agent_id", None) or "default"),
            session_id=str(getattr(context, "session_id", None) or "default"),
            request_id=str(getattr(context, "request_id", None) or ""),
            input=standalone_input,
            metadata=meta,
            entry_point=f"gateway:{purpose}",
            tags=["gateway", f"op:{operation}", f"provider:{provider_id}"],
            omit_content=True,
        )
        if standalone_trace.is_noop:
            return noop

        child_span = standalone_trace.start_span(
            name=f"gateway_{operation}_call",
            as_type=as_type,
            model=model_id if as_type in ("generation", "embedding") else None,
            model_parameters=model_params if as_type == "generation" else None,
            input=standalone_input,
            metadata=meta,
            omit_content=True,
        )
        return GatewayObservationScope(
            config=cfg,
            operation=operation,
            requested_model_id=model_id,
            provider_id=provider_id,
            purpose=purpose,
            source_module=source_module,
            trace_session=standalone_trace,
            span=child_span,
            owns_trace=True,
            owns_span=True,
            omit_content=True,
            egress_dict=egress_dict,
        )
    except Exception as exc:
        logger.debug("[LANGFUSE_GATEWAY] start_gateway_observation failed safely: %s", sanitize_error(exc))
        return noop


__all__ = [
    "GatewayObservationScope",
    "start_gateway_observation",
]
