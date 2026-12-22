"""Validated regex, checksum, and contextual recognizers (strictly local)."""

from __future__ import annotations

from datetime import datetime
import re
from typing import Callable, Dict, List, Optional, Pattern, Sequence, Tuple

from ..schemas import EntityDetection
from .base import (
    BaseDetector,
    context_window,
    get_entity_profile,
    gstin_checksum_valid,
    luhn_checksum_valid,
    verhoeff_checksum_valid,
)

# Valid Indian state/UT RTO codes for Sarathi Driving Licence validation
_INDIAN_STATE_CODES = (
    "AN|AP|AR|AS|BR|CG|CH|DD|DL|DN|GA|GJ|HP|HR|JH|JK|"
    "KA|KL|LA|LD|MH|ML|MN|MP|MZ|NL|OD|OR|PB|PY|RJ|SK|"
    "TN|TR|TS|UK|UP|WB"
)

# Known UPI Payment Service Provider (PSP) handles (excludes web TLDs like .com/.in)
_UPI_HANDLES = (
    "oksbi|okicici|okhdfcbank|okaxis|"
    "ybl|ibl|axl|paytm|upi|apl|rapl|fbl|"
    "waicici|wahdfcbank|wasbi|waaxis|"
    "airtel|jio|freecharge|barodampay|"
    "sbi|hdfcbank|icici|axisbank|kotak|indus|yesbank|"
    "pnb|boi|cnrb|unionbank|federal|rbl|bandhan|idbi|aubank|hsbc|citi|sc"
)

_PAN_RE = re.compile(r"\b([A-Z]{3}[ABCFGHLJPT][A-Z]\d{4}[A-Z])\b")
_PAN_LOWER_CONTEXT_RE = re.compile(r"\b([a-zA-Z]{3}[abcfghljptABCFGHLJPT][a-zA-Z]\d{4}[a-zA-Z])\b")
_GSTIN_RE = re.compile(
    r"\b((?:0[1-9]|[1-2]\d|3[0-8]|97)[A-Z]{3}[ABCFGHLJPT][A-Z]\d{4}[A-Z][1-9A-Z]Z[0-9A-Z])\b"
)
_AADHAAR_RE = re.compile(r"(?<!\d)([2-9]\d{3}(?:[\s\-]?\d{4}){2})(?!\d)")
_IFSC_RE = re.compile(r"\b([A-Z]{4}0[A-Z0-9]{6})\b")
_UPI_RE = re.compile(
    rf"(?<![\w.])([A-Za-z0-9][A-Za-z0-9._\-]{{1,63}}@(?:{_UPI_HANDLES}))(?![A-Za-z0-9.])",
    re.IGNORECASE,
)
_PASSPORT_RE = re.compile(r"\b([A-Z][1-9]\d{6})\b")
_DL_RE = re.compile(
    rf"\b((?:{_INDIAN_STATE_CODES})[-\s]?(?:0[1-9]|[1-9]\d)[-\s]?(?:19[5-9]\d|20[0-3]\d)[-\s]?\d{{7}})\b"
)
_CREDIT_CARD_RE = re.compile(r"(?<![\d\-])((?:[3456]\d{3}|[3456]\d{2})(?:[\s\-]?\d{2,6}){2,4})(?![\d\-])")
_BANK_ACCT_RE = re.compile(
    r"(?i)(?:bank\s+account(?:\s+(?:no|num|number))?|account\s*(?:no|num|number|#)|a/c\s*(?:no|num|#)?|acct\s*(?:no|num|#)?|beneficiary\s+a/c)\s*(?:is|=|:|-|#)?\s*([0-9]{9,18})\b"
)
_IBAN_RE = re.compile(r"\b([A-Z]{2}\d{2}[A-Z0-9]{11,30})\b")
_EMAIL_RE = re.compile(r"(?<![\w.])([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+)(?![\w])")

