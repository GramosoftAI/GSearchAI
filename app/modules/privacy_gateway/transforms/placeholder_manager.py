"""Request-scoped in-memory placeholder allocation and controlled restoration primitives.

Phase 1 Security Guarantees:
1. All mappings are strictly confined to a single `RequestMappingScope` instance (no globals).
2. Secret entity types are rejected at placeholder creation time (never stored/restored).
3. Pre-existing literal tokens matching `<PREFIX_NNN>` are scanned and skipped to
   guarantee collision-free allocation and non-destructive restoration.
4. No plaintext sensitive values are included in `__repr__`, logs, or exceptions.
"""

from __future__ import annotations

import re
import secrets
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple
from uuid import uuid4

from ..detection.base import placeholder_prefix_for
from ..exceptions import PrivacyRestorationError, PrivacyTransformationError
from ..schemas import (
    CanonicalEntityType,
    EntityCategory,
    MappingEntryMetadata,
    PrivacyRequestContext,
    RestorationPolicy,
    RestorationResult,
    SECRET_ENTITY_TYPES,
)

# Matches both legacy/literal user placeholder-like tokens (<PREFIX_001>) and
# gateway-issued opaque placeholders (<PREFIX_gw_<12-hex-chars>>).
_EXISTING_PLACEHOLDER_RE = re.compile(
    r"<([A-Z][A-Z0-9_]{1,40})_(?:gw_([0-9a-f]{12})|(\d{3,}))>"
)
# Only CSPRNG-tagged opaque placeholders issued by a gateway scope are eligible for restoration.
_GATEWAY_PLACEHOLDER_RE = re.compile(r"^<([A-Z][A-Z0-9_]{1,40})_gw_[0-9a-f]{12}>$")
_REDACTED_MARKER_RE = re.compile(r"^\[REDACTED(?:_[A-Z0-9_]+)?\]$")

_CASE_INSENSITIVE_ASCII_ENTITY_TYPES = frozenset(
    {
        CanonicalEntityType.EMAIL_ADDRESS.value,
        CanonicalEntityType.IN_UPI_ID.value,
        CanonicalEntityType.IN_PAN.value,
        CanonicalEntityType.IN_GSTIN.value,
        CanonicalEntityType.IN_IFSC.value,
        CanonicalEntityType.IN_PASSPORT.value,
        CanonicalEntityType.IN_DRIVING_LICENCE.value,
    }
)
_COMPACT_SEPARATOR_ENTITY_TYPES = frozenset(
    {
        CanonicalEntityType.PHONE_NUMBER.value,
        CanonicalEntityType.CREDIT_CARD.value,
        CanonicalEntityType.IN_AADHAAR.value,
        CanonicalEntityType.BANK_ACCOUNT.value,
    }
)

RestorationAuthorizer = Callable[[str, str, Optional[PrivacyRequestContext]], bool]


