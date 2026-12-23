"""Policy-bound external image transmission authorization contracts and verification (Stage 3.1).

SECURITY RULES:
- Caller-supplied `VisionOCRRequest.allow_external_image_transmission=True` is ONLY a request
  flag and MUST NEVER independently authorize raw image bytes to leave GSearchAI.
- Every external image transmission MUST be backed by a valid, unexpired, HMAC-verified
  `ImageTransmissionAuthorization` emitted by the Privacy Gateway policy/approval layer and
  bound to tenant, user, session, agent, request, provider, model, operation, purpose,
  source_module, action, mime_type, image_size_bytes, and image SHA-256.
- Default-deny when the authorizer or signing key is absent, invalid, expired, or mismatched.
- NOTE: `sign_image_transmission_authorization` is intentionally NOT exported from
  `app.core.llm.gateway.__init__`. In-process Python conventions are defense-in-depth, not
  hard OS-level isolation; true key separation requires running the policy service / signing
  key out-of-process in deployment.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hmac
import hashlib
from typing import Literal, Optional, Protocol
import uuid

from pydantic import BaseModel, ConfigDict, Field

from .context import validate_model_id, validate_provider_id
from .exceptions import EgressEnforcementError
from .immutability import canonical_json_bytes

IMAGE_TRANSMISSION_ACTION: Literal["external_image_transmission"] = "external_image_transmission"
IMAGE_POLICY_DECISION_SOURCE: Literal["privacy_policy_layer"] = "privacy_policy_layer"
MAX_IMAGE_AUTH_TTL_SECONDS = 300
MAX_CLOCK_SKEW_SECONDS = 5
MIN_AUTH_KEY_BYTES = 32


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class ImageTransmissionAuthorizationRequest(BaseModel):
    """Metadata-only authorization request sent to the Privacy Gateway policy layer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    user_id: str
    session_id: str
    agent_id: str
    request_id: str
    provider_id: str
    model_id: str
    operation: str
    purpose: str
    source_module: str
    action: Literal["external_image_transmission"] = IMAGE_TRANSMISSION_ACTION
    mime_type: Literal["image/png", "image/jpeg", "image/webp", "image/tiff"]
    image_sha256: str = Field(..., min_length=64, max_length=64)
    image_size_bytes: int = Field(..., ge=1)


