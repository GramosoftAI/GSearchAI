"""Privacy sanitization, secret scrubbing, and bounded summary helpers for Langfuse traces."""

import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .config import InstantPDFLangfuseConfig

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
        "deepinfra_api_key",
        "gdocz_api_key",
        "langfuse_secret_key",
        "langfuse_public_key",
    }
)

_SENSITIVE_KEY_SUFFIXES = ("_api_key", "_secret", "_secret_key", "_password", "_token")

_SECRET_VALUE_PATTERNS = (
    re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
    re.compile(r"\b(?:sk-lf|pk-lf|sk-proj|sk|pk|AIza)[-_]?[A-Za-z0-9_\-]{8,}\b"),
    re.compile(
        r"\b(?:postgres(?:ql)?|mysql|redis|bolt|neo4j(?:\+s)?|mongodb(?:\+srv)?):\/\/[^:\s]+:[^@\s]+@",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?i)\b(password|passwd|secret|api_key|apikey|access_token|refresh_token|jwt)\s*[:=]\s*['\"]?[^\s'\",;}{]+",
    ),
)

_MAX_ITEMS = 20
_MAX_DICT_KEYS = 25


def _is_sensitive_key(key: str) -> bool:
    lowered = str(key).strip().lower()
    if lowered in _SENSITIVE_KEY_EXACT:
        return True
    if lowered.endswith("_configured") or lowered.endswith("_present"):
        return False
    return lowered.endswith(_SENSITIVE_KEY_SUFFIXES)


def scrub_secrets(text: str) -> str:
    """Scrub API keys, Bearer tokens, and DB credentials from a string."""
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


def sanitize_text_for_trace(
    text: Optional[str],
    config: InstantPDFLangfuseConfig,
    *,
    kind: str = "input",
) -> Optional[Any]:
    """Sanitize and bound user query or model output text before sending to Langfuse."""
    if text is None:
        return None
    raw = str(text)
    if config.redact_content:
        return {"redacted": True, "char_length": len(raw)}
    scrubbed = scrub_secrets(raw)
    if config.capture_full_text:
        return scrubbed
    limit = config.input_preview_chars if kind == "input" else config.output_preview_chars
    return truncate_text(scrubbed, limit)


def sanitize_error(exc_or_msg: Any) -> str:
    """Return a concise, secret-scrubbed error string without raw tracebacks."""
    if isinstance(exc_or_msg, BaseException):
        raw = f"{type(exc_or_msg).__name__}: {exc_or_msg}"
    else:
        raw = str(exc_or_msg or "")
    first_line = raw.splitlines()[0] if raw else "UnknownError"
    return truncate_text(scrub_secrets(first_line), 350)


