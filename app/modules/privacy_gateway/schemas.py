"""Pydantic v2 schemas and canonical data contracts for Privacy Gateway Phase 1."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
import re
from typing import Any, Dict, FrozenSet, List, Literal, Optional
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator, model_validator


class EntityCategory(str, Enum):
    """High-level risk & policy categories for detected sensitive entities."""

    GENERAL_PII = "general_pii"
    INDIAN_ID = "indian_id"
    FINANCIAL = "financial"
    SECRET = "secret"
    CUSTOM = "custom"


class SensitivityLevel(str, Enum):
    """Deterministic sensitivity classification attached to each entity type."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class TransformMode(str, Enum):
    """Transformation mechanisms supported across Phases 1 and 2."""

    ALLOW = "allow"
    MASK = "mask"
    REDACT = "redact"
    TOKENIZE = "tokenize"
    GENERALIZE = "generalize"


class RestorationPolicy(str, Enum):
    """Whether an entity can ever be eligible for authorized restoration."""

    ELIGIBLE = "eligible"
    NEVER_RESTORE = "never_restore"


class CanonicalEntityType(str, Enum):
    """Canonical built-in sensitive entity types (Phase 1)."""

    # General PII
    PERSON = "PERSON"
    EMAIL_ADDRESS = "EMAIL_ADDRESS"
    PHONE_NUMBER = "PHONE_NUMBER"
    PHYSICAL_ADDRESS = "PHYSICAL_ADDRESS"
    DATE_OF_BIRTH = "DATE_OF_BIRTH"

    # Indian Government & Financial Identifiers
    IN_AADHAAR = "IN_AADHAAR"
    IN_PAN = "IN_PAN"
    IN_GSTIN = "IN_GSTIN"
    IN_PASSPORT = "IN_PASSPORT"
    IN_IFSC = "IN_IFSC"
    IN_UPI_ID = "IN_UPI_ID"
    IN_DRIVING_LICENCE = "IN_DRIVING_LICENCE"

    # Financial Information
    CREDIT_CARD = "CREDIT_CARD"
    BANK_ACCOUNT = "BANK_ACCOUNT"

    # Secrets & Credentials (always irreversibly redacted)
    API_KEY = "API_KEY"
    ACCESS_TOKEN = "ACCESS_TOKEN"
    JWT_TOKEN = "JWT_TOKEN"
    PASSWORD = "PASSWORD"
    PRIVATE_KEY = "PRIVATE_KEY"
    DB_CONNECTION_STRING = "DB_CONNECTION_STRING"
    CLOUD_CREDENTIAL = "CLOUD_CREDENTIAL"


SECRET_ENTITY_TYPES: FrozenSet[str] = frozenset(
    {
        CanonicalEntityType.API_KEY.value,
        CanonicalEntityType.ACCESS_TOKEN.value,
        CanonicalEntityType.JWT_TOKEN.value,
        CanonicalEntityType.PASSWORD.value,
        CanonicalEntityType.PRIVATE_KEY.value,
        CanonicalEntityType.DB_CONNECTION_STRING.value,
        CanonicalEntityType.CLOUD_CREDENTIAL.value,
    }
)

ALL_BUILTIN_ENTITY_TYPES: FrozenSet[str] = frozenset(e.value for e in CanonicalEntityType)

_ENTITY_TYPE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")


