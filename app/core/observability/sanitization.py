"""Centralized privacy sanitization, secret scrubbing, content redaction, and bounded summary helpers."""

import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .config import LangfuseConfig

_SENSITIVE_KEY_EXACT = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "secret_key",
        "public_key",
        "password",
        "passwd",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "jwt",
        "authorization",
        "auth_header",
        "cookie",
        "set-cookie",
        "credential",
        "credentials",
        "private_key",
        "dsn",
        "database_url",
        "connection_string",
        "connection_params",
        "deepinfra_api_key",
        "gdocz_api_key",
        "langfuse_secret_key",
        "langfuse_public_key",
        "client_secret",
        "bot_access_token",
        "bot_token",
        "signing_secret",
        "encryption_key",
        "master_key",
        "kek",
        "x-api-key",
        "x_api_key",
        "session_token",
        "db_password",
        "pgpassword",
    }
)

_SENSITIVE_KEY_SUFFIXES = (
    "_api_key",
    "_secret",
    "_secret_key",
    "_password",
    "_passwd",
    "_token",
    "_private_key",
    "_dsn",
    "_connection_string",
)

_SECRET_VALUE_PATTERNS = (
    re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
    re.compile(r"\b(?:sk-lf|pk-lf|sk-proj|sk|pk|AIza|ghp|gho|ghu|xoxb|xoxp)[-_]?[A-Za-z0-9_\-]{8,}\b"),
    re.compile(
        r"\b(?:postgres(?:ql)?|mysql|redis|bolt|neo4j(?:\+s)?|mongodb(?:\+srv)?):\/\/[^:\s]+:[^@\s]+@",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?i)\b(password|passwd|secret|api_key|apikey|access_token|refresh_token|jwt)\s*[:=]\s*['\"]?[^\s'\",;}{]+",
    ),
)

# Operational non-content keys preserved during redact_content enforcement (still secret-scrubbed).
_SAFE_OPERATIONAL_KEYS = frozenset(
    {
        "status",
        "outcome",
        "operation",
        "module",
        "source_module",
        "purpose",
        "entry_point",
        "channel",
        "provider",
        "provider_id",
        "model",
        "model_id",
        "requested_model_id",
        "resolved_model_id",
        "fallback_from_model",
        "fallback_chain",
        "finish_reason",
        "fallback",
        "reason",
        "stage",
        "phase",
        "kind",
        "role",
        "roles",
        "source",
        "environment",
        "release",
        "service_name",
        "request_id",
        "tenant_id",
        "user_id",
        "session_id",
        "agent_id",
        "doc_id",
        "parent_trace_id",
        "parent_span_id",
        "trace_id",
        "error_code",
        "error_type",
        "upstream_error_type",
        "provenance_status",
        "method",
        "mime_type",
    }
)

_MAX_ITEMS = 20
_MAX_DICT_KEYS = 30


def _is_sensitive_key(key: str) -> bool:
    lowered = str(key).strip().lower()
    if lowered in _SENSITIVE_KEY_EXACT:
        return True
    if lowered.endswith("_configured") or lowered.endswith("_present"):
        return False
    return lowered.endswith(_SENSITIVE_KEY_SUFFIXES)


def scrub_secrets(text: str) -> str:
    """Scrub API keys, Bearer tokens, DB credentials, and Privacy Gateway PII/secrets from text."""
    cleaned = text
    for pattern in _SECRET_VALUE_PATTERNS:
        if pattern.pattern.startswith("(?i)\\b(password"):
            cleaned = pattern.sub(lambda m: f"{m.group(1)}=[REDACTED]", cleaned)
        elif "://" in pattern.pattern:
            cleaned = pattern.sub("[REDACTED_DSN]@", cleaned)
        else:
            cleaned = pattern.sub("[REDACTED]", cleaned)
    try:
        from app.modules.privacy_gateway.observability import sanitize_telemetry_text

        cleaned = sanitize_telemetry_text(cleaned, scrub_secrets=True, scrub_pii=True)
    except Exception:
        pass
    return cleaned


