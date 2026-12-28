"""Setup Step 2 & 3: LLM Column Description & Synonym Drafter

Drafts a clear business name, table-specific description, and user synonyms for
each column using the column name, data type, table context, and sample values.
Example: `cust_ph_no` + samples `["9840012345"]` ->
  business_name: "Customer mobile number"
  description: "Customer 10-digit mobile phone number in claims"
  synonyms: ["phone", "contact number", "mobile"]

Also handles shared column names across tables (`created_date` in `claims`, `policies`, `payments`)
by including the table context in the drafted description.
"""

import json
import logging
import re
from typing import Any, Dict, List, Optional

from app.core.config import get_settings
from app.core.llm.gateway import AIGatewayError, GatewayOpenAICompatClient

logger = logging.getLogger(__name__)
settings = get_settings()

_ABBREV_MAP = {
    "cust": "Customer",
    "clm": "Claim",
    "apr": "Approved",
    "amt": "Amount",
    "ph": "Phone",
    "no": "Number",
    "num": "Number",
    "st": "Status",
    "cd": "Code",
    "flg": "Flag",
    "dt": "Date",
    "ts": "Timestamp",
    "qty": "Quantity",
    "desc": "Description",
    "addr": "Address",
    "dob": "Date of birth",
    "emp": "Employee",
    "dept": "Department",
    "mgr": "Manager",
    "org": "Organization",
    "txn": "Transaction",
    "inv": "Invoice",
    "pmt": "Payment",
    "pol": "Policy",
    "agt": "Agent",
    "br": "Branch",
    "cat": "Category",
    "prod": "Product",
    "svc": "Service",
    "req": "Request",
    "ref": "Reference",
    "id": "ID",
    "pct": "Percentage",
    "avg": "Average",
    "tot": "Total",
    "bal": "Balance",
    "rev": "Revenue",
    "exp": "Expense",
    "sal": "Salary",
}


