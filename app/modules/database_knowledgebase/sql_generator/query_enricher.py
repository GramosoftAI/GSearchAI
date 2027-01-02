"""Dynamic Schema-Aware Query Enricher

Translates conversational, ambiguous, or incomplete user questions into
precise, schema-grounded analytical queries using the actual database tables
and columns. Completely dynamic: zero hardcoded tables or columns.
"""

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field
from app.core.config import get_settings
from app.core.llm.gateway import AIGatewayError, GatewayOpenAICompatClient

logger = logging.getLogger(__name__)
settings = get_settings()


class ExtractedFilterSlot(BaseModel):
    """Schema-grounded filter candidate extracted dynamically from a user question."""

    table: Optional[str] = None
    column: Optional[str] = None
    concept: Optional[str] = None
    raw_value: str
    kind: Literal[
        "free_text",
        "entity",
        "categorical",
        "person_name",
        "code",
        "date_relative",
        "date_literal",
        "numeric",
        "boolean",
    ] = "categorical"


class QuerySlotExtractionResult(BaseModel):
    """Combined structured slot extraction + schema-grounded query enrichment output."""

    target_tables: List[str] = Field(default_factory=list)
    projected_columns: List[str] = Field(default_factory=list)
    filters: List[ExtractedFilterSlot] = Field(default_factory=list)
    enriched_query: str = ""
    llm_succeeded: bool = False


