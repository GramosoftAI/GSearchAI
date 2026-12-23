"""Phase 2 Value Normalizer: Dates, Numbers, and Identifiers in Code

Implements PDF rules:
- Dates: "last month" -> exact date range, "last quarter", "this month", "this year",
  "last year", "yesterday", "today", "last N days".
- Numbers: "5 lakhs" -> 500000, "2.5 crores" -> 25000000, "10k" -> 10000, "1.5m" -> 1500000.
- Identifiers: strip spaces and symbols on both sides ("TN 09 AB 1234" -> "TN09AB1234").
"""

import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import List, Optional, Tuple


@dataclass
class ResolvedDateRange:
    phrase: str
    start_date: date
    end_date: date  # exclusive upper bound (e.g. >= '2026-11-01' AND < '2026-12-01')

    def to_dict(self) -> dict:
        return {
            "phrase": self.phrase,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "display": f"{self.start_date.strftime('%d %b %Y')} to {(self.end_date - timedelta(days=1)).strftime('%d %b %Y')}",
        }


@dataclass
class ResolvedNumber:
    phrase: str
    value: float
    operator: Optional[str] = None  # '>', '>=', '<', '<=', '='

    def to_dict(self) -> dict:
        val_fmt = int(self.value) if self.value == int(self.value) else self.value
        return {
            "phrase": self.phrase,
            "value": val_fmt,
            "operator": self.operator,
        }


def normalize_identifier(value: str) -> str:
    """Strip spaces and symbols on both sides for identifier matching ('TN 09 AB 1234' -> 'TN09AB1234')."""
    return re.sub(r"[^a-zA-Z0-9]", "", (value or "")).upper()


def convert_date_phrases(question: str, reference_date: Optional[date] = None) -> List[ResolvedDateRange]:
    """Convert loose date phrases in a question into exact [start_date, end_date) ranges."""
    if not question:
        return []
    today = reference_date or date.today()
    q_low = question.lower()
    results: List[ResolvedDateRange] = []

    if re.search(r"\btoday\b", q_low):
        results.append(ResolvedDateRange("today", today, today + timedelta(days=1)))
    if re.search(r"\byesterday\b", q_low):
        y = today - timedelta(days=1)
        results.append(ResolvedDateRange("yesterday", y, today))
    if re.search(r"\bthis\s+month\b", q_low):
        start = today.replace(day=1)
        next_m = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        results.append(ResolvedDateRange("this month", start, next_m))
    if re.search(r"\blast\s+month\b", q_low):
        first_this = today.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        start = last_prev.replace(day=1)
        results.append(ResolvedDateRange("last month", start, first_this))
    if re.search(r"\bthis\s+quarter\b", q_low):
        q_idx = (today.month - 1) // 3
        start_m = q_idx * 3 + 1
        start = date(today.year, start_m, 1)
        end_m = start_m + 3
        end = date(today.year + (1 if end_m > 12 else 0), end_m - (12 if end_m > 12 else 0), 1)
        results.append(ResolvedDateRange("this quarter", start, end))
    if re.search(r"\blast\s+quarter\b", q_low):
        q_idx = (today.month - 1) // 3
        if q_idx == 0:
            start = date(today.year - 1, 10, 1)
            end = date(today.year, 1, 1)
        else:
            start_m = (q_idx - 1) * 3 + 1
            start = date(today.year, start_m, 1)
            end = date(today.year, q_idx * 3 + 1, 1)
        results.append(ResolvedDateRange("last quarter", start, end))
    if re.search(r"\bthis\s+year\b", q_low):
        results.append(ResolvedDateRange("this year", date(today.year, 1, 1), date(today.year + 1, 1, 1)))
    if re.search(r"\blast\s+year\b", q_low):
        results.append(ResolvedDateRange("last year", date(today.year - 1, 1, 1), date(today.year, 1, 1)))

    m_days = re.search(r"\blast\s+(\d+)\s+days?\b", q_low)
    if m_days:
        n = int(m_days.group(1))
        results.append(ResolvedDateRange(m_days.group(0), today - timedelta(days=n), today + timedelta(days=1)))

    m_weeks = re.search(r"\blast\s+(\d+)\s+weeks?\b", q_low)
    if m_weeks:
        n = int(m_weeks.group(1))
        results.append(ResolvedDateRange(m_weeks.group(0), today - timedelta(weeks=n), today + timedelta(days=1)))

    return results


_UNIT_MULTIPLIERS = {
    "k": 1_000,
    "thousand": 1_000,
    "thousands": 1_000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "lac": 100_000,
    "lacs": 100_000,
    "m": 1_000_000,
    "million": 1_000_000,
    "millions": 1_000_000,
    "cr": 10_000_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
    "b": 1_000_000_000,
    "billion": 1_000_000_000,
    "billions": 1_000_000_000,
}


def convert_number_phrases(question: str) -> List[ResolvedNumber]:
    """Convert business/Indian number phrases ('above 5 lakhs' -> > 500000, '2.5 crores' -> 25000000)."""
    if not question:
        return []
    results: List[ResolvedNumber] = []
    pattern = re.compile(
        r"(?:(above|more\s+than|greater\s+than|over|exceeding|at\s+least|below|less\s+than|under|up\s+to)\s+)?"
        r"(\d+(?:\.\d+)?)\s*(lakhs?|lacs?|crores?|cr|thousands?|millions?|billions?|k|m|b)\b",
        re.IGNORECASE,
    )
    for m in pattern.finditer(question):
        op_raw = (m.group(1) or "").strip().lower()
        num = float(m.group(2))
        unit = m.group(3).lower()
        mult = _UNIT_MULTIPLIERS.get(unit, 1)
        op = None
        if op_raw in ("above", "more than", "greater than", "over", "exceeding"):
            op = ">"
        elif op_raw == "at least":
            op = ">="
        elif op_raw in ("below", "less than", "under"):
            op = "<"
        elif op_raw == "up to":
            op = "<="
        results.append(ResolvedNumber(phrase=m.group(0).strip(), value=num * mult, operator=op))
    return results
