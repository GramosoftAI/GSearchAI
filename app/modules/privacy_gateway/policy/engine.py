"""Deterministic, fail-closed Privacy Policy Decision Engine.

Security Guarantees:
- Zero LLM usage for policy decisions.
- Immutable global mandatory floor rules cannot be weakened by any tenant policy.
- Secret detections always enforce REDACT at minimum (or BLOCK if policy blocks).
- Invalid policy inputs fail closed with `PrivacyPolicyError`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ..exceptions import PrivacyPolicyError
from ..schemas import (
    EntityCategory,
    EntityDetection,
    PrivacyRequestContext,
    TransformMode,
    is_secret_entity,
)
from .schemas import (
    ACTION_STRICTNESS,
    PolicyAction,
    PolicyDecision,
    PolicyEvaluationResult,
    PolicyRule,
    PolicyScope,
)

# Immutable global baseline mandatory rules enforced unconditionally across all tenants.
GLOBAL_MANDATORY_FLOOR_RULES: Tuple[PolicyRule, ...] = (
    PolicyRule(
        policy_id="00000000-0000-0000-0000-000000000001",
        name="global_mandatory_secret_redaction",
        version=1,
        tenant_id=None,
        scope=PolicyScope.GLOBAL_MANDATORY,
        is_mandatory=True,
        is_active=True,
        priority=10000,
        entity_type="*",
        entity_category=EntityCategory.SECRET.value,
        action=PolicyAction.REDACT,
    ),
)


class PolicyEngine:
    """Deterministic evaluator enforcing global mandatory floors over tenant rules."""

    def __init__(self, global_mandatory_rules: Sequence[PolicyRule] = ()) -> None:
        validated_globals: List[PolicyRule] = []
        for r in (*GLOBAL_MANDATORY_FLOOR_RULES, *global_mandatory_rules):
            self._validate_rule(r)
            if r.scope == PolicyScope.GLOBAL_MANDATORY or r.is_mandatory:
                validated_globals.append(
                    r.model_copy(
                        update={
                            "scope": PolicyScope.GLOBAL_MANDATORY,
                            "is_mandatory": True,
                            "tenant_id": None,
                        }
                    )
                )
        self.global_mandatory_rules: Tuple[PolicyRule, ...] = tuple(validated_globals)

    @staticmethod
    def _validate_rule(rule: object) -> PolicyRule:
        if not isinstance(rule, PolicyRule):
            raise PrivacyPolicyError("Invalid policy rule object supplied to PolicyEngine.")
        if rule.action not in ACTION_STRICTNESS:
            raise PrivacyPolicyError(f"Unsupported policy action '{rule.action}'.")
        return rule

    @staticmethod
    def _tenant_ranking_key(rule: PolicyRule) -> Tuple[int, int, int, int, str]:
        """Higher key wins during deterministic conflict resolution."""
        return (
            rule.specificity_score,
            rule.priority,
            ACTION_STRICTNESS[rule.action],
            rule.version,
            rule.policy_id,
        )

    def evaluate(
        self,
        detections: Sequence[EntityDetection],
        *,
        context: PrivacyRequestContext,
        tenant_rules: Iterable[PolicyRule] = (),
        default_mode: TransformMode = TransformMode.MASK,
        now: Optional[datetime] = None,
    ) -> PolicyEvaluationResult:
        """Deterministically evaluate every detection against global floors & tenant rules."""
        ts_now = now or datetime.now(timezone.utc)
        validated_tenant_rules: List[PolicyRule] = []
        for raw_rule in tenant_rules:
            rule = self._validate_rule(raw_rule)
            # Tenant-level rules cannot elevate themselves into weakening global scope;
            # validate tenant ownership strictly to fail closed on cross-tenant leak.
            if rule.tenant_id is not None and context.tenant_id is not None:
                if str(rule.tenant_id) != str(context.tenant_id):
                    raise PrivacyPolicyError(
                        "Cross-tenant policy rule encountered during policy evaluation."
                    )
            validated_tenant_rules.append(rule)

        default_action = (
            PolicyAction.REDACT if default_mode == TransformMode.REDACT else PolicyAction.MASK
        )
        decisions: List[PolicyDecision] = []
        action_counts: Dict[str, int] = {}
        blocked = False
        approval_required = False
        blocking_policy_id: Optional[str] = None
        required_approval_role: Optional[str] = None

        for det in detections:
            is_sec = is_secret_entity(det)
            eff_cat = EntityCategory.SECRET.value if is_sec else det.category.value

            # 1. Compute highest mandatory global floor matching this detection
            matching_globals = [
                g
                for g in self.global_mandatory_rules
                if g.matches(
                    entity_type=det.entity_type,
                    entity_category=eff_cat,
                    sensitivity_level=det.sensitivity.value,
                    confidence=det.confidence,
                    tenant_id=context.tenant_id,
                    source_module=context.source_module,
                    purpose=context.purpose,
                    agent_id=context.agent_id,
                    user_role=context.user_role,
                    now=ts_now,
                )
            ]

            floor_rule: Optional[PolicyRule] = None
            if matching_globals:
                floor_rule = max(
                    matching_globals,
                    key=lambda r: (
                        ACTION_STRICTNESS[r.action],
                        r.specificity_score,
                        r.priority,
                        r.version,
                    ),
                )

            # 2. Match tenant rules (sorted deterministically)
            matching_tenants = [
                t
                for t in validated_tenant_rules
                if t.matches(
                    entity_type=det.entity_type,
                    entity_category=eff_cat,
                    sensitivity_level=det.sensitivity.value,
                    confidence=det.confidence,
                    tenant_id=context.tenant_id,
                    source_module=context.source_module,
                    purpose=context.purpose,
                    agent_id=context.agent_id,
                    user_role=context.user_role,
                    now=ts_now,
                )
            ]
            chosen_tenant: Optional[PolicyRule] = (
                max(matching_tenants, key=self._tenant_ranking_key)
                if matching_tenants
                else None
            )

            # 3. Baseline action from tenant rule or caller's default mode
            if chosen_tenant is not None:
                candidate_action = chosen_tenant.action
                win_id = chosen_tenant.policy_id
                win_ver = chosen_tenant.version
                win_scope = chosen_tenant.scope
                win_token_scope = chosen_tenant.token_scope
                win_role = chosen_tenant.required_approval_role
                reason = f"tenant_policy:{chosen_tenant.name}"
            else:
                candidate_action = default_action
                win_id = "default_gateway_mode"
                win_ver = 1
                win_scope = PolicyScope.DEFAULT
                win_token_scope = None
                win_role = None
                reason = "default_gateway_mode"

            floor_applied = False

            # 4. Enforce immutable mandatory floor (cannot weaken global floor or secret redaction)
            min_secret_strictness = ACTION_STRICTNESS[PolicyAction.REDACT] if is_sec else 0
            floor_strictness = (
                ACTION_STRICTNESS[floor_rule.action] if floor_rule is not None else 0
            )
            effective_floor = max(min_secret_strictness, floor_strictness)

            if ACTION_STRICTNESS[candidate_action] < effective_floor:
                floor_applied = True
                if floor_rule is not None and ACTION_STRICTNESS[floor_rule.action] >= min_secret_strictness:
                    candidate_action = floor_rule.action
                    win_id = floor_rule.policy_id
                    win_ver = floor_rule.version
                    win_scope = PolicyScope.GLOBAL_MANDATORY
                    win_role = floor_rule.required_approval_role
                    reason = f"mandatory_floor:{floor_rule.name}"
                else:
                    candidate_action = PolicyAction.REDACT
                    win_id = GLOBAL_MANDATORY_FLOOR_RULES[0].policy_id
                    win_ver = GLOBAL_MANDATORY_FLOOR_RULES[0].version
                    win_scope = PolicyScope.GLOBAL_MANDATORY
                    win_role = None
                    reason = "mandatory_secret_redaction_floor"
            elif floor_rule is not None and chosen_tenant is None:
                candidate_action = floor_rule.action
                win_id = floor_rule.policy_id
                win_ver = floor_rule.version
                win_scope = PolicyScope.GLOBAL_MANDATORY
                win_role = floor_rule.required_approval_role
                reason = f"mandatory_floor:{floor_rule.name}"

            # Extra explicit safeguard: secrets NEVER resolve to anything weaker than REDACT
            if is_sec and ACTION_STRICTNESS[candidate_action] < ACTION_STRICTNESS[PolicyAction.REDACT]:
                candidate_action = PolicyAction.REDACT
                floor_applied = True

            if candidate_action == PolicyAction.BLOCK and not blocked:
                blocked = True
                blocking_policy_id = win_id
            if candidate_action == PolicyAction.REQUIRE_APPROVAL and not approval_required:
                approval_required = True
                if not blocking_policy_id:
                    blocking_policy_id = win_id
                required_approval_role = win_role

            action_counts[candidate_action.value] = action_counts.get(candidate_action.value, 0) + 1
            decisions.append(
                PolicyDecision(
                    entity_type=det.entity_type,
                    category=eff_cat,
                    sensitivity=det.sensitivity.value,
                    start=det.start,
                    end=det.end,
                    action=candidate_action,
                    winning_policy_id=win_id,
                    winning_policy_version=win_ver,
                    winning_scope=win_scope,
                    mandatory_floor_applied=floor_applied,
                    reason=reason,
                    required_approval_role=win_role,
                    token_scope=win_token_scope,
                )
            )

        return PolicyEvaluationResult(
            request_id=context.request_id,
            decisions=decisions,
            blocked=blocked,
            approval_required=approval_required,
            blocking_policy_id=blocking_policy_id,
            required_approval_role=required_approval_role,
            action_counts=action_counts,
        )
