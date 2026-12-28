"""Explicit registry of validated external AI provider adapters (Stage 3.1).

SECURITY RULES:
- Public `resolve()` has been removed so ordinary application callers cannot pull raw
  adapters out of the registry to bypass `UniversalAIGatewayClient`.
- `_resolve_for_gateway()` requires the internal `_GATEWAY_DISPATCH_CAPABILITY` token
  (not exported from `app.core.llm.gateway.__init__`).
- Registered adapters are bound to a single gateway instance's egress verifier; attempting
  to swap adapters via `replace=True` after binding or bind to a second gateway fails closed.
- NOTE: Python underscore/capability conventions are defense-in-depth, NOT hard in-process
  isolation. See `docs/privacy_gateway/stage3_1_egress_contract.md` for residual limitations.
"""

from __future__ import annotations

from typing import Dict, Optional, Tuple

from .adapter import EgressVerifierFn, ProviderAdapter, ReceiptIssuerFn
from .context import validate_provider_id
from .contracts import AIOperationType
from .exceptions import (
    EgressEnforcementError,
    ProviderConfigurationError,
    ProviderNotRegisteredError,
    ProviderOperationNotSupportedError,
)


class _GatewayDispatchCapability:
    """Internal sentinel restricting adapter lookup to `UniversalAIGatewayClient`."""


_GATEWAY_DISPATCH_CAPABILITY = _GatewayDispatchCapability()


class ProviderRegistry:
    """Explicit registration boundary for `ProviderAdapter` instances (no public resolve)."""

    def __init__(self) -> None:
        self._adapters: Dict[str, ProviderAdapter] = {}
        self._egress_verifier: Optional[EgressVerifierFn] = None
        self._receipt_issuer: Optional[ReceiptIssuerFn] = None
        self._bound_gateway_instance_id: Optional[str] = None

    def register(self, adapter: ProviderAdapter, *, replace: bool = False) -> None:
        if not isinstance(adapter, ProviderAdapter):
            raise ProviderConfigurationError("Registered object must implement ProviderAdapter.")
        pid = validate_provider_id(adapter.provider_id)
        if pid in self._adapters:
            if self._bound_gateway_instance_id is not None:
                raise ProviderConfigurationError(
                    f"Cannot replace provider adapter '{pid}' after registry is bound to a gateway.",
                    provider_id=pid,
                )
            if not replace:
                raise ProviderConfigurationError(
                    f"Provider adapter '{pid}' is already registered (set replace=True to override).",
                    provider_id=pid,
                )
        if self._egress_verifier is not None and self._bound_gateway_instance_id is not None:
            adapter._bind_egress_verifier(
                self._egress_verifier,
                gateway_instance_id=self._bound_gateway_instance_id,
                receipt_issuer=self._receipt_issuer,
            )
        self._adapters[pid] = adapter

    def registered_providers(self) -> Tuple[str, ...]:
        return tuple(sorted(self._adapters.keys()))

    def _bind_to_gateway(
        self,
        verifier: EgressVerifierFn,
        *,
        gateway_instance_id: str,
        receipt_issuer: Optional[ReceiptIssuerFn] = None,
    ) -> None:
        if self._bound_gateway_instance_id is not None:
            if self._bound_gateway_instance_id != gateway_instance_id:
                raise ProviderConfigurationError(
                    "ProviderRegistry is already bound to a different UniversalAIGatewayClient instance."
                )
            return
        for adapter in self._adapters.values():
            adapter._bind_egress_verifier(
                verifier,
                gateway_instance_id=gateway_instance_id,
                receipt_issuer=receipt_issuer,
            )
        self._egress_verifier = verifier
        self._receipt_issuer = receipt_issuer
        self._bound_gateway_instance_id = gateway_instance_id

    def _resolve_for_gateway(
        self,
        provider_id: str,
        operation: AIOperationType,
        *,
        _dispatch_cap: object = None,
        request_id: str | None = None,
    ) -> ProviderAdapter:
        if _dispatch_cap is not _GATEWAY_DISPATCH_CAPABILITY:
            raise EgressEnforcementError(
                "Direct adapter resolution from ProviderRegistry is denied; use UniversalAIGatewayClient.",
                privacy_code="direct_registry_resolve_denied",
                request_id=request_id,
                operation=operation.value,
            )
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
