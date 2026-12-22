"""Default-deny Restoration Authorizer & Persistent Unmasking Engine (Phase 2).

Integrates directly with GSearchAI's existing Tenant/User identity contracts
(`User.is_active`, `User.is_admin`, `User.tenant_id`, and `PrivacyRequestContext`)
without creating a parallel identity store.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Callable, Dict, Iterable, List, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from ..audit import PrivacyAuditService
from ..config import PrivacyGatewayConfig
from ..crypto import EnvelopeCryptoService
from ..exceptions import PrivacyCryptoError, PrivacyRestorationError
from ..models import PrivacyMappingEntryModel, PrivacyMappingSessionModel
from ..schemas import (
    EntityCategory,
    PrivacyRequestContext,
    RestorationPolicy,
    RestorationResult,
    SECRET_ENTITY_TYPES,
)
from .repository import PersistentMappingRepository, _ensure_utc

_GATEWAY_PLACEHOLDER_RE = re.compile(r"<([A-Z][A-Z0-9_]{1,40})_gw_[0-9a-f]{12}>")
_ANY_TOKEN_RE = re.compile(r"<([A-Z][A-Z0-9_]{1,40})_(?:gw_([0-9a-f]{12})|(\d{3,}))>")
_REDACTED_MARKER_RE = re.compile(r"^\[REDACTED(?:_[A-Z0-9_]+)?\]$")

AuthorizerCallback = Callable[[str, str, PrivacyRequestContext], bool]


@dataclass(frozen=True)
class RestorationPrincipal:
    """Adapter wrapping GSearchAI `User` ORM or authenticated request principal."""

    user_id: str
    tenant_id: str
    is_active: bool = True
    is_admin: bool = False

    @classmethod
    def from_user(cls, user: object) -> "RestorationPrincipal":
        uid = getattr(user, "id", None)
        tid = getattr(user, "tenant_id", None)
        if not uid or not tid:
            raise PrivacyRestorationError("Authenticated principal missing user_id or tenant_id.")
        return cls(
            user_id=str(uid),
            tenant_id=str(tid),
            is_active=bool(getattr(user, "is_active", True)),
            is_admin=bool(getattr(user, "is_admin", False) or getattr(user, "role", "") == "admin"),
        )


class UnmaskAuthorizer:
    """Default-deny authorization & authenticated decryption gate for persistent mappings."""

    def __init__(
        self,
        config: PrivacyGatewayConfig,
        *,
        repository: Optional[PersistentMappingRepository] = None,
        crypto: Optional[EnvelopeCryptoService] = None,
        audit_service: Optional[PrivacyAuditService] = None,
    ) -> None:
        self.config = config
        self.crypto = crypto or EnvelopeCryptoService(config)
        self.repository = repository or PersistentMappingRepository(config, self.crypto)
        self.audit = audit_service or PrivacyAuditService()

    def _validate_principal(
        self,
        principal: Optional[object],
        context: PrivacyRequestContext,
    ) -> Optional[RestorationPrincipal]:
        if principal is None:
            return None
        resolved = (
            principal
            if isinstance(principal, RestorationPrincipal)
            else RestorationPrincipal.from_user(principal)
        )
        if not resolved.is_active:
            raise PrivacyRestorationError("Inactive user principal is denied restoration.")
        if not context.tenant_id or str(resolved.tenant_id) != str(context.tenant_id):
            raise PrivacyRestorationError("Principal tenant mismatch denied restoration.")
        if context.user_id is not None and str(resolved.user_id) != str(context.user_id):
            if not resolved.is_admin:
                raise PrivacyRestorationError("Non-admin principal cannot act for another user.")
        return resolved

    async def restore_from_db(
        self,
        db: AsyncSession,
        *,
        text: str,
        context: PrivacyRequestContext,
        authorizer: Optional[AuthorizerCallback] = None,
        principal: Optional[object] = None,
        allow_admin_override: bool = False,
        allowed_placeholders: Optional[Iterable[str]] = None,
        now: Optional[datetime] = None,
    ) -> RestorationResult:
        """Verify authorization, scope, ownership, TTL, revocation, replay & GCM auth before restoring."""
        if context is None or not context.tenant_id:
            raise PrivacyRestorationError("Restoration requires tenant_id in PrivacyRequestContext.")

        # DEFAULT DENY: possession of placeholders or allowlist alone NEVER grants restoration
        if authorizer is None or not callable(authorizer):
            await self._try_audit(
                db,
                context=context,
                event_type="restoration_denied",
                outcome="denied",
                details={"reason": "missing_authorizer"},
            )
            raise PrivacyRestorationError(
                "Explicit restoration authorizer callback is required (default-deny)."
            )

        resolved_principal = self._validate_principal(principal, context)
        if not text:
            return RestorationResult(request_id=context.request_id, restored_text=text)

        ts_now = _ensure_utc(now or datetime.now(timezone.utc))
        candidate_tokens = list({m.group(0) for m in _GATEWAY_PLACEHOLDER_RE.finditer(text)})
        session_row, entries_map = await self.repository.fetch_session_and_entries(
            db,
            tenant_id=context.tenant_id,
            request_id=context.request_id,
            placeholders=candidate_tokens,
        )

        if candidate_tokens and session_row is None:
            await self._try_audit(
                db,
                context=context,
                event_type="restoration_denied",
                outcome="denied",
                details={"reason": "missing_or_unauthorized_session"},
            )
            raise PrivacyRestorationError("Mapping session does not exist or belongs to another tenant/request.")

        session_dek: Optional[bytes] = None
        if session_row is not None:
            self._validate_session_for_restore(
                session_row,
                context=context,
                principal=resolved_principal,
                allow_admin_override=allow_admin_override,
                now=ts_now,
            )
            try:
                _, session_dek = self.crypto.unwrap_dek(
                    session_row.wrapped_dek,
                    tenant_id=str(session_row.tenant_id),
                    session_ref=session_row.request_id,
                    expected_key_id=session_row.key_id,
                )
            except PrivacyCryptoError as exc:
                await self._try_audit(
                    db,
                    context=context,
                    event_type="restoration_denied",
                    outcome="denied",
                    details={"reason": "dek_authentication_failed"},
                )
                raise PrivacyRestorationError(
                    "Session DEK integrity verification failed during restoration."
                ) from exc

        allowed_set = set(allowed_placeholders) if allowed_placeholders is not None else None
        restored_tokens: List[str] = []
        skipped_tokens: List[str] = []
        unauthorized_tokens: List[str] = []
        decrypted_cache: Dict[str, str] = {}

        parts: List[str] = []
        cursor = 0
        for m in _ANY_TOKEN_RE.finditer(text):
            token = m.group(0)
            parts.append(text[cursor : m.start()])
            cursor = m.end()

            if _REDACTED_MARKER_RE.match(token) or not _GATEWAY_PLACEHOLDER_RE.fullmatch(token):
                skipped_tokens.append(token)
                parts.append(token)
                continue

            entry = entries_map.get(token)
            if entry is None:
                skipped_tokens.append(token)
                parts.append(token)
                continue

            if not self._entry_eligible_for_restore(entry, context=context, now=ts_now):
                unauthorized_tokens.append(token)
                parts.append(token)
                continue

            if allowed_set is not None and token not in allowed_set:
                skipped_tokens.append(token)
                parts.append(token)
                continue

            try:
                authorized = authorizer(token, entry.entity_type, context)
            except Exception as exc:
                await self._try_audit(
                    db,
                    context=context,
                    event_type="restoration_denied",
                    outcome="denied",
                    entity_category=entry.entity_category,
                    entity_type=entry.entity_type,
                    details={"reason": "authorizer_exception"},
                )
                raise PrivacyRestorationError(
                    f"Restoration authorizer failed closed ({type(exc).__name__})."
                ) from exc

            if authorized is not True:
                unauthorized_tokens.append(token)
                parts.append(token)
                continue

            if token not in decrypted_cache:
                assert session_dek is not None and session_row is not None
                try:
                    plaintext = self.crypto.decrypt_value(
                        entry.ciphertext_b64,
                        dek=session_dek,
                        tenant_id=str(entry.tenant_id),
                        request_id=entry.request_id,
                        placeholder=entry.placeholder,
                        entity_type=entry.entity_type,
                        key_id=entry.key_id,
                    )
                except PrivacyCryptoError as exc:
                    await self._try_audit(
                        db,
                        context=context,
                        event_type="restoration_denied",
                        outcome="denied",
                        entity_category=entry.entity_category,
                        entity_type=entry.entity_type,
                        details={"reason": "ciphertext_authentication_failed"},
                    )
                    raise PrivacyRestorationError(
                        "Authenticated decryption failed during restoration; potential tampering detected."
                    ) from exc
                decrypted_cache[token] = plaintext

            parts.append(decrypted_cache[token])
            restored_tokens.append(token)

        parts.append(text[cursor:])

        if restored_tokens or unauthorized_tokens:
            await self._try_audit(
                db,
                context=context,
                event_type="restoration_allowed" if restored_tokens else "restoration_denied",
                outcome="allowed" if restored_tokens else "denied",
                details={
                    "restored_count": len(restored_tokens),
                    "unauthorized_count": len(unauthorized_tokens),
                    "skipped_count": len(skipped_tokens),
                },
            )

        return RestorationResult(
            request_id=context.request_id,
            restored_text="".join(parts),
            restored_placeholders=restored_tokens,
            skipped_placeholders=skipped_tokens,
            unauthorized_placeholders=unauthorized_tokens,
        )

    @staticmethod
    def _validate_session_for_restore(
        session_row: PrivacyMappingSessionModel,
        *,
        context: PrivacyRequestContext,
        principal: Optional[RestorationPrincipal],
        allow_admin_override: bool,
        now: datetime,
    ) -> None:
        if session_row.status != "active":
            raise PrivacyRestorationError(f"Mapping session status is '{session_row.status}'.")
        if _ensure_utc(session_row.expires_at) <= now:
            raise PrivacyRestorationError("Mapping session has expired.")
        if str(session_row.tenant_id) != str(context.tenant_id):
            raise PrivacyRestorationError("Cross-tenant mapping restoration denied.")
        if session_row.request_id != context.request_id:
            raise PrivacyRestorationError("Cross-request mapping restoration denied.")

        is_admin_override = bool(allow_admin_override and principal and principal.is_admin)
        ctx_uid = str(context.user_id) if context.user_id is not None else None
        if not is_admin_override:
            if session_row.user_id != ctx_uid:
                raise PrivacyRestorationError("Mapping ownership (user_id) mismatch denied.")
            if principal is not None and session_row.user_id is not None and session_row.user_id != str(principal.user_id):
                raise PrivacyRestorationError("Authenticated principal does not own this mapping session.")
        ctx_sid = str(context.session_id) if context.session_id is not None else None
        if session_row.session_id != ctx_sid:
            raise PrivacyRestorationError("Cross-session mapping restoration denied.")
        ctx_aid = str(context.agent_id) if context.agent_id is not None else None
        if session_row.agent_id != ctx_aid:
            raise PrivacyRestorationError("Cross-agent mapping restoration denied.")

    @staticmethod
    def _entry_eligible_for_restore(
        entry: PrivacyMappingEntryModel,
        *,
        context: PrivacyRequestContext,
        now: datetime,
    ) -> bool:
        if entry.is_revoked or entry.is_replayed:
            return False
        if _ensure_utc(entry.expires_at) <= now:
            return False
        if (
            entry.entity_category == EntityCategory.SECRET.value
            or entry.entity_type in SECRET_ENTITY_TYPES
            or entry.restoration_policy != RestorationPolicy.ELIGIBLE.value
        ):
            return False
        if str(entry.tenant_id) != str(context.tenant_id):
            return False
        return True

    async def _try_audit(
        self,
        db: AsyncSession,
        *,
        context: PrivacyRequestContext,
        event_type: str,
        outcome: str,
        entity_category: Optional[str] = None,
        entity_type: Optional[str] = None,
        details: Optional[Dict[str, object]] = None,
    ) -> None:
        if not self.config.audit_enabled or not context.tenant_id:
            return
        await self.audit.record_event(
            db,
            context=context,
            event_type=event_type,
            outcome=outcome,
            entity_category=entity_category,
            entity_type=entity_type,
            action="restore",
            details=details,
        )
