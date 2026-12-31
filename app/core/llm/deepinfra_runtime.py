"""Shared DeepInfra Universal AI Gateway runtime and trusted ContextVar propagation (Phase 3.2).

SECURITY RULES:
- Never invent or infer tenant_id, user_id, session_id, agent_id, request_id, source_module,
  or purpose when missing. Missing or invalid context MUST fail closed.
- External image transmission remains default-deny (`image_authorizer=None`).
- Persistent mappings remain disabled by default (governed by `PrivacyGatewayConfig.from_app_settings`).
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
import secrets
import threading
from typing import Any, Awaitable, Callable, Iterator, Optional

import httpx

from app.core.config import get_settings
from app.core.llm.gateway import (
    EgressContextValidationError,
    ImageTransmissionAuthorization,
    ImageTransmissionAuthorizationRequest,
    ImageTransmissionAuthorizer,
    OpenAICompatibleProviderAdapter,
    ProviderRegistry,
    UniversalAIGatewayClient,
    validate_egress_context,
)
from app.core.llm.gateway.image_auth import sign_image_transmission_authorization
from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig
from app.modules.privacy_gateway.policy import PolicyAction, load_tenant_policies_for_context
from app.modules.privacy_gateway.schemas import PrivacyRequestContext

from .deepinfra_adapter import DeepInfraProviderAdapter

_FORBIDDEN_IDENTITY_SENTINELS = frozenset(
    {
        "default",
        "ephemeral",
        "unknown",
        "anonymous",
        "system",
        "none",
        "null",
        "n/a",
        "00000000-0000-0000-0000-000000000000",
    }
)


def _normalize_required_identity(value: Any, field_name: str, *, operation: str | None = None) -> str:
    """Validate and normalize one trusted identity field without inventing defaults."""
    if value is None or isinstance(value, bool):
        raise EgressContextValidationError(
            f"PrivacyRequestContext missing required identity field(s): {field_name}.",
            missing_fields=(field_name,),
            operation=operation,
        )
    cleaned = str(value).strip()
    if not cleaned or cleaned.lower() in _FORBIDDEN_IDENTITY_SENTINELS:
        raise EgressContextValidationError(
            f"PrivacyRequestContext missing or forbidden placeholder value for: {field_name}.",
            missing_fields=(field_name,),
            operation=operation,
        )
    return cleaned


def build_trusted_privacy_context(
    *,
    request_id: Any,
    tenant_id: Any,
    user_id: Any,
    session_id: Any,
    agent_id: Any,
    source_module: str,
    purpose: str,
    operation: str | None = None,
) -> PrivacyRequestContext:
    """Build and strictly validate a `PrivacyRequestContext` from verified caller identity.

    Rejects missing, blank, or placeholder/sentinel identifiers (such as `'default'`,
    `'ephemeral'`, `'unknown'`, or the all-zero UUID) and NEVER invents ownership values.
    """
    missing: list[str] = []
    values: dict[str, str] = {}
    raw_fields = {
        "request_id": request_id,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "session_id": session_id,
        "agent_id": agent_id,
    }
    for name, raw in raw_fields.items():
        if raw is None or isinstance(raw, bool):
            missing.append(name)
            continue
        cleaned = str(raw).strip()
        if not cleaned or cleaned.lower() in _FORBIDDEN_IDENTITY_SENTINELS:
            missing.append(name)
            continue
        values[name] = cleaned

    if missing:
        req_id = values.get("request_id")
        raise EgressContextValidationError(
            f"PrivacyRequestContext missing or forbidden placeholder field(s): {', '.join(missing)}.",
            missing_fields=tuple(missing),
            request_id=req_id,
            operation=operation,
        )

    clean_source = _normalize_required_identity(source_module, "source_module", operation=operation)
    clean_purpose = _normalize_required_identity(purpose, "purpose", operation=operation)

    candidate = PrivacyRequestContext(
        request_id=values["request_id"],
        tenant_id=values["tenant_id"],
        user_id=values["user_id"],
        session_id=values["session_id"],
        agent_id=values["agent_id"],
        source_module=clean_source,
        purpose=clean_purpose,
    )
    return validate_egress_context(candidate, operation=operation)

_active_privacy_context: ContextVar[Optional[PrivacyRequestContext]] = ContextVar(
    "gsearchai_active_privacy_context",
    default=None,
)

_runtime_lock = threading.RLock()
_shared_privacy_gateway: Optional[PrivacyGateway] = None
_shared_deepinfra_gateway_client: Optional[UniversalAIGatewayClient] = None


def bind_privacy_context(context: PrivacyRequestContext, *, operation: str | None = None) -> Token:
    """Validate and bind a trusted `PrivacyRequestContext` to the current async execution context."""
    validated = validate_egress_context(context, operation=operation)
    return _active_privacy_context.set(validated)


def reset_privacy_context(token: Token) -> None:
    """Reset the active `PrivacyRequestContext` ContextVar using its bound token."""
    _active_privacy_context.reset(token)


def get_active_privacy_context() -> Optional[PrivacyRequestContext]:
    """Return the currently bound trusted `PrivacyRequestContext`, if any."""
    return _active_privacy_context.get()


@contextmanager
def privacy_request_context(
    context: PrivacyRequestContext,
    *,
    operation: str | None = None,
) -> Iterator[PrivacyRequestContext]:
    """Context manager propagating a validated `PrivacyRequestContext` across DeepInfra calls."""
    validated = validate_egress_context(context, operation=operation)
    token = _active_privacy_context.set(validated)
    try:
        yield validated
    finally:
        reset_privacy_context(token)


def resolve_privacy_context(
    explicit: Optional[PrivacyRequestContext] = None,
    *,
    operation: str | None = None,
) -> PrivacyRequestContext:
    """Resolve explicit or ContextVar-bound identity strictly fail-closed.

    Never fabricates default, global, service-account, or inferred identifiers.
    """
    candidate = explicit if explicit is not None else _active_privacy_context.get()
    return validate_egress_context(candidate, operation=operation)


def get_shared_privacy_gateway() -> PrivacyGateway:
    """Return the process-wide `PrivacyGateway` initialized from application settings."""
    global _shared_privacy_gateway
    if _shared_privacy_gateway is None:
        with _runtime_lock:
            if _shared_privacy_gateway is None:
                settings = get_settings()
                cfg = PrivacyGatewayConfig.from_app_settings(settings)
                _shared_privacy_gateway = PrivacyGateway(cfg)
    return _shared_privacy_gateway


def build_deepinfra_gateway_client(
    *,
    privacy_gateway: Optional[PrivacyGateway] = None,
    api_key_provider: Optional[Callable[[], str]] = None,
    base_url_provider: Optional[Callable[[], str]] = None,
    http_client_getter: Optional[Callable[[], Awaitable[httpx.AsyncClient]]] = None,
    embedding_http_client_getter: Optional[Callable[[float], httpx.AsyncClient]] = None,
    llm_concurrency: Optional[int] = None,
    embedding_concurrency: int = 25,
    image_authorizer: Optional[ImageTransmissionAuthorizer] = None,
    image_auth_key: Optional[bytes] = None,
) -> UniversalAIGatewayClient:
    """Construct a `UniversalAIGatewayClient` with `DeepInfraProviderAdapter` registered."""
    settings = get_settings()
    gw = privacy_gateway if privacy_gateway is not None else get_shared_privacy_gateway()
    adapter = DeepInfraProviderAdapter(
        api_key_provider=api_key_provider or (lambda: get_settings().deepinfra_api_key),
        base_url_provider=base_url_provider or (lambda: get_settings().deepinfra_api_url),
        http_client_getter=http_client_getter,
        embedding_http_client_getter=embedding_http_client_getter,
        llm_concurrency=(
            llm_concurrency
            if llm_concurrency is not None
            else int(getattr(settings, "ingestion_llm_concurrency", 8))
        ),
        embedding_concurrency=embedding_concurrency,
    )
    openai_compat_adapter = OpenAICompatibleProviderAdapter(
        api_key_provider=api_key_provider
        or (lambda: getattr(get_settings(), "openai_api_key", None) or get_settings().deepinfra_api_key),
        base_url_provider=base_url_provider
        or (lambda: getattr(get_settings(), "openai_base_url", None) or get_settings().deepinfra_api_url),
    )
    registry = ProviderRegistry()
    registry.register(adapter)
    registry.register(openai_compat_adapter)
    return UniversalAIGatewayClient(
        privacy_gateway=gw,
        registry=registry,
        image_authorizer=image_authorizer,
        image_auth_key=image_auth_key,
        policy_loader=load_tenant_policies_for_context,
    )


class _PolicyEngineImageAuthorizer:
    """Default policy-bound image authorizer evaluating PrivacyGateway policy decisions."""

    def __init__(self, gateway: PrivacyGateway, signing_key: bytes) -> None:
        self._gateway = gateway
        self._signing_key = signing_key

    async def authorize_image_transmission(
        self,
        request: ImageTransmissionAuthorizationRequest,
    ) -> Optional[ImageTransmissionAuthorization]:
        cfg = self._gateway.config
        decision = "denied"
        policy_id: Optional[str] = "pgw-default-image-policy"
        if cfg.enabled and cfg.fail_closed and request.source_module == "instant_pdf_ocr":
            ctx = PrivacyRequestContext(
                request_id=request.request_id,
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                session_id=request.session_id,
                agent_id=request.agent_id,
                source_module=request.source_module,
                purpose=request.purpose,
                provider_id=request.provider_id,
                model_id=request.model_id,
            )
            eval_res = self._gateway.policy_engine.evaluate(
                [],
                context=ctx,
                default_mode=cfg.default_transform_mode,
            )
            if not eval_res.blocked and not eval_res.approval_required and not any(
                d.action == PolicyAction.BLOCK for d in eval_res.decisions
            ):
                decision = "approved"
        return sign_image_transmission_authorization(
            request,
            signing_key=self._signing_key,
            decision=decision,  # type: ignore[arg-type]
            policy_id=policy_id,
            policy_version=1,
            ttl_seconds=60,
        )


def get_deepinfra_gateway_client() -> UniversalAIGatewayClient:
    """Return the process-wide `UniversalAIGatewayClient` wired to `DeepInfraProviderAdapter`."""
    global _shared_deepinfra_gateway_client
    if _shared_deepinfra_gateway_client is None:
        with _runtime_lock:
            if _shared_deepinfra_gateway_client is None:
                gw = get_shared_privacy_gateway()
                raw_key = gw.config.resolve_key_material(gw.config.active_key_id)
                img_key = (
                    raw_key.encode("utf-8")[:32].ljust(32, b"\x00")
                    if raw_key and len(raw_key) >= 32
                    else secrets.token_bytes(32)
                )
                _shared_deepinfra_gateway_client = build_deepinfra_gateway_client(
                    privacy_gateway=gw,
                    image_authorizer=_PolicyEngineImageAuthorizer(gw, img_key),
                    image_auth_key=img_key,
                )
    return _shared_deepinfra_gateway_client
