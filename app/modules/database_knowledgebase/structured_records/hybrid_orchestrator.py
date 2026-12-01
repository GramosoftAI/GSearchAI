"""Phase 4: UnifiedHybridExecutionService — Shared REST & WebSocket Hybrid Core.

Provides ONE canonical implementation for:
1. AgentSourceInventory (tenant + agent verified DB KB discovery)
2. ConversationContextResolver (parses REST augmented queries or WS history)
3. SourceRouter (structured RoutingPlan + 5 deterministic safety guards)
4. StructuredKnowledgeService invocation & low-evidence secondary rescue
5. EvidenceAggregator (untrusted-tag isolation, freshness & resolution warnings)
6. GroundedPromptAndCitationContract (shared prompt directives + dual citations)
"""

import json
import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Sequence, Tuple
import uuid

from openai import AsyncOpenAI
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.database_knowledgebase.models.database_knowledgebase import DatabaseKnowledgebase
from app.modules.database_knowledgebase.models.duckdb_table import DBDuckDBTable
from app.modules.database_knowledgebase.security.boundary import wrap_untrusted_metadata
from .phase0_engine import (
    ExtractedEntities,
    Phase0SourceRouter,
    RoutingPlan,
    tokenize_normalized,
)
from .structured_knowledge_service import (
    StructuredEvidenceResult,
    StructuredKnowledgeService,
)
from .verifier import EffectiveTicketState, FreshnessStatus, ResolutionQuality

logger = logging.getLogger(__name__)
settings = get_settings()

_TICKET_ID_RE = re.compile(r"\b((?:INC|SR|CHG|PRB)-\d+)\b", re.IGNORECASE)
_ANALYTICAL_SQL_RE = re.compile(
    r"\b(how\s+many|count\s+of|total\s+(?:number\s+of\s+)?tickets|tickets\s+(?:by|per|in)|group\s+by|open\s+tickets|resolved\s+tickets|list\s+all\s+(?:open|resolved|pending|in[\s-]?progress)\s+tickets)\b",
    re.IGNORECASE,
)
_CURRENT_Q_MARKER = "CURRENT QUESTION:"

RouteLLMFn = Callable[[str, str, str], Awaitable[Optional[Dict[str, Any]]]]


class AgentSourceInventory:
    """Resolves active DatabaseKnowledgebases and DuckDB tables strictly scoped to (tenant_id, agent_id)."""

    @staticmethod
    async def list_agent_db_kbs(
        db: AsyncSession,
        tenant_id: str | uuid.UUID,
        agent_id: str | uuid.UUID,
    ) -> List[DatabaseKnowledgebase]:
        t_uuid = uuid.UUID(str(tenant_id))
        a_uuid = uuid.UUID(str(agent_id))
        stmt = select(DatabaseKnowledgebase).where(
            DatabaseKnowledgebase.tenant_id == t_uuid,
            DatabaseKnowledgebase.agent_id == a_uuid,
            DatabaseKnowledgebase.is_active == True,  # noqa: E712
        )
        return list((await db.execute(stmt)).scalars().all())

    @staticmethod
    async def list_agent_duckdb_tables(
        db: AsyncSession,
        tenant_id: str | uuid.UUID,
        agent_id: str | uuid.UUID,
    ) -> List[DBDuckDBTable]:
        try:
            t_uuid = uuid.UUID(str(tenant_id))
            a_uuid = uuid.UUID(str(agent_id))
            stmt = select(DBDuckDBTable).where(
                DBDuckDBTable.tenant_id == t_uuid,
                DBDuckDBTable.agent_id == a_uuid,
            )
            return list((await db.execute(stmt)).scalars().all())
        except Exception as exc:
            logger.debug(f"[AgentSourceInventory] Skipping DuckDB table lookup: {exc}")
            return []

    @staticmethod
    async def has_structured_sources(
        db: AsyncSession,
        tenant_id: str | uuid.UUID,
        agent_id: str | uuid.UUID,
    ) -> bool:
        if await AgentSourceInventory.list_agent_db_kbs(db, tenant_id, agent_id):
            return True
        duck_tables = await AgentSourceInventory.list_agent_duckdb_tables(db, tenant_id, agent_id)
        return len(duck_tables) > 0


