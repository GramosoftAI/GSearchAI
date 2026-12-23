"""Deterministic Ticket Evidence Verifier and Standardized Evidence Contracts.

Separates ticket operational state (`effective_state`) from recorded solution
usefulness (`resolution_quality`), flags contradictory and generic records, and
defines the unified EvidenceSet contract shared across REST and WebSocket paths.
"""

from datetime import datetime
from enum import Enum
import re
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field

from .profile import StructuredEntityProfile


class FreshnessStatus(str, Enum):
    """Live source verification states."""

    LIVE_VERIFIED = "LIVE_VERIFIED"
    STALE_FALLBACK = "STALE_FALLBACK"
    SOURCE_MISSING_OR_DELETED = "SOURCE_MISSING_OR_DELETED"
    SNAPSHOT_SAMPLE = "SNAPSHOT_SAMPLE"  # Used strictly in offline Phase 0 CSV evaluation


class EffectiveTicketState(str, Enum):
    """Normalized operational state after checking mappings, reopen dates, and contradictions."""

    VERIFIED_RESOLVED = "VERIFIED_RESOLVED"
    IN_PROGRESS = "IN_PROGRESS"
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    REOPENED_ACTIVE = "REOPENED_ACTIVE"
    DISPUTED_PENDING = "DISPUTED_PENDING"
    UNKNOWN_STATUS_CODE = "UNKNOWN_STATUS_CODE"


class ResolutionQuality(str, Enum):
    """Business usefulness of the recorded resolution text."""

    ACTIONABLE_SPECIFIC = "ACTIONABLE_SPECIFIC"
    CONFIRMATION_ONLY = "CONFIRMATION_ONLY"
    GENERIC_NON_ACTIONABLE = "GENERIC_NON_ACTIONABLE"
    NON_RESOLUTION_NOTE = "NON_RESOLUTION_NOTE"
    CONTRADICTORY = "CONTRADICTORY"
    EMPTY = "EMPTY"


class DocumentEvidence(BaseModel):
    """Standardized unstructured document/URL evidence item."""

    source_type: str = "document"
    kb_id: str = ""
    source_name: str
    chunk_id: str = ""
    page: Optional[int] = None
    section: Optional[str] = None
    text: str
    score: float = 0.0


class TicketEvidence(BaseModel):
    """Standardized structured ticket evidence item after Stage 2 verification."""

    source_type: str = "database_record"
    db_knowledgebase_id: str = "phase0-sample"
    table_name: str = "ticket"
    source_pk: str
    ticket_num: str
    ticket_type: Optional[str] = None
    subject: str
    cleaned_description: str
    category: Optional[str] = None
    sub_category: Optional[str] = None
    branch_name: Optional[str] = None
    group_code: Optional[str] = None
    priority_code: Optional[str] = None
    status_code: str
    mapped_status: str
    status_is_provisional: bool = True
    effective_state: EffectiveTicketState
    resolution_quality: ResolutionQuality
    action_taken_resolution: str = ""
    freshness_status: FreshnessStatus = FreshnessStatus.SNAPSHOT_SAMPLE
    last_synced_at: Optional[datetime] = None
    resolve_date: Optional[str] = None
    reopen_date: Optional[str] = None
    second_resolve_date: Optional[str] = None
    attachment_filenames: List[str] = Field(default_factory=list)
    verification_notes: List[str] = Field(default_factory=list)
    similarity_score: float = 0.0
    combined_rank_score: float = 0.0
    matched_fields: List[str] = Field(default_factory=list)
    description_matched_terms: List[str] = Field(default_factory=list)
    missing_rare_terms_in_description: List[str] = Field(default_factory=list)
    relevance_warning: Optional[str] = None
    supporting_metadata: Dict[str, Any] = Field(default_factory=dict)


class EvidenceSet(BaseModel):
    """Unified evidence payload consumed by grounded answer synthesis."""

    query: str
    resolved_query: str
    document_evidence: List[DocumentEvidence] = Field(default_factory=list)
    ticket_evidence: List[TicketEvidence] = Field(default_factory=list)
    freshness_warnings: List[str] = Field(default_factory=list)
    routing_summary: Dict[str, Any] = Field(default_factory=dict)


def _parse_dt(val: Any) -> Optional[datetime]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val
    s = str(val).strip()
    if not s or s.upper() == "NULL":
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


