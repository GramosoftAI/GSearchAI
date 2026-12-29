"""Backward-compatible sanitization shims delegating to `app.core.observability.sanitization`."""

from app.core.observability.sanitization import (
    make_langfuse_mask,
    sanitize_error,
    sanitize_io_value,
    sanitize_propagated_metadata,
    sanitize_text_for_trace,
    sanitize_value,
    scrub_secrets,
    summarize_candidates,
    summarize_citations,
    summarize_documents,
    summarize_sources,
    truncate_text,
)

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
    "summarize_sources",
    "truncate_text",
]