class ConversationContextResolver:
    """Normalizes both REST augmented queries and WebSocket chat_history strings."""

    @staticmethod
    def split_augmented_query(raw_query: str) -> Tuple[str, Optional[str]]:
        """Extract clean user question and optional history block from ChatService format."""
        if not raw_query:
            return "", None
        if _CURRENT_Q_MARKER in raw_query:
            before, after = raw_query.rsplit(_CURRENT_Q_MARKER, 1)
            return after.strip(), before.strip()
        return raw_query.strip(), None

    @staticmethod
    def resolve_query(
        query: str,
        chat_history: Optional[Any] = None,
    ) -> Tuple[str, str]:
        """Return (clean_user_query, resolved_query_with_coreference_hints)."""
        clean_q, embedded_hist = ConversationContextResolver.split_augmented_query(query)
        hist_str = ""
        if isinstance(chat_history, str):
            hist_str = chat_history
        elif isinstance(chat_history, list):
            hist_str = " ".join(
                str(m.get("content", "")) for m in chat_history[-4:] if isinstance(m, dict)
            )
        if embedded_hist:
            hist_str = f"{embedded_hist}\n{hist_str}".strip()

        if not hist_str or not Phase0SourceRouter._FOLLOWUP_REF_RE.search(clean_q):
            return clean_q, clean_q

        ref_tickets = _TICKET_ID_RE.findall(hist_str)
        context_tokens = tokenize_normalized(hist_str)[-10:]
        hint = " ".join(dict.fromkeys(ref_tickets + context_tokens))
        resolved = f"{clean_q} [Context: {hint}]".strip() if hint else clean_q
        return clean_q, resolved


class SourceRouter:
    """Context-aware structured router with 5 deterministic safety guards."""

    def __init__(self, llm_route_fn: Optional[RouteLLMFn] = None):
        self.llm_route_fn = llm_route_fn

    async def route(
        self,
        *,
        query: str,
        has_doc_kbs: bool,
        has_db_kbs: bool,
        chat_history: Optional[Any] = None,
        doc_summary: str = "",
        db_summary: str = "",
        use_llm: bool = False,
    ) -> RoutingPlan:
        """Compute RoutingPlan shared identically by REST and WebSocket adapters."""
        clean_q, resolved_q = ConversationContextResolver.resolve_query(query, chat_history)

        # Fast-exit for Document-only agents (zero latency added to existing RAG)
        if not has_db_kbs:
            return RoutingPlan(
                resolved_query=resolved_q,
                intent="POLICY_OR_DOC_LOOKUP",
                sources=["DOCUMENT_KB"] if has_doc_kbs else [],
                entities=ExtractedEntities(issue_summary=resolved_q),
                operations=["RETRIEVE_COMPANY_PROCEDURE"] if has_doc_kbs else [],
                confidence=1.0,
            )

        # Base deterministic plan (reuses Phase 0 rules + analytical SQL detection)
        base_plan = Phase0SourceRouter.route(
            query=resolved_q,
            has_doc_kbs=has_doc_kbs,
            has_db_kbs=has_db_kbs,
        )

        # Detect analytical SQL aggregation queries
        if _ANALYTICAL_SQL_RE.search(resolved_q) and has_db_kbs:
            if "STRUCTURED_DB" not in base_plan.sources:
                base_plan.sources.append("STRUCTURED_DB")
            if "RUN_SQL_AGGREGATION" not in base_plan.operations:
                base_plan.operations.append("RUN_SQL_AGGREGATION")
            base_plan.intent = "ANALYTICAL_SQL"

        # Optional LLM refinement when both sources exist and no strong override locked
        if use_llm and has_doc_kbs and has_db_kbs and self.llm_route_fn and base_plan.safety_override_applied is None:
            try:
                llm_raw = await self.llm_route_fn(resolved_q, doc_summary, db_summary)
                if isinstance(llm_raw, dict) and llm_raw.get("sources"):
                    llm_sources = [s for s in llm_raw["sources"] if s in ("DOCUMENT_KB", "STRUCTURED_DB")]
                    if llm_sources:
                        base_plan.sources = llm_sources  # type: ignore[assignment]
                        base_plan.confidence = float(llm_raw.get("confidence", base_plan.confidence))
                        if llm_raw.get("intent") in {
                            "ISSUE_INVESTIGATION",
                            "EXACT_TICKET_LOOKUP",
                            "ANALYTICAL_SQL",
                            "POLICY_OR_DOC_LOOKUP",
                            "HYBRID_INVESTIGATION",
                            "CHITCHAT",
                        }:
                            base_plan.intent = llm_raw["intent"]
            except Exception as exc:
                logger.debug(f"[SourceRouter] LLM classification skipped: {exc}")

        # Re-apply deterministic safety guards (never let LLM drop explicit ticket IDs or issue history)
        ticket_ids = [m.upper() for m in _TICKET_ID_RE.findall(resolved_q)]
        if ticket_ids and "STRUCTURED_DB" not in base_plan.sources:
            base_plan.sources.append("STRUCTURED_DB")
            if "EXACT_TICKET_LOOKUP" not in base_plan.operations:
                base_plan.operations.insert(0, "EXACT_TICKET_LOOKUP")
            base_plan.safety_override_applied = "explicit_ticket_id_guard"

        if (
            Phase0SourceRouter._HISTORICAL_ISSUE_RE.search(resolved_q)
            and "STRUCTURED_DB" not in base_plan.sources
        ):
            base_plan.sources.append("STRUCTURED_DB")
            base_plan.safety_override_applied = "historical_issue_guard"

        if (
            Phase0SourceRouter._POLICY_RE.search(resolved_q)
            and has_doc_kbs
            and "DOCUMENT_KB" not in base_plan.sources
        ):
            base_plan.sources.append("DOCUMENT_KB")
            base_plan.safety_override_applied = "dual_source_policy_and_ticket_guard"

        return base_plan


