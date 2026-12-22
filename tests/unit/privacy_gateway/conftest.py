"""Shared synthetic fixtures and checksum generators for Privacy Gateway tests.

All values generated here are purely synthetic mathematical fixtures; no real PII
or live credentials appear anywhere in the test suite.
"""

import base64
import json
import pytest

from app.modules.privacy_gateway import PrivacyGateway, PrivacyGatewayConfig
from app.modules.privacy_gateway.detection.base import _GSTIN_CHARSET, _VERHOEFF_D, _VERHOEFF_P

# Inverse Verhoeff permutation for generating syntactically valid synthetic Aadhaar numbers
_VERHOEFF_INV = (0, 4, 3, 2, 1, 5, 6, 7, 8, 9)


def make_synthetic_aadhaar(prefix_11: str = "23456789012") -> str:
    """Compute a valid 12-digit Verhoeff synthetic Aadhaar from an 11-digit prefix."""
    assert len(prefix_11) == 11 and prefix_11.isdigit() and prefix_11[0] not in ("0", "1")
    c = 0
    for i, ch in enumerate(reversed(prefix_11)):
        c = _VERHOEFF_D[c][_VERHOEFF_P[(i + 1) % 8][int(ch)]]
    return prefix_11 + str(_VERHOEFF_INV[c])


def make_synthetic_gstin(prefix_14: str = "29ABCPE1234F1Z") -> str:
    """Compute a valid 15-char synthetic GSTIN with Mod-36 check digit."""
    assert len(prefix_14) == 14
    n = len(_GSTIN_CHARSET)
    total = 0
    for idx, ch in enumerate(prefix_14):
        cp = _GSTIN_CHARSET.find(ch)
        factor = 1 if idx % 2 == 0 else 2
        d = factor * cp
        total += (d // n) + (d % n)
    check = (n - (total % n)) % n
    return prefix_14 + _GSTIN_CHARSET[check]


def make_synthetic_jwt(sub: str = "synth-user") -> str:
    """Build a synthetic JWT token with valid base64url JSON header/payload and dummy signature."""
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps({"sub": sub, "iat": 1700000000}).encode()).rstrip(b"=").decode()
    sig = "SYNTH_DUMMY_SIGNATURE_SEGMENT_XYZ123"
    return f"{header}.{payload}.{sig}"


@pytest.fixture(scope="module")
def gateway() -> PrivacyGateway:
    """Shared offline-warmed PrivacyGateway instance for fast unit tests."""
    gw = PrivacyGateway(PrivacyGatewayConfig())
    gw.warmup()
    return gw
