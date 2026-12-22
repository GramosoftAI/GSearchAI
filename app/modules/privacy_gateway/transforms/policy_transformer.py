"""Policy-driven transformation executor supporting all Phase 2 PolicyActions."""

from __future__ import annotations

from datetime import datetime
import hashlib
import hmac
import re
from typing import Dict, List, Optional, Sequence, Tuple

from ..crypto import EnvelopeCryptoService
from ..detection.base import placeholder_prefix_for
from ..exceptions import PrivacyTransformationError
from ..mapping.repository import PersistentMappingInput
from ..policy.schemas import PolicyAction, PolicyDecision
from ..schemas import (
    AppliedTransformation,
    CanonicalEntityType,
    EntityDetection,
    PrivacyRequestContext,
    RestorationPolicy,
    SanitizationResult,
    TransformMode,
    is_secret_entity,
)
from .placeholder_manager import RequestMappingScope
from .redactor import IrreversibleRedactor

_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")


def generalize_value(entity_type: str, raw_value: str, custom_prefix: Optional[str] = None) -> str:
    """Apply irreversible, format-aware generalization without retaining raw values."""
    prefix = placeholder_prefix_for(entity_type, custom_prefix=custom_prefix)
    if entity_type == CanonicalEntityType.DATE_OF_BIRTH.value:
        m = _YEAR_RE.search(raw_value)
        if m:
            decade = (int(m.group(1)) // 10) * 10
            return f"[DOB_DECADE_{decade}s]"
        return "[DATE_OF_BIRTH_GENERALIZED]"

    if entity_type in (
        CanonicalEntityType.PHONE_NUMBER.value,
        CanonicalEntityType.CREDIT_CARD.value,
        CanonicalEntityType.BANK_ACCOUNT.value,
    ):
        digits = re.sub(r"\D", "", raw_value)
        if len(digits) >= 8:
            return f"[{prefix}_LAST4_{digits[-4:]}]"
        return f"[GENERALIZED_{prefix}]"

    if entity_type == CanonicalEntityType.EMAIL_ADDRESS.value and "@" in raw_value:
        domain = raw_value.rsplit("@", 1)[1].strip().lower()
        if domain and len(domain) <= 64 and " " not in domain:
            return f"[EMAIL_DOMAIN:{domain}]"
        return "[GENERALIZED_EMAIL]"

    return f"[GENERALIZED_{prefix}]"


class PolicyAwareTransformer:
    """Applies deterministic per-entity `PolicyDecision` outcomes cleanly."""

    def __init__(
        self,
        *,
        redactor: IrreversibleRedactor,
        crypto: Optional[EnvelopeCryptoService] = None,
    ) -> None:
        self.redactor = redactor
        self.crypto = crypto

    def apply(
        self,
        text: str,
        detections: Sequence[EntityDetection],
        decisions: Sequence[PolicyDecision],
        scope: RequestMappingScope,
        *,
        context: PrivacyRequestContext,
        ephemeral_token_secret: Optional[bytes] = None,
    ) -> Tuple[SanitizationResult, List[PersistentMappingInput]]:
        """Execute masking, redaction, tokenization, generalization, or explicit allow.

        Returns `(SanitizationResult, persistent_entries)` where `persistent_entries` contains ONLY
        non-secret `MASK`-action entries for optional encrypted DB persistence.
        """
        if scope.is_closed:
            raise PrivacyTransformationError("Cannot transform text using a closed mapping scope.")
        if len(detections) != len(decisions):
            raise PrivacyTransformationError("Detection/decision cardinality mismatch.")

        scope.reserve_existing_placeholders(text)
        if not text or not detections:
            return SanitizationResult(request_id=scope.request_id, sanitized_text=text), []

        out_parts: List[str] = []
        applied: List[AppliedTransformation] = []
        counts: Dict[str, int] = {}
        persistent_by_placeholder: Dict[str, PersistentMappingInput] = {}

        orig_cursor = 0
        new_cursor = 0
        masked_count = 0
        redacted_count = 0
        has_secrets = False

        for det, dec in zip(detections, decisions):
            if det.start < orig_cursor or det.end > len(text) or det.start >= det.end:
                raise PrivacyTransformationError("Invalid or overlapping span encountered.")
            if dec.start != det.start or dec.end != det.end:
                raise PrivacyTransformationError("Decision span mismatch against detection.")

            unchanged_chunk = text[orig_cursor : det.start]
            out_parts.append(unchanged_chunk)
            new_cursor += len(unchanged_chunk)

            raw_value = text[det.start : det.end]
            must_redact = is_secret_entity(det)
            if must_redact:
                has_secrets = True

            # Mandatory invariant: secrets ALWAYS resolve to irreversible REDACT
            eff_action = PolicyAction.REDACT if must_redact else dec.action

            if eff_action == PolicyAction.REDACT:
                replacement = self.redactor.replacement_for(det)
                applied_mode = TransformMode.REDACT
                rest_policy = RestorationPolicy.NEVER_RESTORE
                redacted_count += 1
            elif eff_action == PolicyAction.MASK:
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

                norm_str = scope.normalized_key_string(det.entity_type, raw_value)
                existing_p = persistent_by_placeholder.get(replacement)
                if existing_p is not None:
                    persistent_by_placeholder[replacement] = PersistentMappingInput(
                        placeholder=replacement,
                        original_value=existing_p.original_value,
                        normalized_lookup_key=norm_str,
                        entity_type=det.entity_type,
                        category=det.category,
                        sensitivity=det.sensitivity,
                        occurrence_count=existing_p.occurrence_count + 1,
                    )
                else:
                    persistent_by_placeholder[replacement] = PersistentMappingInput(
                        placeholder=replacement,
                        original_value=raw_value,
                        normalized_lookup_key=norm_str,
                        entity_type=det.entity_type,
                        category=det.category,
                        sensitivity=det.sensitivity,
                        occurrence_count=1,
                    )
            elif eff_action == PolicyAction.TOKENIZE:
                replacement = self._tokenize_value(
                    det=det,
                    raw_value=raw_value,
                    scope=scope,
                    context=context,
                    dec=dec,
                    ephemeral_token_secret=ephemeral_token_secret,
                )
                applied_mode = TransformMode.TOKENIZE
                rest_policy = RestorationPolicy.NEVER_RESTORE
                redacted_count += 1
            elif eff_action == PolicyAction.GENERALIZE:
                replacement = generalize_value(
                    det.entity_type,
                    raw_value,
                    custom_prefix=det.metadata.get("placeholder_prefix"),
                )
                applied_mode = TransformMode.GENERALIZE
                rest_policy = RestorationPolicy.NEVER_RESTORE
                redacted_count += 1
            elif eff_action == PolicyAction.ALLOW:
                replacement = raw_value
                applied_mode = TransformMode.ALLOW
                rest_policy = RestorationPolicy.NEVER_RESTORE
            else:
                raise PrivacyTransformationError(
                    f"Blocking policy action '{eff_action.value}' reached transform stage."
                )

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
                    policy_id=dec.winning_policy_id,
                    policy_version=dec.winning_policy_version,
                    metadata=det.metadata,
                )
            )

        out_parts.append(text[orig_cursor:])
        res = SanitizationResult(
            request_id=scope.request_id,
            sanitized_text="".join(out_parts),
            detections=list(detections),
            transformations=applied,
            entity_counts=counts,
            masked_count=masked_count,
            redacted_count=redacted_count,
            has_secrets=has_secrets,
            has_sensitive_data=bool(applied),
        )
        return res, list(persistent_by_placeholder.values())

    def _tokenize_value(
        self,
        *,
        det: EntityDetection,
        raw_value: str,
        scope: RequestMappingScope,
        context: PrivacyRequestContext,
        dec: PolicyDecision,
        ephemeral_token_secret: Optional[bytes],
    ) -> str:
        norm_val = scope.normalized_key_string(det.entity_type, raw_value)
        tenant_ref = str(context.tenant_id or "__no_tenant__")
        scope_ref = (
            dec.token_scope
            or context.token_scope
            or (f"user:{context.user_id}" if context.user_id else None)
            or (f"session:{context.session_id}" if context.session_id else None)
            or f"req:{context.request_id}"
        )
        custom_prefix = det.metadata.get("placeholder_prefix")
        if self.crypto is not None and self.config_has_key():
            return self.crypto.scoped_tokenize(
                entity_type=det.entity_type,
                normalized_value=norm_val,
                tenant_id=tenant_ref,
                token_scope=scope_ref,
                custom_prefix=custom_prefix,
            )
        # Fallback within ephemeral scope using CSPRNG-seeded HMAC (zero cross-request linkage)
        key_bytes = ephemeral_token_secret or scope.ephemeral_secret
        msg = f"t={tenant_ref}|scope={scope_ref}|e={det.entity_type}|v={norm_val}".encode("utf-8")
        digest = hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()[:12].upper()
        prefix = placeholder_prefix_for(det.entity_type, custom_prefix=custom_prefix)
        return f"<{prefix}_TOK_{digest}>"

    def config_has_key(self) -> bool:
        if self.crypto is None:
            return False
        raw = self.crypto.config.resolve_key_material(self.crypto.active_key_id)
        return bool(raw and len(raw) >= 32)