class GroundedPromptAndCitationContract:
    """Shared grounded prompt builder and dual-citation merger for REST and WebSocket."""

    TICKET_GROUNDING_RULES = """
==================================================
STRUCTURED SUPPORT TICKET GROUNDING RULES (STRICT)
==================================================
When `[STRUCTURED TICKET EVIDENCE]` is provided:
1. TRACEABILITY: Always cite exact ticket identifiers (e.g., `INC-0515`, `INC-1506`) for every ticket claim.
2. OUTCOME VS. ACTION: Distinguish between:
   - Confirmed outcome (`CONFIRMATION_ONLY`, e.g. "Please check now the IRN has been generated"): quote the recorded confirmation, explicitly note that the exact technical corrective steps were not logged, and advise the user to verify in their system.
   - Specific corrective action (`ACTIONABLE_SPECIFIC`): present it strictly as a **previously recorded historical resolution**, recommending verification rather than guaranteeing it will fix the new issue.
3. ZERO FABRICATION: When a ticket is `OPEN`, `IN_PROGRESS`, `EMPTY`, or `GENERIC_NON_ACTIONABLE` ("Resolved"), clearly report its current status and explicitly state that no completed/actionable resolution is recorded. NEVER invent troubleshooting steps.
4. CONTRADICTIONS: If a ticket is flagged `DISPUTED_PENDING` / `CONTRADICTORY` (e.g., status code says Resolved while resolution text says "Its Pending only."), explicitly warn the user of the conflict and do NOT report it as resolved.
5. FRESHNESS: If a `[FRESHNESS WARNING]` is present (`STALE_FALLBACK`), state clearly that live database verification was unavailable and include the `last_synced_at` timestamp.
6. CITATION FORMAT: Keep citations clean at the end of your answer on one line:
   [Source: <document filename(s) if used>, Ticket <ticket_num if used>]
7. PRIORITIZE RESOLVED EVIDENCE: When both resolved actionable tickets (`ACTIONABLE_SPECIFIC` or `CONFIRMATION_ONLY` with `VERIFIED_RESOLVED`) and empty/open/unmapped tickets are present for the same issue, lead clearly with the resolved ticket's recorded resolution and ticket number first, then briefly summarize unresolved/open tickets without inventing steps.
""".strip()

    @classmethod
    def format_structured_context(cls, result: StructuredEvidenceResult) -> str:
        """Render verified ticket evidence inside untrusted XML boundary tags."""
        parts: List[str] = []
        if result.freshness_warnings:
            parts.append("[FRESHNESS WARNING]\n" + "\n".join(result.freshness_warnings))
        if result.missing_ticket_notices:
            parts.append("[MISSING / DELETED TICKET NOTICE]\n" + "\n".join(result.missing_ticket_notices))

        if result.analytical_sql and result.analytical_sql.executed:
            sql_res = result.analytical_sql
            parts.append(
                "[ANALYTICAL SQL RESULT]\n"
                f"Executed SQL: {sql_res.sql}\n"
                f"Row Count: {sql_res.row_count} (truncated={sql_res.truncated})\n"
                + wrap_untrusted_metadata(json.dumps(sql_res.rows[:25], default=str, ensure_ascii=False))
            )
        elif result.analytical_sql and result.analytical_sql.error:
            parts.append(f"[ANALYTICAL SQL NOTICE]\n{result.analytical_sql.error}")

        if result.ticket_evidence:
            ticket_blocks: List[str] = []
            for idx, ev in enumerate(result.ticket_evidence, start=1):
                block = {
                    "rank": idx,
                    "ticket_num": ev.ticket_num,
                    "ticket_type": ev.ticket_type,
                    "subject": ev.subject,
                    "branch_name": ev.branch_name,
                    "category": ev.category,
                    "sub_category": ev.sub_category,
                    "status_code": ev.status_code,
                    "mapped_status": ev.mapped_status,
                    "status_is_provisional": ev.status_is_provisional,
                    "effective_state": ev.effective_state.value,
                    "resolution_quality": ev.resolution_quality.value,
                    "freshness_status": ev.freshness_status.value,
                    "last_synced_at": ev.last_synced_at.isoformat() if ev.last_synced_at else None,
                    "cleaned_description": ev.cleaned_description[:1200],
                    "action_taken_resolution": ev.action_taken_resolution or None,
                    "resolve_date": ev.resolve_date,
                    "reopen_date": ev.reopen_date,
                    "verification_notes": ev.verification_notes,
                }
                ticket_blocks.append(json.dumps(block, ensure_ascii=False))
            parts.append(
                "[STRUCTURED TICKET EVIDENCE]\n"
                + wrap_untrusted_metadata("\n".join(ticket_blocks))
            )

        if getattr(result, "duckdb_context_text", ""):
            parts.append(result.duckdb_context_text)

        return "\n\n".join(parts).strip()

    @staticmethod
    def merge_citations(
        existing_sources: List[Dict[str, Any]],
        structured_result: Optional[StructuredEvidenceResult],
    ) -> List[Dict[str, Any]]:
        """Combine document sources and structured ticket citations without duplicates."""
        merged = list(existing_sources or [])
        if not structured_result or not structured_result.source_citations:
            return merged
        seen_ids = {str(s.get("id") or s.get("source")) for s in merged}
        for cit in structured_result.source_citations:
            cid = str(cit.get("id") or cit.get("source"))
            if cid not in seen_ids:
                seen_ids.add(cid)
                merged.append(cit)
        return merged


