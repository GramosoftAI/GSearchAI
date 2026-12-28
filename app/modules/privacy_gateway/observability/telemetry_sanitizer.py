"""Centralized Phase 6 Telemetry, Logging & Langfuse Scrubbing Engine.

Uses local deterministic SecretDetector + RegexDetector (no spaCy NLP overhead,
no external network calls) so logs, error tables, analytics query logs, and
Langfuse trace spans never store plaintext secrets or unredacted PII.
"""

from __future__ import annotations

from functools import lru_cache
import logging
import re
from typing import Any, FrozenSet, List, Optional, Tuple

from ..detection.overlap_resolver import find_protected_spans, resolve_overlaps
from ..detection.regex_detector import RegexDetector
from ..detection.secret_detector import SecretDetector
from ..schemas import EntityCategory, EntityDetection, is_secret_entity

SENSITIVE_TELEMETRY_KEYS: FrozenSet[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "secret_key",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "authorization",
        "bearer",
        "cookie",
        "set_cookie",
        "private_key",
        "client_secret",
        "connection_string",
        "encrypted_credentials",
        "wrapped_dek",
        "ciphertext",
        "plaintext",
        "original_value",
        "raw_text",
        "database_url",
        "dsn",
    }
)

_KEY_REDACTION = "[REDACTED_CREDENTIAL]"
_DSN_RE = re.compile(
    r"(?:postgres(?:ql)?|mysql|mssql|mongodb(?:\+srv)?|redis|amqp|neo4j(?:\+s)?)://[^\s\"'<>]+",
    re.IGNORECASE,
)


@lru_cache(maxsize=1)
def _get_fast_detectors() -> Tuple[SecretDetector, RegexDetector]:
    return SecretDetector(), RegexDetector()


def _apply_redactions(
    text: str,
    detections: List[EntityDetection],
    *,
    scrub_secrets: bool,
    scrub_pii: bool,
) -> str:
    if not detections:
        return text
    ordered = sorted(detections, key=lambda d: (d.start, d.end))
    parts: List[str] = []
    cursor = 0
    for det in ordered:
        if det.start < cursor or det.end <= det.start:
            continue
        secret_flag = is_secret_entity(det) or det.category == EntityCategory.SECRET
        if secret_flag and not scrub_secrets:
            continue
        if (not secret_flag) and not scrub_pii:
            continue
        parts.append(text[cursor : det.start])
        parts.append("[REDACTED_SECRET]" if secret_flag else f"[REDACTED_{det.entity_type}]")
        cursor = det.end
    if cursor == 0:
        return text
    parts.append(text[cursor:])
    return "".join(parts)


def sanitize_telemetry_text(
    text: Any,
    *,
    max_len: Optional[int] = None,
    scrub_secrets: bool = True,
    scrub_pii: bool = True,
) -> str:
    """Scrub secrets and PII from arbitrary log, error, analytics, or trace text."""
    if text is None:
        return ""
    raw = str(text)
    if not raw:
        return ""

    try:
        scrubbed = _DSN_RE.sub("[REDACTED_SECRET]", raw) if scrub_secrets else raw
        secret_detector, regex_detector = _get_fast_detectors()

        detections: List[EntityDetection] = []
        if scrub_secrets:
            detections.extend(secret_detector.detect(scrubbed))
        if scrub_pii:
            detections.extend(regex_detector.detect(scrubbed))

        if detections:
            resolved = resolve_overlaps(detections, protected_spans=find_protected_spans(scrubbed))
            scrubbed = _apply_redactions(
                scrubbed,
                resolved,
                scrub_secrets=scrub_secrets,
                scrub_pii=scrub_pii,
            )

        if max_len is not None and max_len >= 0 and len(scrubbed) > max_len:
            return scrubbed[:max_len] + "..."
        return scrubbed
    except Exception:
        # Fail closed on telemetry scrubber failure so secrets can never leak cleanly
        return "[REDACTED_BY_PRIVACY_TELEMETRY_GUARD]"


def sanitize_telemetry_payload(
    payload: Any,
    *,
    max_str_len: int = 512,
    scrub_secrets: bool = True,
    scrub_pii: bool = True,
    _depth: int = 0,
) -> Any:
    """Recursively sanitize dicts, sequences, and strings for logs/telemetry/traces."""
    if _depth > 8:
        return "[TRUNCATED]"
    if payload is None or isinstance(payload, (bool, int, float)):
        return payload
    if isinstance(payload, str):
        return sanitize_telemetry_text(
            payload,
            max_len=max_str_len,
            scrub_secrets=scrub_secrets,
            scrub_pii=scrub_pii,
        )
    if isinstance(payload, dict):
        clean: dict[str, Any] = {}
        for k, v in payload.items():
            key_str = str(k)
            key_low = key_str.strip().lower().replace("-", "_")
            if key_low in SENSITIVE_TELEMETRY_KEYS or any(
                tok in key_low for tok in ("password", "secret", "private_key", "api_key", "token")
            ):
                clean[key_str] = _KEY_REDACTION
            else:
                clean[key_str] = sanitize_telemetry_payload(
                    v,
                    max_str_len=max_str_len,
                    scrub_secrets=scrub_secrets,
                    scrub_pii=scrub_pii,
                    _depth=_depth + 1,
                )
        return clean
    if isinstance(payload, (list, tuple, set)):
        items = list(payload)[:50]
        return [
            sanitize_telemetry_payload(
                item,
                max_str_len=max_str_len,
                scrub_secrets=scrub_secrets,
                scrub_pii=scrub_pii,
                _depth=_depth + 1,
            )
            for item in items
        ]
    return sanitize_telemetry_text(
        str(payload),
        max_len=max_str_len,
        scrub_secrets=scrub_secrets,
        scrub_pii=scrub_pii,
    )


class PrivacyLogFilter(logging.Filter):
    """Logging filter scrubbing secrets/credentials from log records before output."""

    def __init__(self, *, scrub_pii: bool = False) -> None:
        super().__init__()
        self.scrub_pii = scrub_pii

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        scrubbed = sanitize_telemetry_text(
            rendered,
            scrub_secrets=True,
            scrub_pii=self.scrub_pii,
        )
        if scrubbed != rendered:
            record.msg = scrubbed
            record.args = ()
        return True


def install_log_privacy_filter(logger_obj: Optional[logging.Logger] = None, *, scrub_pii: bool = False) -> None:
    """Attach a single PrivacyLogFilter idempotently to the target logger & its handlers."""
    target = logger_obj or logging.getLogger()
    if not any(isinstance(f, PrivacyLogFilter) for f in target.filters):
        target.addFilter(PrivacyLogFilter(scrub_pii=scrub_pii))
    for handler in getattr(target, "handlers", []):
        if not any(isinstance(f, PrivacyLogFilter) for f in handler.filters):
            handler.addFilter(PrivacyLogFilter(scrub_pii=scrub_pii))
