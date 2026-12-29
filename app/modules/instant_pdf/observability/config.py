"""Backward-compatible configuration shims delegating to `app.core.observability.config`."""

from app.core.observability.config import (
    LangfuseConfig as InstantPDFLangfuseConfig,
    build_langfuse_config_from_env,
    get_langfuse_config as get_instant_pdf_langfuse_config,
    reset_langfuse_config_cache as reset_instant_pdf_langfuse_config_cache,
    validate_langfuse_startup as validate_instant_pdf_langfuse_startup,
)

__all__ = [
    "InstantPDFLangfuseConfig",
    "build_langfuse_config_from_env",
    "get_instant_pdf_langfuse_config",
    "reset_instant_pdf_langfuse_config_cache",
    "validate_instant_pdf_langfuse_startup",
]
