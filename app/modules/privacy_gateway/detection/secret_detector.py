"""Local secrets, credentials, tokens, private keys, and connection-string detector.

All secret entity types mark `is_secret=True` so transformation enforces irreversible
redaction and never records reversible plaintext mappings.
"""

from __future__ import annotations

import base64
import json
import math
import re
from typing import Dict, List, Optional, Sequence

from ..schemas import CanonicalEntityType, EntityDetection, SECRET_ENTITY_TYPES
from .base import BaseDetector, get_entity_profile

_PEM_KEY_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]{1,32})?PRIVATE KEY-----[\s\S]{16,8192}?-----END (?:[A-Z0-9 ]{1,32})?PRIVATE KEY-----"
)

# Authenticated connection URIs (captures user:password@host... incl. SQLAlchemy +driver schemes)
_DSN_URI_RE = re.compile(
    r"\b((?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqp|amqps|mssql|oracle|cockroachdb)"
    r"(?:\+[a-z0-9_]+)?://[^\s:@/'\"`<>]+:[^\s@/'\"`<>]+@[^\s'\"`<>]+)",
    re.IGNORECASE,
)

# ADO/ODBC semicolon-delimited credential connection strings
_ODBC_PWD_RE = re.compile(
    r"(?i)(?:Server|Data\s+Source|Host)\s*=[^;\n]+;[^\n]*?(?:Password|Pwd)\s*=\s*([^;\s'\"`]+)"
)

_JWT_RE = re.compile(r"\b(eyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,})\b")

# Recognized cloud credential prefixes & labeled secrets
_AWS_KEY_RE = re.compile(r"\b((?:AKIA|ASIA)[0-9A-Z]{16})\b")
_AWS_SECRET_ASSIGN_RE = re.compile(
    r"""(?i)\baws_secret_access_key\s*(?:=|:|is)\s*['"]?([A-Za-z0-9/+=]{32,64})['"]?"""
)
_GCP_API_KEY_RE = re.compile(r"\b(AIza[0-9A-Za-z\-_]{32,48})\b")
_AZURE_CONN_KEY_RE = re.compile(r"(?i)\bAccountKey\s*=\s*([A-Za-z0-9+/=]{24,128})")

# Recognizable API keys from OpenAI, Anthropic, GitHub, GitLab, Slack, HuggingFace, Langfuse, SendGrid, Stripe
_PREFIXED_API_KEYS_RE = re.compile(
    r"\b("
    r"sk-(?:proj-|ant-[A-Za-z0-9_-]+-)?[A-Za-z0-9_-]{16,}"
    r"|(?:sk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{16,}"
    r"|xox[baprs]-[A-Za-z0-9\-]{12,}"
    r"|hf_[A-Za-z0-9]{20,}"
    r"|lf_(?:pk|sk)_[A-Za-z0-9_\-]{12,}"
    r"|SG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}"
    r")\b"
)

_LABELED_API_KEY_RE = re.compile(
    r"""(?i)\b(?:api[\s_\-]?key|x-api-key|secret[\s_\-]?key|client[\s_\-]?secret)\s*(?:is|=|:)\s*['"]?([A-Za-z0-9_\-./+=]{12,128})['"]?"""
)

_BEARER_TOKEN_RE = re.compile(
    r"(?i)\bBearer\s+([A-Za-z0-9\-._~+/]{16,}=*)\b"
)

_LABELED_TOKEN_RE = re.compile(
    r"""(?i)\b(?:access[\s_\-]?token|refresh[\s_\-]?token|oauth[\s_\-]?token|auth[\s_\-]?token|session[\s_\-]?token)\s*(?:is|=|:)\s*['"]?([A-Za-z0-9\-._~+/=]{12,256})['"]?"""
)

_PASSWORD_ASSIGN_RE = re.compile(
    r"""(?i)\b(?:password|passwd|pwd|db_password|passphrase)\s*(?:is|=|:)\s*['"]?([^\s'"]{6,128})['"]?"""
)

_NON_SECRET_PLACEHOLDER_WORDS = frozenset(
    {
        "changeme",
        "your_api_key",
        "your-api-key",
        "your_token",
        "replace_me",
        "placeholder",
        "undefined",
        "null",
        "none",
        "true",
        "false",
        "required",
        "optional",
    }
)


def _shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    freq: Dict[str, int] = {}
    for ch in value:
        freq[ch] = freq.get(ch, 0) + 1
    length = float(len(value))
    return -sum((c / length) * math.log2(c / length) for c in freq.values())


def _is_plausible_secret_value(value: str, *, min_entropy: float = 2.4) -> bool:
    lowered = value.strip().lower()
    if lowered in _NON_SECRET_PLACEHOLDER_WORDS:
        return False
    if lowered.startswith("[redacted") or (lowered.startswith("<") and lowered.endswith(">")):
        return False
    # High-confidence multi-class or sufficiently entropic literal
    return _shannon_entropy(value) >= min_entropy