def sanitize_value(value: Any, *, max_str_chars: int = 400, depth: int = 0) -> Any:
    """Recursively scrub sensitive keys, secrets, and oversized payloads."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return truncate_text(scrub_secrets(value), max_str_chars)
    if depth >= 4:
        return truncate_text(scrub_secrets(str(value)), max_str_chars)
    if isinstance(value, dict):
        result: Dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= _MAX_DICT_KEYS:
                result["_truncated_keys"] = len(value) - _MAX_DICT_KEYS
                break
            key_str = str(k)
            if _is_sensitive_key(key_str):
                result[key_str] = "[REDACTED]"
            else:
                result[key_str] = sanitize_value(v, max_str_chars=max_str_chars, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        sanitized = [
            sanitize_value(item, max_str_chars=max_str_chars, depth=depth + 1)
            for item in items[:_MAX_ITEMS]
        ]
        if len(items) > _MAX_ITEMS:
            sanitized.append(f"... [+{len(items) - _MAX_ITEMS} items]")
        return sanitized
    return truncate_text(scrub_secrets(str(value)), max_str_chars)


def sanitize_propagated_metadata(
    metadata: Dict[str, Any],
    *,
    max_value_chars: int = 180,
) -> Dict[str, str]:
    """Ensure trace propagated metadata conforms to Langfuse <=200 char JSON limits."""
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


def summarize_documents(docs: Sequence[Any]) -> List[Dict[str, Any]]:
    """Summarize PDF document metadata without raw text or file bytes."""
    summaries: List[Dict[str, Any]] = []
    for doc in list(docs)[:_MAX_ITEMS]:
        status_val = getattr(doc, "status", None)
        status_str = getattr(status_val, "value", str(status_val)) if status_val is not None else "unknown"
        summaries.append(
            {
                "doc_id": getattr(doc, "doc_id", None),
                "filename": truncate_text(scrub_secrets(str(getattr(doc, "filename", ""))), 120),
                "page_count": getattr(doc, "page_count", 0),
                "status": status_str,
                "chunk_count": len(getattr(doc, "chunks", ()) or ()),
                "table_count": getattr(doc, "table_count", 0),
                "has_embeddings": bool(getattr(doc, "has_embeddings", False)),
            }
        )
    return summaries


def summarize_candidates(candidates: Sequence[Tuple[Any, float]]) -> List[Dict[str, Any]]:
    """Summarize (EphemeralChunk, score) tuples without full chunk contents."""
    summaries: List[Dict[str, Any]] = []
    for chunk, score in list(candidates)[:_MAX_ITEMS]:
        content = getattr(chunk, "content", "") or ""
        summaries.append(
            {
                "chunk_id": getattr(chunk, "chunk_id", None),
                "doc_id": getattr(chunk, "doc_id", None),
                "filename": truncate_text(scrub_secrets(str(getattr(chunk, "filename", ""))), 100),
                "page": getattr(chunk, "page_number", None),
                "section": truncate_text(scrub_secrets(str(getattr(chunk, "section", "") or "")), 80)
                if getattr(chunk, "section", None)
                else None,
                "is_table": bool(getattr(chunk, "is_table", False)),
                "score": round(float(score), 6),
                "char_length": len(content),
            }
        )
    return summaries


def summarize_citations(citations: Sequence[Any]) -> List[Dict[str, Any]]:
    """Summarize EphemeralCitation objects with IDs, pages, scores, and lengths only."""
    summaries: List[Dict[str, Any]] = []
    for cit in list(citations)[:_MAX_ITEMS]:
        snippet = getattr(cit, "snippet", "") or ""
        summaries.append(
            {
                "chunk_id": getattr(cit, "chunk_id", None),
                "doc_id": getattr(cit, "doc_id", None),
                "filename": truncate_text(scrub_secrets(str(getattr(cit, "filename", ""))), 100),
                "page": getattr(cit, "page", None),
                "score": round(float(getattr(cit, "score", 0.0)), 4),
                "snippet_chars": len(snippet),
            }
        )
    return summaries


def summarize_sources(sources: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Summarize WS/adapter source dicts safely without full chunk text."""
    summaries: List[Dict[str, Any]] = []
    for src in list(sources)[:_MAX_ITEMS]:
        text = src.get("snippet") or src.get("content") or ""
        summaries.append(
            {
                "chunk_id": src.get("chunk_id"),
                "doc_id": src.get("doc_id") or src.get("kb_id"),
                "filename": truncate_text(scrub_secrets(str(src.get("filename") or src.get("source") or "")), 100),
                "page": src.get("page") or src.get("page_number"),
                "ephemeral": bool(src.get("ephemeral", False)),
                "score": src.get("score"),
                "char_length": len(str(text)),
            }
        )
    return summaries


def make_langfuse_mask(config: InstantPDFLangfuseConfig) -> Callable[..., Any]:
    """Create a fail-safe Langfuse SDK mask(data=...) callback."""

    def _mask(*, data: Any) -> Any:
        try:
            from app.modules.privacy_gateway.observability import sanitize_telemetry_payload

            max_chars = 8000 if config.capture_full_text else max(config.output_preview_chars, 800)
            masked = sanitize_value(data, max_str_chars=max_chars)
            return sanitize_telemetry_payload(masked, max_str_len=max_chars)
        except Exception:
            return "[MASK_ERROR]"

    return _mask
