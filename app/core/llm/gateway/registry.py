"""Explicit registry of validated external AI provider adapters (Stage 3.1)."""

from __future__ import annotations

from typing import Dict, Tuple

from .adapter import ProviderAdapter
from .context import validate_provider_id
from .contracts import AIOperationType
from .exceptions import (
    ProviderConfigurationError,
    ProviderNotRegisteredError,
    ProviderOperationNotSupportedError,
)


class ProviderRegistry:
    """Thread-safe, explicit registration boundary for `ProviderAdapter` instances."""

    def __init__(self) -> None:
        self._adapters: Dict[str, ProviderAdapter] = {}

    def register(self, adapter: ProviderAdapter, *, replace: bool = False) -> None:
        if not isinstance(adapter, ProviderAdapter):
            raise ProviderConfigurationError("Registered object must implement ProviderAdapter.")
        pid = validate_provider_id(adapter.provider_id)
        if pid in self._adapters and not replace:
            raise ProviderConfigurationError(
                f"Provider adapter '{pid}' is already registered (set replace=True to override)."
            )
        self._adapters[pid] = adapter

    def registered_providers(self) -> Tuple[str, ...]:
        return tuple(sorted(self._adapters.keys()))

    def resolve(
        self,
        provider_id: str,
        operation: AIOperationType,
        *,
        request_id: str | None = None,
    ) -> ProviderAdapter:
        pid = validate_provider_id(provider_id, request_id=request_id, operation=operation.value)
        adapter = self._adapters.get(pid)
        if adapter is None:
            raise ProviderNotRegisteredError(
                pid,
                request_id=request_id,
                operation=operation.value,
            )
        if not adapter.supports(operation):
            raise ProviderOperationNotSupportedError(
                pid,
                operation.value,
                request_id=request_id,
            )
        return adapter
