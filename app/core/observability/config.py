"""Centralized configuration and safe startup validation for Langfuse observability."""

from dataclasses import dataclass, field
from functools import lru_cache
import logging
import os
import re
from typing import Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_DEFAULT_CLOUD_BASE_URL = "https://cloud.langfuse.com"
_VALID_ENV_RE = re.compile(r"^[a-z0-9_-]{1,40}$")


def _parse_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        return default


def _parse_float(name: str, default: float) -> Tuple[float, Optional[str]]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default, None
    try:
        return float(raw.strip()), None
    except ValueError:
        return default, f"Invalid numeric value for {name}: {raw!r}; using default {default}."


def _normalize_environment(raw_env: str) -> Tuple[str, Optional[str]]:
    cleaned = (raw_env or "development").strip().lower().replace(" ", "_")
    if not cleaned:
        cleaned = "development"
    if cleaned.startswith("langfuse") or not _VALID_ENV_RE.match(cleaned):
        return (
            "development",
            f"Invalid LANGFUSE_ENVIRONMENT={raw_env!r} (must be <=40 lowercase [a-z0-9_-] chars and not start with 'langfuse'); using 'development'.",
        )
    return cleaned, None


def _validate_base_url(raw_url: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if raw_url is None or not raw_url.strip():
        return _DEFAULT_CLOUD_BASE_URL, None

    candidate = raw_url.strip()
    if any(ch.isspace() for ch in candidate):
        return None, "LANGFUSE_BASE_URL must not contain whitespace."

    parsed = urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None, f"Invalid LANGFUSE_BASE_URL={candidate!r}; expected http(s)://host[:port]."
    if parsed.username or parsed.password:
        return None, "LANGFUSE_BASE_URL must not embed credentials in the URL."
    return candidate.rstrip("/"), None


@dataclass(frozen=True)
class LangfuseConfig:
    """Validated runtime configuration for application-wide Langfuse observability."""

    enabled: bool = False
    public_key: Optional[str] = None
    secret_key: Optional[str] = None
    base_url: Optional[str] = _DEFAULT_CLOUD_BASE_URL
    environment: str = "development"
    release: Optional[str] = None
    sample_rate: float = 1.0
    timeout_seconds: int = 5
    flush_at: int = 16
    flush_interval: float = 2.0
    redact_content: bool = False
    capture_full_text: bool = False
    input_preview_chars: int = 500
    output_preview_chars: int = 800
    trace_embed: bool = False
    trace_background_jobs: bool = True
    trace_ingestion_chunks: bool = False
    trace_unparented_gateway_calls: bool = True
    service_name: str = "gsearchai-backend"
    validation_errors: Tuple[str, ...] = field(default_factory=tuple)
    validation_warnings: Tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_valid(self) -> bool:
        return len(self.validation_errors) == 0

    @property
    def is_active(self) -> bool:
        return bool(self.enabled and self.is_valid)

    def safe_summary(self) -> dict:
        """Return diagnostic summary without exposing credentials."""
        return {
            "enabled": self.enabled,
            "active": self.is_active,
            "valid": self.is_valid,
            "base_url": self.base_url,
            "environment": self.environment,
            "release": self.release,
            "service_name": self.service_name,
            "public_key_configured": bool(self.public_key),
            "secret_key_configured": bool(self.secret_key),
            "redact_content": self.redact_content,
            "capture_full_text": self.capture_full_text,
            "trace_embed": self.trace_embed,
            "trace_background_jobs": self.trace_background_jobs,
            "trace_ingestion_chunks": self.trace_ingestion_chunks,
            "trace_unparented_gateway_calls": self.trace_unparented_gateway_calls,
            "validation_errors": list(self.validation_errors),
            "validation_warnings": list(self.validation_warnings),
        }


InstantPDFLangfuseConfig = LangfuseConfig


def build_langfuse_config_from_env(*, service_name: Optional[str] = None) -> LangfuseConfig:
    """Load and validate Langfuse configuration strictly without raising."""
    errors = []
    warnings = []

    enabled = _parse_bool("LANGFUSE_ENABLED", False)
    public_key = (os.getenv("LANGFUSE_PUBLIC_KEY") or "").strip() or None
    secret_key = (os.getenv("LANGFUSE_SECRET_KEY") or "").strip() or None
    raw_base_url = os.getenv("LANGFUSE_BASE_URL")
    if raw_base_url is None or not raw_base_url.strip():
        raw_base_url = os.getenv("LANGFUSE_HOST")

    raw_env = (
        os.getenv("LANGFUSE_ENVIRONMENT")
        or os.getenv("LANGFUSE_TRACING_ENVIRONMENT")
        or os.getenv("APP_ENV")
        or "development"
    )
    environment, env_warn = _normalize_environment(raw_env)
    if env_warn:
        warnings.append(env_warn)

    release = (os.getenv("LANGFUSE_RELEASE") or os.getenv("APP_VERSION") or "1.0.0").strip() or "1.0.0"

    sample_rate, sr_warn = _parse_float("LANGFUSE_SAMPLE_RATE", 1.0)
    if sr_warn:
        warnings.append(sr_warn)
    if not 0.0 <= sample_rate <= 1.0:
        errors.append(f"LANGFUSE_SAMPLE_RATE must be between 0.0 and 1.0 (got {sample_rate}).")

    timeout_seconds = _parse_int(
        "LANGFUSE_TIMEOUT_SECONDS",
        _parse_int("LANGFUSE_TIMEOUT", 5, minimum=1),
        minimum=1,
    )
    flush_at = _parse_int("LANGFUSE_FLUSH_AT", 16, minimum=1)
    flush_interval, fi_warn = _parse_float("LANGFUSE_FLUSH_INTERVAL", 2.0)
    if fi_warn:
        warnings.append(fi_warn)
    if flush_interval <= 0:
        flush_interval = 2.0

    redact_content = _parse_bool("LANGFUSE_REDACT_CONTENT", False)
    capture_full_text = _parse_bool("LANGFUSE_CAPTURE_FULL_TEXT", False)
    input_preview_chars = _parse_int("LANGFUSE_INPUT_PREVIEW_CHARS", 500, minimum=50)
    output_preview_chars = _parse_int("LANGFUSE_OUTPUT_PREVIEW_CHARS", 800, minimum=50)

    trace_embed = _parse_bool("LANGFUSE_TRACE_EMBED", False)
    trace_background_jobs = _parse_bool("LANGFUSE_TRACE_BACKGROUND_JOBS", True)
    trace_ingestion_chunks = _parse_bool("LANGFUSE_TRACE_INGESTION_CHUNKS", False)
    trace_unparented_gateway_calls = _parse_bool("LANGFUSE_TRACE_UNPARENTED_GATEWAY", True)

    resolved_service_name = (
        (service_name or os.getenv("LANGFUSE_SERVICE_NAME") or "gsearchai-backend").strip()
        or "gsearchai-backend"
    )

    resolved_base_url, url_err = _validate_base_url(raw_base_url)

    if enabled:
        if not public_key:
            errors.append("LANGFUSE_PUBLIC_KEY is required when LANGFUSE_ENABLED=true.")
        if not secret_key:
            errors.append("LANGFUSE_SECRET_KEY is required when LANGFUSE_ENABLED=true.")
        if url_err:
            errors.append(url_err)
    elif url_err:
        warnings.append(url_err)
        resolved_base_url = None

    return LangfuseConfig(
        enabled=enabled,
        public_key=public_key,
        secret_key=secret_key,
        base_url=resolved_base_url,
        environment=environment,
        release=release,
        sample_rate=sample_rate,
        timeout_seconds=timeout_seconds,
        flush_at=flush_at,
        flush_interval=flush_interval,
        redact_content=redact_content,
        capture_full_text=capture_full_text,
        input_preview_chars=input_preview_chars,
        output_preview_chars=output_preview_chars,
        trace_embed=trace_embed,
        trace_background_jobs=trace_background_jobs,
        trace_ingestion_chunks=trace_ingestion_chunks,
        trace_unparented_gateway_calls=trace_unparented_gateway_calls,
        service_name=resolved_service_name,
        validation_errors=tuple(errors),
        validation_warnings=tuple(warnings),
    )


@lru_cache(maxsize=1)
def _cached_config() -> LangfuseConfig:
    return build_langfuse_config_from_env()


def get_langfuse_config(*, reload: bool = False) -> LangfuseConfig:
    """Return cached or freshly reloaded global Langfuse configuration."""
    if reload:
        _cached_config.cache_clear()
    return _cached_config()


def reset_langfuse_config_cache() -> None:
    """Clear cached Langfuse config (primarily for tests)."""
    _cached_config.cache_clear()


def validate_langfuse_startup(*, service_name: Optional[str] = None) -> LangfuseConfig:
    """Validate Langfuse configuration on app or worker startup without raising."""
    if service_name:
        _cached_config.cache_clear()
        cfg = build_langfuse_config_from_env(service_name=service_name)
    else:
        cfg = get_langfuse_config(reload=True)

    for warn in cfg.validation_warnings:
        logger.warning("[LANGFUSE] Config warning: %s", warn)
    if not cfg.enabled:
        logger.info("[LANGFUSE] Disabled by configuration (LANGFUSE_ENABLED=false).")
        return cfg
    if not cfg.is_valid:
        logger.warning(
            "[LANGFUSE] Disabled due to invalid configuration: %s",
            "; ".join(cfg.validation_errors),
        )
        return cfg
    logger.info(
        "[LANGFUSE] Enabled | service=%s | base_url=%s | environment=%s | redact_content=%s | trace_embed=%s",
        cfg.service_name,
        cfg.base_url,
        cfg.environment,
        cfg.redact_content,
        cfg.trace_embed,
    )
    return cfg


__all__ = [
    "InstantPDFLangfuseConfig",
    "LangfuseConfig",
    "build_langfuse_config_from_env",
    "get_langfuse_config",
    "reset_langfuse_config_cache",
    "validate_langfuse_startup",
]