def truncate_text(text: str, max_chars: int) -> str:
    """Bound string length while preserving truncation length context."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    return f"{text[:max_chars]}... [+{omitted} chars]"


def _redacted_stub(text: str) -> Dict[str, Any]:
    return {"redacted": True, "char_length": len(text)}


def sanitize_text_for_trace(
    text: Optional[str],
    config: LangfuseConfig,
    *,
    kind: str = "input",
) -> Optional[Any]:
    """Sanitize and bound user query or model output text before sending to Langfuse."""
    if text is None:
        return None
    raw = str(text)
    if config.redact_content:
        return _redacted_stub(raw)
    scrubbed = scrub_secrets(raw)
    if config.capture_full_text:
        return scrubbed
    limit = config.input_preview_chars if kind == "input" else config.output_preview_chars
    return truncate_text(scrubbed, limit)


def sanitize_error(exc_or_msg: Any) -> str:
    """Return a concise, secret- and PII-scrubbed single-line error string without raw tracebacks."""
    if isinstance(exc_or_msg, BaseException):
        raw = f"{type(exc_or_msg).__name__}: {exc_or_msg}"
    else:
        raw = str(exc_or_msg or "")
    first_line = raw.splitlines()[0] if raw else "UnknownError"
    return truncate_text(scrub_secrets(first_line), 350)


def sanitize_value(
    value: Any,
    *,
    max_str_chars: int = 400,
    depth: int = 0,
    redact_content: bool = False,
    _key_hint: Optional[str] = None,
) -> Any:
    """Recursively scrub sensitive keys, secrets, PII, oversized payloads, and optional content redaction."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if redact_content:
            key_lower = (_key_hint or "").strip().lower()
            if key_lower not in _SAFE_OPERATIONAL_KEYS:
                return _redacted_stub(value)
        return truncate_text(scrub_secrets(value), max_str_chars)
    if depth >= 4:
        as_str = str(value)
        if redact_content and (_key_hint or "").strip().lower() not in _SAFE_OPERATIONAL_KEYS:
            return _redacted_stub(as_str)
        return truncate_text(scrub_secrets(as_str), max_str_chars)
    if isinstance(value, dict):
        result: Dict[str, Any] = {}
        # If this dict itself is already a redaction stub, preserve it cleanly.
        if redact_content and value.get("redacted") is True and set(value.keys()).issubset({"redacted", "char_length"}):
            return {"redacted": True, "char_length": int(value.get("char_length", 0))}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= _MAX_DICT_KEYS:
                result["_truncated_keys"] = len(value) - _MAX_DICT_KEYS
                break
            key_str = str(k)
            if _is_sensitive_key(key_str):
                result[key_str] = "[REDACTED]"
            else:
                result[key_str] = sanitize_value(
                    v,
                    max_str_chars=max_str_chars,
                    depth=depth + 1,
                    redact_content=redact_content,
                    _key_hint=key_str,
                )
        return result
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        sanitized = [
            sanitize_value(
                item,
                max_str_chars=max_str_chars,
                depth=depth + 1,
                redact_content=redact_content,
                _key_hint=_key_hint,
            )
            for item in items[:_MAX_ITEMS]
        ]
        if len(items) > _MAX_ITEMS:
            sanitized.append(f"... [+{len(items) - _MAX_ITEMS} items]")
        return sanitized
    as_str = str(value)
    if redact_content and (_key_hint or "").strip().lower() not in _SAFE_OPERATIONAL_KEYS:
        return _redacted_stub(as_str)
    return truncate_text(scrub_secrets(as_str), max_str_chars)


def sanitize_io_value(
    value: Any,
    config: LangfuseConfig,
    *,
    kind: str = "input",
    omit_content: bool = False,
) -> Any:
    """Sanitize observation input/output payloads respecting redact_content and preview bounds."""
    if value is None:
        return None
    if omit_content or config.redact_content:
        return sanitize_value(
            value,
            max_str_chars=180,
            redact_content=True,
            _key_hint=None,
        )
    max_chars = (
        8000
        if config.capture_full_text
        else max(config.input_preview_chars if kind == "input" else config.output_preview_chars, 500 if kind == "input" else 600)
    )
    return sanitize_value(value, max_str_chars=max_chars, redact_content=False)


def sanitize_propagated_metadata(
    metadata: Dict[str, Any],
    *,
    max_value_chars: int = 180,
) -> Dict[str, str]:
    """Ensure trace propagated metadata conforms to Langfuse <=200 char attribute limits."""
    safe: Dict[str, str] = {}
    for k, v in metadata.items():
        if v is None:
            continue
        key_str = str(k)[:64]
        if _is_sensitive_key(key_str):
            continue
        clean = truncate_text(scrub_secrets(str(v)), max_value_chars)
        safe[key_str] = clean
    return safe


