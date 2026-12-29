"""Centralized, fail-open Langfuse client lifecycle manager shared across the application."""

import asyncio
import logging
import threading
from typing import Any, Optional

from .config import (
    LangfuseConfig,
    get_langfuse_config,
    validate_langfuse_startup,
)
from .sanitization import make_langfuse_mask, sanitize_error

logger = logging.getLogger(__name__)


class LangfuseClientManager:
    """Manages a single isolated, fail-open Langfuse client and OTel TracerProvider per process."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._client: Optional[Any] = None
        self._custom_client: Optional[Any] = None
        self._span_exporter: Optional[Any] = None
        self._init_attempted: bool = False
        self._last_error: Optional[str] = None
        self._config_signature: Optional[tuple] = None

    def _signature(self, cfg: LangfuseConfig) -> tuple:
        return (
            cfg.enabled,
            cfg.public_key,
            cfg.secret_key,
            cfg.base_url,
            cfg.environment,
            cfg.release,
            cfg.sample_rate,
            cfg.timeout_seconds,
            cfg.flush_at,
            cfg.flush_interval,
            cfg.redact_content,
            cfg.capture_full_text,
            cfg.service_name,
        )

    def configure_for_testing(
        self,
        *,
        client: Optional[Any] = None,
        span_exporter: Optional[Any] = None,
    ) -> None:
        """Inject a mock Langfuse client or OTel SpanExporter for unit/integration tests."""
        with self._lock:
            self._custom_client = client
            self._span_exporter = span_exporter
            self._client = None
            self._init_attempted = False
            self._last_error = None
            self._config_signature = None

    def reset(self) -> None:
        """Reset cached client state and shut down any owned client."""
        with self._lock:
            owned = self._client
            pub_key = self._config_signature[1] if self._config_signature and len(self._config_signature) > 1 else None
            self._client = None
            self._custom_client = None
            self._span_exporter = None
            self._init_attempted = False
            self._last_error = None
            self._config_signature = None
        if owned is not None:
            try:
                owned.shutdown()
            except Exception as exc:
                logger.debug("[LANGFUSE] Reset shutdown ignored: %s", sanitize_error(exc))
            if pub_key:
                try:
                    from langfuse._client.resource_manager import LangfuseResourceManager

                    LangfuseResourceManager._instances.pop(pub_key, None)
                except Exception:
                    pass

    def get_client(self, *, config: Optional[LangfuseConfig] = None) -> Optional[Any]:
        """Return active Langfuse client or None when disabled/misconfigured/unavailable."""
        cfg = config or get_langfuse_config()
        if not cfg.is_active:
            return None

        with self._lock:
            if self._custom_client is not None:
                return self._custom_client

            sig = self._signature(cfg)
            if self._init_attempted and self._config_signature == sig:
                return self._client

            # Release any previous owned client cleanly when config signature changes (e.g. tests).
            previous = self._client
            prev_pub = (
                self._config_signature[1]
                if self._config_signature and len(self._config_signature) > 1
                else None
            )
            self._init_attempted = True
            self._config_signature = sig
            self._client = None

        if previous is not None:
            try:
                previous.shutdown()
            except Exception:
                pass
            if prev_pub:
                try:
                    from langfuse._client.resource_manager import LangfuseResourceManager

                    LangfuseResourceManager._instances.pop(prev_pub, None)
                except Exception:
                    pass

        with self._lock:
            # Guard against concurrent re-init or test override during unlock window.
            if self._custom_client is not None:
                return self._custom_client
            if self._config_signature != sig:
                return self._client

            try:
                from langfuse import Langfuse
                from langfuse._client.attributes import LangfuseOtelSpanAttributes
                from opentelemetry.sdk.resources import Resource
                from opentelemetry.sdk.trace import TracerProvider
                from opentelemetry.sdk.trace.sampling import TraceIdRatioBased

                res_attrs = {
                    LangfuseOtelSpanAttributes.ENVIRONMENT: cfg.environment,
                    LangfuseOtelSpanAttributes.RELEASE: cfg.release,
                    "service.name": cfg.service_name,
                }
                sampler = TraceIdRatioBased(cfg.sample_rate) if cfg.sample_rate < 1.0 else None
                isolated_provider = TracerProvider(
                    resource=Resource.create({k: v for k, v in res_attrs.items() if v is not None}),
                    sampler=sampler,
                )
                kwargs = {
                    "public_key": cfg.public_key,
                    "secret_key": cfg.secret_key,
                    "base_url": cfg.base_url,
                    "environment": cfg.environment,
                    "release": cfg.release,
                    "sample_rate": cfg.sample_rate,
                    "timeout": cfg.timeout_seconds,
                    "flush_at": cfg.flush_at,
                    "flush_interval": cfg.flush_interval,
                    "tracing_enabled": True,
                    "mask": make_langfuse_mask(cfg),
                    "tracer_provider": isolated_provider,
                }
                if self._span_exporter is not None:
                    kwargs["span_exporter"] = self._span_exporter
                self._client = Langfuse(**kwargs)
                self._last_error = None
            except Exception as exc:
                self._last_error = sanitize_error(exc)
                self._client = None
                logger.warning(
                    "[LANGFUSE] Failed to initialize client (continuing without tracing): %s",
                    self._last_error,
                )
            return self._client

    def is_active(self, *, config: Optional[LangfuseConfig] = None) -> bool:
        return self.get_client(config=config) is not None

    def flush(self) -> None:
        """Best-effort synchronous flush of pending telemetry batches."""
        with self._lock:
            client = self._custom_client or self._client
        if client is None:
            return
        try:
            if hasattr(client, "flush"):
                client.flush()
        except Exception as exc:
            logger.debug("[LANGFUSE] Flush failed safely: %s", sanitize_error(exc))

    def shutdown(self) -> None:
        """Best-effort synchronous shutdown + flush."""
        with self._lock:
            client = self._custom_client or self._client
            pub_key = self._config_signature[1] if self._config_signature and len(self._config_signature) > 1 else None
            self._client = None
            self._init_attempted = False
            self._config_signature = None
        if client is None:
            return
        try:
            if hasattr(client, "flush"):
                client.flush()
            if hasattr(client, "shutdown"):
                client.shutdown()
        except Exception as exc:
            logger.debug("[LANGFUSE] Shutdown failed safely: %s", sanitize_error(exc))
        finally:
            if pub_key:
                try:
                    from langfuse._client.resource_manager import LangfuseResourceManager

                    LangfuseResourceManager._instances.pop(pub_key, None)
                except Exception:
                    pass

    def status(self) -> dict:
        cfg = get_langfuse_config()
        data = cfg.safe_summary()
        data["client_initialized"] = self._client is not None or self._custom_client is not None
        data["last_error"] = self._last_error
        return data


InstantPDFLangfuseClientManager = LangfuseClientManager

_MANAGER: Optional[LangfuseClientManager] = None


def get_langfuse_manager() -> LangfuseClientManager:
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = LangfuseClientManager()
    return _MANAGER


async def flush_langfuse_observability() -> None:
    """Async wrapper for flushing Langfuse without blocking the event loop."""
    mgr = get_langfuse_manager()
    try:
        await asyncio.to_thread(mgr.flush)
    except Exception as exc:
        logger.debug("[LANGFUSE] Async flush warning: %s", sanitize_error(exc))


async def shutdown_langfuse_observability() -> None:
    """Async wrapper for shutting down Langfuse safely on app/worker shutdown."""
    mgr = get_langfuse_manager()
    try:
        await asyncio.to_thread(mgr.shutdown)
    except Exception as exc:
        logger.debug("[LANGFUSE] Async shutdown warning: %s", sanitize_error(exc))


__all__ = [
    "InstantPDFLangfuseClientManager",
    "LangfuseClientManager",
    "flush_langfuse_observability",
    "get_langfuse_manager",
    "shutdown_langfuse_observability",
    "validate_langfuse_startup",
]
