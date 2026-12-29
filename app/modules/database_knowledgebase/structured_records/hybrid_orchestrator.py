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

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.llm.gateway import GatewayOpenAICompatClient
from app.modules.database_knowledgebase.models.database_knowledgebase import DatabaseKnowledgebase
from app.modules.database_knowledgebase.models.duckdb_table import DBDuckDBTable
from app.modules.database_knowledgebase.observability.langfuse_bridge import (
    dbkb_stage_span,
    dbkb_workflow_trace,
    safe_stage_update,
)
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
        # DuckDB backend storage/querying disabled.
        # try:
        #     t_uuid = uuid.UUID(str(tenant_id))
        #     a_uuid = uuid.UUID(str(agent_id))
        #     stmt = select(DBDuckDBTable).where(
        #         DBDuckDBTable.tenant_id == t_uuid,
        #         DBDuckDBTable.agent_id == a_uuid,
        #     )
        #     return list((await db.execute(stmt)).scalars().all())
        # except Exception as exc:
        #     logger.debug(f"[AgentSourceInventory] Skipping DuckDB table lookup: {exc}")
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

    @staticmethod
    async def build_source_summaries(
        db: AsyncSession,
        tenant_id: str | uuid.UUID,
        agent_id: str | uuid.UUID,
        doc_kbs: Optional[Sequence[Any]] = None,
    ) -> Tuple[str, str]:
        """Build concise summaries of uploaded Document KBs and connected DB/DuckDB tables for routing."""
        doc_items: List[str] = []
        for dk in (doc_kbs or []):
            name = getattr(dk, "name", None) or getattr(dk, "filename", None) or str(getattr(dk, "id", ""))
            desc = getattr(dk, "description", "") or ""
            if desc and desc != "excel_parquet":
                doc_items.append(f"{name} ({desc[:120]})")
            elif name:
                doc_items.append(str(name))
        doc_summary = "Uploaded Documents/Files: " + (", ".join(doc_items) if doc_items else "None")

        db_items: List[str] = []
        try:
            db_kbs = await AgentSourceInventory.list_agent_db_kbs(db, tenant_id, agent_id)
            for db_kb in db_kbs:
                db_items.append(f"Live DB '{db_kb.name}' ({db_kb.database_type})")
            duck_tables = await AgentSourceInventory.list_agent_duckdb_tables(db, tenant_id, agent_id)
            for dt in duck_tables:
                cols = [c.get("name") for c in (dt.column_schema or []) if isinstance(c, dict) and c.get("name")]
                priority_preview = [
                    c for c in ("ticket_num", "subject", "description", "action_taken_resolution", "status_code", "category", "branch_name")
                    if c in {col.lower() for col in cols}
                ]
                col_hint = ", ".join(priority_preview or cols[:8])
                db_items.append(f"DuckDB Table {dt.schema_name}.{dt.table_name} ({dt.row_count} rows; fields: {col_hint})")
        except Exception as exc:
            logger.debug(f"[AgentSourceInventory] Summary build partial skip: {exc}")
        db_summary = "Connected Databases & Tables: " + (", ".join(db_items) if db_items else "None")
        return doc_summary, db_summary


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

    _CONFIDENCE_SINGLE_SOURCE_THRESHOLD = 0.75

    def __init__(self, llm_route_fn: Optional[RouteLLMFn] = None):
        self.llm_route_fn = llm_route_fn

    @staticmethod
    async def _default_llm_route_fn(
        query: str,
        doc_summary: str,
        db_summary: str,
    ) -> Optional[Dict[str, Any]]:
        """Lightweight confidence-scored LLM router classifying between Uploaded Documents and Structured DB."""
        api_key = getattr(settings, "deepinfra_api_key", None) or getattr(settings, "openai_api_key", None)
        if not api_key:
            return None
        model_name = getattr(settings, "model_intent", None) or "meta-llama/Meta-Llama-3.1-8B-Instruct"
        client = GatewayOpenAICompatClient(timeout=4.5)
        system_msg = (
            "You are a fast query router for a dual-source AI agent with BOTH uploaded documents (DOCUMENT_KB) "
            "and structured database/ticket tables (STRUCTURED_DB).\n"
            "Classify the user query into JSON ONLY with keys: "
            '{"intent": "POLICY_OR_DOC_LOOKUP|ISSUE_INVESTIGATION|EXACT_TICKET_LOOKUP|ANALYTICAL_SQL|HYBRID_INVESTIGATION", '
            '"sources": ["DOCUMENT_KB"] | ["STRUCTURED_DB"] | ["DOCUMENT_KB", "STRUCTURED_DB"], '
            '"confidence": <float 0.0 to 1.0>}.\n'
            "- Pick STRUCTURED_DB for support tickets, IT/hardware/software requests, incidents, error messages, issue history, or DB lookups.\n"
            "- Pick DOCUMENT_KB for company policies, allowances, guidelines, SOPs, manuals, rules, or topics matching uploaded PDF/DOC filenames.\n"
            "- Pick both [\"DOCUMENT_KB\", \"STRUCTURED_DB\"] or set confidence < 0.75 whenever the query might span both or is ambiguous."
        )
        user_msg = f"{doc_summary}\n{db_summary}\n\nUser Query: {query}"
        resp = await client.chat.completions.create(
            model=model_name,
            temperature=0.0,
            max_tokens=120,
            messages=[
                {"role": "system", "content": system_msg},
                {"role": "user", "content": user_msg},
            ],
        )
        raw = (resp.choices[0].message.content or "").strip()
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if not m:
            return None
        return json.loads(m.group(0))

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

        with dbkb_stage_span(
            "hybrid_source_routing",
            metadata={"has_doc_kbs": has_doc_kbs, "has_db_kbs": has_db_kbs, "use_llm": use_llm},
        ) as route_span:
            base_plan = await self._route_with_db_kbs(
                resolved_q=resolved_q,
                has_doc_kbs=has_doc_kbs,
                has_db_kbs=has_db_kbs,
                doc_summary=doc_summary,
                db_summary=db_summary,
                use_llm=use_llm,
            )
            safe_stage_update(
                route_span,
                output={
                    "intent": base_plan.intent,
                    "sources": list(base_plan.sources),
                    "confidence": base_plan.confidence,
                    "safety_override_applied": base_plan.safety_override_applied,
                    "operations": list(base_plan.operations),
                },
            )
            return base_plan

    async def _route_with_db_kbs(
        self,
        *,
        resolved_q: str,
        has_doc_kbs: bool,
        has_db_kbs: bool,
        doc_summary: str,
        db_summary: str,
        use_llm: bool,
    ) -> RoutingPlan:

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

        # Confidence-based LLM classification when both sources exist and heuristics did not lock an override
        if use_llm and has_doc_kbs and has_db_kbs and base_plan.safety_override_applied is None and base_plan.intent != "ANALYTICAL_SQL":
            route_fn = self.llm_route_fn or self._default_llm_route_fn
            try:
                llm_raw = await route_fn(resolved_q, doc_summary, db_summary)
                if isinstance(llm_raw, dict) and llm_raw.get("sources"):
                    llm_sources = [s for s in llm_raw["sources"] if s in ("DOCUMENT_KB", "STRUCTURED_DB")]
                    if llm_sources:
                        llm_conf = float(llm_raw.get("confidence", base_plan.confidence))
                        base_plan.confidence = llm_conf
                        if llm_conf >= self._CONFIDENCE_SINGLE_SOURCE_THRESHOLD:
                            base_plan.sources = llm_sources  # type: ignore[assignment]
                            if llm_raw.get("intent") in {
                                "ISSUE_INVESTIGATION",
                                "EXACT_TICKET_LOOKUP",
                                "ANALYTICAL_SQL",
                                "POLICY_OR_DOC_LOOKUP",
                                "HYBRID_INVESTIGATION",
                                "CHITCHAT",
                            }:
                                base_plan.intent = llm_raw["intent"]
                        else:
                            # Low confidence (< 0.75): fan out to both sources instead of risking missed retrieval
                            base_plan.sources = ["DOCUMENT_KB", "STRUCTURED_DB"]
                            base_plan.intent = "HYBRID_INVESTIGATION"
                            base_plan.safety_override_applied = "low_confidence_hybrid_fanout"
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

        # Final Confidence Guard on hybrid agents: if neither heuristics nor LLM reached >= 0.75 confidence,
        # query BOTH sources rather than silently dropping DuckDB/Database records.
        if (
            has_doc_kbs
            and has_db_kbs
            and base_plan.intent != "CHITCHAT"
            and base_plan.confidence < self._CONFIDENCE_SINGLE_SOURCE_THRESHOLD
            and set(base_plan.sources) != {"DOCUMENT_KB", "STRUCTURED_DB"}
        ):
            base_plan.sources = ["DOCUMENT_KB", "STRUCTURED_DB"]
            base_plan.intent = "HYBRID_INVESTIGATION"
            if base_plan.safety_override_applied is None:
                base_plan.safety_override_applied = "low_confidence_hybrid_fanout"

        return base_plan


