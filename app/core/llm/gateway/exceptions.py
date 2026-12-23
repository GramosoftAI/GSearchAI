"""Typed, content-safe exceptions for the Universal AI Provider Gateway (Stage 3.1).

SECURITY RULE: Never include raw prompts, model responses, PII, PHI, secrets,
encryption keys, mapping entries, or unvalidated upstream HTTP bodies in messages.
"""

from __future__ import annotations

from typing import Optional


class AIGatewayError(Exception):
    """Base fail-closed exception for all Universal AI Gateway errors."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "ai_gateway_error",
        request_id: Optional[str] = None,
        provider_id: Optional[str] = None,
        model_id: Optional[str] = None,
        operation: Optional[str] = None,
    ) -> None:
        self.code = code
        self.request_id = request_id
        self.provider_id = provider_id
        self.model_id = model_id
        self.operation = operation
        super().__init__(message)


class EgressContextValidationError(AIGatewayError):
    """Raised when PrivacyRequestContext is missing or lacks required identity fields."""

    def __init__(
        self,
        message: str,
        *,
        missing_fields: tuple[str, ...] = (),
        request_id: Optional[str] = None,
        operation: Optional[str] = None,
    ) -> None:
        self.missing_fields = missing_fields
        super().__init__(
            message,
            code="egress_context_invalid",
            request_id=request_id,
            operation=operation,
        )


class ProviderConfigurationError(AIGatewayError):
    """Raised when provider target, model ID, or typed request options are invalid."""

    def __init__(
        self,
        message: str,
        *,
        request_id: Optional[str] = None,
        provider_id: Optional[str] = None,
        model_id: Optional[str] = None,
        operation: Optional[str] = None,
    ) -> None:
        super().__init__(
            message,
            code="provider_configuration_invalid",
            request_id=request_id,
            provider_id=provider_id,
            model_id=model_id,
            operation=operation,
        )


class ProviderNotRegisteredError(AIGatewayError):
    """Raised when no registered adapter exists for the requested provider_id."""

    def __init__(
        self,
        provider_id: str,
        *,
        request_id: Optional[str] = None,
        operation: Optional[str] = None,
    ) -> None:
        super().__init__(
            f"No provider adapter registered for provider_id '{provider_id}'.",
            code="provider_not_registered",
            request_id=request_id,
            provider_id=provider_id,
            operation=operation,
        )


class ProviderOperationNotSupportedError(AIGatewayError):
    """Raised when the registered adapter does not support the requested operation."""

    def __init__(
        self,
        provider_id: str,
        operation: str,
        *,
        request_id: Optional[str] = None,
    ) -> None:
        super().__init__(
            f"Provider adapter '{provider_id}' does not support operation '{operation}'.",
            code="provider_operation_not_supported",
            request_id=request_id,
            provider_id=provider_id,
            operation=operation,
        )


class EgressEnforcementError(AIGatewayError):
    """Raised when Privacy Gateway egress enforcement rejects or fails closed."""

    def __init__(
        self,
        message: str,
        *,
        privacy_code: str = "privacy_gateway_error",
        policy_id: Optional[str] = None,
        required_role: Optional[str] = None,
        request_id: Optional[str] = None,
        provider_id: Optional[str] = None,
        model_id: Optional[str] = None,
        operation: Optional[str] = None,
    ) -> None:
        self.privacy_code = privacy_code
        self.policy_id = policy_id
        self.required_role = required_role
        super().__init__(
            message,
            code="egress_enforcement_blocked",
            request_id=request_id,
            provider_id=provider_id,
            model_id=model_id,
            operation=operation,
        )


class ProviderIdentityMismatchError(AIGatewayError):
    """Raised when a provider response reports an unexpected provider_id or model_id."""

    def __init__(
        self,
        message: str,
        *,
        request_id: Optional[str] = None,
        provider_id: Optional[str] = None,
        model_id: Optional[str] = None,
        operation: Optional[str] = None,
    ) -> None:
        super().__init__(
            message,
            code="provider_identity_mismatch",
            request_id=request_id,
            provider_id=provider_id,
            model_id=model_id,
            operation=operation,
        )


class ProviderExecutionError(AIGatewayError):
    """Content-safe wrapper preserving provider error metadata and retry semantics."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        retryable: bool = False,
        upstream_error_type: Optional[str] = None,
        request_id: Optional[str] = None,
        provider_id: Optional[str] = None,
        model_id: Optional[str] = None,
        operation: Optional[str] = None,
    ) -> None:
        self.status_code = status_code
        self.retryable = retryable
        self.upstream_error_type = upstream_error_type
        super().__init__(
            message,
            code="provider_execution_error",
            request_id=request_id,
            provider_id=provider_id,
            model_id=model_id,
            operation=operation,
        )


class ProvenanceValidationError(AIGatewayError):
    """Raised when response provenance metadata or a receipt violates contract rules."""

    def __init__(
        self,
        message: str,
        *,
        request_id: Optional[str] = None,
        provider_id: Optional[str] = None,
        model_id: Optional[str] = None,
        operation: Optional[str] = None,
    ) -> None:
        super().__init__(
            message,
            code="provenance_validation_error",
            request_id=request_id,
            provider_id=provider_id,
            model_id=model_id,
            operation=operation,
        )