class RequestMappingScope:
    """Isolated per-request in-memory store mapping placeholders <-> original PII values."""

    def __init__(
        self,
        *,
        request_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        user_id: Optional[str] = None,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> None:
        self.request_id: str = request_id or str(uuid4())
        self.tenant_id: Optional[str] = tenant_id
        self.user_id: Optional[str] = user_id
        self.session_id: Optional[str] = session_id
        self.agent_id: Optional[str] = agent_id

        self._closed: bool = False
        self._counters: Dict[str, int] = {}
        self._reserved_tokens: Set[str] = set()
        self._replayed_literal_tokens: Set[str] = set()
        self._ephemeral_secret: bytes = secrets.token_bytes(32)
        self._key_to_placeholder: Dict[Tuple[str, str], str] = {}
        self._placeholder_to_value: Dict[str, str] = {}
        self._metadata_by_placeholder: Dict[str, MappingEntryMetadata] = {}

    @property
    def ephemeral_secret(self) -> bytes:
        return self._ephemeral_secret

    @property
    def is_closed(self) -> bool:
        return self._closed

    def clear(self) -> None:
        """Erase all in-memory mappings and close this scope."""
        self._placeholder_to_value.clear()
        self._key_to_placeholder.clear()
        self._metadata_by_placeholder.clear()
        self._counters.clear()
        self._reserved_tokens.clear()
        self._replayed_literal_tokens.clear()
        self._ephemeral_secret = b""
        self._closed = True

    def reserve_existing_placeholders(self, text: str) -> None:
        """Prevent collisions and quarantine issued tokens replayed as literal input."""
        if self._closed or not text:
            return
        for m in _EXISTING_PLACEHOLDER_RE.finditer(text):
            token = m.group(0)
            self._reserved_tokens.add(token)
            if token in self._placeholder_to_value:
                # An earlier gateway token replayed in untrusted input loses restoration eligibility;
                # unlink `_key_to_placeholder` so legitimate re-occurrences allocate a fresh token.
                self._replayed_literal_tokens.add(token)
                stale_keys = [k for k, v in self._key_to_placeholder.items() if v == token]
                for key in stale_keys:
                    del self._key_to_placeholder[key]

    def normalized_key_string(self, entity_type: str, value: str) -> str:
        """Return canonical normalized lookup string for external HMAC/tokenization helpers."""
        return self._normalize_lookup_key(entity_type, value)[1]

    def _normalize_lookup_key(self, entity_type: str, value: str) -> Tuple[str, str]:
        """Build entity-specific lookup key without flattening case on names/addresses."""
        collapsed = re.sub(r"\s+", " ", value.strip())
        if entity_type in _CASE_INSENSITIVE_ASCII_ENTITY_TYPES:
            collapsed = collapsed.upper()
        elif entity_type in _COMPACT_SEPARATOR_ENTITY_TYPES:
            collapsed = re.sub(r"[\s\-()]", "", collapsed) or collapsed
        # PERSON, PHYSICAL_ADDRESS, DATE_OF_BIRTH, and custom entities preserve exact case
        return (entity_type, collapsed)

    def get_or_create_placeholder(
        self,
        *,
        entity_type: str,
        category: EntityCategory,
        original_value: str,
        is_secret: bool = False,
        placeholder_prefix: Optional[str] = None,
    ) -> str:
        """Allocate or reuse an opaque, collision-resistant placeholder for an eligible entity."""
        if self._closed:
            raise PrivacyTransformationError("Cannot allocate placeholder inside a closed scope.")
        if is_secret or category == EntityCategory.SECRET or entity_type in SECRET_ENTITY_TYPES:
            raise PrivacyTransformationError(
                "Secrets are non-maskable and cannot be stored in reversible mapping scopes."
            )
        if not original_value:
            raise PrivacyTransformationError("Cannot mask an empty value.")

        lookup_key = self._normalize_lookup_key(entity_type, original_value)
        existing = self._key_to_placeholder.get(lookup_key)
        if existing is not None:
            meta = self._metadata_by_placeholder[existing]
            meta.occurrence_count += 1
            return existing

        prefix = placeholder_prefix_for(entity_type, custom_prefix=placeholder_prefix)
        seq = self._counters.get(prefix, 0) + 1
        while True:
            opaque_nonce = secrets.token_hex(6)  # 48-bit CSPRNG token prevents literal collision/guessing
            candidate = f"<{prefix}_gw_{opaque_nonce}>"
            if candidate not in self._reserved_tokens and candidate not in self._placeholder_to_value:
                break

        self._counters[prefix] = seq
        self._reserved_tokens.add(candidate)
        self._key_to_placeholder[lookup_key] = candidate
        self._placeholder_to_value[candidate] = original_value
        self._metadata_by_placeholder[candidate] = MappingEntryMetadata(
            placeholder=candidate,
            entity_type=entity_type,
            category=category,
            restoration_policy=RestorationPolicy.ELIGIBLE,
            occurrence_count=1,
        )
        return candidate

    def metadata_list(self) -> List[MappingEntryMetadata]:
        """Return diagnostic-safe metadata records (without original sensitive values)."""
        return list(self._metadata_by_placeholder.values())

    def restore_text(
        self,
        text: str,
        *,
        request_id: str,
        tenant_id: Optional[str] = None,
        user_id: Optional[str] = None,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        allowed_placeholders: Optional[Iterable[str]] = None,
        authorizer: Optional[RestorationAuthorizer] = None,
        context: Optional[PrivacyRequestContext] = None,
    ) -> RestorationResult:
        """Default-deny controlled restoration primitive confined to this request scope.

        Enforces:
        - Scope not closed
        - Explicit callable `authorizer` callback is required (allowlist alone is denied)
        - Exact match on all 5 identities (`request_id`, `tenant_id`, `user_id`, `session_id`, `agent_id`)
        - Consistency between kwargs and `context` if provided
        - Only gateway-issued opaque tokens in this scope's metadata/value stores can restore
        - Secret entities are unconditionally denied restoration
        """
        if self._closed:
            raise PrivacyRestorationError("Mapping scope is closed or expired.")
        if authorizer is None or not callable(authorizer):
            raise PrivacyRestorationError(
                "Explicit restoration authorizer callback is required (default-deny)."
            )
        if request_id != self.request_id:
            raise PrivacyRestorationError("Cross-request placeholder restoration denied.")
        if tenant_id != self.tenant_id:
            raise PrivacyRestorationError("Cross-tenant placeholder restoration denied.")
        if user_id != self.user_id:
            raise PrivacyRestorationError("Cross-user placeholder restoration denied.")
        if session_id != self.session_id:
            raise PrivacyRestorationError("Cross-session placeholder restoration denied.")
        if agent_id != self.agent_id:
            raise PrivacyRestorationError("Cross-agent placeholder restoration denied.")

        if context is not None:
            for field_name, arg_val in (
                ("request_id", request_id),
                ("tenant_id", tenant_id),
                ("user_id", user_id),
                ("session_id", session_id),
                ("agent_id", agent_id),
            ):
                if getattr(context, field_name) != arg_val:
                    raise PrivacyRestorationError(
                        f"Restoration context {field_name} mismatch denied."
                    )

        if not text:
            return RestorationResult(request_id=self.request_id, restored_text=text)

        allowed_set = set(allowed_placeholders) if allowed_placeholders is not None else None
        restored_tokens: List[str] = []
        skipped_tokens: List[str] = []
        unauthorized_tokens: List[str] = []

        # Single-pass replacement handles ONLY CSPRNG gateway-issued tokens owned by this scope
        parts: List[str] = []
        cursor = 0
        for m in _EXISTING_PLACEHOLDER_RE.finditer(text):
            token = m.group(0)
            parts.append(text[cursor : m.start()])
            cursor = m.end()

            if token in self._replayed_literal_tokens:
                # Genuine placeholder seen later in untrusted literal input is quarantined from restoration.
                unauthorized_tokens.append(token)
                parts.append(token)
                continue

            if _REDACTED_MARKER_RE.match(token) or not _GATEWAY_PLACEHOLDER_RE.match(token):
                # Never restore redacted tokens or predictable literal placeholder-like strings
                skipped_tokens.append(token)
                parts.append(token)
                continue

            if token not in self._placeholder_to_value or token not in self._metadata_by_placeholder:
                skipped_tokens.append(token)
                parts.append(token)
                continue

            meta = self._metadata_by_placeholder[token]
            if (
                meta.placeholder != token
                or meta.category == EntityCategory.SECRET
                or meta.entity_type in SECRET_ENTITY_TYPES
                or meta.restoration_policy != RestorationPolicy.ELIGIBLE
            ):
                unauthorized_tokens.append(token)
                parts.append(token)
                continue

            if allowed_set is not None and token not in allowed_set:
                skipped_tokens.append(token)
                parts.append(token)
                continue

            try:
                decision = authorizer(token, meta.entity_type, context)
            except Exception as exc:
                raise PrivacyRestorationError(
                    f"Restoration authorizer failed closed ({type(exc).__name__})."
                ) from exc

            if decision is not True:
                unauthorized_tokens.append(token)
                parts.append(token)
                continue

            parts.append(self._placeholder_to_value[token])
            restored_tokens.append(token)

        parts.append(text[cursor:])
        return RestorationResult(
            request_id=self.request_id,
            restored_text="".join(parts),
            restored_placeholders=restored_tokens,
            skipped_placeholders=skipped_tokens,
            unauthorized_placeholders=unauthorized_tokens,
        )

    def __repr__(self) -> str:  # pragma: no cover - defensive PII safety
        return (
            f"RequestMappingScope(request_id={self.request_id!r}, "
            f"entries={len(self._placeholder_to_value)}, closed={self._closed})"
        )

    def __str__(self) -> str:  # pragma: no cover - defensive PII safety
        return self.__repr__()