class GroundedPromptAndCitationContract:
    """Shared grounded prompt builder and dual-citation merger for REST and WebSocket."""

    TICKET_GROUNDING_RULES = """
==================================================
STRUCTURED SUPPORT TICKET GROUNDING RULES (STRICT)
==================================================
When `[STRUCTURED TICKET EVIDENCE]` is provided:
1. DEEP ISSUE & DESCRIPTION VERIFICATION (CRITICAL): Before generating an answer, compare BOTH `subject` AND `cleaned_description` (errors, symptoms, system/product context) against the user's question. NEVER treat a similar `subject` alone as proof that two tickets represent the same issue.
   - If a candidate has `"matched_fields": ["subject_only"]` or a `"relevance_warning"`, OR its `cleaned_description` describes a different root problem/application than the user asked about, DO NOT present its `action_taken_resolution` as a fix for the user's issue. Explicitly state that while the subject looks similar, the historical ticket describes a different problem and no exact matching resolution exists.
2. TRACEABILITY: Always cite exact ticket identifiers (e.g., `INC-0515`, `INC-1506`) for every ticket claim.
3. OUTCOME VS. ACTION: Distinguish between:
   - Confirmed outcome (`CONFIRMATION_ONLY`, e.g. "Please check now the IRN has been generated"): quote the recorded confirmation, explicitly note that the exact technical corrective steps were not logged, and advise the user to verify in their system.
   - Specific corrective action (`ACTIONABLE_SPECIFIC`): present the documented `action_taken_resolution` clearly as actionable steps derived strictly from the historical resolution, explain why it is relevant to the matched ticket description, and recommend verification before applying.
4. ZERO FABRICATION: When a ticket is `OPEN`, `IN_PROGRESS`, `EMPTY`, or `GENERIC_NON_ACTIONABLE` ("Resolved", "test"), clearly report its current status and explicitly state that no completed/actionable troubleshooting steps are recorded. NEVER invent steps.
5. CONTRADICTIONS: If a ticket is flagged `DISPUTED_PENDING` / `CONTRADICTORY` (e.g., status code says Resolved while resolution text says "Its Pending only."), explicitly warn the user of the conflict and do NOT report it as resolved.
6. FRESHNESS: If a `[FRESHNESS WARNING]` is present (`STALE_FALLBACK`), state clearly that live database verification was unavailable and include the `last_synced_at` timestamp.
7. CITATION FORMAT: Keep citations clean at the end of your answer on one line:
   [Source: <document filename(s) if used>, Ticket <ticket_num if used>]
8. PRIORITIZE RELEVANT RESOLVED EVIDENCE: Shortlist and lead with tickets that match BOTH the user's actual description/symptoms AND have verified `ACTIONABLE_SPECIFIC` / `CONFIRMATION_ONLY` outcomes. Exclude unrelated tickets that only match generic subject words.
9. EXPECTED RESPONSE STANDARD (MANDATORY STRUCTURE — DO NOT MERGE INTO ONE DENSE PARAGRAPH):
   Always format structured-ticket answers cleanly with clear headings/labels (unless answering a numeric SQL aggregation table):

   The ticket that closely matches your issue (**<concise summary of user problem>**) based on both its **subject** and **description** is **<ticket_num>**:

   **Reference Ticket:** <ticket_num (or record UUID only if ticket_num is unavailable)>
   **Ticket Status:** <status_code> (<mapped_status>)
   **Identified Issue:** <Explain the actual problem identified from both the ticket's subject and technical context/symptoms in its description.>
   **Matching Ticket Context:** "<Include the complete, relevant cleaned_description from the matched historical ticket so the user can see the similarity to their issue.>"
   **Resolution Note (`action_taken_resolution`):** "<exact documented resolution text, or `None recorded.` if null/empty>"

   **Recommended Resolution & Relevance:**
   <Provide the documented `action_taken_resolution` with clear, actionable steps and explain how it relates to the matched issue description. If `CONFIRMATION_ONLY` or `GENERIC_NON_ACTIONABLE` (e.g., "The issue has been resolved." or "test"), state clearly that the historical record does not contain detailed technical troubleshooting steps—only the confirmation/status—and advise contacting the support team that handled the ticket for handover. If `OPEN`/`IN_PROGRESS`/`EMPTY`/`DISPUTED_PENDING`, clearly state the current status or conflict without inventing steps.>

   (Optional — include only if additional closely matching tickets were retrieved:)
   **Related Matching Tickets:**
   - **<ticket_num>** — <mapped_status>

   (Do NOT print full Subject/Description/Resolution paragraphs under Related Matching Tickets — list only compact `<ticket_num> — <mapped_status>` bullets because the interactive UI expands the exact database record details on demand.)

   [Source: <document filename(s) if used>, Ticket <ticket_num if used>]
   Formatting note: Put the colon INSIDE bold markers (`**Reference Ticket:** value`), keep each metadata field on its own single line, and separate sections with blank lines.
10. STRICT SOURCE SEPARATION & UNIFIED MERGE (CRITICAL): When BOTH uploaded document chunks (`Document: ...`) AND `[STRUCTURED TICKET EVIDENCE]` are provided for the same query:
   - **If the question is answered by an uploaded document / PDF** (e.g., policy rules, grades, durations, current/revised allowances, SOPs, procedures) and retrieved tickets are unrelated or not required:
     1. Answer **strictly and exclusively from the relevant document** using clear tables/bullets showing exact grades, durations, and values.
     2. **DO NOT** use the Ticket Response Format (`Reference Ticket`, `Ticket Status`, `Identified Issue`, `Matching Ticket Context`, `Recommended Resolution`), **DO NOT** write `"The ticket that closely matches your issue is not directly available..."`, and **DO NOT** mention or cite unrelated support tickets or `Related Matching Tickets`.
   - **If the question IS answered by support ticket records** (or explicitly requests ticket details/issues): follow Rule 9 cleanly.
   - **If BOTH sources genuinely contribute verified facts**: combine both cleanly without mixing unrelated records, and cite ONLY the sources actually used.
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
                    "cleaned_description": ev.cleaned_description[:2500],
                    "action_taken_resolution": ev.action_taken_resolution or None,
                    "resolve_date": ev.resolve_date,
                    "reopen_date": ev.reopen_date,
                    "verification_notes": ev.verification_notes,
                }
                if ev.matched_fields:
                    block["matched_fields"] = ev.matched_fields
                if ev.description_matched_terms:
                    block["description_matched_terms"] = ev.description_matched_terms
                if ev.missing_rare_terms_in_description:
                    block["missing_rare_terms_in_description"] = ev.missing_rare_terms_in_description
                if ev.relevance_warning:
                    block["relevance_warning"] = ev.relevance_warning
                if ev.supporting_metadata:
                    block["supporting_metadata"] = ev.supporting_metadata
                ticket_blocks.append(json.dumps(block, default=str, ensure_ascii=False))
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
        doc_kbs: Optional[Sequence[Any]] = None,
        chat_history: Optional[Any] = None,
        use_llm: bool = False,
    ) -> RoutingPlan:
        with dbkb_workflow_trace(
            name="hybrid_plan_query",
            module="database_knowledgebase",
            entry_point="hybrid_orchestrator",
            tenant_id=self.tenant_id,
            agent_id=str(agent_id),
            session_id=f"agent-{agent_id}",
            query=query,
            metadata={"has_doc_kbs": has_doc_kbs, "use_llm": use_llm},
        ) as obs:
            plan = await self._plan_query_impl(
                query=query,
                agent_id=agent_id,
                has_doc_kbs=has_doc_kbs,
                has_db_kbs=has_db_kbs,
                doc_kbs=doc_kbs,
                chat_history=chat_history,
                use_llm=use_llm,
            )
            obs.set_output(
                {
                    "intent": plan.intent,
                    "sources": list(plan.sources),
                    "confidence": plan.confidence,
                    "safety_override_applied": plan.safety_override_applied,
                    "operations": list(plan.operations),
                }
            )
            return plan

    async def _plan_query_impl(
        self,
        *,
        query: str,
        agent_id: str | uuid.UUID,
        has_doc_kbs: bool,
        has_db_kbs: Optional[bool] = None,
        doc_kbs: Optional[Sequence[Any]] = None,
        chat_history: Optional[Any] = None,
        use_llm: bool = False,
    ) -> RoutingPlan:
        if has_db_kbs is None:
            has_db_kbs = await self.has_structured_sources(agent_id)
        doc_summary, db_summary = ("", "")
        if has_doc_kbs and has_db_kbs:
            doc_summary, db_summary = await AgentSourceInventory.build_source_summaries(
                self.db,
                self.tenant_id,
                agent_id,
                doc_kbs=doc_kbs,
            )
        plan = await self.router.route(
            query=query,
            has_doc_kbs=has_doc_kbs,
            has_db_kbs=has_db_kbs,
            chat_history=chat_history,
            doc_summary=doc_summary,
            db_summary=db_summary,
            use_llm=use_llm,
        )
        # Fast live PostgreSQL evidence probe on hybrid agents: ensures real ticket requests
        # (even without exact regex keywords) are never dropped when PDFs are also uploaded.
        if (
            has_db_kbs
            and has_doc_kbs
            and plan.intent != "CHITCHAT"
            and ("STRUCTURED_DB" not in plan.sources or plan.safety_override_applied == "low_confidence_hybrid_fanout")
            and not Phase0SourceRouter._POLICY_RE.search(plan.resolved_query)
        ):
            try:
                with dbkb_stage_span("hybrid_live_pg_probe", metadata={"agent_id": str(agent_id)}) as probe_span:
                    probe_res = await self.structured_service.retrieve(
                        query=plan.resolved_query,
                        agent_id=agent_id,
                        operations=["SEARCH_SIMILAR_TICKETS", "CHECK_RESOLUTION"],
                        ticket_ids=plan.entities.ticket_ids,
                        top_k=3,
                    )
                    safe_stage_update(
                        probe_span,
                        output={
                            "ticket_evidence_count": len(probe_res.ticket_evidence) if probe_res else 0,
                        },
                    )
                if probe_res and probe_res.ticket_evidence:
                    if "STRUCTURED_DB" not in plan.sources:
                        plan.sources.append("STRUCTURED_DB")
                    if "SEARCH_SIMILAR_TICKETS" not in plan.operations:
                        plan.operations.append("SEARCH_SIMILAR_TICKETS")
                    plan.confidence = max(plan.confidence, 0.85)
                    if plan.intent == "POLICY_OR_DOC_LOOKUP":
                        plan.intent = "HYBRID_INVESTIGATION"
                    if plan.safety_override_applied is None:
                        plan.safety_override_applied = "live_pg_evidence_probe_guard"
            except Exception as probe_err:
                logger.debug(f"[plan_query] Live PostgreSQL probe skipped: {probe_err}")
        return plan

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
        with dbkb_workflow_trace(
            name="hybrid_structured_retrieval",
            module="database_knowledgebase",
            entry_point="hybrid_orchestrator",
            tenant_id=self.tenant_id,
            user_id=user_id,
            agent_id=str(agent_id),
            session_id=f"agent-{agent_id}",
            query=plan.resolved_query,
            metadata={"intent": plan.intent, "operations": list(plan.operations), "top_k": top_k},
        ) as obs:
            result = await self.structured_service.retrieve(
                query=plan.resolved_query,
                agent_id=agent_id,
                user_id=user_id,
                operations=plan.operations,
                ticket_ids=plan.entities.ticket_ids,
                top_k=top_k,
            )
            obs.set_output(
                {
                    "ticket_evidence_count": len(result.ticket_evidence) if result else 0,
                    "citations_count": len(result.source_citations) if result else 0,
                    "analytical_sql_executed": bool(
                        result and result.analytical_sql and result.analytical_sql.executed
                    ),
                    "freshness_warnings_count": len(result.freshness_warnings) if result else 0,
                }
            )
            return result

        # DuckDB backend querying disabled (live PostgreSQL direct query is used instead).
        # duck_tables = await AgentSourceInventory.list_agent_duckdb_tables(self.db, self.tenant_id, agent_id)
        # if duck_tables:
        #     from .duckdb_table_service import DuckDBTableKBService
        #     duck_svc = DuckDBTableKBService(self.db, self.tenant_id)
        #     duck_res = await duck_svc.query_agent_duckdb_tables(...)
        return result
