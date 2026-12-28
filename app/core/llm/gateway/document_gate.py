"""External document & web URL egress gate for OCR, crawlers, and file fetches (Stage 3.3)."""

from __future__ import annotations

import ipaddress
import logging
from typing import Optional
from urllib.parse import urlparse

from app.modules.privacy_gateway.config import PrivacyGatewayConfig
from app.modules.privacy_gateway.schemas import PrivacyRequestContext

from .context import validate_egress_context
from .exceptions import EgressEnforcementError
from .telemetry import log_gateway_event


def _is_unsafe_internal_host(hostname: Optional[str]) -> bool:
    if not hostname:
        return True
    lowered = hostname.strip().lower().rstrip(".")
    if lowered in {"localhost", "metadata.google.internal", "metadata", "169.254.169.254"}:
        return True
    if lowered.endswith(".local") or lowered.endswith(".internal"):
        return True
    try:
        ip_obj = ipaddress.ip_address(lowered)
        return (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        )
    except ValueError:
        return False


class DocumentEgressGate:
    """Fail-closed policy & secret gate ahead of external OCR and external URL crawlers."""

    @staticmethod
    def assert_external_ocr_allowed(
        *,
        tenant_id: Optional[str],
        agent_id: Optional[str] = None,
        filename: str = "document.pdf",
        byte_count: int = 0,
        allow_external_ocr: Optional[bool] = None,
        strict_local_only: Optional[bool] = None,
        privacy_context: Optional[PrivacyRequestContext] = None,
    ) -> None:
        """Verify tenant policy and Privacy Gateway readiness before external OCR upload (e.g. Gdocz)."""
        from app.core.llm.deepinfra_runtime import get_shared_privacy_gateway

        gw = get_shared_privacy_gateway()
        cfg = gw.config
        if not cfg.enabled or not cfg.fail_closed:
            raise EgressEnforcementError(
                "Privacy Gateway is disabled; external document OCR transmission denied.",
                privacy_code="gateway_disabled",
                provider_id="gdocz",
                operation="document_ocr",
            )
        if strict_local_only is True or allow_external_ocr is False:
            raise EgressEnforcementError(
                "External cloud document OCR blocked by strict local privacy policy.",
                privacy_code="strict_local_only_policy",
                provider_id="gdocz",
                operation="document_ocr",
            )
        if privacy_context is not None:
            ctx = validate_egress_context(privacy_context, operation="document_ocr")
            req_id = ctx.request_id
            eff_tenant = str(ctx.tenant_id)
        else:
            clean_tid = (str(tenant_id or "").strip())
            if not clean_tid or clean_tid.lower() in {"default", "unknown", "none", "null", "00000000-0000-0000-0000-000000000000"}:
                raise EgressEnforcementError(
                    "External document OCR requires verified tenant identity.",
                    privacy_code="missing_tenant_identity",
                    provider_id="gdocz",
                    operation="document_ocr",
                )
            req_id = None
            eff_tenant = clean_tid

        log_gateway_event(
            "document_ocr_egress_authorized",
            request_id=req_id,
            tenant_id=eff_tenant,
            agent_id=agent_id,
            provider_id="gdocz",
            operation="document_ocr",
            byte_count=max(0, int(byte_count)),
            outcome="authorized",
        )

    @staticmethod
    def validate_external_url_egress(
        url: str,
        *,
        tenant_id: Optional[str] = None,
        source_module: str = "crawler",
        strict_local_only: bool = False,
        allow_private_hosts: bool = False,
    ) -> str:
        """Validate URL scheme/host and privacy policy before external web fetch or crawl."""
        if strict_local_only:
            raise EgressEnforcementError(
                "External URL access blocked by strict local privacy policy.",
                privacy_code="strict_local_only_policy",
                source_module=source_module,
                operation="url_egress",
            )
        raw = (url or "").strip()
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise EgressEnforcementError(
                "Invalid URL scheme or empty host for external egress.",
                privacy_code="invalid_external_url",
                source_module=source_module,
                operation="url_egress",
            )
        if parsed.username or parsed.password:
            raise EgressEnforcementError(
                "Embedded credentials in external URL are prohibited.",
                privacy_code="url_embedded_credentials_denied",
                source_module=source_module,
                operation="url_egress",
            )
        if not allow_private_hosts and _is_unsafe_internal_host(parsed.hostname):
            raise EgressEnforcementError(
                "External URL targeting private/loopback/metadata host is blocked.",
                privacy_code="ssrf_host_blocked",
                source_module=source_module,
                operation="url_egress",
            )
        log_gateway_event(
            "url_egress_authorized",
            tenant_id=tenant_id,
            source_module=source_module,
            operation="url_egress",
            outcome="authorized",
        )
        return raw

    @staticmethod
    def sanitize_extracted_web_text(
        text: str,
        *,
        context: PrivacyRequestContext,
    ) -> str:
        """Inspect and sanitize externally fetched web/crawl text locally before downstream AI/storage."""
        from app.core.llm.deepinfra_runtime import get_shared_privacy_gateway

        if not text:
            return ""
        validated = validate_egress_context(context, operation="web_content_sanitize")
        gw = get_shared_privacy_gateway()
        res, scope = gw.sanitize(text, context=validated)
        scope.clear()
        return res.sanitized_text
