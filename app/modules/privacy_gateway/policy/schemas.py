"""Pydantic v2 data contracts for the Deterministic Policy Decision Engine."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, field_validator


class PolicyAction(str, Enum):
    """Supported deterministic privacy enforcement actions."""

    ALLOW = "allow"
    MASK = "mask"
    REDACT = "redact"
    TOKENIZE = "tokenize"
    GENERALIZE = "generalize"
    BLOCK = "block"
    REQUIRE_APPROVAL = "require_approval"


# Strictness ordering enforces that tenant admins may tighten but NEVER weaken mandatory floors.
ACTION_STRICTNESS: Dict[PolicyAction, int] = {
    PolicyAction.ALLOW: 0,
    PolicyAction.GENERALIZE: 1,
    PolicyAction.TOKENIZE: 2,
    PolicyAction.MASK: 3,
    PolicyAction.REQUIRE_APPROVAL: 4,
    PolicyAction.REDACT: 5,
    PolicyAction.BLOCK: 6,
}


class PolicyScope(str, Enum):
    """Origin/tier of a policy rule for deterministic attribution."""

    GLOBAL_MANDATORY = "global_mandatory"
    TENANT = "tenant"
    DEFAULT = "default"


class PolicyRule(BaseModel):
    """Single deterministic privacy rule (global mandatory or tenant-scoped)."""

    policy_id: str
    name: str
    version: int = Field(1, ge=1)
    tenant_id: Optional[str] = None
    scope: PolicyScope = PolicyScope.TENANT
    is_mandatory: bool = False
    is_active: bool = True
    priority: int = Field(100, ge=0, le=100000)

    # Matching criteria (`*` or None acts as wildcard)
    entity_type: str = "*"
    entity_category: Optional[str] = None
    sensitivity_level: Optional[str] = None
    source_module: str = "*"
    purpose: str = "*"
    agent_id: str = "*"
    user_role: str = "*"
    min_confidence: float = Field(0.0, ge=0.0, le=1.0)

    # Enforcement outcome & options
    action: PolicyAction
    token_scope: Optional[str] = None
    required_approval_role: Optional[str] = None
    effective_from: Optional[datetime] = None
    expires_at: Optional[datetime] = None

    @field_validator("entity_type")
    @classmethod
    def _normalize_entity_type(cls, v: str) -> str:
        cleaned = v.strip()
        return "*" if cleaned == "*" else cleaned.upper()

    @field_validator("source_module", "purpose", "agent_id", "user_role")
    @classmethod
    def _normalize_dim(cls, v: str) -> str:
        return v.strip() or "*"

    @property
    def specificity_score(self) -> int:
        """Deterministic specificity measure for non-mandatory rule ranking."""
        score = 0
        if self.entity_type != "*":
            score += 32
        if self.entity_category and self.entity_category != "*":
            score += 16
        if self.sensitivity_level and self.sensitivity_level != "*":
            score += 8
        if self.agent_id != "*":
            score += 4
        if self.source_module != "*":
            score += 2
        if self.purpose != "*":
            score += 2
        if self.user_role != "*":
            score += 1
        return score

    def matches(
        self,
        *,
        entity_type: str,
        entity_category: str,
        sensitivity_level: str,
        confidence: float,
        tenant_id: Optional[str],
        source_module: str,
        purpose: str,
        agent_id: Optional[str],
        user_role: str,
        now: datetime,
    ) -> bool:
        """Return True iff every rule predicate matches the current detection & context."""
        if not self.is_active:
            return False
        if self.effective_from is not None and now < self.effective_from:
            return False
        if self.expires_at is not None and now >= self.expires_at:
            return False
        if self.tenant_id is not None and str(self.tenant_id) != str(tenant_id):
            return False
        if self.entity_type != "*" and self.entity_type != entity_type:
            return False
        if self.entity_category and self.entity_category != "*" and self.entity_category != entity_category:
            return False
        if self.sensitivity_level and self.sensitivity_level != "*" and self.sensitivity_level != sensitivity_level:
            return False
        if confidence < self.min_confidence:
            return False
        if self.source_module != "*" and self.source_module != source_module:
            return False
        if self.purpose != "*" and self.purpose != purpose:
            return False
        if self.agent_id != "*" and self.agent_id != (agent_id or ""):
            return False
        if self.user_role != "*" and self.user_role.lower() != (user_role or "*").lower():
            return False
        return True


class PolicyDecision(BaseModel):
    """Auditable decision produced for a single detected entity span (no plaintext)."""

    entity_type: str
    category: str
    sensitivity: str
    start: int
    end: int
    action: PolicyAction
    winning_policy_id: str
    winning_policy_version: int = 1
    winning_scope: PolicyScope = PolicyScope.DEFAULT
    mandatory_floor_applied: bool = False
    reason: str = "default_mode"
    required_approval_role: Optional[str] = None
    token_scope: Optional[str] = None

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"PolicyDecision(entity_type={self.entity_type!r}, action={self.action.value!r}, "
            f"policy={self.winning_policy_id!r}, floor={self.mandatory_floor_applied})"
        )

    def __str__(self) -> str:  # pragma: no cover
        return self.__repr__()


class PolicyEvaluationResult(BaseModel):
    """Batch evaluation result for all detections within a single request."""

    request_id: str
    evaluated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    decisions: List[PolicyDecision] = Field(default_factory=list, repr=False)
    blocked: bool = False
    approval_required: bool = False
    blocking_policy_id: Optional[str] = None
    required_approval_role: Optional[str] = None
    action_counts: Dict[str, int] = Field(default_factory=dict)

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"PolicyEvaluationResult(request_id={self.request_id!r}, "
            f"decisions={len(self.decisions)}, blocked={self.blocked}, "
            f"approval_required={self.approval_required})"
        )

    def __str__(self) -> str:  # pragma: no cover
        return self.__repr__()