class TicketEvidenceVerifier:
    """Deterministic Stage 2 verifier for operational ticket records."""

    _PENDING_CONTRADICTION_PATTERNS = (
        re.compile(r"\bits?\s+pending\b", re.IGNORECASE),
        re.compile(r"\bpending\s+only\b", re.IGNORECASE),
        re.compile(r"\bnot\s+resolved\b", re.IGNORECASE),
        re.compile(r"\bstill\s+(?:open|pending|unresolved)\b", re.IGNORECASE),
        re.compile(r"\bawaiting\s+(?:confirmation|approval|vendor|update)\b", re.IGNORECASE),
        re.compile(r"\breopened\b", re.IGNORECASE),
    )

    _NON_RESOLUTION_PATTERNS = (
        re.compile(r"\bfuture\s+(?:development|enhancement|release|scope)\b", re.IGNORECASE),
        re.compile(r"\bconsider\s+this\s+as\s+a\s+requirement\b", re.IGNORECASE),
        re.compile(r"\bnot\s+available\s+in\s+(?:the\s+)?(?:grid|system|report)\b", re.IGNORECASE),
        re.compile(r"\bfeature\s+request\b", re.IGNORECASE),
        re.compile(r"\bwon'?t\s+fix\b", re.IGNORECASE),
    )

    _GENERIC_ONLY_EXACT = {
        "resolved",
        "issue resolved",
        "closed",
        "done",
        "fixed",
        "completed",
        "ok",
        "okay",
        "updated",
        "test",
        "tested",
        "testing",
        "check",
        "nil",
        "-",
        "na",
        "n/a",
    }

    _CONFIRMATION_ONLY_PATTERNS = (
        re.compile(r"^please\s+check\b.*\b(?:resolved|generated|completed|updated|working|fine)\b", re.IGNORECASE),
        re.compile(r"^(?:now\s+)?(?:the\s+)?(?:issue|irn|grn|ticket|request)\s+has\s+been\s+(?:resolved|generated|closed|completed)\b", re.IGNORECASE),
        re.compile(r"^kindly\s+check\b.*\b(?:resolved|generated|done)\b", re.IGNORECASE),
    )

    @classmethod
    def classify_resolution_quality(
        cls,
        resolution_text: str,
        is_resolved_status: bool,
    ) -> ResolutionQuality:
        """Classify recorded resolution text strictly separating outcome confirmation from action."""
        cleaned = re.sub(r"\s+", " ", (resolution_text or "")).strip()
        if not cleaned or cleaned.upper() == "NULL":
            return ResolutionQuality.EMPTY

        # 1. Contradiction check (resolved code, but text says pending/unresolved)
        if is_resolved_status and any(p.search(cleaned) for p in cls._PENDING_CONTRADICTION_PATTERNS):
            return ResolutionQuality.CONTRADICTORY

        # 2. Product limitation / backlog deferral note
        if any(p.search(cleaned) for p in cls._NON_RESOLUTION_PATTERNS):
            return ResolutionQuality.NON_RESOLUTION_NOTE

        # 3. Generic one-word / non-informative closures
        normalized_punct = re.sub(r"[.!?,:;]+$", "", cleaned.lower()).strip()
        if normalized_punct in cls._GENERIC_ONLY_EXACT:
            return ResolutionQuality.GENERIC_NON_ACTIONABLE

        # 4. Outcome confirmation without explicit troubleshooting steps (e.g., INC-0515, INC-1506)
        if any(p.search(normalized_punct) for p in cls._CONFIRMATION_ONLY_PATTERNS):
            return ResolutionQuality.CONFIRMATION_ONLY

        # 5. Substantive corrective action or causal finding
        return ResolutionQuality.ACTIONABLE_SPECIFIC

    @classmethod
    def verify_record(
        cls,
        *,
        profile: StructuredEntityProfile,
        source_pk: str,
        ticket_num: str,
        subject: str,
        cleaned_description: str,
        status_code: str,
        resolution_text: str,
        raw_row: Dict[str, Any],
        freshness_status: FreshnessStatus = FreshnessStatus.SNAPSHOT_SAMPLE,
        last_synced_at: Optional[datetime] = None,
        attachment_filenames: Optional[List[str]] = None,
        similarity_score: float = 0.0,
    ) -> TicketEvidence:
        """Verify ticket status, lifecycle dates, contradictions, and resolution quality."""
        notes: List[str] = []
        raw_code = (status_code or "").strip()
        status_def = profile.status_mapping.get(raw_code)

        if status_def:
            mapped_status = status_def.label
            status_is_provisional = status_def.is_provisional
            is_resolved_status = status_def.is_resolved
            if status_def.is_provisional:
                notes.append(
                    f"Status code '{raw_code}' mapped provisionally to '{mapped_status}', pending client confirmation."
                )
        else:
            mapped_status = f"Unmapped ({raw_code})" if raw_code else "Unknown"
            status_is_provisional = True
            is_resolved_status = False
            notes.append(f"Unmapped status code '{raw_code}'; verify against client status master.")

        lifecycle = profile.lifecycle_date_columns
        reopen_dt = _parse_dt(raw_row.get(lifecycle.reopened_at)) if lifecycle.reopened_at else None
        second_res_dt = (
            _parse_dt(raw_row.get(lifecycle.second_resolved_at))
            if lifecycle.second_resolved_at
            else None
        )
        resolve_raw = raw_row.get(lifecycle.resolved_at) if lifecycle.resolved_at else None
        reopen_raw = raw_row.get(lifecycle.reopened_at) if lifecycle.reopened_at else None
        second_res_raw = raw_row.get(lifecycle.second_resolved_at) if lifecycle.second_resolved_at else None

        res_quality = cls.classify_resolution_quality(resolution_text, is_resolved_status)

        # Determine effective operational state
        if reopen_dt and (second_res_dt is None or reopen_dt > second_res_dt):
            effective_state = EffectiveTicketState.REOPENED_ACTIVE
            notes.append("Ticket was reopened after initial resolution and has no newer second resolution.")
        elif res_quality == ResolutionQuality.CONTRADICTORY:
            effective_state = EffectiveTicketState.DISPUTED_PENDING
            notes.append(
                f"Contradiction detected: status_code='{raw_code}' ({mapped_status}) conflicts with resolution text '{resolution_text.strip()}'."
            )
        elif not status_def:
            effective_state = EffectiveTicketState.UNKNOWN_STATUS_CODE
        elif status_def.is_resolved:
            effective_state = EffectiveTicketState.VERIFIED_RESOLVED
        elif status_def.is_in_progress:
            effective_state = EffectiveTicketState.IN_PROGRESS
        elif status_def.is_open:
            effective_state = EffectiveTicketState.OPEN
        elif status_def.is_closed:
            effective_state = EffectiveTicketState.CLOSED
        else:
            effective_state = EffectiveTicketState.UNKNOWN_STATUS_CODE

        if res_quality == ResolutionQuality.EMPTY:
            notes.append("No resolution text is recorded in the ticket.")
        elif res_quality == ResolutionQuality.CONFIRMATION_ONLY:
            notes.append("Recorded resolution confirms the outcome without documenting the corrective technical action.")
        elif res_quality == ResolutionQuality.GENERIC_NON_ACTIONABLE:
            notes.append("Recorded resolution is generic and non-actionable.")
        elif res_quality == ResolutionQuality.NON_RESOLUTION_NOTE:
            notes.append("Recorded resolution describes a product limitation or future enhancement request.")

        def _opt_str(col: Optional[str]) -> Optional[str]:
            if not col:
                return None
            v = raw_row.get(col)
            if v is None:
                return None
            s = str(v).strip()
            return None if not s or s.upper() == "NULL" else s

        branch_name = _opt_str("branch_name") or _opt_str("branch_location")
        return TicketEvidence(
            source_pk=source_pk,
            ticket_num=ticket_num,
            ticket_type=_opt_str(profile.record_type_column),
            subject=subject,
            cleaned_description=cleaned_description,
            category=_opt_str("category"),
            sub_category=_opt_str("sub_category"),
            branch_name=branch_name,
            group_code=_opt_str(profile.group_column),
            priority_code=_opt_str(profile.priority_column),
            status_code=raw_code,
            mapped_status=mapped_status,
            status_is_provisional=status_is_provisional,
            effective_state=effective_state,
            resolution_quality=res_quality,
            action_taken_resolution=re.sub(r"\s+", " ", (resolution_text or "")).strip(),
            freshness_status=freshness_status,
            last_synced_at=last_synced_at,
            resolve_date=None if not resolve_raw or str(resolve_raw).upper() == "NULL" else str(resolve_raw),
            reopen_date=None if not reopen_raw or str(reopen_raw).upper() == "NULL" else str(reopen_raw),
            second_resolve_date=(
                None if not second_res_raw or str(second_res_raw).upper() == "NULL" else str(second_res_raw)
            ),
            attachment_filenames=attachment_filenames or [],
            verification_notes=notes,
            similarity_score=round(similarity_score, 4),
            combined_rank_score=round(similarity_score, 4),
        )
