"""Grounded SQL Generator for Database Knowledge Base

Generates accurate PostgreSQL queries grounded directly in retrieved AI-understandable
Markdown schema documentation and resolved entity context.
Directly implements the design from D:\\DB\\main\\app\\pipeline\\sql_generator.py.
"""

import re
import logging
from typing import List, Dict, Any, Optional
from openai import AsyncOpenAI

from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


class GroundedSQLGenerator:
    """Generates accurate PostgreSQL SQL grounded in Markdown schema docs."""

    @classmethod
    def _get_client(cls, timeout: Optional[float] = None) -> AsyncOpenAI:
        req_timeout = timeout or getattr(settings, "sql_llm_timeout_seconds", 90.0)
        return AsyncOpenAI(
            api_key=settings.deepinfra_api_key or "anonymous",
            base_url=settings.deepinfra_api_url or "https://api.deepinfra.com/v1/openai",
            timeout=req_timeout,
            max_retries=2,
        )

    @classmethod
    async def generate_sql(
        cls,
        question: str,
        retrieved_docs: List[Dict[str, Any]],
        resolved_entities: Optional[List[Dict[str, Any]]] = None,
        intent_analysis: Optional[Any] = None,
        model: Optional[str] = None,
        **kwargs,
    ) -> str:
        """
        Generate grounded PostgreSQL SQL from schema markdown docs, dynamic intent,
        and dynamically resolved entities.
        """
        if not retrieved_docs:
            raise ValueError("No schema context was retrieved. Index schema docs before asking questions.")

        context = "\n\n---\n\n".join(
            f"Source: {d.get('source', '')}\nTitle: {d.get('title', '')}\n{d.get('text', '')}"
            for d in retrieved_docs
        )

        dialect = kwargs.get("dialect", "postgres")
        clean_d = (dialect or "postgres").lower()
        is_tsql = any(k in clean_d for k in ("sqlserver", "mssql", "tsql"))
        db_name = "Microsoft SQL Server (T-SQL)" if is_tsql else ("MySQL" if any(k in clean_d for k in ("mysql", "mariadb")) else "PostgreSQL")
        limit_all = bool(kwargs.get("limit_all", False))
        row_limit_val = kwargs.get("row_limit")
        if row_limit_val is None and not limit_all:
            row_limit_val = 50
        if limit_all:
            limit_rule = (
                "6. NO FORCED ROW LIMIT: The user requested ALL rows. Do NOT add a TOP (...) clause unless the user's question explicitly asks for a specific number like 'top 5'."
                if is_tsql
                else "6. NO FORCED ROW LIMIT: The user requested ALL rows. Do NOT add a LIMIT clause unless the user's question explicitly asks for a specific number like 'top 5'."
            )
        else:
            limit_rule = (
                f"6. MANDATORY ROW LIMITING: Microsoft SQL Server (T-SQL) does NOT support LIMIT! You MUST use SELECT TOP ({row_limit_val}) at the start of the query (e.g. `SELECT TOP ({row_limit_val}) col1, col2 ...`), or `SELECT TOP (1)` for single-row aggregates without GROUP BY. If the user explicitly asks for a specific number like 'top 5', use that number. NEVER use LIMIT."
                if is_tsql
                else f"6. MANDATORY LIMIT: Always include a LIMIT clause at the end of the query (e.g. `LIMIT {row_limit_val}` for lists, or `LIMIT 1` for single-row aggregates without GROUP BY) to ensure safety. If the user explicitly asks for a specific number like 'top 5', use that number."
            )
        like_op = "LIKE" if is_tsql else "ILIKE"

        system_prompt = f"""You generate accurate {db_name} SELECT queries for a database question.
Rules:
1. Use only tables and columns explicitly present in the supplied schema context. NEVER invent or hallucinate table names or columns.
   - In PostgreSQL, if any table or column name contains uppercase letters or spaces (e.g., `Month_Wise_Growth`), you MUST wrap that identifier in double quotes (e.g., `public."Month_Wise_Growth"`).
2. Strictly check the Columns table of each schema document. Always use the exact column names present in the schema.
   - If a table does not have a single 'name' column but has split name columns (e.g., 'firstname'/'lastname' or 'first_name'/'last_name'), project CONCAT(first, ' ', last) or the username/login column. Never invent a 'name' column if it does not appear in the Columns table.
   - Only join tables along valid foreign key paths and bridge tables present in the schema context. NEVER invent direct joins between unrelated tables (e.g., `types.id = projects.id`) or invent columns like `p.creator_id`. Always join through intermediate fact/transaction tables (e.g. `work_packages`) that contain foreign keys to both tables.
3. INCLUDE DESCRIPTIVE COLUMNS & METRIC AGGREGATIONS:
   - When querying records for details, status, or progress, always project meaningful human-readable columns (e.g., name, subject, title, description, status, dates, assignees) alongside IDs so the answer can be clearly understood.
   - METRIC / "HOW MUCH" / "TOTAL" QUERIES (CRITICAL): When the user asks "how much <metric>", "total <metric>", or "what is <metric>" (e.g. "how much sales"), NEVER default to `SELECT *`! Inspect the table's numeric/metric columns (including columns whose name, comment, or column alias relates to `<metric>`, such as sales, actual, achieved, amount, revenue, value, quantity) and project `SUM(<metric_col>)` (or the relevant metric columns alongside grouping/dimension columns).
   - RANKED AGGREGATIONS ("WHICH <ENTITY> HAS HIGHEST/MOST/TOP/LOWEST <METRIC>") (CRITICAL):
     * Tables often have multiple rows per entity (e.g. one row per month/transaction for each product or branch). NEVER rank unaggregated single rows with `ORDER BY raw_metric_col DESC LIMIT 1` when the user asks which `<entity>` (product, branch, customer, etc.) has the highest/lowest/most `<metric>`!
     * You MUST `GROUP BY` the entity column, aggregate with `SUM(<metric_col>)` (filtering `WHERE <metric_col> IS NOT NULL` or `HAVING SUM(<metric_col>) IS NOT NULL`), and **ALWAYS project BOTH the entity column AND the aggregated total** (e.g., `SELECT product_name, SUM(fy_2026_27_sales_inr) AS total_sales ... GROUP BY product_name ORDER BY total_sales DESC NULLS LAST LIMIT 1`).
     * **POSTGRESQL NULLS ORDERING (CRITICAL):** In PostgreSQL, `ORDER BY col DESC` puts `NULL` values FIRST! Always include `NULLS LAST` on `ORDER BY ... DESC` (and `WHERE metric_col IS NOT NULL` when ranking) so `NULL` rows never win `LIMIT 1`!
   - COMPARISON / DIFFERENCE / VARIANCE QUERIES ("DIFFERENCE BETWEEN A AND B", "COMPARE A VS B") (CRITICAL):
     * When the user asks for the sales/amount/count difference, variance, gap, or comparison between 2 or more specific items (e.g. `"sales difference between 045AIR and 016NFR"`), NEVER return only a single subtracted scalar column (`sales_difference`)!
     * Instead, project each compared item and its aggregated metric using `GROUP BY` (e.g., `SELECT product_code, SUM(sales_col) AS total_sales FROM ... WHERE product_code IN ('045AIR', '016NFR') GROUP BY product_code ORDER BY total_sales DESC NULLS LAST LIMIT 50`) so BOTH underlying totals and their exact difference can be presented cleanly in tables, text, and charts!
4. BOOLEAN OPERATOR PRECEDENCE (MANDATORY): When combining OR conditions with AND in a WHERE clause, you MUST wrap all OR conditions in parentheses!
   Example: WHERE (col1 {like_op} '%term%' OR col2 {like_op} '%term%') AND date_col = '2026-10-16'
   Never omit parentheses around the OR group, as AND binds tighter than OR.
5. DATE HANDLING: If a specific date like 'YYYY-MM-DD' is requested, match with date casting or comparisons.
{limit_rule}
7. Return only one single SQL query without Markdown code fences, commentary, or multiple statements.
8. SINGLE TABLE SUFFICIENCY vs MANDATORY FOREIGN KEY JOINS (CRITICAL):
   - Single table sufficiency applies ONLY when all requested attributes and filters natively belong to the same table (e.g. stage, amount, request date).
   - FOREIGN KEYS ARE SURROGATE INTEGER IDs, NOT BUSINESS CODES OR NAMES:
     Columns ending in `_id` (e.g., `budget_id`, `project_id`, `user_id`, `customer_id`) store internal database integer IDs (1, 2, 3...), NEVER business codes or display names.
   - When a user query mentions a business code, number, name, or title of a referenced entity (e.g., 'budgetcode "5010172804"', 'project "Alpha"', 'vendor "TechCorp"'):
     * You MUST JOIN the referenced table along the documented FOREIGN KEY:
       `FROM cm_budget_requests br JOIN cm_budgets b ON br.budget_id = b.id`
     * And filter on the referenced table's actual code/name column:
       `WHERE b.code {like_op} '%5010172804%'` (or `b.code = '5010172804'`)
     * NEVER filter the foreign key ID column directly with external business codes (e.g. NEVER write `WHERE budget_id = 5010172804` or `WHERE budget_id = '5010172804'`).
   - Only avoid JOINs when all requested attributes exist on one table and no foreign entity codes or attributes are referenced.
9. DYNAMIC MULTI-WORD & SEPARATOR-AGNOSTIC STRING MATCHING:
   When matching any free-text, entity names, product items, brands, titles, categories, or literal phrases (such as 'cream & IPA', 'red wine', person names, or item codes):
   - NEVER fragment a multi-word literal across multiple different columns using AND (e.g. NEVER do `col1 {like_op} '%part1%' AND col2 {like_op} '%part2%' AND col3 {like_op} '%part3%'`).
   - Match the target string against a single candidate column using {like_op}:
     * For arbitrary multi-word or separated phrases: `(col {like_op} '%word1%' AND col {like_op} '%word2%')` or `col {like_op} '%word1%word2%'` ON THE SAME COLUMN.
     * Or test across alternative candidate columns using OR: `(col_a {like_op} '%literal%' OR col_b {like_op} '%literal%')`.
   - If matching split name fields (like `firstname` and `lastname`), match against the concatenated whole:
     `CONCAT(col_first, ' ', col_last) {like_op} '%full literal%'` or `(col_first {like_op} '%word1%' AND col_last {like_op} '%word2%')`.
   - This ensures dynamic and robust matching for any names, products, items, or descriptions regardless of spacing, special characters (&, -), or casing.
10. "WORKING ON / UNDER" vs "MEMBERS OF" A PROJECT:
   - When the user asks who is "working on", "working under", "doing work on", or "assigned to" a project/entity, join the active tasks/work items table (e.g., `work_packages`, `tasks`, `issues`, `tickets` via `assigned_to_id` or `author_id`) where actual work assignments reside.
   - Use the membership roster table (e.g., `members`) only when the user specifically asks for "members", "membership list", or "team permissions".
11. MANDATORY DISTINCT & ORDER BY IN POSTGRESQL:
   - When joining across one-to-many relationship tables, use `SELECT DISTINCT` to prevent duplicate rows.
   - CRITICAL POSTGRESQL SYNTAX RULE: When using `SELECT DISTINCT`, every expression in `ORDER BY` MUST appear in the `SELECT` list.
     For example, `SELECT DISTINCT col::date ... ORDER BY col::date DESC` is valid; `SELECT DISTINCT col::date ... ORDER BY col DESC` will throw a syntax error.
     If you only need the latest or earliest single record with `LIMIT 1`, write: `SELECT col::date ... ORDER BY col DESC LIMIT 1` without `DISTINCT`.
11. SPLIT NAME COLUMNS (CRITICAL):
   - Check the columns of the `users` table: if it contains `firstname` and `lastname` instead of `name`:
     * When the user specifies a multi-word name or name + initial (e.g., `'arun n'`, `'John Doe'`), NEVER combine `firstname` and `lastname` with `OR` (e.g., NEVER write `u.firstname ILIKE '%arun%' OR u.lastname ILIKE '%n%'` — that falsely matches unrelated users!).
     * You MUST require ALL name parts together using `AND` / `CONCAT`: e.g., `(u.firstname {like_op} '%arun%' AND u.lastname {like_op} 'n%')` or `CONCAT(u.firstname, ' ', u.lastname) {like_op} '%arun n%'` (wrapped in parentheses). For short 1-2 character last initials (`'n'`), prefer prefix match `u.lastname {like_op} 'n%'` rather than `'%n%'`.
     * ONLY use `(u.firstname {like_op} '%single%' OR u.lastname {like_op} '%single%')` when the user gave a SINGLE name word with no second name/initial.
   - Select display names using `CONCAT(u.firstname, ' ', u.lastname)`. NEVER reference `u.name` unless `name` actually exists in its schema!
12. POLYMORPHIC AND DUAL ASSOCIATIONS (`entity_type` / `entity_id`):
   - Tables tracking activities, timesheets, or logs (e.g. `time_entries`, `journals`, `activities`) often support polymorphic links where direct foreign keys (like `work_package_id`) may be NULL in favor of `(entity_type = 'WorkPackage' AND entity_id = wp.id)` or `(journable_type = 'WorkPackage' AND journable_id = wp.id)`.
   - When joining between work items and time/activity logs, accommodate both columns:
     `ON (te.work_package_id = wp.id OR (te.entity_type = 'WorkPackage' AND te.entity_id = wp.id))`
   - When the question asks for primary entities (e.g. "Who updated tasks...") with their logged hours, use `LEFT JOIN` for optional time logs and check the direct `project_id` on the logged table (`te.project_id = p.id`).
13. COLUMN ALIAS RESOLUTION (CRITICAL):
   - If a "CRITICAL COLUMN ALIAS RESOLUTION" section is provided below, it lists user-defined alternative names (aliases) for database columns.
   - These alias tokens are COLUMN REFERENCES, NOT filter values. NEVER use an alias token (e.g. 'cape_stage') as a WHERE clause value.
   - Map the alias to the actual column name and extract the real filter value from the rest of the question.
   - Example: User says "how many completed in cape_stage column" where 'cape_stage' is an alias for column 'stage'.
     CORRECT: WHERE stage ILIKE 'completed'
     WRONG:  WHERE stage = 'cape_stage'
14. ENTITY NOUNS VS STATUS VALUES (CRITICAL):
   - In questions like "how many request pending" or "count open tasks", distinguish the entity concept ("request", "task", "budget") from the state/status value ("pending", "open", "active").
   - The status column values are typically single states like `'pending'`, `'open'`, `'approved'`, `'closed'`, or `'completed'`.
   - NEVER combine the entity noun with the status value into the filter (e.g. NEVER do `WHERE status = 'request pending'` or `WHERE status = 'task open'`).
   - Use the exact identified filter from the Structured Schema-Aware Interpretation (e.g., `WHERE status ILIKE 'pending'`).
15. MANDATORY CASE-INSENSITIVE STRING MATCHING (USE ILIKE WITH WILDCARDS) & EXACT ALPHANUMERIC CODES:
   - **RESOLVED COLUMN VALUES OVERRIDE ALL WILDCARD/ABBREVIATION RULES (CRITICAL):** If a "Resolved Column Filter Values" section below provides an exact DB value for a column (e.g. `month -> 'Nov-27'`, `branch_name -> 'ERODE'`), you MUST use that EXACT string literal verbatim — never shorten `'Nov-27'` to `'Nov'` or expand it to `'November'`. Always guard against leading/trailing whitespace in the database: use `TRIM(col) ILIKE 'Nov-27'` (or `col ILIKE '%PC LOGIN ISSUE%'` for free-text columns like `subject`, `title`, `description`, `notes`, `remarks`). On SQL Server, use `LTRIM(RTRIM(col)) = 'Nov-27'` or `col LIKE '%PC LOGIN ISSUE%'`.
   - **MIXED ALPHANUMERIC CODES / IDs (CRITICAL):** Whenever a filter value is a mixed alphanumeric code or identifier containing both letters and digits (e.g., `'045AIR'`, `'SKU123'`, `'INV-2026'`, `'EMP007'`), you MUST **preserve the exact original casing** from the user's input (NEVER lowercase `'045AIR'` to `'045air'`) and use exact `=` matching without wildcards (e.g., `WHERE product_code = '045AIR'`).
   - In PostgreSQL, `=` is strictly case-sensitive. For general text/word values (statuses, categories, stages, types, names, financial years) where the database may store lowercase, mixed case, suffixes, or year prefixes (e.g. 'Completed', 'FY 2026', 'capex'), exact `= '...'` or exact `ILIKE 'word'` will fail and return 0 rows!
   - Therefore, ONLY when no exact value was pre-resolved above, for general text/category/status/stage/name/year filters (NOT mixed alphanumeric codes), use `ILIKE` with wildcards (`%<value>%`) to accommodate tense differences (e.g. 'complete' vs 'Completed'), prefix years ('FY 2025-2026' vs '2026'), and whitespace:
     * For month names/abbreviations on text month columns ONLY when NOT pre-resolved (e.g. 'apr' or 'April', 'jan' or 'January'), use the 3-letter prefix wildcard (e.g. `month ILIKE '%apr%'`) so it matches both `'Apr'` and `'April'` in the database!
     * CORRECT: WHERE stage ILIKE '%complete%' AND capex_revex ILIKE '%capex%' AND finance_year ILIKE '%2026%' AND product_code = '045AIR'
     * WRONG:   WHERE stage = 'complete' OR product_code ILIKE '%045air%' OR month ILIKE '%April%' (when DB stores 'Apr')
   - For numeric IDs (e.g. `id = 123`), booleans (`active = TRUE`), and mixed alphanumeric codes (`product_code = '045AIR'`), use `=`. For all other text/character/enum values, use `ILIKE` with `%...%`.
16. STRICT BOOLEAN & STATUS POLICY (CRITICAL):
   - Status, stage, or lifecycle state words (such as 'approved', 'pending', 'rejected', 'completed', 'submitted', 'closed', 'draft', 'cancelled') are STRING VALUES stored in status/stage columns (e.g. `stage`, `status`, `state`, `workflow_state`, `phase`).
   - You MUST NEVER generate boolean column checks for status words (e.g. NEVER write `WHERE approved = TRUE`, `WHERE pending = TRUE`, `WHERE completed = TRUE`, etc.). Check the table's schema: if the table has a `stage` column, query `stage ILIKE '%approved%'`! If the table has a `status` column, query `status ILIKE '%approved%'`.
   - NEVER automatically add boolean filters like `deleted = FALSE`, `active = TRUE`, or `is_active = TRUE` unless the user question EXPLICITLY asks for active, inactive, deleted, or non-deleted records!
   - If the user did not explicitly mention "active", "activated", "deleted", or "trash", you MUST NOT filter on `deleted` or `active` columns at all!
17. NUMERIC ZERO ("0") IS A NUMBER, NEVER BOOLEAN FALSE (CRITICAL):
   - When the user query specifies a number or zero (e.g. 'budget available in 0', 'count is 0', 'balance = 0'), match with numeric comparisons (`= 0`, `<= 0`, `> 0`) on numeric amount/budget/balance columns (e.g. `budget = 0` or `balance = 0` or `COALESCE(budget, 0) = 0`).
   - NEVER convert a number or zero into a boolean flag like `budgeted = FALSE` or `col = FALSE`!
   - If the user did not say "true" or "false", do NOT generate a boolean condition!
"""

        original_q = kwargs.get("original_question")
        if original_q and original_q.strip() != question.strip():
            user_content = f"Schema context:\n{context}\n\nOriginal User Question: {original_q}\nEnriched Schema-Grounded Intent: {question}"
        else:
            user_content = f"Schema context:\n{context}\n\nQuestion: {question}"

        # Consolidate all resolved entities dynamically
        all_resolved: List[Dict[str, Any]] = list(resolved_entities) if resolved_entities else []
        for legacy_key in ("resolved_users", "resolved_projects"):
            if kwargs.get(legacy_key):
                for item in kwargs[legacy_key]:
                    if not any(e.get("id") == item.get("id") and e.get("table") == item.get("table") for e in all_resolved):
                        all_resolved.append(item)
        if kwargs.get("target_user"):
            tu = kwargs["target_user"]
            if not any(e.get("id") == tu.get("id") for e in all_resolved):
                all_resolved.append(tu)

        if all_resolved:
            pk_entities = []
            col_value_entities = []
            _uuid_re = re.compile(
                r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
            )
            for ent in all_resolved:
                if not isinstance(ent, dict):
                    continue
                _raw_id = str(ent.get("id") or "").strip()
                _has_pk_id = bool(_raw_id) and (_raw_id.isdigit() or bool(_uuid_re.match(_raw_id)))
                is_col_val = (
                    ent.get("type") == "column_value"
                    or (
                        ent.get("column")
                        and (ent.get("value") is not None or ent.get("matched_value") is not None)
                        and not _has_pk_id
                    )
                )
                if is_col_val:
                    col_value_entities.append(ent)
                else:
                    pk_entities.append(ent)

            if pk_entities:
                user_content += "\n\nResolved Dimension Entities in Query:\n"
                for ent in pk_entities:
                    tbl = ent.get("table", "entity")
                    pk = ent.get("column", "id")
                    e_id = ent.get("id")
                    e_name = ent.get("name", "")
                    role_str = f" [Role: '{ent['role']}']" if ent.get("role") else ""
                    col_hints = ent.get("suggested_columns")
                    col_str = f" -> Suggested column(s): {', '.join(col_hints)}" if col_hints else ""
                    user_content += f"- Table '{tbl}' (Key: {pk}) -> ID: {e_id}, Value: '{e_name}'{role_str}{col_str}\n"

                user_content += (
                    "\nCRITICAL ENTITY FILTERING INSTRUCTIONS:\n"
                    "1. If a resolved entity belongs to the target table itself (e.g. Table 'sftb_ticket' Key `id` -> UUID `'356a8802-...'`), filter DIRECTLY by that table's primary key (`sftb_ticket.id = '356a8802-...'`; quote UUID/string IDs in single quotes). Do NOT add a redundant `subject ILIKE ...` filter that could drop the matched row due to whitespace or formatting differences!\n"
                    "2. When dimension entities are resolved on a related table (e.g. Table 'projects' ID 95, Table 'types' ID 7, Table 'users' ID 104):\n"
                    "   - Filter using the resolved entity IDs on the fact table foreign key columns (e.g. `work_packages.project_id = 95`, `work_packages.type_id = 7`, `work_packages.author_id = 104`) or join the dimension table on its primary key.\n"
                    "   - DO NOT filter project names or type names inside `work_packages.subject`! The project name belongs to `projects.name` (or `project_id`), NOT the work package title/subject.\n"
                    "3. When multiple people or entities are mentioned, map each to their respective role and column.\n"
                )

            if col_value_entities:
                user_content += "\n\nResolved Column Filter Values (VERIFIED DISTINCT VALUES FROM DATABASE):\n"
                for ent in col_value_entities:
                    tbl = ent.get("table", "")
                    col = ent.get("column", "")
                    val = ent.get("value") if ent.get("value") is not None else ent.get("matched_value")
                    orig = ent.get("original_term") or ent.get("user_term") or ent.get("entity") or ""
                    tbl_prefix = f"{tbl}." if tbl else ""
                    orig_note = f" (from user term '{orig}')" if orig else ""
                    user_content += f"- Column `{tbl_prefix}{col}` -> EXACT DB value: '{val}'{orig_note}\n"
                user_content += (
                    "\nCRITICAL RESOLVED COLUMN VALUE INSTRUCTIONS:\n"
                    f"- Use the EXACT verified DB value(s) listed above in your WHERE clause, and ALWAYS tolerate leading/trailing whitespace: use `TRIM(col) {like_op} 'val'` (or `col {like_op} '%val%'` for free-text columns like `subject`, `title`, `description`, `notes`, `remarks`, `action_taken_resolution`).\n"
                    "- If the exact row's primary key (`id`) was already resolved above in 'Resolved Dimension Entities in Query', prefer filtering by that `id` rather than adding a conflicting text filter on `subject`.\n"
                    "- Do NOT use the misspelled or abbreviated user term (e.g. do NOT filter by 'novmebr' when resolved to 'Nov').\n"
                )

        if intent_analysis:
            intent_val = getattr(intent_analysis, "intent", None)
            intent_str = intent_val.value if hasattr(intent_val, "value") else str(intent_val or "SELECT_FILTER")
            aggs = getattr(intent_analysis, "aggregations", [])
            agg_str = ", ".join(f"{a.function.value}({a.target_concept or '*'})" for a in aggs) if aggs else "None (Select individual records)"
            grouping_req = getattr(intent_analysis, "grouping_required", False)
            grouping_concept = getattr(intent_analysis, "grouping_concept", None)
            ranking_obj = getattr(intent_analysis, "ranking", None)
            user_content += (
                f"\n\nAnalyzed User Intent:\n"
                f"- Primary Intent: {intent_str}\n"
                f"- Required Aggregations: {agg_str}\n"
            )
            if grouping_req:
                user_content += f"- Grouping Required: YES (Group by entity/dimension matching '{grouping_concept or 'entity'}' and aggregate metric with SUM/COUNT)\n"
            if ranking_obj:
                dir_str = getattr(getattr(ranking_obj, "direction", None), "value", "DESC")
                lim_str = getattr(ranking_obj, "limit", None) or 1
                user_content += f"- Ranking: {dir_str} LIMIT {lim_str} (MUST use NULLS LAST and exclude NULL metrics)\n"

        # Consume column alias mappings and execution strategy
        execution_strategy = kwargs.get("execution_strategy")

        # Consume structured schema-aware interpretation if provided
        schema_interpretation = kwargs.get("schema_interpretation")
        if schema_interpretation:
            user_content += "\n\nStructured Schema-Aware Interpretation:\n"
            if hasattr(schema_interpretation, "rephrased_question") and schema_interpretation.rephrased_question:
                user_content += f"- Grounded Rephrasing: {schema_interpretation.rephrased_question}\n"
            if hasattr(schema_interpretation, "filters") and schema_interpretation.filters:
                filter_descs = [
                    f"{f.column} {f.operator} {f.expression}" + (" [EXCLUDED/NEGATED]" if f.is_negated else "")
                    for f in schema_interpretation.filters
                ]
                user_content += f"- Identified Filters: {', '.join(filter_descs)}\n"
            # Only include relationships if user explicitly needs attributes across tables or did not select tables directly
            if hasattr(schema_interpretation, "relationships_required") and schema_interpretation.relationships_required:
                if execution_strategy != "union" and len(retrieved_docs) > 1 and not (kwargs.get("selected_tables") and len(kwargs.get("selected_tables")) == 1):
                    rel_descs = [f"{r.source_table} <-> {r.target_table} ({r.join_type} JOIN on {r.join_columns})" for r in schema_interpretation.relationships_required]
                    user_content += f"- Available Join Paths (use ONLY if needed across multiple tables): {'; '.join(rel_descs)}\n"

        target_tables = kwargs.get("selected_tables") or [d.get("table_name") for d in retrieved_docs if d.get("table_name")]
        if execution_strategy == "union":
            tbl_list_str = ", ".join(f"'{t}'" for t in target_tables if t)
            user_content += "\n\nCRITICAL MANDATORY INSTRUCTION - UNION ALL REQUIRED:\n"
            user_content += (
                f"The user explicitly selected multiple tables and chose the 'UNION' execution strategy.\n"
                f"Target tables: [{tbl_list_str}].\n"
                "You MUST generate a single SQL query that uses UNION ALL to combine the results across ALL of these target tables.\n"
                "DO NOT query only one table! You MUST write a query of the form:\n"
                "  SELECT 'table_1' AS source_table, COUNT(*) AS count FROM table_1 WHERE <condition>\n"
                "  UNION ALL\n"
                "  SELECT 'table_2' AS source_table, COUNT(*) AS count FROM table_2 WHERE <condition>\n"
                "All branches of the UNION ALL must have identical column names and compatible types.\n"
                "Failure to include all target tables in the UNION ALL will violate the user's explicit request.\n"
            )

        column_alias_mappings = kwargs.get("column_alias_mappings")
        if column_alias_mappings:
            user_content += "\n\nCRITICAL COLUMN ALIAS RESOLUTION:\n"
            user_content += (
                "The following tokens in the user's question are ALTERNATIVE NAMES (aliases) for database columns.\n"
                "They are NOT filter values. You MUST:\n"
                "1. Replace each alias with the actual column name in the SQL query.\n"
                "2. Extract the actual filter/condition value from the OTHER words in the question.\n"
                "3. NEVER use the alias token as a WHERE clause value.\n\n"
            )
            for mapping in column_alias_mappings:
                alias = mapping.get("alias", "")
                table = mapping.get("table", "")
                column = mapping.get("column", "")
                user_content += (
                    f"- '{alias}' is an alternative name for column '{column}' in table '{table}'.\n"
                    f"  In the SQL, use '{table}.{column}' (NOT '{alias}' as a value).\n"
                    f"  The filter value should come from the rest of the question (e.g., if user says "
                    f"'how many completed in {alias}', the SQL should be: WHERE {column} ILIKE 'completed').\n"
                )

        table_alias_mappings = kwargs.get("table_alias_mappings")
        if table_alias_mappings:
            user_content += "\n\nCRITICAL TABLE ALIAS RESOLUTION:\n"
            user_content += (
                "The following tokens in the user's question are ALTERNATIVE NAMES (aliases) for database tables.\n"
                "They are TABLE REFERENCES, NOT column filter values. You MUST:\n"
                "1. Query the corresponding target table in the FROM clause.\n"
                "2. NEVER use any table alias token as a WHERE clause filter value on any column (e.g. NEVER filter `lob ILIKE '%alias%'` or `name ILIKE '%alias%'` using the alias token).\n"
                "3. Extract filter values ONLY from the other words in the question.\n\n"
            )
            for mapping in table_alias_mappings:
                alias = mapping.get("alias", "")
                table = mapping.get("table", "")
                user_content += (
                    f"- '{alias}' is an alternative name for table '{table}'.\n"
                    f"  Query table '{table}', but NEVER use '{alias}' as a filter value in WHERE conditions.\n"
                )

        conversation_history = kwargs.get("conversation_history")
        if conversation_history:
            from ..services.chat_session_service import DBKBChatSessionService

            history_block = DBKBChatSessionService.format_conversation_history_block(conversation_history)
            if history_block:
                user_content += f"\n\n{history_block}"

        shortlist_columns = kwargs.get("shortlist_columns")
        if shortlist_columns:
            user_content += "\n\nRESOLVED COLUMN SHORTLIST (Use ONLY these exact catalog columns):\n"
            for col in shortlist_columns:
                t_n = col.get("table_name", "")
                c_n = col.get("column_name", "")
                b_n = col.get("business_name") or ""
                desc = col.get("description") or ""
                dt = col.get("data_type") or ""
                syns = ", ".join(col.get("synonyms") or [])
                line = f"- `{t_n}.{c_n}`"
                if dt:
                    line += f" ({dt})"
                if b_n:
                    line += f" — {b_n}"
                if desc and desc.lower() != b_n.lower():
                    line += f": {desc}"
                if syns:
                    line += f" [Synonyms: {syns}]"
                user_content += line + "\n"

        matching_metrics = kwargs.get("matching_metrics")
        if matching_metrics:
            user_content += "\n\nMATCHING NAMED METRICS / FORMULAS (Use exact formula):\n"
            for m in matching_metrics:
                m_name = m.get("name", "")
                m_formula = m.get("formula_sql", "")
                m_tbl = m.get("table_name") or ""
                m_desc = m.get("description") or ""
                user_content += f"- **{m_name}**"
                if m_tbl:
                    user_content += f" (table `{m_tbl}`)"
                user_content += f": `{m_formula}`"
                if m_desc:
                    user_content += f" — {m_desc}"
                user_content += "\n"

        approved_joins = kwargs.get("approved_joins")
        if approved_joins:
            user_content += "\n\nAPPROVED JOINS ONLY (Never invent a join outside this list):\n"
            for j in approved_joins:
                user_content += (
                    f"- `{j.get('source_table')}.{j.get('source_column')}` = "
                    f"`{j.get('target_table')}.{j.get('target_column')}`\n"
                )

        resolved_value_filters = kwargs.get("resolved_value_filters")
        if resolved_value_filters:
            user_content += "\n\nRESOLVED FIXED FILTER VALUES (Use these exact stored values):\n"
            for vf in resolved_value_filters:
                if vf.get("normalized_identifier"):
                    user_content += (
                        f"- `{vf.get('table_name')}.{vf.get('column_name')}`: "
                        f"REGEXP_REPLACE({vf.get('column_name')}, '[^a-zA-Z0-9]', '', 'g') ILIKE '{vf.get('stored_value')}'\n"
                    )
                else:
                    user_content += (
                        f"- `{vf.get('table_name')}.{vf.get('column_name')}` = '{vf.get('stored_value')}' "
                        f"(from user term '{vf.get('literal')}')\n"
                    )

        resolved_date_ranges = kwargs.get("resolved_date_ranges")
        if resolved_date_ranges:
            user_content += "\n\nCONVERTED DATE RANGES (Use exact ISO dates):\n"
            for dr in resolved_date_ranges:
                user_content += f"- '{dr.get('phrase')}': >= DATE '{dr.get('start_date')}' AND < DATE '{dr.get('end_date')}'\n"

        resolved_numbers = kwargs.get("resolved_numbers")
        if resolved_numbers:
            user_content += "\n\nCONVERTED BUSINESS NUMBERS:\n"
            for rn in resolved_numbers:
                op = f"{rn.get('operator')} " if rn.get('operator') else ""
                user_content += f"- '{rn.get('phrase')}' -> {op}{rn.get('value')}\n"

        user_content += "\nSQL:"

        chosen_model = model or getattr(settings, "sql_generation_model", "deepseek-ai/DeepSeek-V3")
        client = cls._get_client()

        try:
            response = await client.chat.completions.create(
                model=chosen_model,
                temperature=0.0,
                max_tokens=256,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
            )
        except Exception as llm_err:
            fallback_model = getattr(settings, "sql_generation_model_fallback", "meta-llama/Llama-3.3-70B-Instruct-Turbo")
            if "timeout" in str(llm_err).lower() and fallback_model != chosen_model:
                logger.warning(
                    f"[GroundedSQLGenerator] Primary SQL model '{chosen_model}' timed out ({llm_err}). "
                    f"Failing over to fallback model: '{fallback_model}'..."
                )
                response = await client.chat.completions.create(
                    model=fallback_model,
                    temperature=0.0,
                    max_tokens=256,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_content},
                    ],
                )
            else:
                raise

        sql = (response.choices[0].message.content or "").strip()
        if sql == "NEED_MORE_SCHEMA":
            raise ValueError("The retrieved schema context is insufficient to answer this question.")

        # Strip markdown fences if any (handles missing opening or closing fence)
        sql = re.sub(
            r"^```(?:sql|postgresql|postgres|mysql|mariadb|tsql|mssql)?\s*",
            "",
            sql.strip(),
            flags=re.IGNORECASE,
        )
        sql = re.sub(r"\s*```+\s*$", "", sql).strip()

        available_cols = kwargs.get("available_columns") or [c for d in retrieved_docs for c in d.get("column_names", [])]
        from ..sql_security.grounded_validator import GroundedSQLValidator
        if available_cols:
            sql = GroundedSQLValidator.fix_hallucinated_boolean_predicates(sql, available_cols, dialect=clean_d)

        alias_words = [m.get("alias", "") for m in (table_alias_mappings or []) if isinstance(m, dict) and m.get("alias")]
        if alias_words:
            sql = GroundedSQLValidator.strip_table_alias_predicates(sql, alias_words, dialect=clean_d)

        # Deterministically enforce pre-resolved column filter values (prevents LLM from shortening 'Nov-27' -> 'Nov')
        _col_val_map: Dict[str, List[str]] = {}
        for ent in (resolved_entities or []):
            if not isinstance(ent, dict):
                continue
            is_col_val = (
                ent.get("type") == "column_value"
                or (
                    ent.get("column")
                    and (ent.get("value") is not None or ent.get("matched_value") is not None)
                    and (not ent.get("id") or not str(ent.get("id")).isdigit())
                )
            )
            if not is_col_val:
                continue
            col_name = str(ent.get("column") or "").strip()
            exact_val = ent.get("value") if ent.get("value") is not None else ent.get("matched_value")
            if col_name and exact_val is not None:
                _col_val_map.setdefault(col_name, []).append(str(exact_val))

        for col_name, vals in _col_val_map.items():
            if len(set(vals)) != 1:
                continue
            exact_str = vals[0].replace("'", "''")
            col_pat = rf"((?:[a-zA-Z0-9_]+\.)?[\"'\`\[]?(?<![a-zA-Z0-9_]){re.escape(col_name)}[\"'\`\]]?\s*(?:=|I?LIKE)\s*)'([^']*)'"
            def _replace_col_lit(m: re.Match, target_val: str = exact_str) -> str:
                current_lit = m.group(2)
                if current_lit.lower() == target_val.lower():
                    return m.group(0)
                return f"{m.group(1)}'{target_val}'"
            sql = re.sub(col_pat, _replace_col_lit, sql, flags=re.IGNORECASE)

        # In PostgreSQL, ORDER BY ... DESC defaults to NULLS FIRST; enforce NULLS LAST so NULL rows never win top/highest queries
        if clean_d not in ("tsql", "mssql", "sqlserver", "mysql", "mariadb"):
            sql = re.sub(
                r"\bORDER\s+BY\s+([^\n;]+?)\bDESC\b(?!\s+NULLS\b)",
                r"ORDER BY \1DESC NULLS LAST",
                sql,
                flags=re.IGNORECASE,
            )

        logger.info(f"[GroundedSQLGenerator] Generated SQL: {sql}")
        return sql

    @classmethod
    async def repair_sql(
        cls,
        question: str,
        failed_sql: str,
        error_message: str,
        retrieved_docs: List[Dict[str, Any]],
        resolved_entities: Optional[List[Dict[str, Any]]] = None,
        intent_analysis: Optional[Any] = None,
        model: Optional[str] = None,
        **kwargs,
    ) -> str:
        """
        Dynamically repairs a failed SQL query using PostgreSQL's exact error message
        and the retrieved schema documentation.
        """
        context = "\n\n---\n\n".join(
            f"Source: {d.get('source', '')}\nTitle: {d.get('title', '')}\n{d.get('text', '')}"
            for d in retrieved_docs
        )

        dialect = kwargs.get("dialect", "postgres")
        clean_d = (dialect or "postgres").lower()
        is_tsql = any(k in clean_d for k in ("sqlserver", "mssql", "tsql"))
        db_name = "Microsoft SQL Server (T-SQL)" if is_tsql else ("MySQL" if any(k in clean_d for k in ("mysql", "mariadb")) else "PostgreSQL")
        limit_all = bool(kwargs.get("limit_all", False))
        row_limit_val = kwargs.get("row_limit")
        if row_limit_val is None and not limit_all:
            row_limit_val = 50
        if limit_all:
            limit_rule = (
                "7. The user requested ALL rows. Do NOT add a TOP (...) clause unless the user explicitly asks for a specific number like 'top 5'."
                if is_tsql
                else "7. The user requested ALL rows. Do NOT add a LIMIT clause unless the user explicitly asks for a specific number like 'top 5'."
            )
        else:
            limit_rule = (
                f"7. MANDATORY ROW LIMITING: Microsoft SQL Server (T-SQL) does NOT support LIMIT! You MUST use SELECT TOP ({row_limit_val}) at the start of the query (e.g. `SELECT TOP ({row_limit_val}) col1, col2 ...`), or `SELECT TOP (1)` for single-row aggregates without GROUP BY. NEVER use LIMIT."
                if is_tsql
                else f"7. Always include LIMIT {row_limit_val} (or LIMIT 1 for single-row aggregates without GROUP BY) at the end."
            )
        like_op = "LIKE" if is_tsql else "ILIKE"

        system_prompt = f"""You are an expert {db_name} database engineer repairing a failed SQL query.
The user asked a question, but the generated SQL query failed when executed against {db_name} with a specific error.
Your task is to fix the SQL query so that it successfully executes and accurately answers the question.
Rules:
1. Examine the error message carefully. If a column or table does not exist, consult the supplied Schema context and find the actual columns in that table (e.g. check for split name fields like firstname/lastname or alternate column names) or adjust the join/projections. If a table stores names as separate fields (e.g. firstname/lastname), use CONCAT or login/username instead of a non-existent name column.
2. Strictly check the Columns table and types of each schema document. Always use the exact column names present in the schema. Never guess column names that are not listed.
3. DYNAMIC MULTI-WORD & SEPARATOR-AGNOSTIC STRING MATCHING:
   When matching free-text, entity names, products, items, titles, or categories:
   - NEVER split a multi-word entity or literal into conjoined AND conditions across multiple different columns.
   - Match the target string against a single candidate column with {like_op}: `(column_name {like_op} '%word1%' AND column_name {like_op} '%word2%')` or `column_name {like_op} '%word1%word2%'`.
   - Or test across alternative candidate columns with OR: `(col_a {like_op} '%term%' OR col_b {like_op} '%term%')`.
   - If a table has split names, match against `CONCAT(first, ' ', last) {like_op} '%full term%'`.
4. SINGLE TABLE SUFFICIENCY vs FOREIGN KEY JOINS:
   - If the requested projection column and filter both exist directly on one table, avoid unnecessary joins.
   - BUT if the user question references a code, number, or name of a related foreign entity (e.g. 'budgetcode 5010172804', 'project Alpha'), do NOT filter foreign key `_id` columns directly with business codes! You MUST JOIN the parent table on the foreign key (`br.budget_id = b.id`) and filter on the parent table's code column (`b.code ILIKE '%5010172804%'`).
5. "WORKING ON / UNDER" vs "MEMBERS OF" A PROJECT:
   - When the user asks who is "working on", "working under", "doing work on", or "assigned to" a project/entity, join the active tasks/work items table (e.g., `work_packages`, `tasks`, `issues`, `tickets` via `assigned_to_id` or `author_id`) where actual work assignments reside.
   - Use the membership roster table (e.g., `members`) only when the user specifically asks for "members", "membership list", or "team permissions".
6. POLYMORPHIC AND DUAL ASSOCIATIONS (`entity_type` / `entity_id`):
   - Tables tracking activities, timesheets, or logs (e.g. `time_entries`, `journals`) frequently store parent object links in `(entity_type = 'WorkPackage' AND entity_id = wp.id)` where direct foreign keys like `work_package_id` can be NULL. Check both columns:
     `ON (te.work_package_id = wp.id OR (te.entity_type = 'WorkPackage' AND te.entity_id = wp.id))`
   - Also prefer joining `projects` via `te.project_id = p.id` and using `LEFT JOIN` for optional time logs.
{limit_rule}
8. STRING MATCHING:
   - Always wrap text/status/stage and year filters with wildcards (`%...%`) (e.g. `stage {like_op} '%complete%'`, `finance_year {like_op} '%2026%'`) to handle variations.
   - For month names/abbreviations on text month columns (e.g. 'apr' or 'April'), use the 3-letter prefix wildcard (e.g. `month {like_op} '%apr%'`) so it matches both `'Apr'` and `'April'`.
   - For mixed alphanumeric codes (e.g. `'045AIR'`), preserve exact casing and use `=` without wildcards.
9. Return ONLY one single corrected {db_name} SELECT query without Markdown code fences, commentary, or multiple statements.
"""

        user_content = (
            f"Schema context:\n{context}\n\n"
            f"Question: {question}\n\n"
            f"Failed SQL Query:\n{failed_sql}\n\n"
            f"{db_name} Execution Error:\n{error_message}\n\n"
        )

        all_resolved: List[Dict[str, Any]] = list(resolved_entities) if resolved_entities else []
        for legacy_key in ("resolved_users", "resolved_projects"):
            if kwargs.get(legacy_key):
                for item in kwargs[legacy_key]:
                    if not any(e.get("id") == item.get("id") and e.get("table") == item.get("table") for e in all_resolved):
                        all_resolved.append(item)

        if all_resolved:
            user_content += "\nResolved Dimension Entities:\n"
            for ent in all_resolved:
                tbl = ent.get("table", "entity")
                pk = ent.get("column", "id")
                e_id = ent.get("id")
                e_name = ent.get("name", "")
                role_str = f" [Role: '{ent['role']}']" if ent.get("role") else ""
                col_hints = ent.get("suggested_columns")
                col_str = f" -> Suggested column(s): {', '.join(col_hints)}" if col_hints else ""
                user_content += f"- Table '{tbl}' (Key: {pk}) -> ID: {e_id}, Value: '{e_name}'{role_str}{col_str}\n"

            user_content += (
                "\nCRITICAL ENTITY FILTERING INSTRUCTIONS:\n"
                "1. When dimension entities are resolved above (e.g. Table 'projects' ID 95, Table 'types' ID 7, Table 'users' ID 104):\n"
                "   - Filter using the resolved entity IDs on the fact table foreign key columns (e.g. `work_packages.project_id = 95`, `work_packages.type_id = 7`, `work_packages.author_id = 104`) or join the dimension table on its primary key.\n"
                "   - DO NOT filter project names or type names inside `work_packages.subject`! The project name belongs to `projects.name` (or `project_id`), NOT the work package title/subject.\n"
                "2. When multiple people or entities are mentioned, map each to their respective role and column.\n"
            )

        # Column alias context for repair as well
        column_alias_mappings = kwargs.get("column_alias_mappings")
        if column_alias_mappings:
            user_content += "\n\nCRITICAL COLUMN ALIAS RESOLUTION:\n"
            user_content += (
                "The following tokens in the user's question are ALTERNATIVE NAMES (aliases) for database columns.\n"
                "They are NOT filter values. You MUST:\n"
                "1. Replace each alias with the actual column name in the SQL query.\n"
                "2. Extract the actual filter/condition value from the OTHER words in the question.\n"
                "3. NEVER use the alias token as a WHERE clause value.\n\n"
            )
            for mapping in column_alias_mappings:
                alias = mapping.get("alias", "")
                table = mapping.get("table", "")
                column = mapping.get("column", "")
                user_content += (
                    f"- '{alias}' is an alternative name for column '{column}' in table '{table}'.\n"
                    f"  In the SQL, use '{table}.{column}' (NOT '{alias}' as a value).\n"
                )

        table_alias_mappings = kwargs.get("table_alias_mappings")
        if table_alias_mappings:
            user_content += "\n\nCRITICAL TABLE ALIAS RESOLUTION:\n"
            user_content += (
                "The following tokens in the user's question are ALTERNATIVE NAMES (aliases) for database tables.\n"
                "They are TABLE REFERENCES, NOT column filter values. You MUST:\n"
                "1. Query the corresponding target table in the FROM clause.\n"
                "2. NEVER use any table alias token as a WHERE clause filter value on any column.\n"
                "3. Extract filter values ONLY from the other words in the question.\n\n"
            )
            for mapping in table_alias_mappings:
                alias = mapping.get("alias", "")
                table = mapping.get("table", "")
                user_content += (
                    f"- '{alias}' is an alternative name for table '{table}'.\n"
                    f"  Query table '{table}', but NEVER use '{alias}' as a filter value in WHERE conditions.\n"
                )

        user_content += "\nCorrected SQL:"

        chosen_model = model or getattr(settings, "sql_generation_model", "deepseek-ai/DeepSeek-V3")
        client = cls._get_client()

        response = await client.chat.completions.create(
            model=chosen_model,
            temperature=0.0,
            max_tokens=256,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        )

        repaired_sql = (response.choices[0].message.content or "").strip()
        if repaired_sql.startswith("```"):
            repaired_sql = re.sub(r"^```(?:sql|postgresql)?\s*", "", repaired_sql, flags=re.IGNORECASE)
            repaired_sql = re.sub(r"\s*```$", "", repaired_sql).strip()

        available_cols = kwargs.get("available_columns") or [c for d in retrieved_docs for c in d.get("column_names", [])]
        from ..sql_security.grounded_validator import GroundedSQLValidator
        if available_cols:
            repaired_sql = GroundedSQLValidator.fix_hallucinated_boolean_predicates(repaired_sql, available_cols, dialect=clean_d)

        alias_words = [m.get("alias", "") for m in (table_alias_mappings or []) if isinstance(m, dict) and m.get("alias")]
        if alias_words:
            repaired_sql = GroundedSQLValidator.strip_table_alias_predicates(repaired_sql, alias_words, dialect=clean_d)

        logger.info(f"[GroundedSQLGenerator] Repaired SQL: {repaired_sql}")
        return repaired_sql
