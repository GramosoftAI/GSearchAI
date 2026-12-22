"""Local detection interfaces, metadata taxonomy, and shared validation helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Protocol, Sequence, Tuple

from ..schemas import (
    CanonicalEntityType,
    EntityCategory,
    EntityDetection,
    SECRET_ENTITY_TYPES,
    SensitivityLevel,
)


class BaseDetector(ABC):
    """Abstract interface implemented by all local detection strategies."""

    name: str = "base"

    @abstractmethod
    def detect(
        self,
        text: str,
        *,
        enabled_entities: Optional[Sequence[str]] = None,
    ) -> List[EntityDetection]:
        """Scan `text` locally (zero external network calls) and return detections."""


class TextSpan(Protocol):
    start: int
    end: int


# Canonical metadata & conflict-resolution priority registry.
# Higher `priority` wins on overlapping or identical spans before confidence/length ties.
ENTITY_METADATA: Dict[str, Tuple[EntityCategory, SensitivityLevel, int]] = {
    # Secrets (highest priority -> always irreversibly redacted)
    CanonicalEntityType.PRIVATE_KEY.value: (EntityCategory.SECRET, SensitivityLevel.CRITICAL, 100),
    CanonicalEntityType.DB_CONNECTION_STRING.value: (EntityCategory.SECRET, SensitivityLevel.CRITICAL, 98),
    CanonicalEntityType.CLOUD_CREDENTIAL.value: (EntityCategory.SECRET, SensitivityLevel.CRITICAL, 96),
    CanonicalEntityType.JWT_TOKEN.value: (EntityCategory.SECRET, SensitivityLevel.CRITICAL, 95),
    CanonicalEntityType.API_KEY.value: (EntityCategory.SECRET, SensitivityLevel.CRITICAL, 94),
    CanonicalEntityType.ACCESS_TOKEN.value: (EntityCategory.SECRET, SensitivityLevel.CRITICAL, 92),
    CanonicalEntityType.PASSWORD.value: (EntityCategory.SECRET, SensitivityLevel.CRITICAL, 90),
    # Validated Checksum & Structured Financial / Indian IDs
    CanonicalEntityType.IN_GSTIN.value: (EntityCategory.INDIAN_ID, SensitivityLevel.HIGH, 86),
    CanonicalEntityType.CREDIT_CARD.value: (EntityCategory.FINANCIAL, SensitivityLevel.CRITICAL, 85),
    CanonicalEntityType.IN_AADHAAR.value: (EntityCategory.INDIAN_ID, SensitivityLevel.CRITICAL, 84),
    CanonicalEntityType.IN_PAN.value: (EntityCategory.INDIAN_ID, SensitivityLevel.HIGH, 80),
    CanonicalEntityType.IN_IFSC.value: (EntityCategory.INDIAN_ID, SensitivityLevel.MEDIUM, 78),
    CanonicalEntityType.IN_DRIVING_LICENCE.value: (EntityCategory.INDIAN_ID, SensitivityLevel.HIGH, 76),
    CanonicalEntityType.IN_PASSPORT.value: (EntityCategory.INDIAN_ID, SensitivityLevel.HIGH, 75),
    CanonicalEntityType.IN_UPI_ID.value: (EntityCategory.INDIAN_ID, SensitivityLevel.HIGH, 74),
    CanonicalEntityType.BANK_ACCOUNT.value: (EntityCategory.FINANCIAL, SensitivityLevel.HIGH, 72),
    # General PII
    CanonicalEntityType.EMAIL_ADDRESS.value: (EntityCategory.GENERAL_PII, SensitivityLevel.MEDIUM, 70),
    CanonicalEntityType.PHONE_NUMBER.value: (EntityCategory.GENERAL_PII, SensitivityLevel.MEDIUM, 66),
    CanonicalEntityType.DATE_OF_BIRTH.value: (EntityCategory.GENERAL_PII, SensitivityLevel.HIGH, 64),
    CanonicalEntityType.PHYSICAL_ADDRESS.value: (EntityCategory.GENERAL_PII, SensitivityLevel.HIGH, 58),
    CanonicalEntityType.PERSON.value: (EntityCategory.GENERAL_PII, SensitivityLevel.MEDIUM, 55),
}


def get_entity_profile(entity_type: str) -> Tuple[EntityCategory, SensitivityLevel, int, bool]:
    """Return `(category, sensitivity, priority, is_secret)` for a canonical or custom entity."""
    if entity_type in ENTITY_METADATA:
        cat, sens, prio = ENTITY_METADATA[entity_type]
        return cat, sens, prio, entity_type in SECRET_ENTITY_TYPES
    return EntityCategory.CUSTOM, SensitivityLevel.HIGH, 68, False


# Labeled prefix/suffix mapping for readable, collision-safe placeholders.
ENTITY_PLACEHOLDER_PREFIX: Dict[str, str] = {
    CanonicalEntityType.PERSON.value: "PERSON",
    CanonicalEntityType.EMAIL_ADDRESS.value: "EMAIL",
    CanonicalEntityType.PHONE_NUMBER.value: "PHONE",
    CanonicalEntityType.PHYSICAL_ADDRESS.value: "ADDRESS",
    CanonicalEntityType.DATE_OF_BIRTH.value: "DOB",
    CanonicalEntityType.IN_AADHAAR.value: "AADHAAR",
    CanonicalEntityType.IN_PAN.value: "PAN",
    CanonicalEntityType.IN_GSTIN.value: "GSTIN",
    CanonicalEntityType.IN_PASSPORT.value: "PASSPORT",
    CanonicalEntityType.IN_IFSC.value: "IFSC",
    CanonicalEntityType.IN_UPI_ID.value: "UPI",
    CanonicalEntityType.IN_DRIVING_LICENCE.value: "DRIVING_LICENCE",
    CanonicalEntityType.CREDIT_CARD.value: "CARD",
    CanonicalEntityType.BANK_ACCOUNT.value: "BANK_ACCOUNT",
    CanonicalEntityType.API_KEY.value: "API_KEY",
    CanonicalEntityType.ACCESS_TOKEN.value: "TOKEN",
    CanonicalEntityType.JWT_TOKEN.value: "JWT",
    CanonicalEntityType.PASSWORD.value: "PASSWORD",
    CanonicalEntityType.PRIVATE_KEY.value: "PRIVATE_KEY",
    CanonicalEntityType.DB_CONNECTION_STRING.value: "DB_DSN",
    CanonicalEntityType.CLOUD_CREDENTIAL.value: "CLOUD_CRED",
}


def placeholder_prefix_for(entity_type: str, custom_prefix: Optional[str] = None) -> str:
    """Resolve short canonical placeholder label for `entity_type`."""
    if custom_prefix:
        return custom_prefix.strip().upper()
    return ENTITY_PLACEHOLDER_PREFIX.get(entity_type, entity_type.strip().upper())


def context_window(text: str, start: int, end: int, *, radius: int = 55) -> str:
    """Extract lowercase window surrounding `[start, end]` safely within string bounds."""
    left = max(0, start - radius)
    right = min(len(text), end + radius)
    return text[left:right].lower()


def luhn_checksum_valid(digits: str) -> bool:
    """Validate a digit string with the Luhn mod-10 check algorithm."""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    # Reject trivial uniform sequences such as '0000000000000'
    if len(set(digits)) == 1:
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = ord(ch) - 48
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


_VERHOEFF_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_VERHOEFF_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)


def verhoeff_checksum_valid(digits: str) -> bool:
    """Validate UIDAI Aadhaar 12-digit Verhoeff checksum (first digit must be 2..9)."""
    if len(digits) != 12 or not digits.isdigit():
        return False
    if digits[0] in ("0", "1"):
        return False
    if len(set(digits)) == 1:
        return False
    c = 0
    for i, ch in enumerate(reversed(digits)):
        c = _VERHOEFF_D[c][_VERHOEFF_P[i % 8][ord(ch) - 48]]
    return c == 0


_GSTIN_CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin_checksum_valid(gstin: str) -> bool:
    """Validate 15-character Indian GSTIN Mod-36 checksum on the 15th character."""
    if len(gstin) != 15:
        return False
    factor = 2
    total = 0
    n = len(_GSTIN_CHARSET)
    # Standard GSTIN check digit is computed right-to-left or left-to-right;
    # GSTN algorithm multiplies idx%2==0 by 1, idx%2==1 by 2 over first 14 chars.
    for idx, ch in enumerate(gstin[:14]):
        code_point = _GSTIN_CHARSET.find(ch)
        if code_point < 0:
            return False
        factor = 1 if idx % 2 == 0 else 2
        digit = factor * code_point
        total += (digit // n) + (digit % n)
    check_code_point = (n - (total % n)) % n
    return gstin[14] == _GSTIN_CHARSET[check_code_point]
