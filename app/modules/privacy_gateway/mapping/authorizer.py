"""Default-deny Restoration Authorizer & Persistent Unmasking Engine (Phase 2).

Integrates directly with GSearchAI's existing Tenant/User identity contracts
(`User.is_active`, `User.is_admin`, `User.tenant_id`, and `PrivacyRequestContext`)
without creating a parallel identity store.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Callable, Dict, Iterable, List, Optional, Union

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
    TrustedRestorationPayload,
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
        payload: Union[TrustedRestorationPayload, object],
        context: PrivacyRequestContext,
        authorizer: Optional[AuthorizerCallback] = None,
        principal: Optional[object] = None,
        allow_admin_override: bool = False,
        allowed_placeholders: Optional[Iterable[str]] = None,
        now: Optional[datetime] = None,
    ) -> RestorationResult:
        """Verify payload attestation, authorization, scope, ownership, TTL, revocation, replay & GCM auth."""
        if context is None or not context.tenant_id:
            raise PrivacyRestorationError("Restoration requires tenant_id in PrivacyRequestContext.")

        # STRICT TRUSTED INPUT CONTRACT: reject unattested raw strings or unverified objects fail-closed
        if isinstance(payload, str) or not isinstance(payload, TrustedRestorationPayload):
            await self._try_audit_isolated(
                db,
                context=context,
                event_type="restoration_denied",
                outcome="denied",
                details={"reason": "untrusted_restoration_payload"},
            )
            raise PrivacyRestorationError(
                "Untrusted raw text cannot be restored directly; supply a gateway-attested TrustedRestorationPayload."
            )

        if str(payload.tenant_id) != str(context.tenant_id) or payload.request_id != context.request_id:
            await self._try_audit_isolated(
                db,
                context=context,
                event_type="restoration_denied",
                outcome="denied",
                details={"reason": "attestation_scope_mismatch"},
            )
            raise PrivacyRestorationError(
                "TrustedRestorationPayload scope does not match restoration request context."
            )

        if payload.origin != "ai_output" or payload.source_channel != "provider_adapter_response":
            await self._try_audit_isolated(
                db,
                context=context,
                event_type="restoration_denied",
                outcome="denied",
                details={"reason": "untrusted_payload_origin"},
            )
            raise PrivacyRestorationError(
                "Only gateway-attested 'ai_output' payloads backed by a provider adapter receipt are eligible for restoration."
            )

        ts_now = _ensure_utc(now or datetime.now(timezone.utc))
        if _ensure_utc(payload.receipt_expires_at) <= ts_now:
            await self._try_audit_isolated(
                db,
                context=context,
                event_type="restoration_denied",
                outcome="denied",
                details={"reason": "provider_receipt_expired"},
            )
            raise PrivacyRestorationError("Provider output receipt embedded in restoration payload has expired.")

        receipt_ok = self.crypto.verify_provider_output_receipt(
            receipt_id=payload.receipt_id,
            tenant_id=str(context.tenant_id),
            request_id=context.request_id,
            provider_id=payload.provider_id,
            model_id=payload.model_id,
            source_channel=payload.source_channel,
            provider_response_id=payload.provider_response_id,
            input_sanitized_sha256=payload.input_sanitized_sha256,
            output_sha256=payload.output_sha256,
            user_id=context.user_id,
            session_id=context.session_id,
            agent_id=context.agent_id,
            issued_at=payload.receipt_issued_at,
            expires_at=payload.receipt_expires_at,
            key_id=payload.receipt_key_id,
            receipt_hmac=payload.receipt_hmac,
            output_text=payload.text,
        )
        if not receipt_ok:
            await self._try_audit_isolated(
                db,
                context=context,
                event_type="restoration_denied",
                outcome="denied",
                details={"reason": "provider_receipt_verification_failed"},
            )
            raise PrivacyRestorationError(
                "Embedded provider output receipt verification failed during restoration."
            )

        if not self.crypto.verify_restoration_payload(
            tenant_id=str(context.tenant_id),
            request_id=context.request_id,
            user_id=context.user_id,
            session_id=context.session_id,
            agent_id=context.agent_id,
            origin=payload.origin,
            attested_placeholders=payload.attested_placeholders,
            text=payload.text,
            text_sha256=payload.text_sha256,
            receipt_id=payload.receipt_id,
            provider_id=payload.provider_id,
            model_id=payload.model_id,
            source_channel=payload.source_channel,
            input_sanitized_sha256=payload.input_sanitized_sha256,
            output_sha256=payload.output_sha256,
            receipt_hmac=payload.receipt_hmac,
            issued_at=payload.issued_at,
            key_id=payload.key_id,
            attestation_hmac=payload.attestation_hmac,
        ):
            await self._try_audit_isolated(
                db,
                context=context,
                event_type="restoration_denied",
                outcome="denied",
                details={"reason": "payload_attestation_failed"},
            )
            raise PrivacyRestorationError(
                "Restoration payload attestation signature is invalid or tampered."
            )

        # DEFAULT DENY: possession of placeholders or allowlist alone NEVER grants restoration
        if authorizer is None or not callable(authorizer):
            await self._try_audit_isolated(
                db,
                context=context,
                event_type="restoration_denied",
                outcome="denied",
                details={"reason": "missing_authorizer"},
            )
            raise PrivacyRestorationError(
                "Explicit restoration authorizer callback is required (default-deny)."
            )

        try:
            resolved_principal = self._validate_principal(principal, context)
        except PrivacyRestorationError:
            await self._try_audit_isolated(
                db,
                context=context,
                event_type="restoration_denied",
                outcome="denied",
                details={"reason": "principal_validation_failed"},
            )
            raise

        text = payload.text
        if not text:
            return RestorationResult(request_id=context.request_id, restored_text=text)

        attested_set = set(payload.attested_placeholders)
        candidate_tokens = list({m.group(0) for m in _GATEWAY_PLACEHOLDER_RE.finditer(text)})
        session_row, entries_map = await self.repository.fetch_session_and_entries(
            db,
            tenant_id=context.tenant_id,
            request_id=context.request_id,
            placeholders=candidate_tokens,
        )

        if candidate_tokens and session_row is None:
            await self._try_audit_isolated(
                db,
                context=context,
                event_type="restoration_denied",
                outcome="denied",
                details={"reason": "missing_or_unauthorized_session"},
            )
            raise PrivacyRestorationError("Mapping session does not exist or belongs to another tenant/request.")

        session_dek: Optional[bytes] = None
        if session_row is not None:
            try:
                self._validate_session_for_restore(
                    session_row,
                    context=context,
                    principal=resolved_principal,
                    allow_admin_override=allow_admin_override,
                    now=ts_now,
                )
            except PrivacyRestorationError:
                await self._try_audit_isolated(
                    db,
                    context=context,
                    event_type="restoration_denied",
                    outcome="denied",
                    details={"reason": "session_scope_or_status_denied"},
                )
                raise
            try:
                _, session_dek = self.crypto.unwrap_dek(
                    session_row.wrapped_dek,
                    tenant_id=str(session_row.tenant_id),
                    session_ref=session_row.request_id,
                    expected_key_id=session_row.key_id,
                )
            except PrivacyCryptoError as exc:
                await self._try_audit_isolated(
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

            if token not in attested_set:
                unauthorized_tokens.append(token)
                parts.append(token)
                continue

            entry = entries_map.get(token)
            if entry is None:
                skipped_tokens.append(token)
                parts.append(token)
                continue

            assert session_row is not None
            if not self._entry_eligible_for_restore(
                entry,
                session_row=session_row,
                context=context,
                principal=resolved_principal,
                allow_admin_override=allow_admin_override,
                now=ts_now,
            ):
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
                await self._try_audit_isolated(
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
                    await self._try_audit_isolated(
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

        if restored_tokens:
            await self._try_audit(
                db,
                context=context,
                event_type="restoration_allowed",
                outcome="allowed",
                details={
                    "restored_count": len(restored_tokens),
                    "unauthorized_count": len(unauthorized_tokens),
                    "skipped_count": len(skipped_tokens),
                    "provider_id": payload.provider_id,
                    "model_id": payload.model_id,
                    "receipt_id": payload.receipt_id,
                },
            )
        elif unauthorized_tokens:
            await self._try_audit_isolated(
                db,
                context=context,
                event_type="restoration_denied",
                outcome="denied",
                details={
                    "restored_count": 0,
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
        session_row: PrivacyMappingSessionModel,
        context: PrivacyRequestContext,
        principal: Optional[RestorationPrincipal],
        allow_admin_override: bool,
        now: datetime,
    ) -> bool:
        if entry.is_revoked or entry.is_replayed:
            return False
        if _ensure_utc(entry.expires_at) <= now:
            return False
        if (
            (entry.entity_category or "").lower() == EntityCategory.SECRET.value
            or (entry.entity_type or "").upper() in SECRET_ENTITY_TYPES
            or (entry.restoration_policy or "").lower() != RestorationPolicy.ELIGIBLE.value
        ):
            return False
        if entry.session_record_id != session_row.id:
            return False
        if str(entry.tenant_id) != str(context.tenant_id) or str(entry.tenant_id) != str(session_row.tenant_id):
            return False
        if entry.request_id != context.request_id or entry.request_id != session_row.request_id:
            return False
        ctx_sid = str(context.session_id) if context.session_id is not None else None
        if entry.session_id != ctx_sid or entry.session_id != session_row.session_id:
            return False
        ctx_aid = str(context.agent_id) if context.agent_id is not None else None
        if entry.agent_id != ctx_aid or entry.agent_id != session_row.agent_id:
            return False
        if entry.user_id != session_row.user_id:
            return False
        is_admin_override = bool(allow_admin_override and principal and principal.is_admin)
        ctx_uid = str(context.user_id) if context.user_id is not None else None
        if not is_admin_override:
            if entry.user_id != ctx_uid:
                return False
            if principal is not None and entry.user_id is not None and entry.user_id != str(principal.user_id):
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

    async def _try_audit_isolated(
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
        await self.audit.record_isolated_event(
            db,
            context=context,
            event_type=event_type,
            outcome=outcome,
            entity_category=entity_category,
            entity_type=entity_type,
            action="restore",
            details=details,
        )
