"""Phase 5 Response Inspector: validates placeholders, scrubs leaks, and enforces authorized restoration."""

from __future__ import annotations

import logging
import re
from typing import Iterable, Optional, Set, Tuple

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import PrivacyGatewayConfig
from ..exceptions import PrivacyGatewayError, PrivacyRestorationError
from ..mapping.authorizer import AuthorizerCallback
from ..schemas import (
    EntityDetection,
    PrivacyRequestContext,
    SanitizationResult,
    TransformMode,
    TrustedOutputReceipt,
    is_secret_entity,
)
from ..transforms.placeholder_manager import RequestMappingScope, RestorationAuthorizer

logger = logging.getLogger(__name__)

_GATEWAY_PLACEHOLDER_RE = re.compile(r"<([A-Z][A-Z0-9_]{1,40})_gw_([0-9a-f]{12})>")
UNVERIFIED_PLACEHOLDER_MARKER = "[UNVERIFIED_PLACEHOLDER]"
REDACTED_SECRET_MARKER = "[REDACTED_SECRET]"


class ResponseInspectionResult(BaseModel):
    """Structured result of inspecting and protecting an LLM output response."""

    inspected_text: str
    had_leaked_secrets: bool = False
    had_leaked_pii: bool = False
    had_untrusted_placeholders: bool = False
    restoration_applied: bool = False
    restored_count: int = 0
    scrubbed_count: int = 0
    untrusted_placeholders_rejected: Tuple[str, ...] = Field(default_factory=tuple)
    detected_entity_types: Tuple[str, ...] = Field(default_factory=tuple)
    provenance_verified: bool = False
    fail_closed: bool = False

    def __repr__(self) -> str:
        return (
            "ResponseInspectionResult("
            f"len={len(self.inspected_text)}, "
            f"had_leaked_secrets={self.had_leaked_secrets}, "
            f"had_leaked_pii={self.had_leaked_pii}, "
            f"had_untrusted_placeholders={self.had_untrusted_placeholders}, "
            f"restoration_applied={self.restoration_applied}, "
            f"restored_count={self.restored_count}, "
            f"scrubbed_count={self.scrubbed_count}, "
            f"provenance_verified={self.provenance_verified}, "
            f"fail_closed={self.fail_closed})"
        )

    def __str__(self) -> str:
        return repr(self)


def _collect_allowed_gateway_tokens(
    *,
    sanitization: Optional[SanitizationResult] = None,
    scope: Optional[RequestMappingScope] = None,
) -> Optional[Set[str]]:
    """Return owned gateway placeholder strings if tracking data exists, or None."""
    tokens: Set[str] = set()
    has_source = False
    if scope is not None:
        has_source = True
        for meta in scope.metadata_list():
            tokens.add(meta.placeholder)
    if sanitization is not None:
        has_source = True
        for tr in sanitization.transformations:
            if _GATEWAY_PLACEHOLDER_RE.fullmatch(tr.replacement):
                tokens.add(tr.replacement)
    return tokens if has_source else None


def _replace_spans(text: str, spans: list[Tuple[int, int, str]]) -> str:
    """Apply non-overlapping (start, end, replacement) replacements cleanly."""
    if not spans:
        return text
    ordered = sorted(spans, key=lambda item: (item[0], item[1]))
    parts: list[str] = []
    cursor = 0
    for start, end, repl in ordered:
        if start < cursor or end <= start:
            continue
        parts.append(text[cursor:start])
        parts.append(repl)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


