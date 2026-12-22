"""Configurable custom entity detector (ReDoS-protected, zero hardcoded tenants)."""

from __future__ import annotations

import logging
import re
from typing import List, Optional, Sequence, Tuple

import regex

from ..exceptions import PrivacyConfigurationError, PrivacyDetectionError
from ..schemas import (
    CustomEntityDefinition,
    EntityCategory,
    EntityDetection,
    SensitivityLevel,
    is_secret_entity,
)
from .base import BaseDetector, context_window, get_entity_profile

logger = logging.getLogger(__name__)

# Simple heuristic catching obvious nested-quantifier ReDoS patterns early
_REDOS_NESTED_QUANTIFIER_RE = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)[+*{]")


class CustomDetector(BaseDetector):
    """Detects configurable caller/tenant custom entity definitions safely."""

    name = "custom_detector"

    def __init__(
        self,
        definitions: Sequence[CustomEntityDefinition] = (),
        *,
        max_pattern_length: int = 512,
        regex_timeout_seconds: float = 0.05,
    ) -> None:
        self.max_pattern_length = max_pattern_length
        self.regex_timeout_seconds = regex_timeout_seconds
        self._compiled: List[Tuple[CustomEntityDefinition, List[regex.Pattern[str]]]] = []
        for definition in definitions:
            if definition.enabled:
                self._compiled.append((definition, self._compile_patterns(definition)))

    def _compile_patterns(self, definition: CustomEntityDefinition) -> List[regex.Pattern[str]]:
        flags = 0 if definition.case_sensitive else regex.IGNORECASE
        compiled_list: List[regex.Pattern[str]] = []
        for pattern in definition.patterns:
            if not pattern or len(pattern) > self.max_pattern_length:
                raise PrivacyConfigurationError(
                    f"Custom pattern for entity '{definition.entity_type}' exceeds allowed length bounds."
                )
            if _REDOS_NESTED_QUANTIFIER_RE.search(pattern):
                raise PrivacyConfigurationError(
                    f"Unsafe nested quantifier rejected in custom pattern for '{definition.entity_type}'."
                )
            try:
                compiled_list.append(regex.compile(pattern, flags=flags))
            except Exception as exc:
                raise PrivacyConfigurationError(
                    f"Invalid custom regex pattern for '{definition.entity_type}': {type(exc).__name__}"
                ) from exc
        return compiled_list

    def detect(
        self,
        text: str,
        *,
        enabled_entities: Optional[Sequence[str]] = None,
    ) -> List[EntityDetection]:
        if not text or not self._compiled:
            return []

        enabled_set = set(enabled_entities) if enabled_entities is not None else None
        detections: List[EntityDetection] = []

        for definition, patterns in self._compiled:
            _, _, base_prio, canonical_secret = get_entity_profile(definition.entity_type)
            effective_is_secret = is_secret_entity(definition) or canonical_secret
            if not effective_is_secret and enabled_set is not None and definition.entity_type not in enabled_set:
                continue

            priority = max(base_prio, 93) if effective_is_secret else max(base_prio, 70)
            category = EntityCategory.SECRET if effective_is_secret else definition.category
            sensitivity = SensitivityLevel.CRITICAL if effective_is_secret else definition.sensitivity

            for pat in patterns:
                try:
                    for m in pat.finditer(text, timeout=self.regex_timeout_seconds):
                        start, end = m.span(1) if m.lastindex and m.lastindex >= 1 else m.span(0)
                        if start < 0 or start >= end:
                            continue

                        ctx_hit = False
                        if definition.context_keywords:
                            win = context_window(
                                text,
                                start,
                                end,
                                radius=definition.context_window_chars,
                            )
                            ctx_hit = any(kw.lower() in win for kw in definition.context_keywords)
                            if definition.require_context and not ctx_hit:
                                continue

                        score = definition.confidence + (definition.context_boost if ctx_hit else 0.0)
                        detections.append(
                            EntityDetection(
                                entity_type=definition.entity_type,
                                category=category,
                                sensitivity=sensitivity,
                                start=start,
                                end=end,
                                confidence=min(1.0, score),
                                source=self.name,
                                is_secret=effective_is_secret,
                                priority=priority,
                                metadata={
                                    "custom": True,
                                    "context_boosted": ctx_hit,
                                    "placeholder_prefix": definition.placeholder_prefix,
                                },
                            )
                        )
                except TimeoutError as exc:
                    raise PrivacyDetectionError(
                        f"Custom entity regex timed out for '{definition.entity_type}'.",
                        detector=self.name,
                    ) from exc

        return detections
