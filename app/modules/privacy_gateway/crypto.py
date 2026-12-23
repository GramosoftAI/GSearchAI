"""AES-256-GCM envelope encryption, HKDF key derivation, key rotation, and scoped tokenization.

Reuses GSearchAI's approved `cryptography` AESGCM + HKDF-SHA256 primitives
(never deriving encryption keys from `jwt_secret_key` or storing plaintext secrets).
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from typing import Dict, Optional, Sequence, Tuple

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .config import PrivacyGatewayConfig
from .detection.base import placeholder_prefix_for
from .exceptions import PrivacyConfigurationError, PrivacyCryptoError


class EnvelopeCryptoService:
    """Envelope AES-256-GCM encryption + HKDF-SHA256 key separation & rotation."""

    def __init__(self, config: Optional[PrivacyGatewayConfig] = None) -> None:
        self.config = config or PrivacyGatewayConfig()
        self._kek_cache: Dict[Tuple[str, str, str], bytes] = {}

    @property
    def active_key_id(self) -> str:
        return self.config.active_key_id

    @staticmethod
    def _validate_master_secret(raw_secret: Optional[str], key_id: str) -> bytes:
        if not raw_secret or len(raw_secret) < 32:
            raise PrivacyConfigurationError(
                f"Privacy Gateway master key for '{key_id}' is missing or shorter than 32 chars."
            )

        # Enforce cryptographic domain separation: NEVER accept app JWT secrets as encryption KEKs
        try:
            from app.core.config import get_settings

            settings = get_settings()
            jwt_secret = getattr(settings, "jwt_secret_key", None)
            if jwt_secret and hmac.compare_digest(raw_secret.encode("utf-8"), str(jwt_secret).encode("utf-8")):
                raise PrivacyConfigurationError(
                    "Privacy Gateway encryption key must NOT reuse jwt_secret_key."
                )
        except PrivacyConfigurationError:
            raise
        except Exception:
            # App Settings may be unset inside isolated standalone unit tests
            pass

        return raw_secret.encode("utf-8")

    def _derive_kek(self, *, key_id: str, tenant_id: str) -> bytes:
        """Derive a tenant-isolated 256-bit KEK for `key_id` using HKDF-SHA256."""
        raw_secret = self.config.resolve_key_material(key_id)
        master_bytes = self._validate_master_secret(raw_secret, key_id)
        master_fp = hashlib.sha256(master_bytes).hexdigest()[:16]
        cache_key = (key_id, str(tenant_id), master_fp)
        cached = self._kek_cache.get(cache_key)
        if cached is not None:
            return cached

        hkdf = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=f"pgw-kek-v1|{key_id}".encode("utf-8"),
            info=f"gsearchai|privacy_gateway|kek|tenant={tenant_id}".encode("utf-8"),
        )
        kek = hkdf.derive(master_bytes)
        self._kek_cache[cache_key] = kek
        return kek

    def _derive_lookup_key(self, *, key_id: str, purpose: str) -> bytes:
        """Derive a 256-bit HMAC/tokenization subkey from the configured key material."""
        raw_secret = self.config.resolve_key_material(key_id)
        master_bytes = self._validate_master_secret(raw_secret, key_id)
        hkdf = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=f"pgw-{purpose}-v1|{key_id}".encode("utf-8"),
            info=f"gsearchai|privacy_gateway|{purpose}".encode("utf-8"),
        )
        return hkdf.derive(master_bytes)

    @staticmethod
    def generate_dek() -> bytes:
        """Generate a fresh cryptographically random 256-bit Data Encryption Key."""
        return os.urandom(32)

    @staticmethod
    def _dek_aad(*, tenant_id: str, session_ref: str, key_id: str) -> bytes:
        return f"pgw|dek|v1|t={tenant_id}|s={session_ref}|k={key_id}".encode("utf-8")

    @staticmethod
    def _entry_aad(
        *,
        tenant_id: str,
        request_id: str,
        placeholder: str,
        entity_type: str,
        key_id: str,
    ) -> bytes:
        return (
            f"pgw|entry|v1|t={tenant_id}|r={request_id}|p={placeholder}|e={entity_type}|k={key_id}"
        ).encode("utf-8")

    def wrap_dek(
        self,
        dek: bytes,
        *,
        tenant_id: str,
        session_ref: str,
        key_id: Optional[str] = None,
    ) -> Tuple[str, str]:
        """Wrap a 256-bit DEK under tenant/key_id KEK via AES-256-GCM.

        Returns `(used_key_id, serialized_wrapped_dek)`.
        """
        if len(dek) != 32:
            raise PrivacyCryptoError("Session DEK must be 256 bits (32 bytes).")
        used_key_id = key_id or self.active_key_id
        kek = self._derive_kek(key_id=used_key_id, tenant_id=str(tenant_id))
        nonce = os.urandom(12)
        aad = self._dek_aad(tenant_id=str(tenant_id), session_ref=str(session_ref), key_id=used_key_id)
        try:
            ct = AESGCM(kek).encrypt(nonce, dek, aad)
            blob = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
            return used_key_id, f"v1:{used_key_id}:{blob}"
        except Exception as exc:
            raise PrivacyCryptoError(
                f"Failed to wrap session DEK ({type(exc).__name__})."
            ) from exc

    def unwrap_dek(
        self,
        wrapped_dek: str,
        *,
        tenant_id: str,
        session_ref: str,
        expected_key_id: Optional[str] = None,
    ) -> Tuple[str, bytes]:
        """Verify KEK tag/AAD and unwrap a 256-bit DEK (fail closed on tamper/wrong key)."""
        try:
            parts = wrapped_dek.split(":", 2)
            if len(parts) != 3 or parts[0] != "v1":
                raise PrivacyCryptoError("Unsupported wrapped DEK envelope format.")
            key_id, b64_blob = parts[1], parts[2]
            if expected_key_id and key_id != expected_key_id:
                raise PrivacyCryptoError("Wrapped DEK key_id does not match session key_id.")
            raw = base64.urlsafe_b64decode(b64_blob.encode("ascii"))
            if len(raw) < 28:
                raise PrivacyCryptoError("Corrupted wrapped DEK payload length.")
            nonce, ct = raw[:12], raw[12:]
            kek = self._derive_kek(key_id=key_id, tenant_id=str(tenant_id))
            aad = self._dek_aad(tenant_id=str(tenant_id), session_ref=str(session_ref), key_id=key_id)
            dek = AESGCM(kek).decrypt(nonce, ct, aad)
            if len(dek) != 32:
                raise PrivacyCryptoError("Unwrapped DEK length invariant failed.")
            return key_id, dek
        except PrivacyConfigurationError:
            raise
        except PrivacyCryptoError:
            raise
        except Exception as exc:
            raise PrivacyCryptoError(
                f"Authenticated DEK unwrap failed ({type(exc).__name__})."
            ) from exc

    def re_wrap_dek(
        self,
        wrapped_dek: str,
        *,
        tenant_id: str,
        session_ref: str,
        new_key_id: Optional[str] = None,
    ) -> Tuple[str, str]:
        """Rotate KEK wrapper from retired `key_id` -> `new_key_id` without decrypting entries."""
        _, dek = self.unwrap_dek(
            wrapped_dek,
            tenant_id=str(tenant_id),
            session_ref=str(session_ref),
        )
        return self.wrap_dek(
            dek,
            tenant_id=str(tenant_id),
            session_ref=str(session_ref),
            key_id=new_key_id or self.active_key_id,
        )

    def encrypt_value(
        self,
        plaintext: str,
        *,
        dek: bytes,
        tenant_id: str,
        request_id: str,
        placeholder: str,
        entity_type: str,
        key_id: str,
    ) -> str:
        """Encrypt a single sensitive mapping value under session DEK + strict AAD."""
        if not plaintext:
            raise PrivacyCryptoError("Cannot encrypt empty sensitive mapping value.")
        if len(dek) != 32:
            raise PrivacyCryptoError("Invalid DEK size for mapping encryption.")
        nonce = os.urandom(12)
        aad = self._entry_aad(
            tenant_id=str(tenant_id),
            request_id=str(request_id),
            placeholder=placeholder,
            entity_type=entity_type,
            key_id=key_id,
        )
        try:
            ct = AESGCM(dek).encrypt(nonce, plaintext.encode("utf-8"), aad)
            blob = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
            return f"v1:{blob}"
        except Exception as exc:
            raise PrivacyCryptoError(
                f"Authenticated mapping encryption failed ({type(exc).__name__})."
            ) from exc

    def decrypt_value(
        self,
        ciphertext_b64: str,
        *,
        dek: bytes,
        tenant_id: str,
        request_id: str,
        placeholder: str,
        entity_type: str,
        key_id: str,
    ) -> str:
        """Authenticate AAD/tag and decrypt mapping value (fails closed on any tamper)."""
        try:
            if not ciphertext_b64.startswith("v1:"):
                raise PrivacyCryptoError("Unsupported mapping ciphertext version.")
            raw = base64.urlsafe_b64decode(ciphertext_b64[3:].encode("ascii"))
            if len(raw) < 28:
                raise PrivacyCryptoError("Corrupted ciphertext payload length.")
            nonce, ct = raw[:12], raw[12:]
            aad = self._entry_aad(
                tenant_id=str(tenant_id),
                request_id=str(request_id),
                placeholder=placeholder,
                entity_type=entity_type,
                key_id=key_id,
            )
            pt = AESGCM(dek).decrypt(nonce, ct, aad)
            return pt.decode("utf-8")
        except PrivacyCryptoError:
            raise
        except Exception as exc:
            raise PrivacyCryptoError(
                f"Authenticated mapping decryption failed ({type(exc).__name__})."
            ) from exc

    def hmac_value_digest(
        self,
        *,
        entity_type: str,
        normalized_value: str,
        tenant_id: str,
        session_ref: str,
        key_id: Optional[str] = None,
    ) -> str:
        """Compute keyed non-reversible HMAC-SHA256 digest for duplicate lookup."""
        used_key_id = key_id or self.active_key_id
        subkey = self._derive_lookup_key(key_id=used_key_id, purpose="hmac-lookup")
        msg = f"{tenant_id}|{session_ref}|{entity_type}|{normalized_value}".encode("utf-8")
        return hmac.new(subkey, msg, hashlib.sha256).hexdigest()

    def scoped_tokenize(
        self,
        *,
        entity_type: str,
        normalized_value: str,
        tenant_id: str,
        token_scope: str,
        custom_prefix: Optional[str] = None,
        key_id: Optional[str] = None,
    ) -> str:
        """Compute deterministic, tenant+scope-partitioned opaque token (cross-tenant unlinkable)."""
        used_key_id = key_id or self.active_key_id
        subkey = self._derive_lookup_key(key_id=used_key_id, purpose="scoped-tokenizer")
        msg = f"t={tenant_id}|scope={token_scope}|e={entity_type}|v={normalized_value}".encode("utf-8")
        digest = hmac.new(subkey, msg, hashlib.sha256).hexdigest()[:12].upper()
        prefix = placeholder_prefix_for(entity_type, custom_prefix=custom_prefix)
        return f"<{prefix}_TOK_{digest}>"

    def _derive_provider_receipt_key(self, *, key_id: str) -> bytes:
        """Derive a domain-separated key solely for Phase 3 provider-boundary output receipts."""
        if self.config.provider_receipt_key is not None:
            raw_receipt_secret = self._validate_master_secret(
                self.config.provider_receipt_key.get_secret_value(),
                f"provider_receipt:{key_id}",
            )
            return HKDF(
                algorithm=hashes.SHA256(),
                length=32,
                salt=None,
                info=f"gsearchai-privacy-provider-receipt-dedicated-v1:{key_id}".encode("utf-8"),
            ).derive(raw_receipt_secret)
        return self._derive_lookup_key(key_id=key_id, purpose="provider-output-receipt-v1")

    @staticmethod
    def _provider_receipt_message(
        *,
        receipt_id: str,
        tenant_id: str,
        request_id: str,
        provider_id: str,
        model_id: str,
        source_channel: str,
        provider_response_id: Optional[str],
        input_sanitized_sha256: str,
        output_sha256: str,
        user_id: Optional[str],
        session_id: Optional[str],
        agent_id: Optional[str],
        issued_at: datetime,
        expires_at: datetime,
    ) -> bytes:
        issued_utc = (
            issued_at.replace(tzinfo=timezone.utc)
            if issued_at.tzinfo is None
            else issued_at.astimezone(timezone.utc)
        )
        expires_utc = (
            expires_at.replace(tzinfo=timezone.utc)
            if expires_at.tzinfo is None
            else expires_at.astimezone(timezone.utc)
        )
        canonical = json.dumps(
            {
                "v": 1,
                "receipt_id": str(receipt_id),
                "tenant_id": str(tenant_id),
                "request_id": str(request_id),
                "provider_id": str(provider_id),
                "model_id": str(model_id),
                "source_channel": str(source_channel),
                "provider_response_id": str(provider_response_id) if provider_response_id is not None else None,
                "input_sanitized_sha256": str(input_sanitized_sha256),
                "output_sha256": str(output_sha256),
                "user_id": str(user_id) if user_id is not None else None,
                "session_id": str(session_id) if session_id is not None else None,
                "agent_id": str(agent_id) if agent_id is not None else None,
                "issued_at": issued_utc.isoformat(),
                "expires_at": expires_utc.isoformat(),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return canonical.encode("utf-8")

    def sign_provider_output_receipt(
        self,
        *,
        receipt_id: str,
        tenant_id: str,
        request_id: str,
        provider_id: str,
        model_id: str,
        source_channel: str,
        provider_response_id: Optional[str],
        input_sanitized_sha256: str,
        output_text: str,
        user_id: Optional[str],
        session_id: Optional[str],
        agent_id: Optional[str],
        issued_at: datetime,
        expires_at: datetime,
        key_id: Optional[str] = None,
    ) -> Tuple[str, str, str]:
        """Sign a request-bound `TrustedOutputReceipt` for an external AI provider response."""
        used_key_id = key_id or self.active_key_id
        subkey = self._derive_provider_receipt_key(key_id=used_key_id)
        output_sha256 = hashlib.sha256(output_text.encode("utf-8")).hexdigest()
        msg = self._provider_receipt_message(
            receipt_id=receipt_id,
            tenant_id=tenant_id,
            request_id=request_id,
            provider_id=provider_id,
            model_id=model_id,
            source_channel=source_channel,
            provider_response_id=provider_response_id,
            input_sanitized_sha256=input_sanitized_sha256,
            output_sha256=output_sha256,
            user_id=user_id,
            session_id=session_id,
            agent_id=agent_id,
            issued_at=issued_at,
            expires_at=expires_at,
        )
        sig = hmac.new(subkey, msg, hashlib.sha256).hexdigest()
        return used_key_id, output_sha256, sig

    def verify_provider_output_receipt(
        self,
        *,
        receipt_id: str,
        tenant_id: str,
        request_id: str,
        provider_id: str,
        model_id: str,
        source_channel: str,
        provider_response_id: Optional[str],
        input_sanitized_sha256: str,
        output_sha256: str,
        user_id: Optional[str],
        session_id: Optional[str],
        agent_id: Optional[str],
        issued_at: datetime,
        expires_at: datetime,
        key_id: str,
        receipt_hmac: str,
        output_text: Optional[str] = None,
    ) -> bool:
        """Verify HMAC signature and (when text supplied) SHA-256 digest of a `TrustedOutputReceipt`."""
        if output_text is not None:
            computed_out = hashlib.sha256(output_text.encode("utf-8")).hexdigest()
            if not hmac.compare_digest(computed_out, output_sha256 or ""):
                return False
        try:
            subkey = self._derive_provider_receipt_key(key_id=key_id)
        except (PrivacyConfigurationError, PrivacyCryptoError):
            return False
        msg = self._provider_receipt_message(
            receipt_id=receipt_id,
            tenant_id=tenant_id,
            request_id=request_id,
            provider_id=provider_id,
            model_id=model_id,
            source_channel=source_channel,
            provider_response_id=provider_response_id,
            input_sanitized_sha256=input_sanitized_sha256,
            output_sha256=output_sha256,
            user_id=user_id,
            session_id=session_id,
            agent_id=agent_id,
            issued_at=issued_at,
            expires_at=expires_at,
        )
        expected = hmac.new(subkey, msg, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, receipt_hmac or "")

    @staticmethod
    def _restoration_attestation_message(
        *,
        tenant_id: str,
        request_id: str,
        user_id: Optional[str],
        session_id: Optional[str],
        agent_id: Optional[str],
        origin: str,
        attested_placeholders: Sequence[str],
        text_sha256: str,
        receipt_id: str,
        provider_id: str,
        model_id: str,
        source_channel: str,
        input_sanitized_sha256: str,
        output_sha256: str,
        receipt_hmac: str,
        issued_at: datetime,
    ) -> bytes:
        issued_utc = (
            issued_at.replace(tzinfo=timezone.utc)
            if issued_at.tzinfo is None
            else issued_at.astimezone(timezone.utc)
        )
        canonical = json.dumps(
            {
                "v": 2,
                "tenant_id": str(tenant_id),
                "request_id": str(request_id),
                "user_id": str(user_id) if user_id is not None else None,
                "session_id": str(session_id) if session_id is not None else None,
                "agent_id": str(agent_id) if agent_id is not None else None,
                "origin": str(origin),
                "attested_placeholders": sorted(set(attested_placeholders)),
                "text_sha256": str(text_sha256),
                "receipt_id": str(receipt_id),
                "provider_id": str(provider_id),
                "model_id": str(model_id),
                "source_channel": str(source_channel),
                "input_sanitized_sha256": str(input_sanitized_sha256),
                "output_sha256": str(output_sha256),
                "receipt_hmac": str(receipt_hmac),
                "issued_at": issued_utc.isoformat(),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return canonical.encode("utf-8")

    def sign_restoration_payload(
        self,
        *,
        tenant_id: str,
        request_id: str,
        user_id: Optional[str],
        session_id: Optional[str],
        agent_id: Optional[str],
        origin: str,
        attested_placeholders: Sequence[str],
        text: str,
        receipt_id: str,
        provider_id: str,
        model_id: str,
        source_channel: str,
        input_sanitized_sha256: str,
        output_sha256: str,
        receipt_hmac: str,
        issued_at: datetime,
        key_id: Optional[str] = None,
    ) -> Tuple[str, str, str]:
        """Sign a `TrustedRestorationPayload` binding scope, verified receipt & placeholders."""
        used_key_id = key_id or self.active_key_id
        subkey = self._derive_lookup_key(key_id=used_key_id, purpose="restoration-attestation")
        text_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        msg = self._restoration_attestation_message(
            tenant_id=tenant_id,
            request_id=request_id,
            user_id=user_id,
            session_id=session_id,
            agent_id=agent_id,
            origin=origin,
            attested_placeholders=attested_placeholders,
            text_sha256=text_sha256,
            receipt_id=receipt_id,
            provider_id=provider_id,
            model_id=model_id,
            source_channel=source_channel,
            input_sanitized_sha256=input_sanitized_sha256,
            output_sha256=output_sha256,
            receipt_hmac=receipt_hmac,
            issued_at=issued_at,
        )
        sig = hmac.new(subkey, msg, hashlib.sha256).hexdigest()
        return used_key_id, text_sha256, sig

    def verify_restoration_payload(
        self,
        *,
        tenant_id: str,
        request_id: str,
        user_id: Optional[str],
        session_id: Optional[str],
        agent_id: Optional[str],
        origin: str,
        attested_placeholders: Sequence[str],
        text: str,
        text_sha256: str,
        receipt_id: str,
        provider_id: str,
        model_id: str,
        source_channel: str,
        input_sanitized_sha256: str,
        output_sha256: str,
        receipt_hmac: str,
        issued_at: datetime,
        key_id: str,
        attestation_hmac: str,
    ) -> bool:
        """Verify HMAC-SHA256 attestation and SHA-256 text + receipt binding on a restoration payload."""
        computed_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(computed_sha256, text_sha256):
            return False
        try:
            subkey = self._derive_lookup_key(key_id=key_id, purpose="restoration-attestation")
        except (PrivacyConfigurationError, PrivacyCryptoError):
            return False
        msg = self._restoration_attestation_message(
            tenant_id=tenant_id,
            request_id=request_id,
            user_id=user_id,
            session_id=session_id,
            agent_id=agent_id,
            origin=origin,
            attested_placeholders=attested_placeholders,
            text_sha256=text_sha256,
            receipt_id=receipt_id,
            provider_id=provider_id,
            model_id=model_id,
            source_channel=source_channel,
            input_sanitized_sha256=input_sanitized_sha256,
            output_sha256=output_sha256,
            receipt_hmac=receipt_hmac,
            issued_at=issued_at,
        )
        expected = hmac.new(subkey, msg, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, attestation_hmac or "")