def _heuristic_draft_column(table_name: str, col: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic fallback drafter when LLM is unavailable."""
    col_name = col.get("column_name") or col.get("name") or ""
    samples = [str(s) for s in (col.get("sample_values") or []) if s is not None]
    tokens = [t for t in re.split(r"[_\-\s]+", col_name.lower()) if t]

    expanded = [_ABBREV_MAP.get(t, t.capitalize()) for t in tokens]
    business_name = " ".join(expanded) if expanded else col_name

    # Refine from sample patterns
    sample_hint = ""
    if samples:
        if all(re.fullmatch(r"[6-9]\d{9}", s.strip()) for s in samples[:3]):
            if "mobile" not in business_name.lower():
                business_name = business_name.replace("Phone", "mobile").replace("Number", "number")
                if "mobile" not in business_name.lower():
                    business_name = f"{business_name} (mobile)"
            sample_hint = "10-digit mobile number"
        elif any("@" in s for s in samples[:3]):
            sample_hint = "email address"
        elif set(s.upper() for s in samples).issubset({"Y", "N", "YES", "NO", "TRUE", "FALSE", "0", "1"}):
            sample_hint = "boolean indicator flag"

    tbl_clean = table_name.replace("_", " ").strip()
    if sample_hint:
        description = f"{business_name} ({sample_hint}) for {tbl_clean}"
    else:
        description = f"{business_name} associated with {tbl_clean} records"

    synonyms: List[str] = []
    if business_name.lower() != col_name.lower():
        synonyms.append(business_name.lower())
    if "phone" in business_name.lower() or "mobile" in business_name.lower():
        synonyms.extend(["phone", "mobile", "contact number"])
    elif "status" in business_name.lower() or "stage" in business_name.lower():
        synonyms.extend(["status", "stage"])
    elif "amount" in business_name.lower():
        synonyms.extend(["amount", "value"])
    elif "date" in business_name.lower():
        synonyms.append(f"{tbl_clean.rstrip('s')} date")

    # Deduplicate synonyms preserving order
    clean_syns = []
    seen = set()
    for s in synonyms:
        s_low = s.strip().lower()
        if s_low and s_low != col_name.lower() and s_low not in seen:
            seen.add(s_low)
            clean_syns.append(s.strip())

    return {
        "column_name": col_name,
        "business_name": business_name[:250],
        "description": description,
        "synonyms": clean_syns[:5],
    }


class ColumnDescriptionDrafter:
    """Uses the LLM (with deterministic fallback) to draft column descriptions & synonyms."""

    @classmethod
    def _get_client(cls) -> Optional[GatewayOpenAICompatClient]:
        api_key = getattr(settings, "deepinfra_api_key", None)
        if not api_key:
            return None
        return GatewayOpenAICompatClient(timeout=45.0, max_retries=1)

    @classmethod
    async def draft_table_columns(
        cls,
        table_name: str,
        columns: List[Dict[str, Any]],
        model: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Draft business_name, description, and synonyms for a table's columns.
        Batches in chunks of 30 columns to stay well within LLM context/output limits.
        """
        if not columns:
            return []

        client = cls._get_client()
        if client is None:
            return [_heuristic_draft_column(table_name, c) for c in columns]

        chosen_model = model or getattr(settings, "model_extraction", None) or getattr(settings, "sql_generation_model", "deepseek-ai/DeepSeek-V3")
        all_drafts: List[Dict[str, Any]] = []

        batch_size = 30
        for i in range(0, len(columns), batch_size):
            batch = columns[i : i + batch_size]
            col_specs = []
            for c in batch:
                c_name = c.get("column_name") or c.get("name") or ""
                samples = [] if c.get("is_sensitive") else (c.get("sample_values") or [])[:8]
                col_specs.append({
                    "column": c_name,
                    "data_type": c.get("data_type") or "unknown",
                    "is_pk": bool(c.get("is_primary_key", False)),
                    "is_fk": bool(c.get("is_foreign_key", False)),
                    "null_rate": c.get("null_rate"),
                    "distinct_count": c.get("distinct_count"),
                    "sample_values": samples,
                })

            prompt = (
                f"You are a senior data analyst documenting database table `{table_name}` for business users.\n"
                "For EACH column below, use BOTH the column name and the sample values together to draft:\n"
                "1. `business_name`: Clear 2-5 word business label (e.g. `cust_ph_no` with samples `9840012345` -> \"Customer mobile number\"; `clm_amt` -> \"Claimed amount\").\n"
                "2. `description`: One concise sentence explaining what this column means in the context of table `"
                + table_name
                + "` (IMPORTANT: if the column is generic like `created_date`, `status`, or `amount`, explicitly say which entity/table it belongs to, e.g. \"Date the claim was created\").\n"
                "3. `synonyms`: 2 to 4 short alternative words or phrases business users might type (e.g. [\"phone\", \"contact number\", \"mobile\"]). Do NOT repeat the exact raw column name.\n\n"
                f"Columns for `{table_name}`:\n{json.dumps(col_specs, ensure_ascii=False)}\n\n"
                "Return strict JSON with key `columns` containing a list of objects with keys: "
                "`column_name`, `business_name`, `description`, `synonyms`."
            )

            try:
                resp = await client.chat.completions.create(
                    model=chosen_model,
                    temperature=0.1,
                    max_tokens=2000,
                    response_format={"type": "json_object"},
                    messages=[
                        {"role": "system", "content": "Return valid JSON only."},
                        {"role": "user", "content": prompt},
                    ],
                )
                raw_txt = (resp.choices[0].message.content or "").strip()
                parsed = json.loads(raw_txt)
                draft_items = parsed.get("columns") if isinstance(parsed, dict) else parsed
                by_col = {
                    str(item.get("column_name") or item.get("column") or "").lower(): item
                    for item in (draft_items or [])
                    if isinstance(item, dict)
                }

                for c in batch:
                    c_name = c.get("column_name") or c.get("name") or ""
                    item = by_col.get(c_name.lower())
                    if item and (item.get("business_name") or item.get("description")):
                        syns = [str(s).strip() for s in (item.get("synonyms") or []) if str(s).strip() and str(s).strip().lower() != c_name.lower()]
                        all_drafts.append({
                            "column_name": c_name,
                            "business_name": str(item.get("business_name") or c_name).strip()[:250],
                            "description": str(item.get("description") or "").strip(),
                            "synonyms": list(dict.fromkeys(syns))[:6],
                        })
                    else:
                        all_drafts.append(_heuristic_draft_column(table_name, c))
            except AIGatewayError:
                raise
            except Exception as llm_err:
                logger.warning(f"[Drafter] LLM drafting failed for {table_name}, using heuristic fallback: {llm_err}")
                all_drafts.extend(_heuristic_draft_column(table_name, c) for c in batch)

        return all_drafts

    @classmethod
    async def suggest_metrics(
        cls,
        tables_with_columns: List[Dict[str, Any]],
        model: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Suggest named business metric formulas from profiled table columns."""
        if not tables_with_columns:
            return []

        client = cls._get_client()
        if client is None:
            # Deterministic heuristic metric suggestions
            suggestions: List[Dict[str, Any]] = []
            for tbl in tables_with_columns[:10]:
                t_name = tbl["table_name"]
                cols = tbl.get("columns") or []
                col_names = [c["column_name"] for c in cols]
                # Look for sale/revenue and cost columns -> Profit
                sale_col = next((c for c in col_names if any(k in c.lower() for k in ("sale_amt", "revenue", "selling_price", "total_amt"))), None)
                cost_col = next((c for c in col_names if any(k in c.lower() for k in ("cost_amt", "cost_price", "expense"))), None)
                if sale_col and cost_col:
                    suggestions.append({
                        "name": f"{t_name.rstrip('s').title()} Profit",
                        "description": f"Profit computed as {sale_col} minus {cost_col} on {t_name}",
                        "formula_sql": f"SUM({sale_col} - {cost_col})",
                        "table_name": t_name,
                        "depends_on_columns": [f"{t_name}.{sale_col}", f"{t_name}.{cost_col}"],
                        "synonyms": ["profit", "net profit", "margin"],
                    })
                # Look for status column with sample values
                for c in cols:
                    samples = c.get("sample_values") or []
                    if any(k in c["column_name"].lower() for k in ("status", "st_cd", "state")) and samples:
                        first_val = str(samples[0])
                        suggestions.append({
                            "name": f"{first_val} {t_name}",
                            "description": f"Count of {t_name} where {c['column_name']} is '{first_val}'",
                            "formula_sql": f"COUNT(*) FILTER (WHERE {c['column_name']} = '{first_val}')",
                            "table_name": t_name,
                            "depends_on_columns": [f"{t_name}.{c['column_name']}"],
                            "filter_condition": f"{c['column_name']} = '{first_val}'",
                            "synonyms": [f"{first_val.lower()} {t_name.lower()}"],
                        })
                        break
            return suggestions

        chosen_model = model or getattr(settings, "model_extraction", None) or getattr(settings, "sql_generation_model", "deepseek-ai/DeepSeek-V3")
        compact = [
            {
                "table": t["table_name"],
                "columns": [
                    {
                        "name": c["column_name"],
                        "type": c.get("data_type"),
                        "business_name": c.get("business_name"),
                        "samples": (c.get("sample_values") or [])[:5],
                    }
                    for c in (t.get("columns") or [])[:25]
                ],
            }
            for t in tables_with_columns[:12]
        ]

        prompt = (
            "Suggest 3 to 8 useful business KPI / derived metrics for these tables.\n"
            "Examples: 'Profit' = `SUM(sale_amt - cost_amt)`, 'Pending claims' = `COUNT(*) FILTER (WHERE st_cd = 'P')`.\n"
            f"Schema:\n{json.dumps(compact, ensure_ascii=False)}\n\n"
            "Return JSON with key `metrics`, each having: "
            "`name`, `description`, `formula_sql`, `table_name`, `depends_on_columns` (list of table.col), "
            "`filter_condition` (nullable), `synonyms` (list of strings), `unit` (nullable)."
        )
        try:
            resp = await client.chat.completions.create(
                model=chosen_model,
                temperature=0.2,
                max_tokens=1500,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": "Return valid JSON only."},
                    {"role": "user", "content": prompt},
                ],
            )
            parsed = json.loads((resp.choices[0].message.content or "").strip())
            items = parsed.get("metrics") or []
            return [m for m in items if isinstance(m, dict) and m.get("name") and m.get("formula_sql")]
        except AIGatewayError:
            raise
        except Exception as e:
            logger.warning(f"[Drafter] LLM metric suggestion failed: {e}")
            return []
