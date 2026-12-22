"""Irreversible redaction engine (mandatory for secrets; selectable for PII)."""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence

from ..detection.base import placeholder_prefix_for
from ..exceptions import PrivacyTransformationError
from ..schemas import (
    AppliedTransformation,
    EntityDetection,
    PrivacyRequestContext,
    RestorationPolicy,
    SanitizationResult,
    TransformMode,
    is_secret_entity,
)


class IrreversibleRedactor:
    """Replaces detected spans with irreversible `[REDACTED_*]` markers.

    Guarantees zero mapping retention so redacted secrets or PII cannot be restored.
    """

    def __init__(
        self,
        *,
        secret_label: str = "[REDACTED_SECRET]",
        generic_template: str = "[REDACTED_{entity_prefix}]",
    ) -> None:
        self.secret_label = secret_label
        self.generic_template = generic_template

    def replacement_for(self, detection: EntityDetection) -> str:
        """Compute non-reversible redaction token for a detection."""
        if is_secret_entity(detection):
            return self.secret_label
        prefix = placeholder_prefix_for(
            detection.entity_type,
            custom_prefix=detection.metadata.get("placeholder_prefix"),
        )
        return self.generic_template.format(entity_prefix=prefix)

    def redact(
        self,
        text: str,
        detections: Sequence[EntityDetection],
        *,
        context: Optional[PrivacyRequestContext] = None,
    ) -> SanitizationResult:
        """Apply irreversible redaction across non-overlapping sorted `detections`."""
        req_id = context.request_id if context else ""
        if not text or not detections:
            return SanitizationResult(
                request_id=req_id,
                sanitized_text=text,
                detections=list(detections),
                has_secrets=any(is_secret_entity(d) for d in detections),
                has_sensitive_data=bool(detections),
            )

        ordered = sorted(detections, key=lambda d: (d.start, d.end))
        out_parts: List[str] = []
        applied: List[AppliedTransformation] = []
        counts: Dict[str, int] = {}

        orig_cursor = 0
        new_cursor = 0
        has_secrets = False

        for det in ordered:
            if det.start < orig_cursor or det.end > len(text) or det.start >= det.end:
                raise PrivacyTransformationError(
                    "Invalid or overlapping span encountered during redaction."
                )

            prefix_text = text[orig_cursor : det.start]
            out_parts.append(prefix_text)
            new_cursor += len(prefix_text)

            marker = self.replacement_for(det)
            out_parts.append(marker)
            trans_start = new_cursor
            trans_end = new_cursor + len(marker)
            new_cursor = trans_end
            orig_cursor = det.end

            det_is_secret = is_secret_entity(det)
            if det_is_secret:
                has_secrets = True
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
                    replacement=marker,
                    mode=TransformMode.REDACT,
                    restoration_policy=RestorationPolicy.NEVER_RESTORE,
                    confidence=det.confidence,
                    source=det.source,
                    is_secret=det_is_secret,
                    metadata=det.metadata,
                )
            )

        out_parts.append(text[orig_cursor:])
        return SanitizationResult(
            request_id=req_id,
            sanitized_text="".join(out_parts),
            detections=list(ordered),
            transformations=applied,
            entity_counts=counts,
            masked_count=0,
            redacted_count=len(applied),
            has_secrets=has_secrets,
            has_sensitive_data=bool(applied),
        )
