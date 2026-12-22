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
