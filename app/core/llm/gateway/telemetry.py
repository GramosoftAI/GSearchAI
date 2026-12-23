"""Strict allowlist structured telemetry logging for the Universal AI Provider Gateway.

Guarantees raw prompts, raw model outputs, PII, PHI, secrets, mappings,
encryption keys, and receipt signing keys can never be emitted to gateway logs.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, FrozenSet

logger = logging.getLogger("app.core.llm.gateway")

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")

_STR_FIELDS: FrozenSet[str] = frozenset(
    {
        "request_id",
        "tenant_id",
        "user_id",
        "session_id",
        "agent_id",
        "provider_id",
        "source_module",
        "purpose",
        "operation",
        "status",
        "outcome",
        "error_code",
        "error_type",
        "privacy_code",
        "policy_id",
        "provenance_status",
        "task_label",
        "finish_reason",
    }
)
_MODEL_FIELDS: FrozenSet[str] = frozenset({"model_id"})
_INT_FIELDS: FrozenSet[str] = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "status_code",
        "detection_count",
        "masked_count",
        "redacted_count",
        "chunk_count",
        "vector_count",
        "document_count",
        "message_count",
        "image_size_bytes",
    }
)
_FLOAT_FIELDS: FrozenSet[str] = frozenset({"latency_ms", "egress_latency_ms"})
_BOOL_FIELDS: FrozenSet[str] = frozenset(
    {
        "retryable",
        "has_secrets",
        "persistent_mapping_used",
        "stream_completed",
        "stream_cancelled",
        "production_ready",
        "fallback_used",
    }
)

ALLOWED_GATEWAY_LOG_FIELDS: FrozenSet[str] = (
    _STR_FIELDS | _MODEL_FIELDS | _INT_FIELDS | _FLOAT_FIELDS | _BOOL_FIELDS
)


def sanitize_log_fields(fields: Dict[str, Any]) -> Dict[str, Any]:
    """Filter structured log fields through a strict allowlist; drop disallowed values."""
    clean: Dict[str, Any] = {}
    for key, value in fields.items():
        if value is None or key not in ALLOWED_GATEWAY_LOG_FIELDS:
            continue
        if key in _BOOL_FIELDS:
            if isinstance(value, bool):
                clean[key] = value
        elif key in _INT_FIELDS:
            if not isinstance(value, bool) and isinstance(value, int) and value >= 0:
                clean[key] = value
        elif key in _FLOAT_FIELDS:
            if not isinstance(value, bool) and isinstance(value, (int, float)) and value >= 0:
                clean[key] = round(float(value), 3)
        elif key in _MODEL_FIELDS:
            if isinstance(value, str) and _SAFE_MODEL_RE.fullmatch(value):
                clean[key] = value
        elif key in _STR_FIELDS:
            if isinstance(value, str) and _SAFE_TOKEN_RE.fullmatch(value):
                clean[key] = value
    return clean


def log_gateway_event(
    event: str,
    *,
    level: int = logging.INFO,
    target_logger: logging.Logger = logger,
    **fields: Any,
) -> Dict[str, Any]:
    """Emit a single-line JSON structured log containing only allowlisted safe metadata."""
    safe_event = event if _SAFE_TOKEN_RE.fullmatch(event) else "gateway_event"
    payload = {"event": safe_event, **sanitize_log_fields(fields)}
    target_logger.log(level, "%s", json.dumps(payload, sort_keys=True, separators=(",", ":")))
    return payload
