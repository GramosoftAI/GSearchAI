"""Typed exceptions for the centralized GSearchAI LLM Privacy Gateway.

SECURITY RULE: Never include original sensitive text, secrets, or plaintext
mapping values inside exception messages or metadata.
"""

from typing import Optional


class PrivacyGatewayError(Exception):
    """Base exception for all Privacy Gateway failures (fail-closed)."""

    def __init__(self, message: str, *, code: str = "privacy_gateway_error", error_id: Optional[str] = None):
        self.code = code
        self.error_id = error_id
        super().__init__(message)


class PrivacyConfigurationError(PrivacyGatewayError):
    """Raised when Privacy Gateway configuration or offline NLP model setup is invalid."""

    def __init__(self, message: str):
        super().__init__(message, code="privacy_configuration_error")


class PrivacyDetectionError(PrivacyGatewayError):
    """Raised when a required detection stage fails (prevents fail-open leaks)."""

    def __init__(self, message: str, *, detector: Optional[str] = None):
        self.detector = detector
        super().__init__(message, code="privacy_detection_error")


class PrivacyTransformationError(PrivacyGatewayError):
    """Raised when sanitization, masking, redaction, or invariant checks fail."""

    def __init__(self, message: str):
        super().__init__(message, code="privacy_transformation_error")


class PrivacyRestorationError(PrivacyGatewayError):
    """Raised when placeholder restoration fails authorization, scope, or secret checks."""

    def __init__(self, message: str):
        super().__init__(message, code="privacy_restoration_error")


class PrivacyPolicyError(PrivacyGatewayError):
    """Raised when policy configuration or resolution is invalid (fail-closed)."""

    def __init__(self, message: str):
        super().__init__(message, code="privacy_policy_error")


class PrivacyBlockedError(PrivacyGatewayError):
    """Raised when deterministic policy enforcement blocks payload processing."""

    def __init__(self, message: str, *, policy_id: Optional[str] = None):
        self.policy_id = policy_id
        super().__init__(message, code="privacy_blocked_error")


class PrivacyApprovalRequiredError(PrivacyGatewayError):
    """Raised when deterministic policy requires explicit approval before external egress."""

    def __init__(
        self,
        message: str,
        *,
        policy_id: Optional[str] = None,
        required_role: Optional[str] = None,
    ):
        self.policy_id = policy_id
        self.required_role = required_role
        super().__init__(message, code="privacy_approval_required")


class PrivacyCryptoError(PrivacyGatewayError):
    """Raised when envelope encryption, key derivation, or ciphertext verification fails."""

    def __init__(self, message: str):
        super().__init__(message, code="privacy_crypto_error")


class PrivacyMappingError(PrivacyGatewayError):
    """Raised when persistent mapping operations violate security, expiry, or storage invariants."""

    def __init__(self, message: str):
        super().__init__(message, code="privacy_mapping_error")


class PrivacyAuditError(PrivacyGatewayError):
    """Raised when an audit record contains forbidden free-text or disallowed fields."""

    def __init__(self, message: str):
        super().__init__(message, code="privacy_audit_error")
