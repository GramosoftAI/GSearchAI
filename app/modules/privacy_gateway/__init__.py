"""GSearchAI Centralized Enterprise LLM Privacy Gateway (Phase 1 Foundation)."""

from .config import PrivacyGatewayConfig
from .detector import SensitiveDataDetector
from .exceptions import (
    PrivacyConfigurationError,
    PrivacyDetectionError,
    PrivacyGatewayError,
    PrivacyRestorationError,
    PrivacyTransformationError,
)
from .schemas import (
    ALL_BUILTIN_ENTITY_TYPES,
    AppliedTransformation,
    CanonicalEntityType,
    CustomEntityDefinition,
    EntityCategory,
    EntityDetection,
    MappingEntryMetadata,
    PrivacyRequestContext,
    RestorationPolicy,
    RestorationResult,
    SECRET_ENTITY_TYPES,
    SanitizationResult,
    SensitivityLevel,
    TransformMode,
)
from .service import PrivacyGateway
from .transforms import IrreversibleRedactor, PlaceholderMasker, RequestMappingScope

__all__ = [
    "ALL_BUILTIN_ENTITY_TYPES",
    "AppliedTransformation",
    "CanonicalEntityType",
    "CustomEntityDefinition",
    "EntityCategory",
    "EntityDetection",
    "IrreversibleRedactor",
    "MappingEntryMetadata",
    "PlaceholderMasker",
    "PrivacyConfigurationError",
    "PrivacyDetectionError",
    "PrivacyGateway",
    "PrivacyGatewayConfig",
    "PrivacyGatewayError",
    "PrivacyRequestContext",
    "PrivacyRestorationError",
    "PrivacyTransformationError",
    "RequestMappingScope",
    "RestorationPolicy",
    "RestorationResult",
    "SECRET_ENTITY_TYPES",
    "SanitizationResult",
    "SensitiveDataDetector",
    "SensitivityLevel",
    "TransformMode",
]