def summarize_documents(docs: Sequence[Any], *, redact_content: bool = False) -> List[Dict[str, Any]]:
    """Summarize PDF document metadata without raw text or file bytes."""
    summaries: List[Dict[str, Any]] = []
    for doc in list(docs)[:_MAX_ITEMS]:
        status_val = getattr(doc, "status", None)
        status_str = getattr(status_val, "value", str(status_val)) if status_val is not None else "unknown"
        raw_filename = str(getattr(doc, "filename", ""))
        summaries.append(
            {
                "doc_id": getattr(doc, "doc_id", None),
                "filename": _redacted_stub(raw_filename) if redact_content else truncate_text(scrub_secrets(raw_filename), 120),
                "page_count": getattr(doc, "page_count", 0),
                "status": status_str,
                "chunk_count": len(getattr(doc, "chunks", ()) or ()),
                "table_count": getattr(doc, "table_count", 0),
                "has_embeddings": bool(getattr(doc, "has_embeddings", False)),
            }
        )
    return summaries


def summarize_candidates(candidates: Sequence[Tuple[Any, float]], *, redact_content: bool = False) -> List[Dict[str, Any]]:
    """Summarize (Chunk, score) tuples without full chunk contents."""
    summaries: List[Dict[str, Any]] = []
    for chunk, score in list(candidates)[:_MAX_ITEMS]:
        content = getattr(chunk, "content", "") or getattr(chunk, "text", "") or ""
        raw_filename = str(getattr(chunk, "filename", "") or getattr(chunk, "source", "") or "")
        raw_section = getattr(chunk, "section", None)
        summaries.append(
            {
                "chunk_id": getattr(chunk, "chunk_id", None),
                "doc_id": getattr(chunk, "doc_id", None) or getattr(chunk, "kb_id", None),
                "filename": _redacted_stub(raw_filename) if redact_content else truncate_text(scrub_secrets(raw_filename), 100),
                "page": getattr(chunk, "page_number", None),
                "section": (
                    _redacted_stub(str(raw_section))
                    if (raw_section and redact_content)
                    else (truncate_text(scrub_secrets(str(raw_section)), 80) if raw_section else None)
                ),
                "is_table": bool(getattr(chunk, "is_table", False)),
                "score": round(float(score), 6),
                "char_length": len(content),
            }
        )
    return summaries


def summarize_citations(citations: Sequence[Any], *, redact_content: bool = False) -> List[Dict[str, Any]]:
    """Summarize citation objects with IDs, pages, scores, and lengths only."""
    summaries: List[Dict[str, Any]] = []
    for cit in list(citations)[:_MAX_ITEMS]:
        snippet = getattr(cit, "snippet", "") or ""
        raw_filename = str(getattr(cit, "filename", ""))
        summaries.append(
            {
                "chunk_id": getattr(cit, "chunk_id", None),
                "doc_id": getattr(cit, "doc_id", None),
                "filename": _redacted_stub(raw_filename) if redact_content else truncate_text(scrub_secrets(raw_filename), 100),
                "page": getattr(cit, "page", None),
                "score": round(float(getattr(cit, "score", 0.0)), 4),
                "snippet_chars": len(snippet),
            }
        )
    return summaries


def summarize_sources(sources: Sequence[Dict[str, Any]], *, redact_content: bool = False) -> List[Dict[str, Any]]:
    """Summarize WS/adapter source dicts safely without full chunk text."""
    summaries: List[Dict[str, Any]] = []
    for src in list(sources)[:_MAX_ITEMS]:
        text = src.get("snippet") or src.get("content") or ""
        raw_filename = str(src.get("filename") or src.get("source") or "")
        summaries.append(
            {
                "chunk_id": src.get("chunk_id"),
                "doc_id": src.get("doc_id") or src.get("kb_id"),
                "filename": _redacted_stub(raw_filename) if redact_content else truncate_text(scrub_secrets(raw_filename), 100),
                "page": src.get("page") or src.get("page_number"),
                "ephemeral": bool(src.get("ephemeral", False)),
                "score": src.get("score"),
                "char_length": len(str(text)),
            }
        )
    return summaries


def summarize_egress_summary(egress: Optional[Any]) -> Optional[Dict[str, Any]]:
    """Extract strictly allowlisted Privacy Gateway egress sanitization counts."""
    if egress is None:
        return None
    return {
        "detection_count": int(getattr(egress, "detection_count", 0) or 0),
        "masked_count": int(getattr(egress, "masked_count", 0) or 0),
        "redacted_count": int(getattr(egress, "redacted_count", 0) or 0),
        "has_secrets": bool(getattr(egress, "has_secrets", False)),
        "has_sensitive_data": bool(getattr(egress, "has_sensitive_data", False)),
        "persistent_mapping_used": bool(getattr(egress, "persistent_mapping_used", False)),
        "egress_latency_ms": round(float(getattr(egress, "egress_latency_ms", 0.0) or 0.0), 3),
    }