class CustomEntityDefinition(BaseModel):
    """Configurable tenant/caller-supplied custom entity pattern definition.

    Contains no hardcoded tenant-specific assumptions; supports safe regex and
    optional context gating.
    """

    entity_type: str = Field(..., description="Uppercase entity identifier, e.g. 'TICKET_ID'")
    patterns: List[str] = Field(..., min_length=1, description="Regex patterns to match this entity")
    category: EntityCategory = EntityCategory.CUSTOM
    sensitivity: SensitivityLevel = SensitivityLevel.HIGH
    confidence: float = Field(0.82, ge=0.0, le=1.0)
    context_keywords: List[str] = Field(
        default_factory=list,
        description="Optional nearby keywords required (if require_context=True) or used to boost confidence.",
    )
    require_context: bool = False
    context_boost: float = Field(0.12, ge=0.0, le=0.5)
    context_window_chars: int = Field(60, ge=10, le=500)
    is_secret: bool = False
    case_sensitive: bool = False
    placeholder_prefix: Optional[str] = None
    enabled: bool = True

    @field_validator("entity_type")
    @classmethod
    def _validate_entity_type(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not _ENTITY_TYPE_RE.match(cleaned):
            raise ValueError(
                "entity_type must match ^[A-Z][A-Z0-9_]{1,63}$ (e.g. 'CUSTOMER_ID')"
            )
        return cleaned

    @field_validator("placeholder_prefix")
    @classmethod
    def _validate_placeholder_prefix(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip().upper()
        if not _ENTITY_TYPE_RE.match(cleaned) or len(cleaned) > 40:
            raise ValueError(
                "placeholder_prefix must match ^[A-Z][A-Z0-9_]{1,39}$ (e.g. 'CUSTOMER_ID')"
            )
        return cleaned

    @model_validator(mode="after")
    def _normalize_secret_classification(self) -> "CustomEntityDefinition":
        """Normalize every SECRET-category or canonical-secret custom definition."""
        if (
            self.is_secret
            or self.category == EntityCategory.SECRET
            or self.entity_type in SECRET_ENTITY_TYPES
        ):
            self.is_secret = True
            self.category = EntityCategory.SECRET
            self.sensitivity = SensitivityLevel.CRITICAL
        return self


def is_secret_entity(obj: object) -> bool:
    """Canonical predicate determining whether a detection/definition/metadata is a secret."""
    return bool(
        getattr(obj, "is_secret", False)
        or getattr(obj, "category", None) == EntityCategory.SECRET
        or getattr(obj, "entity_type", None) in SECRET_ENTITY_TYPES
    )


class PrivacyRequestContext(BaseModel):
    """Structured provenance & isolation context for a Privacy Gateway invocation.

    Provides typed hooks that Phase 2 policy/mapping repositories will enforce.
    """

    request_id: str = Field(default_factory=lambda: str(uuid4()))
    tenant_id: Optional[str] = None
    user_id: Optional[str] = None
    session_id: Optional[str] = None
    agent_id: Optional[str] = None
    user_role: str = "user"
    source_module: str = "standalone"
    purpose: str = "llm_sanitization"
    token_scope: Optional[str] = None
    mapping_ttl_seconds: Optional[int] = Field(None, ge=60, le=2592000)
    transform_mode: TransformMode = TransformMode.MASK
    enabled_entities: Optional[List[str]] = None
    disabled_entities: List[str] = Field(default_factory=list)
    confidence_threshold: Optional[float] = Field(None, ge=0.0, le=1.0)
    custom_entities: List[CustomEntityDefinition] = Field(default_factory=list)


class EntityDetection(BaseModel):
    """Structured detection record without storing raw sensitive plaintext.

    Security rule: repr() and JSON exports intentionally omit original sensitive
    text so diagnostic logs and exception chains cannot leak PII or secrets.
    """

    entity_type: str
    category: EntityCategory
    sensitivity: SensitivityLevel
    start: int = Field(..., ge=0)
    end: int = Field(..., gt=0)
    confidence: float = Field(..., ge=0.0, le=1.0)
    source: str
    is_secret: bool = False
    priority: int = 50
    metadata: Dict[str, Any] = Field(default_factory=dict, repr=False)

    @property
    def span_length(self) -> int:
        return self.end - self.start

    def __repr__(self) -> str:  # pragma: no cover - defensive safety guard
        return (
            f"EntityDetection(entity_type={self.entity_type!r}, start={self.start}, "
            f"end={self.end}, confidence={self.confidence:.3f}, source={self.source!r}, "
            f"is_secret={self.is_secret})"
        )

    def __str__(self) -> str:  # pragma: no cover - defensive safety guard
        return self.__repr__()


class TrustedRestorationPayload(BaseModel):
    """Gateway-attested restoration envelope proving text provenance & quarantined placeholder set.

    Prevents callers from supplying bare unattested strings containing previously issued
    literal placeholders directly into persistent restoration (`UnmaskAuthorizer.restore_from_db`).
    """

    request_id: str
    tenant_id: str
    text: str = Field(..., repr=False)
    origin: Literal["ai_output", "quarantined_text"] = "ai_output"
    attested_placeholders: List[str] = Field(default_factory=list, repr=False)
    text_sha256: str
    issued_at: datetime
    key_id: str
    attestation_hmac: str = Field(..., repr=False)

    def __repr__(self) -> str:  # pragma: no cover - defensive safety guard
        return (
            f"TrustedRestorationPayload(request_id={self.request_id!r}, "
            f"origin={self.origin!r}, key_id={self.key_id!r}, "
            f"attested_count={len(self.attested_placeholders)}, "
            f"text_length={len(self.text)})"
        )

    def __str__(self) -> str:  # pragma: no cover - defensive safety guard
        return self.__repr__()


class AppliedTransformation(BaseModel):
    """Audit-safe transformation record describing one applied replacement."""

    entity_type: str
    category: EntityCategory
    sensitivity: SensitivityLevel
    original_start: int = Field(..., ge=0)
    original_end: int = Field(..., gt=0)
    transformed_start: int = Field(..., ge=0)
    transformed_end: int = Field(..., gt=0)
    replacement: str
    mode: TransformMode
    restoration_policy: RestorationPolicy
    confidence: float = Field(..., ge=0.0, le=1.0)
    source: str
    is_secret: bool = False
    policy_id: Optional[str] = None
    policy_version: Optional[int] = None
    metadata: Dict[str, Any] = Field(default_factory=dict, repr=False)

    def __repr__(self) -> str:  # pragma: no cover - defensive safety guard
        return (
            f"AppliedTransformation(entity_type={self.entity_type!r}, "
            f"replacement={self.replacement!r}, mode={self.mode.value!r}, "
            f"orig=[{self.original_start}:{self.original_end}], "
            f"new=[{self.transformed_start}:{self.transformed_end}])"
        )

    def __str__(self) -> str:  # pragma: no cover - defensive safety guard
        return self.__repr__()


class TrustedRestorationPayload(BaseModel):
    """Gateway-attested restoration envelope proving text provenance & quarantined placeholder set.

    Prevents callers from supplying bare unattested strings containing previously issued
    literal placeholders directly into persistent restoration (`UnmaskAuthorizer.restore_from_db`).
    """

    request_id: str
    tenant_id: str
    text: str = Field(..., repr=False)
    origin: Literal["ai_output", "quarantined_text"] = "ai_output"
    attested_placeholders: List[str] = Field(default_factory=list, repr=False)
    text_sha256: str
    issued_at: datetime
    key_id: str
    attestation_hmac: str = Field(..., repr=False)

    def __repr__(self) -> str:  # pragma: no cover - defensive safety guard
        return (
            f"TrustedRestorationPayload(request_id={self.request_id!r}, "
            f"origin={self.origin!r}, key_id={self.key_id!r}, "
            f"attested_count={len(self.attested_placeholders)}, "
            f"text_length={len(self.text)})"
        )

    def __str__(self) -> str:  # pragma: no cover - defensive safety guard
        return self.__repr__()


class MappingEntryMetadata(BaseModel):
    """Diagnostic-safe metadata about an in-memory request mapping entry (no plaintext)."""

    placeholder: str
    entity_type: str
    category: EntityCategory
    restoration_policy: RestorationPolicy
    occurrence_count: int = 1
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def __repr__(self) -> str:  # pragma: no cover - defensive safety guard
        return (
            f"MappingEntryMetadata(placeholder={self.placeholder!r}, "
            f"entity_type={self.entity_type!r}, category={self.category.value!r}, "
            f"restoration_policy={self.restoration_policy.value!r}, "
            f"occurrence_count={self.occurrence_count})"
        )

    def __str__(self) -> str:  # pragma: no cover - defensive safety guard
        return self.__repr__()


class TrustedRestorationPayload(BaseModel):
    """Gateway-attested restoration envelope proving text provenance & quarantined placeholder set.

    Prevents callers from supplying bare unattested strings containing previously issued
    literal placeholders directly into persistent restoration (`UnmaskAuthorizer.restore_from_db`).
    """

    request_id: str
    tenant_id: str
    text: str = Field(..., repr=False)
    origin: Literal["ai_output", "quarantined_text"] = "ai_output"
    attested_placeholders: List[str] = Field(default_factory=list, repr=False)
    text_sha256: str
    issued_at: datetime
    key_id: str
    attestation_hmac: str = Field(..., repr=False)

    def __repr__(self) -> str:  # pragma: no cover - defensive safety guard
        return (
            f"TrustedRestorationPayload(request_id={self.request_id!r}, "
            f"origin={self.origin!r}, key_id={self.key_id!r}, "
            f"attested_count={len(self.attested_placeholders)}, "
            f"text_length={len(self.text)})"
        )

    def __str__(self) -> str:  # pragma: no cover - defensive safety guard
        return self.__repr__()


class SanitizationResult(BaseModel):
    """Result returned by PrivacyGateway transformation calls.

    Never embeds plaintext mapping dictionaries inside JSON-serializable metadata;
    reversible lookup stays encapsulated in RequestMappingScope.
    `repr()` and `str()` intentionally suppress `sanitized_text` to prevent leaking
    sensitive context in logs or exception traces.
    """

    request_id: str
    sanitized_text: str = Field(..., repr=False)
    detections: List[EntityDetection] = Field(default_factory=list, repr=False)
    transformations: List[AppliedTransformation] = Field(default_factory=list, repr=False)
    entity_counts: Dict[str, int] = Field(default_factory=dict)
    policy_action_counts: Dict[str, int] = Field(default_factory=dict)
    persistent_session_id: Optional[str] = None
    issued_placeholders: List[str] = Field(default_factory=list, repr=False)
    restoration_key_id: Optional[str] = None
    masked_count: int = 0
    redacted_count: int = 0
    processing_time_ms: float = 0.0
    has_secrets: bool = False
    has_sensitive_data: bool = False

    def summary(self) -> Dict[str, Any]:
        """Return safe, PII-free telemetry metrics for logging or debugging."""
        return {
            "request_id": self.request_id,
            "detection_count": len(self.detections),
            "entity_counts": dict(self.entity_counts),
            "masked_count": self.masked_count,
            "redacted_count": self.redacted_count,
            "has_secrets": self.has_secrets,
            "processing_time_ms": round(self.processing_time_ms, 3),
        }

    def __repr__(self) -> str:  # pragma: no cover - defensive safety guard
        return (
            f"SanitizationResult(request_id={self.request_id!r}, "
            f"detections={len(self.detections)}, masked_count={self.masked_count}, "
            f"redacted_count={self.redacted_count}, has_secrets={self.has_secrets}, "
            f"text_length={len(self.sanitized_text)})"
        )

    def __str__(self) -> str:  # pragma: no cover - defensive safety guard
        return self.__repr__()


class TrustedRestorationPayload(BaseModel):
    """Gateway-attested restoration envelope proving text provenance & quarantined placeholder set.

    Prevents callers from supplying bare unattested strings containing previously issued
    literal placeholders directly into persistent restoration (`UnmaskAuthorizer.restore_from_db`).
    """

    request_id: str
    tenant_id: str
    text: str = Field(..., repr=False)
    origin: Literal["ai_output", "quarantined_text"] = "ai_output"
    attested_placeholders: List[str] = Field(default_factory=list, repr=False)
    text_sha256: str
    issued_at: datetime
    key_id: str
    attestation_hmac: str = Field(..., repr=False)

    def __repr__(self) -> str:  # pragma: no cover - defensive safety guard
        return (
            f"TrustedRestorationPayload(request_id={self.request_id!r}, "
            f"origin={self.origin!r}, key_id={self.key_id!r}, "
            f"attested_count={len(self.attested_placeholders)}, "
            f"text_length={len(self.text)})"
        )

    def __str__(self) -> str:  # pragma: no cover - defensive safety guard
        return self.__repr__()


class RestorationResult(BaseModel):
    """Result returned after controlled request-scoped restoration.

    `repr()` and `str()` intentionally suppress `restored_text` so original
    unmasked sensitive values cannot leak through logging or error formatting.
    """

    request_id: str
    restored_text: str = Field(..., repr=False)
    restored_placeholders: List[str] = Field(default_factory=list)
    skipped_placeholders: List[str] = Field(default_factory=list)
    unauthorized_placeholders: List[str] = Field(default_factory=list)

    def __repr__(self) -> str:  # pragma: no cover - defensive safety guard
        return (
            f"RestorationResult(request_id={self.request_id!r}, "
            f"restored={len(self.restored_placeholders)}, "
            f"skipped={len(self.skipped_placeholders)}, "
            f"unauthorized={len(self.unauthorized_placeholders)}, "
            f"text_length={len(self.restored_text)})"
        )

    def __str__(self) -> str:  # pragma: no cover - defensive safety guard
        return self.__repr__()


class TrustedRestorationPayload(BaseModel):
    """Gateway-attested restoration envelope proving text provenance & quarantined placeholder set.

    Prevents callers from supplying bare unattested strings containing previously issued
    literal placeholders directly into persistent restoration (`UnmaskAuthorizer.restore_from_db`).
    """

    request_id: str
    tenant_id: str
    text: str = Field(..., repr=False)
    origin: Literal["ai_output", "quarantined_text"] = "ai_output"
    attested_placeholders: List[str] = Field(default_factory=list, repr=False)
    text_sha256: str
    issued_at: datetime
    key_id: str
    attestation_hmac: str = Field(..., repr=False)

    def __repr__(self) -> str:  # pragma: no cover - defensive safety guard
        return (
            f"TrustedRestorationPayload(request_id={self.request_id!r}, "
            f"origin={self.origin!r}, key_id={self.key_id!r}, "
            f"attested_count={len(self.attested_placeholders)}, "
            f"text_length={len(self.text)})"
        )

    def __str__(self) -> str:  # pragma: no cover - defensive safety guard
        return self.__repr__()
