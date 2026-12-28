"""Deep immutability helpers and canonical v2 effective-request digest (Stage 3.1).

Guarantees:
- Nested JSON structures (e.g. `ProviderRequestOptions.json_schema`) are defensively copied
  and recursively frozen (`MappingProxyType` + `tuple`) so caller-side or post-sanitization
  mutation cannot silently alter the effective provider request.
- Canonical SHA-256 request digests (`v: 2`) bind identity context, operation, target config,
  every effective option (`stop`, `task_label`, `json_schema`, `fallback_models`, etc.), and
  every sanitized operation-specific field.
"""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import math
from types import MappingProxyType
from typing import Any, Optional

MAX_JSON_DEPTH = 32
MAX_JSON_NODES = 4096
MAX_JSON_BYTES = 262_144


def _freeze_recursive(value: Any, *, depth: int, state: list[int]) -> Any:
    if depth > MAX_JSON_DEPTH:
        raise ValueError(f"JSON structure exceeds maximum nesting depth ({MAX_JSON_DEPTH}).")
    state[0] += 1
    if state[0] > MAX_JSON_NODES:
        raise ValueError(f"JSON structure exceeds maximum node count ({MAX_JSON_NODES}).")

    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite float values (NaN/Infinity) are not permitted.")
        return value
    if isinstance(value, Mapping):
        frozen_dict: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError("JSON object keys must be strings.")
            frozen_dict[str(k)] = _freeze_recursive(v, depth=depth + 1, state=state)
        return MappingProxyType(frozen_dict)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_recursive(item, depth=depth + 1, state=state) for item in value)
    raise ValueError(f"Unsupported non-JSON value type in schema/options: {type(value).__name__}.")


def freeze_json_value(value: Any) -> Any:
    """Validate, defensively copy, size-bound, and recursively freeze a JSON-like value."""
    state = [0]
    frozen = _freeze_recursive(value, depth=0, state=state)
    thawed = thaw_json_value(frozen)
    encoded = json.dumps(
        thawed,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    if len(encoded) > MAX_JSON_BYTES:
        raise ValueError(f"JSON structure exceeds maximum serialized size ({MAX_JSON_BYTES} bytes).")
    return frozen


def thaw_json_value(value: Any) -> Any:
    """Return a fresh mutable JSON-compatible deep copy of a frozen JSON structure."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite float values (NaN/Infinity) are not permitted.")
        return value
    if isinstance(value, Mapping):
        return {str(k): thaw_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_json_value(item) for item in value]
    raise ValueError(f"Unsupported non-JSON value type during thaw: {type(value).__name__}.")


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize a JSON-compatible object deterministically without NaN/Infinity."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_sha256_hex(obj: Any) -> str:
    """Compute canonical SHA-256 hex digest over a JSON-compatible structure."""
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def _serialize_target(target: Any) -> dict[str, Any]:
    opts = target.options
    json_schema_obj = thaw_json_value(opts.json_schema) if opts.json_schema is not None else None
    stop_obj = list(opts.stop) if opts.stop is not None else None
    return {
        "provider_id": target.provider_id,
        "model_id": target.model_id,
        "timeout_seconds": target.timeout_seconds,
        "max_retries": target.max_retries,
        "options": {
            "temperature": opts.temperature,
            "max_tokens": opts.max_tokens,
            "top_p": opts.top_p,
            "presence_penalty": opts.presence_penalty,
            "frequency_penalty": opts.frequency_penalty,
            "seed": opts.seed,
            "stop": stop_obj,
            "enable_thinking": opts.enable_thinking,
            "reasoning_effort": opts.reasoning_effort,
            "response_format_type": opts.response_format_type,
            "json_schema": json_schema_obj,
            "strip_think_tags": opts.strip_think_tags,
            "task_label": opts.task_label,
            "fallback_models": list(opts.fallback_models),
        },
    }


def build_effective_request_canonical_json(
    *,
    request_id: str,
    tenant_id: str,
    user_id: str,
    session_id: str,
    agent_id: str,
    source_module: str,
    purpose: str,
    operation: Any,
    target: Any,
    body: dict[str, Any],
) -> str:
    """Return canonical UTF-8 JSON for the complete effective provider request."""
    op_val = operation.value if hasattr(operation, "value") else str(operation)
    return canonical_json_bytes(
        {
            "v": 2,
            "request_id": request_id,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "session_id": session_id,
            "agent_id": agent_id,
            "source_module": source_module,
            "purpose": purpose,
            "operation": op_val,
            "target": _serialize_target(target),
            "body": body,
        }
    ).decode("utf-8")


def compute_effective_request_digest(
    *,
    request_id: str,
    tenant_id: str,
    user_id: str,
    session_id: str,
    agent_id: str,
    source_module: str,
    purpose: str,
    operation: Any,
    target: Any,
    body: dict[str, Any],
) -> str:
    """Compute the canonical v2 SHA-256 digest over the complete effective provider request."""
    canonical_str = build_effective_request_canonical_json(
        request_id=request_id,
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
        agent_id=agent_id,
        source_module=source_module,
        purpose=purpose,
        operation=operation,
        target=target,
        body=body,
    )
    return hashlib.sha256(canonical_str.encode("utf-8")).hexdigest()


def compute_payload_digest(payload: Any) -> str:
    """Recompute the canonical v2 SHA-256 digest directly from a live `Sanitized*Payload`."""
    op = payload.operation
    op_val = op.value if hasattr(op, "value") else str(op)

    if op_val in ("text_generation", "text_generation_with_usage", "stream_generation"):
        body: dict[str, Any] = {
            "messages": [
                {
                    "role": m.role,
                    "content": m.content,
                    "name": m.name,
                    "tool_call_id": m.tool_call_id,
                }
                for m in payload.messages
            ]
        }
    elif op_val == "embedding":
        body = {
            "texts": list(payload.texts),
            "is_query": payload.is_query,
            "expected_dimension": payload.expected_dimension,
            "max_text_length": payload.max_text_length,
        }
    elif op_val == "reranking":
        body = {
            "query": payload.query,
            "documents": list(payload.documents),
            "top_n": payload.top_n,
        }
    elif op_val == "vision_ocr":
        image_sha = hashlib.sha256(payload.image_bytes).hexdigest()
        body = {
            "instruction": payload.instruction,
            "mime_type": payload.mime_type,
            "image_sha256": image_sha,
            "image_size_bytes": len(payload.image_bytes),
            "image_authorization_id": payload.image_authorization_id,
        }
    else:
        raise ValueError(f"Unsupported operation for effective request digest: {op_val!r}")

    return compute_effective_request_digest(
        request_id=payload.request_id,
        tenant_id=payload.tenant_id,
        user_id=payload.user_id,
        session_id=payload.session_id,
        agent_id=payload.agent_id,
        source_module=payload.source_module,
        purpose=payload.purpose,
        operation=op,
        target=payload.target,
        body=body,
    )