class UnifiedHybridExecutionService:
    """Single shared facade used identically by REST (RAGService) and WebSocket (LangGraph)."""

    def __init__(
        self,
        db: AsyncSession,
        tenant_id: str | uuid.UUID,
        *,
        structured_service: Optional[StructuredKnowledgeService] = None,
        router: Optional[SourceRouter] = None,
    ):
        self.db = db
        self.tenant_id = str(tenant_id)
        self.structured_service = structured_service or StructuredKnowledgeService(db=db, tenant_id=tenant_id)
        self.router = router or SourceRouter()

    async def get_agent_db_kbs(self, agent_id: str | uuid.UUID) -> List[DatabaseKnowledgebase]:
        return await AgentSourceInventory.list_agent_db_kbs(self.db, self.tenant_id, agent_id)

    async def has_structured_sources(self, agent_id: str | uuid.UUID) -> bool:
        return await AgentSourceInventory.has_structured_sources(self.db, self.tenant_id, agent_id)

    async def plan_query(
        self,
        *,
        query: str,
        agent_id: str | uuid.UUID,
        has_doc_kbs: bool,
        has_db_kbs: Optional[bool] = None,
        chat_history: Optional[Any] = None,
        use_llm: bool = False,
    ) -> RoutingPlan:
        if has_db_kbs is None:
            has_db_kbs = await self.has_structured_sources(agent_id)
        return await self.router.route(
            query=query,
            has_doc_kbs=has_doc_kbs,
            has_db_kbs=has_db_kbs,
            chat_history=chat_history,
            use_llm=use_llm,
        )

    async def retrieve_structured_for_plan(
        self,
        *,
        plan: RoutingPlan,
        agent_id: str | uuid.UUID,
        user_id: Optional[str] = None,
        top_k: int = 5,
    ) -> Optional[StructuredEvidenceResult]:
        if "STRUCTURED_DB" not in plan.sources:
            return None
        result = await self.structured_service.retrieve(
            query=plan.resolved_query,
            agent_id=agent_id,
            user_id=user_id,
            operations=plan.operations,
            ticket_ids=plan.entities.ticket_ids,
            top_k=top_k,
        )

        # Also query any agent-exclusive DuckDB table snapshots (isolated to tenant_id + agent_id)
        duck_tables = await AgentSourceInventory.list_agent_duckdb_tables(self.db, self.tenant_id, agent_id)
        if duck_tables:
            from .duckdb_table_service import DuckDBTableKBService

            duck_svc = DuckDBTableKBService(self.db, self.tenant_id)
            duck_res = await duck_svc.query_agent_duckdb_tables(
                query=plan.resolved_query,
                agent_id=agent_id,
                operations=plan.operations,
                ticket_ids=plan.entities.ticket_ids,
                top_k=max(top_k, 8),
            )
            if result is None:
                result = StructuredEvidenceResult(
                    query=plan.resolved_query,
                    agent_id=str(agent_id),
                    tenant_id=self.tenant_id,
                )
            if duck_res.get("context_text"):
                result.duckdb_context_text = duck_res["context_text"]
            seen_ids = {str(s.get("id") or s.get("source")) for s in (result.source_citations or [])}
            for cit in duck_res.get("citations", []):
                cid = str(cit.get("id") or cit.get("source"))
                if cid not in seen_ids:
                    seen_ids.add(cid)
                    result.source_citations.append(cit)
        return result