# Phone patterns: Indian +91 / 0 mobile, international E.164, or contextual local numbers
_PHONE_EXPLICIT_RE = re.compile(
    r"(?:(?<!\w)(\+91[\s\-]?[6-9]\d{4}[\s\-]?\d{5}|\+91[\s\-]?[6-9]\d{9}|0[6-9]\d{9})(?!\d)"
    r"|(?<!\w)(\+[1-9]\d{0,2}[\s\-]?\(?\d{2,5}\)?[\s\-]?\d{3,5}[\s\-]?\d{3,5})(?!\d))"
)
_PHONE_CONTEXT_RE = re.compile(
    r"(?i)(?:phone|mobile|mob|tel|telephone|whatsapp|contact\s*(?:no|num|number)?|call\s*(?:me|at)?|ph\.?)\s*(?:is|:|-|#)?\s*(\+?\d[\d\s\-()]{8,17}\d)\b"
)

# DOB contextual matcher (never matches generic document timestamps)
_DOB_RE = re.compile(
    r"(?i)(?:dob|d\.o\.b\.?|date\s+of\s+birth|birth\s*date|born(?:\s+on)?)\s*(?:is|:|-)?\s*"
    r"(\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|"
    r"\d{1,2}\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{4}|"
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2},?\s+\d{4})"
)

_CONTEXT_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%m/%d/%Y",
    "%m-%d-%Y",
    "%d/%m/%y",
    "%d-%m-%y",
    "%d %b %Y",
    "%d %B %Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%b %d %Y",
    "%B %d %Y",
)

_AADHAAR_CTX = ("aadhaar", "aadhar", "uidai", "uid")
_PAN_CTX = ("pan", "permanent account", "income tax", "tax id")
_GSTIN_CTX = ("gst", "gstin", "tax", "invoice")
_IFSC_CTX = ("ifsc", "neft", "rtgs", "imps", "bank", "branch")
_UPI_CTX = ("upi", "vpa", "gpay", "phonepe", "paytm", "bhim")
_PASSPORT_CTX = ("passport", "pp no", "pp#", "travel document", "passport no", "passport number")
_DL_CTX = ("dl", "driving", "driver", "licence", "license", "rto", "sarathi")
_CARD_CTX = ("card", "visa", "mastercard", "rupay", "amex", "debit", "credit")


def _has_any_keyword(window: str, keywords: Tuple[str, ...]) -> bool:
    return any(re.search(rf"\b{re.escape(kw)}\b", window) for kw in keywords)


def _iban_checksum_valid(iban: str) -> bool:
    cleaned = iban.replace(" ", "").upper()
    if len(cleaned) < 15 or len(cleaned) > 34:
        return False
    rearranged = cleaned[4:] + cleaned[:4]
    numeric = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    if not numeric.isdigit():
        return False
    return int(numeric) % 97 == 1


def _parse_dob_valid(date_str: str) -> bool:
    norm = re.sub(r"\s+", " ", date_str.strip())
    current_year = datetime.utcnow().year
    for fmt in _CONTEXT_DATE_FORMATS:
        try:
            dt = datetime.strptime(norm, fmt)
            if 1900 <= dt.year <= current_year:
                return True
        except ValueError:
            continue
    return False