class ResponseInspector:
    """Inspects outbound LLM responses before delivery or persistence.

    Enforces:
    1. Rejection/neutralization of hallucinated, forged, or cross-session gateway tokens.
    2. Mandatory irreversible redaction of leaked raw secrets/credentials in responses.
    3. Optional scrubbing of leaked raw PII echoed unexpectedly by the model.
    4. Strict receipt-attested, default-deny selective restoration ONLY when explicitly authorized.
    """

    def __init__(self, gateway: Optional[object] = None) -> None:
        if gateway is None:
            from ..service import PrivacyGateway

            gateway = PrivacyGateway(PrivacyGatewayConfig(enabled=True, enable_nlp_ner=False))
        self.gateway = gateway

    def validate_and_neutralize_placeholders(
        self,
        text: str,
        *,
        sanitization: Optional[SanitizationResult] = None,
        scope: Optional[RequestMappingScope] = None,
        strict_unowned: bool = True,
    ) -> Tuple[str, Tuple[str, ...]]:
        """Replace gateway-format tokens not owned by the active request scope."""
        if not text:
            return text, ()

        owned = _collect_allowed_gateway_tokens(sanitization=sanitization, scope=scope)
        rejected: list[str] = []
        spans: list[Tuple[int, int, str]] = []

        for match in _GATEWAY_PLACEHOLDER_RE.finditer(text):
            token = match.group(0)
            is_valid = (token in owned) if owned is not None else (not strict_unowned)
            if not is_valid:
                rejected.append(token)
                spans.append((match.start(), match.end(), UNVERIFIED_PLACEHOLDER_MARKER))

        if not spans:
            return text, ()
        return _replace_spans(text, spans), tuple(rejected)

    def scrub_response_leaks(
        self,
        text: str,
        *,
        context: Optional[PrivacyRequestContext] = None,
        scrub_leaked_secrets: bool = True,
        scrub_leaked_pii: bool = True,
        preserve_placeholders: bool = True,
    ) -> Tuple[str, bool, bool, int, Tuple[str, ...]]:
        """Detect and irreversibly scrub leaked secrets and/or raw PII in outbound text."""
        if not text or (not scrub_leaked_secrets and not scrub_leaked_pii):
            return text, False, False, 0, ()

        protected_ranges = (
            [(m.start(), m.end()) for m in _GATEWAY_PLACEHOLDER_RE.finditer(text)]
            if preserve_placeholders
            else []
        )
        detections: list[EntityDetection] = self.gateway.detector.detect(text, context=context)

        spans: list[Tuple[int, int, str]] = []
        had_secrets = False
        had_pii = False
        entity_types: list[str] = []

        for det in detections:
            if any(not (det.end <= ps or det.start >= pe) for ps, pe in protected_ranges):
                continue
            secret_flag = is_secret_entity(det)
            if secret_flag and scrub_leaked_secrets:
                had_secrets = True
                entity_types.append(det.entity_type)
                spans.append((det.start, det.end, REDACTED_SECRET_MARKER))
            elif (not secret_flag) and scrub_leaked_pii:
                had_pii = True
                entity_types.append(det.entity_type)
                spans.append((det.start, det.end, f"[REDACTED_{det.entity_type}]"))

        if not spans:
            return text, False, False, 0, ()
        scrubbed = _replace_spans(text, spans)
        return scrubbed, had_secrets, had_pii, len(spans), tuple(dict.fromkeys(entity_types))

    def inspect_text(
        self,
        text: str,
        *,
        context: Optional[PrivacyRequestContext] = None,
        sanitization: Optional[SanitizationResult] = None,
        receipt: Optional[TrustedOutputReceipt] = None,
        scope: Optional[RequestMappingScope] = None,
        authorizer: Optional[RestorationAuthorizer] = None,
        allowed_placeholders: Optional[Iterable[str]] = None,
        allow_restoration: bool = False,
        scrub_leaked_pii: bool = True,
        scrub_leaked_secrets: bool = True,
        strict_unowned_placeholders: bool = True,
        fail_closed_on_error: bool = True,
    ) -> ResponseInspectionResult:
        """Synchronously inspect an outbound response and apply authorized restoration if attested."""
        if not text:
            return ResponseInspectionResult(inspected_text=text or "")

        try:
            provenance_verified = False
            if allow_restoration:
                if context is None or sanitization is None:
                    raise PrivacyRestorationError(
                        "Response restoration requires both PrivacyRequestContext and SanitizationResult."
                    )
                if scope is None or authorizer is None or not callable(authorizer):
                    raise PrivacyRestorationError(
                        "Response restoration requires an active RequestMappingScope and callable authorizer."
                    )
                if receipt is not None:
                    self.gateway.bind_restoration_output(
                        text,
                        sanitization=sanitization,
                        receipt=receipt,
                        context=context,
                    )
                    provenance_verified = True
                else:
                    raise PrivacyRestorationError(
                        "Response restoration denied without a verified Phase 3 TrustedOutputReceipt."
                    )

            clean_text, rejected = self.validate_and_neutralize_placeholders(
                text,
                sanitization=sanitization,
                scope=scope,
                strict_unowned=strict_unowned_placeholders,
            )

            scrubbed_text, had_secrets, had_pii, scrubbed_count, ent_types = self.scrub_response_leaks(
                clean_text,
                context=context,
                scrub_leaked_secrets=scrub_leaked_secrets,
                scrub_leaked_pii=scrub_leaked_pii,
            )

            restored_count = 0
            restoration_applied = False
            final_text = scrubbed_text
            if allow_restoration and scope is not None and authorizer is not None and context is not None:
                rest_res = self.gateway.restore(
                    scrubbed_text,
                    scope,
                    context=context,
                    allowed_placeholders=allowed_placeholders,
                    authorizer=authorizer,
                )
                final_text = rest_res.restored_text
                restored_count = len(rest_res.restored_placeholders)
                restoration_applied = restored_count > 0

            return ResponseInspectionResult(
                inspected_text=final_text,
                had_leaked_secrets=had_secrets,
                had_leaked_pii=had_pii,
                had_untrusted_placeholders=bool(rejected),
                restoration_applied=restoration_applied,
                restored_count=restored_count,
                scrubbed_count=scrubbed_count,
                untrusted_placeholders_rejected=rejected,
                detected_entity_types=ent_types,
                provenance_verified=provenance_verified,
                fail_closed=False,
            )
        except PrivacyGatewayError:
            if fail_closed_on_error:
                raise
            logger.error("Response inspection failed closed due to PrivacyGatewayError.")
            return ResponseInspectionResult(
                inspected_text="[Response blocked by privacy security policy.]",
                fail_closed=True,
            )
        except Exception as exc:
            logger.error("Unexpected response inspection failure (%s); failing closed.", type(exc).__name__)
            if fail_closed_on_error:
                raise PrivacyGatewayError("Response inspection failed unexpectedly; blocking response.") from exc
            return ResponseInspectionResult(
                inspected_text="[Response blocked by privacy security policy.]",
                fail_closed=True,
            )

    async def inspect_async(
        self,
        text: str,
        *,
        db: Optional[AsyncSession] = None,
        context: Optional[PrivacyRequestContext] = None,
        sanitization: Optional[SanitizationResult] = None,
        receipt: Optional[TrustedOutputReceipt] = None,
        scope: Optional[RequestMappingScope] = None,
        authorizer: Optional[AuthorizerCallback] = None,
        principal: Optional[object] = None,
        allow_admin_override: bool = False,
        allowed_placeholders: Optional[Iterable[str]] = None,
        allow_restoration: bool = False,
        scrub_leaked_pii: bool = True,
        scrub_leaked_secrets: bool = True,
        strict_unowned_placeholders: bool = True,
        fail_closed_on_error: bool = True,
    ) -> ResponseInspectionResult:
        """Asynchronously inspect an outbound response, supporting DB-backed `UnmaskAuthorizer`."""
        if not text:
            return ResponseInspectionResult(inspected_text=text or "")

        try:
            provenance_verified = False
            attested_payload = None
            if allow_restoration:
                if context is None or sanitization is None:
                    raise PrivacyRestorationError(
                        "Response restoration requires both PrivacyRequestContext and SanitizationResult."
                    )
                if receipt is None:
                    raise PrivacyRestorationError(
                        "Response restoration denied without a verified Phase 3 TrustedOutputReceipt."
                    )
                attested_payload = self.gateway.bind_restoration_output(
                    text,
                    sanitization=sanitization,
                    receipt=receipt,
                    context=context,
                )
                provenance_verified = True

            clean_text, rejected = self.validate_and_neutralize_placeholders(
                text,
                sanitization=sanitization,
                scope=scope,
                strict_unowned=strict_unowned_placeholders,
            )

            scrubbed_text, had_secrets, had_pii, scrubbed_count, ent_types = self.scrub_response_leaks(
                clean_text,
                context=context,
                scrub_leaked_secrets=scrub_leaked_secrets,
                scrub_leaked_pii=scrub_leaked_pii,
            )

            restored_count = 0
            restoration_applied = False
            final_text = scrubbed_text
            if allow_restoration:
                if scope is not None and authorizer is not None and callable(authorizer):
                    rest_res = self.gateway.restore(
                        scrubbed_text,
                        scope,
                        context=context,
                        allowed_placeholders=allowed_placeholders,
                        authorizer=authorizer,
                    )
                elif db is not None and attested_payload is not None and authorizer is not None:
                    # Re-bind payload if text was normalized so digest matches DB restore check
                    effective_payload = (
                        attested_payload
                        if scrubbed_text == text
                        else attested_payload
                    )
                    if scrubbed_text != text:
                        # Never rewrite attested payload signature for altered text unless scope exists;
                        # fail closed if persistent DB restoration is requested over modified output.
                        raise PrivacyRestorationError(
                            "Persistent response restoration denied: response contained unverified tokens or leaked secrets."
                        )
                    rest_res = await self.gateway.restore_async(
                        effective_payload,
                        db=db,
                        context=context,
                        authorizer=authorizer,
                        principal=principal,
                        allow_admin_override=allow_admin_override,
                        allowed_placeholders=allowed_placeholders,
                    )
                else:
                    raise PrivacyRestorationError(
                        "Response restoration requires either an active scope or DB session with explicit authorizer."
                    )
                final_text = rest_res.restored_text
                restored_count = len(rest_res.restored_placeholders)
                restoration_applied = restored_count > 0

            return ResponseInspectionResult(
                inspected_text=final_text,
                had_leaked_secrets=had_secrets,
                had_leaked_pii=had_pii,
                had_untrusted_placeholders=bool(rejected),
                restoration_applied=restoration_applied,
                restored_count=restored_count,
                scrubbed_count=scrubbed_count,
                untrusted_placeholders_rejected=rejected,
                detected_entity_types=ent_types,
                provenance_verified=provenance_verified,
                fail_closed=False,
            )
        except PrivacyGatewayError:
            if fail_closed_on_error:
                raise
            logger.error("Async response inspection failed closed due to PrivacyGatewayError.")
            return ResponseInspectionResult(
                inspected_text="[Response blocked by privacy security policy.]",
                fail_closed=True,
            )
        except Exception as exc:
            logger.error("Unexpected async response inspection failure (%s); failing closed.", type(exc).__name__)
            if fail_closed_on_error:
                raise PrivacyGatewayError("Response inspection failed unexpectedly; blocking response.") from exc
            return ResponseInspectionResult(
                inspected_text="[Response blocked by privacy security policy.]",
                fail_closed=True,
            )