class ImageTransmissionAuthorization(BaseModel):
    """Policy-layer authorization decision bound to all request, provider, and image invariants."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    authorization_id: str = Field(..., min_length=1, max_length=128)
    decision: Literal["approved", "denied"]
    decision_source: Literal["privacy_policy_layer"]
    action: Literal["external_image_transmission"]
    tenant_id: str
    user_id: str
    session_id: str
    agent_id: str
    request_id: str
    provider_id: str
    model_id: str
    operation: str
    purpose: str
    source_module: str
    mime_type: Literal["image/png", "image/jpeg", "image/webp", "image/tiff"]
    image_sha256: str = Field(..., min_length=64, max_length=64)
    image_size_bytes: int = Field(..., ge=1)
    policy_id: Optional[str] = None
    policy_version: Optional[int] = Field(default=None, ge=1)
    issued_at: datetime
    expires_at: datetime
    signature: str = Field(..., min_length=64, max_length=64, repr=False)

    def __repr__(self) -> str:
        return (
            f"ImageTransmissionAuthorization(id={self.authorization_id!r}, "
            f"decision={self.decision!r}, action={self.action!r}, "
            f"provider_id={self.provider_id!r}, request_id={self.request_id!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class ImageTransmissionAuthorizer(Protocol):
    """Trusted policy/approval-layer hook evaluating external image transmission requests."""

    async def authorize_image_transmission(
        self,
        request: ImageTransmissionAuthorizationRequest,
    ) -> Optional[ImageTransmissionAuthorization]:
        ...


def _canonical_image_auth_message(
    *,
    authorization_id: str,
    decision: str,
    decision_source: str,
    action: str,
    tenant_id: str,
    user_id: str,
    session_id: str,
    agent_id: str,
    request_id: str,
    provider_id: str,
    model_id: str,
    operation: str,
    purpose: str,
    source_module: str,
    mime_type: str,
    image_sha256: str,
    image_size_bytes: int,
    policy_id: Optional[str],
    policy_version: Optional[int],
    issued_at: datetime,
    expires_at: datetime,
) -> bytes:
    return canonical_json_bytes(
        {
            "v": 2,
            "kind": "image_transmission_auth",
            "authorization_id": authorization_id,
            "decision": decision,
            "decision_source": decision_source,
            "action": action,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "session_id": session_id,
            "agent_id": agent_id,
            "request_id": request_id,
            "provider_id": provider_id,
            "model_id": model_id,
            "operation": operation,
            "purpose": purpose,
            "source_module": source_module,
            "mime_type": mime_type,
            "image_sha256": image_sha256,
            "image_size_bytes": image_size_bytes,
            "policy_id": policy_id,
            "policy_version": policy_version,
            "issued_at": _as_utc(issued_at).isoformat(),
            "expires_at": _as_utc(expires_at).isoformat(),
        }
    )


def _compute_hmac_hex(key: bytes, message: bytes) -> str:
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def sign_image_transmission_authorization(
    request: ImageTransmissionAuthorizationRequest,
    *,
    signing_key: bytes,
    decision: Literal["approved", "denied"] = "approved",
    policy_id: Optional[str] = None,
    policy_version: Optional[int] = None,
    ttl_seconds: int = 60,
    now: Optional[datetime] = None,
    authorization_id: Optional[str] = None,
) -> ImageTransmissionAuthorization:
    """Internal policy-layer helper signing an `ImageTransmissionAuthorization` decision.

    NOT exported from `app.core.llm.gateway.__init__`; route handlers and ordinary callers
    must never possess `signing_key`.
    """
    if not isinstance(signing_key, (bytes, bytearray)) or len(signing_key) < MIN_AUTH_KEY_BYTES:
        raise ValueError(f"signing_key must be at least {MIN_AUTH_KEY_BYTES} bytes.")
    if ttl_seconds < 1 or ttl_seconds > MAX_IMAGE_AUTH_TTL_SECONDS:
        raise ValueError(f"ttl_seconds must be between 1 and {MAX_IMAGE_AUTH_TTL_SECONDS}.")
    validate_provider_id(request.provider_id, request_id=request.request_id, operation=request.operation)
    validate_model_id(
        request.model_id,
        request_id=request.request_id,
        provider_id=request.provider_id,
        operation=request.operation,
    )
    issued = _as_utc(now or datetime.now(timezone.utc))
    expires = issued + timedelta(seconds=ttl_seconds)
    auth_id = authorization_id or str(uuid.uuid4())
    msg = _canonical_image_auth_message(
        authorization_id=auth_id,
        decision=decision,
        decision_source=IMAGE_POLICY_DECISION_SOURCE,
        action=IMAGE_TRANSMISSION_ACTION,
        tenant_id=request.tenant_id,
        user_id=request.user_id,
        session_id=request.session_id,
        agent_id=request.agent_id,
        request_id=request.request_id,
        provider_id=request.provider_id,
        model_id=request.model_id,
        operation=request.operation,
        purpose=request.purpose,
        source_module=request.source_module,
        mime_type=request.mime_type,
        image_sha256=request.image_sha256,
        image_size_bytes=request.image_size_bytes,
        policy_id=policy_id,
        policy_version=policy_version,
        issued_at=issued,
        expires_at=expires,
    )
    sig = _compute_hmac_hex(bytes(signing_key), msg)
    return ImageTransmissionAuthorization(
        authorization_id=auth_id,
        decision=decision,
        decision_source=IMAGE_POLICY_DECISION_SOURCE,
        action=IMAGE_TRANSMISSION_ACTION,
        tenant_id=request.tenant_id,
        user_id=request.user_id,
        session_id=request.session_id,
        agent_id=request.agent_id,
        request_id=request.request_id,
        provider_id=request.provider_id,
        model_id=request.model_id,
        operation=request.operation,
        purpose=request.purpose,
        source_module=request.source_module,
        mime_type=request.mime_type,
        image_sha256=request.image_sha256,
        image_size_bytes=request.image_size_bytes,
        policy_id=policy_id,
        policy_version=policy_version,
        issued_at=issued,
        expires_at=expires,
        signature=sig,
    )


def verify_image_transmission_authorization(
    decision: object,
    *,
    expected: ImageTransmissionAuthorizationRequest,
    verification_key: bytes,
    now: Optional[datetime] = None,
) -> ImageTransmissionAuthorization:
    """Fail-closed verification of a policy-layer image transmission authorization decision."""

    def _deny(privacy_code: str, msg: str, *, policy_id: Optional[str] = None) -> None:
        raise EgressEnforcementError(
            msg,
            privacy_code=privacy_code,
            policy_id=policy_id,
            request_id=expected.request_id,
            provider_id=expected.provider_id,
            model_id=expected.model_id,
            operation=expected.operation,
        )

    if not isinstance(verification_key, (bytes, bytearray)) or len(verification_key) < MIN_AUTH_KEY_BYTES:
        _deny("external_image_policy_key_missing", "Image transmission authorization key is missing or invalid.")
    if not isinstance(decision, ImageTransmissionAuthorization):
        _deny("external_image_transmission_denied", "Missing or invalid image transmission policy authorization.")

    assert isinstance(decision, ImageTransmissionAuthorization)
    if decision.decision != "approved":
        _deny(
            "external_image_transmission_denied",
            "Privacy policy denied external image transmission.",
            policy_id=decision.policy_id,
        )
    if decision.decision_source != IMAGE_POLICY_DECISION_SOURCE:
        _deny(
            "external_image_policy_source_invalid",
            "Image transmission authorization did not originate from privacy_policy_layer.",
            policy_id=decision.policy_id,
        )
    if decision.action != IMAGE_TRANSMISSION_ACTION:
        _deny(
            "external_image_policy_action_mismatch",
            "Image transmission authorization action mismatch.",
            policy_id=decision.policy_id,
        )

    for field_name, actual, want in (
        ("tenant_id", decision.tenant_id, expected.tenant_id),
        ("user_id", decision.user_id, expected.user_id),
        ("session_id", decision.session_id, expected.session_id),
        ("agent_id", decision.agent_id, expected.agent_id),
        ("request_id", decision.request_id, expected.request_id),
        ("provider_id", decision.provider_id, expected.provider_id),
        ("model_id", decision.model_id, expected.model_id),
        ("operation", decision.operation, expected.operation),
        ("purpose", decision.purpose, expected.purpose),
        ("source_module", decision.source_module, expected.source_module),
        ("mime_type", decision.mime_type, expected.mime_type),
    ):
        if not hmac.compare_digest(actual.encode("utf-8"), want.encode("utf-8")):
            _deny(
                "external_image_policy_mismatch",
                f"Image transmission authorization binding mismatch on '{field_name}'.",
                policy_id=decision.policy_id,
            )

    if not hmac.compare_digest(decision.image_sha256, expected.image_sha256):
        _deny(
            "external_image_policy_mismatch",
            "Image transmission authorization digest does not match outbound image.",
            policy_id=decision.policy_id,
        )

    if (
        isinstance(decision.image_size_bytes, bool)
        or not isinstance(decision.image_size_bytes, int)
        or decision.image_size_bytes != expected.image_size_bytes
    ):
        _deny(
            "external_image_policy_mismatch",
            "Image transmission authorization image_size_bytes does not match outbound image.",
            policy_id=decision.policy_id,
        )

    check_now = _as_utc(now or datetime.now(timezone.utc))
    issued = _as_utc(decision.issued_at)
    expires = _as_utc(decision.expires_at)
    if issued > check_now + timedelta(seconds=MAX_CLOCK_SKEW_SECONDS):
        _deny(
            "external_image_policy_invalid_time",
            "Image transmission authorization issued_at is in the future.",
            policy_id=decision.policy_id,
        )
    if expires <= check_now or expires <= issued:
        _deny(
            "external_image_policy_expired",
            "Image transmission authorization has expired.",
            policy_id=decision.policy_id,
        )
    if (expires - issued).total_seconds() > MAX_IMAGE_AUTH_TTL_SECONDS:
        _deny(
            "external_image_policy_invalid_time",
            "Image transmission authorization TTL exceeds maximum allowed window.",
            policy_id=decision.policy_id,
        )

    msg = _canonical_image_auth_message(
        authorization_id=decision.authorization_id,
        decision=decision.decision,
        decision_source=decision.decision_source,
        action=decision.action,
        tenant_id=decision.tenant_id,
        user_id=decision.user_id,
        session_id=decision.session_id,
        agent_id=decision.agent_id,
        request_id=decision.request_id,
        provider_id=decision.provider_id,
        model_id=decision.model_id,
        operation=decision.operation,
        purpose=decision.purpose,
        source_module=decision.source_module,
        mime_type=decision.mime_type,
        image_sha256=decision.image_sha256,
        image_size_bytes=decision.image_size_bytes,
        policy_id=decision.policy_id,
        policy_version=decision.policy_version,
        issued_at=issued,
        expires_at=expires,
    )
    expected_sig = _compute_hmac_hex(bytes(verification_key), msg)
    if not hmac.compare_digest(decision.signature, expected_sig):
        _deny(
            "external_image_policy_signature_invalid",
            "Image transmission authorization signature verification failed.",
            policy_id=decision.policy_id,
        )
    return decision