def summarize_gateway_request(
    request: Any,
    config: LangfuseConfig,
    *,
    operation: str,
    omit_content: bool = False,
) -> Dict[str, Any]:
    """Create bounded, privacy-safe summary for a UniversalAIGatewayClient request.

    Never captures raw PDF documents, image bytes, unmasked PII, or standalone unparented content.
    """
    summary: Dict[str, Any] = {"operation": operation}
    if operation in ("text_generation", "text_generation_with_usage", "stream_generation"):
        msgs = list(getattr(request, "messages", ()) or ())
        summary["message_count"] = len(msgs)
        summary["roles"] = [str(getattr(m, "role", "user")) for m in msgs[:10]]
        summary["total_input_chars"] = sum(len(str(getattr(m, "content", "") or "")) for m in msgs)
        if not omit_content and not config.redact_content and msgs:
            last_user = next(
                (str(getattr(m, "content", "") or "") for m in reversed(msgs) if getattr(m, "role", None) == "user"),
                str(getattr(msgs[-1], "content", "") or ""),
            )
            summary["input_preview"] = sanitize_text_for_trace(last_user, config, kind="input")
    elif operation == "embedding":
        texts = list(getattr(request, "texts", ()) or ())
        summary["text_count"] = len(texts)
        summary["total_chars"] = sum(len(str(t or "")) for t in texts)
        if getattr(request, "expected_dimension", None) is not None:
            summary["expected_dimension"] = int(request.expected_dimension)
    elif operation == "reranking":
        docs = list(getattr(request, "documents", ()) or ())
        query = str(getattr(request, "query", "") or "")
        summary["document_count"] = len(docs)
        summary["top_n"] = getattr(request, "top_n", None)
        summary["query_char_length"] = len(query)
        if not omit_content and not config.redact_content and query:
            summary["query_preview"] = sanitize_text_for_trace(query, config, kind="input")
    elif operation == "vision_ocr":
        img_bytes = getattr(request, "image_bytes", b"") or b""
        instruction = str(getattr(request, "instruction", "") or "")
        summary["mime_type"] = str(getattr(request, "mime_type", "image/png"))
        summary["image_size_bytes"] = len(img_bytes)
        summary["has_instruction"] = bool(instruction.strip())
    return summary


def summarize_gateway_response(
    response: Any,
    config: LangfuseConfig,
    *,
    operation: str,
    omit_content: bool = False,
) -> Dict[str, Any]:
    """Create bounded, privacy-safe summary for a UniversalAIGatewayClient response."""
    summary: Dict[str, Any] = {"operation": operation}
    if operation in ("text_generation", "text_generation_with_usage"):
        text = str(getattr(response, "content", "") or "")
        summary["output_char_length"] = len(text)
        if not omit_content and not config.redact_content:
            summary["output_preview"] = sanitize_text_for_trace(text, config, kind="output")
    elif operation == "embedding":
        vectors = getattr(response, "vectors", ()) or ()
        summary["vector_count"] = len(vectors)
        summary["dimension"] = getattr(response, "dimension", None)
    elif operation == "reranking":
        results = getattr(response, "results", ()) or ()
        summary["returned_count"] = len(results)
        summary["top_score"] = round(float(results[0].relevance_score), 6) if results else None
    elif operation == "vision_ocr":
        text = str(getattr(response, "extracted_text", "") or "")
        summary["output_char_length"] = len(text)
        if not omit_content and not config.redact_content:
            summary["output_preview"] = sanitize_text_for_trace(text, config, kind="output")
    return summary


def make_langfuse_mask(config: LangfuseConfig) -> Callable[..., Any]:
    """Create a fail-safe Langfuse SDK mask(data=...) callback enforced at the export boundary."""

    def _mask(*, data: Any) -> Any:
        try:
            from app.modules.privacy_gateway.observability import sanitize_telemetry_payload

            max_chars = 8000 if config.capture_full_text else max(config.output_preview_chars, 800)
            masked = sanitize_value(
                data,
                max_str_chars=max_chars,
                redact_content=bool(config.redact_content),
            )
            return sanitize_telemetry_payload(masked, max_str_len=max_chars)
        except Exception:
            return "[MASK_ERROR]"

    return _mask


__all__ = [
    "make_langfuse_mask",
    "sanitize_error",
    "sanitize_io_value",
    "sanitize_propagated_metadata",
    "sanitize_text_for_trace",
    "sanitize_value",
    "scrub_secrets",
    "summarize_candidates",
    "summarize_citations",
    "summarize_documents",
    "summarize_egress_summary",
    "summarize_gateway_request",
    "summarize_gateway_response",
    "summarize_sources",
    "truncate_text",
]