def _valid_jwt_header(token: str) -> bool:
    try:
        header_b64 = token.split(".", 1)[0]
        padded = header_b64 + "=" * (-len(header_b64) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        obj = json.loads(decoded.decode("utf-8"))
        return isinstance(obj, dict) and ("alg" in obj or "typ" in obj)
    except Exception:
        return False


class SecretDetector(BaseDetector):
    """High-precision secret, token, password, private key, and DSN detector."""

    name = "secret_detector"

    def detect(
        self,
        text: str,
        *,
        enabled_entities: Optional[Sequence[str]] = None,
    ) -> List[EntityDetection]:
        if not text:
            return []

        enabled_set = set(enabled_entities) if enabled_entities is not None else None
        detections: List[EntityDetection] = []

        def is_enabled(entity_type: str) -> bool:
            if entity_type in SECRET_ENTITY_TYPES:
                return True
            return enabled_set is None or entity_type in enabled_set

        def add(
            entity_type: CanonicalEntityType,
            start: int,
            end: int,
            confidence: float,
            rule: str,
        ) -> None:
            etype = entity_type.value
            if not is_enabled(etype):
                return
            cat, sens, prio, is_secret = get_entity_profile(etype)
            detections.append(
                EntityDetection(
                    entity_type=etype,
                    category=cat,
                    sensitivity=sens,
                    start=start,
                    end=end,
                    confidence=confidence,
                    source=self.name,
                    is_secret=is_secret,
                    priority=prio,
                    metadata={"rule": rule, "redaction_mandatory": True},
                )
            )

        # 1. PEM Private Keys
        for m in _PEM_KEY_RE.finditer(text):
            add(CanonicalEntityType.PRIVATE_KEY, m.start(), m.end(), 0.99, "pem_private_key")

        # 2. Database / Service Connection Strings with Embedded Credentials
        for m in _DSN_URI_RE.finditer(text):
            add(CanonicalEntityType.DB_CONNECTION_STRING, m.start(1), m.end(1), 0.97, "dsn_uri_credentials")
        for m in _ODBC_PWD_RE.finditer(text):
            if _is_plausible_secret_value(m.group(1), min_entropy=1.8):
                add(CanonicalEntityType.DB_CONNECTION_STRING, m.start(1), m.end(1), 0.93, "odbc_password")

        # 3. Cloud Provider Credentials
        for m in _AWS_KEY_RE.finditer(text):
            add(CanonicalEntityType.CLOUD_CREDENTIAL, m.start(1), m.end(1), 0.96, "aws_access_key_id")
        for m in _AWS_SECRET_ASSIGN_RE.finditer(text):
            if _is_plausible_secret_value(m.group(1), min_entropy=2.8):
                add(CanonicalEntityType.CLOUD_CREDENTIAL, m.start(1), m.end(1), 0.96, "aws_secret_key")
        for m in _GCP_API_KEY_RE.finditer(text):
            add(CanonicalEntityType.CLOUD_CREDENTIAL, m.start(1), m.end(1), 0.95, "gcp_api_key")
        for m in _AZURE_CONN_KEY_RE.finditer(text):
            if _is_plausible_secret_value(m.group(1), min_entropy=2.6):
                add(CanonicalEntityType.CLOUD_CREDENTIAL, m.start(1), m.end(1), 0.95, "azure_account_key")

        # 4. JWT Tokens (header JSON validated)
        for m in _JWT_RE.finditer(text):
            if _valid_jwt_header(m.group(1)):
                add(CanonicalEntityType.JWT_TOKEN, m.start(1), m.end(1), 0.98, "jwt_validated")

        # 5. API Keys
        for m in _PREFIXED_API_KEYS_RE.finditer(text):
            add(CanonicalEntityType.API_KEY, m.start(1), m.end(1), 0.96, "prefixed_api_key")
        for m in _LABELED_API_KEY_RE.finditer(text):
            val = m.group(1)
            if _is_plausible_secret_value(val, min_entropy=2.5):
                add(CanonicalEntityType.API_KEY, m.start(1), m.end(1), 0.91, "labeled_api_key")

        # 6. Access / OAuth / Bearer Tokens
        for m in _BEARER_TOKEN_RE.finditer(text):
            val = m.group(1)
            if not _valid_jwt_header(val) and _is_plausible_secret_value(val, min_entropy=2.5):
                add(CanonicalEntityType.ACCESS_TOKEN, m.start(1), m.end(1), 0.92, "bearer_token")
        for m in _LABELED_TOKEN_RE.finditer(text):
            val = m.group(1)
            if not _valid_jwt_header(val) and _is_plausible_secret_value(val, min_entropy=2.4):
                add(CanonicalEntityType.ACCESS_TOKEN, m.start(1), m.end(1), 0.90, "labeled_token")

        # 7. Passwords
        for m in _PASSWORD_ASSIGN_RE.finditer(text):
            val = m.group(1).rstrip(".,;)")
            if len(val) >= 6 and _is_plausible_secret_value(val, min_entropy=2.0):
                end_pos = m.start(1) + len(val)
                add(CanonicalEntityType.PASSWORD, m.start(1), end_pos, 0.90, "password_assignment")

        return detections