class DynamicQueryEnricher:
    """Enriches natural language user questions dynamically using retrieved schema context and selected tables."""

    @classmethod
    def sanitize_enriched_query(cls, query_text: str, alias_words: Optional[List[str]] = None) -> str:
        """
        Strips hallucinated column filters where a table alias was treated as a column value,
        and repairs hallucinated booleans for status/stage terms and numeric quantities.
        """
        if not query_text:
            return query_text

        # 1. Clean up hallucinated status booleans: 'where the approved is true' -> 'where the stage is 'approved''
        query_text = re.sub(
            r"(?i)\bwhere\s+(?:the\s+)?(approved|pending|rejected|completed|submitted|closed|draft)\s+is\s+(?:true|TRUE)\b",
            r"where the stage is '\1'",
            query_text
        )
        query_text = re.sub(
            r"(?i)\band\s+(?:the\s+)?(approved|pending|rejected|completed|submitted|closed|draft)\s+is\s+(?:true|TRUE)\b",
            r"and the stage is '\1'",
            query_text
        )
        query_text = re.sub(
            r"(?i),\s*(?:the\s+)?(approved|pending|rejected|completed|submitted|closed|draft)\s+is\s+(?:true|TRUE)\b",
            r", the stage is '\1'",
            query_text
        )
        # 2. Clean up numeric zero turned into boolean FALSE: 'budgeted is false' -> 'budgeted is 0'
        query_text = re.sub(
            r"(?i)\b(budgeted|budget|amount|balance)\s+is\s+(?:false|FALSE)\b",
            r"\1 is 0",
            query_text
        )
        # 3. Clean up foreign key ID equated to business code: 'where budget_id is "5010172804"' -> 'where budget code is '5010172804''
        query_text = re.sub(
            r"(?i)\bwhere\s+(?:the\s+)?([a-zA-Z0-9_]+)_id\s+(?:is|=|matches)\s+['\"]?([A-Za-z0-9_-]{4,})['\"]?",
            r"where \1 code is '\2'",
            query_text
        )
        query_text = re.sub(
            r"(?i)\band\s+(?:the\s+)?([a-zA-Z0-9_]+)_id\s+(?:is|=|matches)\s+['\"]?([A-Za-z0-9_-]{4,})['\"]?",
            r"and \1 code is '\2'",
            query_text
        )
        query_text = re.sub(
            r"(?i),\s*(?:the\s+)?([a-zA-Z0-9_]+)_id\s+(?:is|=|matches)\s+['\"]?([A-Za-z0-9_-]{4,})['\"]?",
            r", \1 code is '\2'",
            query_text
        )

        for a in (alias_words or []):
            a_clean = a.strip().lower()
            if not a_clean:
                continue
            escaped_a = re.escape(a_clean)
            pattern1 = rf"(?i)\bwhere\s+(?:the\s+)?`?[a-zA-Z0-9_]+`?(?:\s*\([^)]*\))?\s*(?:is|=|ILIKE|LIKE)\s*['\"`]{escaped_a}['\"`]\s*,\s*"
            query_text = re.sub(pattern1, 'where ', query_text)

            pattern2 = rf"(?i)\bwhere\s+(?:the\s+)?`?[a-zA-Z0-9_]+`?(?:\s*\([^)]*\))?\s*(?:is|=|ILIKE|LIKE)\s*['\"`]{escaped_a}['\"`]\s+and\s+"
            query_text = re.sub(pattern2, 'where ', query_text)

            pattern3 = rf"(?i)\s+and\s+(?:the\s+)?`?[a-zA-Z0-9_]+`?(?:\s*\([^)]*\))?\s*(?:is|=|ILIKE|LIKE)\s*['\"`]{escaped_a}['\"`]"
            query_text = re.sub(pattern3, '', query_text)

            pattern4 = rf"(?i),\s*(?:the\s+)?`?[a-zA-Z0-9_]+`?(?:\s*\([^)]*\))?\s*(?:is|=|ILIKE|LIKE)\s*['\"`]{escaped_a}['\"`]"
            query_text = re.sub(pattern4, '', query_text)

            pattern5 = rf"(?i)\bwhere\s+(?:the\s+)?`?[a-zA-Z0-9_]+`?(?:\s*\([^)]*\))?\s*(?:is|=|ILIKE|LIKE)\s*['\"`]{escaped_a}['\"`]\.?"
            query_text = re.sub(pattern5, '.', query_text)

        return query_text

    @classmethod
    def _scope_and_summarize_schema(
        cls,
        schema_docs: List[Dict[str, Any]],
        selected_tables: Optional[List[str]] = None,
    ) -> str:
        """Build compact table/column/FK schema summary, scoped to selected_tables when given."""
        scoped_docs = schema_docs
        if selected_tables:
            sel_lower = {t.split(".")[-1].lower() for t in selected_tables}
            matched = [d for d in schema_docs if d.get("table_name", "").lower() in sel_lower]
            if matched:
                scoped_docs = matched

        table_summaries = []
        for d in scoped_docs:
            tbl = d.get("table_name", "")
            if not tbl:
                continue
            cols = d.get("column_names") or []
            fk_lines = re.findall(
                r'-\s*FOREIGN KEY\s*\(([^)]+)\)\s*REFERENCES\s*(?:[`"\w]+\.)?`?([a-zA-Z0-9_]+)`?\s*\(([^)]+)\)',
                d.get("text", ""),
                re.IGNORECASE,
            )
            rel_str = ""
            if fk_lines:
                rel_str = "\n  Foreign Keys: " + ", ".join(
                    f"`{tbl}.{src.strip('`')}` -> `{tgt_t.strip('`')}.{tgt_c.strip('`')}`"
                    for src, tgt_t, tgt_c in fk_lines
                )
            if cols:
                col_list = ", ".join(cols[:40])
                table_summaries.append(f"- Table: `{tbl}`\n  Columns: {col_list}{rel_str}")
            else:
                table_summaries.append(f"- Table: `{tbl}`{rel_str}")
        return "\n".join(table_summaries)

    @staticmethod
    def _build_alias_and_entity_notices(
        user_query: str,
        selected_tables: Optional[List[str]] = None,
        resolved_entities: Optional[List[Dict[str, Any]]] = None,
        table_alias_mappings: Optional[List[Dict[str, str]]] = None,
        column_alias_mappings: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Format selected-table, table-alias, column-alias, and resolved-entity prompt sections."""
        selected_notice = ""
        if selected_tables:
            sel_str = ", ".join(f"`{t}`" for t in selected_tables)
            selected_notice = (
                f"\nCRITICAL: The user has explicitly selected target table(s): {sel_str}. "
                f"You MUST rewrite the query specifically targeting these selected table(s) and their exact columns. "
                f"If the question references any other table name, replace it with {sel_str}.\n"
            )

        alias_notice = ""
        alias_words: List[str] = []
        if table_alias_mappings:
            alias_lines = []
            for m in table_alias_mappings:
                if isinstance(m, dict):
                    a_name = m.get("alias", "")
                    t_name = m.get("table", "")
                    if a_name and t_name:
                        alias_words.append(a_name)
                        alias_lines.append(f"- '{a_name}' is an alternative name (alias) for table `{t_name}`")
            if alias_lines:
                alias_notice = (
                    "\nCRITICAL TABLE ALIAS INSTRUCTION:\n"
                    "The following words/phrases in the user question are ALTERNATIVE NAMES (aliases) for tables:\n"
                    + "\n".join(alias_lines) + "\n"
                    "Rules for table aliases:\n"
                    "1. These alias tokens refer SOLELY to the database TABLE, NOT to any column value or filter.\n"
                    "2. NEVER interpret or rephrase a table alias token as a column filter.\n"
                    "3. The user simply used the alias word to indicate which table to query.\n"
                )

        col_alias_notice = ""
        if column_alias_mappings:
            col_alias_lines = []
            for m in column_alias_mappings:
                if isinstance(m, dict):
                    a_name = m.get("alias", "")
                    t_name = m.get("table", "")
                    c_name = m.get("column", "")
                    if a_name and t_name and c_name:
                        col_alias_lines.append(f"- '{a_name}' is an alternative name (alias) for column `{t_name}.{c_name}`")
            if col_alias_lines:
                col_alias_notice = (
                    "\nCRITICAL COLUMN ALIAS INSTRUCTION:\n"
                    "The following words/phrases in the user question are user-configured ALTERNATIVE NAMES for specific columns:\n"
                    + "\n".join(col_alias_lines) + "\n"
                    "Rules for column aliases:\n"
                    "1. You MUST map each alias directly to its assigned column (e.g. if 'gain' -> `Month_Wise_Growth.growth_pct`, select/use `growth_pct` directly).\n"
                    "2. NEVER reinterpret a mapped column alias as a calculated formula or subtraction.\n"
                    "3. NEVER use the alias word itself as a WHERE filter value.\n"
                )

        resolved_val_notice = ""
        query_with_resolved = user_query
        if resolved_entities:
            val_lines = []
            for ent in resolved_entities:
                if not isinstance(ent, dict):
                    continue
                is_col_val = (
                    ent.get("type") == "column_value"
                    or (ent.get("column") and (ent.get("value") is not None or ent.get("matched_value") is not None) and not ent.get("id"))
                )
                if is_col_val:
                    tbl = ent.get("table", "")
                    col = ent.get("column", "")
                    orig = ent.get("original_term") or ent.get("user_term") or ""
                    val = ent.get("value") if ent.get("value") is not None else ent.get("matched_value")
                    if col and val is not None:
                        val_str = str(val)
                        if orig and re.search(rf"\b{re.escape(orig)}\b", query_with_resolved, re.IGNORECASE):
                            query_with_resolved = re.sub(
                                rf"\b{re.escape(orig)}\b",
                                f"'{val_str}'",
                                query_with_resolved,
                                flags=re.IGNORECASE,
                            )
                        orig_desc = f" (replacing '{orig}')" if orig else ""
                        tbl_prefix = f"{tbl}." if tbl else ""
                        val_lines.append(
                            f"- Exact database value for `{tbl_prefix}{col}` is '{val_str}'{orig_desc}. You MUST copy '{val_str}' verbatim and NEVER expand/change it (e.g. keep 'Nov-27' as 'Nov-27', NOT 'November')."
                        )
            if val_lines:
                resolved_val_notice = (
                    "\nCRITICAL RESOLVED COLUMN VALUES (VERIFIED AGAINST DATABASE):\n"
                    + "\n".join(val_lines)
                    + "\n"
                )

        return {
            "selected_notice": selected_notice,
            "alias_notice": alias_notice,
            "alias_words": alias_words,
            "col_alias_notice": col_alias_notice,
            "resolved_val_notice": resolved_val_notice,
            "query_with_resolved": query_with_resolved,
        }

    @staticmethod
    def _parse_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
        """Parse a JSON object from LLM output, tolerating code fences or surrounding text."""
        if not raw_text:
            return None
        cleaned = raw_text.strip()
        if "```" in cleaned:
            cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
            cleaned = re.sub(r"\n?```$", "", cleaned).strip()
        try:
            parsed = json.loads(cleaned)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            pass
        start = cleaned.find("{")
        if start == -1:
            return None
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(cleaned)):
            ch = cleaned[i]
            if esc:
                esc = False
                continue
            if ch == "\\" and in_str:
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if in_str:
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(cleaned[start : i + 1])
                        return parsed if isinstance(parsed, dict) else None
                    except Exception:
                        return None
        return None

    @classmethod
    def apply_resolved_entities(
        cls,
        enriched_query: str,
        resolved_entities: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """
        Patch DB-verified column values (e.g. 'novmer' -> 'Nov-27') into an already
        enriched query string so no extra LLM call is needed after deterministic DB probing.
        """
        if not enriched_query or not resolved_entities:
            return enriched_query

        updated = enriched_query
        notes: List[str] = []
        for ent in resolved_entities:
            if not isinstance(ent, dict):
                continue
            is_col_val = (
                ent.get("type") == "column_value"
                or (ent.get("column") and (ent.get("value") is not None or ent.get("matched_value") is not None) and not ent.get("id"))
            )
            if not is_col_val:
                continue
            tbl = str(ent.get("table") or "").strip()
            col = str(ent.get("column") or "").strip()
            orig = str(ent.get("original_term") or ent.get("user_term") or "").strip()
            val = ent.get("value") if ent.get("value") is not None else ent.get("matched_value")
            if not col or val is None:
                continue
            val_str = str(val)
            if orig and orig.lower() != val_str.lower():
                updated = re.sub(
                    rf"(?<![\w'])\b{re.escape(orig)}\b(?![\w'])",
                    f"'{val_str}'",
                    updated,
                    flags=re.IGNORECASE,
                )
            tbl_col = f"{tbl}.{col}" if tbl else col
            if val_str not in updated:
                notes.append(f"`{tbl_col}` = '{val_str}'")

        if notes:
            updated = f"{updated.rstrip()} Verified database filter values: {', '.join(notes)}."
        return updated

    @classmethod
    async def extract_slots_and_enrich(
        cls,
        user_query: str,
        schema_docs: List[Dict[str, Any]],
        selected_tables: Optional[List[str]] = None,
        resolved_entities: Optional[List[Dict[str, Any]]] = None,
        table_alias_mappings: Optional[List[Dict[str, str]]] = None,
        column_alias_mappings: Optional[List[Dict[str, str]]] = None,
        conversation_history: Optional[List[Dict[str, Any]]] = None,
        model: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
    ) -> QuerySlotExtractionResult:
        """
        Single-pass Hybrid LLM call that extracts structured filter/projection slots
        AND produces a schema-grounded enriched query.

        Replaces brittle manual stopword/phrase heuristics with dynamic LLM understanding
        while downstream deterministic DB probing (`value_resolver.py`) verifies exact
        canonical DB literals. Falls back safely (`llm_succeeded=False`) on error/timeout.
        """
        if not user_query or not user_query.strip():
            return QuerySlotExtractionResult(enriched_query=user_query or "", llm_succeeded=False)

        schema_context = cls._scope_and_summarize_schema(schema_docs, selected_tables)
        if not schema_context:
            return QuerySlotExtractionResult(enriched_query=user_query, llm_succeeded=False)

        notices = cls._build_alias_and_entity_notices(
            user_query=user_query,
            selected_tables=selected_tables,
            resolved_entities=resolved_entities,
            table_alias_mappings=table_alias_mappings,
            column_alias_mappings=column_alias_mappings,
        )

        from ..services.chat_session_service import DBKBChatSessionService

        history_block = DBKBChatSessionService.format_conversation_history_block(conversation_history)
        history_notice = f"\n{history_block}\n" if history_block else ""

        prompt = f"""You are a dynamic schema-grounded query analyzer and enricher for relational databases.
Given a user's natural-language question and the available database schema, output ONE JSON object with:
1. "target_tables": list of relevant table names from the schema below.
2. "projected_columns": list of columns the user wants to retrieve, compute, or group by (SELECT/GROUP BY columns).
3. "filters": list of ONLY actual row-filtering predicates (WHERE conditions) extracted from the user question. Each filter object MUST have:
   - "table": target table name from the schema (or null if uncertain)
   - "column": target column name from the schema (or null if uncertain)
   - "concept": user's phrase/alias for that column if mentioned (e.g. "branch", "month", "issues")
   - "raw_value": exact substring/phrase/value from the question (keep multi-word phrases, initials, typos, and alphanumeric codes intact! e.g. "New mail ID transfer", "arun n", "novmer", "erode", "045AIR")
   - "kind": one of "free_text", "entity", "categorical", "person_name", "code", "date_relative", "date_literal", "numeric", "boolean"
4. "enriched_query": concise 1-3 sentence schema-grounded natural-language instruction for SQL generation.

CRITICAL SLOT EXTRACTION RULES:
- NEVER put table names, table aliases, or requested output/SELECT column names (e.g. "resolution", "sales", "hours", "growth") into "filters"! Put requested output columns in "projected_columns".
- NEVER put counted entity nouns (e.g. "project" in "how many project are assign to arun n") or action verbs ("assign", "show", "list", "resolve") into "filters"!
- Classify relative temporal expressions ("yesterday", "today", "last week", "recent") as kind="date_relative" — NEVER classify them as ticket/task subjects!
- Classify month names/abbreviations/typos targeting a text month column (e.g. "novmer", "apr") as kind="categorical" with column="month".
- Keep multi-word subject/title phrases TOGETHER as one "raw_value" (e.g. "New mail ID transfer", NOT separated into "new", "mail", "transfer").
- NEVER split/shorten person names or initials (keep "arun n" verbatim, kind="person_name").
- NEVER merge entity noun + status (for "request pending", raw_value is "pending", kind="categorical").
- For comparison/difference questions ("difference between A and B"), keep both compared items in "filters" and specify grouping by the compared item column alongside aggregated totals in "enriched_query".
- Keep all literals verbatim in "enriched_query" (e.g. keep 'Nov-27', 'apr', '045AIR', 'arun n' exact).

{notices['selected_notice']}
{notices['alias_notice']}
{notices['col_alias_notice']}
{notices['resolved_val_notice']}
{history_notice}
Available Database Schema:
{schema_context}

Original User Question: "{notices['query_with_resolved']}"

Respond with ONLY valid JSON matching:
{{"target_tables": [], "projected_columns": [], "filters": [], "enriched_query": ""}}"""

        chosen_model = model or getattr(settings, "sql_generation_model", "deepseek-ai/DeepSeek-V3")
        effective_timeout = timeout_seconds or min(
            float(getattr(settings, "sql_llm_timeout_seconds", 30.0)),
            10.0,
        )
        client = cls._get_client(timeout=effective_timeout, max_retries=0)

        try:
            response = await asyncio.wait_for(
                client.chat.completions.create(
                    model=chosen_model,
                    messages=[
                        {
                            "role": "system",
                            "content": "You extract structured query filter slots and enrich questions against database schemas. Output ONLY valid JSON.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.0,
                    max_tokens=450,
                ),
                timeout=effective_timeout + 1.0,
            )
            raw_text = (response.choices[0].message.content or "").strip()
            parsed = cls._parse_json_object(raw_text)
            if parsed is None:
                logger.warning("[QUERY_ENRICHER] Slot extractor returned non-JSON output; falling back to deterministic extractor.")
                return QuerySlotExtractionResult(enriched_query=user_query, llm_succeeded=False)

            enriched = str(parsed.get("enriched_query") or "").strip()
            if enriched.startswith('"') and enriched.endswith('"'):
                enriched = enriched[1:-1].strip()
            enriched = cls.sanitize_enriched_query(enriched, notices["alias_words"]) if enriched else user_query

            validated_filters: List[ExtractedFilterSlot] = []
            for raw_slot in parsed.get("filters") or []:
                if not isinstance(raw_slot, dict):
                    continue
                try:
                    slot = ExtractedFilterSlot.model_validate(raw_slot)
                    if slot.raw_value and slot.raw_value.strip():
                        validated_filters.append(slot)
                except Exception:
                    continue

            result = QuerySlotExtractionResult(
                target_tables=[str(t).strip() for t in (parsed.get("target_tables") or []) if str(t).strip()],
                projected_columns=[str(c).strip() for c in (parsed.get("projected_columns") or []) if str(c).strip()],
                filters=validated_filters,
                enriched_query=enriched,
                llm_succeeded=True,
            )
            logger.info(
                f"[QUERY_ENRICHER] Extracted {len(result.filters)} filter slot(s) "
                f"(tables={result.target_tables}, projected={result.projected_columns}) for '{user_query}'"
            )
            return result
        except AIGatewayError:
            raise
        except Exception as exc:
            logger.warning(f"[QUERY_ENRICHER] Slot extraction/enrichment failed ({exc}); falling back to deterministic extractor.")
            return QuerySlotExtractionResult(enriched_query=user_query, llm_succeeded=False)

    @classmethod
    def _get_client(cls, timeout: Optional[float] = None, max_retries: int = 2) -> GatewayOpenAICompatClient:
        req_timeout = timeout or getattr(settings, "sql_llm_timeout_seconds", 30.0)
        return GatewayOpenAICompatClient(timeout=req_timeout, max_retries=max_retries)

    @classmethod
    async def generate_3_rephrasings(
        cls,
        user_query: str,
        schema_docs: List[Dict[str, Any]],
        selected_tables: Optional[List[str]] = None,
        resolved_entities: Optional[List[Dict[str, Any]]] = None,
        table_alias_mappings: Optional[List[Dict[str, str]]] = None,
        model: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Dynamically generates 3 distinct, schema-grounded rephrased query options:
        1. Grouped / Aggregated Breakdown
        2. Detailed Itemized Listing
        3. Summary Metric / Count
        """
        if not user_query or not user_query.strip():
            return []

        # If specific tables were selected, isolate schema_docs strictly to those tables
        if selected_tables:
            sel_lower = {t.split(".")[-1].lower() for t in selected_tables}
            matched = [d for d in schema_docs if d.get("table_name", "").lower() in sel_lower]
            if matched:
                schema_docs = matched

        # Extract available tables and columns dynamically
        table_summaries = []
        for d in schema_docs:
            tbl = d.get("table_name", "")
            if not tbl:
                continue
            cols = d.get("column_names") or []
            fk_lines = re.findall(r'-\s*FOREIGN KEY\s*\(([^)]+)\)\s*REFERENCES\s*(?:[`"\w]+\.)?`?([a-zA-Z0-9_]+)`?\s*\(([^)]+)\)', d.get("text", ""), re.IGNORECASE)
            rel_str = ""
            if fk_lines:
                rel_str = "\n  Foreign Keys: " + ", ".join(f"`{tbl}.{src.strip('`')}` -> `{tgt_t.strip('`')}.{tgt_c.strip('`')}`" for src, tgt_t, tgt_c in fk_lines)
            if cols:
                col_list = ", ".join(cols[:40])
                table_summaries.append(f"- Table: `{tbl}`\n  Columns: {col_list}{rel_str}")
            else:
                table_summaries.append(f"- Table: `{tbl}`{rel_str}")

        schema_context = "\n".join(table_summaries) if table_summaries else "No schema docs available."
        selected_notice = ""
        if selected_tables:
            sel_str = ", ".join(f"`{t}`" for t in selected_tables)
            selected_notice = (
                f"\nCRITICAL: The user has explicitly selected target table(s): {sel_str}. "
                f"Every option MUST strictly and exclusively target these selected table(s) and their exact columns. "
                f"If the original user question references any other table or old query context, completely ignore that other table and rephrase the query intent specifically for {sel_str}.\n"
            )

        alias_notice = ""
        alias_words: List[str] = []
        if table_alias_mappings:
            alias_lines = []
            for m in table_alias_mappings:
                if isinstance(m, dict):
                    a_name = m.get("alias", "")
                    t_name = m.get("table", "")
                    if a_name and t_name:
                        alias_words.append(a_name)
                        alias_lines.append(f"- '{a_name}' is an alternative name (alias) for table `{t_name}`")
            if alias_lines:
                alias_notice = (
                    "\nCRITICAL TABLE ALIAS INSTRUCTION:\n"
                    "The following words/phrases in the user question are ALTERNATIVE NAMES (aliases) for tables:\n"
                    + "\n".join(alias_lines) + "\n"
                    "Rules for table aliases:\n"
                    "1. These alias tokens refer SOLELY to the database TABLE, NOT to any column value or filter.\n"
                    "2. NEVER interpret or rephrase a table alias token as a column filter (e.g. NEVER write 'where lob is ...', 'where name is ...', etc. for these alias words).\n"
                    "3. The user simply used the alias word to indicate which table to query.\n"
                )

        prompt = f"""You are a dynamic database query architect.
Given an informal user question and relational database schema, generate exactly 3 DISTINCT, practical ways to rephrase and execute the question against the actual database schema:

- Option 1 (Grouped Breakdown): Groups by the key column/entity with occurrence counts or aggregate measures.
- Option 2 (Detailed Records): Retrieves itemized records/columns for all matching entities with sorting.
- Option 3 (Summary Metric): Calculates overall totals, distinct counts, or statistical summary metrics.

Rules:
1. STRICT SCHEMA GROUNDING: You MUST ONLY reference tables and columns that are explicitly listed in 'Available Database Schema' below. Do NOT invent columns or tables.
2. Return ONLY a valid JSON array containing exactly 3 objects with these keys:
   - "id": 1, 2, or 3
   - "title": short title (2-4 words, e.g. "Grouped Duplicate Breakdown")
   - "tag": short badge tag (e.g. "Aggregation", "Detailed List", "Summary Count")
   - "rephrased_query": the complete, clear schema-aligned question to execute
   - "description": 1 short sentence explaining what data this option retrieves

{selected_notice}
{alias_notice}
Available Database Schema:
{schema_context}

Original User Question: "{user_query}"

Respond with ONLY the JSON array (no markdown code blocks, no explanations):"""

        chosen_model = model or getattr(settings, "sql_generation_model", "deepseek-ai/DeepSeek-V3")
        client = cls._get_client()

        try:
            response = await client.chat.completions.create(
                model=chosen_model,
                messages=[
                    {"role": "system", "content": "You are a database query architect. Output ONLY valid JSON."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.1,
                max_tokens=600,
            )
            raw_text = response.choices[0].message.content.strip()
            # Clean markdown code fences if LLM wrapped in ```json
            if "```" in raw_text:
                raw_text = re.sub(r"^```[a-zA-Z]*\n?", "", raw_text)
                raw_text = re.sub(r"\n?```$", "", raw_text)
            raw_text = raw_text.strip()

            parsed = json.loads(raw_text)
            if isinstance(parsed, list) and len(parsed) > 0:
                for opt in parsed:
                    if isinstance(opt, dict):
                        if "rephrased_query" in opt:
                            opt["rephrased_query"] = cls.sanitize_enriched_query(opt["rephrased_query"], alias_words)
                        if "description" in opt:
                            opt["description"] = cls.sanitize_enriched_query(opt["description"], alias_words)
                logger.info(f"[QUERY_ENRICHER] Successfully generated {len(parsed)} rephrasing options for '{user_query}'")
                return parsed[:3]
        except AIGatewayError:
            raise
        except Exception as exc:
            logger.warning(f"[QUERY_ENRICHER] Failed to generate 3 rephrasings via LLM ({exc}). Generating fallback options.")

        # Robust deterministic fallback if LLM or JSON fails
        target_tbl = selected_tables[0] if (selected_tables and len(selected_tables) > 0) else (schema_docs[0].get("table_name", "target_table") if schema_docs else "target_table")
        first_cols = schema_docs[0].get("column_names", ["id", "name"]) if schema_docs else ["id", "name"]
        key_col = next((c for c in first_cols if any(k in c.lower() for k in ("name", "code", "guid", "id", "title"))), first_cols[0] if first_cols else "id")

        return [
            {
                "id": 1,
                "title": "Grouped Breakdown",
                "tag": "Aggregation",
                "rephrased_query": f"List duplicate `{key_col}` values in `{target_tbl}` grouped by `{key_col}` with count greater than 1.",
                "description": f"Groups records by `{key_col}` to inspect frequency and find duplicate occurrences.",
            },
            {
                "id": 2,
                "title": "Detailed Record Listing",
                "tag": "Detailed Records",
                "rephrased_query": f"Retrieve all rows from `{target_tbl}` where `{key_col}` has duplicate entries, ordered by `{key_col}`.",
                "description": f"Selects full record attributes for items with matching `{key_col}` values.",
            },
            {
                "id": 3,
                "title": "Total Metric Summary",
                "tag": "Summary Count",
                "rephrased_query": f"Calculate the total count and distinct count of records in `{target_tbl}` matching '{user_query}'.",
                "description": f"Provides an aggregate summary metric of matching entries in `{target_tbl}`.",
            },
        ]

    @classmethod
    async def enrich_query(
        cls,
        user_query: str,
        schema_docs: List[Dict[str, Any]],
        selected_tables: Optional[List[str]] = None,
        resolved_entities: Optional[List[Dict[str, Any]]] = None,
        table_alias_mappings: Optional[List[Dict[str, str]]] = None,
        column_alias_mappings: Optional[List[Dict[str, str]]] = None,
        conversation_history: Optional[List[Dict[str, Any]]] = None,
        model: Optional[str] = None,
    ) -> str:
        """
        Dynamically enrich and clarify the user's natural language question
        based on the actual database schema and user-selected tables.
        """
        if not user_query or not user_query.strip():
            return user_query

        # If specific tables were selected, isolate schema_docs strictly to those tables
        if selected_tables:
            sel_lower = {t.split(".")[-1].lower() for t in selected_tables}
            matched = [d for d in schema_docs if d.get("table_name", "").lower() in sel_lower]
            if matched:
                schema_docs = matched

        # Extract available tables and columns dynamically
        table_summaries = []
        for d in schema_docs:
            tbl = d.get("table_name", "")
            if not tbl:
                continue
            cols = d.get("column_names") or []
            fk_lines = re.findall(r'-\s*FOREIGN KEY\s*\(([^)]+)\)\s*REFERENCES\s*(?:[`"\w]+\.)?`?([a-zA-Z0-9_]+)`?\s*\(([^)]+)\)', d.get("text", ""), re.IGNORECASE)
            rel_str = ""
            if fk_lines:
                rel_str = "\n  Foreign Keys: " + ", ".join(f"`{tbl}.{src.strip('`')}` -> `{tgt_t.strip('`')}.{tgt_c.strip('`')}`" for src, tgt_t, tgt_c in fk_lines)
            if cols:
                col_list = ", ".join(cols[:40])
                table_summaries.append(f"- Table: `{tbl}`\n  Columns: {col_list}{rel_str}")
            else:
                table_summaries.append(f"- Table: `{tbl}`{rel_str}")

        if not table_summaries:
            return user_query

        schema_context = "\n".join(table_summaries)
        selected_notice = ""
        if selected_tables:
            sel_str = ", ".join(f"`{t}`" for t in selected_tables)
            selected_notice = (
                f"\nCRITICAL: The user has explicitly selected target table(s): {sel_str}. "
                f"You MUST rewrite the query specifically targeting these selected table(s) and their exact columns. "
                f"If the question references any other table name, replace it with {sel_str}.\n"
            )

        alias_notice = ""
        alias_words: List[str] = []
        if table_alias_mappings:
            alias_lines = []
            for m in table_alias_mappings:
                if isinstance(m, dict):
                    a_name = m.get("alias", "")
                    t_name = m.get("table", "")
                    if a_name and t_name:
                        alias_words.append(a_name)
                        alias_lines.append(f"- '{a_name}' is an alternative name (alias) for table `{t_name}`")
            if alias_lines:
                alias_notice = (
                    "\nCRITICAL TABLE ALIAS INSTRUCTION:\n"
                    "The following words/phrases in the user question are ALTERNATIVE NAMES (aliases) for tables:\n"
                    + "\n".join(alias_lines) + "\n"
                    "Rules for table aliases:\n"
                    "1. These alias tokens refer SOLELY to the database TABLE, NOT to any column value or filter.\n"
                    "2. NEVER interpret or rephrase a table alias token as a column filter (e.g. NEVER write 'where lob is ...', 'where name is ...', etc. for these alias words).\n"
                    "3. The user simply used the alias word to indicate which table to query.\n"
                )

        col_alias_notice = ""
        if column_alias_mappings:
            col_alias_lines = []
            for m in column_alias_mappings:
                if isinstance(m, dict):
                    a_name = m.get("alias", "")
                    t_name = m.get("table", "")
                    c_name = m.get("column", "")
                    if a_name and t_name and c_name:
                        col_alias_lines.append(f"- '{a_name}' is an alternative name (alias) for column `{t_name}.{c_name}`")
            if col_alias_lines:
                col_alias_notice = (
                    "\nCRITICAL COLUMN ALIAS INSTRUCTION:\n"
                    "The following words/phrases in the user question are user-configured ALTERNATIVE NAMES for specific columns:\n"
                    + "\n".join(col_alias_lines) + "\n"
                    "Rules for column aliases:\n"
                    "1. You MUST map each alias directly to its assigned column (e.g. if 'gain' -> `Month_Wise_Growth.growth_pct`, select/use `growth_pct` directly).\n"
                    "2. NEVER reinterpret a mapped column alias as a calculated formula or subtraction (e.g. do NOT replace 'gain' with `sales - target` when 'gain' maps to `growth_pct`).\n"
                    "3. NEVER use the alias word itself as a WHERE filter value.\n"
                )

        resolved_val_notice = ""
        query_for_enricher = user_query
        if resolved_entities:
            val_lines = []
            for ent in resolved_entities:
                if not isinstance(ent, dict):
                    continue
                is_col_val = (
                    ent.get("type") == "column_value"
                    or (ent.get("column") and (ent.get("value") is not None or ent.get("matched_value") is not None) and not ent.get("id"))
                )
                if is_col_val:
                    tbl = ent.get("table", "")
                    col = ent.get("column", "")
                    orig = ent.get("original_term") or ent.get("user_term") or ""
                    val = ent.get("value") if ent.get("value") is not None else ent.get("matched_value")
                    if col and val is not None:
                        val_str = str(val)
                        if orig and re.search(rf"\b{re.escape(orig)}\b", query_for_enricher, re.IGNORECASE):
                            query_for_enricher = re.sub(
                                rf"\b{re.escape(orig)}\b",
                                f"'{val_str}'",
                                query_for_enricher,
                                flags=re.IGNORECASE,
                            )
                        orig_desc = f" (replacing '{orig}')" if orig else ""
                        tbl_prefix = f"{tbl}." if tbl else ""
                        val_lines.append(
                            f"- Exact database value for `{tbl_prefix}{col}` is '{val_str}'{orig_desc}. You MUST copy '{val_str}' verbatim and NEVER expand/change it (e.g. keep 'Nov-27' as 'Nov-27', NOT 'November')."
                        )
            if val_lines:
                resolved_val_notice = (
                    "\nCRITICAL RESOLVED COLUMN VALUES (VERIFIED AGAINST DATABASE):\n"
                    + "\n".join(val_lines)
                    + "\n"
                )

        from ..services.chat_session_service import DBKBChatSessionService

        history_block = DBKBChatSessionService.format_conversation_history_block(conversation_history)
        history_notice = f"\n{history_block}\n" if history_block else ""

        prompt = f"""You are a dynamic schema-grounded query enricher for relational databases.
Users often ask vague, informal, or conversational questions (e.g., "list all duplicate name", "show pending items", "best recent customers").
Your task is to enrich and clarify the user's question into an explicit, unambiguous natural language instruction that maps directly to the actual database schema.

Rules:
1. STRICT SCHEMA GROUNDING: You MUST ONLY use tables and columns that are explicitly listed under 'Available Database Schema' below. NEVER mention, invent, or assume any table (such as `add_ons` or `affiliate`) unless that exact table is listed below in 'Available Database Schema'. If a user query refers to a table not in the schema, ground it ONLY in the provided available tables.
2. DISAMBIGUATE TERMS:
   - "duplicate" -> identify the specific column (e.g. name, code, email) and specify grouping by that column with COUNT(*) > 1.
   - "recent / latest" -> order by the relevant date/timestamp or primary key descending.
   - "approved / pending / rejected / submitted / completed / closed / draft" -> filter by the actual status/stage column present in the schema (e.g. `stage`, `status`, `state`, `phase`). NEVER write "where approved is TRUE" or invent boolean columns for workflow status terms! Write "where the `stage` is 'approved'".
   - "budget available in 0 / budget is 0 / count = 0 / zero amount" -> filter using numeric comparison on the amount/budget column (e.g. "where the `budget` is 0" or "where `balance` is 0"). NEVER write "where budgeted is false"!
   - "budgetcode / project code / category name / foreign entity code or name" -> Columns ending in `_id` (e.g. `budget_id`, `project_id`) are foreign keys referencing parent table `id`s, NOT business codes! When the user specifies a code or name for a referenced entity (e.g. "budgetcode 5010172804"), specify joining the child table to the parent table on the foreign key (`cm_budget_requests.budget_id = cm_budgets.id`) and filtering on the parent table's `code` column (`cm_budgets.code` is "5010172804"). NEVER write "where budget_id is '5010172804'"!
   - "list all duplicate name" -> select the name column and count, grouped by the name column having count > 1 (do NOT ask for a single aggregate count if user asked to "list all").
   - "how much <metric> / total <metric>" (e.g. "how much sales") -> explicitly identify the matching numeric/metric columns from the schema (such as sales, actual, achieved, revenue, amount, value, growth columns) and specify computing SUM / totals of those metric columns rather than retrieving all columns.
   - "which <entity/dimension> has/is highest/most/top/lowest <metric>" (e.g. "which product line is highest sales") -> specify grouping by that entity/dimension column (e.g. `product_name`), calculating `SUM(<metric_col>)` ignoring NULLs, returning BOTH the dimension column and the aggregated total metric, and ordering by the aggregated total descending (or ascending for lowest) with NULLs excluded/last.
   - "difference / gap / compare / variance / ratio between A and B" (e.g. "sales difference between 045AIR and 016NFR") -> NEVER collapse the query to a single subtracted number alone; specify returning the aggregated metric grouped by each compared entity/item (e.g. `product_code` and `SUM(<metric_col>)` filtered to both A and B) so both underlying totals and their difference can be shown cleanly.
3. PRESERVE INTENT & EXACT USER/RESOLVED LITERALS: Do not change what the user wants to know; only make it crystal clear, referencing the exact table and column names. NEVER expand, shorten, or drop parts of person names, initials, abbreviated filter values, or codes (e.g., keep `'arun n'` verbatim as `'arun n'` with the `'n'` initial — NEVER drop `'n'` to `'Arun'`; keep `'Nov-27'` as `'Nov-27'`, NOT `'November'`; keep `'apr'` as `'apr'`, NOT `'April'`; keep `'045AIR'` as `'045AIR'`).
4. Keep the enriched query concise (1-3 sentences). Return ONLY the enriched question without explanations or code fences.

{selected_notice}
{alias_notice}
{col_alias_notice}
{resolved_val_notice}
{history_notice}
Available Database Schema:
{schema_context}

Original User Question: "{query_for_enricher}"

Enriched Schema-Grounded Question:"""

        chosen_model = model or getattr(settings, "sql_generation_model", "deepseek-ai/DeepSeek-V3")
        client = cls._get_client()

        try:
            response = await client.chat.completions.create(
                model=chosen_model,
                messages=[
                    {"role": "system", "content": "You enrich and clarify natural language questions against database schemas. Be concise and precise."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.0,
                max_tokens=256,
            )
            enriched = response.choices[0].message.content.strip()
            # Clean up quotes if returned
            if enriched.startswith('"') and enriched.endswith('"'):
                enriched = enriched[1:-1].strip()
            if enriched:
                enriched = cls.sanitize_enriched_query(enriched, alias_words)
                logger.info(f"[QUERY_ENRICHER] Original: '{user_query}' -> Enriched: '{enriched}'")
                return enriched
            return user_query
        except AIGatewayError:
            raise
        except Exception as exc:
            logger.warning(f"[QUERY_ENRICHER] Failed to enrich query dynamically ({exc}). Using original query.")
            return user_query
