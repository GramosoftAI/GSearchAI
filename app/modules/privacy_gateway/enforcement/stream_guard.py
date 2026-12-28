"""Phase 5 Stream Privacy Guard: handles chunk-split tokens, secrets, and abort cleanup."""

from __future__ import annotations

import logging
import re
from typing import Iterable, Optional

from ..exceptions import PrivacyGatewayError
from ..schemas import (
    PrivacyRequestContext,
    SanitizationResult,
    TrustedOutputReceipt,
)
from ..transforms.placeholder_manager import RequestMappingScope, RestorationAuthorizer
from .response_inspector import ResponseInspector

logger = logging.getLogger(__name__)

_SECRET_HINT_PREFIX_RE = re.compile(
    r"(?:sk-|pk_(?:live|test)_|gh[pou]_?|AKIA|AIza|xox[baprs]-|eyJ|Bearer\s+|Basic\s+|"
    r"postgres(?:ql)?://|mysql://|mongodb(?:\+srv)?://|redis://|-----BEGIN)",
    re.IGNORECASE,
)
_PII_HINT_TAIL_RE = re.compile(
    r"(?:\+?\d[\d\s-]{2,}|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]*|[A-Z]{2,5}\d{0,4}[A-Z]?)$"
)


class StreamPrivacyGuard:
    """Stateful streaming filter protecting WebSocket/SSE outputs chunk-by-chunk.

    Guarantees:
    - Partial gateway placeholders (e.g. ``<PER`` + ``SON_gw_1234abcd5678>``), redactions
      (``[REDAC`` + ``TED_SECRET]``), and secrets (``sk-proj-`` + ``abc...``) split across
      chunk boundaries are buffered cleanly and never leaked partially.
    - When ``hold_for_receipt=True`` (high-risk policy or restoration pending attestation),
      output is withheld until ``finalize(receipt=...)`` cryptographically validates provenance.
    - ``abort()`` drops buffered unverified tail fragments safely without disclosure.
    """

    def __init__(
        self,
        *,
        inspector: Optional[ResponseInspector] = None,
        context: Optional[PrivacyRequestContext] = None,
        sanitization: Optional[SanitizationResult] = None,
        scope: Optional[RequestMappingScope] = None,
        authorizer: Optional[RestorationAuthorizer] = None,
        allowed_placeholders: Optional[Iterable[str]] = None,
        allow_restoration: bool = False,
        hold_for_receipt: bool = False,
        scrub_leaked_pii: bool = False,
        scrub_leaked_secrets: bool = True,
        strict_unowned_placeholders: bool = True,
        max_holdback_chars: int = 256,
    ) -> None:
        self.inspector = inspector or ResponseInspector()
        self.context = context
        self.sanitization = sanitization
        self.scope = scope
        self.authorizer = authorizer
        self.allowed_placeholders = allowed_placeholders
        self.allow_restoration = allow_restoration
        self.hold_for_receipt = hold_for_receipt
        self.scrub_leaked_pii = scrub_leaked_pii
        self.scrub_leaked_secrets = scrub_leaked_secrets
        self.strict_unowned_placeholders = strict_unowned_placeholders
        self.max_holdback_chars = max(64, int(max_holdback_chars))

        self._buffer: str = ""
        self._held_full: list[str] = []
        self._emitted_raw_count: int = 0
        self._aborted: bool = False
        self._finalized: bool = False
        self.had_leaked_secrets: bool = False
        self.had_leaked_pii: bool = False
        self.untrusted_placeholders_rejected: list[str] = []
        self.provenance_verified: bool = False

    def _compute_safe_cut(self, text: str) -> int:
        """Compute index up to which `text[:cut]` cannot be part of a split token/secret."""
        n = len(text)
        if n == 0:
            return 0

        cut = n

        # 1. Hold back incomplete '<...>' gateway placeholder or HTML-like tag suffix
        last_lt = text.rfind("<")
        if last_lt != -1:
            last_gt = text.rfind(">", last_lt)
            if last_gt == -1 and (n - last_lt) <= 72:
                cut = min(cut, last_lt)

        # 2. Hold back incomplete '[REDACTED...]' bracketed marker
        last_lb = text.rfind("[")
        if last_lb != -1:
            last_rb = text.rfind("]", last_lb)
            if last_rb == -1 and (n - last_lb) <= 48:
                cut = min(cut, last_lb)

        # 3. Hold back trailing secret prefixes or partial identifiers (no whitespace break yet)
        tail_window_start = max(0, cut - self.max_holdback_chars)
        tail = text[tail_window_start:cut]

        # If a known credential prefix started in the tail window, hold from its start
        earliest_secret_pos: Optional[int] = None
        for m in _SECRET_HINT_PREFIX_RE.finditer(tail):
            abs_pos = tail_window_start + m.start()
            # Only hold if there hasn't been double newline or terminating whitespace after long token
            rest_after = text[abs_pos:cut]
            if "\n" not in rest_after and (" " not in rest_after or rest_after.lower().startswith(("bearer ", "basic "))):
                earliest_secret_pos = abs_pos
                break
        if earliest_secret_pos is not None:
            cut = min(cut, earliest_secret_pos)

        # 4. Also hold the final trailing non-whitespace token (up to 64 chars) in case a split happens
        # inside a PAN, Aadhaar, card number, email, URL, or secret without a prefix match yet
        if cut > 0 and not text[cut - 1].isspace():
            ws_idx = -1
            for idx in range(cut - 1, max(-1, cut - 65), -1):
                if text[idx].isspace():
                    ws_idx = idx
                    break
            trailing_word = text[ws_idx + 1 : cut]
            if ws_idx >= 0 and len(trailing_word) <= 64:
                # Hold trailing token only if it looks alphanumeric/symbol-bearing (not plain lowercase prose)
                if any(ch.isdigit() or ch in "@_-/:.=+" for ch in trailing_word) or trailing_word.isupper():
                    cut = min(cut, ws_idx + 1)
            elif ws_idx == -1 and cut <= 64:
                # Entire buffer so far is a single unbroken token <= 64 chars
                if any(ch.isdigit() or ch in "@_-/:.=+<[" for ch in text[:cut]) or text[:cut].isupper():
                    cut = 0

        # Check multi-part numeric sequences with spaces/dashes at end (phone / Aadhaar / card: "1234 5678 ")
        pii_match = _PII_HINT_TAIL_RE.search(text[:cut])
        if pii_match and (cut - pii_match.start()) <= 32:
            cut = min(cut, pii_match.start())

        return max(0, cut)

    def _transform_segment(
        self,
        segment: str,
        *,
        allow_restore: bool,
    ) -> str:
        """Transform a safe complete segment (scrub leaks, reject unowned tokens, optional restore)."""
        if not segment:
            return ""

        clean_seg, rejected = self.inspector.validate_and_neutralize_placeholders(
            segment,
            sanitization=self.sanitization,
            scope=self.scope,
            strict_unowned=self.strict_unowned_placeholders,
        )
        if rejected:
            self.untrusted_placeholders_rejected.extend(rejected)

        scrubbed, had_secrets, had_pii, _, _ = self.inspector.scrub_response_leaks(
            clean_seg,
            context=self.context,
            scrub_leaked_secrets=self.scrub_leaked_secrets,
            scrub_leaked_pii=self.scrub_leaked_pii,
        )
        if had_secrets:
            self.had_leaked_secrets = True
        if had_pii:
            self.had_leaked_pii = True

        if allow_restore and not self.hold_for_receipt:
            if self.scope is not None and self.authorizer is not None and self.context is not None:
                res = self.inspector.gateway.restore(
                    scrubbed,
                    self.scope,
                    context=self.context,
                    allowed_placeholders=self.allowed_placeholders,
                    authorizer=self.authorizer,
                )
                return res.restored_text
        return scrubbed

    def process_delta(self, delta: str) -> str:
        """Feed a streamed delta chunk and return the safe emit-ready string (may be empty)."""
        if self._aborted:
            raise PrivacyGatewayError("Cannot process delta after StreamPrivacyGuard.abort().")
        if self._finalized:
            raise PrivacyGatewayError("Cannot process delta after StreamPrivacyGuard.finalize().")
        if not delta:
            return ""

        self._held_full.append(delta)
        self._emitted_raw_count += len(delta)
        if self.hold_for_receipt:
            return ""

        self._buffer += delta
        cut = self._compute_safe_cut(self._buffer)
        if cut <= 0:
            return ""

        ready = self._buffer[:cut]
        self._buffer = self._buffer[cut:]
        return self._transform_segment(
            ready,
            allow_restore=bool(self.allow_restoration and not self.hold_for_receipt),
        )

    def finalize(self, *, receipt: Optional[TrustedOutputReceipt] = None) -> str:
        """Flush buffered tail and run final inspection / attested restoration."""
        if self._aborted:
            return ""
        if self._finalized:
            return ""
        self._finalized = True

        if self.hold_for_receipt:
            full_raw = "".join(self._held_full)
            self._held_full.clear()
            self._buffer = ""
            result = self.inspector.inspect_text(
                full_raw,
                context=self.context,
                sanitization=self.sanitization,
                receipt=receipt,
                scope=self.scope,
                authorizer=self.authorizer,
                allowed_placeholders=self.allowed_placeholders,
                allow_restoration=self.allow_restoration,
                scrub_leaked_pii=self.scrub_leaked_pii,
                scrub_leaked_secrets=self.scrub_leaked_secrets,
                strict_unowned_placeholders=self.strict_unowned_placeholders,
                fail_closed_on_error=True,
            )
            self.had_leaked_secrets = self.had_leaked_secrets or result.had_leaked_secrets
            self.had_leaked_pii = self.had_leaked_pii or result.had_leaked_pii
            self.untrusted_placeholders_rejected.extend(result.untrusted_placeholders_rejected)
            self.provenance_verified = result.provenance_verified
            return result.inspected_text

        tail = self._buffer
        self._buffer = ""
        if receipt is not None and self.allow_restoration and self.context and self.sanitization:
            full_raw = "".join(self._held_full)
            self.inspector.gateway.bind_restoration_output(
                full_raw,
                sanitization=self.sanitization,
                receipt=receipt,
                context=self.context,
            )
            self.provenance_verified = True
        self._held_full.clear()

        return self._transform_segment(
            tail,
            allow_restore=bool(self.allow_restoration),
        )

    def abort(self) -> None:
        """Drop all unverified buffered tokens cleanly on error or cancellation."""
        self._aborted = True
        self._buffer = ""
        self._held_full.clear()
