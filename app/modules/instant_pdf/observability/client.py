"""Backward-compatible Langfuse client shims delegating to `app.core.observability.client`."""

from app.core.observability.client import (
    LangfuseClientManager as InstantPDFLangfuseClientManager,
    flush_langfuse_observability as flush_instant_pdf_observability,
    get_langfuse_manager as get_instant_pdf_langfuse_manager,
    shutdown_langfuse_observability as shutdown_instant_pdf_observability,
    validate_langfuse_startup as validate_instant_pdf_langfuse_startup,
)

__all__ = [
    "InstantPDFLangfuseClientManager",
    "flush_instant_pdf_observability",
    "get_instant_pdf_langfuse_manager",
    "shutdown_instant_pdf_observability",
    "validate_instant_pdf_langfuse_startup",
]
