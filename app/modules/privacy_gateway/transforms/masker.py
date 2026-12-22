"""Reversible placeholder masker enforcing mandatory secret redaction."""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence

from ..exceptions import PrivacyConfigurationError, PrivacyTransformationError
from ..schemas import (
    AppliedTransformation,
    EntityDetection,
    PrivacyRequestContext,
    RestorationPolicy,
    SanitizationResult,
    TransformMode,
    is_secret_entity,
)
from .placeholder_manager import RequestMappingScope
from .redactor import IrreversibleRedactor


class PlaceholderMasker:
    """Applies reversible request-scoped placeholders for non-secret entities
    and forces irreversible redaction for all secrets.
    """

    def __init__(
        self,
        *,
        redactor: Optional[IrreversibleRedactor] = None,
        enforce_secret_redaction: bool = True,
    ) -> None:
        if not enforce_secret_redaction:
            raise PrivacyConfigurationError(
                "enforce_secret_redaction cannot be disabled on PlaceholderMasker."
            )
        self.redactor = redactor or IrreversibleRedactor()
        self.enforce_secret_redaction = True

    def mask(
        self,
        text: str,
        detections: Sequence[EntityDetection],
        scope: RequestMappingScope,
        *,
        context: Optional[PrivacyRequestContext] = None,
    ) -> SanitizationResult:
        """Transform `text` using `scope`, preserving exact non-sensitive substrings."""
        if scope.is_closed:
            raise PrivacyTransformationError("Cannot mask text using a closed mapping scope.")

        if not text:
            return SanitizationResult(request_id=scope.request_id, sanitized_text=text)

        # Prevent placeholder collisions with literals already present in input text
        scope.reserve_existing_placeholders(text)

        if not detections:
            return SanitizationResult(request_id=scope.request_id, sanitized_text=text)

        ordered = sorted(detections, key=lambda d: (d.start, d.end))
        out_parts: List[str] = []
        applied: List[AppliedTransformation] = []
        counts: Dict[str, int] = {}

        orig_cursor = 0
        new_cursor = 0
        masked_count = 0
        redacted_count = 0
        has_secrets = False

        for det in ordered:
            if det.start < orig_cursor or det.end > len(text) or det.start >= det.end:
                raise PrivacyTransformationError(
                    "Invalid or overlapping span encountered during masking."
                )

            unchanged_chunk = text[orig_cursor : det.start]
            out_parts.append(unchanged_chunk)
            new_cursor += len(unchanged_chunk)

            raw_value = text[det.start : det.end]
            must_redact = is_secret_entity(det)
            if must_redact:
                replacement = self.redactor.replacement_for(det)
                applied_mode = TransformMode.REDACT
                rest_policy = RestorationPolicy.NEVER_RESTORE
                redacted_count += 1
                has_secrets = True
            else:
                replacement = scope.get_or_create_placeholder(
                    entity_type=det.entity_type,
                    category=det.category,
                    original_value=raw_value,
                    is_secret=det.is_secret,
                    placeholder_prefix=det.metadata.get("placeholder_prefix"),
                )
                applied_mode = TransformMode.MASK
                rest_policy = RestorationPolicy.ELIGIBLE
                masked_count += 1

            out_parts.append(replacement)
            trans_start = new_cursor
            trans_end = new_cursor + len(replacement)
            new_cursor = trans_end
            orig_cursor = det.end

            counts[det.entity_type] = counts.get(det.entity_type, 0) + 1
            applied.append(
                AppliedTransformation(
                    entity_type=det.entity_type,
                    category=det.category,
                    sensitivity=det.sensitivity,
                    original_start=det.start,
                    original_end=det.end,
                    transformed_start=trans_start,
                    transformed_end=trans_end,
                    replacement=replacement,
                    mode=applied_mode,
                    restoration_policy=rest_policy,
                    confidence=det.confidence,
                    source=det.source,
                    is_secret=must_redact,
                    metadata=det.metadata,
                )
            )

        out_parts.append(text[orig_cursor:])
        return SanitizationResult(
            request_id=scope.request_id,
            sanitized_text="".join(out_parts),
            detections=list(ordered),
            transformations=applied,
            entity_counts=counts,
            masked_count=masked_count,
            redacted_count=redacted_count,
            has_secrets=has_secrets,
            has_sensitive_data=bool(applied),
        )
