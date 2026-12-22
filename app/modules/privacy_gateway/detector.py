"""Unified local detection pipeline orchestrating all Phase 1 recognizers."""

from __future__ import annotations

import logging
from typing import Dict, List, Optional, Sequence

from .detection.custom_detector import CustomDetector
from .detection.overlap_resolver import find_protected_spans, resolve_overlaps
from .detection.presidio_detector import PresidioDetector
from .detection.regex_detector import RegexDetector
from .detection.secret_detector import SecretDetector
from .config import PrivacyGatewayConfig
from .exceptions import PrivacyDetectionError, PrivacyGatewayError
from .schemas import (
    CustomEntityDefinition,
    EntityDetection,
    PrivacyRequestContext,
    SECRET_ENTITY_TYPES,
    is_secret_entity,
)

logger = logging.getLogger(__name__)


class SensitiveDataDetector:
    """Runs local regex, secret, Presidio/spaCy NER, and custom detectors deterministically.

    Guarantees:
    - Zero external network or LLM calls.
    - Respects per-entity confidence thresholds & enablement configuration.
    - Preserves Unicode character offsets & document/citation markers.
    - Fails closed when configured with `fail_closed=True`.
    """

    def __init__(self, config: Optional[PrivacyGatewayConfig] = None) -> None:
        self.config = config or PrivacyGatewayConfig()
        self.regex_detector = RegexDetector()
        self.secret_detector = SecretDetector()
        self.presidio_detector: Optional[PresidioDetector] = (
            PresidioDetector(
                spacy_model_name=self.config.spacy_model_name,
                supported_languages=self.config.supported_languages,
                presidio_required=self.config.presidio_required,
            )
            if self.config.enable_presidio
            else None
        )

    def warmup(self) -> None:
        """Warm up local Presidio/spaCy NLP models without external network calls."""
        if self.presidio_detector is not None:
            self.presidio_detector.warmup()

    def detect(
        self,
        text: str,
        *,
        context: Optional[PrivacyRequestContext] = None,
    ) -> List[EntityDetection]:
        """Detect sensitive entities in `text` and return non-overlapping sorted spans."""
        if text is None or not isinstance(text, str):
            raise PrivacyDetectionError("Input text must be a valid string.", detector="pipeline")

        if len(text) > self.config.max_text_length_chars:
            raise PrivacyDetectionError(
                f"Input length exceeds configured limit ({self.config.max_text_length_chars} chars).",
                detector="pipeline",
            )

        if not text:
            return []

        req_enabled = context.enabled_entities if context else None
        req_disabled = context.disabled_entities if context else None
        threshold_override = context.confidence_threshold if context else None

        # Merge config-level custom entities with request-level custom entities
        custom_defs: Dict[str, CustomEntityDefinition] = {
            c.entity_type: c for c in self.config.custom_entities if c.enabled
        }
        if context and context.custom_entities:
            for c in context.custom_entities:
                if c.enabled:
                    custom_defs[c.entity_type] = c

        active_entities = self._resolve_active_entities(
            custom_defs=custom_defs,
            request_enabled=req_enabled,
            request_disabled=req_disabled,
        )

        raw_detections: List[EntityDetection] = []
        try:
            raw_detections.extend(
                self.secret_detector.detect(text, enabled_entities=active_entities)
            )
            raw_detections.extend(
                self.regex_detector.detect(text, enabled_entities=active_entities)
            )
            if self.presidio_detector is not None:
                raw_detections.extend(
                    self.presidio_detector.detect(text, enabled_entities=active_entities)
                )
            if custom_defs:
                custom_detector = CustomDetector(
                    list(custom_defs.values()),
                    max_pattern_length=self.config.max_custom_regex_length,
                    regex_timeout_seconds=self.config.custom_regex_timeout_seconds,
                )
                raw_detections.extend(
                    custom_detector.detect(text, enabled_entities=active_entities)
                )
        except PrivacyGatewayError:
            raise
        except Exception as exc:
            raise PrivacyDetectionError(
                f"Detection pipeline failed ({type(exc).__name__}).",
                detector="pipeline",
            ) from exc

        # Apply confidence thresholds and entity enablement filters.
        # SECURITY FLOOR: Mandatory secrets can NEVER be suppressed by entity filters or thresholds.
        filtered: List[EntityDetection] = []
        for det in raw_detections:
            if is_secret_entity(det):
                filtered.append(det)
                continue
            if det.entity_type not in active_entities:
                continue
            threshold = self.config.effective_threshold(det.entity_type, override=threshold_override)
            if det.confidence >= threshold:
                filtered.append(det)

        protected = (
            find_protected_spans(text) if self.config.protect_document_markers else []
        )
        return resolve_overlaps(filtered, protected_spans=protected)

    def _resolve_active_entities(
        self,
        *,
        custom_defs: Dict[str, CustomEntityDefinition],
        request_enabled: Optional[Sequence[str]],
        request_disabled: Optional[Sequence[str]],
    ) -> List[str]:
        candidate_types = (
            set(self.config.enabled_entities)
            | set(SECRET_ENTITY_TYPES)
            | set(custom_defs.keys())
        )
        custom_types = list(custom_defs.keys())
        req_en_list = list(request_enabled) if request_enabled is not None else None
        req_dis_list = list(request_disabled) if request_disabled is not None else None
        return sorted(
            etype
            for etype in candidate_types
            if self.config.is_entity_enabled(
                etype,
                request_enabled=req_en_list,
                request_disabled=req_dis_list,
                custom_entity_types=custom_types,
                is_secret=(
                    etype in SECRET_ENTITY_TYPES
                    or (etype in custom_defs and is_secret_entity(custom_defs[etype]))
                ),
            )
        )