class RegexDetector(BaseDetector):
    """High-precision regex, checksum, and contextual recognizer."""

    name = "regex_validator"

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
            return enabled_set is None or entity_type in enabled_set

        def add_detection(
            entity_type: str,
            start: int,
            end: int,
            confidence: float,
            source: str,
            metadata: Optional[Dict[str, object]] = None,
        ) -> None:
            cat, sens, prio, is_secret = get_entity_profile(entity_type)
            detections.append(
                EntityDetection(
                    entity_type=entity_type,
                    category=cat,
                    sensitivity=sens,
                    start=start,
                    end=end,
                    confidence=min(1.0, max(0.0, confidence)),
                    source=source,
                    is_secret=is_secret,
                    priority=prio,
                    metadata=metadata or {},
                )
            )

        # 1. Indian Aadhaar (Verhoeff checksum mandatory)
        if is_enabled("IN_AADHAAR"):
            for m in _AADHAAR_RE.finditer(text):
                digits = re.sub(r"[\s\-]", "", m.group(1))
                if verhoeff_checksum_valid(digits):
                    win = context_window(text, m.start(1), m.end(1))
                    ctx_hit = _has_any_keyword(win, _AADHAAR_CTX)
                    score = 0.98 if ctx_hit else 0.92
                    add_detection(
                        "IN_AADHAAR",
                        m.start(1),
                        m.end(1),
                        score,
                        "regex+verhoeff",
                        {"validation": "verhoeff_checksum", "context_boosted": ctx_hit},
                    )

        # 2. Indian GSTIN (Format + Mod-36 checksum mandatory)
        if is_enabled("IN_GSTIN"):
            for m in _GSTIN_RE.finditer(text):
                candidate = m.group(1)
                if gstin_checksum_valid(candidate):
                    win = context_window(text, m.start(1), m.end(1))
                    ctx_hit = _has_any_keyword(win, _GSTIN_CTX)
                    add_detection(
                        "IN_GSTIN",
                        m.start(1),
                        m.end(1),
                        0.98 if ctx_hit else 0.93,
                        "regex+gstin_mod36",
                        {"validation": "mod36_checksum", "context_boosted": ctx_hit},
                    )

        # 3. Indian PAN (Strict Income Tax India 4th-char category check)
        if is_enabled("IN_PAN"):
            seen_pan_spans = set()
            for m in _PAN_RE.finditer(text):
                seen_pan_spans.add((m.start(1), m.end(1)))
                win = context_window(text, m.start(1), m.end(1))
                ctx_hit = _has_any_keyword(win, _PAN_CTX)
                add_detection(
                    "IN_PAN",
                    m.start(1),
                    m.end(1),
                    0.96 if ctx_hit else 0.88,
                    "regex+pan_structure",
                    {"validation": "itd_category_char", "context_boosted": ctx_hit},
                )
            # Lowercase PAN accepted ONLY when explicit PAN context exists
            for m in _PAN_LOWER_CONTEXT_RE.finditer(text):
                span = (m.start(1), m.end(1))
                if span in seen_pan_spans:
                    continue
                win = context_window(text, m.start(1), m.end(1), radius=35)
                if _has_any_keyword(win, _PAN_CTX):
                    add_detection(
                        "IN_PAN",
                        m.start(1),
                        m.end(1),
                        0.87,
                        "regex+pan_context",
                        {"validation": "itd_category_char_case_context", "context_boosted": True},
                    )

        # 4. Indian IFSC (Strict 5th character '0')
        if is_enabled("IN_IFSC"):
            for m in _IFSC_RE.finditer(text):
                win = context_window(text, m.start(1), m.end(1))
                ctx_hit = _has_any_keyword(win, _IFSC_CTX)
                add_detection(
                    "IN_IFSC",
                    m.start(1),
                    m.end(1),
                    0.96 if ctx_hit else 0.88,
                    "regex+ifsc_structure",
                    {"validation": "rbi_zero_reserved_pos5", "context_boosted": ctx_hit},
                )

        # 5. Indian UPI ID (Validated PSP handle distinct from email TLDs)
        if is_enabled("IN_UPI_ID"):
            for m in _UPI_RE.finditer(text):
                win = context_window(text, m.start(1), m.end(1))
                ctx_hit = _has_any_keyword(win, _UPI_CTX)
                add_detection(
                    "IN_UPI_ID",
                    m.start(1),
                    m.end(1),
                    0.97 if ctx_hit else 0.90,
                    "regex+upi_psp",
                    {"validation": "known_psp_handle", "context_boosted": ctx_hit},
                )

        # 6. Indian Passport (Tight same-clause context-gated to avoid invoice/order false positives)
        if is_enabled("IN_PASSPORT"):
            for m in _PASSPORT_RE.finditer(text):
                left_slice = text[max(0, m.start(1) - 36) : m.start(1)].lower()
                # Stop left lookback at sentence/clause separators
                left_clause = re.split(r"[,.;\n]|(?:\bvs\b|\band\b|\bor\b)", left_slice)[-1]
                right_slice = text[m.end(1) : min(len(text), m.end(1) + 24)].lower()
                right_clause = re.split(r"[,.;\n]", right_slice)[0]
                if _has_any_keyword(left_clause, _PASSPORT_CTX) or _has_any_keyword(right_clause, _PASSPORT_CTX):
                    add_detection(
                        "IN_PASSPORT",
                        m.start(1),
                        m.end(1),
                        0.89,
                        "regex+passport_context",
                        {"validation": "in_passport_context", "context_boosted": True},
                    )

        # 7. Indian Driving Licence (Valid state RTO code + issue year + 7 digits)
        if is_enabled("IN_DRIVING_LICENCE"):
            for m in _DL_RE.finditer(text):
                win = context_window(text, m.start(1), m.end(1))
                ctx_hit = _has_any_keyword(win, _DL_CTX)
                add_detection(
                    "IN_DRIVING_LICENCE",
                    m.start(1),
                    m.end(1),
                    0.95 if ctx_hit else 0.87,
                    "regex+sarathi_dl",
                    {"validation": "rto_state_year_structure", "context_boosted": ctx_hit},
                )

        # 8. Credit / Debit Cards (Strict Luhn mod-10 validation)
        if is_enabled("CREDIT_CARD"):
            for m in _CREDIT_CARD_RE.finditer(text):
                raw_span = m.group(1)
                digits = re.sub(r"[\s\-]", "", raw_span)
                if 13 <= len(digits) <= 19 and luhn_checksum_valid(digits):
                    win = context_window(text, m.start(1), m.end(1))
                    ctx_hit = _has_any_keyword(win, _CARD_CTX)
                    add_detection(
                        "CREDIT_CARD",
                        m.start(1),
                        m.end(1),
                        0.98 if ctx_hit else 0.92,
                        "regex+luhn",
                        {"validation": "luhn_mod10", "context_boosted": ctx_hit},
                    )

        # 9. Bank Account & IBAN (Context-gated account digits or Mod-97 IBAN)
        if is_enabled("BANK_ACCOUNT"):
            for m in _BANK_ACCT_RE.finditer(text):
                digits = m.group(1)
                if len(set(digits)) > 1:
                    add_detection(
                        "BANK_ACCOUNT",
                        m.start(1),
                        m.end(1),
                        0.88,
                        "regex+bank_context",
                        {"validation": "banking_label_context", "context_boosted": True},
                    )
            for m in _IBAN_RE.finditer(text):
                if _iban_checksum_valid(m.group(1)):
                    add_detection(
                        "BANK_ACCOUNT",
                        m.start(1),
                        m.end(1),
                        0.94,
                        "regex+iban_mod97",
                        {"validation": "iban_mod97", "context_boosted": False},
                    )

        # 10. Email Address
        if is_enabled("EMAIL_ADDRESS"):
            for m in _EMAIL_RE.finditer(text):
                add_detection(
                    "EMAIL_ADDRESS",
                    m.start(1),
                    m.end(1),
                    0.95,
                    "regex_email",
                    {"validation": "email_syntax"},
                )

        # 11. Phone Numbers
        if is_enabled("PHONE_NUMBER"):
            for m in _PHONE_EXPLICIT_RE.finditer(text):
                s = m.start(1) if m.group(1) is not None else m.start(2)
                e = m.end(1) if m.group(1) is not None else m.end(2)
                digits = re.sub(r"\D", "", text[s:e])
                if 10 <= len(digits) <= 15:
                    add_detection(
                        "PHONE_NUMBER",
                        s,
                        e,
                        0.90,
                        "regex_phone",
                        {"validation": "e164_or_in_phone"},
                    )
            for m in _PHONE_CONTEXT_RE.finditer(text):
                digits = re.sub(r"\D", "", m.group(1))
                if 10 <= len(digits) <= 15:
                    add_detection(
                        "PHONE_NUMBER",
                        m.start(1),
                        m.end(1),
                        0.88,
                        "regex+phone_context",
                        {"validation": "context_phone", "context_boosted": True},
                    )

        # 12. Date of Birth (DOB-context gated + calendar validation)
        if is_enabled("DATE_OF_BIRTH"):
            for m in _DOB_RE.finditer(text):
                candidate = m.group(1)
                if _parse_dob_valid(candidate):
                    add_detection(
                        "DATE_OF_BIRTH",
                        m.start(1),
                        m.end(1),
                        0.93,
                        "regex+dob_context",
                        {"validation": "dob_label_and_calendar", "context_boosted": True},
                    )

        return detections
