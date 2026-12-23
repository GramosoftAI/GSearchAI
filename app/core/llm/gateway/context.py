"""Strict egress identity context and provider target validation (Stage 3.1).

SECURITY RULES:
- Never infer tenant_id, user_id, session_id, agent_id, or request_id from prompt text.
- Never silently generate missing tenant/user/session/agent identifiers.
- Reject untrusted/reserved provider identifiers such as 'user', 'user_input', or 'untrusted'.
"""

from __future__ import annotations

import re
from typing import FrozenSet, Tuple

from .exceptions import EgressContextValidationError, ProviderConfigurationError

REQUIRED_CONTEXT_FIELDS: Tuple[str, ...] = (
    "request_id",
    "tenant_id",
    "user_id",
    "session_id",
    "agent_id",
)

_SAFE_IDENTITY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SAFE_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{2,64}$")
_SAFE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9_.:/-]{2,128}$")

FORBIDDEN_PROVIDER_IDS: FrozenSet[str] = frozenset(
    {
        "user",
        "user_input",
        "client",
        "client_input",
        "human",
        "untrusted",
        "unknown",
        "raw_input",
        "direct",
        "webhook_input",
        "prompt",
    }
)


def validate_provider_id(
    provider_id: object,
    *,
    request_id: str | None = None,
    operation: str | None = None,
) -> str:
    """Validate that provider_id is a non-empty, non-reserved safe identifier."""
    if not isinstance(provider_id, str):
        raise ProviderConfigurationError(
            "provider_id must be a non-empty string.",
            request_id=request_id,
            operation=operation,
        )
    cleaned = provider_id.strip()
    if not cleaned or not _SAFE_PROVIDER_ID_RE.fullmatch(cleaned):
        raise ProviderConfigurationError(
            "provider_id format is invalid.",
            request_id=request_id,
            operation=operation,
        )
    if cleaned.lower() in FORBIDDEN_PROVIDER_IDS:
        raise ProviderConfigurationError(
            "provider_id cannot use a reserved untrusted source label.",
            request_id=request_id,
            provider_id=cleaned,
            operation=operation,
        )
    return cleaned


def validate_model_id(
    model_id: object,
    *,
    request_id: str | None = None,
    provider_id: str | None = None,
    operation: str | None = None,
) -> str:
    """Validate that model_id is a non-empty safe model identifier."""
    if not isinstance(model_id, str):
        raise ProviderConfigurationError(
            "model_id must be a non-empty string.",
            request_id=request_id,
            provider_id=provider_id,
            operation=operation,
        )
    cleaned = model_id.strip()
    if not cleaned or not _SAFE_MODEL_ID_RE.fullmatch(cleaned):
        raise ProviderConfigurationError(
            "model_id format is invalid.",
            request_id=request_id,
            provider_id=provider_id,
            operation=operation,
        )
    return cleaned


def validate_egress_context(
    context: object,
    *,
    operation: str | None = None,
):
    """Validate that an explicit `PrivacyRequestContext` carries all required identity fields.

    Returns the validated `PrivacyRequestContext` without mutating or inventing identifiers.
    """
    from app.modules.privacy_gateway.schemas import PrivacyRequestContext

    if context is None or not isinstance(context, PrivacyRequestContext):
        raise EgressContextValidationError(
            "Explicit PrivacyRequestContext is required for all outbound AI requests.",
            missing_fields=REQUIRED_CONTEXT_FIELDS,
            operation=operation,
        )

    missing: list[str] = []
    invalid: list[str] = []
    for field_name in REQUIRED_CONTEXT_FIELDS:
        raw = getattr(context, field_name, None)
        if not isinstance(raw, str) or not raw.strip():
            missing.append(field_name)
        elif not _SAFE_IDENTITY_RE.fullmatch(raw.strip()):
            invalid.append(field_name)

    req_id = context.request_id.strip() if isinstance(context.request_id, str) and context.request_id.strip() else None
    if missing:
        raise EgressContextValidationError(
            f"PrivacyRequestContext missing required identity field(s): {', '.join(missing)}.",
            missing_fields=tuple(missing),
            request_id=req_id,
            operation=operation,
        )
    if invalid:
        raise EgressContextValidationError(
            f"PrivacyRequestContext contains invalid identifier format in: {', '.join(invalid)}.",
            missing_fields=tuple(invalid),
            request_id=req_id,
            operation=operation,
        )

    # Reject reserved untrusted or blank source/purpose values cleanly
    if not context.source_module or not _SAFE_IDENTITY_RE.fullmatch(context.source_module.strip()):
        raise EgressContextValidationError(
            "PrivacyRequestContext requires a valid source_module token.",
            missing_fields=("source_module",),
            request_id=req_id,
            operation=operation,
        )
    if not context.purpose or not _SAFE_IDENTITY_RE.fullmatch(context.purpose.strip()):
        raise EgressContextValidationError(
            "PrivacyRequestContext requires a valid purpose token.",
            missing_fields=("purpose",),
            request_id=req_id,
            operation=operation,
        )
    return context
