"""Configuration for the Privacy Gateway Phase 1 engine.

Integrates cleanly with GSearchAI's Pydantic BaseSettings (`app.core.config`) while
remaining directly instantiable in standalone tests without global side effects.
"""

from __future__ import annotations

from typing import Dict, List, Optional
from pydantic import BaseModel, Field, field_validator

from .schemas import ALL_BUILTIN_ENTITY_TYPES, CustomEntityDefinition, TransformMode


class PrivacyGatewayConfig(BaseModel):
    """Runtime configuration for local PII/secret detection and transformation."""

    enabled: bool = True
    fail_closed: bool = True
    offline_only: bool = True

    @field_validator("fail_closed")
    @classmethod
    def _enforce_fail_closed(cls, value: bool) -> bool:
        if not value:
            raise ValueError("fail_closed cannot be disabled: Privacy Gateway must never fail open to unmasked text.")
        return value

    # Presidio + spaCy configuration
    enable_presidio: bool = True
    presidio_required: bool = True
    spacy_model_name: str = "en_core_web_sm"
    supported_languages: List[str] = Field(default_factory=lambda: ["en"])

    # Confidence thresholds
    default_confidence_threshold: float = Field(0.60, ge=0.0, le=1.0)
    per_entity_thresholds: Dict[str, float] = Field(
        default_factory=lambda: {
            "PERSON": 0.65,
            "EMAIL_ADDRESS": 0.70,
            "PHONE_NUMBER": 0.60,
            "PHYSICAL_ADDRESS": 0.65,
            "DATE_OF_BIRTH": 0.70,
            "IN_AADHAAR": 0.85,
            "IN_PAN": 0.80,
            "IN_GSTIN": 0.85,
            "IN_PASSPORT": 0.75,
            "IN_IFSC": 0.80,
            "IN_UPI_ID": 0.75,
            "IN_DRIVING_LICENCE": 0.75,
            "CREDIT_CARD": 0.85,
            "BANK_ACCOUNT": 0.70,
            "API_KEY": 0.80,
            "ACCESS_TOKEN": 0.75,
            "JWT_TOKEN": 0.85,
            "PASSWORD": 0.75,
            "PRIVATE_KEY": 0.90,
            "DB_CONNECTION_STRING": 0.85,
            "CLOUD_CREDENTIAL": 0.85,
        }
    )

    # Configurable entity enablement
    enabled_entities: List[str] = Field(default_factory=lambda: sorted(ALL_BUILTIN_ENTITY_TYPES))
    disabled_entities: List[str] = Field(default_factory=list)

    # Default transformation behavior
    default_transform_mode: TransformMode = TransformMode.MASK
    secret_redaction_label: str = "[REDACTED_SECRET]"
    generic_redaction_template: str = "[REDACTED_{entity_prefix}]"
    enforce_secret_redaction: bool = True  # Mandatory floor: secrets always redacted

    @field_validator("enforce_secret_redaction")
    @classmethod
    def _enforce_mandatory_secret_redaction(cls, value: bool) -> bool:
        if not value:
            raise ValueError(
                "enforce_secret_redaction cannot be disabled: secrets must always be redacted."
            )
        return value

    # Protection & operational limits
    protect_document_markers: bool = True
    max_custom_regex_length: int = 512
    custom_regex_timeout_seconds: float = 0.05
    max_text_length_chars: int = 2_000_000  # Guard against unbounded DoS inputs
    custom_entities: List[CustomEntityDefinition] = Field(default_factory=list)

    @classmethod
    def from_app_settings(cls, app_settings: Optional[object] = None) -> "PrivacyGatewayConfig":
        """Build PrivacyGatewayConfig from `app.core.config.Settings` safely."""
        if app_settings is None:
            from app.core.config import get_settings

            app_settings = get_settings()

        kwargs: Dict[str, object] = {}
        mapping = {
            "privacy_gateway_enabled": "enabled",
            "privacy_gateway_fail_closed": "fail_closed",
            "privacy_gateway_enable_presidio": "enable_presidio",
            "privacy_gateway_spacy_model": "spacy_model_name",
            "privacy_gateway_confidence_threshold": "default_confidence_threshold",
        }
        for src_attr, dst_attr in mapping.items():
            val = getattr(app_settings, src_attr, None)
            if val is not None:
                kwargs[dst_attr] = val

        mode_raw = getattr(app_settings, "privacy_gateway_default_mode", None)
        if mode_raw in (TransformMode.MASK.value, TransformMode.REDACT.value):
            kwargs["default_transform_mode"] = TransformMode(mode_raw)

        return cls(**kwargs)

    def effective_threshold(self, entity_type: str, override: Optional[float] = None) -> float:
        """Return effective confidence threshold for a given entity type."""
        if override is not None:
            return override
        return self.per_entity_thresholds.get(entity_type, self.default_confidence_threshold)

    def is_entity_enabled(
        self,
        entity_type: str,
        *,
        request_enabled: Optional[List[str]] = None,
        request_disabled: Optional[List[str]] = None,
        custom_entity_types: Optional[List[str]] = None,
        is_secret: bool = False,
    ) -> bool:
        """Check whether an entity type is enabled under config + request filters."""
        from .schemas import SECRET_ENTITY_TYPES

        if is_secret or entity_type in SECRET_ENTITY_TYPES:
            return True
        if entity_type in self.disabled_entities:
            return False
        if request_disabled and entity_type in request_disabled:
            return False
        if request_enabled is not None:
            return entity_type in request_enabled
        if entity_type in self.enabled_entities:
            return True
        if custom_entity_types and entity_type in custom_entity_types:
            return True
        return any(c.entity_type == entity_type and c.enabled for c in self.custom_entities)
